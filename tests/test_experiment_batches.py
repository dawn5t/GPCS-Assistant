from time import monotonic, sleep
from uuid import uuid4

import httpx
import pytest
import test_context_drafts as contexts
from test_experiment_reference_links import rig as object_rig
from test_experiment_input import ROWS, source_bytes
from test_experiment_upload import AUTH, ROOT, open_client, rig, send


def wait_batch(client, path, *, timeout=5):
    end = monotonic() + timeout
    while monotonic() < end:
        result = client.get(path, headers=AUTH).raise_for_status().json()
        if result['status'] != 'running':
            return result
        sleep(0.02)
    raise AssertionError(result)


def test_one_confirmation_preserves_existing_objects_and_experiment_receipt(rig):
    config, target = rig
    config = config.model_copy(update={'upload_batch_enabled': True})
    batch = f'{ROOT}/batches/{uuid4()}'
    file_id = str(uuid4())
    source = b'Experiment,Test run\nAuthor,Test\nDate,2026-11-30\nMethod ID,2\n' + source_bytes(ROWS)
    with open_client(config, target) as client:
        assert client.get(ROOT, headers=AUTH).json()['batchAvailable']
        client.post(batch, headers=AUTH).raise_for_status()
        item = client.post(f'{batch}/files/{file_id}', headers=AUTH,
                           files={'file': ('readings.csv', source)}).raise_for_status().json()
        prepared = client.post(f'{batch}/prepare', headers=AUTH,
                               json={'version': item['version'], 'fileIds': [file_id]}).raise_for_status().json()
        assert prepared['status'] == 'ready', prepared['issues']
        assert target.posts == 0
        assert {entry['objectId'] for entry in prepared['items'] if entry['status'] == 'reuse'} == {2, 3, 4}
        assert prepared['preview']['rows'][0]['value'] == 0
        preview = client.get(prepared['reviewUrl'], headers=AUTH).raise_for_status()
        assert 'REC-A_1' in preview.text and 'Background #3' in preview.text
        assert client.get(prepared['reviewUrl']).status_code == 404
        body = {'version': prepared['version']}
        client.post(f'{batch}/confirm', headers=AUTH, json=body).raise_for_status()
        client.post(f'{batch}/confirm', headers=AUTH, json=body).raise_for_status()
        result = wait_batch(client, batch)
        assert result['status'] == 'complete', result
        assert target.posts == 1
        report = client.get(result['reportUrl'], headers=AUTH).raise_for_status()
        assert 'readings.csv' in report.text and 'Test run' in report.text
    with open_client(config, target) as client:
        assert client.get(batch, headers=AUTH).raise_for_status().json() == result
    assert target.posts == 1


def test_explicit_target_ids_do_not_require_part_or_context_catalogs(object_rig):
    config, target = object_rig
    config = config.model_copy(update={'upload_batch_enabled': True})
    target.method_status = None
    target.object_names['method/detail/2'] = (2, 'Method')
    target.object_responses = {path: [httpx.Response(503)] for path in ('part/view', 'context/view')}
    batch = f'{ROOT}/batches/{uuid4()}'
    file_id = str(uuid4())
    source = b'Experiment,Test run\n' + source_bytes([
        [*row[:2], 'Source background', 'Source part', *row[4:]] for row in ROWS
    ])
    with open_client(config, target) as client:
        client.post(batch, headers=AUTH).raise_for_status()
        item = client.post(f'{batch}/files/{file_id}', headers=AUTH,
                           files={'file': ('readings.csv', source)}).raise_for_status().json()
        prepared = client.post(f'{batch}/prepare', headers=AUTH, json={
            'version': item['version'], 'fileIds': [file_id],
            'note': 'Please reuse existing part 4 for Source part and use existing context 3 for Source background.',
        }).raise_for_status().json()
        assert prepared['status'] == 'ready', prepared['issues']
        assert {entry['objectId'] for entry in prepared['items'] if entry['status'] == 'reuse'} == {2, 3, 4}
        assert {'part/detail/4', 'context/detail/3'} <= set(target.read_paths)
        assert all(len(responses) == 1 for responses in target.object_responses.values())
        assert target.posts == 0


@pytest.mark.parametrize('note', ['', 'References: 10.0000/example', '参考文献: 10.0000/example'])
def test_batch_flags_citation_fields_before_registration(rig, note):
    config, target = rig
    config = config.model_copy(update={'upload_batch_enabled': True})
    batch = f'{ROOT}/batches/{uuid4()}'
    file_id = str(uuid4())
    citation_row = b'' if note else b'Reference ID,10.0000/example\n'
    source = b'Experiment,Test run\n' + citation_row + source_bytes(ROWS)
    with open_client(config, target) as client:
        client.post(batch, headers=AUTH).raise_for_status()
        item = client.post(f'{batch}/files/{file_id}', headers=AUTH,
                           files={'file': ('readings.csv', source)}).raise_for_status().json()
        prepared = client.post(f'{batch}/prepare', headers=AUTH, json={
            'version': item['version'], 'fileIds': [file_id],
            'note': note,
        }).raise_for_status().json()
        assert prepared['status'] == 'needs_input'
        issue, = prepared['issues']
        assert issue['code'] == 'experiment_citation_unsupported'
        assert issue['location'] == ('Note:1' if note else 'CSV!2:2')
        assert target.posts == 0


