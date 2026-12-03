"""Tests for v2 single-experiment record lookup, continuation, and revision."""
import ast
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from assistant.App import create_app
from assistant.Settings import Settings
from assistant.application.agent.AgentLoop import MAX_CONTEXT_CHARS, _apply_context_budget
from ModelReplies import model_content
from QueryErrors import expect_plan_unverified


def v2_client(proposals, upstream, **settings):
    calls: list[dict] = []

    def model(request):
        payload = json.loads(json.loads(request.content)['messages'][-1]['content'])
        calls.append(payload)
        entry = proposals[payload['message']]
        if callable(entry):
            reply = entry(payload)
        elif isinstance(entry, list):
            index = min(len([c for c in calls if c['message'] == payload['message']]) - 1, len(entry) - 1)
            reply = entry[index]
        else:
            reply = entry
        return httpx.Response(200, json={'choices': [
            {'message': {'content': model_content(request, reply)}, 'finish_reason': 'stop'},
        ]})

    config = Settings(
        access_mode='shared', scope_confirmed=True, scope_key='fixture',
        gpcs_url='http://fixture', model_url='http://model/v1', model_name='fixture',
        query_orchestrator_mode='v2', max_model_calls=2, **settings,
    )
    client = TestClient(create_app(
        config, gpcs_transport=httpx.MockTransport(upstream), model_transport=httpx.MockTransport(model),
    ))
    return client, calls


def ask(client, request_id, message, prior=None, **fields):
    body = {'requestId': request_id, 'scopeKey': 'fixture', 'locale': 'zh', 'message': message, **fields}
    if prior is not None:
        body['conversationId'] = prior['conversationId']
    response = client.post('/assistant/query', json=body)
    assert response.status_code == 200, response.text
    return response.json()


def record_upstream(records_by_exp, *, search_matches=None, summaries=None, methods=None, parts=None):
    reads: list[str] = []

    def handler(request):
        path = request.url.path
        if path == '/api/part/view':
            if 'query' in request.url.params:
                reads.append(f'{path}?{request.url.params["query"]}')
            return httpx.Response(200, json={'items': parts or []})
        reads.append(path)
        if path == '/api/experiment/view':
            return httpx.Response(200, json={'items': search_matches or []})
        if path == '/api/experiment/summaries':
            ids = request.url.params.get_list('ID')
            items = summaries if summaries is not None else [
                {'ID': int(item['ID']), 'name': item['name'], 'recordCount': 1}
                for item in (search_matches or []) if str(item['ID']) in ids
            ]
            return httpx.Response(200, json={'generation': 'g1', 'items': items})
        if path.startswith('/api/experiment/detail/'):
            exp_id = int(path.rsplit('/', 1)[-1])
            if exp_id not in records_by_exp:
                return httpx.Response(404)
            entry = records_by_exp[exp_id]
            return httpx.Response(200, json={
                'ID': exp_id, 'name': entry['name'], 'records': entry['records'],
                'methodID': entry.get('methodID'),
            })
        if path.startswith('/api/method/detail/'):
            mid = int(path.rsplit('/', 1)[-1])
            if methods and mid in methods:
                return httpx.Response(200, json=methods[mid])
            return httpx.Response(404)
        if path.startswith('/api/part/') and path.endswith('/experiments'):
            pid = int(path.split('/')[-2])
            return httpx.Response(200, json={
                'partId': pid, 'generation': 'g1',
                'items': [{'experimentId': 386, 'name': 'Exp 386', 'relation': 'direct',
                           'methodId': None, 'methodName': None, 'methodState': 'unregistered',
                           'methodSourceState': 'null',
                           'evidence': {'recordId': '1_5', 'recordIndex': 0, 'contextId': None}, 'missing': []}],
                'total': 1, 'counts': {'directExperiments': 1, 'contextExperiments': 0, 'allExperiments': 1},
                'partial': False, 'hasMore': False, 'nextCursor': None,
            })
        if path.startswith('/api/part/detail/'):
            pid = int(path.rsplit('/', 1)[-1])
            return httpx.Response(200, json={'ID': pid, 'name': f'Part-{pid}'})
        raise AssertionError(f'Unexpected GPCS request: {path}')

    return handler, reads


def test_record_guard_does_not_import_legacy_resume_or_conversation():
    path = Path(__file__).resolve().parents[1] / 'src' / 'assistant' / 'application' / 'agent' / 'RecordGuard.py'
    tree = ast.parse(path.read_text(encoding='utf-8'))
    imported = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    for target in imported:
        assert 'RecordResume' not in target, f'Forbidden import {target}'
        assert 'conversation' not in target, f'Forbidden import {target}'
        assert 'ConditionFields' not in target, f'Forbidden import {target}'


def test_direct_record_lookup_projects_missing_value_and_source_columns():
    question = 'What is the saved value, unit and source link of record 1_5 in experiment 386?'
    proposal = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '386'}, 'recordId': '1_5'},
        'presentation': {'columns': ['measurementName', 'unit']},
    }
    handler, reads = record_upstream({
        386: {'name': 'Exp 386', 'records': [{'ID': '1_5', 'name': 'Fluorescence', 'value': 0.125, 'unit': 'AU'}]},
    })
    client, calls = v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        reads.clear()
        answer = ask(client, 'direct-rec', question, locale='en')
    assert answer['status'] == 'answer'
    assert reads == ['/api/experiment/detail/386']
    assert len(calls) == 1
    assert 'value' in answer['display']['columns']
    assert 'source' in answer['display']['columns']
    assert [(f['recordId'], f['value'], f['unit']) for f in answer['facts']] == [('1_5', 0.125, 'AU')]


def test_missing_experiment_accepts_chinese_unresolved_and_full_catalog_title_supply():
    t1 = '请查一下记录 1_5 的原始测量值、单位和来源链接。'
    t2 = '所属实验是 20260616-Yeast Part Characterisation'
    title = '20260616-Yeast Part Characterisation'
    p1 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'reference', 'reference': 'demonstrative', 'type': 'experiment'}, 'recordId': '1_5'},
        'presentation': {'columns': ['value', 'unit', 'source']},
        'unresolvedRequirements': ['未指明记录 1_5 所属的实验'],
    }
    p2 = {
        'continuation': 'clarification',
        'action': {'tool': 'record_measurements', 'target': {'mode': 'name', 'type': 'experiment', 'value': title, 'match': 'exact'}, 'recordId': '1_5'},
    }
    handler, reads = record_upstream(
        {386: {'name': title, 'records': [{'ID': '1_5', 'name': 'OD600', 'value': 0.82, 'unit': 'AU'}]}},
        search_matches=[{'ID': 386, 'name': title}],
    )
    client, calls = v2_client({t1: p1, t2: p2}, handler)
    with client:
        client.get('/assistant/capabilities')
        reads.clear()
        r1 = ask(client, 'missing-exp-1', t1)
        assert r1['status'] == 'clarification'
        assert reads == []
        assert len(calls) == 1
        r2 = ask(client, 'missing-exp-2', t2, r1)
    assert r2['status'] == 'answer'
    assert reads == ['/api/experiment/view', '/api/experiment/detail/386']
    assert '/api/part/view' not in reads
    assert len(calls) == 2
    assert r2['display']['columns'] == ['value', 'unit', 'source']
    assert [(f['experimentId'], f['recordId'], f['value']) for f in r2['facts']] == [('386', '1_5', 0.82)]


