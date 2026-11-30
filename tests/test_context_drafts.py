import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from email import policy
from email.parser import BytesParser
from threading import Event
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from assistant.App import create_app
from assistant.Settings import Settings
from assistant.application.upload.ContextDrafts import ContextDrafts
from assistant.infrastructure.ContextClient import ContextClient
from assistant.infrastructure.ContextDraftStore import ContextDraftStore
from assistant.service.ContextRoutes import register_context_routes


ROOT = '/assistant/experiment-uploads/contexts'
ORIGIN = 'http://127.0.0.1:5233'
TOKEN = 'test-context-token-for-trusted-proxy'
AUTH = {'X-GPCS-Upload-Token': TOKEN, 'Origin': ORIGIN}
FIELDS = {'name': 'Synthetic Intake Context', 'host': 'Synthetic host', 'contextType': 'other'}
FILE_NAME = 'synthetic-context.gbk'
SOURCE = (
    b'LOCUS       SYNTHETIC                  8 bp    DNA              UNK 01-JAN-1980\r\n'
    b'DEFINITION  Inert file-format fixture.\r\n'
    b'FEATURES             Location/Qualifiers\r\n'
    b'     misc_feature    1..8\r\n'
    b'ORIGIN\r\n        1 nnnnnnnn\r\n//\r\n'
)


class Target:
    def __init__(self):
        self.received = []
        self.records = {}
        self.specs = [{'ID': i, 'name': str(i), 'type': 'str', 'mandatory': i <= 2, 'default': default}
                      for i, default in enumerate(('', '', 'replication', '', '', 'label', ''), 1)]
        self.errors = {}
        self.lose_response = False
        self.calls = []

    def __call__(self, request):
        path = request.url.path
        self.calls.append((request.method, path))
        if path in self.errors:
            return httpx.Response(self.errors[path])
        if path == '/context/specs/file':
            return httpx.Response(200, json={'fileFormats': [{
                'name': 'Genbank', 'multipleFiles': False, 'defaultSuffixes': ['.gb'], 'acceptedSuffixes': [['.gb', '.gbk']],
            }]})
        if path == '/context/specs/metadata/Genbank':
            return httpx.Response(200, json=self.specs)
        if path == '/context/view':
            assert request.url.params['sortBy'] == 'ID'
            return httpx.Response(200, json={
                'pagination': {'pageIndex': 1, 'pageCount': int(bool(self.records)), 'itemCount': len(self.records)},
                'items': sorted(self.records.values(), key=lambda item: item['ID']),
            })
        if path == '/context/register':
            assert request.method == 'POST'
            prefix = f"Content-Type: {request.headers['Content-Type']}\r\n\r\n".encode()
            form = {step.get_param('name', header='Content-Disposition'): step
                    for step in BytesParser(policy=policy.default).parsebytes(prefix + request.content).iter_parts()}
            assert set(form) == {'data', 'files'}
            self.received.append((json.loads(form['data'].get_payload(decode=True)), form['files'].get_filename(),
                                  form['files'].get_payload(decode=True)))
            self.records[81] = {
                'ID': 81, 'name': FIELDS['name'], 'host': FIELDS['host'], 'type': FIELDS['contextType'],
                'references': [], 'unit': {'name': FIELDS['name'], 'type': 'other', 'subunits': [], 'references': []},
            }
            if self.lose_response:
                raise httpx.ReadError('lost response', request=request)
            return httpx.Response(200, json={'contextID': 81, 'message': ''})
        if path.startswith('/context/detail/'):
            value = self.records.get(int(path.rsplit('/', 1)[-1]))
            return httpx.Response(200, json=value) if value else httpx.Response(404)
        raise AssertionError(path)


def client_for(directory, target, *, scope='context-synthetic', operator='operator', file_bytes=1024 * 1024):
    config = Settings(_env_file=None, upload_token=TOKEN, upload_origin=ORIGIN, upload_max_bytes=file_bytes)
    http = httpx.AsyncClient(base_url='http://gpcs.test/', transport=httpx.MockTransport(target))
    draft_service = ContextDrafts(ContextClient(http, config.response_bytes, config.upload_catalog_pages),
                                  ContextDraftStore(directory, scope, operator), '惰性背景测试', deadline=5)

    @asynccontextmanager
    async def lifespan(_):
        async with http:
            yield

    app = FastAPI(lifespan=lifespan)
    register_context_routes(app, config, draft_service)
    return TestClient(app)


