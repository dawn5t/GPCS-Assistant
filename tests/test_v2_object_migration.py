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
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not any(node.module == f or node.module.startswith(f + '.') for f in forbidden), (name, node.module)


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