def test_supply_experiment_and_simultaneous_record_correction_in_one_call():
    t1 = '帮我查记录 1_5 的测量名称、数值和来源。'
    t2 = '所属实验是 386，刚才记录号写错了，正确的是 9_1。'
    p1 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'reference', 'reference': 'demonstrative', 'type': 'experiment'}, 'recordId': '1_5'},
        'presentation': {'columns': ['measurementName', 'value', 'source']},
        'unresolvedRequirements': ['缺少所属实验'],
    }
    p2 = {
        'continuation': 'clarification',
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '386'}, 'recordId': '9_1'},
    }
    handler, reads = record_upstream({
        386: {'name': 'Exp 386', 'records': [
            {'ID': '1_5', 'name': 'Old', 'value': 1, 'unit': ''},
            {'ID': '9_1', 'name': 'Corrected', 'value': 42.5, 'unit': 'uM'},
        ]},
    })
    client, calls = v2_client({t1: p1, t2: p2}, handler)
    with client:
        client.get('/assistant/capabilities')
        reads.clear()
        r1 = ask(client, 'simul-1', t1)
        assert r1['status'] == 'clarification' and reads == []
        r2 = ask(client, 'simul-2', t2, r1)
    assert r2['status'] == 'answer'
    assert reads == ['/api/experiment/detail/386']
    assert len(calls) == 2
    assert r2['display']['columns'] == ['measurementName', 'value', 'source']
    assert [(f['recordId'], f['measureName'], f['value']) for f in r2['facts']] == [('9_1', 'Corrected', 42.5)]


def test_catalog_miss_retains_corrected_record_id_without_legacy_offsets():
    t1 = '查记录 1_5 的值和来源。'
    t2 = '所属实验是 Missing-Exp-Title，另外记录号正确的是 9_1。'
    t3 = '抱歉，用实验 386。'
    p1 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'reference', 'reference': 'demonstrative', 'type': 'experiment'}, 'recordId': '1_5'},
        'presentation': {'columns': ['value', 'source']},
    }
    p2 = {
        'continuation': 'clarification',
        'action': {'tool': 'record_measurements', 'target': {'mode': 'name', 'type': 'experiment', 'value': 'Missing-Exp-Title', 'match': 'exact'}, 'recordId': '9_1'},
    }
    p3 = {
        'continuation': 'clarification',
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '386'}, 'recordId': '9_1'},
    }
    handler, reads = record_upstream(
        {386: {'name': 'Exp 386', 'records': [{'ID': '9_1', 'name': 'Target', 'value': 7, 'unit': ''}]}},
        search_matches=[],
    )
    client, calls = v2_client({t1: p1, t2: p2, t3: p3}, handler)
    with client:
        client.get('/assistant/capabilities')
        reads.clear()
        r1 = ask(client, 'miss-1', t1)
        r2 = ask(client, 'miss-2', t2, r1)
        assert r2['status'] == 'clarification'
        assert reads == ['/api/experiment/view']
        r3 = ask(client, 'miss-3', t3, r2)
    assert r3['status'] == 'answer'
    assert calls[-1]['pendingTask']['verified']['action']['recordId'] == '9_1'
    assert [(f['recordId'], f['value']) for f in r3['facts']] == [('9_1', 7)]


def test_post_empty_record_revision_keeps_experiment_and_columns_even_with_other_page():
    t1 = '查实验 386 中记录 99999_7 的原始值、单位和来源。'
    t2 = '行号更正为 3_1，所属实验和列都照旧。'
    p1 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '386'}, 'recordId': '99999_7'},
        'presentation': {'columns': ['value', 'unit', 'source']},
    }
    p2 = {
        'continuation': 'revision',
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '386'}, 'recordId': '3_1'},
    }
    handler, reads = record_upstream({
        386: {'name': 'Exp 386', 'records': [{'ID': '3_1', 'name': 'GFP', 'value': 123, 'unit': 'RFU'}]},
    })
    client, calls = v2_client({t1: p1, t2: p2}, handler)
    with client:
        client.get('/assistant/capabilities')
        reads.clear()
        r1 = ask(client, 'empty-rev-1', t1)
        assert r1['status'] == 'empty'
        assert reads == ['/api/experiment/detail/386']
        reads.clear()
        r2 = ask(client, 'empty-rev-2', t2, r1, pageObject={'type': 'experiment', 'id': '999'})
    assert r2['status'] == 'answer'
    assert reads == ['/api/experiment/detail/386']
    assert len(calls) == 2
    assert r2['display']['columns'] == ['value', 'unit', 'source']
    assert [(f['recordId'], f['value'], f['unit']) for f in r2['facts']] == [('3_1', 123, 'RFU')]


