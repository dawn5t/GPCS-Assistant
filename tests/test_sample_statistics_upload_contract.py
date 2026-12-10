"""Behavioral tests for Assistant sample statistics upload contract preflight, batch binding, and advisories."""

import csv
from io import StringIO
import json
import sqlite3
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from assistant.Settings import Settings
from assistant.application.upload.BatchObjects import BatchObjects, ObjectDrafts
from assistant.application.upload.BatchPlanning import BatchPlanning
from assistant.application.upload.BatchRegistration import BatchRegistration
from assistant.application.upload.ExperimentDrafts import ExperimentDrafts
from assistant.application.upload.ExperimentInput import prepare_experiment
from assistant.application.upload.ExperimentReferences import ExperimentReferences
from assistant.application.upload.ExperimentUpload import ExperimentUpload
from assistant.contracts.Batch import BatchPrepare
from assistant.contracts.Upload import UploadProfile
from assistant.infrastructure.BatchStore import BatchLimits, BatchStore
from assistant.infrastructure.DraftStore import Draft, DraftStore
from assistant.infrastructure.UploadReceipt import Receipt, UploadReceipts
from assistant.service.BatchRoutes import register_batch_routes
from assistant.service.UploadReport import render_report
from assistant.service.UploadRoutes import register_upload_routes


def _csv_bytes(header: list[str], rows: list[list[object]]) -> bytes:
    buf = StringIO()
    csv.writer(buf).writerows([header, *rows])
    return buf.getvalue().encode('utf-8')


def _contract_profile(**overrides) -> UploadProfile:
    base = {
        'key': 'ecoli-rru-contract',
        'targetLabel': 'Isolated Preview',
        'name': 'E. coli RRU characterization',
        'date': '2026-12-01',
        'author': 'Tester',
        'method': {'id': 9, 'name': 'Plate reader'},
        'contexts': {'MG1655': {'id': 675, 'name': 'MG1655'}},
        'parts': {
            'Ra005': {'id': 706, 'name': 'Ra005'},
            'PLlac': {'id': 701, 'name': 'PLlac-O1'},
        },
        'partColumns': ['Part'],
        'measures': {'RRU': 'RRU'},
        'recordConditions': {
            'BiologicalReplicate': '',
            'SampleQC': None,
            'QCReason': None,
            'Medium': None,
            'Time': 'h',
        },
        'globalConditions': {'ReplicateBasis': None},
    }
    base.update(overrides)
    return UploadProfile.model_validate(base)


