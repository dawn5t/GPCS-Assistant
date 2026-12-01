import hashlib
import json
import sqlite3
from contextlib import closing
from io import BytesIO
from uuid import uuid4

import httpx
import pytest
from openpyxl import Workbook

import test_context_drafts as contexts
import test_method_drafts as methods
import test_part_drafts as parts
from test_experiment_input import HEADER, ROWS as APPROVED_ROWS, profile, source_bytes
from test_experiment_upload import AUTH, ROOT, Target as ExperimentTarget, open_client

from assistant.Settings import Settings


PART_ALIAS = ' source part '
CONTEXT_ALIAS = '待补背景'
ROWS = [
    ['REC-A', 'SAMPLE-A', CONTEXT_ALIAS, PART_ALIAS, 0, '5 h', 'include'],
    ['REC-B', 'SAMPLE-A', CONTEXT_ALIAS, PART_ALIAS, '-2.5 AU', '5 h', 'include'],
    ['REC-X', 'SAMPLE-X', 'Excluded context', 'Excluded part', '', '5 h', 'exclude:fixture'],
]
OBJECTS = {'method': (17, methods.FIELDS['name']), 'part': (31, parts.FIELDS['name']),
           'context': (81, contexts.FIELDS['name'])}


class Target(ExperimentTarget):
    def __init__(self):
        super().__init__()
        self.methods = methods.Target()
        self.parts = parts.Target()
        self.contexts = contexts.Target()
        self.method_status = 404
        self.experiment_payload = b''
        self.object_names = {}
        self.object_responses = {}

    def respond(self, request):
        path = request.url.path.removeprefix('/api/')
        if path == 'method/detail/2' and self.method_status is not None:
            return httpx.Response(self.method_status)
        if self.object_responses.get(path):
            return self.object_responses[path].pop(0)
        if path in self.object_names:
            identity, name = self.object_names[path]
            return httpx.Response(200, json={'ID': identity, 'name': name})
        if path in {'part/detail/4', 'context/detail/3'}:
            return super().respond(request)
        if '/' in path and (kind := path.split('/', 1)[0]) in OBJECTS:
            adapter = {'method': self.methods, 'part': self.parts, 'context': self.contexts}[kind]
            request.url = request.url.copy_with(path=f'/{path}')
            return adapter(request)
        if path == 'experiment/register':
            self.posts += 1
            self.experiment_payload = request.content
            self.saved = True
            metadata = request.content.split(b'name="data"\r\n\r\n', 1)[1].split(b'\r\n', 1)[0]
            self.registration_metadata = {item['ID']: item['value'] for item in json.loads(metadata)['metadata']}
            return httpx.Response(200, json={'experimentID': 7})
        if path == 'experiment/detail/7':
            detail = super().respond(request).json()
            for row in detail['records']:
                row['partIDs'] = [31]
                row['contextID'] = 81
            return httpx.Response(200, json=detail)
        return super().respond(request)


@pytest.fixture
def rig(tmp_path):
    profile_path = tmp_path / 'profile.json'
    profile_path.write_text(profile().model_dump_json(), encoding='utf-8')
    approvals = tmp_path / 'approvals.json'
    approvals.write_text(json.dumps([parts.APPROVAL]), encoding='utf-8')
    config = Settings(_env_file=None, upload_profile=profile_path, upload_directory=tmp_path / 'uploads',
                      upload_entry_types=('method', 'part', 'context'), upload_part_name_approvals=approvals,
                      upload_url='http://127.0.0.1:8231/api', upload_authorization='Bearer isolated',
                      upload_token=AUTH['X-GPCS-Upload-Token'], upload_origin=AUTH['Origin'])
    return config, Target()


def create_experiment(client, url, *, xlsx=False):
    if xlsx:
        workbook = Workbook()
        workbook.active.title = 'Measurements'
        for row in [HEADER, *ROWS]:
            workbook.active.append(row)
        content = BytesIO()
        workbook.save(content)
        data = content.getvalue()
    else:
        data = source_bytes(ROWS)
    response = client.post(url, headers=AUTH, files={'file': ('records.xlsx' if xlsx else 'records.csv', data)})
    return response.raise_for_status().json(), data