@pytest.mark.parametrize('switch_mode', ['id', 'name'])
def test_experiment_switch_clears_old_record_id_and_awaits_new_record(switch_mode):
    t1 = '查实验 386 的记录 1_5 的值和来源。'
    t2 = '换成实验 400' if switch_mode == 'id' else '换成实验 Target-Run-B'
    t3 = '查里面的记录 2_2'
    p1 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '386'}, 'recordId': '1_5'},
        'presentation': {'columns': ['value', 'source']},
    }
    p2_target = (
        {'mode': 'id', 'type': 'experiment', 'id': '400'}
        if switch_mode == 'id'
        else {'mode': 'name', 'type': 'experiment', 'value': 'Target-Run-B', 'match': 'exact'}
    )
    # Model erroneously echoes old recordId 1_5; guard must clear it and ask for the new record.
    p2 = {
        'continuation': 'revision',
        'action': {'tool': 'record_measurements', 'target': p2_target, 'recordId': '1_5'},
    }
    p3 = {
        'continuation': 'clarification',
        'action': {'tool': 'record_measurements', 'target': p2_target, 'recordId': '2_2'},
    }
    handler, reads = record_upstream(
        {
            386: {'name': 'Exp 386', 'records': [{'ID': '1_5', 'name': 'A', 'value': 1, 'unit': ''}]},
            400: {'name': 'Target-Run-B', 'records': [{'ID': '2_2', 'name': 'B', 'value': 9, 'unit': ''}]},
        },
        search_matches=[{'ID': 400, 'name': 'Target-Run-B'}],
    )
    client, _ = v2_client({t1: p1, t2: p2, t3: p3}, handler)
    with client:
        client.get('/assistant/capabilities')
        reads.clear()
        r1 = ask(client, 'sw-1', t1)
        assert r1['status'] == 'answer'
        reads.clear()
        r2 = ask(client, 'sw-2', t2, r1)
        assert r2['status'] == 'clarification'
        assert reads == []
        r3 = ask(client, 'sw-3', t3, r2)
    assert r3['status'] == 'answer'
    assert [(f['experimentId'], f['recordId'], f['value']) for f in r3['facts']] == [('400', '2_2', 9)]


def test_duplicate_experiment_title_text_selection_and_candidate_changed():
    t1 = '查实验 Shared-Title 的记录 1_5 的值和来源。'
    t2 = '选实验 17'
    p1 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'name', 'type': 'experiment', 'value': 'Shared-Title', 'match': 'exact'}, 'recordId': '1_5'},
        'presentation': {'columns': ['value', 'source']},
    }

    def p2(payload):
        cand_id = payload['currentCandidates'][0]['candidateId']
        return {
            'candidateId': cand_id,
            'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '17'}, 'recordId': '1_5'},
        }

    handler, reads = record_upstream(
        {
            17: {'name': 'Shared-Title', 'records': [{'ID': '1_5', 'name': 'Hit', 'value': 3.14, 'unit': 'mM'}]},
            18: {'name': 'Shared-Title', 'records': [{'ID': '1_5', 'name': 'Other', 'value': 9.99, 'unit': 'mM'}]},
        },
        search_matches=[{'ID': 17, 'name': 'Shared-Title'}, {'ID': 18, 'name': 'Shared-Title'}],
    )
    client, _ = v2_client({t1: p1, t2: p2}, handler)
    with client:
        client.get('/assistant/capabilities')
        reads.clear()
        r1 = ask(client, 'dup-1', t1)
        assert r1['status'] == 'clarification' and len(r1['candidates']) == 2
        reads.clear()
        r2 = ask(client, 'dup-2', t2, r1)
    assert r2['status'] == 'answer'
    # Only candidate 17 was inspected, never 18.
    assert '/api/experiment/detail/18' not in reads
    assert [(f['experimentId'], f['recordId'], f['value']) for f in r2['facts']] == [('17', '1_5', 3.14)]


def test_binary_experiment_pair_in_original_question_resolves_by_ordinal():
    t1 = '不确定记录 1_5 属于实验 17 还是实验 386，请让我先确认。'
    t2 = '选第一个'
    p1 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'reference', 'reference': 'demonstrative', 'type': 'experiment'}, 'recordId': '1_5'},
        'presentation': {'columns': ['value', 'source']},
    }
    p2 = {
        'continuation': 'clarification',
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '17'}, 'recordId': '1_5'},
    }
    handler, reads = record_upstream({
        17: {'name': 'Exp 17', 'records': [{'ID': '1_5', 'name': 'First', 'value': 5, 'unit': ''}]},
    })
    client, _ = v2_client({t1: p1, t2: p2}, handler)
    with client:
        client.get('/assistant/capabilities')
        reads.clear()
        r1 = ask(client, 'pair-1', t1)
        assert r1['status'] == 'clarification' and reads == []
        r2 = ask(client, 'pair-2', t2, r1)
    assert r2['status'] == 'answer'
    assert reads == ['/api/experiment/detail/17']
    assert [(f['experimentId'], f['value']) for f in r2['facts']] == [('17', 5)]


@pytest.mark.parametrize('reply', [
    '实验 386？',
    '是实验 386 吗？',
    'Is it experiment 386?',
    '可能是实验 386',
    '不是实验 386',
    '样本 386',
    'sample 386',
    '实验 17 或 386',
])
def test_uncertain_question_excluded_or_sample_replies_keep_pending_without_get(reply):
    t1 = '查记录 1_5 的值和来源。'
    p1 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'reference', 'reference': 'demonstrative', 'type': 'experiment'}, 'recordId': '1_5'},
        'presentation': {'columns': ['value', 'source']},
    }
    # Even if model aggressively tries to bind experiment 386, RecordGuard must refuse and preserve pending.
    p2 = {
        'continuation': 'clarification',
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '386'}, 'recordId': '1_5'},
    }
    t3 = '确认是实验 386。'
    p3 = p2
    handler, reads = record_upstream({
        386: {'name': 'Exp 386', 'records': [{'ID': '1_5', 'name': 'Safe', 'value': 8, 'unit': ''}]},
    })
    client, _ = v2_client({t1: p1, reply: p2, t3: p3}, handler)
    with client:
        client.get('/assistant/capabilities')
        reads.clear()
        r1 = ask(client, 'neg-1', t1)
        r2 = ask(client, 'neg-2', reply, r1)
        assert r2['status'] == 'clarification'
        assert reads == []
        # Pending recordId and columns remain intact for Turn 3!
        r3 = ask(client, 'neg-3', t3, r2)
    assert r3['status'] == 'answer'
    assert reads == ['/api/experiment/detail/386']
    assert r3['display']['columns'] == ['value', 'source']


@pytest.mark.parametrize('reply', [
    'Could you use experiment 386, please?',
    "It's experiment 386 not 12",
    '是实验 386 不是 12',
    '不是实验 12 是实验 386',
])
def test_polite_directive_and_unpunctuated_contrast_bind_positive_experiment(reply):
    t1 = '查记录 1_5 的值和来源。'
    p1 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'reference', 'reference': 'demonstrative', 'type': 'experiment'}, 'recordId': '1_5'},
        'presentation': {'columns': ['value', 'source']},
    }
    p2 = {
        'continuation': 'clarification',
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '386'}, 'recordId': '1_5'},
    }
    handler, reads = record_upstream({
        386: {'name': 'Exp 386', 'records': [{'ID': '1_5', 'name': 'Pos', 'value': 11, 'unit': ''}]},
    })
    client, _ = v2_client({t1: p1, reply: p2}, handler)
    with client:
        client.get('/assistant/capabilities')
        reads.clear()
        r1 = ask(client, 'pos-1', t1)
        r2 = ask(client, 'pos-2', reply, r1)
    assert r2['status'] == 'answer'
    assert reads == ['/api/experiment/detail/386']


