import asyncio
import json
import os
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import CancelledError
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
from assistant.application.upload.MethodDrafts import MethodDrafts
from assistant.infrastructure.MethodClient import MethodClient
from assistant.infrastructure.MethodDraftStore import MethodDraftStore
from assistant.service.MethodRoutes import register_method_routes


ROOT = '/assistant/experiment-uploads/methods'
ORIGIN = 'http://127.0.0.1:5233'
TOKEN = 'test-method-token-for-the-trusted-proxy'
AUTH = {'X-GPCS-Upload-Token': TOKEN, 'Origin': ORIGIN}
FIELDS = {
    'name': '合成记录核对 <甲>',
    'author': '记录员',
    'date': '2026-12-01',
    'operations': [
        {'name': ' 查看记录 ', 'description': '记录值\r\n原始文本 \\n'},
        {'name': '核对标签', 'description': '对照合成记录标签。'},
    ],
}
EXPECTED = {
    'name': FIELDS['name'],
    'author': FIELDS['author'],
    'date': FIELDS['date'],
    'operations': [
        {'name': '查看记录', 'description': '记录值\n原始文本 \\n'},
        {'name': '核对标签', 'description': '对照合成记录标签。'},
    ],
}


class Target:
    def __init__(self):
        self.formats = [{'name': 'INPUT', 'multipleFiles': False, 'defaultSuffixes': [], 'acceptedSuffixes': []}]
        self.spec = [{'ID': i, 'name': str(i), 'type': 'str', 'mandatory': i != 4, 'default': ''}
                     for i in range(1, 5)]
        self.spec[3]['default'] = 'target default to override'
        self.received = []
        self.records = {}
        self.detail_status = None
        self.register_status = None
        self.register_result = {'methodID': 17, 'message': ''}
        self.lose_response = False
        self.catalog_pages = {}
        self.detail_requests = []

    def __call__(self, request):
        path = request.url.path
        if path == '/method/specs/file':
            return httpx.Response(200, json={'fileFormats': self.formats})
        if path == '/method/specs/metadata/INPUT':
            return httpx.Response(200, json=self.spec)
        if path == '/method/view':
            assert request.url.params['sortBy'] == 'ID'
            index = int(request.url.params['pageIndex'])
            size = int(request.url.params['pageSize'])
            count = len(self.records)
            if index in self.catalog_pages:
                return httpx.Response(200, json=self.catalog_pages[index])
            return httpx.Response(200, json={
                'pagination': {'pageIndex': index, 'pageCount': (count + size - 1) // size, 'itemCount': count},
                'items': sorted(self.records.values(), key=lambda item: item['ID'])[(index - 1) * size:index * size],
            })
        if path.startswith('/method/detail/'):
            self.detail_requests.append(int(path.rsplit('/', 1)[-1]))
            if self.detail_status:
                return httpx.Response(self.detail_status)
            record = self.records.get(int(path.rsplit('/', 1)[-1]))
            return httpx.Response(200, json=record) if record else httpx.Response(404)
        if path == '/method/register':
            assert request.method == 'POST'
            assert request.headers['Content-Type'].startswith('multipart/form-data;')
            prefix = f"Content-Type: {request.headers['Content-Type']}\r\n\r\n".encode()
            form = list(BytesParser(policy=policy.default).parsebytes(prefix + request.content).iter_parts())
            assert len(form) == 1 and form[0].get_param('name', header='Content-Disposition') == 'data'
            assert form[0].get_filename() is None
            payload = json.loads(form[0].get_payload(decode=True))
            self.received.append(payload)
            if self.register_status:
                return httpx.Response(self.register_status)
            identity = self.register_result.get('methodID')
            if type(identity) is int and identity > 0:
                self.records[identity] = {'ID': identity, **EXPECTED, 'references': []}
            if self.lose_response:
                raise httpx.ReadError('response lost', request=request)
            return httpx.Response(200, json=self.register_result)
        raise AssertionError(path)


def client_for(directory, target, *, scope='synthetic', operator='operator', max_pages=3, max_candidates=3,
               max_request_bytes=1024 * 1024):
    config = Settings(_env_file=None, upload_origin=ORIGIN, upload_token=TOKEN, upload_max_bytes=max_request_bytes)
    http = httpx.AsyncClient(base_url='http://gpcs.test/', transport=httpx.MockTransport(target))
    methods = MethodDrafts(MethodClient(http, 1024 * 1024, max_pages, max_candidates),
                           MethodDraftStore(directory, scope, operator), '隔离测试库', deadline=5)
    @asynccontextmanager
    async def lifespan(_):
        async with http:
            yield

    app = FastAPI(lifespan=lifespan)
    register_method_routes(app, config, methods)
    return TestClient(app)


def post(client, url, action, version, **fields):
    return client.post(f'{url}/{action}', headers=AUTH, json={'version': version, **fields})


def test_draft_confirms_normalized_ordered_input_once_and_reports_frozen_facts(tmp_path):
    target = Target()
    url = f'{ROOT}/drafts/{uuid4()}'
    with client_for(tmp_path, target) as client:
        assert client.post(url, json=FIELDS).status_code == 404
        assert client.post(url, headers={**AUTH, 'Origin': 'http://other.test'}, json=FIELDS).status_code == 403
        created = client.post(url, headers=AUTH, json=FIELDS).raise_for_status().json()
        assert created['status'] == 'ready' and created['fields'] == EXPECTED
        assert created['version'] == 1 and created['receipt'] is None
        assert not target.received
        assert post(client, url, 'confirm', 2).status_code == 409
        confirmed = post(client, url, 'confirm', 1).raise_for_status().json()
        assert confirmed['status'] == 'confirmed'
        receipt = confirmed['receipt']
        assert receipt['status'] == 'verified' and receipt['objectId'] == 17
        report = client.get(receipt['reportUrl'], headers=AUTH)
        assert report.status_code == 200 and report.headers['Cache-Control'] == 'no-store'
        assert '合成记录核对 &lt;甲&gt;' in report.text and '合成记录核对 <甲>' not in report.text
        assert '/method/17' in report.text and 'references' in report.text
        assert client.get(receipt['reportUrl']).status_code == 404
        assert post(client, url, 'edit', 1, **FIELDS).status_code == 409
    with client_for(tmp_path, target) as client:
        assert client.get(url, headers=AUTH).json() == confirmed
        assert post(client, url, 'confirm', 1).json() == confirmed
    assert target.received == [{
        'fileType': 'INPUT',
        'metadata': [{'ID': 1, 'value': FIELDS['name']}, {'ID': 2, 'value': FIELDS['date']},
                     {'ID': 3, 'value': FIELDS['author']}, {'ID': 4, 'value': ''}],
        'operations': EXPECTED['operations'],
    }]


def test_an_independent_equivalent_draft_can_read_an_acknowledged_method(tmp_path):
    target = Target()
    with client_for(tmp_path, target) as client:
        first = f'{ROOT}/drafts/{uuid4()}'
        second = f'{ROOT}/drafts/{uuid4()}'
        assert client.post(first, headers=AUTH, json=FIELDS).json()['status'] == 'ready'
        assert post(client, first, 'confirm', 1).json()['receipt']['status'] == 'verified'
        assert client.post(second, headers=AUTH, json=FIELDS).json()['status'] == 'ready'
        receipt = post(client, second, 'confirm', 1).json()['receipt']
        assert receipt['status'] == 'existing' and receipt['objectId'] == 17
        assert len(target.received) == 1


def test_invalidated_and_rejected_method_receipts_stay_visible_after_confirmation(tmp_path):
    target = Target()
    url = f'{ROOT}/drafts/{uuid4()}'
    with client_for(tmp_path, target) as client:
        assert client.post(url, headers=AUTH, json=FIELDS).json()['status'] == 'ready'
        target.spec.append({'ID': 99, 'name': 'Extension', 'type': 'str', 'mandatory': False})
        revised = post(client, url, 'confirm', 1).json()
        assert revised['version'] == 2
        blocked = revised['previousReceipts'][0]
        assert blocked['status'] == 'blocked' and revised['receipt'] is None
        assert '合成记录核对' in client.get(blocked['reportUrl'], headers=AUTH).text
        assert not target.received

        target.register_status = 403
        rejected = post(client, url, 'confirm', 2).json()['receipt']
        assert rejected['status'] == 'rejected'
        recovered = post(client, url, 'recheck', 2).json()
        assert recovered['version'] == 3 and recovered['status'] == 'ready'
        assert recovered['previousReceipts'] == [blocked, rejected]

        target.register_status = None
        final = post(client, url, 'confirm', 3).json()
        assert final['receipt']['status'] == 'verified'
        assert final['issues'] == [] and final['previousReceipts'] == [blocked, rejected]
        assert client.get(url, headers=AUTH).json() == final


@pytest.mark.skipif(os.name != 'nt', reason='The same-host GPCS preview uses the Windows timestamp range')
@pytest.mark.parametrize('date', ['1960-01-01', '9999-12-31'])
def test_local_platform_date_limits_are_reported_before_method_registration(tmp_path, date):
    target = Target()
    url = f'{ROOT}/drafts/{uuid4()}'
    with client_for(tmp_path, target) as client:
        draft = client.post(url, headers=AUTH, json={**FIELDS, 'date': date}).json()
        assert draft['status'] == 'needs_review'
        assert draft['issues'][0]['location'] == 'date'
        assert post(client, url, 'confirm', 1).json() == draft
        assert not target.received


def test_method_only_flag_requires_private_upload_config_and_leaves_experiment_routes_unavailable(tmp_path,
                                                                                               monkeypatch):
    target = Target()
    monkeypatch.setenv('GPCS_ASSISTANT_UPLOAD_ENTRY_TYPES', '["method"]')
    with pytest.raises(ValueError, match='Enabled uploads'):
        Settings(_env_file=None)
    config = Settings(_env_file=None, upload_url='http://127.0.0.1:8251/', upload_directory=tmp_path,
                      upload_origin=ORIGIN, upload_token=TOKEN, upload_target_label='方法测试库')
    transport = httpx.MockTransport(target)
    url = f'{ROOT}/drafts/{uuid4()}'
    with TestClient(create_app(config, upload_transport=transport)) as client:
        assert client.get('/assistant/experiment-uploads').json() == {'available': False}
        assert client.get('/assistant/experiment-uploads', headers=AUTH).json() == {
            'available': True, 'targetLabel': '方法测试库', 'draftsAvailable': False, 'entryTypes': ['method'],
            'experimentAvailable': False,
        }
        assert client.post(f'/assistant/experiment-uploads/{uuid4()}', headers=AUTH).status_code == 404
        assert client.post(url, headers=AUTH, json=FIELDS).json()['status'] == 'ready'
        openapi = client.get('/openapi.json').raise_for_status().json()
        request = openapi['paths'][f'{ROOT}/drafts/{{draft_id}}']['post']['requestBody']
        assert request['content']['application/json']['schema']['properties']['operations']['items'] == {
            '$ref': '#/components/schemas/MethodStep',
        }
        assert set(openapi['components']['schemas']['MethodStep']['properties']) == {'name', 'description'}
    monkeypatch.delenv('GPCS_ASSISTANT_UPLOAD_ENTRY_TYPES')
    disabled = Settings(_env_file=None, upload_origin=ORIGIN, upload_token=TOKEN)
    with TestClient(create_app(disabled, upload_transport=transport)) as client:
        assert client.get('/assistant/experiment-uploads', headers=AUTH).json() == {'available': False}
        assert client.post(url, headers=AUTH, json=FIELDS).status_code == 404
    assert not target.received


def test_input_boundaries_stay_in_review_until_fixed(tmp_path):
    target = Target()
    url = f'{ROOT}/drafts/{uuid4()}'
    invalid = {'name': 'a=b', 'author': '[123]', 'date': '2026-02-29', 'operations': []}
    with client_for(tmp_path, target, max_request_bytes=1024) as client:
        assert client.post(url, headers=AUTH, json={**FIELDS, 'author': None}).status_code == 422
        assert client.post(url, headers=AUTH, json={**FIELDS, 'unsupported': True}).status_code == 422
        assert client.post(url, headers=AUTH, json={**FIELDS, 'name': 'Long' * 300}).status_code == 413
        response = client.post(url, headers=AUTH, json=invalid).raise_for_status().json()
        assert response['status'] == 'needs_review'
        assert {issue['location'] for issue in response['issues']} == {'name', 'author', 'date', 'operations'}
        assert post(client, url, 'confirm', 1).json() == response
        changed = post(client, url, 'edit', 1, **FIELDS).raise_for_status().json()
        assert changed['version'] == 2 and changed['status'] == 'ready'
        assert post(client, url, 'edit', 1, **FIELDS).status_code == 409
        assert client.post(url, headers=AUTH, json=invalid).json() == changed
        assert client.post(url, headers=AUTH, json=FIELDS).status_code == 409
    assert not target.received


@pytest.mark.parametrize('change', [
    'no_input', 'missing_reference', 'unknown_required', 'duplicate', 'new_optional', 'wrong_type', 'wrong_required',
])
def test_target_spec_change_requires_confirming_a_new_revision(tmp_path, change):
    target = Target()
    url = f'{ROOT}/drafts/{uuid4()}'
    with client_for(tmp_path, target) as client:
        assert client.post(url, headers=AUTH, json=FIELDS).json()['status'] == 'ready'
        if change == 'no_input':
            target.formats = []
        elif change == 'missing_reference':
            target.spec.pop()
        elif change == 'duplicate':
            target.spec.append(dict(target.spec[0]))
        elif change == 'wrong_type':
            target.spec[0]['type'] = 'int'
        elif change == 'wrong_required':
            target.spec[1]['mandatory'] = False
        else:
            target.spec.append({'ID': 99, 'name': 'Extension', 'type': 'str', 'mandatory': change == 'unknown_required'})
        revision = post(client, url, 'confirm', 1).raise_for_status().json()
        assert revision['status'] == ('ready' if change == 'new_optional' else 'needs_review')
        assert revision['version'] == 2 and revision['receipt'] is None
        assert revision['issues'][0]['code'] == 'preflight_changed'
        assert post(client, url, 'confirm', 1).status_code == 409
    assert not target.received


def test_contract_is_rechecked_after_the_catalog_before_the_first_post(tmp_path):
    target = Target()

    def switch_contract(request):
        if request.url.path == '/method/view':
            target.spec.remove(target.spec[3])
        return target(request)

    url = f'{ROOT}/drafts/{uuid4()}'
    with client_for(tmp_path, switch_contract) as client:
        assert client.post(url, headers=AUTH, json=FIELDS).json()['status'] == 'ready'
        result = post(client, url, 'confirm', 1).raise_for_status().json()
        assert result['version'] == 2 and result['status'] == 'needs_review'
        assert result['issues'][0]['code'] == 'preflight_changed' and result['receipt'] is None
    assert not target.received


def test_localized_spec_names_do_not_invalidate_confirmation(tmp_path):
    target = Target()
    url = f'{ROOT}/drafts/{uuid4()}'
    with client_for(tmp_path, target) as client:
        assert client.post(url, headers=AUTH, json=FIELDS).json()['status'] == 'ready'
        target.spec[0]['name'] = '方法名称'
        result = post(client, url, 'confirm', 1).raise_for_status().json()
        assert result['version'] == 1 and result['receipt']['status'] == 'verified'


def test_positive_id_is_durable_during_missing_detail_and_mismatches_remain_recheckable(tmp_path):
    target = Target()
    target.detail_status = 404
    url = f'{ROOT}/drafts/{uuid4()}'
    with client_for(tmp_path, target) as client:
        client.post(url, headers=AUTH, json=FIELDS).raise_for_status()
        pending = post(client, url, 'confirm', 1).raise_for_status().json()
        assert pending['receipt']['objectId'] == 17 and pending['receipt']['status'] == 'awaiting_readback'
    target.detail_status = None
    target.records[17]['references'] = [{'ID': 9}]
    with client_for(tmp_path, target) as client:
        assert client.get(url, headers=AUTH).json() == pending
        mismatch = post(client, url, 'recheck', 1).raise_for_status().json()
        assert mismatch['receipt']['objectId'] == 17 and mismatch['receipt']['status'] == 'mismatch'
        assert mismatch['issues'][0]['location'] == 'references'
        target.records[17]['references'] = []
        recovered = post(client, url, 'recheck', 1).raise_for_status().json()
        assert recovered['receipt']['objectId'] == 17 and recovered['receipt']['status'] == 'verified'
    assert target.detail_requests == [17, 17, 17]
    assert len(target.received) == 1


def test_lost_write_response_reconciles_unknown_origin_without_a_second_post(tmp_path):
    target = Target()
    target.lose_response = True
    url = f'{ROOT}/drafts/{uuid4()}'
    with client_for(tmp_path, target) as client:
        client.post(url, headers=AUTH, json=FIELDS).raise_for_status()
        pending = post(client, url, 'confirm', 1).raise_for_status().json()
        assert pending['receipt']['objectId'] is None and pending['receipt']['status'] == 'uncertain'
    with client_for(tmp_path, target) as client:
        assert client.get(url, headers=AUTH).json() == pending
        reconciled = post(client, url, 'recheck', 1).raise_for_status().json()
        assert reconciled['receipt']['objectId'] == 17 and reconciled['receipt']['status'] == 'existing'
        assert reconciled['receipt']['requestId'] == pending['receipt']['requestId']
        assert '登记来源未确认' in client.get(reconciled['receipt']['reportUrl'], headers=AUTH).text
        assert post(client, url, 'recheck', 1).json()['receipt']['status'] == 'existing'
    assert len(target.received) == 1


def test_interrupted_prewrite_check_can_resume_the_bound_version_after_restart(tmp_path):
    target = Target()
    url = f'{ROOT}/drafts/{uuid4()}'

    async def interrupted_target(request):
        if request.url.path == '/method/view':
            raise asyncio.CancelledError
        return target(request)

    with client_for(tmp_path, interrupted_target) as client:
        assert client.post(url, headers=AUTH, json=FIELDS).json()['status'] == 'ready'
        with pytest.raises((asyncio.CancelledError, CancelledError)):
            post(client, url, 'confirm', 1)
        frozen = client.get(url, headers=AUTH).raise_for_status().json()
        assert frozen['version'] == 1 and frozen['status'] == 'confirmed' and frozen['receipt'] is None
    assert not target.received

    with client_for(tmp_path, target) as client:
        assert client.get(url, headers=AUTH).json() == frozen
        resumed = post(client, url, 'confirm', 1).raise_for_status().json()
        assert resumed['receipt']['objectId'] == 17 and resumed['receipt']['status'] == 'verified'
        assert post(client, url, 'confirm', 1).json() == resumed
    assert len(target.received) == 1


def test_catalog_can_associate_one_equivalent_among_same_name_methods_without_post(tmp_path):
    target = Target()
    target.records[6] = {'ID': 6, **EXPECTED, 'author': 'Other reviewer', 'references': []}
    target.records[17] = {'ID': 17, **EXPECTED, 'references': []}
    url = f'{ROOT}/drafts/{uuid4()}'
    with client_for(tmp_path, target) as client:
        client.post(url, headers=AUTH, json=FIELDS).raise_for_status()
        result = post(client, url, 'confirm', 1).raise_for_status().json()
        assert result['receipt']['objectId'] == 17 and result['receipt']['status'] == 'existing'
    assert target.detail_requests == [6, 17]
    assert not target.received


@pytest.mark.parametrize(('upstream_status', 'response', 'expected'), [
    (400, None, 'rejected'), (401, None, 'rejected'), (403, None, 'rejected'), (422, None, 'rejected'),
    (200, {'methodID': 0, 'message': 'missing method name'}, 'rejected'),
    (500, None, 'uncertain'), (200, {'methodID': True}, 'uncertain'), (200, {}, 'uncertain'),
])
def test_only_explicit_rejection_releases_the_name(tmp_path, upstream_status, response, expected):
    target = Target()
    target.register_status = upstream_status if upstream_status != 200 else None
    target.register_result = response
    url = f'{ROOT}/drafts/{uuid4()}'
    with client_for(tmp_path, target) as client:
        client.post(url, headers=AUTH, json=FIELDS).raise_for_status()
        initial = post(client, url, 'confirm', 1).raise_for_status().json()
        assert initial['receipt']['status'] == expected and initial['receipt']['objectId'] is None
        if response and 'message' in response:
            assert initial['issues'][0]['detail'] == response['message']
        reattempt = post(client, url, 'confirm', 1).raise_for_status().json()
        assert reattempt['receipt']['requestId'] == initial['receipt']['requestId']
        if expected == 'uncertain':
            assert reattempt['issues'][0]['code'] == 'no_catalog_match'
        assert len(target.received) == 1
        second = f'{ROOT}/drafts/{uuid4()}'
        client.post(second, headers=AUTH, json=FIELDS).raise_for_status()
        result = post(client, second, 'confirm', 1).raise_for_status().json()
        assert result['receipt']['status'] == ('rejected' if expected == 'rejected' else 'reservation_conflict')


def test_name_reservation_and_receipts_are_scoped_during_parallel_confirmation(tmp_path):
    target = Target()
    entered = Event()
    release = Event()

    async def gated_target(request):
        if request.url.path == '/method/register':
            entered.set()
            assert await asyncio.to_thread(release.wait, 5)
        return target(request)

    first = f'{ROOT}/drafts/{uuid4()}'
    second = f'{ROOT}/drafts/{uuid4()}'
    with (client_for(tmp_path, gated_target) as alice,
          client_for(tmp_path, gated_target, operator='colleague') as bob,
          client_for(tmp_path, gated_target, scope='another-target') as other_target,
          ThreadPoolExecutor(max_workers=1) as workers):
        alice.post(first, headers=AUTH, json=FIELDS).raise_for_status()
        bob.post(second, headers=AUTH, json=FIELDS).raise_for_status()
        pending = workers.submit(post, alice, first, 'confirm', 1)
        try:
            assert entered.wait(5)
            active = alice.get(first, headers=AUTH).raise_for_status().json()
            assert active['receipt']['status'] == 'uncertain'
            for unrelated in (bob, other_target):
                assert unrelated.get(first, headers=AUTH).status_code == 404
                assert unrelated.get(active['receipt']['reportUrl'], headers=AUTH).status_code == 404
            blocked = post(bob, second, 'confirm', 1).raise_for_status().json()
            assert blocked['receipt']['status'] == 'reservation_conflict'
            assert blocked['receipt']['objectId'] is None
            assert post(alice, first, 'confirm', 1).json() == active
        finally:
            release.set()
        assert pending.result(5).json()['receipt']['status'] == 'verified'
    assert len(target.received) == 1


@pytest.mark.parametrize(('kind', 'expected'), [
    ('name_mismatch', 'same_name_conflict'), ('two_matches', 'same_name_conflict'),
    ('candidate_limit', 'catalog_candidate_limit'), ('page_limit', 'catalog_page_limit'),
    ('incomplete', 'catalog_changed'), ('detail_unavailable', 'target_http_error'),
])
def test_incomplete_or_conflicting_catalog_never_allows_registration(tmp_path, kind, expected):
    target = Target()
    minimum = {'ID': 17, **EXPECTED, 'references': []}
    target.records[17] = minimum
    if kind == 'name_mismatch':
        target.records[17] = {**minimum, 'date': '2026-12-02'}
    elif kind in ('two_matches', 'candidate_limit'):
        target.records[18] = {**minimum, 'ID': 18}
    elif kind == 'page_limit':
        target.records.update({i: {**minimum, 'ID': i, 'name': f'Test {i}'} for i in range(201, 301)})
    elif kind == 'incomplete':
        target.catalog_pages[1] = {'pagination': {'pageIndex': 1, 'pageCount': 1, 'itemCount': 2}, 'items': [minimum]}
    elif kind == 'detail_unavailable':
        target.detail_status = 503
    url = f'{ROOT}/drafts/{uuid4()}'
    with client_for(tmp_path, target, max_candidates=1 if kind == 'candidate_limit' else 3, max_pages=1) as client:
        client.post(url, headers=AUTH, json=FIELDS).raise_for_status()
        result = post(client, url, 'confirm', 1).raise_for_status().json()
        assert result['receipt']['status'] == 'blocked'
        assert result['issues'][0]['code'] == expected
    assert not target.received