def object_draft(client, kind, *, confirm=True):
    identity = str(uuid4())
    url = f'{ROOT}/{kind}s/drafts/{identity}'
    if kind == 'method':
        response = client.post(url, headers=AUTH, json=methods.FIELDS)
    else:
        unit = {'part': parts, 'context': contexts}[kind]
        response = client.post(url, headers=AUTH, files={'file': (unit.FILE_NAME, unit.SOURCE)},
                               data={'data': json.dumps(unit.FIELDS)})
    draft = response.raise_for_status().json()
    assert draft['status'] == 'ready'
    if confirm:
        draft = client.post(f'{url}/confirm', headers=AUTH, json={'version': draft['version']}).raise_for_status().json()
    return identity, draft


def link(client, url, version, kind, alias, object_draft_id):
    return client.post(f'{url}/link', headers=AUTH,
                       json={'version': version, 'kind': kind, 'alias': alias, 'objectDraftId': object_draft_id})


@pytest.mark.parametrize(('xlsx', 'sheet'), [(False, 'CSV'), (True, 'Measurements')])
def test_preflight_groups_literal_aliases_and_method_404_without_excluded_rows(rig, xlsx, sheet):
    config, target = rig
    with open_client(config, target) as client:
        draft, _ = create_experiment(client, f'{ROOT}/drafts/{uuid4()}', xlsx=xlsx)
    missing = {(entry['kind'], entry['alias']): entry['locations'] for entry in draft['missingReferences']}
    assert missing == {
        ('method', None): ['methodId'],
        ('part', PART_ALIAS): [f'{sheet}!4:2', f'{sheet}!4:3'],
        ('context', CONTEXT_ALIAS): [f'{sheet}!3:2', f'{sheet}!3:3'],
    }
    assert draft['linkedReferences'] == [] and draft['status'] == 'needs_review'
    assert target.posts == 0


@pytest.mark.parametrize('upstream_status', [401, 403, 503])
def test_permission_or_transient_method_error_does_not_offer_method_link(rig, upstream_status):
    config, target = rig
    target.method_status = upstream_status
    with open_client(config, target) as client:
        draft, _ = create_experiment(client, f'{ROOT}/drafts/{uuid4()}')
    assert {(entry['kind'], entry['alias']) for entry in draft['missingReferences']} == {
        ('part', PART_ALIAS), ('context', CONTEXT_ALIAS),
    }
    assert any(issue['location'] == 'methodId' for issue in draft['issues'])


def test_linking_three_verified_objects_is_read_only_and_frozen_in_experiment_qc(rig):
    config, target = rig
    url = f'{ROOT}/drafts/{uuid4()}'
    pending_links = []
    with open_client(config, target) as client:
        initial, original = create_experiment(client, url)
        current = initial
        for kind, alias in [('method', None), ('part', PART_ALIAS), ('context', CONTEXT_ALIAS)]:
            identity, source_draft = object_draft(client, kind)
            receipt = source_draft['receipt']
            assert receipt['status'] == 'verified'
            prior = current
            current = link(client, url, prior['version'], kind, alias, identity).raise_for_status().json()
            assert current['version'] == prior['version'] + 1
            assert link(client, url, prior['version'], kind, alias, identity).status_code == 409
            assert link(client, url, current['version'], kind, alias, identity).status_code == 409
            object_id, object_name = OBJECTS[kind]
            pending_links.append({'kind': kind, 'alias': alias, 'objectId': object_id,
                                  'objectName': object_name, 'requestId': receipt['requestId'],
                                  'reportUrl': receipt['reportUrl']})
            assert current['linkedReferences'] == pending_links and target.posts == 0
        assert current['status'] == 'ready' and current['missingReferences'] == []
        assert (current['fields']['methodId'], current['fields']['methodName']) == OBJECTS['method']
        independent, _ = create_experiment(client, f'{ROOT}/drafts/{uuid4()}')
        assert independent['missingReferences'] == initial['missingReferences']
    with open_client(config, target) as client:
        assert client.get(url, headers=AUTH).json() == current
        confirmed = client.post(f'{url}/confirm', headers=AUTH, json={'version': current['version']}).raise_for_status().json()
        receipt = confirmed['receipt']
        assert receipt['status'] == 'verified' and receipt['experimentId'] == 7
        report = client.get(receipt['reportUrl'], headers=AUTH).raise_for_status().text
        assert hashlib.sha256(original).hexdigest() in report and 'REC-A_1' in report and 'REC-B_1' in report
        assert all(item['reportUrl'] in report for item in pending_links)
        assert client.post(f'{url}/confirm', headers=AUTH, json={'version': current['version']}).json() == confirmed
    assert target.posts == 1
    assert target.registration_metadata[4] == 17
    assert b'REC-A,SAMPLE-A,81,31,0 AU' in target.experiment_payload
    assert b'REC-B,SAMPLE-A,81,31,-2.5 AU' in target.experiment_payload


