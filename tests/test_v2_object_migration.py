"""Regression and boundary tests for v2 object and method lookup migration."""
import ast
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from assistant.App import create_app
from assistant.Settings import Settings


def v2_client(proposals, upstream, *, max_model_calls: int = 2):
    calls: list[dict] = []

    def model(request):
        body = json.loads(request.content)
        payload = json.loads(body['messages'][-1]['content'])
        if 'message' not in payload:
            return httpx.Response(200, json={
                'choices': [{'message': {'content': 'Summary.'}, 'finish_reason': 'stop'}],
            })
        calls.append(payload)
        entry = proposals[payload['message']]
        if callable(entry):
            reply = entry(payload)
        elif isinstance(entry, list):
            index = min(len([c for c in calls if c.get('message') == payload['message']]) - 1, len(entry) - 1)
            reply = entry[index]
        else:
            reply = entry
        if isinstance(reply, httpx.Response):
            return reply
        return httpx.Response(200, json={
            'choices': [{'message': {'content': json.dumps(reply, ensure_ascii=False)}, 'finish_reason': 'stop'}],
        })

    config = Settings(
        access_mode='shared', scope_confirmed=True, scope_key='fixture',
        gpcs_url='http://fixture', model_url='http://model/v1', model_name='fixture',
        query_orchestrator_mode='v2', max_model_calls=max_model_calls,
    )
    return TestClient(create_app(
        config, gpcs_transport=httpx.MockTransport(upstream), model_transport=httpx.MockTransport(model),
    )), calls


def ask(client: TestClient, request_id: str, message: str, prior: dict | None = None, **fields) -> dict:
    body = {'requestId': request_id, 'scopeKey': 'fixture', 'locale': fields.pop('locale', 'zh'), 'message': message, **fields}
    if prior is not None:
        body['conversationId'] = prior['conversationId']
    response = client.post('/assistant/query', json=body)
    assert response.status_code == 200, response.text
    return response.json()


def base_upstream(reads: list[str]):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = dict(request.url.params)
        if path == '/api/part/view' and not params.get('filter'):
            return httpx.Response(200, json={'items': []})
        reads.append(path + (f'?{request.url.query.decode()}' if request.url.query else ''))
        if path == '/api/experiment/detail/77':
            return httpx.Response(200, json={
                'ID': 77, 'name': 'Experiment 77', 'methodID': 5,
                'records': [
                    {'ID': 'QA-2_5', 'name': 'Fluorescence', 'value': 0, 'unit': '', 'sampleID': 'S1'},
                    {'ID': 'R7 run 1', 'name': 'OD', 'value': 1.2, 'unit': 'AU', 'sampleID': 'S1'},
                    {'ID': 'R7 run 2', 'name': 'OD', 'value': 1.4, 'unit': 'AU', 'sampleID': 'S2'},
                ],
            })
        if path == '/api/experiment/detail/78':
            return httpx.Response(200, json={
                'ID': 78, 'name': 'Experiment 78', 'methodID': 6,
                'records': [{'ID': 'R_1', 'name': 'Signal', 'value': 4.5, 'unit': 'AU', 'sampleID': 'S1'}],
            })
        if path == '/api/experiment/detail/106':
            return httpx.Response(200, json={'ID': 106, 'name': 'Experiment 106', 'methodID': None, 'records': []})
        if path == '/api/method/detail/5':
            return httpx.Response(200, json={
                'ID': 5, 'name': 'Method 5', 'author': 'Ada', 'date': '2026-01-01',
                'operations': [{'name': 'Incubate', 'description': 'Step 1: incubate.'}],
            })
        if path == '/api/method/detail/6':
            return httpx.Response(200, json={
                'ID': 6, 'name': 'Shared Method', 'author': 'Bob', 'date': '2026-01-02',
                'operations': [{'name': 'Wash', 'description': 'Step 1: wash.'}],
            })
        if path == '/api/part/detail/84':
            return httpx.Response(200, json={'ID': 84, 'name': 'Part 84', 'sequence': 'ATGC', 'functionality': 'Promoter'})
        if path == '/api/part/detail/85':
            return httpx.Response(200, json={'ID': 85, 'name': 'Part 85', 'sequence': 'GGCC', 'functionality': 'Terminator'})
        if path in ('/api/part/84/experiments', '/api/part/85/experiments'):
            pid = int(path.split('/')[-2])
            rel = params.get('relation', 'all')
            rows = [
                {'experimentId': pid + 100, 'name': f'Exp {pid + 100}', 'relation': 'direct',
                 'methodId': None, 'methodName': None, 'methodState': 'unregistered', 'methodSourceState': 'null',
                 'evidence': {'recordId': 'r1', 'recordIndex': 0, 'contextId': None}, 'missing': []},
                {'experimentId': pid + 200, 'name': f'Exp {pid + 200}', 'relation': 'context',
                 'methodId': None, 'methodName': None, 'methodState': 'unregistered', 'methodSourceState': 'null',
                 'evidence': {'recordId': 'r2', 'recordIndex': 1, 'contextId': 9}, 'missing': []},
            ]
            filtered = [r for r in rows if rel in ('all', r['relation'])]
            return httpx.Response(200, json={
                'partId': pid, 'generation': 'g1', 'items': filtered, 'total': len(filtered),
                'counts': {'directExperiments': 1, 'contextExperiments': 1, 'allExperiments': 2},
                'partial': False, 'hasMore': False, 'nextCursor': None,
            })
        if path == '/api/experiment/summaries':
            ids = request.url.params.get_list('ID')
            return httpx.Response(200, json={
                'generation': 'g1',
                'items': [{'ID': int(i), 'name': f'Exp {i}', 'recordCount': 1} for i in ids],
            })
        if path == '/api/part/view' and params.get('filter', '').startswith('ID='):
            pid = int(params['filter'].split('=', 1)[1])
            return httpx.Response(200, json={'items': [{'ID': pid, 'name': f'Part {pid}'}]})
        if path == '/api/experiment/view' and params.get('filter', '').startswith('ID='):
            eid = int(params['filter'].split('=', 1)[1])
            return httpx.Response(200, json={'items': [{'ID': eid, 'name': f'Experiment {eid}'}]})
        if path == '/api/method/view':
            flt = params.get('filter', '')
            if flt == 'ID=5':
                return httpx.Response(200, json={'items': [{'ID': 5, 'name': 'Shared Method'}]})
            if flt == 'ID=6':
                return httpx.Response(200, json={'items': [{'ID': 6, 'name': 'Shared Method'}]})
            if 'Shared Method' in flt:
                return httpx.Response(200, json={'items': [
                    {'ID': 5, 'name': 'Shared Method'},
                    {'ID': 6, 'name': 'Shared Method'},
                ]})
            return httpx.Response(200, json={'items': []})
        if path == '/api/experiment/search':
            checks = [
                {'field': json.loads(raw)['field'], 'state': 'present'}
                for raw in request.url.params.get_list('condition')
            ]
            return httpx.Response(200, json={
                'items': [{'experimentId': 77, 'name': 'Experiment 77', 'methodId': 5, 'contextIds': [],
                           'recordIds': ['QA-2_5'], 'conditions': []}],
                'total': 1, 'hasMore': False, 'nextCursor': None, 'generation': 'g1',
                'conditionFieldChecks': checks,
            })
        return httpx.Response(404, json={'detail': 'Not Found'})
    return handler


