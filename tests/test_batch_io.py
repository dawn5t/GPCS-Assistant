from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from assistant.Settings import Settings
from assistant.contracts.Batch import BatchItem, BatchLimits
from assistant.contracts.Upload import UploadIssue
from assistant.infrastructure.BatchStore import BatchConflict, BatchInputRejected, BatchLimit, BatchNotFound, BatchStore
from assistant.service.BatchRoutes import BATCH_ROOT, register_batch_routes
from assistant.service.UploadRoutes import ROOT, register_upload_routes


AUTH = {'X-GPCS-Upload-Token': 'test-operator-' * 4, 'Origin': 'http://127.0.0.1:5231'}
LIMITS = BatchLimits(maxFiles=2, maxFileBytes=5, maxTotalBytes=8)


class Workflow:
    def __init__(self, store):
        self.store = store
        self.calls = []

    async def prepare(self, batch_id, body):
        current = self.store.get(batch_id)
        if body.version != current.result.version:
            raise BatchConflict('Outdated version')
        self.store.sources(batch_id, body.fileIds)
        self.calls.append(('prepare', body.version))
        prepared = current.result.model_copy(update={'status': 'ready', 'version': body.version + 1})
        return self.store.replace(current, prepared, '{}').result

    async def confirm(self, batch_id, version):
        self.calls.append(('confirm', version))
        return self.store.get(batch_id).result

    async def resume(self, batch_id, version):
        self.calls.append(('resume', version))
        return self.store.get(batch_id).result


def open_batch_app(tmp_path, limits=LIMITS):
    config = Settings(upload_token=AUTH['X-GPCS-Upload-Token'], upload_origin=AUTH['Origin'],
                      upload_target_key='isolated')
    store = BatchStore(tmp_path, 'target', 'operator', 'isolated', limits)
    workflow = Workflow(store)
    app = FastAPI()
    register_upload_routes(app, config, None, None, batch_limits=limits)
    register_batch_routes(app, config, store, workflow)
    return TestClient(app), store, workflow


def attach(client, url, data=b'id\n1', name='example.csv', headers=AUTH):
    return client.post(url, headers=headers, files={'file': (name, data)})


def test_batch_intake_auth_retransmit_and_reopen(tmp_path):
    batch = f'{BATCH_ROOT}/{uuid4()}'
    file_id = str(uuid4())
    file = f'{batch}/files/{file_id}'
    client, _, workflow = open_batch_app(tmp_path)
    with client:
        assert client.get(ROOT).json() == {'available': False}
        assert client.get(ROOT, headers=AUTH).json()['batchLimits'] == LIMITS.model_dump()
        assert client.post(batch).status_code == 404
        assert client.post(batch, headers={**AUTH, 'Origin': 'https://wrong.invalid'}).status_code == 403
        assert client.get(batch, headers=AUTH).status_code == 404
        created = client.post(batch, headers=AUTH).json()
        assert created['version'] == 1
        assert created['targetLabel'] == 'isolated'
        assert attach(client, file, headers={}).status_code == 404
        assert attach(client, file, name='example.txt').status_code == 415
        assert client.post(file, headers=AUTH, files=[
            ('file', ('sample.csv', b'x')), ('other', ('second.md', b'x')),
        ]).status_code == 400
        saved = attach(client, file).json()
        assert saved['files'] == [{'fileId': file_id, 'name': 'example.csv', 'size': 4,
                                   'sha256': sha256(b'id\n1').hexdigest()}]
        assert saved['version'] == 2
        assert attach(client, file).json() == saved
        assert attach(client, file, b'id\n2').status_code == 409
        assert attach(client, file, name='renamed.csv').status_code == 409
        assert client.get(batch).status_code == 404
        assert client.get(f'{batch}/report', headers=AUTH).status_code == 404
        assert workflow.calls == []

    reopened, store, workflow = open_batch_app(tmp_path)
    with reopened:
        assert reopened.get(batch, headers=AUTH).json() == saved
        assert reopened.post(batch, headers=AUTH).json() == saved
        assert store.sources(saved['batchId'], [file_id])[0].content == b'id\n1'
        assert workflow.calls == []


@pytest.mark.parametrize(('limits', 'second'), [
    (BatchLimits(maxFiles=1, maxFileBytes=5, maxTotalBytes=20), b'1'),
    (BatchLimits(maxFiles=2, maxFileBytes=5, maxTotalBytes=8), b'12345'),
])
def test_batch_limits_preserve_successful_receipts(tmp_path, limits, second):
    client, _, _ = open_batch_app(tmp_path, limits)
    batch = f'{BATCH_ROOT}/{uuid4()}'
    first_file = f'{batch}/files/{uuid4()}'
    second_file = f'{batch}/files/{uuid4()}'
    with client:
        client.post(batch, headers=AUTH).raise_for_status()
        assert attach(client, first_file, b'123456').status_code == 413
        first = attach(client, first_file).json()
        assert attach(client, second_file, second).status_code == 413
        assert client.get(batch, headers=AUTH).json() == first