def test_link_rejects_unverified_wrong_type_wrong_scope_and_changed_identity(rig):
    config, target = rig
    url = f'{ROOT}/drafts/{uuid4()}'
    with open_client(config, target) as client:
        initial, _ = create_experiment(client, url)
        pending_id, pending = object_draft(client, 'method', confirm=False)
        assert pending['receipt'] is None
        assert link(client, url, 1, 'method', None, pending_id).status_code == 422
        verified_id, _ = object_draft(client, 'method')
        assert link(client, url, 1, 'part', PART_ALIAS, verified_id).status_code == 404
        with open_client(config.model_copy(update={'upload_operator_key': 'other-operator'}), target) as other:
            foreign_url = f'{ROOT}/drafts/{uuid4()}'
            create_experiment(other, foreign_url)
            assert link(other, foreign_url, 1, 'method', None, verified_id).status_code == 404
        target.object_names['method/detail/17'] = (17, 'Different approved title')
        assert link(client, url, 1, 'method', None, verified_id).status_code == 422
        assert client.get(url, headers=AUTH).json() == initial
    assert target.posts == 0


def test_unknown_origin_is_rejected_even_after_an_equivalent_method_is_found(rig):
    config, target = rig
    target.methods.lose_response = True
    experiment = f'{ROOT}/drafts/{uuid4()}'
    with open_client(config, target) as client:
        initial, _ = create_experiment(client, experiment)
        method_id, pending = object_draft(client, 'method')
        assert pending['receipt']['status'] == 'uncertain'
        assert link(client, experiment, 1, 'method', None, method_id).status_code == 422
        reconciled = client.post(f'{ROOT}/methods/drafts/{method_id}/recheck', headers=AUTH,
                                 json={'version': 1}).raise_for_status().json()
        assert reconciled['receipt']['status'] == 'existing' and reconciled['receipt']['objectId'] == 17
        assert link(client, experiment, 1, 'method', None, method_id).status_code == 422
        assert client.get(experiment, headers=AUTH).json() == initial
    assert target.posts == 0


def test_manual_method_edit_replaces_active_method_link_provenance(rig):
    config, target = rig
    target.object_names['method/detail/12'] = (12, 'Approved existing method')
    experiment = f'{ROOT}/drafts/{uuid4()}'
    with open_client(config, target) as client:
        create_experiment(client, experiment)
        method, _ = object_draft(client, 'method')
        linked = link(client, experiment, 1, 'method', None, method).raise_for_status().json()
        assert len(linked['linkedReferences']) == 1
        unchanged = client.post(f'{experiment}/edit', headers=AUTH,
                                json={'version': 2, 'methodId': 17}).raise_for_status().json()
        assert unchanged == linked
        replaced = client.post(f'{experiment}/edit', headers=AUTH,
                               json={'version': 2, 'methodId': 12}).raise_for_status().json()
        assert replaced['version'] == 3 and replaced['fields']['methodId'] == 12
        assert replaced['linkedReferences'] == []
        assert all(entry['kind'] != 'method' for entry in replaced['missingReferences'])
    assert target.posts == 0


def test_a_newly_available_original_method_cannot_be_replaced_via_a_stale_missing_entry(rig):
    config, target = rig
    experiment = f'{ROOT}/drafts/{uuid4()}'
    with open_client(config, target) as client:
        initial, _ = create_experiment(client, experiment)
        assert any(entry['kind'] == 'method' for entry in initial['missingReferences'])
        method, _ = object_draft(client, 'method')
        target.method_status = None
        target.object_names['method/detail/2'] = (2, 'Method')
        assert link(client, experiment, 1, 'method', None, method).status_code == 409
        updated = client.get(experiment, headers=AUTH).raise_for_status().json()
        assert updated['version'] == 2 and updated['fields']['methodId'] == 2
        assert updated['linkedReferences'] == []
        assert all(entry['kind'] != 'method' for entry in updated['missingReferences'])
    assert target.posts == 0