def test_guard_modules_do_not_import_planning_conversation_or_i18n():
    agent_dir = Path(__file__).resolve().parents[1] / 'src' / 'assistant' / 'application' / 'agent'
    forbidden = (
        'assistant.application.agent.Planning',
        'assistant.application.conversation',
        'assistant.i18n',
    )
    for name in ('ActionGuard.py', 'RecordGuard.py', 'SearchGuard.py', 'ObjectGuard.py'):
        tree = ast.parse((agent_dir / name).read_text(encoding='utf-8'), filename=name)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not any(alias.name == f or alias.name.startswith(f + '.') for f in forbidden), (name, alias.name)
            elif isinstance(node, ast.ImportFrom):
                assert node.level == 0, (name, node.module, node.level)
                if node.module:
                    assert not any(node.module == f or node.module.startswith(f + '.') for f in forbidden), (name, node.module)
                    for alias in node.names:
                        full = f'{node.module}.{alias.name}'
                        assert not any(full == f or full.startswith(f + '.') for f in forbidden), (name, full)


@pytest.mark.parametrize('question', [
    'Which method does experiment 77 have on file?',
    'Which registered method does experiment 77 rely on?',
    'Please retrieve the registered method for experiment 77 filed here.',
    '实验 77 填报了什么方法？给我来源。',
    'Please take experiment 77 from that list and check which method is registered for it.',
])
def test_experiment_method_id_works_without_requirements_across_verb_tails(question):
    reads: list[str] = []
    proposal = {'action': {'tool': 'experiment_method', 'target': {'mode': 'id', 'type': 'experiment', 'id': '77'}, 'content': 'registration'}}
    client, calls = v2_client({question: proposal}, base_upstream(reads))
    with client:
        client.get('/assistant/capabilities')
        ans = ask(client, 'm-verb', question, locale='en' if question.isascii() else 'zh')
    assert len(calls) == 1
    assert ans['status'] == 'answer'
    assert any(s['sourceId'] == 'method:5' for s in ans['sources'])


def test_narrative_experiment_mention_cannot_override_page_experiment():
    reads: list[str] = []
    q = 'The report mentions experiment 77 from last week. Show the registered method for the experiment on screen.'
    wrong = {'action': {'tool': 'experiment_method', 'target': {'mode': 'id', 'type': 'experiment', 'id': '77'}, 'content': 'registration'}}
    fixed = {'action': {'tool': 'experiment_method', 'target': {'mode': 'reference', 'type': 'experiment', 'reference': 'page'}, 'content': 'registration'}}
    client, calls = v2_client({q: [wrong, fixed]}, base_upstream(reads))
    with client:
        client.get('/assistant/capabilities')
        ans = ask(client, 'narr-1', q, locale='en', pageObject={'type': 'experiment', 'id': '78'})
    assert len(calls) == 2
    assert ans['status'] == 'answer'
    assert any(s['sourceId'] == 'experiment:78' for s in ans['sources'])
    assert not any('/experiment/detail/77' in r for r in reads)


def test_experiment_method_rejects_overview_question_and_example_method_mention():
    reads: list[str] = []
    q = '查看实验 77 的概览。格式示例：登记方法。'
    wrong = {'action': {'tool': 'experiment_method', 'target': {'mode': 'id', 'type': 'experiment', 'id': '77'}, 'content': 'registration'}}
    fixed = {'action': {'tool': 'object_details', 'target': {'mode': 'id', 'type': 'experiment', 'id': '77'}}}
    client, calls = v2_client({q: [wrong, fixed]}, base_upstream(reads))
    with client:
        client.get('/assistant/capabilities')
        ans = ask(client, 'ov-1', q)
    assert len(calls) == 2
    assert ans['status'] == 'answer'
    assert not any('/method/detail/' in r for r in reads)


def test_raw_method_id_status_question_auto_promotes_to_experiment_method():
    reads: list[str] = []
    q = '实验 106 的方法登记有没有条目？'
    raw_field = {'action': {'tool': 'object_details', 'target': {'mode': 'id', 'type': 'experiment', 'id': '106'}, 'fields': ['methodID']}}
    client, calls = v2_client({q: raw_field}, base_upstream(reads))
    with client:
        client.get('/assistant/capabilities')
        ans = ask(client, 'reg-1', q)
    assert len(calls) == 1
    assert ans['status'] == 'empty'
    assert any(s['sourceId'] == 'experiment:106' for s in ans['sources'])