def create(client, url, *, source=SOURCE, fields=FIELDS, filename=FILE_NAME):
    return client.post(url, headers=AUTH, files={'file': (filename, source)}, data={'data': json.dumps(fields)})


def action(client, url, operation, version, **fields):
    return client.post(f'{url}/{operation}', headers=AUTH, json={'version': version, **fields})


def test_context_preserves_exact_source_and_reopens_verified_positive_id_after_restart(tmp_path):
    target = Target()
    url = f'{ROOT}/drafts/{uuid4()}'
    with client_for(tmp_path, target) as client:
        created = create(client, url).raise_for_status().json()
        assert created['status'] == 'ready' and created['fields'] == FIELDS and created['receipt'] is None
        assert created['source'] == {'fileName': FILE_NAME, 'sha256': hashlib.sha256(SOURCE).hexdigest(), 'size': len(SOURCE)}
        assert not target.received
        confirmed = action(client, url, 'confirm', 1).raise_for_status().json()
        report = client.get(confirmed['receipt']['reportUrl'], headers=AUTH).raise_for_status()
        assert confirmed['receipt']['objectId'] == 81 and confirmed['receipt']['status'] == 'verified'
        assert FILE_NAME in report.text and '未提供目标原件下载' in report.text
        assert 'unit' in report.text and 'references' in report.text and '/context/81' in report.text
        assert client.get(confirmed['receipt']['reportUrl']).status_code == 404
    with client_for(tmp_path, target) as client:
        assert client.get(url, headers=AUTH).json() == confirmed
        assert action(client, url, 'confirm', 1).json() == confirmed
    assert target.received == [({
        'fileType': 'Genbank',
        'metadata': [{'ID': i, 'value': value} for i, value in enumerate(
            (FIELDS['host'], FIELDS['name'], FIELDS['contextType'], '', '', 'label', ''), 1)],
    }, FILE_NAME, SOURCE)]


def test_context_lost_response_keeps_unknown_even_when_a_same_name_record_is_visible(tmp_path):
    target = Target()
    target.lose_response = True
    url = f'{ROOT}/drafts/{uuid4()}'
    with client_for(tmp_path, target) as client:
        create(client, url).raise_for_status()
        pending = action(client, url, 'confirm', 1).raise_for_status().json()
        assert pending['receipt']['status'] == 'uncertain' and pending['receipt']['objectId'] is None
    assert 81 in target.records
    with client_for(tmp_path, target) as client:
        assert client.get(url, headers=AUTH).json() == pending
        assert action(client, url, 'recheck', 1).json() == pending
        assert action(client, url, 'confirm', 1).json() == pending
    assert len(target.received) == 1
    assert ('GET', '/context/detail/81') not in target.calls


def test_context_repair_preserves_source_and_requires_current_version(tmp_path):
    target = Target()
    url = f'{ROOT}/drafts/{uuid4()}'
    invalid = {'name': 'invalid=name', 'host': '', 'contextType': 'guessed'}
    with client_for(tmp_path, target, file_bytes=1024) as client:
        first = create(client, url, fields=invalid).raise_for_status().json()
        assert first['status'] == 'needs_review'
        assert {issue['location'] for issue in first['issues']} == {'name', 'host', 'contextType'}
        assert action(client, url, 'confirm', 1).json() == first
        revised = action(client, url, 'edit', 1, **FIELDS).raise_for_status().json()
        assert revised['status'] == 'ready' and revised['version'] == 2
        assert revised['source'] == first['source']
        assert create(client, url, fields=invalid).json() == revised
        assert create(client, url, fields=invalid, source=SOURCE + b'\r\n').status_code == 409
        assert action(client, url, 'confirm', 1).status_code == 409
        assert create(client, f'{ROOT}/drafts/{uuid4()}', filename='test.txt').status_code == 415
        assert create(client, f'{ROOT}/drafts/{uuid4()}', source=SOURCE + b' ' * 1024).status_code == 413
    assert not target.received


