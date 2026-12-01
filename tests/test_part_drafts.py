import hashlib
import json
import sqlite3
from contextlib import asynccontextmanager, closing
from email import policy
from email.parser import BytesParser
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from assistant.App import create_app
from assistant.Settings import Settings
from assistant.application.upload.PartDrafts import PartDrafts
from assistant.contracts.Part import PartNameApproval
from assistant.infrastructure.PartClient import PartClient
from assistant.infrastructure.PartDraftStore import PartDraftStore
from assistant.service.PartRoutes import register_part_routes


ROOT = '/assistant/experiment-uploads/parts'
ORIGIN = 'http://127.0.0.1:5233'
TOKEN = 'test-part-token-for-the-trusted-proxy'
AUTH = {'X-GPCS-Upload-Token': TOKEN, 'Origin': ORIGIN}
FIELDS = {'name': 'Synthetic File Intake Part', 'functionality': 'RBS', 'note': 'Metadata readback test'}
FILE_NAME = 'synthetic-part.gbk'
SOURCE = (
    b'LOCUS       SYNTHETIC                  8 bp    DNA              UNK 01-JAN-1980\r\n'
    b'DEFINITION  Inert file-format fixture.\r\n'
    b'FEATURES             Location/Qualifiers\r\n'
    b'     misc_feature    1..8\r\n'
    b'                     /label="Synthetic File Intake Part"\r\n'
    b'ORIGIN\r\n        1 nnnnnnnn\r\n//\r\n'
)
ORIGINAL = {
    'uploadID': '1234567890abcdef1234567890abcdef', 'filename': FILE_NAME, 'format': 'genbank',
    'size': len(SOURCE), 'sha256': hashlib.sha256(SOURCE).hexdigest(), 'uploadedAt': '2026-12-01T10:00:00Z',
}
APPROVAL = {key: FIELDS[key] for key in ('name', 'functionality')} | {
    'sha256': ORIGINAL['sha256'], 'reference': 'Synthetic approved intake fixture',
}


class Target:
    def __init__(self):
        self.received = []
        self.records = {}
        self.archived = SOURCE
        self.original = dict(ORIGINAL)
        self.lose_response = False
        self.registration_status = None
        self.download_status = None
        self.download_requests = 0
        self.detail_requests = []
        self.spec = [
            {'ID': identity, 'type': kind, 'mandatory': required, 'name': str(identity), 'default': default}
            for identity, kind, required, default in [
                (1, 'str', True, ''), (2, 'str', False, 'label'), (3, 'str', True, ''),
                (4, 'int', False, 0), (5, 'int', False, 0), (6, 'int', False, None),
                (7, 'bool', False, True), (8, 'str', False, ''), (9, 'str', False, ''),
            ]
        ]

    def __call__(self, request):
        path = request.url.path
        if path == '/part/specs/file':
            return httpx.Response(200, json={'fileFormats': [{
                'name': 'Genbank', 'multipleFiles': False, 'defaultSuffixes': ['.gb'], 'acceptedSuffixes': [['.gb', '.gbk']],
            }]})
        if path == '/part/specs/metadata/Genbank':
            return httpx.Response(200, json=self.spec)
        if path == '/part/view':
            assert request.url.params['sortBy'] == 'ID'
            return httpx.Response(200, json={
                'pagination': {'pageIndex': 1, 'pageCount': int(bool(self.records)), 'itemCount': len(self.records)},
                'items': sorted(self.records.values(), key=lambda detail: detail['ID']),
            })
        if path == '/part/register':
            assert request.method == 'POST'
            prefix = f"Content-Type: {request.headers['Content-Type']}\r\n\r\n".encode()
            form = {part.get_param('name', header='Content-Disposition'): part
                    for part in BytesParser(policy=policy.default).parsebytes(prefix + request.content).iter_parts()}
            assert set(form) == {'data', 'files'}
            assert form['data'].get_filename() is None
            self.received.append((json.loads(form['data'].get_payload(decode=True)),
                                  form['files'].get_filename(), form['files'].get_payload(decode=True)))
            if self.registration_status:
                return httpx.Response(self.registration_status)
            self.records[31] = {'ID': 31, **FIELDS, 'references': [], 'sourceFiles': [dict(ORIGINAL)]}
            if self.lose_response:
                raise httpx.ReadError('response lost', request=request)
            return httpx.Response(200, json={'partID': 31, 'message': ''})
        if path.startswith('/part/detail/'):
            identity = int(path.rsplit('/', 1)[-1])
            self.detail_requests.append(identity)
            record = self.records.get(identity)
            return httpx.Response(200, json=record) if record else httpx.Response(404)
        if path == '/part/31/originals':
            return httpx.Response(200, json={'items': [self.original]})
        if path == f"/part/31/originals/{ORIGINAL['uploadID']}/download":
            self.download_requests += 1
            if self.download_status:
                return httpx.Response(self.download_status)
            return httpx.Response(200, content=self.archived, headers={'Content-Type': 'application/octet-stream'})
        raise AssertionError(path)