def test_object_details_blocks_sample_fields_and_hijacking_part_capability_boundary():
    reads: list[str] = []
    q1 = '查看实验 77 的全部测量。'
    q2 = '哪个样本？'
    q3 = '选 S1。'
    q_sample = '查看它的字段。'
    p1 = {'action': {'tool': 'measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '77'}}}
    p2 = {'action': {'tool': 'measurements', 'target': {'mode': 'reference', 'type': 'experiment', 'reference': 'previous'}, 'chooseRelated': 'sample'}}
    p3 = lambda payload: {
        'candidateId': payload['currentCandidates'][0]['candidateId'],
        'action': {'tool': 'measurements', 'target': {'mode': 'reference', 'type': 'sample', 'reference': 'previous'}},
    }
    bad_sample = {'action': {'tool': 'object_details', 'target': {'mode': 'reference', 'type': 'sample', 'reference': 'previous'}, 'fields': ['name']}}
    client, _ = v2_client({q1: p1, q2: p2, q3: p3, q_sample: [bad_sample, bad_sample]}, base_upstream(reads))
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'smp-1', q1)
        r2 = ask(client, 'smp-2', q2, r1)
        r3 = ask(client, 'smp-3', q3, r2)
        reads.clear()
        resp = client.post('/assistant/query', json={
            'requestId': 'smp-f', 'conversationId': r3['conversationId'],
            'scopeKey': 'fixture', 'locale': 'zh', 'message': q_sample,
        })
    assert resp.status_code == 500 and resp.json()['code'] == 'plan_unverified'
    assert not any('/sample/' in r for r in reads)

    reads.clear()
    q_whole_exp = '先按元件 ID 84 的背景关联找到实验，再列出这些实验中的所有测量记录，包含不关联这个元件的记录。'
    bad_obj = {'action': {'tool': 'object_details', 'target': {'mode': 'id', 'type': 'part', 'id': '84'}}}
    client2, calls2 = v2_client({q_whole_exp: bad_obj}, base_upstream(reads))
    with client2:
        client2.get('/assistant/capabilities')
        ans = ask(client2, 'whole-exp-obj', q_whole_exp)
    assert len(calls2) == 1
    assert ans['status'] == 'clarification'
    assert reads == []


def test_object_details_records_field_checks_competing_prefix_record_ids():
    reads: list[str] = []
    q = '查看实验 77 的 records 字段中记录 R7 run 1 的原值。'
    prop = {'action': {'tool': 'object_details', 'target': {'mode': 'id', 'type': 'experiment', 'id': '77'},
                       'fields': ['records'], 'recordId': 'R7 run'}}
    client, calls = v2_client({q: prop}, base_upstream(reads))
    with client:
        client.get('/assistant/capabilities')
        ans = ask(client, 'rec-pfx', q)
    assert len(calls) == 1
    assert ans['status'] == 'clarification'


def test_method_directory_candidate_selection_rechecks_only_catalog_page():
    reads: list[str] = []
    q1 = '按完整标题“Shared Method”查找同名方法，先列出候选让我选。'
    q2 = '选方法 6。'
    p1 = {'action': {'tool': 'object_details', 'target': {'mode': 'name', 'type': 'method', 'value': 'Shared Method', 'match': 'exact'}}}

    def p2(payload):
        cid = payload['currentCandidates'][0]['candidateId']
        return {
            'candidateId': cid,
            'action': {'tool': 'object_details', 'target': {'mode': 'id', 'type': 'method', 'id': '6'}},
        }

    client, calls = v2_client({q1: p1, q2: p2}, base_upstream(reads))
    with client:
        client.get('/assistant/capabilities')
        w = ask(client, 'md-1', q1)
        assert w['status'] == 'clarification'
        assert not any('/method/detail/' in r for r in reads)
        reads.clear()
        ans = ask(client, 'md-2', q2, w)
    assert ans['status'] == 'answer'
    assert any('/method/view?pageIndex=1&pageSize=1&filter=ID%3D6' in r or 'ID=6' in r for r in reads)
    assert any('/method/detail/6' in r for r in reads)
    assert not any('/method/detail/5' in r for r in reads)


def test_sample_choose_related_then_selection_and_verified_previous_object():
    reads: list[str] = []
    q1 = '查看实验 77 的全部测量。'
    q2 = '哪个样本？'
    q3 = '选 S1。'
    q4 = '它的全部测量值呢？'
    p1 = {'action': {'tool': 'measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '77'}}}
    p2 = {'action': {'tool': 'measurements', 'target': {'mode': 'reference', 'type': 'experiment', 'reference': 'previous'}, 'chooseRelated': 'sample'}}

    def p3(payload):
        assert len(payload['currentCandidates']) == 1
        return {
            'candidateId': payload['currentCandidates'][0]['candidateId'],
            'action': {'tool': 'measurements', 'target': {'mode': 'reference', 'type': 'sample', 'reference': 'previous'}},
        }

    def p4(payload):
        assert payload.get('previousObject', {}).get('type') == 'sample'
        assert payload['previousObject'].get('sampleId') == 'S1'
        return {'action': {'tool': 'measurements', 'target': {'mode': 'reference', 'type': 'sample', 'reference': 'previous'}}}

    client, _ = v2_client({q1: p1, q2: p2, q3: p3, q4: p4}, base_upstream(reads))
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'sm-1', q1)
        assert r1['status'] in ('answer', 'sources_only')
        reads.clear()
        r2 = ask(client, 'sm-2', q2, r1)
        assert r2['status'] == 'clarification'
        assert sorted(c['id'] for c in r2['candidates']) == ['S1', 'S2']
        # Active task already held exp 77 so no redundant /api/experiment/view probe!
        assert not any('/experiment/view' in r for r in reads)
        r3 = ask(client, 'sm-3', q3, r2)
        assert r3['status'] in ('answer', 'sources_only')
        assert all(f['sampleId'] == 'S1' for f in r3['facts'])
        r4 = ask(client, 'sm-4', q4, r3)
        assert r4['status'] in ('answer', 'sources_only')
        assert all(f['sampleId'] == 'S1' for f in r4['facts'])


def test_part_association_revisions_preserve_scope_and_support_widening():
    reads: list[str] = []
    q1 = '列出元件 84 的关联实验。'
    q2 = '只看直接关联的。'
    q3 = '名字给我就行'
    q4 = '改看当前页元件。'
    q5 = '两类关联都要。'
    p1 = {'action': {'tool': 'part_experiments', 'target': {'mode': 'id', 'type': 'part', 'id': '84'}}}
    p2 = {'continuation': 'revision', 'action': {'tool': 'part_experiments', 'target': {'mode': 'id', 'type': 'part', 'id': '84'}, 'relationshipKinds': ['direct-records']}, 'scopeQuote': '只看直接关联'}
    # Deliberately mislabeled continuation='new' with default both relationshipKinds!
    p3 = {'continuation': 'new', 'action': {'tool': 'part_experiments', 'target': {'mode': 'reference', 'type': 'part', 'reference': 'previous'}}}
    p4 = {'continuation': 'revision', 'action': {'tool': 'part_experiments', 'target': {'mode': 'reference', 'type': 'part', 'reference': 'page'}}}
    p5 = {'continuation': 'revision', 'action': {'tool': 'part_experiments', 'target': {'mode': 'reference', 'type': 'part', 'reference': 'previous'}, 'relationshipKinds': ['direct-records', 'context-records']}}

    client, _ = v2_client({q1: p1, q2: p2, q3: p3, q4: p4, q5: p5}, base_upstream(reads))
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'pr-1', q1)
        assert r1['partExperiments']['coverage']['total'] == 2
        r2 = ask(client, 'pr-2', q2, r1)
        assert r2['appliedQuery']['relationshipKinds'] == ['direct-records']
        assert r2['partExperiments']['coverage']['total'] == 1
        r3 = ask(client, 'pr-3', q3, r2)
        # Scope preserved as direct-records, display narrowed to ['name']!
        assert r3['appliedQuery']['relationshipKinds'] == ['direct-records']
        assert r3['display']['columns'] == ['name']
        r4 = ask(client, 'pr-4', q4, r3, pageObject={'type': 'part', 'id': '85'})
        assert r4['appliedQuery']['relationshipKinds'] == ['direct-records']
        assert any(s['sourceId'] == 'part:85' for s in r4['sources'])
        r5 = ask(client, 'pr-5', q5, r4, pageObject={'type': 'part', 'id': '85'})
        assert set(r5['appliedQuery']['relationshipKinds']) == {'direct-records', 'context-records'}
        assert r5['partExperiments']['coverage']['total'] == 2


def test_preplanning_failure_stays_on_failed_target_and_explicit_success_selection_promotes_basis():
    reads: list[str] = []
    fail_85 = {'flag': True}

    def upstream(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/api/part/detail/85' and fail_85['flag']:
            return httpx.Response(503, json={'detail': 'Unavailable'})
        return base_upstream(reads)(request)

    q1 = '列出元件 84 的关联实验。'
    q2 = '列出元件 85 的关联实验。'
    q3 = '只看直接关联的。'
    q4 = '回到上次成功的查询，只看直接关联。'
    p1 = {'action': {'tool': 'part_experiments', 'target': {'mode': 'id', 'type': 'part', 'id': '84'}}}
    p2 = {'action': {'tool': 'part_experiments', 'target': {'mode': 'id', 'type': 'part', 'id': '85'}}}
    # Model wrongly uses previous reference without basis after failure -> must bind to failed 85, not 84!
    p3 = {'continuation': 'new', 'action': {'tool': 'part_experiments', 'target': {'mode': 'reference', 'type': 'part', 'reference': 'previous'}, 'relationshipKinds': ['direct-records']}, 'scopeQuote': '只看直接关联'}
    # Model omits basis on explicit return to last success -> promoted to basis='last' (part 84)!
    p4 = {'continuation': 'new', 'action': {'tool': 'part_experiments', 'target': {'mode': 'reference', 'type': 'part', 'reference': 'previous'}, 'relationshipKinds': ['direct-records']}, 'scopeQuote': '只看直接关联'}

    client, _ = v2_client({q1: p1, q2: p2, q3: p3, q4: p4}, upstream)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'fb-1', q1)
        resp2 = client.post('/assistant/query', json={
            'requestId': 'fb-2', 'conversationId': r1['conversationId'],
            'scopeKey': 'fixture', 'locale': 'zh', 'message': q2,
        })
        assert resp2.status_code == 503
        fail_85['flag'] = False
        r3 = ask(client, 'fb-3', q3, r1)
        assert any(s['sourceId'] == 'part:85' for s in r3['sources'])
        assert not any(s['sourceId'] == 'part:84' for s in r3['sources'])

    # Now test explicit selection of last success when failed_request is active.
    fail_85['flag'] = True
    reads.clear()
    client2, _ = v2_client({q1: p1, q2: p2, q4: p4}, upstream)
    with client2:
        client2.get('/assistant/capabilities')
        r1 = ask(client2, 'fs-1', q1)
        resp2 = client2.post('/assistant/query', json={
            'requestId': 'fs-2', 'conversationId': r1['conversationId'],
            'scopeKey': 'fixture', 'locale': 'zh', 'message': q2,
        })
        assert resp2.status_code == 503
        r4 = ask(client2, 'fs-4', q4, r1)
        assert any(s['sourceId'] == 'part:84' for s in r4['sources'])
        assert r4['appliedQuery']['relationshipKinds'] == ['direct-records']


def test_unquoted_failed_experiment_disambiguates_against_page_then_resumes():
    reads: list[str] = []
    q1 = '查实验 Fixture Prior 或 Fixture Other 的登记方法。'
    q2 = '它登记的方法呢？'
    q3 = '当前页'
    bad = {'action': {'tool': 'experiment_method', 'target': {'mode': 'name', 'type': 'experiment', 'value': 'Nonexistent'}}}
    p2 = {'action': {'tool': 'experiment_method', 'target': {'mode': 'reference', 'type': 'experiment', 'reference': 'demonstrative'}, 'content': 'registration'}}

    client, _ = v2_client({q1: [bad, bad], q2: p2}, base_upstream(reads))
    with client:
        client.get('/assistant/capabilities')
        r1 = client.post('/assistant/query', json={'requestId': 'ft-1', 'scopeKey': 'fixture', 'locale': 'zh', 'message': q1})
        assert r1.status_code == 500
        cid = r1.json()['conversationId']
        r2 = ask(client, 'ft-2', q2, {'conversationId': cid}, pageObject={'type': 'experiment', 'id': '77'})
        assert r2['status'] == 'clarification'
        assert reads == []
        r3 = ask(client, 'ft-3', q3, r2, pageObject={'type': 'experiment', 'id': '77'})
        assert r3['status'] == 'answer'
        assert any(s['sourceId'] == 'experiment:77' for s in r3['sources'])


def test_planless_record_target_continuation_separates_original_uncertainty_and_overrides_columns():
    reads: list[str] = []
    q1 = 'Read the value, unit and source for record QA-2_5 once you know its experiment. I am unsure whether record QA-2_5 belongs to experiment 77 or experiment 78.'
    q2 = 'I checked: use experiment 77. Show only the measurement name and record ID.'
    w1 = {'action': {'tool': 'clarification', 'missingSlot': 'target', 'missingTarget': 'experiment'}}
    wrong_obj = {'continuation': 'clarification', 'action': {'tool': 'object_details', 'target': {'mode': 'id', 'type': 'experiment', 'id': '77'}}}
    fixed_rec = {'continuation': 'clarification', 'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '77'}, 'recordId': 'QA-2_5'}}

    client, calls = v2_client({q1: w1, q2: [wrong_obj, fixed_rec]}, base_upstream(reads))
    with client:
        client.get('/assistant/capabilities')
        waiting = ask(client, 'pl-1', q1, locale='en')
        assert waiting['status'] == 'clarification' and reads == []
        ans = ask(client, 'pl-2', q2, waiting, locale='en')
    assert len(calls) == 3
    assert ans['status'] == 'answer'
    assert ans['display']['columns'] == ['measurementName', 'recordId']
    assert [(f['recordId'], f['value'], f['unit']) for f in ans['facts']] == [('QA-2_5', 0, '')]


def test_cross_tool_retry_normalizes_spurious_failed_basis_after_prior_query():
    reads: list[str] = []
    q1 = '列出元件 84 的关联实验。'
    q2 = '查看实验 77 登记的方法步骤。'
    p1 = {'action': {'tool': 'part_experiments', 'target': {'mode': 'id', 'type': 'part', 'id': '84'}}}
    # Call 1 omits content='steps'; Call 2 fixes content='steps' but spuriously sets continuation='revision', basis='failed'.
    p2_bad = {'action': {'tool': 'experiment_method', 'target': {'mode': 'id', 'type': 'experiment', 'id': '77'}, 'content': 'registration'}}
    p2_fix = {'continuation': 'revision', 'basis': 'failed', 'action': {'tool': 'experiment_method', 'target': {'mode': 'id', 'type': 'experiment', 'id': '77'}, 'content': 'steps'}}

    client, calls = v2_client({q1: p1, q2: [p2_bad, p2_fix]}, base_upstream(reads))
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'ct-1', q1)
        r2 = ask(client, 'ct-2', q2, r1)
    assert len(calls) == 3
    assert r2['status'] == 'answer'
    assert any(s['sourceId'] == 'method:5' for s in r2['sources'])


def test_object_revision_disambiguates_conflict_pronoun_blocks_ungrounded_page_and_keeps_fresh_queries_clean():
    # 1. Bare pronoun revision on conflicting page vs previous must clarify with 0 reads and preserve columns.
    reads: list[str] = []
    q1 = '列出元件 84 的关联实验。'
    q2 = '用表格列出它关联的实验编号和来源。'
    q3 = '当前页'
    p1 = {'action': {'tool': 'part_experiments', 'target': {'mode': 'id', 'type': 'part', 'id': '84'}}}
    p2 = {
        'continuation': 'revision',
        'action': {'tool': 'part_experiments', 'target': {'mode': 'reference', 'type': 'part', 'reference': 'previous'}},
        'presentation': {'columns': ['experimentId', 'source']},
    }
    client, _ = v2_client({q1: p1, q2: p2}, base_upstream(reads))
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'rp-1', q1)
        reads.clear()
        w2 = ask(client, 'rp-2', q2, r1, pageObject={'type': 'part', 'id': '85'})
        assert w2['status'] == 'clarification'
        assert {c['id'] for c in w2['candidates']} == {'84', '85'}
        assert not any('/experiments' in r or '/detail/' in r for r in reads)
        r3 = ask(client, 'rp-3', q3, w2, pageObject={'type': 'part', 'id': '85'})
        assert r3['status'] == 'answer'
        assert any(s['sourceId'] == 'part:85' for s in r3['sources'])
        assert r3['display']['columns'] == ['experimentId', 'source']

    # 2. Ungrounded reference='page' on revision must trigger retry and never read the unrelated page object.
    reads.clear()
    q_dir = '只看直接关联的。'
    p_bad_page = {
        'continuation': 'revision',
        'action': {'tool': 'part_experiments', 'target': {'mode': 'reference', 'type': 'part', 'reference': 'page'},
                   'relationshipKinds': ['direct-records']},
        'scopeQuote': '只看直接关联',
    }
    p_fix_prev = {
        'continuation': 'revision',
        'action': {'tool': 'part_experiments', 'target': {'mode': 'reference', 'type': 'part', 'reference': 'previous'},
                   'relationshipKinds': ['direct-records']},
        'scopeQuote': '只看直接关联',
    }
    client2, calls2 = v2_client({q1: p1, q_dir: [p_bad_page, p_fix_prev]}, base_upstream(reads))
    with client2:
        client2.get('/assistant/capabilities')
        r_base = ask(client2, 'up-1', q1)
        reads.clear()
        r_dir = ask(client2, 'up-2', q_dir, r_base, pageObject={'type': 'part', 'id': '85'})
    assert len(calls2) == 3 and r_dir['status'] == 'answer'
    assert any(s['sourceId'] == 'part:84' for s in r_dir['sources'])
    assert not any('/part/85/' in r or '/part/detail/85' in r for r in reads)

    # 3. Fresh self-contained explicit query after narrowed part query must NOT inherit direct-only scope.
    reads.clear()
    q_fresh = '请完整列出元件 84 的所有关联实验。'
    p_fresh = {'continuation': 'new', 'action': {'tool': 'part_experiments', 'target': {'mode': 'id', 'type': 'part', 'id': '84'}, 'resultRange': 'all'}}
    client3, _ = v2_client({q1: p1, q_dir: p_fix_prev, q_fresh: p_fresh}, base_upstream(reads))
    with client3:
        client3.get('/assistant/capabilities')
        a1 = ask(client3, 'fr-1', q1)
        a2 = ask(client3, 'fr-2', q_dir, a1)
        assert a2['appliedQuery']['relationshipKinds'] == ['direct-records']
        a3 = ask(client3, 'fr-3', q_fresh, a2)
        assert set(a3['appliedQuery']['relationshipKinds']) == {'direct-records', 'context-records'}
        assert a3['partExperiments']['coverage']['total'] == 2

    # 4. object_details field change resets segment=1 and drops stale recordId.
    reads.clear()
    qe1 = '查看实验 77 的 records 字段中记录 QA-2_5 的第 1 段。'
    qe2 = '改看它的名称字段。'
    pe1 = {'action': {'tool': 'object_details', 'target': {'mode': 'id', 'type': 'experiment', 'id': '77'},
                      'fields': ['records'], 'recordId': 'QA-2_5', 'segment': 1}}
    pe2 = {'continuation': 'revision', 'action': {'tool': 'object_details', 'target': {'mode': 'reference', 'type': 'experiment', 'reference': 'previous'},
                                                  'fields': ['name'], 'recordId': 'QA-2_5', 'segment': 2}}
    client4, _ = v2_client({qe1: pe1, qe2: pe2}, base_upstream(reads))
    with client4:
        client4.get('/assistant/capabilities')
        re1 = ask(client4, 'od-1', qe1)
        assert re1['status'] in ('answer', 'sources_only')
        re2 = ask(client4, 'od-2', qe2, re1)
        assert re2['status'] in ('answer', 'sources_only')
        assert any(s['sourceId'] == 'experiment:77' for s in re2['sources'])
        assert 'Experiment 77' in re2['summary']
        assert 'QA-2_5' not in re2['summary']
    # Direct guard verification: changing fields clears stale recordId and resets segment to 1.
    from assistant.application.agent import ObjectGuard
    from assistant.application.agent.ActionGuard import ExecutePlan
    from assistant.application.query.QueryPlan import PlannedQuery, V2Proposal
    base_plan = V2Proposal.model_validate(pe1).query_plan()
    base_plan.action.segment = 2
    base_pq = PlannedQuery(base_plan, qe1, bound_target={'type': 'experiment', 'id': '77'})
    outcome = ObjectGuard.check_object_revision(
        V2Proposal.model_validate(pe2), qe2, base_pq, None, {'type': 'experiment', 'id': '77'},
    )
    assert isinstance(outcome, ExecutePlan)
    assert outcome.plan.action.fields == ['name']
    assert outcome.plan.action.recordId is None
    assert outcome.plan.action.segment == 1


