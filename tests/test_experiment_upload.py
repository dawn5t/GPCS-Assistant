import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import sleep
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from assistant.App import create_app
from assistant.Settings import Settings
from test_experiment_input import ROWS, profile, source_bytes


ROOT = '/assistant/experiment-uploads'
AUTH = {'X-GPCS-Upload-Token': 'operator-' * 6, 'Origin': 'http://127.0.0.1:5231'}
CSV_FIELDS = {
    1: ('name', 'str'), 2: ('date', 'str'), 3: ('author', 'str'), 4: ('methodID', 'int'),
    8: ('partIdByName', 'bool'), 10: ('contextIdByName', 'bool'), 13: ('referenceID', 'str'),
    14: ('recordIdColumn', 'str'), 15: ('sampleIdColumn', 'str'), 16: ('targetColumns', 'list'),
    17: ('partIdColumns', 'list'), 19: ('contextIdColumn', 'str'), 21: ('conditionColumns', 'list'),
    22: ('globalColumns', 'list'),
}


class Target:
    def __init__(self):
        self.saved = False
        self.posts = 0
        self.lose_receipt = False
        self.hide_detail = False
        self.bad_detail = False
        self.csv_enabled = True
        self.template_filename = 'experiment-registration.csv'
        self.empty_listing_invalid = False
        self.authorization = 'Bearer isolated'
        self.on_register = lambda: None
        self.on_catalog = lambda: None
        self.method_names = {2: 'Method', 12: 'Replacement method'}
        self.method_mandatory = True
        self.registration_metadata = None
        self.registration_response = None
        self.read_paths = []

    def respond(self, request):
        assert str(request.url).startswith('http://127.0.0.1:8231/api/')
        assert request.headers['Authorization'] == self.authorization
        path = request.url.path.removeprefix('/api/')
        if request.method == 'GET':
            self.read_paths.append(path)
        if path == 'experiment/specs/file':
            return httpx.Response(200, json={'fileFormats': [
                {'name': 'CSV', 'multipleFiles': False, 'acceptedSuffixes': [['.csv']]},
            ] if self.csv_enabled else []})
        if path == 'experiment/templates/CSV':
            return httpx.Response(200, json=[{'fileName': self.template_filename}])
        if path == 'experiment/specs/metadata/CSV':
            return httpx.Response(200, json=[
                {'ID': identity, 'name': name, 'type': kind, 'mandatory': identity != 4 or self.method_mandatory}
                for identity, (name, kind) in CSV_FIELDS.items()
            ])
        objects = {'part/detail/4': (4, 'Part name'), 'context/detail/3': (3, 'Background'),
                   **{f'method/detail/{identity}': (identity, name) for identity, name in self.method_names.items()}}
        if path in objects:
            identity, name = objects[path]
            return httpx.Response(200, json={'ID': identity, 'name': name})
        if path == 'experiment/view':
            self.on_catalog()
            return httpx.Response(200, json={
                'pagination': {'pageIndex': 0 if self.empty_listing_invalid else 1,
                               'pageCount': int(self.saved), 'itemCount': int(self.saved)},
                'items': [{'ID': 7, 'name': 'Test run'}] if self.saved else [],
            })
        if path == 'experiment/register':
            self.posts += 1
            assert request.method == 'POST' and b'name="data"' in request.content
            assert b'Context,Part,Signal,Time' in request.content and b'REC-A,SAMPLE-A,3,4,0 AU' in request.content
            raw_metadata = request.content.split(b'name="data"\r\n\r\n', 1)[1].split(b'\r\n', 1)[0]
            self.registration_metadata = {entry['ID']: entry['value'] for entry in json.loads(raw_metadata)['metadata']}
            self.on_register()
            if self.registration_response is not None:
                return self.registration_response
            self.saved = True
            if self.lose_receipt:
                raise httpx.ReadTimeout('lost', request=request)
            return httpx.Response(200, json={'experimentID': 7})
        if path == 'experiment/detail/7':
            if self.hide_detail:
                return httpx.Response(503)
            rows = []
            for key, value in [('REC-A_1', 0), ('REC-B_1', -2.5)]:
                unit = 'mV' if self.bad_detail else 'AU'
                rows.append({
                    'ID': key, 'sampleID': 'SAMPLE-A', 'name': 'Signal', 'value': value,
                    'unit': unit, 'contextID': 3, 'partIDs': [4], 'environment': [],
                    'measure': {'name': 'Signal', 'value': value, 'unit': unit},
                })
            return httpx.Response(200, json={
                'ID': 7, 'name': 'Test run', 'date': '2026-11-30', 'author': 'Test', 'methodID': 2,
                'records': rows, 'references': [], 'globalEnvironment': [{'name': 'Time', 'value': 5, 'unit': 'h'}],
            } | ({'name': self.registration_metadata[1], 'date': self.registration_metadata[2],
                  'author': self.registration_metadata[3], 'methodID': self.registration_metadata[4]}
                 if self.registration_metadata is not None else {}))
        if path.startswith('method/detail/'):
            return httpx.Response(404)
        raise AssertionError(path)