@pytest.mark.parametrize('source', [b'', SOURCE + SOURCE, SOURCE.replace(b'ORIGIN', b'OTHER')])
def test_context_rejects_invalid_container_without_parsing_contents(tmp_path, source):
    target = Target()
    with client_for(tmp_path, target) as client:
        status = create(client, f'{ROOT}/drafts/{uuid4()}', source=source).raise_for_status().json()
        assert status['status'] == 'needs_review'
        assert status['issues'][0]['code'] == 'unverified_genbank_container'
    assert not target.calls


def test_context_frozen_contract_is_rechecked_after_name_lookup(tmp_path):
    target = Target()
    url = f'{ROOT}/drafts/{uuid4()}'

    def changed_target(request):
        if request.url.path == '/context/view':
            target.specs[2]['type'] = 'int'
        return target(request)

    with client_for(tmp_path, changed_target) as client:
        assert create(client, url).json()['status'] == 'ready'
        revised = action(client, url, 'confirm', 1).raise_for_status().json()
        assert revised['status'] == 'needs_review' and revised['version'] == 2
        assert {issue['code'] for issue in revised['issues']} == {'preflight_changed', 'context_metadata'}
        prior, = revised['previousReceipts']
        assert prior['status'] == 'blocked' and prior['objectId'] is None
        assert 'context_metadata' in client.get(prior['reportUrl'], headers=AUTH).text
    assert not target.received


def test_context_same_name_is_not_an_equivalent_original_even_after_authoritative_readback(tmp_path):
    target = Target()
    first = f'{ROOT}/drafts/{uuid4()}'
    second = f'{ROOT}/drafts/{uuid4()}'
    with client_for(tmp_path, target) as client:
        create(client, first).raise_for_status()
        assert action(client, first, 'confirm', 1).json()['receipt']['status'] == 'verified'
        create(client, second).raise_for_status()
        result = action(client, second, 'confirm', 1).raise_for_status().json()
        assert result['receipt']['status'] == 'blocked' and result['receipt']['objectId'] is None
        assert result['issues'][0]['code'] == 'same_name_conflict'
    assert len(target.received) == 1


def test_context_keeps_acknowledged_id_across_detail_failure_and_field_mismatch(tmp_path):
    target = Target()
    target.errors['/context/detail/81'] = 404
    url = f'{ROOT}/drafts/{uuid4()}'
    with client_for(tmp_path, target) as client:
        create(client, url).raise_for_status()
        waiting = action(client, url, 'confirm', 1).raise_for_status().json()
        assert waiting['receipt']['status'] == 'awaiting_readback' and waiting['receipt']['objectId'] == 81
    with client_for(tmp_path, target) as client:
        assert client.get(url, headers=AUTH).json() == waiting
        target.errors.clear()
        original = target.records[81]
        target.records[81] = {**original, 'host': 'Other', 'references': [{'name': 'Unverified'}], 'unit': None}
        mismatch = action(client, url, 'recheck', 1).raise_for_status().json()
        assert mismatch['receipt']['status'] == 'mismatch' and mismatch['receipt']['objectId'] == 81
        assert {issue['location'] for issue in mismatch['issues']} == {'host', 'references', 'unit'}
        target.records[81] = original
        verified = action(client, url, 'recheck', 1).raise_for_status().json()
        assert verified['receipt']['status'] == 'verified' and verified['receipt']['objectId'] == 81
    assert len(target.received) == 1