def test_selected_id_drift_blocks_frozen_experiment_before_any_post(rig):
    config, target = rig
    experiment = f'{ROOT}/drafts/{uuid4()}'
    with open_client(config, target) as client:
        current, _ = create_experiment(client, experiment)
        for kind, alias in [('method', None), ('part', PART_ALIAS), ('context', CONTEXT_ALIAS)]:
            identity, _ = object_draft(client, kind)
            current = link(client, experiment, current['version'], kind, alias, identity).raise_for_status().json()
        assert current['status'] == 'ready'
        target.object_names['part/detail/31'] = (31, 'Changed after linking')
        reopened = client.post(f'{experiment}/confirm', headers=AUTH,
                               json={'version': current['version']}).raise_for_status().json()
        assert reopened['status'] == 'needs_review' and reopened['version'] == current['version'] + 1
        assert reopened['linkedReferences'] == [link for link in current['linkedReferences'] if link['kind'] != 'part']
        assert reopened['missingReferences'] == [
            {'kind': 'part', 'alias': PART_ALIAS, 'locations': ['CSV!4:2', 'CSV!4:3']},
        ]
        assert reopened['receipt'] is None and reopened['previousReceipts'][0]['status'] == 'blocked'
        prior_qc = client.get(reopened['previousReceipts'][0]['reportUrl'], headers=AUTH).raise_for_status().text
        assert all(entry['reportUrl'] in prior_qc for entry in current['linkedReferences'])
    assert target.posts == 0


@pytest.mark.parametrize('kind,alias,detail', [('part', PART_ALIAS, 31), ('context', CONTEXT_ALIAS, 81)])
def test_new_link_vanishing_during_followup_preflight_does_not_change_draft(rig, kind, alias, detail):
    config, target = rig
    url = f'{ROOT}/drafts/{uuid4()}'
    with open_client(config, target) as client:
        initial, _ = create_experiment(client, url)
        identity, _ = object_draft(client, kind)
        target.object_responses[f'{kind}/detail/{detail}'] = [
            httpx.Response(200, json={'ID': detail, 'name': OBJECTS[kind][1]}), httpx.Response(404),
        ]
        assert link(client, url, 1, kind, alias, identity).status_code == 422
        assert client.get(url, headers=AUTH).json() == initial
    assert target.posts == 0


@pytest.mark.parametrize('status', [404, 410, 403, 503, 200])
def test_recheck_restores_only_definitely_stale_link_and_exact_locations(rig, status):
    config, target = rig
    url = f'{ROOT}/drafts/{uuid4()}'
    with open_client(config, target) as client:
        initial, _ = create_experiment(client, url)
        part, _ = object_draft(client, 'part')
        linked = link(client, url, initial['version'], 'part', PART_ALIAS, part).raise_for_status().json()
        assert linked['version'] == 2 and len(linked['linkedReferences']) == 1
        if status == 200:
            target.object_names['part/detail/31'] = (31, 'Changed after linking')
        else:
            target.object_responses['part/detail/31'] = [httpx.Response(status)]
        result = client.post(f'{url}/recheck', headers=AUTH, json={'version': 2}).raise_for_status().json()
        assert result['version'] == 3 and result['status'] == 'needs_review'
        missing = {(entry['kind'], entry['alias']): entry['locations'] for entry in result['missingReferences']}
        if status in (200, 404, 410):
            assert result['linkedReferences'] == []
            assert missing[('part', PART_ALIAS)] == ['CSV!4:2', 'CSV!4:3']
            assert any(issue['code'] == 'linked_reference_stale' for issue in result['issues'])
        else:
            assert result['linkedReferences'] == linked['linkedReferences']
            assert ('part', PART_ALIAS) not in missing
            assert any(issue['code'] == 'linked_reference_unavailable' for issue in result['issues'])
        assert missing[('method', None)] == ['methodId']
        assert missing[('context', CONTEXT_ALIAS)] == ['CSV!3:2', 'CSV!3:3']
        if status in (200, 404, 410):
            target.object_names.pop('part/detail/31', None)
            restored = link(client, url, result['version'], 'part', PART_ALIAS, part).raise_for_status().json()
            assert restored['version'] == 4 and restored['linkedReferences'] == linked['linkedReferences']
            assert all(entry['kind'] != 'part' for entry in restored['missingReferences'])
    assert target.posts == 0