@pytest.fixture
def rig(tmp_path):
    config_file = tmp_path / 'profile.json'
    config_file.write_text(profile().model_dump_json(), encoding='utf-8')
    config = Settings(upload_profile=config_file, upload_directory=tmp_path / 'uploads',
                      upload_url='http://127.0.0.1:8231/api', upload_authorization='Bearer isolated',
                      upload_token=AUTH['X-GPCS-Upload-Token'], upload_origin=AUTH['Origin'])
    return config, Target()


def open_client(config, target, *, model_transport=None, raise_server_exceptions=True):
    app = create_app(config, upload_transport=httpx.MockTransport(target.respond), model_transport=model_transport)
    return TestClient(app, raise_server_exceptions=raise_server_exceptions)


def send(client, url, rows=ROWS, *, headers=AUTH, filename='example.csv'):
    return client.post(url, headers=headers, files={'file': (filename, source_bytes(rows), 'text/csv')})


def test_write_scope_and_report_visibility(rig):
    config, target = rig
    with open_client(config, target) as client:
        url = f'{ROOT}/{uuid4()}'
        assert client.get(ROOT).json() == {'available': False}
        assert send(client, url, headers={'Authorization': 'Context forged'}).status_code == 404
        assert send(client, url, headers={**AUTH, 'Origin': 'https://example.invalid'}).status_code == 403
        assert client.get(ROOT, headers=AUTH).json() == {
            'available': True, 'targetLabel': 'Test', 'draftsAvailable': True,
        }
        result = send(client, url, filename='<test>.csv').json()
        assert (result['status'], result['experimentId']) == ('verified', 7)
        assert client.get(result['reportUrl']).status_code == 404
        report = client.get(result['reportUrl'], headers=AUTH)
        assert report.status_code == 200
        assert '上传并核验通过' in report.text and '&lt;test&gt;' in report.text
        assert '唯一样本 1，测量 2' in report.text
        assert 'http://127.0.0.1:5231/experiment/7' in report.text
        assert target.posts == 1


@pytest.mark.parametrize(('status', 'body', 'expected', 'reason'), [
    (200, {'experimentID': 0, 'message': 'missing dataset name'}, 'rejected', 'missing dataset name'),
    (200, {'experimentID': 0, 'message': 'experiment creation failed: /private/service/file.csv'}, 'rejected',
     'The target refused experiment registration.'),
    (403, {}, 'rejected', None),
    (200, {'experimentID': True}, 'uncertain', None),
    (503, {}, 'uncertain', None),
])
def test_experiment_registration_distinguishes_rejection_from_uncertainty(rig, status, body, expected, reason):
    config, target = rig
    target.registration_response = httpx.Response(status, json=body)
    with open_client(config, target) as client:
        result = send(client, f'{ROOT}/{uuid4()}').raise_for_status().json()
        assert result['status'] == expected
        assert result['experimentId'] is None
        if reason:
            report = client.get(result['reportUrl'], headers=AUTH).raise_for_status()
            assert reason in report.text and '/private/service/file.csv' not in report.text
        assert not target.saved


def test_duplicate_only_writes_once_across_restart(rig):
    config, target = rig
    first, second = (f'{ROOT}/{uuid4()}' for _ in range(2))
    with open_client(config, target) as client:
        assert send(client, first).json()['status'] == 'verified'
    target.authorization = 'Bearer rotated'
    config = config.model_copy(update={'upload_authorization': SecretStr(target.authorization)})
    with open_client(config, target) as client:
        assert client.get(first, headers=AUTH).json()['status'] == 'verified'
        assert send(client, second).json()['status'] == 'existing'
        modified = [list(row) for row in ROWS]
        modified[0][4] = 1
        assert send(client, first, modified).status_code == 409
        assert send(client, f'{ROOT}/{uuid4()}', modified).json()['status'] == 'reservation_conflict'
    assert target.posts == 1