def client_for(directory, target, *, operator='test-operator', scope='test-target', file_bytes=1024 * 1024,
               approvals=(APPROVAL,)):
    config = Settings(_env_file=None, upload_token=TOKEN, upload_origin=ORIGIN, upload_max_bytes=file_bytes)
    http = httpx.AsyncClient(base_url='http://gpcs.test/', transport=httpx.MockTransport(target))
    parts = PartDrafts(PartClient(http, config.response_bytes, config.upload_max_bytes,
                                  config.upload_catalog_pages, config.upload_objects),
                       PartDraftStore(directory, scope, operator), '惰性文件测试库', deadline=5,
                       name_approvals=[PartNameApproval.model_validate(approval) for approval in approvals])

    @asynccontextmanager
    async def lifespan(_):
        async with http:
            yield

    app = FastAPI(lifespan=lifespan)
    register_part_routes(app, config, parts)
    return TestClient(app)


def create(client, url, *, source=SOURCE, fields=FIELDS, name=FILE_NAME):
    return client.post(url, headers=AUTH, files={'file': (name, source)}, data={'data': json.dumps(fields)})


def action(client, url, operation, version, **fields):
    return client.post(f'{url}/{operation}', headers=AUTH, json={'version': version, **fields})


def test_part_preserves_original_and_verifies_linked_download_once_across_restarts(tmp_path):
    target = Target()
    draft_url = f'{ROOT}/drafts/{uuid4()}'
    with client_for(tmp_path, target) as client:
        draft = create(client, draft_url).raise_for_status().json()
        assert draft['status'] == 'ready' and draft['version'] == 1
        assert draft['fields'] == FIELDS and draft['receipt'] is None
        assert draft['source'] == {
            'fileName': FILE_NAME, 'size': len(SOURCE), 'sha256': ORIGINAL['sha256'],
            'matchedLabel': FIELDS['name'],
        }
        assert not target.received
        confirmed = action(client, draft_url, 'confirm', 1).raise_for_status().json()
        receipt = confirmed['receipt']
        assert receipt['status'] == 'verified' and receipt['objectId'] == 31
        report = client.get(receipt['reportUrl'], headers=AUTH).raise_for_status().text
        assert ORIGINAL['sha256'] in report and FILE_NAME in report and '/part/31' in report
        assert 'Synthetic approved intake fixture' in report and '原核非CDS元件俗名命名规范 V1.0' in report
        assert client.get(receipt['reportUrl']).status_code == 404
    with client_for(tmp_path, target) as client:
        assert client.get(draft_url, headers=AUTH).json() == confirmed
        assert action(client, draft_url, 'confirm', 1).json() == confirmed
    assert target.received == [({
        'fileType': 'Genbank',
        'metadata': [
            {'ID': 1, 'value': FIELDS['name']}, {'ID': 2, 'value': 'label'}, {'ID': 3, 'value': 'RBS'},
            {'ID': 4, 'value': 0}, {'ID': 5, 'value': 0}, {'ID': 6, 'value': None},
            {'ID': 7, 'value': True}, {'ID': 8, 'value': FIELDS['note']}, {'ID': 9, 'value': ''},
        ],
    }, FILE_NAME, SOURCE)]
    assert target.download_requests == 1