@pytest.mark.parametrize('question,locale', [
    ('Find methods whose titles contain "Shared Method". Let me pick one.', 'en'),
    ('查找标题包含“Shared Method”的方法，先列出候选让我选。', 'zh'),
])
def test_object_details_method_title_contains_search_allows_partial_match(question, locale):
    reads: list[str] = []
    prop = {'action': {'tool': 'object_details', 'target': {'mode': 'name', 'type': 'method', 'value': 'Shared Method', 'match': 'contains'}}}
    client, calls = v2_client({question: prop}, base_upstream(reads))
    with client:
        client.get('/assistant/capabilities')
        ans = ask(client, 'mt-c', question, locale=locale)
    assert len(calls) == 1
    assert ans['status'] == 'clarification'
    assert {c['id'] for c in ans['candidates']} == {'5', '6'}
    assert not any('/method/detail/' in r for r in reads)


def test_pending_experiment_method_bare_target_reply_preserves_original_tool():
    reads: list[str] = []
    q1 = '那个实验登记了什么方法？'
    q2 = '实验 77'
    p1 = {'action': {'tool': 'experiment_method', 'target': {'mode': 'reference', 'type': 'experiment', 'reference': 'demonstrative'}, 'content': 'registration'}}
    # Model mistakenly downgrades bare target reply to object_details; guard must keep pending experiment_method.
    p2_downgraded = {'continuation': 'clarification', 'action': {'tool': 'object_details', 'target': {'mode': 'id', 'type': 'experiment', 'id': '77'}}}
    client, calls = v2_client({q1: p1, q2: p2_downgraded}, base_upstream(reads))
    with client:
        client.get('/assistant/capabilities')
        w1 = ask(client, 'pm-1', q1)
        assert w1['status'] == 'clarification' and reads == []
        r2 = ask(client, 'pm-2', q2, w1)
    assert len(calls) == 2
    assert r2['status'] == 'answer'
    assert any(s['sourceId'] == 'method:5' for s in r2['sources'])