def test_contract_column_placement_units_control_chars_and_qcreason_roundtrip():
    # 1. Row-only columns in globalConditions & global-only StrengthMetrics in recordConditions -> invalid_contract_column at header
    bad_global = _contract_profile(
        recordConditions={'SampleQC': None, 'StrengthMetrics': None, 'Medium': None},
        globalConditions={'ReplicateBasis': None, 'BiologicalReplicate': '', 'TargetPartID': '', 'QCReason': None, 'ReplicateGroup': None},
    )
    header = bad_global.columns
    row = ['R1', 'S1', 'MG1655', 'Ra005', '0.5', 'pass', 'RRU', 'M9', 'biological', '1', '706', '', 'blkA', 'include']
    prepared = prepare_experiment('bad.csv', _csv_bytes(header, [row]), bad_global, 10)
    assert not prepared.csv
    invalid_codes = {(i.location, i.code) for i in prepared.issues}
    assert ('CSV!7:1', 'invalid_contract_column') in invalid_codes  # StrengthMetrics in recordConditions
    assert ('CSV!10:1', 'invalid_contract_column') in invalid_codes  # BiologicalReplicate in globalConditions
    assert ('CSV!11:1', 'invalid_contract_column') in invalid_codes  # TargetPartID in globalConditions
    assert ('CSV!12:1', 'invalid_contract_column') in invalid_codes  # QCReason in globalConditions
    assert ('CSV!13:1', 'invalid_contract_column') in invalid_codes  # ReplicateGroup in globalConditions

    # 2. Bad units on BiologicalReplicate ('h') or SampleQC ('') -> invalid_contract_column at header
    bad_units = _contract_profile(
        recordConditions={'BiologicalReplicate': 'h', 'SampleQC': '', 'Medium': None},
        globalConditions={'ReplicateBasis': None},
    )
    prepared_units = prepare_experiment(
        'units.csv',
        _csv_bytes(bad_units.columns, [['R1', 'S1', 'MG1655', 'Ra005', '0.5', '1 h', 'pass', 'M9', 'biological', 'include']]),
        bad_units, 10,
    )
    assert {(i.location, i.code) for i in prepared_units.issues} >= {
        ('CSV!6:1', 'invalid_contract_column'),
        ('CSV!7:1', 'invalid_contract_column'),
    }

    # 3. Valid contract table with pass + empty QCReason, exclude:<reason> + empty QCReason, fail + reason, and SourceQC exclude
    prof = _contract_profile()
    rows = [
        ['R1', 'S1', 'MG1655', 'Ra005', '0.1', '1', 'pass', '', 'M9', '5 h', 'biological', 'include'],
        ['R2', 'S2', 'MG1655', 'Ra005', '0.2', '2', 'exclude:outlier_growth', '', 'M9', '5 h', 'biological', 'include'],
        ['R3', 'S3', 'MG1655', 'Ra005', '0.3', '3', 'fail', 'low_events', 'M9', '5 h', 'biological', 'include'],
        ['R4', 'S4', 'MG1655', 'Ra005', '', '4', 'pass', '', 'M9', '5 h', 'biological', 'exclude:source_missing'],
    ]
    ok = prepare_experiment('ok.csv', _csv_bytes(prof.columns, rows), prof, 10)
    assert ok.issues == []
    assert len(ok.expected.records) == 3
    assert len(ok.exclusions) == 1
    assert ok.sample_statistics_advisories == []
    qcreasons = [next(q.value for q in rec.environment if q.name == 'QCReason') for rec in ok.expected.records]
    assert qcreasons == ['', '', 'low_events']

    # 4. pass + non-empty QCReason -> conflicting_sample_qc; tab before strip -> rejected; float BiologicalReplicate -> rejected
    bad_rows = [
        ['R1', 'S1', 'MG1655', 'Ra005', '0.1', '1.5', 'pass', 'suspicious', 'M9', '5 h', 'biological', 'include'],
        ['R2', 'S2', 'MG1655', 'Ra005', '0.2', '2', 'pass\t', '', 'M9', '5 h', 'biological', 'include'],
        ['R3', 'S3', 'MG1655', 'Ra005', '0.3', '0', 'exclude:', '', 'M9', '5 h', 'biological', 'include'],
    ]
    bad = prepare_experiment('bad_vals.csv', _csv_bytes(prof.columns, bad_rows), prof, 10)
    codes = {i.code for i in bad.issues}
    assert 'conflicting_sample_qc' in codes
    assert 'invalid_value' in codes
    assert any(i.location == 'CSV!7:3' for i in bad.issues)  # trailing \t caught before strip