def test_concurrent_duplicate_follows_original_without_writing(rig):
    config, target = rig
    first, second = (f'{ROOT}/{uuid4()}' for _ in range(2))
    started, release = Event(), Event()

    def hold_registration():
        started.set()
        assert release.wait(10)

    target.on_register = hold_registration
    with open_client(config, target) as client, open_client(config, target) as follower, ThreadPoolExecutor() as pool:
        pending = pool.submit(send, client, first)
        try:
            assert started.wait(10)
            assert send(follower, second).json()['status'] == 'processing'
            assert follower.get(first, headers=AUTH).json()['status'] == 'uncertain'
        finally:
            release.set()
        assert pending.result(timeout=10).json()['status'] == 'verified'
        assert follower.get(second, headers=AUTH).json()['status'] == 'existing'
    assert target.posts == 1


def test_new_operator_cannot_read_another_operator_report(rig):
    config, target = rig
    url = f'{ROOT}/{uuid4()}'
    with open_client(config, target) as client:
        result = send(client, url).json()
        assert result['status'] == 'verified'
    config = config.model_copy(update={'upload_operator_key': 'operator-b'})
    with open_client(config, target) as client:
        assert client.get(url, headers=AUTH).status_code == 404
        assert client.get(result['reportUrl'], headers=AUTH).status_code == 404
        assert send(client, f'{ROOT}/{uuid4()}').json()['status'] == 'existing'
    assert target.posts == 1


def test_lost_response_recovers_by_get_and_never_resubmits(rig):
    config, target = rig
    target.lose_receipt = True
    url = f'{ROOT}/{uuid4()}'
    with open_client(config, target) as client:
        result = send(client, url).json()
        assert (result['status'], result['experimentId']) == ('uncertain', None)
    with open_client(config, target) as client:
        result = client.get(url, headers=AUTH).json()
        assert (result['status'], result['experimentId']) == ('existing', 7)
        assert 'unconfirmed_origin' in client.get(result['reportUrl'], headers=AUTH).text
    assert target.posts == 1


def test_known_id_survives_failed_readback_and_reports_differences(rig):
    config, target = rig
    target.hide_detail = True
    url = f'{ROOT}/{uuid4()}'
    with open_client(config, target) as client:
        assert send(client, url).json()['status'] == 'awaiting_readback'
        target.hide_detail, target.bad_detail = False, True
        result = client.get(url, headers=AUTH).json()
        assert (result['status'], result['experimentId']) == ('mismatch', 7)
        assert 'expected AU, read back mV' in client.get(result['reportUrl'], headers=AUTH).text
        target.bad_detail = False
        assert client.get(url, headers=AUTH).json()['status'] == 'verified'
    assert target.posts == 1


def test_initial_existing_detail_timeout_does_not_create_uncertain_write(rig):
    config, target = rig
    target.saved, target.hide_detail = True, True
    with open_client(config, target) as client:
        result = send(client, f'{ROOT}/{uuid4()}').json()
        assert (result['status'], result['experimentId']) == ('blocked', None)
        target.hide_detail = False
        result = send(client, f'{ROOT}/{uuid4()}').json()
        assert (result['status'], result['experimentId']) == ('existing', 7)
    assert target.posts == 0


def test_registration_id_is_saved_after_a_transient_receipt_lock(rig):
    config, target = rig
    url = f'{ROOT}/{uuid4()}'
    with open_client(config, target) as client, ThreadPoolExecutor() as pool:
        locked = Event()

        def hold_lock():
            with sqlite3.connect(config.upload_directory / 'receipts.sqlite3') as database:
                database.execute('BEGIN IMMEDIATE')
                locked.set()
                sleep(0.85)

        def on_register():
            pool.submit(hold_lock)
            assert locked.wait(5)

        target.on_register = on_register
        target.hide_detail = True
        result = send(client, url).json()
        assert (result['status'], result['experimentId']) == ('awaiting_readback', 7)
    assert target.posts == 1


@pytest.mark.parametrize('failure', ['invalid_source', 'csv_disabled', 'invalid_empty_list', 'wrong_template'])
def test_preflight_failure_has_report_and_cannot_write(rig, failure):
    config, target = rig
    rows = [list(row) for row in ROWS]
    if failure == 'invalid_source':
        rows[0][0] = '001'
    elif failure == 'csv_disabled':
        target.csv_enabled = False
    elif failure == 'invalid_empty_list':
        target.empty_listing_invalid = True
    else:
        target.template_filename = 'unapproved.csv'
    with open_client(config, target) as client:
        result = send(client, f'{ROOT}/{uuid4()}', rows).json()
        assert result['status'] == 'blocked'
        assert '预检阻断' in client.get(result['reportUrl'], headers=AUTH).text
    assert not target.saved and target.posts == 0