def test_model_abstention_preserves_saved_record_id_and_columns():
    t1 = '查记录 1_5 的值和来源。'
    t2 = '我还没查到实验编号'
    t3 = '查到了，是实验 386。'
    p1 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'reference', 'reference': 'demonstrative', 'type': 'experiment'}, 'recordId': '1_5'},
        'presentation': {'columns': ['value', 'source']},
    }
    p2 = {'action': {'tool': 'clarification', 'missingSlot': 'target', 'missingTarget': 'experiment'}}
    p3 = {
        'continuation': 'clarification',
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '386'}, 'recordId': '1_5'},
    }
    handler, reads = record_upstream({
        386: {'name': 'Exp 386', 'records': [{'ID': '1_5', 'name': 'Kept', 'value': 6, 'unit': ''}]},
    })
    client, calls = v2_client({t1: p1, t2: p2, t3: p3}, handler)
    with client:
        client.get('/assistant/capabilities')
        reads.clear()
        r1 = ask(client, 'abs-1', t1)
        r2 = ask(client, 'abs-2', t2, r1)
        assert r2['status'] == 'clarification' and reads == []
        r3 = ask(client, 'abs-3', t3, r2)
    assert r3['status'] == 'answer'
    assert calls[-1]['pendingTask']['verified']['action']['recordId'] == '1_5'
    assert r3['display']['columns'] == ['value', 'source']


def test_missed_record_correction_triggers_retry_and_reads_only_corrected_record():
    t1 = '查记录 1_5 的值和来源。'
    t2 = '所属实验是 386，顺便记录号写错了，正确的是 9_1。'
    p1 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'reference', 'reference': 'demonstrative', 'type': 'experiment'}, 'recordId': '1_5'},
        'presentation': {'columns': ['value', 'source']},
    }
    p2_stale = {
        'continuation': 'clarification',
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '386'}, 'recordId': '1_5'},
    }
    p2_fixed = {
        'continuation': 'clarification',
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '386'}, 'recordId': '9_1'},
    }
    handler, reads = record_upstream({
        386: {'name': 'Exp 386', 'records': [
            {'ID': '1_5', 'name': 'Stale', 'value': 1, 'unit': ''},
            {'ID': '9_1', 'name': 'Fixed', 'value': 99, 'unit': ''},
        ]},
    })
    client, calls = v2_client({t1: p1, t2: [p2_stale, p2_fixed]}, handler)
    with client:
        client.get('/assistant/capabilities')
        reads.clear()
        r1 = ask(client, 'miss-corr-1', t1)
        r2 = ask(client, 'miss-corr-2', t2, r1)
    assert r2['status'] == 'answer'
    assert len(calls) == 3
    assert 'validationFeedback' in calls[-1]
    assert reads == ['/api/experiment/detail/386']
    assert [(f['recordId'], f['value']) for f in r2['facts']] == [('9_1', 99)]


@pytest.mark.parametrize('question,proposed_record', [
    ('请查实验 386 的记录（例如 B-50），实际没有给编号。', 'B-50'),
    ('格式示例：记录 B-50。请查实验 386 的记录 1_5。', 'B-50'),
    ('仅当温度 > 30 C 时查记录 1_5 的值。', '1_5'),
    ('查记录 1_5 和 1_6 的值。', '1_5'),
    ('查实验 386 的记录 1_5 及登记的方法。', '1_5'),
])
def test_example_record_and_unsupported_extras_are_never_executed_or_saved(question, proposed_record):
    proposal = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'reference', 'reference': 'demonstrative', 'type': 'experiment'}, 'recordId': proposed_record},
        'presentation': {'columns': ['value']},
    }
    handler, reads = record_upstream({386: {'name': 'Exp 386', 'records': []}})
    client, _ = v2_client({question: [proposal, proposal]}, handler)
    with client:
        client.get('/assistant/capabilities')
        reads.clear()
        expect_plan_unverified(client, 'reject-bad-rec', question)
    assert reads == []


def test_write_intent_on_record_lookup_returns_readonly_unsupported():
    question = '请把实验 386 记录 1_5 保存新值 99。'
    proposal = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '386'}, 'recordId': '1_5'},
    }
    handler, reads = record_upstream({386: {'name': 'Exp 386', 'records': []}})
    client, _ = v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        reads.clear()
        ans = ask(client, 'readonly-rec', question)
    assert ans['status'] == 'unsupported'
    assert reads == []


@pytest.mark.parametrize('target_tool', ['part_experiments', 'experiment_method'])
def test_topic_switch_from_pending_record_clears_pending_for_migrated_and_unmigrated_tools(target_tool):
    t1 = '查记录 1_5 的值和来源。'
    t2 = '算了，帮我查元件 8 关联了哪些实验。' if target_tool == 'part_experiments' else '算了，帮我查实验 386 登记的方法。'
    p1 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'reference', 'reference': 'demonstrative', 'type': 'experiment'}, 'recordId': '1_5'},
        'presentation': {'columns': ['value', 'source']},
    }
    if target_tool == 'part_experiments':
        p2 = {
            'continuation': 'new',
            'action': {'tool': 'part_experiments', 'target': {'mode': 'id', 'type': 'part', 'id': '8'},
                       'relationshipKinds': ['direct-records', 'context-records']},
        }
    else:
        p2 = {
            'continuation': 'new',
            'action': {'tool': 'experiment_method', 'content': 'registration',
                       'target': {'mode': 'id', 'type': 'experiment', 'id': '386'}},
            'requirements': [{'role': 'target', 'path': 'action.content', 'quote': '登记的方法'}],
        }
    handler, reads = record_upstream(
        {386: {'name': 'Exp 386', 'records': [], 'methodID': 42}},
        methods={42: {'ID': 42, 'name': 'Protocol-42', 'operations': []}},
    )
    client, _ = v2_client({t1: p1, t2: p2}, handler)
    with client:
        client.get('/assistant/capabilities')
        reads.clear()
        r1 = ask(client, 'switch-1', t1)
        assert r1['status'] == 'clarification' and reads == []
        r2 = ask(client, 'switch-2', t2, r1)
    assert r2['status'] == 'answer'
    if target_tool == 'part_experiments':
        assert '/api/part/detail/8' in reads
    else:
        assert reads == ['/api/experiment/detail/386', '/api/method/detail/42']