def test_target_part_id_resolution_blank_controls_unknown_part_dedup_and_placeholder_guard():
    prof = _contract_profile(
        partColumns=['Promoter', 'RBS'],
        recordConditions={
            'BiologicalReplicate': '',
            'SampleQC': None,
            'TargetPartID': '',
            'Medium': None,
        },
    )
    # 1. Multi-part alias + numeric existing ID + blank control row (all partColumns empty) + single-part row with empty TargetPartID
    rows = [
        ['R1', 'S1', 'MG1655', 'PLlac', 'Ra005', '0.1', '1', 'pass', 'Ra005', 'M9', 'biological', 'include'],
        ['R2', 'S2', 'MG1655', 'PLlac', 'Ra005', '0.2', '2', 'pass', '706', 'M9', 'biological', 'include'],
        ['R3', 'CTRL', 'MG1655', '', '', '0.01', '1', 'pass', '', 'M9', 'biological', 'include'],
        ['R4', 'SP1', 'MG1655', 'Ra005', '', '0.4', '1', 'pass', '', 'M9', 'biological', 'include'],
    ]
    ok = prepare_experiment('multi.csv', _csv_bytes(prof.columns, rows), prof, 10)
    assert ok.issues == []
    parsed_csv = list(csv.DictReader(StringIO(ok.csv.decode('utf-8'))))
    assert [r['TargetPartID'] for r in parsed_csv] == ['706', '706', '', '']
    targets = [next(q.value for q in rec.environment if q.name == 'TargetPartID') for rec in ok.expected.records]
    assert targets == [706, 706, '', '']

    # 2. Blank control row with non-empty TargetPartID, and multi-part row with empty TargetPartID -> invalid_target_part_id
    bad_rows = [
        ['R1', 'CTRL', 'MG1655', '', '', '0.01', '1', 'pass', '706', 'M9', 'biological', 'include'],
        ['R2', 'S2', 'MG1655', 'PLlac', 'Ra005', '0.2', '2', 'pass', '', 'M9', 'biological', 'include'],
    ]
    bad = prepare_experiment('bad_tp.csv', _csv_bytes(prof.columns, bad_rows), prof, 10)
    assert [(i.location, i.code) for i in bad.issues] == [
        ('CSV!9:2', 'invalid_target_part_id'),
        ('CSV!9:3', 'invalid_target_part_id'),
    ]

    # 3. Single-table unresolved part alias in partColumns + same alias in TargetPartID must not double-report invalid_target_part_id
    unmapped = prepare_experiment(
        'unmapped.csv',
        _csv_bytes(prof.columns, [['R1', 'S1', 'MG1655', 'PLlac', 'NewRBS', '0.1', '1', 'pass', 'NewRBS', 'M9', 'biological', 'include']]),
        prof, 10,
    )
    assert [i.code for i in unmapped.issues] == ['unknown_part']

    # 4. Placeholder ID numeric collision guard for batch planning
    placeholder_prof = _contract_profile(
        partColumns=['Promoter', 'RBS'],
        parts={'PLlac': {'id': 701, 'name': 'PLlac-O1'}, 'NewRBS': {'id': 1, 'name': 'NewRBS'}},
        recordConditions={'BiologicalReplicate': '', 'SampleQC': None, 'TargetPartID': '', 'Medium': None},
    )
    collision = prepare_experiment(
        'batch.csv',
        _csv_bytes(placeholder_prof.columns, [['R1', 'S1', 'MG1655', 'PLlac', 'NewRBS', '0.1', '1', 'pass', '1', 'M9', 'biological', 'include']]),
        placeholder_prof, 10, placeholder_part_ids=frozenset({1}),
    )
    assert [(i.location, i.code) for i in collision.issues] == [('CSV!9:2', 'invalid_target_part_id')]

    alias_ok = prepare_experiment(
        'batch.csv',
        _csv_bytes(placeholder_prof.columns, [['R1', 'S1', 'MG1655', 'PLlac', 'NewRBS', '0.1', '1', 'pass', 'NewRBS', 'M9', 'biological', 'include']]),
        placeholder_prof, 10, placeholder_part_ids=frozenset({1}),
    )
    assert alias_ok.issues == []


def test_biological_group_uniqueness_checks_duplicates_and_allows_technical_replicates():
    prof = _contract_profile(
        recordConditions={'BiologicalReplicate': '', 'SampleQC': None, 'Medium': None},
        globalConditions={'ReplicateBasis': None},
    )
    # Duplicate sampleID (including excluded row) and duplicate BiologicalReplicate within same comparable group
    rows = [
        ['R1', 'S1', 'MG1655', 'Ra005', '0.1', '1', 'pass', 'M9', 'biological', 'include'],
        ['R2', 'S1', 'MG1655', 'Ra005', '0.2', '2', 'exclude:outlier', 'M9', 'biological', 'include'],
        ['R3', 'S3', 'MG1655', 'Ra005', '0.3', '1', 'pass', 'M9', 'biological', 'include'],
        # Different Medium=LB is a separate group -> same S1 and rep 1 are valid!
        ['R4', 'S1', 'MG1655', 'Ra005', '0.4', '1', 'pass', 'LB', 'biological', 'include'],
    ]
    dup = prepare_experiment('dup.csv', _csv_bytes(prof.columns, rows), prof, 10)
    assert [(i.location, i.code) for i in dup.issues] == [
        ('CSV!2:3', 'duplicate_sample_in_group'),
        ('CSV!6:4', 'duplicate_biological_replicate'),
    ]

    # Technical replicate tables MUST NOT be blocked by biological uniqueness checks, and emit non-blocking advisory
    tech_rows = [
        ['R1', 'S1', 'MG1655', 'Ra005', '0.1', '1', 'pass', 'M9', 'technical', 'include'],
        ['R2', 'S1', 'MG1655', 'Ra005', '0.2', '1', 'pass', 'M9', 'technical', 'include'],
    ]
    tech = prepare_experiment('tech.csv', _csv_bytes(prof.columns, tech_rows), prof, 10)
    assert tech.issues == []
    assert [a.code for a in tech.sample_statistics_advisories] == ['non_biological_replicate_basis']