def test_label_mismatch_requires_a_reviewed_new_revision_and_original_is_immutable(tmp_path):
    target = Target()
    url = f'{ROOT}/drafts/{uuid4()}'
    fields = {**FIELDS, 'name': 'Incorrect label'}
    with client_for(tmp_path, target) as client:
        initial = create(client, url, fields=fields).raise_for_status().json()
        assert initial['status'] == 'needs_review' and initial['source']['matchedLabel'] is None
        assert initial['issues'][0]['code'] == 'source_label_missing'
        assert action(client, url, 'confirm', 1).json() == initial
        repaired = action(client, url, 'edit', 1, **FIELDS).raise_for_status().json()
        assert repaired['version'] == 2 and repaired['status'] == 'ready'
        assert repaired['source']['matchedLabel'] == FIELDS['name']
        assert repaired['source']['sha256'] == initial['source']['sha256']
        assert create(client, url, fields=fields).json() == repaired
        assert create(client, url, fields=fields, source=SOURCE + b'\r\n').status_code == 409
        assert action(client, url, 'confirm', 1).status_code == 409
    assert not target.received


def test_only_the_approved_type_and_file_can_be_confirmed_and_revocation_invalidates_preflight(tmp_path):
    target = Target()
    url = f'{ROOT}/drafts/{uuid4()}'
    with client_for(tmp_path, target) as client:
        changed_source = create(client, f'{ROOT}/drafts/{uuid4()}', source=SOURCE + b'\r\n').json()
        changed_type = create(client, f'{ROOT}/drafts/{uuid4()}', fields={**FIELDS, 'functionality': 'CDS'}).json()
        assert all(draft['status'] == 'needs_review' and draft['issues'][0]['code'] == 'part_name_unapproved'
                   for draft in (changed_source, changed_type))
        assert create(client, url).json()['status'] == 'ready'
    with client_for(tmp_path, target, approvals=()) as client:
        result = action(client, url, 'confirm', 1).json()
        assert result['status'] == 'needs_review' and result['version'] == 2
        assert result['previousReceipts'][0]['status'] == 'blocked'
        assert any(issue['code'] == 'part_name_unapproved' for issue in result['issues'])
    assert not target.received


def test_cds_reserved_approval_does_not_claim_the_non_cds_name_standard(tmp_path):
    target = Target()
    url = f'{ROOT}/drafts/{uuid4()}'
    with client_for(tmp_path, target, approvals=({**APPROVAL, 'functionality': 'CDS'},)) as client:
        assert create(client, url, fields={**FIELDS, 'functionality': 'CDS'}).json()['status'] == 'ready'
        receipt = action(client, url, 'confirm', 1).json()['receipt']
        report = client.get(receipt['reportUrl'], headers=AUTH).text
        assert 'Synthetic approved intake fixture' in report and '不适用' in report
        assert '原核非CDS元件俗名命名规范 V1.0' not in report


@pytest.mark.parametrize(('source', 'issue'), [
    (SOURCE.replace(b'ORIGIN', b'NOT-ORIGIN'), 'unverified_genbank_container'),
    (SOURCE + SOURCE, 'unverified_genbank_container'),
    (SOURCE.replace(b'ORIGIN', b'     misc_feature    1..8\r\n'
                    b'                     /label="Synthetic File Intake Part"\r\nORIGIN'), 'source_label_ambiguous'),
    (SOURCE.replace(b'                     /label=', b'                     /note="line one\r\n'
                    b'                     /label='), 'source_label_missing'),
])
def test_ambiguous_container_labels_do_not_register(tmp_path, source, issue):
    target = Target()
    url = f'{ROOT}/drafts/{uuid4()}'
    with client_for(tmp_path, target) as client:
        result = create(client, url, source=source).raise_for_status().json()
        assert result['status'] == 'needs_review' and result['issues'][0]['code'] == issue
        assert result['source']['matchedLabel'] is None
    assert not target.received