def test_recovers_unknown_experiment_before_reading_write_specs(rig):
    config, target = rig
    config = config.model_copy(update={'upload_batch_enabled': True})
    batch = f'{ROOT}/batches/{uuid4()}'
    file_id = str(uuid4())
    source = b'Experiment,Test run\n' + source_bytes(ROWS)
    target.lose_receipt = True
    target.hide_detail = True
    with open_client(config, target) as client:
        client.post(batch, headers=AUTH).raise_for_status()
        item = client.post(f'{batch}/files/{file_id}', headers=AUTH,
                           files={'file': ('readings.csv', source)}).raise_for_status().json()
        prepared = client.post(f'{batch}/prepare', headers=AUTH,
                               json={'version': item['version'], 'fileIds': [file_id]}).raise_for_status().json()
        version = prepared['version']
        client.post(f'{batch}/confirm', headers=AUTH, json={'version': version}).raise_for_status()
        partial = wait_batch(client, batch)
        initial = next(item for item in partial['items'] if item['kind'] == 'experiment')
        assert initial['status'] == 'uncertain'
        assert partial['canAmend'] is False
        assert client.post(f'{batch}/files/{uuid4()}', headers=AUTH,
                           files={'file': ('other.csv', source)}).status_code == 409
    target.csv_enabled = False
    with open_client(config, target) as client:
        client.post(f'{batch}/resume', headers=AUTH, json={'version': version}).raise_for_status()
        partial = wait_batch(client, batch)
        unreconciled = next(item for item in partial['items'] if item['kind'] == 'experiment')
        assert unreconciled['status'] == 'uncertain'
        assert unreconciled['reportUrl'] == initial['reportUrl']
        target.hide_detail = False
        client.post(f'{batch}/resume', headers=AUTH, json={'version': version}).raise_for_status()
        result = wait_batch(client, batch)
        assert result['status'] == 'complete'
        registered = next(item for item in result['items'] if item['kind'] == 'experiment')
        assert (registered['objectId'], registered['reportUrl']) == (7, initial['reportUrl'])
    assert target.posts == 1


@pytest.mark.parametrize('note', [
    'Please reuse existing part 4 for Other part, and use existing context 3 for Other background.',
    '请用元件4对应Other part，背景Other background用3号。',
])
def test_one_reply_can_resolve_two_source_aliases_and_survive_reload(rig, note):
    config, target = rig
    config = config.model_copy(update={'upload_batch_enabled': True})
    batch = f'{ROOT}/batches/{uuid4()}'
    file_id = str(uuid4())
    modified = [list(row) for row in ROWS]
    for row in modified:
        row[2:4] = ['Other background', 'Other part']
    source = b'Experiment,Test run\n' + source_bytes(modified)
    with open_client(config, target) as client:
        client.post(batch, headers=AUTH).raise_for_status()
        item = client.post(f'{batch}/files/{file_id}', headers=AUTH,
                           files={'file': ('readings.csv', source)}).raise_for_status().json()
        prepared = client.post(f'{batch}/prepare', headers=AUTH,
                               json={'version': item['version'], 'fileIds': [file_id]}).raise_for_status().json()
        assert prepared['status'] == 'needs_input'
        assert {issue['code'] for issue in prepared['issues']} == {'part_proof_missing', 'context_proof_missing'}
        repaired = client.post(f'{batch}/prepare', headers=AUTH, json={
            'version': prepared['version'], 'fileIds': [file_id],
            'note': note,
        }).raise_for_status().json()
        assert repaired['status'] == 'ready', repaired['issues']
        assert client.post(f'{batch}/confirm', headers=AUTH, json={'version': prepared['version']}).status_code == 409
        assert len(repaired['files']) == 1 and target.posts == 0
    with open_client(config, target) as client:
        assert client.get(batch, headers=AUTH).raise_for_status().json()['appliedNote'] == note
        extra = str(uuid4())
        attached = client.post(f'{batch}/files/{extra}', headers=AUTH,
                               files={'file': ('extra.gbk', b'synthetic unrelated material')}).raise_for_status().json()
        updated = client.post(f'{batch}/prepare', headers=AUTH, json={
            'version': attached['version'], 'fileIds': [file_id, extra],
        }).raise_for_status().json()
        assert updated['status'] == 'ready', updated['issues']
        assert updated['appliedNote'] == note
        assert {item['kind']: item['objectId'] for item in updated['items'] if item['status'] == 'reuse'} == {
            'method': 2, 'context': 3, 'part': 4,
        }
        rejected = client.post(f'{batch}/prepare', headers=AUTH, json={
            'version': updated['version'], 'fileIds': [file_id, extra],
            'note': 'Please don’t use existing context 3 for Other background.',
        }).raise_for_status().json()
        assert any(issue['code'] == 'unapplied_reference_reply' for issue in rejected['issues'])
        assert target.posts == 0