def test_non_blocking_advisories_legacy_sqlite_compat_and_bilingual_html_reports(tmp_path):
    # Raw multi-part custom-metric table missing contract columns -> 3 advisories, ZERO blocking issues
    raw_prof = _contract_profile(
        partColumns=['Promoter', 'RBS'],
        measures={'FLUO': 'AU'},
        recordConditions={'Medium': None},
        globalConditions={},
    )
    rows = [['R1', 'S1', 'MG1655', 'PLlac', 'Ra005', '42', 'M9', 'include']]
    prepared = prepare_experiment('raw.csv', _csv_bytes(raw_prof.columns, rows), raw_prof, 10)
    assert prepared.issues == []
    assert prepared.expected is not None
    by_code = {a.code: a for a in prepared.sample_statistics_advisories}
    assert set(by_code) == {'missing_contract_columns', 'multipart_without_target_part', 'custom_metric_unmarked'}
    assert set(by_code['missing_contract_columns'].missingFields) == {
        'ReplicateBasis', 'BiologicalReplicate', 'SampleQC',
    }

    # Legacy SQLite rows missing sample_statistics_advisories deserialize cleanly to []
    drafts_store = DraftStore(tmp_path, 'scope-1', 'op-1')
    legacy_draft_json = json.dumps({
        'draft_id': 'legacy-d1', 'version': 1, 'filename': 'a.csv', 'source_sha256': '0' * 64,
        'profile': raw_prof.model_dump(mode='json'),
        'fields': {'author': 'Tester', 'date': '2026-12-01', 'methodId': 9, 'methodName': 'Plate reader'},
        'issues': [], 'changes': [], 'frozen': None,
    })
    with sqlite3.connect(drafts_store.path) as conn:
        conn.execute(
            'INSERT INTO draft(scope, operator, draft_id, state, source, version) VALUES (?, ?, ?, ?, ?, ?)',
            ('scope-1', 'op-1', 'legacy-d1', legacy_draft_json, b'csv', 1),
        )
    loaded_draft = drafts_store.get('legacy-d1')
    assert loaded_draft is not None and loaded_draft.sample_statistics_advisories == []

    receipts_store = UploadReceipts(tmp_path)
    legacy_receipt_json = json.dumps({
        'request_id': 'legacy-r1', 'scope': 'scope-1', 'operator': 'op-1', 'target_label': 'Test',
        'filename': 'a.csv', 'source_sha256': '0' * 64, 'status': 'blocked',
    })
    with sqlite3.connect(receipts_store.path) as conn:
        conn.execute(
            'INSERT INTO receipt(scope, request_id, state, source) VALUES (?, ?, ?, ?)',
            ('scope-1', 'legacy-r1', legacy_receipt_json, b'csv'),
        )
    loaded_receipt = receipts_store.get('scope-1', 'legacy-r1')
    assert loaded_receipt is not None and loaded_receipt.sample_statistics_advisories == []

    # Bilingual HTML experiment QC report renders advisories with zero Chinese characters in English mode
    receipt = Receipt(
        request_id='r-adv', scope='scope-1', operator='op-1', target_label='Test',
        filename='raw.csv', source_sha256='0' * 64, status='verified', experiment_id=12,
        expected=prepared.expected, locations=prepared.locations, objects=prepared.objects,
        sample_statistics_advisories=prepared.sample_statistics_advisories,
    )
    zh_html = render_report(receipt, 'http://localhost', language='zh')
    en_html = render_report(receipt, 'http://localhost', language='en')
    assert '样本统计就绪提示' in zh_html
    assert 'Sample statistics readiness advisories' in en_html
    assert not any('\u4e00' <= ch <= '\u9fff' for ch in en_html)