def test_prepare_selection_cas_and_remove_release_capacity(tmp_path):
    client, store, workflow = open_batch_app(tmp_path)
    batch_id = str(uuid4())
    batch = f'{BATCH_ROOT}/{batch_id}'
    first, second, third = (str(uuid4()) for _ in range(3))
    with client:
        client.post(batch, headers=AUTH).raise_for_status()
        for file_id in (first, second):
            attach(client, f'{batch}/files/{file_id}').raise_for_status()
        assert client.post(f'{batch}/prepare', headers=AUTH, json={
            'version': 3, 'fileIds': [third],
        }).status_code == 422
        assert client.post(f'{batch}/prepare', headers=AUTH, json={
            'version': 3, 'fileIds': [first, first],
        }).status_code == 422
        ready = client.post(f'{batch}/prepare', headers=AUTH, json={'version': 3, 'fileIds': [first]}).json()
        assert (ready['version'], ready['status'], len(ready['files'])) == (4, 'ready', 2)
        prior_ready = store.get(batch_id)
        remove = f'{batch}/files/{first}/remove'
        assert client.post(remove, headers=AUTH, json={'version': 3}).status_code == 409
        cleared = client.post(remove, headers=AUTH, json={'version': 4}).json()
        assert (cleared['version'], cleared['status'], len(cleared['files'])) == (5, 'collecting', 1)
        assert client.post(remove, headers=AUTH, json={'version': 4}).json() == cleared
        assert attach(client, f'{batch}/files/{first}').status_code == 409
        assert attach(client, f'{batch}/files/{third}').json()['version'] == 6
        assert client.post(f'{batch}/prepare', headers=AUTH, json={
            'version': 4, 'fileIds': [second],
        }).status_code == 409
        with pytest.raises(BatchConflict):
            store.replace(prior_ready, prior_ready.result, '{}')
        with pytest.raises(BatchInputRejected):
            store.sources(batch_id, [first])
        assert workflow.calls == [('prepare', 3)]


def test_concurrent_attachments_observe_one_aggregate_limit(tmp_path):
    store = BatchStore(tmp_path, 'target', 'operator', 'Isolated',
                       BatchLimits(maxFiles=2, maxFileBytes=5, maxTotalBytes=8))
    batch = str(uuid4())
    store.create(batch)

    def send():
        try:
            return store.attach(batch, str(uuid4()), 'example.csv', b'12345').result.version
        except BatchLimit:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: send(), range(2)), key=lambda version: version or 0) == [None, 2]
    assert len(store.get(batch).result.files) == 1


def test_remove_pending_file_prevents_late_transfer(tmp_path):
    client, _, _ = open_batch_app(tmp_path)
    batch = f'{BATCH_ROOT}/{uuid4()}'
    file = f'{batch}/files/{uuid4()}'
    with client:
        created = client.post(batch, headers=AUTH).json()
        response = client.post(f'{file}/remove', headers=AUTH, json={'version': created['version']})
        assert response.json() == created
        assert attach(client, file).status_code == 409
        assert client.get(batch, headers=AUTH).json() == created


def test_confirmed_state_and_report_are_private_durable_and_safe(tmp_path):
    client, store, workflow = open_batch_app(tmp_path)
    batch_id = str(uuid4())
    batch = f'{BATCH_ROOT}/{batch_id}'
    file_id = str(uuid4())
    report_url = f'{batch}/report'
    child_report = f'{ROOT}/{uuid4()}/report'
    issue = UploadIssue(location='<source>', code='missing', detail='<img src=x>')
    with client:
        client.post(batch, headers=AUTH).raise_for_status()
        attach(client, f'{batch}/files/{file_id}', name='<file>.md').raise_for_status()
        received = store.get(batch_id)
        running = store.replace(received, received.result.model_copy(update={
            'status': 'running', 'reportUrl': report_url,
        }), '{"frozen":true}')
        assert attach(client, f'{batch}/files/{uuid4()}').status_code == 409
        assert [pending.result.batchId for pending in store.pending()] == [batch_id]
        for scope, operator in [('other', 'operator'), ('target', 'other')]:
            foreign = BatchStore(tmp_path, scope, operator, 'isolated', LIMITS)
            assert foreign.pending() == []
            with pytest.raises(BatchNotFound):
                foreign.get(batch_id)
            with pytest.raises(BatchNotFound):
                foreign.sources(batch_id, [file_id])
        partial = store.replace(running, running.result.model_copy(update={
            'status': 'partial',
            'items': [
                BatchItem(itemId='1', kind='experiment', name='<first>', status='verified', objectId=7,
                          fileId=file_id, reportUrl=child_report, locations=['<sheet> A2']),
                BatchItem(itemId='2', kind='method', name='<second>', status='uncertain',
                          reportUrl='javascript:alert(1)', issues=[issue]),
            ],
        }), running.plan)
        assert client.get(report_url).status_code == 404
        response = client.get(report_url, headers=AUTH)
        assert response.headers['cache-control'] == 'no-store'
        assert 'default-src' in response.headers['content-security-policy']
        assert response.status_code == 200
        assert f'href="{child_report}"' in response.text
        assert '&lt;file&gt;' in response.text and '&lt;sheet&gt; A2' in response.text
        assert '&lt;img src=x&gt;' in response.text and 'javascript:' not in response.text
        assert workflow.calls == []
        assert attach(client, f'{batch}/files/{uuid4()}').status_code == 409
        assert store.get(batch_id) == partial
        records = [partial.result.items[0], partial.result.items[1].model_copy(update={'status': 'rejected'})]
        editable = store.replace(partial, partial.result.model_copy(update={
            'canAmend': True, 'items': records,
        }), partial.plan)
        supplemented = attach(client, f'{batch}/files/{uuid4()}').json()
        assert supplemented['status'] == 'collecting'
        assert supplemented['items'] == [item.model_dump() for item in editable.result.items]
        assert store.get(batch_id).plan == running.plan
        assert client.post(f'{batch}/files/{file_id}/remove', headers=AUTH,
                           json={'version': supplemented['version']}).status_code == 409