def test_preflight_reuses_direct_registration_and_blocks_same_name_data_changes(rig):
    config, target = rig
    config = config.model_copy(update={'upload_batch_enabled': True})
    with open_client(config, target) as client:
        assert send(client, f'{ROOT}/{uuid4()}').raise_for_status().json()['status'] == 'verified'
        for rows, expected in [(ROWS, 'ready'), ([list(row) for row in ROWS], 'needs_input')]:
            if expected == 'needs_input':
                rows[0][4] = '123 AU'
            batch = f'{ROOT}/batches/{uuid4()}'
            file_id = str(uuid4())
            client.post(batch, headers=AUTH).raise_for_status()
            item = client.post(f'{batch}/files/{file_id}', headers=AUTH, files={
                'file': ('readings.csv', b'Experiment,Test run\n' + source_bytes(rows)),
            }).raise_for_status().json()
            prepared = client.post(f'{batch}/prepare', headers=AUTH, json={
                'version': item['version'], 'fileIds': [file_id],
            }).raise_for_status().json()
            assert prepared['status'] == expected, prepared
            confirmation = client.post(f'{batch}/confirm', headers=AUTH, json={'version': prepared['version']})
            if expected == 'ready':
                confirmation.raise_for_status()
                completed = wait_batch(client, batch)
                assert completed['status'] == 'complete'
                assert any(item['kind'] == 'experiment' and item['status'] == 'existing' for item in completed['items'])
            else:
                assert confirmation.status_code == 409
        assert target.posts == 1


def test_restored_batch_rechecks_method_steps_before_experiment_write(object_rig):
    config, target = object_rig
    config = config.model_copy(update={'upload_batch_enabled': True})
    batch = f'{ROOT}/batches/{uuid4()}'
    label = contexts.FIELDS['name']
    target.methods.records[17] = {
        'ID': 17, 'name': 'Read synthetic data', 'author': 'Writer', 'date': '2026-11-30',
        'operations': [{'name': 'Review', 'description': 'Read the synthetic record.'}], 'references': [],
    }
    target.contexts.errors['/context/detail/81'] = 503
    rows = [list(row) for row in ROWS]
    for row in rows:
        row[2] = label
    table = b'Experiment,Test run\nMethod ID,17\n' + source_bytes(rows)
    method = (b'# Read synthetic data\n\nDate: 2026-11-30\nAuthor: Writer\n\n## 1. Review\n\n'
              b'Read the synthetic record.\n')
    with open_client(config, target) as client:
        client.post(batch, headers=AUTH).raise_for_status()
        ids = []
        for name, content in [('records.csv', table), ('method.md', method), (contexts.FILE_NAME, contexts.SOURCE)]:
            item_id = str(uuid4())
            ids.append(item_id)
            latest = client.post(f'{batch}/files/{item_id}', headers=AUTH,
                                 files={'file': (name, content)}).raise_for_status().json()
        prepared = client.post(f'{batch}/prepare', headers=AUTH, json={
            'version': latest['version'], 'fileIds': ids,
            'note': f"Context: {label} | {contexts.FIELDS['host']} | other | {contexts.FILE_NAME}",
        }).raise_for_status().json()
        assert prepared['status'] == 'ready', prepared['issues']
        client.post(f'{batch}/confirm', headers=AUTH, json={'version': prepared['version']}).raise_for_status()
        partial = wait_batch(client, batch)
        assert partial['status'] == 'partial' and target.posts == 0
        old_context = next(item for item in partial['items'] if item['kind'] == 'context')
        assert old_context['status'] == 'awaiting_readback'

    del target.contexts.errors['/context/detail/81']
    target.methods.records[17]['operations'][0]['description'] = 'The stored step changed.'
    with open_client(config, target) as client:
        client.post(f'{batch}/resume', headers=AUTH, json={'version': prepared['version']}).raise_for_status()
        final = wait_batch(client, batch)
        results = {item['kind']: item for item in final['items'] if item['kind'] != 'file'}
        assert final['status'] == 'partial' and target.posts == 0
        assert results['context']['status'] == 'verified' and results['context']['reportUrl'] == old_context['reportUrl']
        assert results['experiment']['issues'][0]['code'] == 'reference_changed'
    assert len(target.contexts.received) == 1 and not target.methods.received