def test_no_spurious_part_catalog_probe_during_record_clarification_after_part_query():
    t1 = '列出元件 8 关联了哪些实验。'
    t2 = '查记录 1_5 的值和来源。'
    t3 = '它属于实验 386。'
    p1 = {
        'action': {'tool': 'part_experiments', 'target': {'mode': 'id', 'type': 'part', 'id': '8'},
                   'relationshipKinds': ['direct-records', 'context-records']},
    }
    p2 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'reference', 'reference': 'demonstrative', 'type': 'experiment'}, 'recordId': '1_5'},
        'presentation': {'columns': ['value', 'source']},
    }
    p3 = {
        'continuation': 'clarification',
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '386'}, 'recordId': '1_5'},
    }
    handler, reads = record_upstream({
        386: {'name': 'Exp 386', 'records': [{'ID': '1_5', 'name': 'Val', 'value': 4, 'unit': ''}]},
    })
    client, _ = v2_client({t1: p1, t2: p2, t3: p3}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'noprobe-1', t1)
        assert r1['status'] == 'answer'
        reads.clear()
        r2 = ask(client, 'noprobe-2', t2, r1)
        assert r2['status'] == 'clarification'
        assert reads == []
        r3 = ask(client, 'noprobe-3', t3, r2)
    assert r3['status'] == 'answer'
    assert '/api/part/view' not in reads
    assert reads == ['/api/experiment/detail/386']


def test_context_budget_drops_oldest_recent_turns_without_truncating_ids():
    request = {
        'message': 'test',
        'recentTurns': [{'tool': 'part_experiments', 'partId': str(1000 + i)} for i in range(60)],
        'pendingTask': {
            'question': '查记录 1_5',
            'missingSlot': 'target',
            'verified': {'action': {'tool': 'record_measurements', 'recordId': 'LONG_RECORD_ID_999_ALPHA'}},
        },
        'previousObject': {'type': 'part', 'id': '1059'},
    }
    _apply_context_budget(request, limit=MAX_CONTEXT_CHARS)
    projected = {k: request[k] for k in ('recentTurns', 'pendingTask') if k in request}
    assert len(json.dumps(projected, ensure_ascii=False, separators=(',', ':'))) <= MAX_CONTEXT_CHARS
    assert request['pendingTask']['verified']['action']['recordId'] == 'LONG_RECORD_ID_999_ALPHA'
    if 'recentTurns' in request:
        assert request['recentTurns'][-1]['partId'] == '1059'


def test_record_only_correction_updates_pending_record_id_before_experiment_supply():
    t1 = '查记录 1_5 的值和来源。'
    t2 = '记录号其实是 9_1，所属实验我稍后再补。'
    t3 = '所属实验是 386。'
    p1 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'reference', 'reference': 'demonstrative', 'type': 'experiment'}, 'recordId': '1_5'},
        'presentation': {'columns': ['value', 'source']},
    }
    p2 = {
        'continuation': 'clarification',
        'action': {'tool': 'record_measurements', 'target': {'mode': 'reference', 'reference': 'demonstrative', 'type': 'experiment'}, 'recordId': '9_1'},
    }
    p3 = {
        'continuation': 'clarification',
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '386'}, 'recordId': '9_1'},
    }
    handler, reads = record_upstream({
        386: {'name': 'Exp 386', 'records': [{'ID': '9_1', 'name': 'Updated', 'value': 15, 'unit': ''}]},
    })
    client, calls = v2_client({t1: p1, t2: p2, t3: p3}, handler)
    with client:
        client.get('/assistant/capabilities')
        reads.clear()
        r1 = ask(client, 'reconly-1', t1)
        r2 = ask(client, 'reconly-2', t2, r1)
        assert r2['status'] == 'clarification' and reads == []
        r3 = ask(client, 'reconly-3', t3, r2)
    assert r3['status'] == 'answer'
    assert calls[-1]['pendingTask']['verified']['action']['recordId'] == '9_1'
    assert [(f['recordId'], f['value']) for f in r3['facts']] == [('9_1', 15)]


def test_duplicate_experiment_candidate_disappeared_returns_409_candidate_changed():
    t1 = '查实验 Shared-Title 的记录 1_5。'
    t2 = '选实验 17'
    p1 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'name', 'type': 'experiment', 'value': 'Shared-Title', 'match': 'exact'}, 'recordId': '1_5'},
    }
    # Experiment 17 exists during search summaries, then returns 404 on detail check.
    handler, _ = record_upstream(
        {18: {'name': 'Shared-Title', 'records': []}},
        search_matches=[{'ID': 17, 'name': 'Shared-Title'}, {'ID': 18, 'name': 'Shared-Title'}],
    )
    client, _ = v2_client({t1: p1, t2: p1}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'gone-1', t1)
        assert r1['status'] == 'clarification' and len(r1['candidates']) == 2
        res = client.post('/assistant/query', json={
            'requestId': 'gone-2', 'conversationId': r1['conversationId'],
            'scopeKey': 'fixture', 'locale': 'zh', 'message': t2,
        })
    assert res.status_code == 409
    assert res.json()['code'] == 'candidate_changed'