def test_part_point_of_write_rechecks_target_defaults_after_catalog(tmp_path):
    target = Target()

    def changing_target(request):
        if request.url.path == '/part/view':
            target.spec[5]['default'] = 1
        return target(request)

    url = f'{ROOT}/drafts/{uuid4()}'
    with client_for(tmp_path, changing_target) as client:
        assert create(client, url).json()['status'] == 'ready'
        current = action(client, url, 'confirm', 1).raise_for_status().json()
        assert current['status'] == 'needs_review' and current['version'] == 2
        assert {issue['code'] for issue in current['issues']} == {'preflight_changed', 'part_defaults'}
        prior, = current['previousReceipts']
        assert prior['status'] == 'blocked' and prior['objectId'] is None
        assert 'part_defaults' in client.get(prior['reportUrl'], headers=AUTH).raise_for_status().text
        assert action(client, url, 'confirm', 1).status_code == 409
    assert not target.received


def test_lost_response_remains_read_only_and_requires_equivalent_original(tmp_path):
    target = Target()
    target.lose_response = True
    target.archived = b'wrong original'
    url = f'{ROOT}/drafts/{uuid4()}'
    with client_for(tmp_path, target) as client:
        create(client, url).raise_for_status()
        unknown = action(client, url, 'confirm', 1).raise_for_status().json()
        assert unknown['receipt']['status'] == 'uncertain' and unknown['receipt']['objectId'] is None
    with client_for(tmp_path, target) as client:
        assert client.get(url, headers=AUTH).json() == unknown
        uncertain = action(client, url, 'recheck', 1).raise_for_status().json()
        assert uncertain['receipt']['status'] == 'uncertain' and uncertain['receipt']['objectId'] is None
        target.archived = SOURCE
        existing = action(client, url, 'recheck', 1).raise_for_status().json()
        assert existing['receipt']['status'] == 'existing' and existing['receipt']['objectId'] == 31
        assert existing['receipt']['requestId'] == unknown['receipt']['requestId']
        report = client.get(existing['receipt']['reportUrl'], headers=AUTH).raise_for_status().text
        assert '登记来源未确认' in report and 'downloadBytesEqual&quot;: true' in report
        assert action(client, url, 'recheck', 1).json()['receipt']['status'] == 'existing'
    assert len(target.received) == 1


def test_positive_id_is_preserved_while_original_is_unavailable_or_changed(tmp_path):
    target = Target()
    target.download_status = 404
    url = f'{ROOT}/drafts/{uuid4()}'
    with client_for(tmp_path, target) as client:
        create(client, url).raise_for_status()
        waiting = action(client, url, 'confirm', 1).raise_for_status().json()
        assert waiting['receipt']['status'] == 'awaiting_readback' and waiting['receipt']['objectId'] == 31
    with client_for(tmp_path, target) as client:
        assert client.get(url, headers=AUTH).json() == waiting
        target.download_status = None
        target.original['filename'] = 'different.gbk'
        different = action(client, url, 'recheck', 1).raise_for_status().json()
        assert different['receipt']['status'] == 'mismatch' and different['receipt']['objectId'] == 31
        assert different['issues'][0]['code'] == 'original_mismatch'
        assert target.download_requests == 1
        target.original['filename'] = FILE_NAME
        target.archived = b'different bytes'
        different = action(client, url, 'recheck', 1).raise_for_status().json()
        assert different['receipt']['status'] == 'mismatch' and different['receipt']['objectId'] == 31
        target.archived = SOURCE
        verified = action(client, url, 'recheck', 1).raise_for_status().json()
        assert verified['receipt']['status'] == 'verified' and verified['receipt']['objectId'] == 31
    assert target.detail_requests == [31, 31, 31, 31]
    assert len(target.received) == 1