def _extract_uploaded_csv(request) -> str:
    from email import policy
    from email.parser import BytesParser

    prefix = f"Content-Type: {request.headers['Content-Type']}\r\n\r\n".encode()
    msg = BytesParser(policy=policy.default).parsebytes(prefix + request.content)
    for part in msg.iter_parts():
        if part.get_param('name', header='Content-Disposition') == 'files':
            return part.get_payload(decode=True).decode('utf-8')
    raise AssertionError('Missing files part in multipart upload')


def test_draft_advisories_payload_sha256_invariance_blocked_receipt_and_profile_change(tmp_path):
    import hashlib
    from test_experiment_upload import AUTH, ROOT, Target as BaseTarget, open_client

    prof = _contract_profile(
        method={'id': 2, 'name': 'Method'},
        contexts={'Background': {'id': 3, 'name': 'Background'}},
        parts={'Alias': {'id': 4, 'name': 'Part name'}},
        measures={'Signal': 'AU'},
        recordConditions={'Medium': None},
        globalConditions={},
    )
    config_file = tmp_path / 'profile.json'
    config_file.write_text(prof.model_dump_json(), encoding='utf-8')
    config = Settings(
        _env_file=None,
        upload_profile=config_file,
        upload_directory=tmp_path / 'uploads',
        upload_url='http://127.0.0.1:8231/api',
        upload_authorization='Bearer isolated',
        upload_token=AUTH['X-GPCS-Upload-Token'],
        upload_origin=AUTH['Origin'],
    )
    target = BaseTarget()
    rows = [['REC-A', 'SAMPLE-A', 'Background', 'Alias', '0', 'M9', 'include']]
    source = _csv_bytes(prof.columns, rows)
    draft_id = str(uuid4())
    url = f'{ROOT}/drafts/{draft_id}'

    with open_client(config, target) as client:
        created = client.post(url, headers=AUTH, files={'file': ('raw.csv', source, 'text/csv')}).raise_for_status().json()
        assert created['status'] == 'ready'
        assert {item['code'] for item in created['sampleStatisticsAdvisories']} == {
            'missing_contract_columns', 'custom_metric_unmarked',
        }

        # Confirm under changed registration spec -> blocked receipt retains advisories & payload_sha256 excludes advisories
        target.method_mandatory = False
        blocked = client.post(f'{url}/confirm', headers=AUTH, json={'version': created['version']}).raise_for_status().json()
        assert blocked['status'] == 'needs_review' and blocked['issues'][0]['code'] == 'preflight_changed'
        assert blocked['sampleStatisticsAdvisories'] == []
        prev_receipt, = blocked['previousReceipts']
        assert prev_receipt['status'] == 'blocked'
        report = client.get(prev_receipt['reportUrl'], headers=AUTH).raise_for_status().text
        assert '样本统计就绪提示' in report

        # Verify payload_sha256 in SQLite equals sha256(metadata_json + b'\0' + formal_csv) without advisories
        db_path = tmp_path / 'uploads' / 'receipts.sqlite3'
        with sqlite3.connect(db_path) as conn:
            state_raw, formal, metadata_json = conn.execute(
                'SELECT state, formal, metadata FROM receipt WHERE request_id = ?',
                (prev_receipt['requestId'],),
            ).fetchone()
        stored_state = json.loads(state_raw)
        expected_sha = hashlib.sha256(metadata_json.encode('utf-8') + b'\0' + formal).hexdigest()
        assert stored_state['payload_sha256'] == expected_sha
        assert len(stored_state['sample_statistics_advisories']) == 2

    # Profile changed without stale_reference clears stale advisories during recheck
    updated_prof = prof.model_copy(update={'key': 'changed-key', 'name': 'Different experiment'})
    config_file.write_text(updated_prof.model_dump_json(), encoding='utf-8')
    with open_client(config, target) as client:
        rechecked = client.post(f'{url}/recheck', headers=AUTH, json={'version': blocked['version']}).raise_for_status().json()
        assert rechecked['status'] == 'needs_review'
        assert rechecked['issues'][0]['code'] == 'profile_changed'
        assert rechecked['sampleStatisticsAdvisories'] == []