def test_cross_tool_previous_part_and_preplanning_failure_retries():
    # 1. Cross-tool previous part: object_details(part 84) -> part_experiments(previous).
    reads: list[str] = []
    q1 = '查看元件 84 的基本信息。'
    q2 = '它关联了哪些实验？'
    p1 = {'action': {'tool': 'object_details', 'target': {'mode': 'id', 'type': 'part', 'id': '84'}}}
    p2 = {'action': {'tool': 'part_experiments', 'target': {'mode': 'reference', 'type': 'part', 'reference': 'previous'}}}
    client, calls = v2_client({q1: p1, q2: p2}, base_upstream(reads))
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'xt-1', q1)
        assert r1['status'] in ('answer', 'sources_only')
        r2 = ask(client, 'xt-2', q2, r1)
    assert len(calls) == 2 and r2['status'] == 'answer'
    assert any(s['sourceId'] == 'part:84' for s in r2['sources'])

    # 2. Preplanning 503 on experiment_search (failed_plan=None) followed by retry succeeds.
    reads.clear()
    qs1 = '查找培养基为 LB 的实验。'
    qs2 = '重试刚才失败的查询。'
    ps_fail = httpx.Response(503, json={'error': 'temporary'})
    ps_ok = {'continuation': 'revision', 'basis': 'failed',
             'action': {'tool': 'experiment_search', 'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'LB', 'scope': 'record'}]}}
    client2, _ = v2_client({qs1: ps_fail, qs2: ps_ok}, base_upstream(reads))
    with client2:
        client2.get('/assistant/capabilities')
        err = client2.post('/assistant/query', json={'requestId': 'fs-s1', 'scopeKey': 'fixture', 'locale': 'zh', 'message': qs1})
        assert err.status_code == 503
        cid = err.json()['conversationId']
        ans = ask(client2, 'fs-s2', qs2, {'conversationId': cid})
    assert ans['status'] == 'answer'
    assert any('/experiment/search' in r for r in reads)

    # 3. Preplanning 503 on page-scoped part_experiments (failed_plan=None) followed by revision after leaving page binds failed_page.
    reads.clear()
    qp1 = '列出当前页元件的关联实验。'
    qp2 = '只看直接关联的。'
    pp_ok = {
        'continuation': 'revision', 'basis': 'failed',
        'action': {'tool': 'part_experiments', 'target': {'mode': 'reference', 'type': 'part', 'reference': 'page'},
                   'relationshipKinds': ['direct-records']},
        'scopeQuote': '只看直接关联',
    }
    client3, _ = v2_client({qp1: ps_fail, qp2: pp_ok}, base_upstream(reads))
    with client3:
        client3.get('/assistant/capabilities')
        err_p = client3.post('/assistant/query', json={
            'requestId': 'fp-1', 'scopeKey': 'fixture', 'locale': 'zh',
            'message': qp1, 'pageObject': {'type': 'part', 'id': '85'},
        })
        assert err_p.status_code == 503
        cid_p = err_p.json()['conversationId']
        ans_p = ask(client3, 'fp-2', qp2, {'conversationId': cid_p})
    assert ans_p['status'] == 'answer'
    assert any(s['sourceId'] == 'part:85' for s in ans_p['sources'])
    assert ans_p['appliedQuery']['relationshipKinds'] == ['direct-records']


def test_revoked_part_single_probe_context_budget_and_contrastive_name():
    from assistant.application.agent import AgentLoop

    # 1. Context budget accounts for previousObject and caps total projected context under limit.
    req = {
        'previousObject': {'type': 'part', 'id': '84', 'name': 'x' * 500},
        'recentTurns': [{'turn': i, 'text': 'y' * 400} for i in range(6)],
        'pendingTask': {'kind': 'clarification', 'question': 'z' * 500},
    }
    AgentLoop._apply_context_budget(req, limit=900)
    projected = {k: req[k] for k in ('previousObject', 'recentTurns', 'pendingTask', 'activeTask', 'failedTask', 'currentCandidates') if k in req}
    assert len(json.dumps(projected, ensure_ascii=False)) <= 900

    # 2. Revoked part triggers at most ONE /api/part/view probe in project_context.
    reads: list[str] = []
    revoked = {'flag': False}

    def upstream(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/api/part/view' and request.url.params.get('filter') == 'ID=84' and revoked['flag']:
            reads.append(request.url.path + '?' + request.url.query.decode())
            return httpx.Response(200, json={'items': []})
        return base_upstream(reads)(request)

    q1 = '列出元件 84 的关联实验。'
    q2 = '只看它直接关联的。'
    p1 = {'action': {'tool': 'part_experiments', 'target': {'mode': 'id', 'type': 'part', 'id': '84'}}}
    p2 = {'action': {'tool': 'clarification', 'missingSlot': 'target', 'missingTarget': 'part'}}
    client, _ = v2_client({q1: p1, q2: p2}, upstream)
    with client:
        client.get('/assistant/capabilities')
        r1 = ask(client, 'rv-1', q1)
        assert r1['status'] == 'answer'
        reads.clear()
        revoked['flag'] = True
        r2 = ask(client, 'rv-2', q2, r1)
    assert r2['status'] == 'clarification'
    part_probes = [r for r in reads if '/api/part/view' in r and ('ID=84' in r or 'ID%3D84' in r)]
    assert len(part_probes) == 1

    # 3. Contrastive named correction accepts the positive target after "而是".
    reads.clear()
    qc = '不是方法“Wrong Method”而是方法“Shared Method”的详情，先列出候选让我选。'
    pc = {'action': {'tool': 'object_details', 'target': {'mode': 'name', 'type': 'method', 'value': 'Shared Method', 'match': 'exact'}}}
    client2, calls2 = v2_client({qc: pc}, base_upstream(reads))
    with client2:
        client2.get('/assistant/capabilities')
        rc = ask(client2, 'cn-1', qc)
    assert len(calls2) == 1
    assert rc['status'] == 'clarification'
    assert {c['id'] for c in rc['candidates']} == {'5', '6'}


def test_pending_target_allows_explicit_same_entity_tool_switches():
    # 1. Pending object_details(experiment) -> explicit experiment_method switches tools.
    reads: list[str] = []
    q_det_wait = '查看那个实验的基本信息。'
    p_det_wait = {'action': {'tool': 'object_details', 'target': {'mode': 'reference', 'type': 'experiment', 'reference': 'demonstrative'}}}
    q_to_meth = '实验 77 登记了什么方法？'
    p_to_meth = {'action': {'tool': 'experiment_method', 'target': {'mode': 'id', 'type': 'experiment', 'id': '77'}, 'content': 'registration'}}
    client1, _ = v2_client({q_det_wait: p_det_wait, q_to_meth: p_to_meth}, base_upstream(reads))
    with client1:
        client1.get('/assistant/capabilities')
        w1 = ask(client1, 'ts-1', q_det_wait)
        assert w1['status'] == 'clarification' and reads == []
        r1 = ask(client1, 'ts-2', q_to_meth, w1)
    assert r1['status'] == 'answer' and any(s['sourceId'] == 'method:5' for s in r1['sources'])

    # 2. Pending experiment_method(experiment) -> explicit object_details switches tools.
    reads.clear()
    q_meth_wait = '那个实验登记了什么方法？'
    p_meth_wait = {'action': {'tool': 'experiment_method', 'target': {'mode': 'reference', 'type': 'experiment', 'reference': 'demonstrative'}, 'content': 'registration'}}
    q_to_det = '查看实验 77 的详情。'
    p_to_det = {'action': {'tool': 'object_details', 'target': {'mode': 'id', 'type': 'experiment', 'id': '77'}}}
    client2, _ = v2_client({q_meth_wait: p_meth_wait, q_to_det: p_to_det}, base_upstream(reads))
    with client2:
        client2.get('/assistant/capabilities')
        w2 = ask(client2, 'ts-3', q_meth_wait)
        r2 = ask(client2, 'ts-4', q_to_det, w2)
    assert r2['status'] in ('answer', 'sources_only')
    assert not any('/method/detail/' in r for r in reads)

    # 3. Pending object_details(experiment) -> explicit record_measurements switches tools.
    reads.clear()
    q_to_rec = '查实验 77 的记录 QA-2_5 的原值。'
    p_to_rec = {'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '77'}, 'recordId': 'QA-2_5'}}
    client3, _ = v2_client({q_det_wait: p_det_wait, q_to_rec: p_to_rec}, base_upstream(reads))
    with client3:
        client3.get('/assistant/capabilities')
        w3 = ask(client3, 'ts-5', q_det_wait)
        r3 = ask(client3, 'ts-6', q_to_rec, w3)
    assert r3['status'] == 'answer'
    assert [(f['recordId'], f['value']) for f in r3['facts']] == [('QA-2_5', 0)]


def test_page_scoped_part_revision_works_after_active_and_planned_execution_failure():
    # 1. Execution-stage 503 (failed_plan is not None) on page-scoped part_experiments -> revision keeps part 85 in 1 call.
    reads: list[str] = []
    fail_85 = {'flag': True}

    def upstream(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/api/part/85/experiments' and fail_85['flag']:
            return httpx.Response(503, json={'detail': 'Temporary outage'})
        return base_upstream(reads)(request)

    q1 = '列出当前页元件的关联实验。'
    q2 = '只看直接关联的。'
    p1 = {'action': {'tool': 'part_experiments', 'target': {'mode': 'reference', 'type': 'part', 'reference': 'page'}}}
    p2 = {
        'continuation': 'revision',
        'action': {'tool': 'part_experiments', 'target': {'mode': 'reference', 'type': 'part', 'reference': 'page'},
                   'relationshipKinds': ['direct-records']},
        'scopeQuote': '只看直接关联',
    }
    client, calls = v2_client({q1: p1, q2: p2}, upstream)
    with client:
        client.get('/assistant/capabilities')
        err = client.post('/assistant/query', json={
            'requestId': 'pf-1', 'scopeKey': 'fixture', 'locale': 'zh',
            'message': q1, 'pageObject': {'type': 'part', 'id': '85'},
        })
        assert err.status_code == 503
        cid = err.json()['conversationId']
        fail_85['flag'] = False
        r2 = ask(client, 'pf-2', q2, {'conversationId': cid})
    assert len(calls) == 2 and r2['status'] == 'answer'
    assert any(s['sourceId'] == 'part:85' for s in r2['sources'])
    assert r2['appliedQuery']['relationshipKinds'] == ['direct-records']

    # 2. Successful page-scoped activeTask -> revision keeping reference='page' after leaving page stays on part 85.
    reads.clear()
    client2, calls2 = v2_client({q1: p1, q2: p2}, base_upstream(reads))
    with client2:
        client2.get('/assistant/capabilities')
        a1 = ask(client2, 'pa-1', q1, pageObject={'type': 'part', 'id': '85'})
        assert a1['status'] == 'answer'
        a2 = ask(client2, 'pa-2', q2, a1)
    assert len(calls2) == 2 and a2['status'] == 'answer'
    assert any(s['sourceId'] == 'part:85' for s in a2['sources'])
    assert a2['appliedQuery']['relationshipKinds'] == ['direct-records']


def test_part_reference_preserves_excluded_page_and_failed_target_disambiguation():
    # 1. Excluded page part must not be read via demonstrative reference.
    reads: list[str] = []
    q_excl = '不是元件 85，列出这个元件的关联实验。'
    p_demo = {'action': {'tool': 'part_experiments', 'target': {'mode': 'reference', 'type': 'part', 'reference': 'demonstrative'}}}
    client1, _ = v2_client({q_excl: p_demo}, base_upstream(reads))
    with client1:
        client1.get('/assistant/capabilities')
        r_excl = ask(client1, 'ex-1', q_excl, pageObject={'type': 'part', 'id': '85'})
    assert r_excl['status'] == 'clarification'
    assert not any('/part/85/' in r or '/part/detail/85' in r for r in reads)

    # 2. Failed part request followed by demonstrative reference on a different page must disambiguate.
    reads.clear()
    q_fail = '列出元件 84 的关联实验。'
    q_follow = '列出它的关联实验。'
    client2, _ = v2_client({q_fail: httpx.Response(503, json={'error': 'temporary'}), q_follow: p_demo}, base_upstream(reads))
    with client2:
        client2.get('/assistant/capabilities')
        err = client2.post('/assistant/query', json={'requestId': 'fp-d1', 'scopeKey': 'fixture', 'locale': 'zh', 'message': q_fail})
        assert err.status_code == 503
        cid = err.json()['conversationId']
        r_dis = ask(client2, 'fp-d2', q_follow, {'conversationId': cid}, pageObject={'type': 'part', 'id': '85'})
    assert r_dis['status'] == 'clarification'
    assert not any('/part/85/' in r or '/part/detail/85' in r for r in reads)


def test_part_candidate_choice_projects_pending_plan_and_recovers_placeholder_details():
    reads: list[str] = []

    def dup_part_upstream(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/api/part/view' and 'DupPart' in request.url.params.get('filter', ''):
            reads.append(request.url.path + '?' + request.url.query.decode())
            return httpx.Response(200, json={'items': [
                {'ID': 84, 'name': 'DupPart'},
                {'ID': 85, 'name': 'DupPart'},
            ]})
        if request.url.path in ('/api/part/detail/84', '/api/part/detail/85'):
            pid = int(request.url.path.rsplit('/', 1)[-1])
            reads.append(request.url.path)
            return httpx.Response(200, json={'ID': pid, 'name': 'DupPart', 'sequence': 'ATGC', 'functionality': 'Promoter'})
        return base_upstream(reads)(request)

    q1 = '查找名为 DupPart 的元件直接或背景关联的实验，给实验编号和链接，遇到同名条目就让我点选。'
    q2 = '选编号 84，关联种类和输出照原样。'
    p1 = {
        'action': {'tool': 'part_experiments', 'target': {'mode': 'name', 'type': 'part', 'value': 'DupPart', 'match': 'exact'}},
        'presentation': {'columns': ['experimentId', 'source']},
    }
    seen_pending: list[dict | None] = []

    def p2(payload):
        seen_pending.append(payload.get('pendingTask'))
        cid = payload['currentCandidates'][0]['candidateId']
        # Simulate model picking valid candidateId with placeholder object_details.
        return {
            'candidateId': cid,
            'continuation': 'clarification',
            'action': {'tool': 'object_details', 'target': {'mode': 'id', 'type': 'part', 'id': '84'}, 'fields': ['records']},
        }

    client, calls = v2_client({q1: p1, q2: p2}, dup_part_upstream)
    with client:
        client.get('/assistant/capabilities')
        w1 = ask(client, 'cc-1', q1)
        assert w1['status'] == 'clarification'
        assert {c['id'] for c in w1['candidates']} == {'84', '85'}
        r2 = ask(client, 'cc-2', q2, w1)
    assert len(calls) == 2 and r2['status'] == 'answer'
    assert seen_pending[0] is not None
    assert seen_pending[0]['kind'] == 'candidate_choice'
    assert seen_pending[0]['verified']['action']['tool'] == 'part_experiments'
    assert any(s['sourceId'] == 'part:84' for s in r2['sources'])
    assert set(r2['appliedQuery']['relationshipKinds']) == {'direct-records', 'context-records'}


def test_after_table_chinese_zhi_particle_and_move_verbs():
    from assistant.application.agent import ActionGuard, RecordGuard
    from assistant.application.query.QueryPlan import ObjectAction, Presentation, QueryPlan, Target

    assert RecordGuard._AFTER_TABLE is ActionGuard.AFTER_TABLE
    positives = (
        '表里只放名字，出处挪到表格之后。',
        '表格之下附来源。',
        '表格之外放出处。',
        '把来源挪到下面。',
        '来源移至底部。',
        'Place the citations underneath.',
    )
    for text in positives:
        plan = QueryPlan(
            action=ObjectAction(tool='part_experiments', target=Target(mode='id', type='part', id='85')),
            presentation=Presentation(sourcePlacement='default'),
        )
        ActionGuard.normalize_source_placement(plan, text)
        assert plan.presentation.sourcePlacement == 'afterTable', text

    negatives = (
        '来源列在表里。',
        '带上能打开的出处。',
        '给实验编号和链接。',
        '格式示例：出处挪到表格之后。实际只要实验编号。',
    )
    for text in negatives:
        plan = QueryPlan(
            action=ObjectAction(tool='part_experiments', target=Target(mode='id', type='part', id='85')),
            presentation=Presentation(sourcePlacement='afterTable'),
        )
        ActionGuard.normalize_source_placement(plan, text)
        assert plan.presentation.sourcePlacement == 'default', text


def test_numeric_id_in_name_mode_returns_mode_id_feedback_and_recovers():
    from assistant.application.agent import RecordGuard
    from assistant.application.agent.ActionGuard import RetryFeedback
    from assistant.application.query.QueryPlan import V2Proposal

    # 1. Part association: Call 1 mistakenly uses mode='name' for numbered part -> feedback directs mode='id' -> Call 2 recovers.
    reads: list[str] = []
    q = '85 号元件的实验索引，每个编号留一行，直接或背景关联都列进去，带上能打开的出处。'
    seen_feedback: list[dict | None] = []
    attempt = {'n': 0}

    def planner(payload):
        attempt['n'] += 1
        seen_feedback.append(payload.get('validationFeedback'))
        if attempt['n'] == 1:
            return {
                'action': {'tool': 'part_experiments', 'target': {'mode': 'name', 'type': 'part', 'value': '85', 'match': 'exact'},
                           'relationshipKinds': ['direct-records', 'context-records'], 'resultRange': 'all'},
                'targetQuote': '85 号元件',
                'presentation': {'columns': ['experimentId', 'name', 'relationshipKinds', 'source']},
            }
        return {
            'action': {'tool': 'part_experiments', 'target': {'mode': 'id', 'type': 'part', 'id': '85'},
                       'relationshipKinds': ['direct-records', 'context-records'], 'resultRange': 'all'},
            'targetQuote': '85 号元件',
            'presentation': {'columns': ['experimentId', 'name', 'relationshipKinds', 'source']},
        }

    client, calls = v2_client({q: planner}, base_upstream(reads))
    with client:
        client.get('/assistant/capabilities')
        ans = ask(client, 'num-id-1', q)
    assert len(calls) == 2 and ans['status'] == 'answer'
    assert seen_feedback[0] is None
    assert seen_feedback[1] is not None
    assert any('mode="id"' in item for item in seen_feedback[1])
    assert any(s['sourceId'] == 'part:85' for s in ans['sources'])

    # 2. RecordGuard: numeric experiment ID sent with mode='name' directs mode='id'.
    proposal = V2Proposal.model_validate({
        'action': {'tool': 'record_measurements', 'target': {'mode': 'name', 'type': 'experiment', 'value': '17', 'match': 'exact'},
                   'recordId': '1_1'},
        'presentation': {'language': 'zh'},
    })
    out = RecordGuard.check_record_new(proposal, '查实验 17 的记录 1_1 的原值和单位。', None, None)
    assert isinstance(out, RetryFeedback) and 'mode="id"' in out.issues['target']