def test_legacy_part_receipt_can_be_rechecked_after_reopening(tmp_path):
    target = Target()
    target.download_status = 404
    url = f'{ROOT}/drafts/{uuid4()}'
    with client_for(tmp_path, target) as client:
        create(client, url).raise_for_status()
        waiting = action(client, url, 'confirm', 1).raise_for_status().json()['receipt']
        assert waiting['status'] == 'awaiting_readback'

    # Before name approvals, the persisted receipt omitted this optional field.
    request_id = waiting['requestId']
    with closing(sqlite3.connect(tmp_path / 'parts.sqlite3')) as connection, connection:
        row = connection.execute('SELECT state FROM part_receipt WHERE request_id=?', (request_id,)).fetchone()
        legacy = json.loads(row[0])
        legacy['frozen'].pop('naming_approval')
        connection.execute('UPDATE part_receipt SET state=? WHERE request_id=?', (json.dumps(legacy), request_id))

    target.download_status = None
    with client_for(tmp_path, target) as client:
        assert client.get(url, headers=AUTH).json()['receipt'] == waiting
        verified = action(client, url, 'recheck', 1).raise_for_status().json()['receipt']
        assert verified['status'] == 'verified' and verified['objectId'] == waiting['objectId']
        assert verified['requestId'] == request_id
    assert len(target.received) == 1


def test_original_is_bounded_and_scoped_to_target_operator_and_origin(tmp_path):
    target = Target()
    target.download_status = 404
    url = f'{ROOT}/drafts/{uuid4()}'
    with client_for(tmp_path, target, file_bytes=1024) as client:
        assert client.post(url, files={'file': (FILE_NAME, SOURCE)}, data={'data': json.dumps(FIELDS)}).status_code == 404
        assert client.post(url, headers={**AUTH, 'Origin': 'http://wrong.test'}, files={'file': (FILE_NAME, SOURCE)},
                           data={'data': json.dumps(FIELDS)}).status_code == 403
        assert create(client, url, source=SOURCE + b'A' * 1024).status_code == 413
        assert create(client, url, name='inert.fasta').status_code == 415
        assert client.post(url, headers=AUTH, files={'file': (FILE_NAME, SOURCE)}).status_code == 400
        assert create(client, url).json()['status'] == 'ready'
        receipt = action(client, url, 'confirm', 1).json()['receipt']
        assert receipt['status'] == 'awaiting_readback'
    with client_for(tmp_path, target, operator='other') as client:
        assert client.get(url, headers=AUTH).status_code == 404
        assert client.get(receipt['reportUrl'], headers=AUTH).status_code == 404
        assert create(client, url).json()['status'] == 'ready'
        conflict = action(client, url, 'confirm', 1).json()['receipt']
        assert conflict['status'] == 'reservation_conflict' and conflict['objectId'] is None
    with client_for(tmp_path, target, scope='other') as client:
        assert client.get(url, headers=AUTH).status_code == 404
        assert client.get(receipt['reportUrl'], headers=AUTH).status_code == 404
    assert len(target.received) == 1


def test_part_only_explicit_setting_enables_its_paths_and_preserves_disabled_surfaces(tmp_path, monkeypatch):
    target = Target()
    monkeypatch.setenv('GPCS_ASSISTANT_UPLOAD_ENTRY_TYPES', '["part"]')
    with pytest.raises(ValueError, match='Enabled uploads'):
        Settings(_env_file=None)
    options = dict(_env_file=None, upload_url='http://127.0.0.1:8251/', upload_directory=tmp_path,
                   upload_origin=ORIGIN, upload_token=TOKEN, upload_target_label='元件隔离库')
    transport = httpx.MockTransport(target)
    url = f'{ROOT}/drafts/{uuid4()}'
    with TestClient(create_app(Settings(**options), upload_transport=transport)) as client:
        assert client.get('/assistant/experiment-uploads').json() == {'available': False}
        assert client.get('/assistant/experiment-uploads', headers=AUTH).json() == {
            'available': True, 'targetLabel': '元件隔离库', 'draftsAvailable': False,
            'entryTypes': ['part'], 'experimentAvailable': False,
        }
        assert client.post(f'/assistant/experiment-uploads/{uuid4()}', headers=AUTH).status_code == 404
        assert client.post(f'/assistant/experiment-uploads/methods/drafts/{uuid4()}', headers=AUTH).status_code == 404
        draft = create(client, url).json()
        assert draft['status'] == 'needs_review'
        assert draft['source']['matchedLabel'] == FIELDS['name']
        assert draft['issues'][0]['code'] == 'part_name_unapproved'
        assert action(client, url, 'confirm', draft['version']).json() == draft
        documented = client.get('/openapi.json').json()['paths'][f'{ROOT}/drafts/{{draft_id}}']['post']['requestBody']
        assert set(documented['content']['multipart/form-data']['schema']['required']) == {'file', 'data'}
    monkeypatch.setenv('GPCS_ASSISTANT_UPLOAD_ENTRY_TYPES', '["method","part"]')
    approvals = tmp_path / 'name-approvals.json'
    approvals.write_text(json.dumps([APPROVAL]), encoding='utf-8')
    monkeypatch.setenv('GPCS_ASSISTANT_UPLOAD_PART_NAME_APPROVALS', str(approvals))
    with TestClient(create_app(Settings(**options), upload_transport=transport)) as client:
        assert client.get('/assistant/experiment-uploads', headers=AUTH).json()['entryTypes'] == ['method', 'part']
        assert create(client, f'{ROOT}/drafts/{uuid4()}').json()['status'] == 'ready'
    monkeypatch.setenv('GPCS_ASSISTANT_UPLOAD_ENTRY_TYPES', '["part","part"]')
    with pytest.raises(ValueError, match='unique'):
        Settings(**options)
    assert not target.received