def test_batch_contract_placeholder_guard_excel_remapping_and_target_part_rewrite(tmp_path):
    from io import BytesIO
    import httpx
    from openpyxl import Workbook
    import test_part_drafts as parts_fixture
    from test_experiment_batches import wait_batch
    from test_experiment_reference_links import Target as ReferenceTarget
    from test_experiment_upload import AUTH, ROOT, open_client

    class ContractBatchTarget(ReferenceTarget):
        def __init__(self):
            super().__init__()
            self.uploaded_csv = ''

        def respond(self, request):
            path = request.url.path.removeprefix('/api/')
            if path == 'part/register':
                response = super().respond(request)
                if 31 in self.parts.records:
                    self.parts.records[31]['note'] = ''
                return response
            if path == 'experiment/register':
                self.posts += 1
                self.experiment_payload = request.content
                self.uploaded_csv = _extract_uploaded_csv(request)
                self.saved = True
                metadata = request.content.split(b'name="data"\r\n\r\n', 1)[1].split(b'\r\n', 1)[0]
                self.registration_metadata = {item['ID']: item['value'] for item in json.loads(metadata)['metadata']}
                return httpx.Response(200, json={'experimentID': 7})
            if path == 'experiment/detail/7':
                parsed = list(csv.DictReader(StringIO(self.uploaded_csv)))
                records = []
                for row in parsed:
                    part_ids = [int(row[col]) for col in ('Promoter', 'RBS') if row[col] and row[col] != 'None']
                    val_text, _, unit = row['MEFL'].partition(' ')
                    val = float(val_text)
                    env = [
                        {'name': 'BiologicalReplicate', 'value': int(row['BiologicalReplicate']), 'unit': ''},
                        {'name': 'SampleQC', 'value': row['SampleQC'], 'unit': ''},
                        {'name': 'TargetPartID', 'value': int(row['TargetPartID']) if row['TargetPartID'] else '', 'unit': ''},
                        {'name': 'Medium', 'value': row['Medium'], 'unit': ''},
                    ]
                    records.append({
                        'ID': f"{row['ID']}_1",
                        'sampleID': row['Sample'],
                        'name': 'MEFL',
                        'value': val,
                        'unit': unit,
                        'contextID': int(row['Context']),
                        'partIDs': part_ids,
                        'environment': env,
                        'measure': {'name': 'MEFL', 'value': val, 'unit': unit},
                    })
                return httpx.Response(200, json={
                    'ID': 7,
                    'name': self.registration_metadata[1],
                    'date': self.registration_metadata[2],
                    'author': self.registration_metadata[3],
                    'methodID': self.registration_metadata[4],
                    'records': records,
                    'references': [],
                    'globalEnvironment': [{'name': 'ReplicateBasis', 'value': 'biological', 'unit': ''}],
                })
            return super().respond(request)

    prof = _contract_profile(
        name='Batch contract run',
        method={'id': 2, 'name': 'Method'},
        contexts={'Background': {'id': 3, 'name': 'Background'}},
        parts={'PromA': {'id': 4, 'name': 'Part name'}},
        partColumns=['Promoter', 'RBS'],
        measures={'MEFL': 'MEFL'},
        recordConditions={
            'BiologicalReplicate': '',
            'SampleQC': None,
            'TargetPartID': '',
            'Medium': None,
        },
        globalConditions={'ReplicateBasis': None},
    )
    config_file = tmp_path / 'profile.json'
    config_file.write_text(prof.model_dump_json(), encoding='utf-8')
    approvals = tmp_path / 'approvals.json'
    approvals.write_text(json.dumps([parts_fixture.APPROVAL]), encoding='utf-8')
    config = Settings(
        _env_file=None,
        upload_profile=config_file,
        upload_directory=tmp_path / 'uploads',
        upload_entry_types=('method', 'part', 'context'),
        upload_part_name_approvals=approvals,
        upload_batch_enabled=True,
        upload_url='http://127.0.0.1:8231/api',
        upload_authorization='Bearer isolated',
        upload_token=AUTH['X-GPCS-Upload-Token'],
        upload_origin=AUTH['Origin'],
    )
    target = ContractBatchTarget()
    target.method_status = None
    target.object_names['method/detail/2'] = (2, 'Method')
    new_part_alias = parts_fixture.FIELDS['name']

    with open_client(config, target) as client:
        # 1. Placeholder ID collision guard: TargetPartID='1' collides with placeholder ID assigned to new GenBank part
        batch_bad = f'{ROOT}/batches/{uuid4()}'
        client.post(batch_bad, headers=AUTH).raise_for_status()
        f_part = str(uuid4())
        f_csv = str(uuid4())
        client.post(f'{batch_bad}/files/{f_part}', headers=AUTH,
                    files={'file': (parts_fixture.FILE_NAME, parts_fixture.SOURCE)}).raise_for_status()
        collision_csv = b'Experiment,Batch contract run\nAuthor,Tester\nDate,2026-12-01\nMethod ID,2\n' + _csv_bytes(
            prof.columns,
            [['R1', 'S1', 'Background', 'PromA', new_part_alias, '10', '1', 'pass', '1', 'M9', 'biological', 'include']],
        )
        ver = client.post(f'{batch_bad}/files/{f_csv}', headers=AUTH,
                          files={'file': ('collision.csv', collision_csv)}).raise_for_status().json()['version']
        prep_bad = client.post(f'{batch_bad}/prepare', headers=AUTH,
                               json={'version': ver, 'fileIds': [f_part, f_csv]}).raise_for_status().json()
        assert prep_bad['status'] == 'needs_input'
        assert [(i['code'], i['location']) for i in prep_bad['issues']] == [('invalid_target_part_id', 'CSV!9:6')]

        # 2. Excel coordinate remapping for duplicate_sample_in_group
        batch_xlsx = f'{ROOT}/batches/{uuid4()}'
        client.post(batch_xlsx, headers=AUTH).raise_for_status()
        wb = Workbook()
        ws = wb.active
        ws.title = 'Measurements'
        ws.append(['Experiment', 'Batch contract run'])
        ws.append(['Author', 'Tester'])
        ws.append(['Date', '2026-12-01'])
        ws.append(['Method ID', 2])
        ws.append(prof.columns)
        ws.append(['R1', 'S1', 'Background', 'PromA', '', 10, 1, 'pass', '', 'M9', 'biological', 'include'])
        ws.append(['R2', 'S1', 'Background', 'PromA', '', 12, 2, 'pass', '', 'M9', 'biological', 'include'])
        buf = BytesIO()
        wb.save(buf)
        f_xlsx = str(uuid4())
        ver_x = client.post(f'{batch_xlsx}/files/{f_xlsx}', headers=AUTH,
                            files={'file': ('dup.xlsx', buf.getvalue())}).raise_for_status().json()['version']
        prep_x = client.post(f'{batch_xlsx}/prepare', headers=AUTH,
                             json={'version': ver_x, 'fileIds': [f_xlsx]}).raise_for_status().json()
        assert prep_x['status'] == 'needs_input'
        assert [(i['code'], i['location']) for i in prep_x['issues']] == [('duplicate_sample_in_group', 'Measurements!2:7')]

        # 3. Valid multi-part batch with new GenBank part alias in TargetPartID + blank control row + custom-metric advisory
        batch_ok = f'{ROOT}/batches/{uuid4()}'
        client.post(batch_ok, headers=AUTH).raise_for_status()
        f_part2 = str(uuid4())
        f_csv2 = str(uuid4())
        client.post(f'{batch_ok}/files/{f_part2}', headers=AUTH,
                    files={'file': (parts_fixture.FILE_NAME, parts_fixture.SOURCE)}).raise_for_status()
        ok_csv = b'Experiment,Batch contract run\nAuthor,Tester\nDate,2026-12-01\nMethod ID,2\n' + _csv_bytes(
            prof.columns,
            [
                ['R1', 'S1', 'Background', 'PromA', new_part_alias, '10', '1', 'pass', new_part_alias, 'M9', 'biological', 'include'],
                ['R2', 'S2', 'Background', 'PromA', new_part_alias, '12', '2', 'pass', new_part_alias, 'M9', 'biological', 'include'],
                ['R3', 'CTRL', 'Background', '', '', '0.5', '1', 'pass', '', 'M9', 'biological', 'include'],
            ],
        )
        ver_ok = client.post(f'{batch_ok}/files/{f_csv2}', headers=AUTH,
                             files={'file': ('ok.csv', ok_csv)}).raise_for_status().json()['version']
        prep_ok = client.post(f'{batch_ok}/prepare', headers=AUTH,
                              json={'version': ver_ok, 'fileIds': [f_part2, f_csv2]}).raise_for_status().json()
        assert prep_ok['status'] == 'ready', prep_ok['issues']
        assert [a['code'] for a in prep_ok['preview']['sampleStatisticsAdvisories']] == ['custom_metric_unmarked']
        review_html = client.get(prep_ok['reviewUrl'], headers=AUTH).raise_for_status().text
        assert '样本统计就绪提示' in review_html

        client.post(f'{batch_ok}/confirm', headers=AUTH, json={'version': prep_ok['version']}).raise_for_status()
        done = wait_batch(client, batch_ok)
        assert done['status'] == 'complete', done
        assert target.posts == 1
        uploaded_rows = list(csv.DictReader(StringIO(target.uploaded_csv)))
        # Newly created GenBank part gets ID 31 from parts_fixture.Target; TargetPartID rewritten to '31' and control stays ''
        assert [row['RBS'] for row in uploaded_rows] == ['31', '31', 'None']
        assert [row['TargetPartID'] for row in uploaded_rows] == ['31', '31', '']