def test_duplicate_part_selection_then_switch_to_experiment_method_zero_regression():
    t1 = '查元件 DupPart 关联了哪些实验。'
    t2 = '选元件 101'
    t3 = '那实验 386 登记的方法是什么？'
    p1 = {
        'action': {'tool': 'part_experiments', 'target': {'mode': 'name', 'type': 'part', 'value': 'DupPart', 'match': 'exact'},
                   'relationshipKinds': ['direct-records', 'context-records']},
    }

    def p2(payload):
        cand_id = payload['currentCandidates'][0]['candidateId']
        return {
            'candidateId': cand_id,
            'action': {'tool': 'part_experiments', 'target': {'mode': 'id', 'type': 'part', 'id': '101'},
                       'relationshipKinds': ['direct-records', 'context-records']},
        }

    p3 = {
        'continuation': 'new',
        'action': {'tool': 'experiment_method', 'content': 'registration',
                   'target': {'mode': 'id', 'type': 'experiment', 'id': '386'}},
        'requirements': [{'role': 'target', 'path': 'action.content', 'quote': '登记的方法'}],
    }

    def handler(request):
        path = request.url.path
        if path == '/api/part/view':
            if 'filter' in request.url.params or 'query' in request.url.params:
                return httpx.Response(200, json={'items': [{'ID': 101, 'name': 'DupPart'}, {'ID': 102, 'name': 'DupPart'}]})
            return httpx.Response(200, json={'items': []})
        if path == '/api/part/detail/101':
            return httpx.Response(200, json={'ID': 101, 'name': 'DupPart'})
        if path == '/api/part/detail/102':
            return httpx.Response(200, json={'ID': 102, 'name': 'DupPart'})
        if path == '/api/part/101/experiments':
            return httpx.Response(200, json={
                'partId': 101, 'generation': 'g1',
                'items': [{'experimentId': 386, 'name': 'Exp 386', 'relation': 'direct',
                           'methodId': None, 'methodName': None, 'methodState': 'unregistered',
                           'methodSourceState': 'null',
                           'evidence': {'recordId': '1_5', 'recordIndex': 0, 'contextId': None}, 'missing': []}],
                'total': 1, 'counts': {'directExperiments': 1, 'contextExperiments': 0, 'allExperiments': 1},
                'partial': False, 'hasMore': False, 'nextCursor': None,
            })
        if path == '/api/experiment/detail/386':
            return httpx.Response(200, json={'ID': 386, 'name': 'Exp 386', 'records': [], 'methodID': 42})
        if path == '/api/method/detail/42':
            return httpx.Response(200, json={'ID': 42, 'name': 'Proto', 'operations': []})
        raise AssertionError(path)

    client, calls = v2_client({t1: p1, t2: p2, t3: p3}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'part-dup-1', t1)
        assert r1['status'] == 'clarification' and len(r1['candidates']) == 2
        r2 = ask(client, 'part-dup-2', t2, r1)
        assert r2['status'] == 'answer'
        r3 = ask(client, 'part-dup-3', t3, r2)
    assert r3['status'] == 'answer'
    assert r3['experimentMethod']['registrationState'] == 'verified'
    assert len(calls) == 3


@pytest.mark.parametrize('uncertain_reply', [
    '我还不确定，先查实验 386',
    '我不太确定，实验 386',
    '我还不确定，实验 386',
])
@pytest.mark.parametrize('model_abstains', [False, True])
def test_uncertain_reply_with_negated_confirm_blocks_lookup_and_accepts_model_abstention(uncertain_reply, model_abstains):
    t1 = '查记录 1_5 的值和来源。'
    p1 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'reference', 'reference': 'demonstrative', 'type': 'experiment'}, 'recordId': '1_5'},
        'presentation': {'columns': ['value', 'source']},
    }
    p2 = (
        {'action': {'tool': 'clarification', 'missingSlot': 'target', 'missingTarget': 'experiment'}}
        if model_abstains
        else {'continuation': 'clarification', 'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '386'}, 'recordId': '1_5'}}
    )
    handler, reads = record_upstream({386: {'name': 'Exp 386', 'records': [{'ID': '1_5', 'name': 'X', 'value': 1, 'unit': ''}]}})
    client, calls = v2_client({t1: p1, uncertain_reply: p2}, handler)
    with client:
        client.get('/assistant/capabilities')
        reads.clear()
        r1 = ask(client, 'neg-conf-1', t1)
        assert r1['status'] == 'clarification' and reads == []
        r2 = ask(client, 'neg-conf-2', uncertain_reply, r1)
    assert r2['status'] == 'clarification'
    assert reads == []
    assert len(calls) == 2


def test_uncertain_experiment_with_certain_record_correction_updates_pending_record():
    t1 = '查记录 1_5 的值和来源。'
    t2 = '所属实验我还不知道，但记录号写错了，正确的是 9_1。'
    t3 = '查到了，所属实验是 386。'
    p1 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'reference', 'reference': 'demonstrative', 'type': 'experiment'}, 'recordId': '1_5'},
        'presentation': {'columns': ['value', 'source']},
    }
    p2 = {
        'continuation': 'clarification',
        'action': {'tool': 'record_measurements', 'target': {'mode': 'reference', 'reference': 'demonstrative', 'type': 'experiment'}, 'recordId': '9_1'},
    }
    p3 = {
        'continuation': 'clarification',
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '386'}, 'recordId': '9_1'},
    }
    handler, reads = record_upstream({
        386: {'name': 'Exp 386', 'records': [{'ID': '9_1', 'name': 'Updated', 'value': 22, 'unit': 'u'}]},
    })
    client, calls = v2_client({t1: p1, t2: p2, t3: p3}, handler)
    with client:
        client.get('/assistant/capabilities')
        reads.clear()
        r1 = ask(client, 'unc-corr-1', t1)
        r2 = ask(client, 'unc-corr-2', t2, r1)
        assert r2['status'] == 'clarification' and reads == []
        r3 = ask(client, 'unc-corr-3', t3, r2)
    assert r3['status'] == 'answer'
    assert calls[-1]['pendingTask']['verified']['action']['recordId'] == '9_1'
    assert [(f['recordId'], f['value']) for f in r3['facts']] == [('9_1', 22)]


def test_new_experimentless_record_query_after_previous_lookup_does_not_inherit_experiment():
    t1 = '查实验 386 记录 3_1 的值。'
    t2 = '请查一下记录 4_2 的原始值和单位。'
    p1 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '386'}, 'recordId': '3_1'},
    }
    p2 = {
        'continuation': 'new',
        'action': {'tool': 'record_measurements', 'target': {'mode': 'reference', 'reference': 'demonstrative', 'type': 'experiment'}, 'recordId': '4_2'},
        'unresolvedRequirements': ['缺少所属实验'],
    }
    handler, reads = record_upstream({
        386: {'name': 'Exp 386', 'records': [
            {'ID': '3_1', 'name': 'A', 'value': 10, 'unit': 'u'},
            {'ID': '4_2', 'name': 'B', 'value': 20, 'unit': 'u'},
        ]},
    })
    client, _ = v2_client({t1: p1, t2: p2}, handler)
    with client:
        client.get('/assistant/capabilities')
        reads.clear()
        r1 = ask(client, 'noinh-1', t1)
        assert r1['status'] == 'answer'
        reads.clear()
        r2 = ask(client, 'noinh-2', t2, r1)
    assert r2['status'] == 'clarification'
    assert reads == []