def test_authoritative_readback_allows_an_independent_equivalent_draft_without_duplicate(tmp_path):
    target = Target()
    first = f'{ROOT}/drafts/{uuid4()}'
    second = f'{ROOT}/drafts/{uuid4()}'
    with client_for(tmp_path, target) as client:
        create(client, first).raise_for_status()
        verified = action(client, first, 'confirm', 1).raise_for_status().json()['receipt']
        assert verified['status'] == 'verified'
        create(client, second).raise_for_status()
        existing = action(client, second, 'confirm', 1).raise_for_status().json()['receipt']
        assert existing['status'] == 'existing' and existing['objectId'] == verified['objectId']
        assert existing['requestId'] != verified['requestId']
    assert len(target.received) == 1
    assert target.download_requests == 2


def test_rejection_archives_the_report_and_rechecks_without_a_write(tmp_path):
    target = Target()
    target.registration_status = 403
    url = f'{ROOT}/drafts/{uuid4()}'
    with client_for(tmp_path, target) as client:
        create(client, url).raise_for_status()
        rejected = action(client, url, 'confirm', 1).raise_for_status().json()['receipt']
        assert rejected['status'] == 'rejected'
        target.registration_status = None
        reopened = action(client, url, 'recheck', 1).raise_for_status().json()
        assert reopened['version'] == 2 and reopened['status'] == 'ready' and reopened['receipt'] is None
        assert reopened['previousReceipts'] == [rejected] and len(target.received) == 1
        assert client.get(rejected['reportUrl'], headers=AUTH).status_code == 200
    with client_for(tmp_path, target) as client:
        assert client.get(url, headers=AUTH).json() == reopened
        accepted = action(client, url, 'confirm', 2).raise_for_status().json()
        assert accepted['receipt']['status'] == 'verified'
        assert accepted['previousReceipts'] == [rejected]
    assert len(target.received) == 2


def test_catalog_recovery_of_unknown_write_keeps_name_reserved(tmp_path):
    target = Target()
    target.lose_response = True
    first = f'{ROOT}/drafts/{uuid4()}'
    second = f'{ROOT}/drafts/{uuid4()}'
    with client_for(tmp_path, target) as client:
        create(client, first).raise_for_status()
        assert action(client, first, 'confirm', 1).json()['receipt']['status'] == 'uncertain'
        assert action(client, first, 'recheck', 1).json()['receipt']['status'] == 'existing'
        create(client, second).raise_for_status()
        conflict = action(client, second, 'confirm', 1).json()['receipt']
        assert conflict['status'] == 'reservation_conflict'
        reopened = action(client, second, 'recheck', 1).raise_for_status().json()
        assert reopened['version'] == 2 and reopened['status'] == 'ready'
        assert reopened['previousReceipts'] == [conflict]
        assert action(client, second, 'confirm', 2).json()['receipt']['status'] == 'reservation_conflict'
    assert len(target.received) == 1