def test_review_r1_datasource_advisory_precision_literal_none_and_replicate_group_conflict():
    # 1. Non-FlowQC DataSource MUST still emit missing_contract_columns and custom_metric_unmarked
    custom_ds = _contract_profile(
        measures={'FLUO': 'AU'},
        recordConditions={'Medium': None},
        globalConditions={'DataSource': None},
    )
    prep_custom = prepare_experiment(
        'custom_ds.csv',
        _csv_bytes(custom_ds.columns, [['R1', 'S1', 'MG1655', 'Ra005', '12.5', 'M9', 'PlateReader_2026', 'include']]),
        custom_ds, 10,
    )
    assert prep_custom.issues == []
    assert {a.code for a in prep_custom.sample_statistics_advisories} == {
        'missing_contract_columns', 'custom_metric_unmarked',
    }

    # Exact FlowQC DataSource suppresses generic contract advisories
    prep_flowqc = prepare_experiment(
        'flowqc_ds.csv',
        _csv_bytes(custom_ds.columns, [['R1', 'S1', 'MG1655', 'Ra005', '12.5', 'M9', 'FlowQC_RPU processed workbooks', 'include']]),
        custom_ds, 10,
    )
    assert prep_flowqc.issues == []
    assert prep_flowqc.sample_statistics_advisories == []

    # 2. Uppercase 'NONE' in text contract column rejected; conflicting ReplicateGroup vs BiologicalReplicateGroup rejected
    conflict_prof = _contract_profile(
        recordConditions={
            'BiologicalReplicate': '',
            'SampleQC': None,
            'NormalizationScope': None,
            'ReplicateGroup': None,
            'BiologicalReplicateGroup': None,
            'Medium': None,
        },
    )
    bad = prepare_experiment(
        'edge.csv',
        _csv_bytes(conflict_prof.columns, [
            ['R1', 'S1', 'MG1655', 'Ra005', '0.5', '1', 'pass', 'NONE', 'blkA', 'blkB', 'M9', 'biological', 'include'],
        ]),
        conflict_prof, 10,
    )
    locations = {(i.location, i.code) for i in bad.issues}
    assert ('CSV!8:2', 'invalid_value') in locations  # NormalizationScope="NONE"
    assert ('CSV!10:2', 'invalid_value') in locations  # ReplicateGroup != BiologicalReplicateGroup

    # 3. Single-part unmapped alias with empty TargetPartID reports only unknown_part (no redundant invalid_target_part_id)
    mp = _contract_profile(
        partColumns=['Promoter', 'RBS'],
        recordConditions={'BiologicalReplicate': '', 'SampleQC': None, 'TargetPartID': '', 'Medium': None},
    )
    unmapped_single = prepare_experiment(
        'single_unmapped.csv',
        _csv_bytes(mp.columns, [['R1', 'S1', 'MG1655', 'UnmappedProm', '', '0.5', '1', 'pass', '', 'M9', 'biological', 'include']]),
        mp, 10,
    )
    assert [i.code for i in unmapped_single.issues] == ['unknown_part']