def test_bare_non_experiment_reply_keeps_pending_record_clarification():
    t1 = '查记录 1_5 的值和来源。'
    t2 = '元件 874'
    t3 = '实验 386'
    p1 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'reference', 'reference': 'demonstrative', 'type': 'experiment'}, 'recordId': '1_5'},
        'presentation': {'columns': ['value', 'source']},
    }
    p2 = {
        'continuation': 'new',
        'action': {'tool': 'part_experiments', 'target': {'mode': 'id', 'type': 'part', 'id': '874'},
                   'relationshipKinds': ['direct-records', 'context-records']},
    }
    p3 = {
        'continuation': 'clarification',
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '386'}, 'recordId': '1_5'},
    }
    handler, reads = record_upstream({
        386: {'name': 'Exp 386', 'records': [{'ID': '1_5', 'name': 'Kept', 'value': 7, 'unit': ''}]},
    })
    client, _ = v2_client({t1: p1, t2: p2, t3: p3}, handler)
    with client:
        client.get('/assistant/capabilities')
        reads.clear()
        r1 = ask(client, 'bare-part-1', t1)
        r2 = ask(client, 'bare-part-2', t2, r1)
        assert r2['status'] == 'clarification' and reads == []
        r3 = ask(client, 'bare-part-3', t3, r2)
    assert r3['status'] == 'answer'
    assert reads == ['/api/experiment/detail/386']


def test_topic_switch_from_pending_record_to_fresh_search_clears_earlier_search_context():
    t1 = '查找培养基为 LB 的实验。'
    t2 = '查记录 1_5 的值和来源。'
    t3 = '算了，换成查宿主为大肠杆菌的实验。'
    p1 = {
        'action': {'tool': 'experiment_search', 'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'LB'}]},
    }
    p2 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'reference', 'reference': 'demonstrative', 'type': 'experiment'}, 'recordId': '1_5'},
    }
    p3 = {
        'continuation': 'new',
        'action': {'tool': 'experiment_search', 'hosts': [{'value': 'Escherichia coli', 'match': 'exact'}]},
    }
    search_bodies: list[dict] = []

    def handler(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        if request.url.path == '/api/experiment/search':
            conds = [json.loads(c) for c in request.url.params.get_list('condition')]
            search_bodies.append({
                'hosts': request.url.params.get_list('host'),
                'conditions': conds,
            })
            return httpx.Response(200, json={
                'generation': 'g1', 'total': 0, 'items': [], 'hasMore': False, 'nextCursor': None,
                'conditionFieldChecks': [{'field': c['field'], 'state': 'present'} for c in conds],
            })
        raise AssertionError(request.url.path)

    client, _ = v2_client({t1: p1, t2: p2, t3: p3}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'sw-search-1', t1)
        assert r1['status'] == 'empty'
        r2 = ask(client, 'sw-search-2', t2, r1)
        assert r2['status'] == 'clarification'
        r3 = ask(client, 'sw-search-3', t3, r2)
    assert r3['status'] == 'empty'
    assert search_bodies == [
        {'hosts': [], 'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'LB', 'scope': 'record', 'unit': None}]},
        {'hosts': ['Escherichia coli'], 'conditions': []},
    ]


def test_unlocked_tool_retry_to_dialogue_action_allows_default_presentation():
    q = '仅当温度 > 30 C 时查实验 386 的记录 1_5 的值。'
    p_call1 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '386'}, 'recordId': '1_5'},
        'presentation': {'columns': ['value']},
    }
    p_call2 = {
        'action': {'tool': 'unsupported', 'reason': 'condition_combination'},
    }
    handler, reads = record_upstream({386: {'name': 'Exp 386', 'records': []}})
    client, calls = v2_client({q: [p_call1, p_call2]}, handler)
    with client:
        client.get('/assistant/capabilities')
        reads.clear()
        ans = ask(client, 'unlock-dlg', q)
    assert ans['status'] == 'unsupported'
    assert reads == []
    assert len(calls) == 2


def test_context_budget_trims_overlong_pending_question_while_preserving_verified_ids():
    request = {
        'message': '实验 386',
        'pendingTask': {
            'question': ('请查询记录 "1_5"\n' * 220),
            'missingSlot': 'target',
            'verified': {'action': {'tool': 'record_measurements', 'recordId': 'LONG_RECORD_ID_888_SAFE'}},
        },
    }
    _apply_context_budget(request, limit=MAX_CONTEXT_CHARS)
    projected = {k: request[k] for k in ('recentTurns', 'pendingTask', 'activeTask', 'failedTask') if k in request}
    assert len(json.dumps(projected, ensure_ascii=False, separators=(',', ':'))) <= MAX_CONTEXT_CHARS
    assert request['pendingTask']['verified']['action']['recordId'] == 'LONG_RECORD_ID_888_SAFE'


def test_record_dual_baseline_basis_retry_unlocks_target_and_record_id():
    t1 = '查实验 386 记录 3_1 的值。'
    t2 = '查实验 17 记录 1_5 的值。'
    t3 = '把记录号改成 2_3。'
    p1 = {'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '386'}, 'recordId': '3_1'}}
    p2 = {'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '17'}, 'recordId': '1_5'}}
    p3_wrong_basis = {
        'continuation': 'revision', 'basis': 'last',
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '386'}, 'recordId': '2_3'},
    }
    p3_fixed_basis = {
        'continuation': 'revision', 'basis': 'failed',
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '17'}, 'recordId': '2_3'},
    }
    reads: list[str] = []
    detail_calls = 0

    def handler(request):
        nonlocal detail_calls
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        if path == '/api/experiment/detail/386':
            reads.append(path)
            return httpx.Response(200, json={'ID': 386, 'name': 'Exp 386', 'records': [{'ID': '3_1', 'name': 'A', 'value': 1, 'unit': ''}]})
        if path == '/api/experiment/detail/17':
            detail_calls += 1
            if detail_calls == 1:
                raise httpx.ReadTimeout('fixture timeout', request=request)
            reads.append(path)
            return httpx.Response(200, json={'ID': 17, 'name': 'Exp 17', 'records': [{'ID': '2_3', 'name': 'B', 'value': 77, 'unit': 'u'}]})
        raise AssertionError(path)

    client, calls = v2_client({t1: p1, t2: p2, t3: [p3_wrong_basis, p3_fixed_basis]}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'rec-dual-1', t1)
        assert r1['status'] == 'answer'
        r2_resp = client.post('/assistant/query', json={
            'requestId': 'rec-dual-2', 'conversationId': r1['conversationId'],
            'scopeKey': 'fixture', 'locale': 'zh', 'message': t2,
        })
        assert r2_resp.status_code == 504
        reads.clear()
        r3 = ask(client, 'rec-dual-3', t3, r1)
    assert r3['status'] == 'answer'
    assert reads == ['/api/experiment/detail/17']
    assert [(f['recordId'], f['value']) for f in r3['facts']] == [('2_3', 77)]
    assert len(calls) == 4