@pytest.mark.parametrize('operation', ['recheck', 'confirm'])
def test_stale_method_link_restores_the_manually_selected_method_after_restart(rig, operation):
    config, target = rig
    target.method_status = None
    target.object_names.update({'method/detail/2': (2, 'Method'), 'method/detail/12': (12, 'Selected method')})
    url = f'{ROOT}/drafts/{uuid4()}'
    with open_client(config, target) as client:
        created = client.post(url, headers=AUTH, files={'file': ('records.csv', source_bytes(APPROVED_ROWS))})
        assert created.raise_for_status().json()['status'] == 'ready'
        edited = client.post(f'{url}/edit', headers=AUTH, json={'version': 1, 'methodId': 12}).raise_for_status().json()
        assert edited['fields']['methodId'] == 12
        target.object_names.pop('method/detail/12')
        reviewed = client.post(f'{url}/recheck', headers=AUTH, json={'version': 2}).raise_for_status().json()
        assert reviewed['missingReferences'] == [{'kind': 'method', 'alias': None, 'locations': ['methodId']}]
        method, _ = object_draft(client, 'method')
        linked = link(client, url, reviewed['version'], 'method', None, method).raise_for_status().json()
        assert linked['status'] == 'ready' and linked['fields']['methodId'] == 17
    target.methods.records.pop(17)
    with open_client(config, target) as client:
        assert client.get(url, headers=AUTH).json() == linked
        result = client.post(f'{url}/{operation}', headers=AUTH,
                             json={'version': linked['version']}).raise_for_status().json()
        assert result['version'] == linked['version'] + 1 and result['status'] == 'needs_review'
        assert (result['fields']['methodId'], result['fields']['methodName']) == (12, 'Selected method')
        assert result['linkedReferences'] == [] and result['missingReferences'] == reviewed['missingReferences']
    assert target.posts == 0


@pytest.mark.parametrize('manual_selection', [False, True])
def test_legacy_stale_method_link_uses_default_only_when_supported_by_history(rig, manual_selection):
    config, target = rig
    draft_id = str(uuid4())
    url = f'{ROOT}/drafts/{draft_id}'
    with open_client(config, target) as client:
        initial = client.post(url, headers=AUTH, files={'file': ('records.csv', source_bytes(APPROVED_ROWS))})
        current = initial.raise_for_status().json()
        if manual_selection:
            target.object_names['method/detail/12'] = (12, 'Selected method')
            current = client.post(f'{url}/edit', headers=AUTH,
                                  json={'version': current['version'], 'methodId': 12}).raise_for_status().json()
            target.object_names.pop('method/detail/12')
            current = client.post(f'{url}/recheck', headers=AUTH,
                                  json={'version': current['version']}).raise_for_status().json()
        method, _ = object_draft(client, 'method')
        current = link(client, url, current['version'], 'method', None, method).raise_for_status().json()
    with closing(sqlite3.connect(config.upload_directory / 'drafts.sqlite3')) as connection, connection:
        row = connection.execute('SELECT state FROM draft WHERE draft_id=?', (draft_id,)).fetchone()
        legacy = json.loads(row[0])
        legacy.pop('method_before_link', None)
        connection.execute('UPDATE draft SET state=? WHERE draft_id=?', (json.dumps(legacy), draft_id))
    target.methods.records.pop(17)
    with open_client(config, target) as client:
        result = client.post(f'{url}/recheck', headers=AUTH, json={'version': current['version']}).raise_for_status().json()
        assert result['linkedReferences'] == [] and result['status'] == 'needs_review'
        if not manual_selection:
            assert result['fields']['methodId'] == 2
            assert result['missingReferences'][0]['kind'] == 'method'
        else:
            assert result['fields']['methodId'] == 17 and result['missingReferences'] == []
            assert any(issue['code'] == 'method_selection_required' for issue in result['issues'])
            target.object_names['method/detail/17'] = OBJECTS['method']
            result = client.post(f'{url}/recheck', headers=AUTH,
                                 json={'version': result['version']}).raise_for_status().json()
            assert result['status'] == 'needs_review' and result['fields']['methodId'] == 17
            assert any(issue['code'] == 'method_selection_required' for issue in result['issues'])
            target.method_status = None
            target.object_names['method/detail/2'] = (2, 'Method')
            resolved = client.post(f'{url}/edit', headers=AUTH,
                                   json={'version': result['version'], 'methodId': 2}).raise_for_status().json()
            assert resolved['status'] == 'ready' and resolved['fields']['methodId'] == 2
    assert target.posts == 0