def test_context_explicit_rejection_and_recheck_keep_report_under_operator_scope(tmp_path):
    target = Target()
    target.errors['/context/register'] = 403
    url = f'{ROOT}/drafts/{uuid4()}'
    with client_for(tmp_path, target) as client:
        assert client.post(url, json=FIELDS).status_code == 404
        assert client.post(url, headers={**AUTH, 'Origin': 'http://other.test'}, json=FIELDS).status_code == 403
        create(client, url).raise_for_status()
        rejected = action(client, url, 'confirm', 1).raise_for_status().json()
        assert rejected['receipt']['status'] == 'rejected'
        assert {item['code'] for item in rejected['issues']} == {'context_rejected'}
        reopened = action(client, url, 'recheck', 1).raise_for_status().json()
        assert reopened['version'] == 2 and reopened['status'] == 'ready'
        assert reopened['previousReceipts'] == [rejected['receipt']]
        assert client.get(rejected['receipt']['reportUrl'], headers=AUTH).status_code == 200
    for options in ({'scope': 'another-target'}, {'operator': 'another-operator'}):
        with client_for(tmp_path, target, **options) as client:
            assert client.get(url, headers=AUTH).status_code == 404
            assert client.get(rejected['receipt']['reportUrl'], headers=AUTH).status_code == 404
    assert target.calls.count(('POST', '/context/register')) == 1


def test_context_passes_once_when_a_second_client_confirms_in_parallel(tmp_path):
    target = Target()
    entered = Event()
    release = Event()

    def gated_target(request):
        if request.method == 'POST':
            entered.set()
            assert release.wait(5)
        return target(request)

    first = f'{ROOT}/drafts/{uuid4()}'
    second = f'{ROOT}/drafts/{uuid4()}'
    with (client_for(tmp_path, gated_target) as client, client_for(tmp_path, target) as parallel,
          client_for(tmp_path, target, operator='another') as outsider, ThreadPoolExecutor(max_workers=1) as worker):
        create(client, first).raise_for_status()
        create(outsider, second).raise_for_status()
        first_call = worker.submit(action, client, first, 'confirm', 1)
        try:
            assert entered.wait(5)
            assert action(parallel, first, 'confirm', 1).json()['receipt']['status'] == 'uncertain'
            result = action(outsider, second, 'confirm', 1).raise_for_status().json()
            assert result['receipt']['status'] == 'reservation_conflict' and result['receipt']['objectId'] is None
        finally:
            release.set()
        assert first_call.result(5).json()['receipt']['status'] == 'verified'
    assert len(target.received) == 1


def test_context_only_requires_explicit_config_and_disables_other_intake_routes(tmp_path, monkeypatch):
    target = Target()
    monkeypatch.setenv('GPCS_ASSISTANT_UPLOAD_ENTRY_TYPES', '["context"]')
    with pytest.raises(ValueError, match='Enabled uploads'):
        Settings(_env_file=None)
    options = dict(_env_file=None, upload_url='http://127.0.0.1:8251/', upload_directory=tmp_path,
                   upload_origin=ORIGIN, upload_token=TOKEN, upload_target_label='遗传背景隔离库')
    transport = httpx.MockTransport(target)
    with TestClient(create_app(Settings(**options), upload_transport=transport)) as client:
        assert client.get('/assistant/experiment-uploads').json() == {'available': False}
        assert client.get('/assistant/experiment-uploads', headers=AUTH).json() == {
            'available': True, 'targetLabel': '遗传背景隔离库', 'draftsAvailable': False,
            'entryTypes': ['context'], 'experimentAvailable': False,
        }
        assert client.post(f'/assistant/experiment-uploads/{uuid4()}', headers=AUTH).status_code == 404
        for excluded in ('parts', 'methods'):
            assert client.post(f'/assistant/experiment-uploads/{excluded}/drafts/{uuid4()}', headers=AUTH).status_code == 404
        assert create(client, f'{ROOT}/drafts/{uuid4()}').json()['status'] == 'ready'
        path = client.get('/openapi.json').json()['paths'][f'{ROOT}/drafts/{{draft_id}}']['post']
        assert set(path['requestBody']['content']['multipart/form-data']['schema']['required']) == {'file', 'data'}
    monkeypatch.setenv('GPCS_ASSISTANT_UPLOAD_ENTRY_TYPES', '["method","part","context"]')
    with TestClient(create_app(Settings(**options), upload_transport=transport)) as client:
        assert client.get('/assistant/experiment-uploads', headers=AUTH).json()['entryTypes'] == ['method', 'part', 'context']
    assert not target.received