def test_switch_to_new_followed_by_retry_feedback_updates_previous_plan_continuation():
    t1 = '查记录 1_5 的值和来源。'
    t2 = '算了，换成查宿主为大肠杆菌的实验。'
    p1 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'reference', 'reference': 'demonstrative', 'type': 'experiment'}, 'recordId': '1_5'},
    }
    p2_bad = {
        'continuation': 'clarification',
        'action': {'tool': 'experiment_search', 'hosts': [{'value': 'Escherichia coli', 'match': 'exact'}], 'includeMethods': True},
    }
    p2_fixed = {
        'continuation': 'new',
        'action': {'tool': 'experiment_search', 'hosts': [{'value': 'Escherichia coli', 'match': 'exact'}], 'includeMethods': False},
    }
    queries: list[dict] = []

    def handler(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        if request.url.path == '/api/experiment/search':
            queries.append({'hosts': request.url.params.get_list('host')})
            return httpx.Response(200, json={
                'generation': 'g1', 'total': 0, 'items': [], 'hasMore': False, 'nextCursor': None, 'conditionFieldChecks': [],
            })
        raise AssertionError(request.url.path)

    client, calls = v2_client({t1: p1, t2: [p2_bad, p2_fixed]}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'sw-retry-1', t1)
        assert r1['status'] == 'clarification'
        r2 = ask(client, 'sw-retry-2', t2, r1)
    assert r2['status'] == 'empty'
    assert calls[-1]['previousPlan'].get('continuation', 'new') == 'new'
    assert queries == [{'hosts': ['Escherichia coli']}]


def test_first_turn_validation_retry_ignores_spurious_revision_failed_label():
    q = '查元件 DupPart 直接或背景关联了哪些实验。'
    p_call1 = {
        'continuation': 'new',
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'name', 'type': 'part', 'value': 'DupPart', 'match': 'contains'},
            'relationshipKinds': ['direct-records', 'context-records'],
        },
        'presentation': {'columns': ['experimentId', 'source']},
    }
    p_call2 = {
        'continuation': 'revision',
        'basis': 'failed',
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'name', 'type': 'part', 'value': 'DupPart', 'match': 'exact'},
            'relationshipKinds': ['direct-records', 'context-records'],
        },
        'presentation': {'columns': ['experimentId', 'source']},
    }

    def handler(request):
        if request.url.path == '/api/part/view':
            if 'filter' in request.url.params:
                return httpx.Response(200, json={'items': [{'ID': 101, 'name': 'DupPart'}, {'ID': 102, 'name': 'DupPart'}]})
            return httpx.Response(200, json={'items': []})
        if request.url.path == '/api/part/detail/101':
            return httpx.Response(200, json={'ID': 101, 'name': 'DupPart'})
        if request.url.path == '/api/part/detail/102':
            return httpx.Response(200, json={'ID': 102, 'name': 'DupPart'})
        raise AssertionError(request.url.path)

    client, calls = v2_client({q: [p_call1, p_call2]}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = ask(client, 'retry-rev-1', q)
    assert ans['status'] == 'clarification'
    assert len(ans['candidates']) == 2
    assert len(calls) == 2


def test_multiturn_validation_retry_still_rejects_locked_continuation_change():
    t1 = '查找培养基为 LB 的实验。'
    t2 = '查找宿主为大肠杆菌的实验。'
    p1 = {'action': {'tool': 'experiment_search', 'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'LB'}]}}
    p2_bad = {
        'continuation': 'new',
        'action': {'tool': 'experiment_search', 'hosts': [{'value': 'Escherichia coli', 'match': 'exact'}], 'includeMethods': True},
    }
    p2_hijack = {
        'continuation': 'revision',
        'basis': 'failed',
        'action': {'tool': 'experiment_search', 'hosts': [{'value': 'Escherichia coli', 'match': 'exact'}], 'includeMethods': False},
    }

    def handler(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        if request.url.path == '/api/experiment/search':
            conds = [json.loads(c) for c in request.url.params.get_list('condition')]
            return httpx.Response(200, json={
                'generation': 'g1', 'total': 0, 'items': [], 'hasMore': False, 'nextCursor': None,
                'conditionFieldChecks': [{'field': c['field'], 'state': 'present'} for c in conds],
            })
        raise AssertionError(request.url.path)

    client, _ = v2_client({t1: p1, t2: [p2_bad, p2_hijack]}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'mt-hijack-1', t1)
        assert r1['status'] == 'empty'
        expect_plan_unverified(client, 'mt-hijack-2', t2, conversationId=r1['conversationId'])


@pytest.mark.parametrize('t1', [
    '请查记录号 1_5 的测量名、原值、单位和出处。',
    '我只有记录号 1_5，想核对它的测量名、原值、单位和出处。',
])
def test_unrequested_record_id_column_is_trimmed_when_explicit_columns_exclude_it(t1):
    t2 = '所属实验是 Exp-Alpha，其他列要求不变。'
    p1 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'reference', 'reference': 'demonstrative', 'type': 'experiment'}, 'recordId': '1_5'},
        'presentation': {'columns': ['recordId', 'measurementName', 'value', 'unit', 'source']},
    }
    p2 = {
        'continuation': 'clarification',
        'action': {'tool': 'record_measurements', 'target': {'mode': 'name', 'type': 'experiment', 'value': 'Exp-Alpha', 'match': 'exact'}, 'recordId': '1_5'},
        'presentation': {'columns': ['recordId', 'measurementName', 'value', 'unit', 'source']},
    }
    handler, _ = record_upstream(
        {56: {'name': 'Exp-Alpha', 'records': [{'ID': '1_5', 'name': 'FITC', 'value': 12.5, 'unit': ''}]}},
        search_matches=[{'ID': 56, 'name': 'Exp-Alpha'}],
    )
    client, _ = v2_client({t1: p1, t2: p2}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'trim-col-1', t1)
        assert r1['status'] == 'clarification'
        r2 = ask(client, 'trim-col-2', t2, r1)
    assert r2['status'] == 'answer'
    assert r2['display']['columns'] == ['measurementName', 'value', 'unit', 'source']


def test_explicitly_requested_record_id_column_is_preserved():
    q = '查实验 56 记录号 1_5 的记录号、测量名、原值、单位和出处。'
    p = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '56'}, 'recordId': '1_5'},
        'presentation': {'columns': ['recordId', 'measurementName', 'value', 'unit', 'source']},
    }
    handler, _ = record_upstream(
        {56: {'name': 'Exp-Alpha', 'records': [{'ID': '1_5', 'name': 'FITC', 'value': 12.5, 'unit': ''}]}},
    )
    client, _ = v2_client({q: p}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = ask(client, 'keep-col-1', q)
    assert ans['status'] == 'answer'
    assert ans['display']['columns'] == ['recordId', 'measurementName', 'value', 'unit', 'source']

