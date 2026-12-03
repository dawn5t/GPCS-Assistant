"""Tests for v2 experiment_search grounding, chained bounds, and unified multi-turn revisions."""
import ast
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from assistant.App import create_app
from assistant.Settings import Settings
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
        content = reply if isinstance(reply, str) else model_content(request, reply)
        return httpx.Response(200, json={'choices': [{'message': {'content': content}, 'finish_reason': 'stop'}]})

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


def search_upstream(*, items=None, fail_on_call=None):
    queries: list[dict] = []

    def handler(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        if path == '/api/experiment/search':
            hosts = request.url.params.get_list('host')
            conds = [json.loads(v) for v in request.url.params.get_list('condition')]
            queries.append({'hosts': hosts, 'conditions': conds})
            if fail_on_call is not None and len(queries) == fail_on_call:
                raise httpx.ReadTimeout('fixture timeout', request=request)
            checks = [{'field': field, 'state': 'present'} for field in dict.fromkeys(c['field'] for c in conds)]
            return httpx.Response(200, json={
                'items': items or [], 'total': len(items or []), 'hasMore': False,
                'nextCursor': None, 'generation': 'g1', 'conditionFieldChecks': checks,
            })
        if path.startswith('/api/method/detail/'):
            mid = int(path.rsplit('/', 1)[-1])
            return httpx.Response(200, json={'ID': mid, 'name': f'Method-{mid}', 'operations': []})
        raise AssertionError(f'Unexpected GPCS request: {path}')

    return handler, queries


def test_search_guard_has_strict_import_hygiene():
    path = Path(__file__).resolve().parents[1] / 'src' / 'assistant' / 'application' / 'agent' / 'SearchGuard.py'
    tree = ast.parse(path.read_text(encoding='utf-8'))
    imported = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    for target in imported:
        assert 'ConditionFields' not in target, f'Forbidden import {target}'
        assert 'Followups' not in target, f'Forbidden import {target}'
        assert 'RecordResume' not in target, f'Forbidden import {target}'
        assert 'conversation' not in target, f'Forbidden import {target}'


@pytest.mark.parametrize('revision_style', ['full', 'delta'])
def test_chained_bounds_and_three_turn_range_revisions(revision_style):
    t1 = '请筛选同一条记录中 BackgroundMedian 大于等于 40 且小于等于 45 的实验，给出实验编号和匹配记录号。'
    t2 = '下界改成含 42，上界照旧。'
    t3 = '只去掉上界，下界仍含 42。'

    p1 = {
        'action': {
            'tool': 'experiment_search',
            'conditions': [
                {'field': 'BackgroundMedian', 'op': 'gte', 'value': 40, 'scope': 'record'},
                {'field': 'BackgroundMedian', 'op': 'lte', 'value': 45, 'scope': 'record'},
            ],
        },
        'presentation': {'columns': ['experimentId', 'recordId']},
    }
    if revision_style == 'full':
        p2 = {
            'continuation': 'revision',
            'action': {
                'tool': 'experiment_search',
                'conditions': [
                    {'field': 'BackgroundMedian', 'op': 'gte', 'value': 42, 'scope': 'record'},
                    {'field': 'BackgroundMedian', 'op': 'lte', 'value': 45, 'scope': 'record'},
                ],
            },
        }
        p3 = {
            'continuation': 'revision',
            'action': {
                'tool': 'experiment_search',
                'conditions': [
                    {'field': 'BackgroundMedian', 'op': 'gte', 'value': 42, 'scope': 'record'},
                ],
            },
        }
    else:
        p2 = {
            'continuation': 'revision',
            'action': {
                'tool': 'experiment_search',
                'conditions': [
                    {'field': 'BackgroundMedian', 'op': 'gte', 'value': 42, 'scope': 'record'},
                ],
            },
        }
        p3 = {
            'continuation': 'revision',
            'action': {
                'tool': 'experiment_search',
                'conditions': [],
                'removeConditions': ['BackgroundMedian'],
            },
        }

    handler, queries = search_upstream()
    client, calls = v2_client({t1: p1, t2: p2, t3: p3}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'range-1', t1)
        assert r1['status'] == 'empty'
        assert r1['display']['columns'] == ['experimentId', 'matchingRecords']
        r2 = ask(client, 'range-2', t2, r1)
        assert r2['status'] == 'empty'
        r3 = ask(client, 'range-3', t3, r2)
        assert r3['status'] == 'empty'
    assert len(calls) == 3
    assert [[(c['op'], c['value']) for c in q['conditions']] for q in queries] == [
        [('gte', 40), ('lte', 45)],
        [('gte', 42), ('lte', 45)],
        [('gte', 42)],
    ]


def test_exact_custom_values_with_spaces_slashes_percents_and_host_alias():
    question = '请列出宿主为酿酒酵母，且同一条记录中 BiologicalReplicate 等于 2、Condition 完整等于 SC-Eth/Glu 0.2%_16h 的全部实验，给出实验编号、名称和来源链接。'
    proposal = {
        'action': {
            'tool': 'experiment_search',
            'hosts': [{'value': 'Saccharomyces cerevisiae', 'match': 'exact'}],
            'conditions': [
                {'field': 'BiologicalReplicate', 'op': 'eq', 'value': 2, 'scope': 'record'},
                {'field': 'Condition', 'op': 'eq', 'value': 'SC-Eth/Glu 0.2%_16h', 'scope': 'record'},
            ],
            'resultRange': 'all',
        },
        'presentation': {'columns': ['experimentId', 'name', 'source']},
    }
    handler, queries = search_upstream(items=[{
        'experimentId': 386, 'name': 'Yeast Run', 'methodId': None,
        'contextIds': [10], 'recordIds': ['1_5'],
        'conditions': [{'name': 'Condition', 'value': 'SC-Eth/Glu 0.2%_16h', 'unit': '', 'scope': 'record', 'recordId': '1_5'}],
    }])
    client, calls = v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = ask(client, 'custom-val', question)
    assert ans['status'] == 'answer'
    assert len(calls) == 1
    assert queries == [{
        'hosts': ['Saccharomyces cerevisiae'],
        'conditions': [
            {'field': 'BiologicalReplicate', 'op': 'eq', 'value': 2, 'scope': 'record', 'unit': None},
            {'field': 'Condition', 'op': 'eq', 'value': 'SC-Eth/Glu 0.2%_16h', 'scope': 'record', 'unit': None},
        ],
    }]


@pytest.mark.parametrize('question,bad_value,op', [
    ('筛选 Condition = 0.2% 的实验', '2', 'eq'),
    ('筛选 Offset = -2 的实验', '2', 'eq'),
    ('筛选 Ratio = 1/2 的实验', '1', 'eq'),
    ('筛选 Ratio = 1/2 的实验', '2', 'eq'),
    ('筛选 Speed <= 40 的实验', 40, 'gte'),
    ('筛选 Speed >= 40 的实验', 40, 'gt'),
    ('筛选 Speed >= 40 的实验', '40', 'gte'),
    ('筛选 Condition 完整等于 SC-Eth 的实验', 'SC-Eth', 'contains'),
])
def test_strict_value_boundaries_and_op_direction_reject_slicing_and_flips(question, bad_value, op):
    field = question.split()[1]
    proposal = {
        'action': {
            'tool': 'experiment_search',
            'conditions': [{'field': field, 'op': op, 'value': bad_value, 'scope': 'record'}],
        },
    }
    handler, queries = search_upstream()
    client, _ = v2_client({question: [proposal, proposal]}, handler)
    with client:
        client.get('/assistant/capabilities')
        expect_plan_unverified(client, 'bad-bound', question)
    assert queries == []


def test_over_three_conditions_intercepted_on_validation_error_without_retry():
    question = '筛选 A = 1、B = 2、C = 3、D = 4 的实验。'
    # Raw JSON with 4 conditions triggers Pydantic ValidationError (max_length=3).
    raw_four = json.dumps({
        'action': {
            'tool': 'experiment_search',
            'conditions': [
                {'field': 'A', 'op': 'eq', 'value': 1},
                {'field': 'B', 'op': 'eq', 'value': 2},
                {'field': 'C', 'op': 'eq', 'value': 3},
                {'field': 'D', 'op': 'eq', 'value': 4},
            ],
        },
    })
    handler, queries = search_upstream()
    client, calls = v2_client({question: raw_four}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = ask(client, 'limit-pre', question)
    assert ans['status'] == 'clarification'
    assert '三项' in ans['summary']
    assert len(calls) == 1
    assert queries == []


def test_over_three_conditions_intercepted_even_when_model_truncates_to_three():
    question = '筛选 A = 1、B = 2、C = 3、D = 4 的实验。'
    truncated = {
        'action': {
            'tool': 'experiment_search',
            'conditions': [
                {'field': 'A', 'op': 'eq', 'value': 1},
                {'field': 'B', 'op': 'eq', 'value': 2},
                {'field': 'C', 'op': 'eq', 'value': 3},
            ],
        },
    }
    handler, queries = search_upstream()
    client, calls = v2_client({question: truncated}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = ask(client, 'limit-post', question)
    assert ans['status'] == 'clarification'
    assert '三项' in ans['summary']
    assert len(calls) == 1
    assert queries == []


def test_host_union_or_is_allowed_while_condition_or_is_blocked_or_clarified():
    # 1. Host-union OR is natively supported.
    q_hosts = '查找宿主为酿酒酵母或大肠杆菌的实验。'
    p_hosts = {
        'action': {
            'tool': 'experiment_search',
            'hosts': [
                {'value': 'Saccharomyces cerevisiae', 'match': 'exact'},
                {'value': 'Escherichia coli', 'match': 'exact'},
            ],
        },
    }
    handler, queries = search_upstream()
    client, _ = v2_client({q_hosts: p_hosts}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = ask(client, 'host-or', q_hosts)
    assert ans['status'] == 'empty'
    assert queries == [{'hosts': ['Saccharomyces cerevisiae', 'Escherichia coli'], 'conditions': []}]

    # 2. Cross-field OR is rejected as unsupported without GET.
    q_cross = '查找温度 > 30 C 或培养基为 LB 的实验。'
    p_cross = {
        'action': {
            'tool': 'experiment_search',
            'conditions': [
                {'field': 'Temperature', 'op': 'gt', 'value': 30, 'unit': 'C'},
                {'field': 'Medium', 'op': 'eq', 'value': 'LB'},
            ],
        },
    }
    handler2, queries2 = search_upstream()
    client2, _ = v2_client({q_cross: p_cross}, handler2)
    with client2:
        client2.get('/assistant/capabilities')
        ans2 = ask(client2, 'cross-or', q_cross)
    assert ans2['status'] == 'unsupported'
    assert queries2 == []

    # 3. Same-field 2-value text OR offers choice and Turn 2 executes chosen value.
    q_choice = '查找培养基为 LB 或 M9 的实验。'
    t2_choice = '选第二个'
    p_choice = {
        'action': {
            'tool': 'experiment_search',
            'combination': 'or',
            'conditions': [
                {'field': 'Medium', 'op': 'eq', 'value': 'LB'},
                {'field': 'Medium', 'op': 'eq', 'value': 'M9'},
            ],
        },
    }
    p_choice_t2 = {
        'continuation': 'clarification',
        'action': {
            'tool': 'experiment_search',
            'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'M9'}],
        },
    }
    handler3, queries3 = search_upstream()
    client3, _ = v2_client({q_choice: p_choice, t2_choice: p_choice_t2}, handler3)
    with client3:
        client3.get('/assistant/capabilities')
        r1 = ask(client3, 'same-or-1', q_choice)
        assert r1['status'] == 'unsupported' and '1. LB' in r1['summary'] and '2. M9' in r1['summary']
        assert queries3 == []
        r2 = ask(client3, 'same-or-2', t2_choice, r1)
    assert r2['status'] == 'empty'
    assert queries3 == [{'hosts': [], 'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'M9', 'scope': 'record', 'unit': None}]}]


def test_missing_temperature_unit_prompts_and_completes_via_unit_aliases():
    t1 = '筛选温度 > 30 的实验。'
    t2 = '摄氏度'
    p1 = {
        'action': {
            'tool': 'experiment_search',
            'conditions': [{'field': 'Temperature', 'op': 'gt', 'value': 30, 'scope': 'record'}],
        },
    }
    p2 = {
        'continuation': 'clarification',
        'action': {
            'tool': 'experiment_search',
            'conditions': [{'field': 'Temperature', 'op': 'gt', 'value': 30, 'unit': 'C', 'scope': 'record'}],
        },
    }
    handler, queries = search_upstream()
    client, _ = v2_client({t1: p1, t2: p2}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'unit-1', t1)
        assert r1['status'] == 'clarification' and '单位' in r1['summary']
        assert queries == []
        r2 = ask(client, 'unit-2', t2, r1)
    assert r2['status'] == 'empty'
    assert queries == [{'hosts': [], 'conditions': [{'field': 'Temperature', 'op': 'gt', 'value': 30, 'scope': 'record', 'unit': 'C'}]}]


def test_include_methods_guard_rejects_unrequested_methods_and_allows_requested():
    q_no_m = '查找培养基为 LB 的实验。'
    p_bad = {
        'action': {
            'tool': 'experiment_search',
            'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'LB'}],
            'includeMethods': True,
        },
    }
    p_good = {
        'action': {
            'tool': 'experiment_search',
            'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'LB'}],
            'includeMethods': False,
        },
    }
    handler, queries = search_upstream()
    client, calls = v2_client({q_no_m: [p_bad, p_good]}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = ask(client, 'meth-guard', q_no_m)
    assert ans['status'] == 'empty'
    assert len(calls) == 2
    assert 'validationFeedback' in calls[1]
    assert len(queries) == 1


def test_ambiguous_removal_clarifies_and_revises_failed_range_not_older_success():
    t1 = '查记录条件 Speed >= 10 且记录条件 Speed <= 80 的实验。'
    t2 = '查记录条件 Speed >= 20 且记录条件 Speed <= 90 的实验。'
    t3 = '删那条。'
    t4 = '上限'

    def make_range(lo, hi):
        return {
            'action': {
                'tool': 'experiment_search',
                'conditions': [
                    {'field': 'Speed', 'op': 'gte', 'value': lo, 'scope': 'record'},
                    {'field': 'Speed', 'op': 'lte', 'value': hi, 'scope': 'record'},
                ],
            },
        }

    p3 = {'continuation': 'revision', 'basis': 'failed', 'action': {'tool': 'experiment_search', 'removeConditions': ['Speed']}}
    p4 = {'continuation': 'clarification', 'action': {'tool': 'experiment_search', 'conditions': [{'field': 'Speed', 'op': 'gte', 'value': 20, 'scope': 'record'}]}}

    handler, queries = search_upstream(fail_on_call=2)
    client, _ = v2_client({t1: make_range(10, 80), t2: make_range(20, 90), t3: p3, t4: p4}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'fr-1', t1)
        assert r1['status'] == 'empty'
        r2_resp = client.post('/assistant/query', json={
            'requestId': 'fr-2', 'conversationId': r1['conversationId'],
            'scopeKey': 'fixture', 'locale': 'zh', 'message': t2,
        })
        assert r2_resp.status_code == 504
        r3 = ask(client, 'fr-3', t3, r1)
        assert r3['status'] == 'clarification' and len(queries) == 2
        r4 = ask(client, 'fr-4', t4, r3)
        assert r4['status'] == 'empty'
    assert [[c['value'] for c in q['conditions']] for q in queries] == [[10, 80], [20, 90], [20]]


def test_negated_comparison_and_cross_record_are_unsupported_without_get():
    for idx, (question, proposal) in enumerate([
        ('查找培养基不等于 LB 的实验。', {'action': {'tool': 'experiment_search', 'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'LB'}]}}),
        ('查找不同记录分别满足温度 > 30 C 且培养基为 LB 的实验。', {'action': {'tool': 'experiment_search', 'sameRecord': False, 'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'LB'}]}}),
    ]):
        handler, queries = search_upstream()
        client, _ = v2_client({question: proposal}, handler)
        with client:
            client.get('/assistant/capabilities')
            ans = ask(client, f'unsup-{idx}', question)
        assert ans['status'] == 'unsupported'
        assert queries == []


def test_silent_condition_drop_in_full_state_revision_is_rejected():
    t2 = '把培养基换成 M9，其他不变。'
    # Explicit partial echo drop with 3 conditions where model echoes 1 unchanged, edits 1, and silently drops the 3rd.
    t1_three = '查培养基为 LB、Condition = Active 且 Batch = 2 的实验。'
    p1_three = {
        'action': {
            'tool': 'experiment_search',
            'conditions': [
                {'field': 'Medium', 'op': 'eq', 'value': 'LB'},
                {'field': 'Condition', 'op': 'eq', 'value': 'Active'},
                {'field': 'Batch', 'op': 'eq', 'value': 2},
            ],
        },
    }
    p2_drop = {
        'continuation': 'revision',
        'action': {
            'tool': 'experiment_search',
            'conditions': [
                {'field': 'Medium', 'op': 'eq', 'value': 'M9'},
                {'field': 'Condition', 'op': 'eq', 'value': 'Active'},
            ],
        },
    }
    handler, queries = search_upstream()
    client, _ = v2_client({t1_three: p1_three, t2: [p2_drop, p2_drop]}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'drop-1', t1_three)
        assert r1['status'] == 'empty' and len(queries) == 1
        expect_plan_unverified(client, 'drop-2', t2, prior=r1)
    assert len(queries) == 1


def test_deferred_condition_value_waits_and_completes_on_next_turn():
    t1 = 'Show experiments for exact host Host-X with Medium equal to the value I will send next.'
    t2_wait = 'I cannot supply it yet.'
    t3_fill = 'Use Broth-A(Lot1) for Medium.'
    p1 = {
        'action': {
            'tool': 'experiment_search',
            'hosts': [{'value': 'Host-X', 'match': 'exact'}],
            'conditions': [],
        },
        'unresolvedRequirements': ['Medium value not provided'],
    }
    p2 = {
        'continuation': 'clarification',
        'action': {
            'tool': 'experiment_search',
            'hosts': [{'value': 'Host-X', 'match': 'exact'}],
            'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'I cannot supply it yet.'}],
        },
    }
    p3 = {
        'continuation': 'clarification',
        'action': {
            'tool': 'experiment_search',
            'hosts': [{'value': 'Host-X', 'match': 'exact'}],
            'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'Broth-A(Lot1)'}],
        },
    }
    handler, queries = search_upstream()
    client, _ = v2_client({t1: p1, t2_wait: p2, t3_fill: p3}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'def-1', t1, locale='en')
        assert r1['status'] == 'clarification' and queries == []
        r2 = ask(client, 'def-2', t2_wait, r1, locale='en')
        assert r2['status'] == 'clarification' and queries == []
        r3 = ask(client, 'def-3', t3_fill, r2, locale='en')
    assert r3['status'] == 'empty'
    assert queries == [{
        'hosts': ['Host-X'],
        'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'Broth-A(Lot1)', 'scope': 'record', 'unit': None}],
    }]


def test_host_group_normalization_and_unknown_host_group_rejection():
    q_ok = '查找宿主为酵母且培养基为 LB 的实验。'
    p_ok = {
        'action': {
            'tool': 'experiment_search',
            'hosts': [{'value': '酵母', 'match': 'group'}],
            'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'LB'}],
        },
    }
    handler, queries = search_upstream()
    client, _ = v2_client({q_ok: p_ok}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = ask(client, 'grp-ok', q_ok)
    assert ans['status'] in ('empty', 'clarification')
    # Unknown group must be rejected without GET.
    q_bad = '查找宿主为真菌的实验。'
    p_bad = {'action': {'tool': 'experiment_search', 'hosts': [{'value': 'fungi', 'match': 'group'}]}}
    handler2, queries2 = search_upstream()
    client2, _ = v2_client({q_bad: [p_bad, p_bad]}, handler2)
    with client2:
        client2.get('/assistant/capabilities')
        expect_plan_unverified(client2, 'grp-bad', q_bad)
    assert queries2 == []


@pytest.mark.parametrize('change,operation,expected', [
    ('去掉上限。', 'remove', [('gte', 10)]),
    ('去掉 Speed 的下限。', 'remove', [('lte', 80)]),
    ('把 Speed 上限改成 65。', 'replace', [('gte', 10), ('lte', 65)]),
])
def test_direct_bound_side_removal_and_update_in_v2(change, operation, expected):
    initial = '查记录条件 Speed >= 10 且记录条件 Speed <= 80 的实验。'
    p1 = {
        'action': {
            'tool': 'experiment_search',
            'conditions': [
                {'field': 'Speed', 'op': 'gte', 'value': 10, 'scope': 'record'},
                {'field': 'Speed', 'op': 'lte', 'value': 80, 'scope': 'record'},
            ],
        },
    }
    p2 = (
        {'continuation': 'revision', 'action': {'tool': 'experiment_search', 'removeConditions': ['Speed']}}
        if operation == 'remove'
        else {'continuation': 'revision', 'action': {'tool': 'experiment_search', 'conditions': [
            {'field': 'Speed', 'op': 'lte', 'value': 65, 'scope': 'record'},
        ]}}
    )
    handler, queries = search_upstream()
    client, _ = v2_client({initial: p1, change: p2}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'bnd-1', initial)
        assert r1['status'] == 'empty'
        r2 = ask(client, 'bnd-2', change, r1)
        assert r2['status'] == 'empty'
    assert [[(c['op'], c['value']) for c in q['conditions']] for q in queries] == [
        [('gte', 10), ('lte', 80)],
        expected,
    ]


def test_failed_search_dual_baseline_explicit_return_to_previous_success():
    t1 = '查记录条件 Speed >= 10 且记录条件 Speed <= 80 的实验。'
    t2 = '查记录条件 Speed >= 20 且记录条件 Speed <= 90 的实验。'
    t3 = '回到上次成功的查询，把 Speed 上限改成 65。'

    def make_range(lo, hi):
        return {
            'action': {
                'tool': 'experiment_search',
                'conditions': [
                    {'field': 'Speed', 'op': 'gte', 'value': lo, 'scope': 'record'},
                    {'field': 'Speed', 'op': 'lte', 'value': hi, 'scope': 'record'},
                ],
            },
        }

    p3 = {
        'continuation': 'revision', 'basis': 'last',
        'action': {
            'tool': 'experiment_search',
            'conditions': [
                {'field': 'Speed', 'op': 'gte', 'value': 10, 'scope': 'record'},
                {'field': 'Speed', 'op': 'lte', 'value': 65, 'scope': 'record'},
            ],
        },
    }
    handler, queries = search_upstream(fail_on_call=2)
    client, _ = v2_client({t1: make_range(10, 80), t2: make_range(20, 90), t3: p3}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'dual-1', t1)
        r2 = client.post('/assistant/query', json={
            'requestId': 'dual-2', 'conversationId': r1['conversationId'],
            'scopeKey': 'fixture', 'locale': 'zh', 'message': t2,
        })
        assert r2.status_code == 504
        r3 = ask(client, 'dual-3', t3, r1)
        assert r3['status'] == 'empty'
    assert [[c['value'] for c in q['conditions']] for q in queries] == [[10, 80], [20, 90], [10, 65]]


def test_host_replacement_and_condition_removal_keep_requested_fields_synced():
    t1 = '查找宿主为酿酒酵母且培养基为 LB、Condition = Active 的实验。'
    t2 = '把宿主换成大肠杆菌，去掉培养基，保留 Condition。'
    p1 = {
        'action': {
            'tool': 'experiment_search',
            'hosts': [{'value': 'Saccharomyces cerevisiae', 'match': 'exact'}],
            'conditions': [
                {'field': 'Medium', 'op': 'eq', 'value': 'LB'},
                {'field': 'Condition', 'op': 'eq', 'value': 'Active'},
            ],
        },
    }
    p2 = {
        'continuation': 'revision',
        'action': {
            'tool': 'experiment_search',
            'hosts': [{'value': 'Escherichia coli', 'match': 'exact'}],
            'conditions': [{'field': 'Condition', 'op': 'eq', 'value': 'Active'}],
        },
    }
    handler, queries = search_upstream()
    client, _ = v2_client({t1: p1, t2: p2}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'sync-1', t1)
        assert r1['status'] == 'empty'
        r2 = ask(client, 'sync-2', t2, r1)
        assert r2['status'] == 'empty'
    assert queries == [
        {
            'hosts': ['Saccharomyces cerevisiae'],
            'conditions': [
                {'field': 'Medium', 'op': 'eq', 'value': 'LB', 'scope': 'record', 'unit': None},
                {'field': 'Condition', 'op': 'eq', 'value': 'Active', 'scope': 'record', 'unit': None},
            ],
        },
        {
            'hosts': ['Escherichia coli'],
            'conditions': [
                {'field': 'Condition', 'op': 'eq', 'value': 'Active', 'scope': 'record', 'unit': None},
            ],
        },
    ]


def test_write_intent_on_search_returns_readonly_unsupported():
    q = '请删除培养基为 LB 的实验。'
    p = {'action': {'tool': 'experiment_search', 'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'LB'}]}}
    handler, queries = search_upstream()
    client, _ = v2_client({q: p}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = ask(client, 'ro-search', q)
    assert ans['status'] == 'unsupported'
    assert queries == []


def test_local_clause_bound_side_rejects_wrong_bound_mutation_when_other_bound_unchanged():
    t1 = '查找 BackgroundMedian >= 40 且 <= 45 的实验。'
    t2 = '下界改成含 42，上界照旧。'
    p1 = {
        'action': {
            'tool': 'experiment_search',
            'conditions': [
                {'field': 'BackgroundMedian', 'op': 'gte', 'value': 40, 'scope': 'record'},
                {'field': 'BackgroundMedian', 'op': 'lte', 'value': 45, 'scope': 'record'},
            ],
        },
    }
    p2_bad = {
        'continuation': 'revision',
        'action': {
            'tool': 'experiment_search',
            'conditions': [
                {'field': 'BackgroundMedian', 'op': 'gte', 'value': 40, 'scope': 'record'},
                {'field': 'BackgroundMedian', 'op': 'lte', 'value': 42, 'scope': 'record'},
            ],
        },
    }
    p2_good = {
        'continuation': 'revision',
        'action': {
            'tool': 'experiment_search',
            'conditions': [
                {'field': 'BackgroundMedian', 'op': 'gte', 'value': 42, 'scope': 'record'},
                {'field': 'BackgroundMedian', 'op': 'lte', 'value': 45, 'scope': 'record'},
            ],
        },
    }
    handler, queries = search_upstream()
    client, calls = v2_client({t1: p1, t2: [p2_bad, p2_good]}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'side-1', t1)
        assert r1['status'] == 'empty'
        r2 = ask(client, 'side-2', t2, r1)
    assert r2['status'] == 'empty'
    assert len(calls) == 3
    assert [[(c['op'], c['value']) for c in q['conditions']] for q in queries] == [
        [('gte', 40), ('lte', 45)],
        [('gte', 42), ('lte', 45)],
    ]


def test_revision_anti_omission_rejects_dropped_added_condition():
    t1 = '查找培养基为 LB 的实验。'
    t2 = '把培养基改成 M9，再加上 Temperature >= 30 C 且 Time <= 5 h。'
    p1 = {'action': {'tool': 'experiment_search', 'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'LB'}]}}
    p2_dropped = {
        'continuation': 'revision',
        'action': {
            'tool': 'experiment_search',
            'conditions': [
                {'field': 'Medium', 'op': 'eq', 'value': 'M9'},
                {'field': 'Temperature', 'op': 'gte', 'value': 30, 'unit': 'C'},
            ],
        },
    }
    p2_full = {
        'continuation': 'revision',
        'action': {
            'tool': 'experiment_search',
            'conditions': [
                {'field': 'Medium', 'op': 'eq', 'value': 'M9'},
                {'field': 'Temperature', 'op': 'gte', 'value': 30, 'unit': 'C'},
                {'field': 'Time', 'op': 'lte', 'value': 5, 'unit': 'h'},
            ],
        },
    }
    handler, queries = search_upstream()
    client, calls = v2_client({t1: p1, t2: [p2_dropped, p2_full]}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'rev-omit-1', t1)
        r2 = ask(client, 'rev-omit-2', t2, r1)
    assert r2['status'] == 'empty'
    assert len(calls) == 3
    assert len(queries[-1]['conditions']) == 3


@pytest.mark.parametrize('proposal_hosts', [
    [{'value': 'Pichia pastoris', 'match': 'exact'}],
    [{'value': 'Saccharomyces cerevisiae', 'match': 'exact'}, {'value': 'Pichia pastoris', 'match': 'exact'}],
])
def test_multi_host_single_replacement_preserves_other_host(proposal_hosts):
    t1 = '查找宿主为酿酒酵母或大肠杆菌且培养基为 LB 的实验。'
    t2 = '把宿主从大肠杆菌换成 Pichia pastoris。'
    p1 = {
        'action': {
            'tool': 'experiment_search',
            'hosts': [
                {'value': 'Saccharomyces cerevisiae', 'match': 'exact'},
                {'value': 'Escherichia coli', 'match': 'exact'},
            ],
            'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'LB'}],
        },
    }
    p2 = {
        'continuation': 'revision',
        'action': {'tool': 'experiment_search', 'hosts': proposal_hosts},
    }
    handler, queries = search_upstream()
    client, _ = v2_client({t1: p1, t2: p2}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'mhost-1', t1)
        assert r1['status'] == 'empty'
        r2 = ask(client, 'mhost-2', t2, r1)
        assert r2['status'] == 'empty'
    assert queries[-1]['hosts'] == ['Saccharomyces cerevisiae', 'Pichia pastoris']
    assert [(c['field'], c['value']) for c in queries[-1]['conditions']] == [('Medium', 'LB')]


def test_quoted_custom_field_name_passes_positive_field_grounding():
    q = '查找条件字段 "UnregisteredFieldForRetest" 等于 "abc" 的实验。'
    p = {
        'action': {
            'tool': 'experiment_search',
            'conditions': [{'field': 'UnregisteredFieldForRetest', 'op': 'eq', 'value': 'abc'}],
        },
    }
    handler, queries = search_upstream()
    client, _ = v2_client({q: p}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = ask(client, 'qfield-1', q)
    assert ans['status'] == 'empty'
    assert queries == [{'hosts': [], 'conditions': [
        {'field': 'UnregisteredFieldForRetest', 'op': 'eq', 'value': 'abc', 'scope': 'record', 'unit': None},
    ]}]


def test_after_table_sources_phrase_does_not_inflate_condition_count():
    q = 'Find experiments with BackgroundMedian >= 40 and <= 45; put sources below the table.'
    p = {
        'action': {
            'tool': 'experiment_search',
            'conditions': [
                {'field': 'BackgroundMedian', 'op': 'gte', 'value': 40, 'scope': 'record'},
                {'field': 'BackgroundMedian', 'op': 'lte', 'value': 45, 'scope': 'record'},
            ],
        },
        'presentation': {'sourcePlacement': 'afterTable'},
    }
    handler, queries = search_upstream()
    client, _ = v2_client({q: p}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = ask(client, 'after-tbl-1', q, locale='en')
    assert ans['status'] == 'empty'
    assert ans['display']['sourcePlacement'] == 'afterTable'
    assert len(queries) == 1 and len(queries[0]['conditions']) == 2


def test_comma_separated_chained_bound_rejects_omission_and_executes_both():
    q = '筛选同一条记录中 BackgroundMedian >= 40，小于等于 45 的实验。'
    p_dropped = {
        'action': {
            'tool': 'experiment_search',
            'conditions': [{'field': 'BackgroundMedian', 'op': 'gte', 'value': 40, 'scope': 'record'}],
        },
    }
    p_both = {
        'action': {
            'tool': 'experiment_search',
            'conditions': [
                {'field': 'BackgroundMedian', 'op': 'gte', 'value': 40, 'scope': 'record'},
                {'field': 'BackgroundMedian', 'op': 'lte', 'value': 45, 'scope': 'record'},
            ],
        },
    }
    handler, queries = search_upstream()
    client, calls = v2_client({q: [p_dropped, p_both]}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = ask(client, 'comma-chain-1', q)
    assert ans['status'] == 'empty'
    assert len(calls) == 2
    assert [(c['op'], c['value']) for c in queries[0]['conditions']] == [('gte', 40), ('lte', 45)]


def test_attached_units_and_scientific_notation_values_are_grounded():
    q = '查找温度 >= 30C 且时间 <= 1.5e2min 的实验。'
    p = {
        'action': {
            'tool': 'experiment_search',
            'conditions': [
                {'field': 'Temperature', 'op': 'gte', 'value': 30, 'unit': 'C'},
                {'field': 'Time', 'op': 'lte', 'value': 150.0, 'unit': 'min'},
            ],
        },
    }
    handler, queries = search_upstream()
    client, _ = v2_client({q: p}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = ask(client, 'sci-unit-1', q)
    assert ans['status'] == 'empty'
    assert [(c['field'], c['value'], c['unit']) for c in queries[0]['conditions']] == [
        ('Temperature', 30, 'C'),
        ('Time', 150.0, 'min'),
    ]


def test_unquoted_short_value_alongside_quoted_literal_containing_same_substring():
    q = '查找培养基等于 "SC-Eth/Glu 0.2%_16h" 且 BiologicalReplicate = 2 的实验。'
    p = {
        'action': {
            'tool': 'experiment_search',
            'conditions': [
                {'field': 'Medium', 'op': 'eq', 'value': 'SC-Eth/Glu 0.2%_16h'},
                {'field': 'BiologicalReplicate', 'op': 'eq', 'value': '2'},
            ],
        },
    }
    handler, queries = search_upstream()
    client, _ = v2_client({q: p}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = ask(client, 'substr-val-1', q)
    assert ans['status'] == 'empty'
    assert [(c['field'], c['value']) for c in queries[0]['conditions']] == [
        ('Medium', 'SC-Eth/Glu 0.2%_16h'),
        ('BiologicalReplicate', '2'),
    ]


@pytest.mark.parametrize('q,locale', [
    ('请查找宿主为酿酒酵母或大肠杆菌且温度 >= 30 C 的实验。', 'zh'),
    ('Find experiments with host S. cerevisiae or E. coli and Temperature >= 30 C.', 'en'),
])
def test_unpunctuated_host_union_or_followed_by_condition_executes(q, locale):
    p = {
        'action': {
            'tool': 'experiment_search',
            'hosts': [
                {'value': 'Saccharomyces cerevisiae', 'match': 'exact'},
                {'value': 'Escherichia coli', 'match': 'exact'},
            ],
            'conditions': [{'field': 'Temperature', 'op': 'gte', 'value': 30, 'unit': 'C'}],
        },
    }
    handler, queries = search_upstream()
    client, _ = v2_client({q: p}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = ask(client, 'host-and-cond', q, locale=locale)
    assert ans['status'] == 'empty'
    assert queries[0]['hosts'] == ['Saccharomyces cerevisiae', 'Escherichia coli']
    assert [(c['field'], c['value'], c['unit']) for c in queries[0]['conditions']] == [('Temperature', 30, 'C')]


def test_dual_missing_units_fills_sequentially_before_executing():
    t1 = '查找温度 > 30 且时间 > 5 的实验。'
    t2 = '温度用 C'
    t3 = '时间用 h'
    p1 = {
        'action': {
            'tool': 'experiment_search',
            'conditions': [
                {'field': 'Temperature', 'op': 'gt', 'value': 30},
                {'field': 'Time', 'op': 'gt', 'value': 5},
            ],
        },
    }
    p2 = {
        'continuation': 'clarification',
        'action': {
            'tool': 'experiment_search',
            'conditions': [
                {'field': 'Temperature', 'op': 'gt', 'value': 30, 'unit': 'C'},
                {'field': 'Time', 'op': 'gt', 'value': 5},
            ],
        },
    }
    p3 = {
        'continuation': 'clarification',
        'action': {
            'tool': 'experiment_search',
            'conditions': [
                {'field': 'Temperature', 'op': 'gt', 'value': 30, 'unit': 'C'},
                {'field': 'Time', 'op': 'gt', 'value': 5, 'unit': 'h'},
            ],
        },
    }
    handler, queries = search_upstream()
    client, _ = v2_client({t1: p1, t2: p2, t3: p3}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'dual-u-1', t1)
        assert r1['status'] == 'clarification' and queries == []
        r2 = ask(client, 'dual-u-2', t2, r1)
        assert r2['status'] == 'clarification' and queries == []
        r3 = ask(client, 'dual-u-3', t3, r2)
    assert r3['status'] == 'empty'
    assert [(c['field'], c['value'], c['unit']) for c in queries[0]['conditions']] == [
        ('Temperature', 30, 'C'),
        ('Time', 5, 'h'),
    ]


def test_condition_options_rejects_negated_or_undecided_reply_without_executing():
    t1 = '查找培养基为 YPD 或 SC 的实验。'
    t2 = '不是 YPD，我还没决定'
    t3 = '那就查 SC'
    p1 = {
        'action': {
            'tool': 'experiment_search',
            'combination': 'or',
            'conditions': [
                {'field': 'Medium', 'op': 'eq', 'value': 'YPD'},
                {'field': 'Medium', 'op': 'eq', 'value': 'SC'},
            ],
        },
    }
    p2 = {'continuation': 'clarification', 'action': {'tool': 'experiment_search', 'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'YPD'}]}}
    p3 = {'continuation': 'clarification', 'action': {'tool': 'experiment_search', 'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'SC'}]}}
    handler, queries = search_upstream()
    client, _ = v2_client({t1: p1, t2: p2, t3: p3}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'opt-neg-1', t1)
        assert r1['status'] == 'unsupported' and '1. YPD' in r1['summary'] and '2. SC' in r1['summary'] and queries == []
        r2 = ask(client, 'opt-neg-2', t2, r1)
        assert r2['status'] == 'unsupported' and queries == []
        r3 = ask(client, 'opt-neg-3', t3, r2)
    assert r3['status'] == 'empty'
    assert [(c['field'], c['value']) for c in queries[0]['conditions']] == [('Medium', 'SC')]


def test_same_field_or_with_common_filter_preserves_common_filter_and_rejects_cross_field_or():
    t1 = '找宿主为大肠杆菌、温度大于 30 C 且培养基为 LB 或 M9 的实验。'
    t2 = '选 M9'
    p1 = {
        'action': {
            'tool': 'experiment_search',
            'combination': 'or',
            'hosts': [{'value': 'Escherichia coli', 'match': 'exact'}],
            'conditions': [
                {'field': 'Temperature', 'op': 'gt', 'value': 30, 'unit': 'C'},
                {'field': 'Medium', 'op': 'eq', 'value': 'LB'},
                {'field': 'Medium', 'op': 'eq', 'value': 'M9'},
            ],
        },
    }
    p2 = {
        'continuation': 'clarification',
        'action': {
            'tool': 'experiment_search',
            'hosts': [{'value': 'Escherichia coli', 'match': 'exact'}],
            'conditions': [
                {'field': 'Temperature', 'op': 'gt', 'value': 30, 'unit': 'C'},
                {'field': 'Medium', 'op': 'eq', 'value': 'M9'},
            ],
        },
    }
    q_cross = '找温度大于 30 C 或培养基为 LB 或 M9 的实验。'
    p_cross = {
        'action': {
            'tool': 'experiment_search',
            'combination': 'or',
            'conditions': [
                {'field': 'Temperature', 'op': 'gt', 'value': 30, 'unit': 'C'},
                {'field': 'Medium', 'op': 'eq', 'value': 'LB'},
                {'field': 'Medium', 'op': 'eq', 'value': 'M9'},
            ],
        },
    }
    handler, queries = search_upstream()
    client, _ = v2_client({t1: p1, t2: p2, q_cross: p_cross}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'or-common-1', t1)
        assert r1['status'] == 'unsupported' and '1. LB' in r1['summary'] and '2. M9' in r1['summary'] and queries == []
        r2 = ask(client, 'or-common-2', t2, r1)
        assert r2['status'] == 'empty'
        r_cross = ask(client, 'or-cross-1', q_cross)
        assert r_cross['status'] == 'unsupported' and '1. LB' not in r_cross['summary']
    assert len(queries) == 1
    assert queries[0]['hosts'] == ['Escherichia coli']
    assert [(c['field'], c['op'], c['value'], c['unit']) for c in queries[0]['conditions']] == [
        ('Temperature', 'gt', 30, 'C'),
        ('Medium', 'eq', 'M9', None),
    ]


def test_revision_exclusive_bound_wording_does_not_trigger_contains_mismatch():
    t1 = '查找 BackgroundMedian >= 40 且 <= 45 的实验。'
    t2 = '下界改成不包含 42。'
    p1 = {
        'action': {
            'tool': 'experiment_search',
            'conditions': [
                {'field': 'BackgroundMedian', 'op': 'gte', 'value': 40, 'scope': 'record'},
                {'field': 'BackgroundMedian', 'op': 'lte', 'value': 45, 'scope': 'record'},
            ],
        },
    }
    p2 = {
        'continuation': 'revision',
        'action': {
            'tool': 'experiment_search',
            'conditions': [
                {'field': 'BackgroundMedian', 'op': 'gt', 'value': 42, 'scope': 'record'},
                {'field': 'BackgroundMedian', 'op': 'lte', 'value': 45, 'scope': 'record'},
            ],
        },
    }
    handler, queries = search_upstream()
    client, _ = v2_client({t1: p1, t2: p2}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'excl-1', t1)
        r2 = ask(client, 'excl-2', t2, r1)
    assert r2['status'] == 'empty'
    assert [(c['op'], c['value']) for c in queries[-1]['conditions']] == [('gt', 42), ('lte', 45)]


def test_unit_only_revision_without_repeating_value_executes():
    t1 = '查找温度 > 30 C 的实验。'
    t2 = '单位改成 F。'
    p1 = {'action': {'tool': 'experiment_search', 'conditions': [{'field': 'Temperature', 'op': 'gt', 'value': 30, 'unit': 'C'}]}}
    p2 = {
        'continuation': 'revision',
        'action': {'tool': 'experiment_search', 'conditions': [{'field': 'Temperature', 'op': 'gt', 'value': 30, 'unit': 'F'}]},
    }
    handler, queries = search_upstream()
    client, _ = v2_client({t1: p1, t2: p2}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'uonly-1', t1)
        r2 = ask(client, 'uonly-2', t2, r1)
    assert r2['status'] == 'empty'
    assert [(c['field'], c['op'], c['value'], c['unit']) for c in queries[-1]['conditions']] == [
        ('Temperature', 'gt', 30, 'F'),
    ]


def test_delta_simultaneous_remove_and_update_preserves_untouched_third_condition():
    t1 = '查找培养基为 LB、温度 >= 30 C 且时间 <= 5 h 的实验。'
    t2 = '去掉培养基，把温度下限改成 37 C。'
    p1 = {
        'action': {
            'tool': 'experiment_search',
            'conditions': [
                {'field': 'Medium', 'op': 'eq', 'value': 'LB'},
                {'field': 'Temperature', 'op': 'gte', 'value': 30, 'unit': 'C'},
                {'field': 'Time', 'op': 'lte', 'value': 5, 'unit': 'h'},
            ],
        },
    }
    p2 = {
        'continuation': 'revision',
        'action': {
            'tool': 'experiment_search',
            'removeConditions': ['Medium'],
            'conditions': [{'field': 'Temperature', 'op': 'gte', 'value': 37, 'unit': 'C'}],
        },
    }
    handler, queries = search_upstream()
    client, _ = v2_client({t1: p1, t2: p2}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'delta3-1', t1)
        r2 = ask(client, 'delta3-2', t2, r1)
    assert r2['status'] == 'empty'
    assert [(c['field'], c['op'], c['value'], c['unit']) for c in queries[-1]['conditions']] == [
        ('Temperature', 'gte', 37, 'C'),
        ('Time', 'lte', 5, 'h'),
    ]


def test_suffix_bound_or_higher_executes_without_false_or_rejection():
    q = 'Find experiments with BackgroundMedian 40 or higher.'
    p = {
        'action': {
            'tool': 'experiment_search',
            'conditions': [{'field': 'BackgroundMedian', 'op': 'gte', 'value': 40, 'scope': 'record'}],
        },
    }
    handler, queries = search_upstream()
    client, _ = v2_client({q: p}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = ask(client, 'suffix-1', q, locale='en')
    assert ans['status'] == 'empty'
    assert [(c['field'], c['op'], c['value']) for c in queries[0]['conditions']] == [
        ('BackgroundMedian', 'gte', 40),
    ]


@pytest.mark.parametrize('t2,base_hosts,new_host,expected_hosts', [
    (
        '把宿主从 Saccharomyces cerevisiae 换成 Pichia pastoris。',
        [{'value': 'Saccharomyces cerevisiae', 'match': 'exact'}, {'value': 'Escherichia coli', 'match': 'exact'}],
        'Pichia pastoris',
        ['Escherichia coli', 'Pichia pastoris'],
    ),
    (
        '把宿主从 "Escherichia coli" 换成 "Pichia pastoris"。',
        [{'value': 'Saccharomyces cerevisiae', 'match': 'exact'}, {'value': 'Escherichia coli', 'match': 'exact'}],
        'Pichia pastoris',
        ['Saccharomyces cerevisiae', 'Pichia pastoris'],
    ),
    (
        '把宿主从 E. coli 换成 Pichia pastoris。',
        [{'value': 'Saccharomyces cerevisiae', 'match': 'exact'}, {'value': 'Escherichia coli', 'match': 'exact'}],
        'Pichia pastoris',
        ['Saccharomyces cerevisiae', 'Pichia pastoris'],
    ),
    (
        '把宿主标签 Host-A 改为 Host-B。',
        [{'value': 'Host-A', 'match': 'exact'}],
        'Host-B',
        ['Host-B'],
    ),
])
def test_latin_and_quoted_host_replacement_does_not_trigger_condition_omission(t2, base_hosts, new_host, expected_hosts):
    t1 = '查找宿主标签 Host-A 且培养基为 LB 的实验。' if len(base_hosts) == 1 else '查找宿主为酿酒酵母或大肠杆菌且培养基为 LB 的实验。'
    p1 = {
        'action': {
            'tool': 'experiment_search',
            'hosts': base_hosts,
            'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'LB'}],
        },
    }
    p2 = {
        'continuation': 'revision',
        'action': {'tool': 'experiment_search', 'hosts': [{'value': new_host, 'match': 'exact'}]},
    }
    handler, queries = search_upstream()
    client, calls = v2_client({t1: p1, t2: p2}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'lat-host-1', t1)
        assert r1['status'] == 'empty'
        r2 = ask(client, 'lat-host-2', t2, r1)
    assert r2['status'] == 'empty'
    assert len(calls) == 2
    assert queries[-1]['hosts'] == expected_hosts
    assert [(c['field'], c['value']) for c in queries[-1]['conditions']] == [('Medium', 'LB')]


def test_chinese_temperature_does_not_collide_with_bare_degree_and_supports_fahrenheit_reply():
    t1 = '筛选温度 > 30 的实验。'
    t2 = '不确定温度单位'
    t3 = '温度用 F'
    # Model hallucinates unit='C' even though user omitted the unit.
    p1 = {'action': {'tool': 'experiment_search', 'conditions': [{'field': 'Temperature', 'op': 'gt', 'value': 30, 'unit': 'C'}]}}
    p2 = {'continuation': 'clarification', 'action': {'tool': 'experiment_search', 'conditions': [{'field': 'Temperature', 'op': 'gt', 'value': 30}]}}
    p3 = {'continuation': 'clarification', 'action': {'tool': 'experiment_search', 'conditions': [{'field': 'Temperature', 'op': 'gt', 'value': 30, 'unit': 'F'}]}}
    handler, queries = search_upstream()
    client, _ = v2_client({t1: p1, t2: p2, t3: p3}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'deg-1', t1)
        assert r1['status'] == 'clarification' and queries == []
        r2 = ask(client, 'deg-2', t2, r1)
        assert r2['status'] == 'clarification' and queries == []
        r3 = ask(client, 'deg-3', t3, r2)
    assert r3['status'] == 'empty'
    assert [(c['field'], c['op'], c['value'], c['unit']) for c in queries[0]['conditions']] == [
        ('Temperature', 'gt', 30, 'F'),
    ]

    # Explicit numeric degree ("30 度") still grounds as Celsius.
    q_deg = '筛选温度 > 30 度 的实验。'
    p_deg = {'action': {'tool': 'experiment_search', 'conditions': [{'field': 'Temperature', 'op': 'gt', 'value': 30, 'unit': 'C'}]}}
    handler2, queries2 = search_upstream()
    client2, _ = v2_client({q_deg: p_deg}, handler2)
    with client2:
        client2.get('/assistant/capabilities')
        ans = ask(client2, 'deg-explicit', q_deg)
    assert ans['status'] == 'empty'
    assert [(c['field'], c['value'], c['unit']) for c in queries2[0]['conditions']] == [('Temperature', 30, 'C')]


def test_planless_model_unit_clarification_does_not_deadlock_on_followup():
    t1 = '筛选温度 > 30 的实验。'
    t2 = '摄氏度'
    p1 = {'action': {'tool': 'clarification', 'missingSlot': 'unit'}}
    p2 = {
        'continuation': 'clarification',
        'action': {'tool': 'experiment_search', 'conditions': [{'field': 'Temperature', 'op': 'gt', 'value': 30, 'unit': 'C'}]},
    }
    handler, queries = search_upstream()
    client, _ = v2_client({t1: p1, t2: p2}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'planless-u-1', t1)
        assert r1['status'] == 'clarification' and queries == []
        r2 = ask(client, 'planless-u-2', t2, r1)
    assert r2['status'] == 'empty'
    assert [(c['field'], c['value'], c['unit']) for c in queries[0]['conditions']] == [('Temperature', 30, 'C')]


def test_revision_same_field_or_is_rejected_not_rewritten_to_and():
    t1 = '查找宿主为大肠杆菌的实验。'
    t2 = '加上培养基为 LB 或 M9。'
    p1 = {'action': {'tool': 'experiment_search', 'hosts': [{'value': 'Escherichia coli', 'match': 'exact'}]}}
    p2 = {
        'continuation': 'revision',
        'action': {
            'tool': 'experiment_search',
            'combination': 'or',
            'hosts': [{'value': 'Escherichia coli', 'match': 'exact'}],
            'conditions': [
                {'field': 'Medium', 'op': 'eq', 'value': 'LB'},
                {'field': 'Medium', 'op': 'eq', 'value': 'M9'},
            ],
        },
    }
    handler, queries = search_upstream()
    client, _ = v2_client({t1: p1, t2: p2}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'rev-or-1', t1)
        assert r1['status'] == 'empty' and len(queries) == 1
        r2 = ask(client, 'rev-or-2', t2, r1)
    assert r2['status'] == 'unsupported'
    assert len(queries) == 1


def test_search_dual_baseline_basis_retry_unlocks_hosts_and_conditions():
    t1 = '查记录条件 Speed >= 10 且记录条件 Speed <= 80 的实验。'
    t2 = '查记录条件 Speed >= 20 且记录条件 Speed <= 90 的实验。'
    t3 = '把 Speed 上限改成 65。'

    def make_range(lo, hi, *, cont='new', basis='last'):
        body = {
            'action': {
                'tool': 'experiment_search',
                'conditions': [
                    {'field': 'Speed', 'op': 'gte', 'value': lo, 'scope': 'record'},
                    {'field': 'Speed', 'op': 'lte', 'value': hi, 'scope': 'record'},
                ],
            },
        }
        if cont != 'new':
            body['continuation'] = cont
            body['basis'] = basis
        return body

    handler, queries = search_upstream(fail_on_call=2)
    client, calls = v2_client({
        t1: make_range(10, 80),
        t2: make_range(20, 90),
        t3: [make_range(10, 65, cont='revision', basis='last'), make_range(20, 65, cont='revision', basis='failed')],
    }, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'sdual-1', t1)
        r2_resp = client.post('/assistant/query', json={
            'requestId': 'sdual-2', 'conversationId': r1['conversationId'],
            'scopeKey': 'fixture', 'locale': 'zh', 'message': t2,
        })
        assert r2_resp.status_code == 504
        r3 = ask(client, 'sdual-3', t3, r1)
    assert r3['status'] == 'empty'
    assert [[c['value'] for c in q['conditions']] for q in queries] == [[10, 80], [20, 90], [20, 65]]
    assert len(calls) == 4


@pytest.mark.parametrize('neg_reply', ['不要查 YPD', '别用 YPD', "don't use YPD"])
def test_condition_options_rejects_negated_verb_replies(neg_reply):
    t1 = '查找培养基为 YPD 或 SC 的实验。'
    p1 = {
        'action': {
            'tool': 'experiment_search',
            'combination': 'or',
            'conditions': [
                {'field': 'Medium', 'op': 'eq', 'value': 'YPD'},
                {'field': 'Medium', 'op': 'eq', 'value': 'SC'},
            ],
        },
    }
    p2 = {'continuation': 'clarification', 'action': {'tool': 'experiment_search', 'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'YPD'}]}}
    handler, queries = search_upstream()
    client, _ = v2_client({t1: p1, neg_reply: p2}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'negv-1', t1)
        assert r1['status'] == 'unsupported' and queries == []
        r2 = ask(client, 'negv-2', neg_reply, r1)
    assert r2['status'] == 'unsupported'
    assert queries == []

