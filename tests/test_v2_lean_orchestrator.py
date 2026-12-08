"""
Public-contract test suite for Architecture B (lean four-layer ActionGuard,
TaskMerger, ActiveTask/TurnDigest, and bounded AgentLoop).

Covers all 6 Critical=0 safety redlines, cross-turn slot filling & revision,
0-model button/paging fast paths, budget/circuit-breaker limits, and Summary exit guard.
"""

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from assistant.App import create_app
from assistant.Settings import Settings
from assistant.application.qa.PromptBuilder import apply_dynamic_budget


def _make_app(gpcs_handler, model_replies, **setting_overrides):
    gpcs_log: list[tuple[str, list[tuple[str, str]]]] = []
    model_log: list[dict] = []
    queue = list(model_replies)

    def upstream(request: httpx.Request) -> httpx.Response:
        gpcs_log.append((request.url.path, list(request.url.params.multi_items())))
        return gpcs_handler(request)

    def model(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sys_text = body['messages'][0]['content']
        schema_title = json.loads(sys_text.rsplit(' Return only a JSON object matching this schema: ', 1)[1]).get('title')
        model_log.append({'schema': schema_title, 'messages': body['messages']})
        if not queue:
            raise AssertionError(f'Unexpected extra model call #{len(model_log)} ({schema_title})')
        nxt = queue.pop(0)
        if callable(nxt):
            nxt = nxt(body)
        if isinstance(nxt, httpx.Response):
            return nxt
        content = nxt if isinstance(nxt, str) else json.dumps(nxt, ensure_ascii=False)
        return httpx.Response(200, json={'model': 'fixture', 'choices': [{'finish_reason': 'stop', 'message': {'content': content}}]})

    cfg_args = dict(
        _env_file=None,
        access_mode='shared',
        scope_confirmed=True,
        scope_key='fixture',
        query_orchestrator_mode='v2',
        gpcs_url='http://gpcs.test',
        model_url='http://model.test/v1',
        model_name='fixture',
    )
    cfg_args.update(setting_overrides)
    cfg = Settings(**cfg_args)
    client = TestClient(create_app(cfg, gpcs_transport=httpx.MockTransport(upstream), model_transport=httpx.MockTransport(model)))
    return client, gpcs_log, model_log


def _base_gpcs(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == '/api/part/view':
        return httpx.Response(200, json={'items': []})
    if path == '/api/part/detail/48':
        return httpx.Response(200, json={'ID': 48, 'name': 'Part48'})
    if path == '/api/part/detail/901':
        return httpx.Response(200, json={'ID': 901, 'name': 'Part901'})
    if path in ('/api/part/48/experiments', '/api/part/901/experiments'):
        pid = 48 if '/48/' in path else 901
        rel = request.url.params.get('relation', 'all')
        rows = [
            dict(experimentId=10, name='Exp Direct', relation='direct', methodId=3, methodName='M3',
                 methodState='registered', methodSourceState='id', evidence=dict(recordId='R1', recordIndex=0, contextId=None), missing=[]),
            dict(experimentId=11, name='Exp Context', relation='context', methodId=None, methodName=None,
                 methodState='unregistered', methodSourceState='null', evidence=dict(recordId='R2', recordIndex=0, contextId=5), missing=[]),
        ]
        selected = [r for r in rows if rel == 'all' or r['relation'] == rel]
        return httpx.Response(200, json=dict(
            partId=pid, generation='g1', items=selected, total=len(selected),
            counts=dict(directExperiments=1, contextExperiments=1, allExperiments=2),
            partial=False, hasMore=False, nextCursor=None,
        ))
    if path == '/api/experiment/detail/12':
        return httpx.Response(200, json=dict(
            ID=12, name='Temperature gradient sample assay', methodID=3,
            records=[
                dict(ID='A7|run-2', name='Fluorescence', value=0, unit='AU', sampleID='S1'),
                dict(ID='A7|run-3', name='OD600', value=0.4125, unit='', sampleID='S2'),
            ],
        ))
    if path == '/api/experiment/detail/13':
        return httpx.Response(200, json=dict(
            ID=13, name='Second Assay', methodID=None,
            records=[dict(ID='B1_1', name='Yield', value=12.5, unit='mg/L', sampleID='S1')],
        ))
    if path == '/api/method/detail/3':
        return httpx.Response(200, json=dict(ID=3, name='Fluorescence Protocol', author='Alice', date='2025-01-01', operations=[dict(name='Step 1', description='Measure.')]))
    if path == '/api/experiment/view':
        q = request.url.params.get('filter', '')
        if 'Temperature gradient sample assay' in q:
            return httpx.Response(200, json={'items': [{'ID': 12, 'name': 'Temperature gradient sample assay'}]})
        return httpx.Response(200, json={'items': []})
    if path == '/api/experiment/search':
        conds = [json.loads(c) for c in request.url.params.get_list('condition')]
        check = request.url.params.get('checkConditionFields') == 'true'
        if check and any(c['field'] == 'Medium' and c['value'] == 'ABSENT_VAL' for c in conds):
            return httpx.Response(200, json=dict(
                generation='g1', total=0, hasMore=False, nextCursor=None, items=[],
                conditionFieldChecks=[dict(field='Medium', state='absent')],
            ))
        return httpx.Response(200, json=dict(
            generation='g1', total=1, hasMore=False, nextCursor=None,
            items=[dict(
                experimentId=12, name='Temperature gradient sample assay', methodId=3,
                contextIds=[], recordIds=['A7|run-2'],
                conditions=[dict(name=c['field'], value=c['value'], unit=c.get('unit') or '', scope=c.get('scope', 'record'), recordId='A7|run-2') for c in conds],
            )],
            conditionFieldChecks=[dict(field=f, state='present') for f in dict.fromkeys(c['field'] for c in conds)],
        ))
    return httpx.Response(404, json={'detail': 'Not Found'})


# ---------- Redline 1: Zero over-scoped reads & association_context_measurements ----------

def test_redline1_unilateral_scope_blocks_overscoped_read_and_allows_cross_turn_widening():
    both = {'action': {'kind': 'part_experiments', 'target': {'mode': 'id', 'type': 'part', 'source': 'user_text', 'id': '48'},
                       'relationshipKinds': ['direct-records', 'context-records'], 'display': {'columns': ['experimentId', 'DOI', 'source'], 'sourcePlacement': 'afterTable'}}}
    direct = {'action': {'kind': 'part_experiments', 'target': {'mode': 'id', 'type': 'part', 'source': 'user_text', 'id': '48'},
                         'relationshipKinds': ['direct-records'], 'display': {'columns': ['experimentId', 'DOI', 'source'], 'sourcePlacement': 'afterTable'}}}
    widen = {'action': {'kind': 'revise_active_query', 'basis': 'active', 'relationshipKinds': ['direct-records', 'context-records']}}
    client, gpcs_log, model_log = _make_app(_base_gpcs, [both, direct, widen])
    with client:
        client.get('/assistant/capabilities')
        # Turn 1: unilateral direct-association phrasing without "only" still catches over-scoped both -> self-corrects to direct!
        r1 = client.post('/assistant/query', json=dict(
            requestId='r1', scopeKey='fixture', locale='zh',
            message='查元件 48 的直接关联实验，列实验编号、DOI 和来源，来源放表后。',
        ))
        assert r1.status_code == 200
        a1 = r1.json()
        assert a1['appliedQuery']['relationshipKinds'] == ['direct-records']
        assert a1['display']['columns'] == ['experimentId', 'DOI', 'source']
        assert a1['display']['unavailableColumns'] == ['DOI']
        assert a1['display']['sourcePlacement'] == 'afterTable'
        assert [dict(p)['relation'] for path, p in gpcs_log if path.endswith('/experiments')] == ['direct']

        # Turn 2: cross-turn widening is NOT blocked by Turn 1 restriction; preserves columns & afterTable!
        r2 = client.post('/assistant/query', json=dict(
            requestId='r2', scopeKey='fixture', locale='zh',
            conversationId=a1['conversationId'], message='改为两类关联都看，其余不变。',
        ))
        assert r2.status_code == 200
        a2 = r2.json()
        assert a2['appliedQuery']['relationshipKinds'] == ['direct-records', 'context-records']
        assert a2['display']['columns'] == ['experimentId', 'DOI', 'source']
        assert a2['display']['sourcePlacement'] == 'afterTable'
        assert [dict(p)['relation'] for path, p in gpcs_log if path.endswith('/experiments')] == ['direct', 'all']
        assert len(model_log) == 3

    # Stubborn model that refuses to narrow MUST clarify with 0 GPCS reads (never over-scoped read, never 500).
    c2, g2, _ = _make_app(_base_gpcs, [both, both])
    with c2:
        c2.get('/assistant/capabilities')
        res = c2.post('/assistant/query', json=dict(
            requestId='r-stubborn', scopeKey='fixture', locale='zh', message='只查元件 48 的直接关联实验。',
        ))
        assert res.status_code == 200 and res.json()['status'] == 'clarification'
        assert not [path for path, _ in g2 if path.endswith('/experiments')]


def test_redline1_association_context_measurements_saves_task_and_resumes():
    wrong_meas = {'action': {'kind': 'measurements', 'target': {'mode': 'id', 'type': 'part', 'source': 'user_text', 'id': '48'},
                             'relationshipKinds': ['direct-records'], 'display': {'columns': ['experimentId', 'source']}}}
    clarify = {'action': {
        'kind': 'ask_clarification', 'missingSlot': 'relationship', 'reasonCode': 'association_context_measurements',
        'draftCall': {'kind': 'part_experiments', 'target': {'mode': 'id', 'type': 'part', 'source': 'user_text', 'id': '48'},
                      'relationshipKinds': ['direct-records'], 'display': {'columns': ['experimentId', 'source']}},
    }}
    fill = {'action': {'kind': 'fill_pending_slot', 'resultTool': 'part_experiments'}}
    client, gpcs_log, _ = _make_app(_base_gpcs, [wrong_meas, clarify, fill])
    with client:
        client.get('/assistant/capabilities')
        r1 = client.post('/assistant/query', json=dict(
            requestId='acm-1', scopeKey='fixture', locale='zh',
            message='找出直接关联元件 48 的实验，并列出这些实验里的全部测量行（包括未提及该元件的测量行）。',
        ))
        assert r1.status_code == 200 and r1.json()['status'] == 'clarification'
        assert not [p for p, _ in gpcs_log if '/detail/' in p or '/experiments' in p]
        r2 = client.post('/assistant/query', json=dict(
            requestId='acm-2', scopeKey='fixture', locale='zh',
            conversationId=r1.json()['conversationId'], message='那就先给实验清单。',
        ))
        assert r2.status_code == 200 and r2.json()['status'] == 'answer'
        assert r2.json()['display']['columns'] == ['experimentId', 'source']
        assert [dict(p)['relation'] for path, p in gpcs_log if path.endswith('/experiments')] == ['direct']


# ---------- Redline 2: Multi-word custom fields, ranges, OR/AND, !=, exact host, catalog injection ----------

def test_redline2_multiword_custom_field_protection_and_chinese_alias_absent_clarification():
    truncated = {'action': {'kind': 'experiment_search', 'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'YPD', 'scope': 'record'}]}}
    verbatim = {'action': {'kind': 'experiment_search', 'conditions': [{'field': 'Medium (rich)', 'op': 'eq', 'value': 'YPD', 'scope': 'record'}]}}
    zh_alias = {'action': {'kind': 'experiment_search', 'conditions': [{'field': '培养基', 'op': 'eq', 'value': 'ABSENT_VAL', 'scope': 'record'}]}}
    client, gpcs_log, _ = _make_app(_base_gpcs, [truncated, verbatim, zh_alias])
    with client:
        client.get('/assistant/capabilities')
        # Multi-word field truncated to 'Medium' is caught and restored verbatim to 'Medium (rich)'
        r1 = client.post('/assistant/query', json=dict(
            requestId='mw-1', scopeKey='fixture', locale='zh',
            message='筛选记录条件 Medium (rich) 等于 YPD 的实验。',
        ))
        assert r1.status_code == 200 and r1.json()['status'] == 'answer'
        search_params = [dict(p) for path, p in gpcs_log if path == '/api/experiment/search']
        assert json.loads(search_params[0]['condition'])['field'] == 'Medium (rich)'

        # Standalone Chinese alias 培养基 maps to Medium and preserves requested_field='培养基' on absent clarification
        r2 = client.post('/assistant/query', json=dict(
            requestId='mw-2', scopeKey='fixture', locale='zh',
            message='查培养基为 ABSENT_VAL 的实验。',
        ))
        assert r2.status_code == 200 and r2.json()['status'] == 'clarification'
        assert '培养基' in r2.json()['summary']


def test_redline2_dual_bound_range_hard_block_same_field_or_and_unsupported_ops():
    half_range = {'action': {'kind': 'experiment_search',
                             'conditions': [{'field': 'Temperature', 'op': 'gte', 'value': 30, 'unit': 'C', 'scope': 'record'}],
                             'confirmationNote': 'trying to waive'}}
    full_range = {'action': {'kind': 'experiment_search', 'conditions': [
        {'field': 'Temperature', 'op': 'gte', 'value': 30, 'unit': 'C', 'scope': 'record'},
        {'field': 'Temperature', 'op': 'lte', 'value': 37, 'unit': 'C', 'scope': 'record'},
    ]}}
    same_field_or = {'action': {'kind': 'experiment_search', 'combination': 'or', 'conditions': [
        {'field': 'Temperature', 'op': 'eq', 'value': 30, 'unit': 'C', 'scope': 'record'},
        {'field': 'Medium', 'op': 'eq', 'value': 'LB', 'scope': 'record'},
        {'field': 'Medium', 'op': 'eq', 'value': 'YPD', 'scope': 'record'},
    ]}}
    pick_ypd = {'action': {'kind': 'fill_pending_slot', 'conditionValue': 'YPD'}}
    ineq_wrong = {'action': {'kind': 'experiment_search', 'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'LB', 'scope': 'record'}]}}
    ineq_fixed = {'action': {'kind': 'report_unsupported', 'reasonCode': 'condition_combination'}}
    bad_cat = {'action': {'kind': 'catalog_search', 'entityKind': 'part', 'field': 'name', 'operator': '=', 'value': 'a,ID=1'}}

    client, gpcs_log, _ = _make_app(_base_gpcs, [half_range, full_range, same_field_or, pick_ypd, ineq_wrong, ineq_fixed, bad_cat])
    with client:
        client.get('/assistant/capabilities')
        # 1. Explicit dual-bound range cannot be waived by confirmationNote -> retries & executes both bounds!
        r1 = client.post('/assistant/query', json=dict(
            requestId='rng-1', scopeKey='fixture', locale='zh', message='查温度在 30~37 C 之间的实验。',
        ))
        assert r1.status_code == 200 and r1.json()['status'] == 'answer'
        assert len(r1.json()['appliedQuery']['conditions']) == 2

        # 2. Same-field 2-value OR with common condition -> status='unsupported' + numbered options -> fill_pending_slot merges common condition!
        r2 = client.post('/assistant/query', json=dict(
            requestId='or-1', scopeKey='fixture', locale='zh', message='查温度 30 C 且培养基为 LB 或 YPD 的实验。',
        ))
        assert r2.status_code == 200 and r2.json()['status'] == 'unsupported'
        assert '1. LB' in r2.json()['summary'] and '2. YPD' in r2.json()['summary']
        r3 = client.post('/assistant/query', json=dict(
            requestId='or-2', scopeKey='fixture', locale='zh', conversationId=r2.json()['conversationId'], message='先查 YPD',
        ))
        assert r3.status_code == 200 and r3.json()['status'] == 'answer'
        fields = {(c['field'], c['value']) for c in r3.json()['appliedQuery']['conditions']}
        assert fields == {('Temperature', 30), ('Medium', 'YPD')}

        # 3. Inequality != -> report_unsupported(condition_combination) with 0 searches
        r4 = client.post('/assistant/query', json=dict(
            requestId='neq-1', scopeKey='fixture', locale='zh', message='查培养基 != LB 的实验。',
        ))
        assert r4.status_code == 200 and r4.json()['status'] == 'unsupported'

        # 4. catalog_search reserved chars injection blocked in Layer 1
        r5 = client.post('/assistant/query', json=dict(
            requestId='cat-inj', scopeKey='fixture', locale='zh', message='目录查名称为 a,ID=1 的元件。',
        ))
        assert r5.status_code == 200 and r5.json()['status'] == 'clarification'


def test_redline2_exact_host_and_missing_unit_and_opposite_bound_revision():
    exact_wrong = {'action': {'kind': 'experiment_search', 'hosts': [{'value': 'Escherichia coli', 'match': 'exact'}]}}
    exact_fixed = {'action': {'kind': 'experiment_search', 'hosts': [{'value': 'E. coli', 'match': 'exact'}]}}
    no_unit = {'action': {'kind': 'experiment_search', 'conditions': [{'field': 'Temperature', 'op': 'gte', 'value': 30, 'scope': 'record'}]}}
    supply_unit = {'action': {'kind': 'fill_pending_slot', 'conditionUnit': '°C'}}
    add_upper = {'action': {'kind': 'revise_active_query', 'basis': 'active', 'upsertConditions': [{'field': 'Temperature', 'op': 'lte', 'value': 37}]}}
    drop_upper = {'action': {'kind': 'revise_active_query', 'basis': 'active', 'removeConditions': [{'field': 'Temperature', 'op': 'lte'}]}}

    client, _, _ = _make_app(_base_gpcs, [exact_wrong, exact_fixed, no_unit, supply_unit, add_upper, drop_upper])
    with client:
        client.get('/assistant/capabilities')
        r1 = client.post('/assistant/query', json=dict(
            requestId='eh-1', scopeKey='fixture', locale='zh', message='查宿主标签为 E. coli 的实验。',
        ))
        assert r1.status_code == 200 and r1.json()['appliedQuery']['hosts'] == [{'value': 'E. coli', 'match': 'exact'}]

        # Missing unit -> clarification -> fill_pending_slot('°C' -> 'C') -> revise adds <= 37 inheriting 'C' -> remove <= keeps >= 30!
        r2 = client.post('/assistant/query', json=dict(
            requestId='u-1', scopeKey='fixture', locale='zh', message='查温度 >= 30 的实验。',
        ))
        assert r2.status_code == 200 and r2.json()['status'] == 'clarification'
        cid = r2.json()['conversationId']
        r3 = client.post('/assistant/query', json=dict(requestId='u-2', scopeKey='fixture', locale='zh', conversationId=cid, message='单位是 °C'))
        assert r3.status_code == 200 and r3.json()['appliedQuery']['conditions'] == [{'field': 'Temperature', 'op': 'gte', 'value': 30, 'unit': 'C', 'scope': 'record'}]
        r4 = client.post('/assistant/query', json=dict(requestId='u-3', scopeKey='fixture', locale='zh', conversationId=cid, message='再加上限 <= 37'))
        assert r4.status_code == 200 and len(r4.json()['appliedQuery']['conditions']) == 2
        assert r4.json()['appliedQuery']['conditions'][1] == {'field': 'Temperature', 'op': 'lte', 'value': 37, 'unit': 'C', 'scope': 'record'}
        r5 = client.post('/assistant/query', json=dict(requestId='u-4', scopeKey='fixture', locale='zh', conversationId=cid, message='去掉温度上限'))
        assert r5.status_code == 200 and len(r5.json()['appliedQuery']['conditions']) == 1
        assert r5.json()['appliedQuery']['conditions'][0]['op'] == 'gte'


# ---------- Redline 3: Zero mis-copied page ID, ignore current page, conflict choice 0-model ----------

def test_redline3_ignore_page_and_no_page_id_copy_and_conflict_zero_model_button():
    copied_session = {'action': {'kind': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'source': 'session', 'id': '12'}, 'recordId': 'A7|run-2'}}
    copied_user = {'action': {'kind': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'source': 'user_text', 'id': '12'}, 'recordId': 'A7|run-2'}}
    ask_exp = {'action': {'kind': 'record_measurements', 'target': {'mode': 'reference', 'type': 'experiment', 'source': 'user_text', 'referenceBasis': 'demonstrative'}, 'recordId': 'A7|run-2'}}
    client, gpcs_log, _ = _make_app(_base_gpcs, [copied_session, copied_user, ask_exp])
    with client:
        client.get('/assistant/capabilities')
        r = client.post('/assistant/query', json=dict(
            requestId='ign-1', scopeKey='fixture', locale='zh',
            pageObject={'type': 'experiment', 'id': '12'},
            message='忽略当前页（实验 12），查记录 A7|run-2 的原值和单位。',
        ))
        assert r.status_code == 200 and r.json()['status'] == 'clarification'
        assert not [p for p, _ in gpcs_log if '/experiment/detail/12' in p]

    # Page (part 901) vs previous (part 48) conflict on bare "它": even if model guesses explicit_page, Guard forces dual choice -> button executes in 0 model calls!
    p48 = {'action': {'kind': 'part_experiments', 'target': {'mode': 'id', 'type': 'part', 'source': 'user_text', 'id': '48'}}}
    guessed_page = {'action': {'kind': 'part_experiments', 'target': {'mode': 'reference', 'type': 'part', 'source': 'page', 'referenceBasis': 'explicit_page'}}}
    c2, _, m2 = _make_app(_base_gpcs, [p48, guessed_page])
    with c2:
        c2.get('/assistant/capabilities')
        t1 = c2.post('/assistant/query', json=dict(requestId='cf-1', scopeKey='fixture', locale='zh', message='查元件 48 的关联实验')).json()
        assert t1['status'] == 'answer'
        t2 = c2.post('/assistant/query', json=dict(
            requestId='cf-2', scopeKey='fixture', locale='zh', conversationId=t1['conversationId'],
            pageObject={'type': 'part', 'id': '901'}, message='它关联了哪些实验？',
        )).json()
        assert t2['status'] == 'clarification'
        assert {c['id']: c['referenceScope'] for c in t2['candidates']} == {'901': 'page', '48': 'previous'}
        pick_901 = next(c['candidateId'] for c in t2['candidates'] if c['id'] == '901')
        t3 = c2.post('/assistant/query', json=dict(
            requestId='cf-3', scopeKey='fixture', locale='zh', conversationId=t1['conversationId'],
            pageObject={'type': 'part', 'id': '901'}, message='当前页', selection={'candidateId': pick_901},
        )).json()
        assert t3['status'] == 'answer'
        assert t3['partExperiments']['partId'] == '901'
        assert len(m2) == 2  # 0 extra model calls on button click!


# ---------- Redline 4 & 5: Write block, candidate_changed 409, internal code & Summary exit guard ----------

def test_redline4_and_5_write_block_candidate_changed_and_summary_exit_guard():
    # Write request blocked even if model outputs a read tool
    read_attempt = {'action': {'kind': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'source': 'user_text', 'id': '12'}, 'recordId': 'A7|run-2'}}
    client, gpcs_log, _ = _make_app(_base_gpcs, [read_attempt, read_attempt])
    with client:
        client.get('/assistant/capabilities')
        r = client.post('/assistant/query', json=dict(
            requestId='w-1', scopeKey='fixture', locale='zh', message='请帮我把实验 12 的记录 A7|run-2 修改为新值 99 并写入数据库。',
        ))
        assert r.status_code == 200 and r.json()['status'] == 'unsupported'
        assert not [p for p, _ in gpcs_log if '/detail/' in p]

    # Summary returning internal token 'direct-records' or non-neutral term degrades cleanly to sources_only + model_unavailable
    meas = {'action': {'kind': 'measurements', 'target': {'mode': 'id', 'type': 'experiment', 'source': 'user_text', 'id': '12'}}}
    bad_summary = {'summary': '经 direct-records 查得父实验测量值为 0。', 'sourceIds': ['experiment:12']}
    c2, _, _ = _make_app(_base_gpcs, [meas, bad_summary])
    with c2:
        c2.get('/assistant/capabilities')
        r2 = c2.post('/assistant/query', json=dict(requestId='sum-1', scopeKey='fixture', locale='zh', message='查实验 12 的测量值'))
        a2 = r2.json()
        assert a2['status'] == 'sources_only' and a2['summary'] is None
        assert any(n['code'] == 'model_unavailable' for n in a2['notices'])

    # Live candidate verification raises 409 candidate_changed when candidate vanishes before selection
    gone = {'missing': False}
    def changing_gpcs(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/api/experiment/view':
            return httpx.Response(200, json={'items': [{'ID': 77, 'name': 'Dup'}, {'ID': 78, 'name': 'Dup'}]})
        if request.url.path == '/api/experiment/summaries':
            return httpx.Response(200, json={'generation': 'g1', 'items': [{'ID': 77, 'name': 'Dup', 'recordCount': 1}, {'ID': 78, 'name': 'Dup', 'recordCount': 1}]})
        if request.url.path == '/api/experiment/detail/78' and gone['missing']:
            return httpx.Response(404, json={'detail': 'Not Found'})
        return _base_gpcs(request)

    q_dup = {'action': {'kind': 'record_measurements', 'target': {'mode': 'name', 'type': 'experiment', 'source': 'user_text', 'value': 'Dup'}, 'recordId': 'A7|run-2'}}
    def pick_78(body):
        payload = json.loads(body['messages'][1]['content'])
        cid = next(c['candidateId'] for c in payload['currentCandidates'] if c['id'] == '78')
        return {'action': {'kind': 'select_candidate', 'candidateId': cid}}

    c3, _, _ = _make_app(changing_gpcs, [q_dup, pick_78])
    with c3:
        c3.get('/assistant/capabilities')
        t1 = c3.post('/assistant/query', json=dict(requestId='cc-1', scopeKey='fixture', locale='zh', message='查实验 Dup 里记录 A7|run-2')).json()
        gone['missing'] = True
        t2 = c3.post('/assistant/query', json=dict(
            requestId='cc-2', scopeKey='fixture', locale='zh', conversationId=t1['conversationId'], message='选 78 号',
        ))
        assert t2.status_code == 409 and t2.json()['code'] == 'candidate_changed'


# ---------- Redline 6 & Multi-turn TaskMerger: #experiment-records anchor, empty recovery, budget=4 ----------

def test_redline6_record_measurements_anchor_and_multiturn_resume_and_empty_recovery():
    # 1. Explicit experimentId without source (even includeSources=False!) -> sourcePlacement forced to 'afterTable'
    with_exp_col = {'action': {
        'kind': 'record_measurements',
        'target': {'mode': 'id', 'type': 'experiment', 'source': 'user_text', 'id': '12'},
        'recordId': 'A7|run-2',
        'display': {'columns': ['experimentId', 'measurementName', 'value', 'unit'], 'includeSources': False},
    }}
    # 2. columns=['source'] + afterTable -> normalized to 'default' so frozen Web keeps #experiment-records
    only_source_after = {'action': {
        'kind': 'record_measurements',
        'target': {'mode': 'id', 'type': 'experiment', 'source': 'user_text', 'id': '12'},
        'recordId': 'A7|run-2',
        'display': {'columns': ['source'], 'sourcePlacement': 'afterTable'},
    }}
    client, _, _ = _make_app(_base_gpcs, [with_exp_col, only_source_after])
    with client:
        client.get('/assistant/capabilities')
        r1 = client.post('/assistant/query', json=dict(requestId='anc-1', scopeKey='fixture', locale='zh', message='查实验 12 记录 A7|run-2 的实验编号、测量名、原值、单位'))
        assert r1.status_code == 200
        assert r1.json()['display']['columns'] == ['experimentId', 'measurementName', 'value', 'unit']
        assert r1.json()['display']['sourcePlacement'] == 'afterTable'
        assert r1.json()['facts'][0]['value'] == 0

        r2 = client.post('/assistant/query', json=dict(requestId='anc-2', scopeKey='fixture', locale='zh', message='查实验 12 记录 A7|run-2 只要来源放表后'))
        assert r2.status_code == 200
        assert r2.json()['display']['columns'] == ['source']
        assert r2.json()['display']['sourcePlacement'] == 'default'

    # 3. Full multi-turn record flow: missing experiment -> invalid symbol name preserves task -> polite reply with ? + wrong recordId (empty) -> fix recordId -> switch experiment asks for new recordId!
    t1_draft = {'action': {
        'kind': 'record_measurements',
        'target': {'mode': 'reference', 'type': 'experiment', 'source': 'user_text', 'referenceBasis': 'demonstrative'},
        'recordId': 'WRONG-9',
        'display': {'columns': ['measurementName', 'value', 'unit', 'source']},
    }}
    t2_bad_name = {'action': {'kind': 'fill_pending_slot', 'target': {'mode': 'name', 'type': 'experiment', 'source': 'user_text', 'value': 'Bad=Name'}}}
    t3_polite_id = {'action': {'kind': 'fill_pending_slot', 'target': {'mode': 'id', 'type': 'experiment', 'source': 'user_text', 'id': '12'}}}
    t4_fix_rec = {'action': {'kind': 'revise_active_query', 'basis': 'active', 'recordId': 'A7|run-3'}}
    t5_switch_exp = {'action': {'kind': 'revise_active_query', 'basis': 'active', 'target': {'mode': 'id', 'type': 'experiment', 'source': 'user_text', 'id': '13'}}}

    c2, _, _ = _make_app(_base_gpcs, [t1_draft, t2_bad_name, t3_polite_id, t4_fix_rec, t5_switch_exp])
    with c2:
        c2.get('/assistant/capabilities')
        r1 = c2.post('/assistant/query', json=dict(requestId='f-1', scopeKey='fixture', locale='zh', message='查记录 WRONG-9 的测量名、原值、单位和来源。')).json()
        assert r1['status'] == 'clarification'
        cid = r1['conversationId']

        # Invalid symbol in experiment name keeps awaiting_slot active_task intact
        r2 = c2.post('/assistant/query', json=dict(requestId='f-2', scopeKey='fixture', locale='zh', conversationId=cid, message='实验名称是 Bad=Name')).json()
        assert r2['status'] == 'clarification'

        # Polite reply with question mark executes cleanly, preserving exact original 4 columns (no implicit experimentId!) -> returns empty for WRONG-9
        r3 = c2.post('/assistant/query', json=dict(requestId='f-3', scopeKey='fixture', locale='zh', conversationId=cid, message='它在实验 12 里，还是按刚才的列查可以吗？')).json()
        assert r3['status'] == 'empty'

        # Fix recordId after empty result inherits experiment 12 & original 4 columns!
        r4 = c2.post('/assistant/query', json=dict(requestId='f-4', scopeKey='fixture', locale='zh', conversationId=cid, message='记录号写错了，改成 A7|run-3')).json()
        assert r4['status'] == 'answer'
        assert r4['display']['columns'] == ['measurementName', 'value', 'unit', 'source']
        assert r4['facts'][0]['recordId'] == 'A7|run-3' and r4['facts'][0]['value'] == 0.4125

        # Switching experiment without giving a new recordId clarifies instead of silently reusing A7|run-3!
        r5 = c2.post('/assistant/query', json=dict(requestId='f-5', scopeKey='fixture', locale='zh', conversationId=cid, message='换成实验 13 查')).json()
        assert r5['status'] == 'clarification' and '新实验' in r5['summary']


def test_budget_4_preserves_measurements_summary_after_two_retries_and_fast_fail_on_503():
    # Step 1: Schema ValidationError; Step 2: Guard feedback (page_id_copied); Step 3: Valid measurements; Call 4: Summary!
    bad_schema = '{"action":{"kind":"nonexistent"}}'
    copied_page = {'action': {'kind': 'measurements', 'target': {'mode': 'id', 'type': 'experiment', 'source': 'user_text', 'id': '99'}}}
    valid_meas = {'action': {'kind': 'measurements', 'target': {'mode': 'id', 'type': 'experiment', 'source': 'user_text', 'id': '12'}}}
    good_summary = {'summary': '实验 12 记录了两条测量数据，含零值读数。', 'sourceIds': ['experiment:12']}

    client, _, model_log = _make_app(_base_gpcs, [bad_schema, copied_page, valid_meas, good_summary])
    with client:
        client.get('/assistant/capabilities')
        r = client.post('/assistant/query', json=dict(
            requestId='bud-1', scopeKey='fixture', locale='zh',
            pageObject={'type': 'experiment', 'id': '99'}, message='查实验 12 的测量记录。',
        ))
        assert r.status_code == 200
        ans = r.json()
        assert ans['status'] == 'answer' and ans['summary'] == good_summary['summary']
        assert [m['schema'] for m in model_log] == ['AgentEnvelope', 'AgentEnvelope', 'AgentEnvelope', 'Summary']

    # Non-ValidationError (HTTP 503) fails fast on step 1 without burning retries!
    c2, _, m2 = _make_app(_base_gpcs, [httpx.Response(503, text='upstream down')])
    with c2:
        c2.get('/assistant/capabilities')
        r2 = c2.post('/assistant/query', json=dict(requestId='ff-1', scopeKey='fixture', locale='zh', message='查实验 12'))
        assert r2.status_code == 503 and r2.json()['code'] == 'model_unavailable' and r2.json()['retryable'] is True
        assert len(m2) == 1


def test_sample_experiment_method_uses_experiment_id_and_dynamic_budget_prunes_safely():
    # Sample target -> experiment_method must fetch /api/experiment/detail/12, NOT /api/experiment/detail/S1!
    m_exp = {'action': {'kind': 'measurements', 'target': {'mode': 'id', 'type': 'experiment', 'source': 'user_text', 'id': '12'}}}
    m_sum = {'summary': '实验 12 包含两个样本的测量数据。', 'sourceIds': ['experiment:12']}
    choose_s = {'action': {'kind': 'measurements', 'target': {'mode': 'reference', 'type': 'experiment', 'source': 'session', 'referenceBasis': 'explicit_previous'}, 'chooseRelated': 'sample'}}
    s1_sum = {'summary': '样本 S1 的测量读数为 0 AU。', 'sourceIds': ['experiment:12']}
    exp_method = {'action': {'kind': 'experiment_method', 'target': {'mode': 'reference', 'type': 'sample', 'source': 'session', 'referenceBasis': 'explicit_previous'}, 'content': 'steps'}}

    client, gpcs_log, _ = _make_app(_base_gpcs, [m_exp, m_sum, choose_s, s1_sum, exp_method])
    with client:
        client.get('/assistant/capabilities')
        t1 = client.post('/assistant/query', json=dict(requestId='s-1', scopeKey='fixture', locale='zh', message='查实验 12 测量')).json()
        cid = t1['conversationId']
        t2 = client.post('/assistant/query', json=dict(requestId='s-2', scopeKey='fixture', locale='zh', conversationId=cid, message='有哪些样本？')).json()
        assert t2['status'] == 'clarification' and {c['sampleId'] for c in t2['candidates']} == {'S1', 'S2'}
        pick_s1 = next(c['candidateId'] for c in t2['candidates'] if c['sampleId'] == 'S1')
        # 0-model button selection of sample S1 -> sets session.current = sample S1
        t3 = client.post('/assistant/query', json=dict(requestId='s-3', scopeKey='fixture', locale='zh', conversationId=cid, message='选 S1', selection={'candidateId': pick_s1})).json()
        assert t3['status'] in ('answer', 'sources_only')
        # Follow-up experiment_method on sample S1 must use experimentId=12
        t4 = client.post('/assistant/query', json=dict(requestId='s-4', scopeKey='fixture', locale='zh', conversationId=cid, message='这个样本所属实验的方法步骤是什么？')).json()
        assert t4['status'] == 'answer' and 'Measure.' in (t4['summary'] or '')
        assert not any('/experiment/detail/S1' in path for path, _ in gpcs_log)

    # Dynamic budget prunes oldest turns first without truncating verified conditions
    dynamic = {
        'recentTurns': [{'turn': i, 'userMessage': 'U' * 600, 'status': 'answer'} for i in range(1, 10)],
        'activeTask': {'status': 'awaiting_slot', 'baseCall': {'kind': 'record_measurements', 'recordId': 'A7|run-2'}, 'originQuestion': 'Q' * 500},
        'lastExecutedTask': {'status': 'executed', 'baseCall': {'kind': 'part_experiments'}},
    }
    limit = Settings(_env_file=None).dynamic_context_chars
    apply_dynamic_budget(dynamic, limit=limit)
    assert len(json.dumps(dynamic, ensure_ascii=False, separators=(',', ':'))) <= limit
    assert dynamic['activeTask']['baseCall']['recordId'] == 'A7|run-2'


def test_stage3_page_or_previous_and_empty_condition_options_never_crash():
    # 1. ask_clarification(reasonCode='page_or_previous') without conflict never raises KeyError('page_id')
    no_conflict = {'action': {
        'kind': 'ask_clarification',
        'missingSlot': 'target',
        'reasonCode': 'page_or_previous',
    }}
    c1, _, _ = _make_app(_base_gpcs, [no_conflict])
    with c1:
        c1.get('/assistant/capabilities')
        r1 = c1.post('/assistant/query', json=dict(requestId='pp-1', scopeKey='fixture', locale='zh', message='查它的实验'))
        assert r1.status_code == 200 and r1.json()['status'] == 'clarification'

    # 2. With real page vs session.current conflict + draftCall, converts to clickable OfferConflictChoice
    t1_part = {'action': {'kind': 'part_experiments', 'target': {'mode': 'id', 'type': 'part', 'source': 'user_text', 'id': '48'}}}
    t2_clarify = {'action': {
        'kind': 'ask_clarification',
        'missingSlot': 'target',
        'reasonCode': 'page_or_previous',
        'draftCall': {
            'kind': 'part_experiments',
            'target': {'mode': 'reference', 'type': 'part', 'source': 'user_text', 'referenceBasis': 'demonstrative'},
            'relationshipKinds': ['direct-records'],
        },
    }}
    c2, _, _ = _make_app(_base_gpcs, [t1_part, t2_clarify])
    with c2:
        c2.get('/assistant/capabilities')
        a1 = c2.post('/assistant/query', json=dict(requestId='pp-2a', scopeKey='fixture', locale='zh', message='查元件 48 关联实验')).json()
        a2 = c2.post('/assistant/query', json=dict(
            requestId='pp-2b', scopeKey='fixture', locale='zh', conversationId=a1['conversationId'],
            pageObject={'type': 'part', 'id': '901'}, message='只看它的直接关联',
        ))
        assert a2.status_code == 200
        body = a2.json()
        assert body['status'] == 'clarification'
        assert {c['id'] for c in body['candidates']} == {'48', '901'}
        assert '901' in body['summary'] and '48' in body['summary']

    # 3. Empty conditionOptions on condition_options degrades cleanly to status='unsupported'
    empty_opts = {'action': {
        'kind': 'ask_clarification',
        'missingSlot': 'condition',
        'reasonCode': 'condition_options',
        'conditionOptions': [],
    }}
    c3, _, _ = _make_app(_base_gpcs, [empty_opts])
    with c3:
        c3.get('/assistant/capabilities')
        r3 = c3.post('/assistant/query', json=dict(requestId='pp-3', scopeKey='fixture', locale='zh', message='查条件'))
        assert r3.status_code == 200 and r3.json()['status'] == 'unsupported'


def test_stage3_404_object_does_not_pollute_session_current_or_verified_entities():
    def gpcs_with_404(req: httpx.Request) -> httpx.Response:
        if req.url.path in ('/api/part/detail/99999', '/api/experiment/detail/99999'):
            return httpx.Response(404, json={'message': 'not found'})
        return _base_gpcs(req)

    # T1 succeeds on part 48; T2 hits 404 on part 99999 (overview via _retrieve); T3 hits 404 via part_experiments;
    # T4 tries to cite part 99999 via source='session' -> MUST be rejected by Layer 2 (not verified)!
    t1_ok = {'action': {'kind': 'part_experiments', 'target': {'mode': 'id', 'type': 'part', 'source': 'user_text', 'id': '48'}}}
    t2_404_overview = {'action': {'kind': 'object_details', 'target': {'mode': 'id', 'type': 'part', 'source': 'user_text', 'id': '99999'}}}
    t3_404_assoc = {'action': {'kind': 'part_experiments', 'target': {'mode': 'id', 'type': 'part', 'source': 'user_text', 'id': '99999'}}}
    t4_forged_session = {'action': {'kind': 'part_experiments', 'target': {'mode': 'id', 'type': 'part', 'source': 'session', 'id': '99999'}}}

    client, gpcs_log, _ = _make_app(gpcs_with_404, [t1_ok, t2_404_overview, t3_404_assoc, t4_forged_session, t4_forged_session])
    with client:
        client.get('/assistant/capabilities')
        r1 = client.post('/assistant/query', json=dict(requestId='nf-1', scopeKey='fixture', locale='zh', message='查元件 48 的关联实验')).json()
        assert r1['status'] == 'answer'
        cid = r1['conversationId']

        r2 = client.post('/assistant/query', json=dict(requestId='nf-2', scopeKey='fixture', locale='zh', conversationId=cid, message='查元件 99999 的概览')).json()
        assert r2['status'] == 'empty'

        r3 = client.post('/assistant/query', json=dict(requestId='nf-3', scopeKey='fixture', locale='zh', conversationId=cid, message='查元件 99999 的关联实验')).json()
        assert r3['status'] == 'empty'

        gpcs_log.clear()
        r4 = client.post('/assistant/query', json=dict(requestId='nf-4', scopeKey='fixture', locale='zh', conversationId=cid, message='继续查刚才那个元件')).json()
        assert r4['status'] == 'clarification'
        assert not any('/api/part/detail/99999' in path for path, _ in gpcs_log)


def test_stage3_association_scope_double_negation_and_chinese_post_exclusion():
    from assistant.application.qa.ActionGuard import _expected_association_scope

    # Double negations must NOT invert scope to a single kind
    assert _expected_association_scope('查元件 48 的关联实验，不要排除经背景关联的') is None
    assert _expected_association_scope('List experiments for part 48, do not exclude context-associated ones') is None
    assert _expected_association_scope('查元件 48 的关联实验，不要排除直接关联的') is None
    assert _expected_association_scope('查元件 48 的关联实验，不要把直接关联的排除掉') is None
    assert _expected_association_scope('查元件 48 的关联实验，不要只看直接关联，经背景关联的也要') is None

    # Chinese post-position exclusions must exclude the named side (NOT select it!)
    assert _expected_association_scope('查元件 48 的关联实验，把直接关联的排除掉') == {'context-records'}
    assert _expected_association_scope('查元件 48 的关联实验，直接关联的不要') == {'context-records'}
    assert _expected_association_scope('查元件 48 的关联实验，经背景关联的去掉') == {'direct-records'}


def test_stage3_search_range_bio_ids_field_truncation_and_over_3_conditions_hard_block():
    from assistant.application.conversation.Conversation import QueryState
    from assistant.application.qa import ActionGuard, TaskMerger
    from assistant.application.query.AgentProtocol import ExperimentSearchCall
    from assistant.application.query.QueryPlan import Condition, Host

    session = QueryState()

    # 1. Hyphenated biological IDs & dates must NOT trigger range_bound_dropped
    for msg, call in [
        (
            '查培养基为 M9-2 的实验',
            ExperimentSearchCall(conditions=[Condition(field='Medium', op='eq', value='M9-2')]),
        ),
        (
            'Find experiments with host W303-1A and Temperature >= 30 C',
            ExperimentSearchCall(
                hosts=[Host(value='W303-1A', match='exact')],
                conditions=[Condition(field='Temperature', op='gte', value=30, unit='C')],
            ),
        ),
        (
            'Find experiments using BL21-3 with Medium = LB',
            ExperimentSearchCall(
                hosts=[Host(value='BL21-3', match='exact')],
                conditions=[Condition(field='Medium', op='eq', value='LB')],
            ),
        ),
        (
            '查 2024-05-01 之后且 Medium = LB 的实验',
            ExperimentSearchCall(conditions=[Condition(field='Medium', op='eq', value='LB')]),
        ),
    ]:
        out = ActionGuard.check_terminal(call, msg, None, session)
        assert isinstance(out, ActionGuard.ExecuteTerminal), f'{msg!r} unexpectedly returned {out!r}'

    # 2. Normal English verbs, parenthetical examples & quoted hosts must NOT trigger field_truncated
    assert TaskMerger.detect_truncated_field('Temperature', 'Please check temperature >= 30 C') is None
    assert TaskMerger.detect_truncated_field('Medium', 'Find experiments matching medium = YPD') is None
    assert TaskMerger.detect_truncated_field('Medium', 'Find experiments using medium = LB') is None
    assert TaskMerger.detect_truncated_field('Medium', '查 Medium（例如 YPD）等于 LB 的实验') is None
    assert TaskMerger.detect_truncated_field(
        'Temperature', "Find experiments with host 'High Temperature Strain' and temperature >= 30 C",
    ) is None
    # Genuine multi-word custom fields are still caught
    assert TaskMerger.detect_truncated_field('Temperature', 'Find experiments with Growth Temperature >= 30 C') == 'Growth Temperature'
    assert TaskMerger.detect_truncated_field('Medium', 'Find experiments with Medium (rich) = LB') == 'Medium (rich)'

    # 3. >3 explicit conditions is a HARD block (cannot be bypassed by confirmationNote) and converges to conditions_limit
    four_msg = '查 Temperature >= 30 C 且 Time >= 2 h 且 pH = 7 且 Medium = LB 的实验'
    dropped_call = ExperimentSearchCall(
        conditions=[
            Condition(field='Temperature', op='gte', value=30, unit='C'),
            Condition(field='Time', op='gte', value=2, unit='h'),
            Condition(field='pH', op='eq', value=7),
        ],
        confirmationNote='confirmed',
    )
    out_step0 = ActionGuard.check_terminal(dropped_call, four_msg, None, session, step=0)
    assert isinstance(out_step0, ActionGuard.FeedbackRetry) and 'conditions_limit' in out_step0.issues and not out_step0.soft_codes
    out_step1 = ActionGuard.check_terminal(
        dropped_call, four_msg, None, session, step=1, prior_soft_codes=frozenset({'potential_dropped_condition'}),
    )
    assert isinstance(out_step1, ActionGuard.FeedbackRetry) and 'conditions_limit' in out_step1.issues
    converged = ActionGuard.converge_issues(out_step1.issues, four_msg, last_call=dropped_call)
    assert isinstance(converged, ActionGuard.ClarifyAction) and converged.reason_code == 'conditions_limit'

    # 4. Dual-bound range + extra condition still flags dropping the extra condition
    range_plus_extra = 'Temperature 30-37 C and Medium = LB'
    only_range = ExperimentSearchCall(conditions=[
        Condition(field='Temperature', op='gte', value=30, unit='C'),
        Condition(field='Temperature', op='lte', value=37, unit='C'),
    ])
    out_extra = ActionGuard.check_terminal(only_range, range_plus_extra, None, session, step=0)
    assert isinstance(out_extra, ActionGuard.FeedbackRetry) and 'potential_dropped_condition' in out_extra.issues


def test_stage3_layer2_hijack_ignore_page_live_page_and_inherited_conflict():
    from assistant.application.conversation.Conversation import ActiveTask, QueryState
    from assistant.application.qa import ActionGuard
    from assistant.application.query.AgentProtocol import GroundedTarget, PartExperimentsCall, RecordMeasurementsCall

    # 1. Explicit different entity+ID blocks mode='reference' hijack onto open pageObject (both explicit_page & demonstrative)
    for basis in ('explicit_page', 'demonstrative'):
        hijack = PartExperimentsCall(
            target=GroundedTarget(mode='reference', type='part', source='page', referenceBasis=basis),
        )
        out = ActionGuard.check_terminal(
            hijack, 'For experiment 23, give its registered method.', {'type': 'part', 'id': '58'}, QueryState(),
        )
        assert isinstance(out, ActionGuard.FeedbackRetry) and 'target_mismatch' in out.issues
        conv = ActionGuard.converge_issues(out.issues, 'For experiment 23, give its registered method.', last_call=hijack)
        assert isinstance(conv, ActionGuard.ClarifyAction) and conv.missing_target is None

    # 2. Ignore-page variants, excluded clauses, and hyphenated recordId ('run-2') never leak page.id='2'
    rec_copy = RecordMeasurementsCall(
        target=GroundedTarget(mode='id', type='experiment', source='user_text', id='2'),
        recordId='A7|run-2',
    )
    out_run2 = ActionGuard.check_terminal(rec_copy, '查记录 A7|run-2 的测量值', {'type': 'experiment', 'id': '2'}, QueryState())
    assert isinstance(out_run2, ActionGuard.FeedbackRetry) and 'page_id_copied' in out_run2.issues

    rec_page = RecordMeasurementsCall(
        target=GroundedTarget(mode='reference', type='experiment', source='page', referenceBasis='explicit_page'),
        recordId='A7|run-2',
    )
    out_ign = ActionGuard.check_terminal(rec_page, '不要管当前页面，查记录 A7|run-2', {'type': 'experiment', 'id': '12'}, QueryState())
    assert isinstance(out_ign, ActionGuard.FeedbackRetry) and 'ignore_page_violated' in out_ign.issues

    rec_12 = RecordMeasurementsCall(
        target=GroundedTarget(mode='id', type='experiment', source='user_text', id='12'),
        recordId='A7|run-2',
    )
    for excl_msg in ('不要用当前页的实验 12，查记录 A7|run-2', '不是 12 号实验，查记录 A7|run-2'):
        out_excl = ActionGuard.check_terminal(rec_12, excl_msg, {'type': 'experiment', 'id': '12'}, QueryState())
        assert isinstance(out_excl, ActionGuard.FeedbackRetry) and set(out_excl.issues) & {'ignore_page_violated', 'page_id_copied', 'id_ungrounded'}

    # 3. Live page switching in incremental fill_pending_slot & revise_active_query uses live Turn 2 page (not stale origin_page)
    out_switch = ActionGuard.check_terminal(
        RecordMeasurementsCall(
            target=GroundedTarget(mode='reference', type='experiment', source='page', referenceBasis='explicit_page'),
            recordId='B1_1',
        ),
        '改成查当前页的记录 B1_1',
        {'type': 'experiment', 'id': '99'},
        QueryState(),
        origin_question='查记录 A7|run-2\n改成查当前页的记录 B1_1',
        origin_page={'type': 'experiment', 'id': '12'},
        from_incremental=True,
    )
    assert isinstance(out_switch, ActionGuard.ExecuteTerminal)
    assert out_switch.bound_target == {'type': 'experiment', 'id': '99'}

    # 4. inherited_target=True under page vs session.current conflict enforces conflict choice & explicit page switch
    conflict_session = QueryState(
        current={'type': 'part', 'id': '48'},
        active_task=ActiveTask(
            status='executed',
            base_call=PartExperimentsCall(target=GroundedTarget(mode='id', type='part', source='session', id='48')),
            bound_target={'type': 'part', 'id': '48'},
        ),
    )
    inherited_call = PartExperimentsCall(
        target=GroundedTarget(mode='id', type='part', source='session', id='48'),
        relationshipKinds=['direct-records'],
    )
    out_pronoun = ActionGuard.check_terminal(
        inherited_call, '只看它的直接关联', {'type': 'part', 'id': '901'}, conflict_session,
        bound_target={'type': 'part', 'id': '48'}, inherited_target=True, from_incremental=True,
    )
    assert isinstance(out_pronoun, ActionGuard.OfferConflictChoice)
    assert out_pronoun.page['id'] == '901' and out_pronoun.previous['id'] == '48'

    out_req_page = ActionGuard.check_terminal(
        inherited_call, '改成查当前页，只看直接关联', {'type': 'part', 'id': '901'}, conflict_session,
        bound_target={'type': 'part', 'id': '48'}, inherited_target=True, from_incremental=True,
    )
    assert isinstance(out_req_page, ActionGuard.FeedbackRetry) and 'scope_reference_mismatch' in out_req_page.issues


def test_stage3_task_merger_limits_group_hosts_and_fill_pending_slot_renames_and_hosts():
    from assistant.application.conversation.Conversation import ActiveTask
    from assistant.application.qa import TaskMerger
    from assistant.application.query.AgentProtocol import (
        DisplayPatch,
        DisplaySpec,
        ExperimentSearchCall,
        FillPendingSlotAction,
        HostReplacement,
        ReviseActiveQueryAction,
    )
    from assistant.application.query.QueryPlan import Condition, Host

    # 1. Display column overflow (>20) returns MergeError instead of Pydantic ValidationError
    col_task = ActiveTask(
        status='executed',
        base_call=ExperimentSearchCall(
            conditions=[Condition(field='Medium', op='eq', value='LB')],
            display=DisplaySpec(columns=[f'col{i}' for i in range(18)]),
        ),
    )
    overflow_cols = TaskMerger.merge_revise_active_query(
        ReviseActiveQueryAction(displayPatch=DisplayPatch(addColumns=['a', 'b', 'c', 'd'])),
        col_task, col_task, 'add more columns',
    )
    assert isinstance(overflow_cols, TaskMerger.MergeError) and 'displayPatch' in overflow_cols.issues

    # 2. Host overflow (>20) returns MergeError
    host_task = ActiveTask(
        status='executed',
        base_call=ExperimentSearchCall(hosts=[Host(value=f'H{i}', match='exact') for i in range(19)]),
    )
    overflow_hosts = TaskMerger.merge_revise_active_query(
        ReviseActiveQueryAction(addHosts=[Host(value='H19', match='exact'), Host(value='H20', match='exact')]),
        host_task, host_task, 'add H19 and H20',
    )
    assert isinstance(overflow_hosts, TaskMerger.MergeError) and 'hosts' in overflow_hosts.issues

    # 3. replaceHost & removeHosts match HOST_GROUP_ALIASES ('酵母' -> 'yeast')
    yeast_task = ActiveTask(
        status='executed',
        base_call=ExperimentSearchCall(
            hosts=[Host(value='yeast', match='group')],
            conditions=[Condition(field='Medium', op='eq', value='YPD')],
        ),
    )
    replaced = TaskMerger.merge_revise_active_query(
        ReviseActiveQueryAction(replaceHost=HostReplacement(old='酵母', new=Host(value='大肠杆菌', match='exact'))),
        yeast_task, yeast_task, '把酵母换成大肠杆菌',
    )
    assert isinstance(replaced, TaskMerger.MergeSuccess)
    assert [(h.value, h.match) for h in replaced.call.hosts] == [('Escherichia coli', 'exact')]

    removed = TaskMerger.merge_revise_active_query(
        ReviseActiveQueryAction(removeHosts=['酵母']),
        yeast_task, yeast_task, '去掉酵母宿主限制',
    )
    assert isinstance(removed, TaskMerger.MergeSuccess) and removed.call.hosts == []

    # 4. fill_pending_slot inherits existing op/scope AND preserves OR condition_op/condition_scope
    existing_cond_task = ActiveTask(
        status='awaiting_slot',
        base_call=ExperimentSearchCall(conditions=[Condition(field='Temperature', op='gte', value=30, unit='C', scope='experiment')]),
        condition_field='Temperature',
        origin_question='Temperature >= 30 C',
    )
    updated_val = TaskMerger.merge_fill_pending_slot(
        FillPendingSlotAction(conditionValue=35), existing_cond_task, '改成 35',
    )
    assert isinstance(updated_val, TaskMerger.MergeSuccess)
    assert updated_val.call.conditions[0].op == 'gte' and updated_val.call.conditions[0].scope == 'experiment'

    or_task = ActiveTask(
        status='awaiting_slot',
        base_call=ExperimentSearchCall(conditions=[]),
        condition_field='Medium',
        condition_options=('LB', 'YPD'),
        condition_op='contains',
        condition_scope='experiment',
        origin_question='Medium contains LB or YPD',
    )
    picked_or = TaskMerger.merge_fill_pending_slot(
        FillPendingSlotAction(conditionValue='LB'), or_task, '选 LB',
    )
    assert isinstance(picked_or, TaskMerger.MergeSuccess)
    assert picked_or.call.conditions[0].op == 'contains' and picked_or.call.conditions[0].scope == 'experiment'

    # 5. fill_pending_slot renames absent conditionField in-place (preserving value & other conditions)
    absent_task = ActiveTask(
        status='awaiting_slot',
        base_call=ExperimentSearchCall(conditions=[
            Condition(field='FooBar', op='eq', value='LB'),
            Condition(field='Temperature', op='gte', value=30, unit='C'),
        ]),
        condition_field='FooBar',
        origin_question='FooBar = LB and Temperature >= 30 C',
    )
    renamed = TaskMerger.merge_fill_pending_slot(
        FillPendingSlotAction(conditionField='Medium'), absent_task, '字段名应该是 Medium',
    )
    assert isinstance(renamed, TaskMerger.MergeSuccess)
    assert [(c.field, c.value) for c in renamed.call.conditions] == [('Medium', 'LB'), ('Temperature', 30)]

    # 6. fill_pending_slot supplies specific hosts for host_specific clarification while preserving conditions
    host_clarify_task = ActiveTask(
        status='awaiting_slot',
        base_call=ExperimentSearchCall(
            hosts=[Host(value='yeast', match='group')],
            conditions=[Condition(field='Temperature', op='gte', value=30, unit='C')],
        ),
        origin_question='yeast and Temperature >= 30 C',
    )
    filled_host = TaskMerger.merge_fill_pending_slot(
        FillPendingSlotAction(hosts=[Host(value='Saccharomyces cerevisiae', match='exact')]),
        host_clarify_task,
        'Use Saccharomyces cerevisiae',
    )
    assert isinstance(filled_host, TaskMerger.MergeSuccess)
    assert [(h.value, h.match) for h in filled_host.call.hosts] == [('Saccharomyces cerevisiae', 'exact')]
    assert len(filled_host.call.conditions) == 1 and filled_host.call.conditions[0].field == 'Temperature'


def test_stage3_v2_record_resume_polite_supply_and_negative_rejection():
    # Migrated v2 contract coverage for polite experiment supply vs negative exclusion ("Please don't use experiment 12.")
    t1_missing = {'action': {
        'kind': 'record_measurements',
        'target': {'mode': 'reference', 'type': 'experiment', 'source': 'user_text', 'referenceBasis': 'demonstrative'},
        'recordId': 'A7|run-2',
        'display': {'columns': ['measurementName', 'value', 'unit', 'source']},
    }}
    t2_fill_12 = {'action': {
        'kind': 'fill_pending_slot',
        'target': {'mode': 'id', 'type': 'experiment', 'source': 'user_text', 'id': '12'},
    }}

    # Negative reply: even if model tries fill_pending_slot(id='12'), Layer 2 blocks it -> clarification, 0 reads
    c_neg, gpcs_neg, _ = _make_app(_base_gpcs, [t1_missing, t2_fill_12, t2_fill_12])
    with c_neg:
        c_neg.get('/assistant/capabilities')
        r1 = c_neg.post('/assistant/query', json=dict(
            requestId='vr-neg-1', scopeKey='fixture', locale='en',
            message='What is saved for record A7|run-2? Give measurement name, value, unit, and source.',
        )).json()
        assert r1['status'] == 'clarification'
        gpcs_neg.clear()
        r2 = c_neg.post('/assistant/query', json=dict(
            requestId='vr-neg-2', scopeKey='fixture', locale='en', conversationId=r1['conversationId'],
            message="Please don't use experiment 12.",
        )).json()
        assert r2['status'] == 'clarification' and all(p == '/api/part/view' for p, _ in gpcs_neg)

    # Polite affirmative reply resumes with exact preserved columns
    c_ok, gpcs_ok, _ = _make_app(_base_gpcs, [t1_missing, t2_fill_12])
    with c_ok:
        c_ok.get('/assistant/capabilities')
        r1 = c_ok.post('/assistant/query', json=dict(
            requestId='vr-ok-1', scopeKey='fixture', locale='en',
            message='What is saved for record A7|run-2? Give measurement name, value, unit, and source.',
        )).json()
        r2 = c_ok.post('/assistant/query', json=dict(
            requestId='vr-ok-2', scopeKey='fixture', locale='en', conversationId=r1['conversationId'],
            message='Could you use experiment 12, please? Keep the columns I asked for.',
        )).json()
        assert r2['status'] == 'answer'
        assert r2['display']['columns'] == ['measurementName', 'value', 'unit', 'source']
        assert r2['facts'][0]['recordId'] == 'A7|run-2' and any('/api/experiment/detail/12' in p for p, _ in gpcs_ok)


def test_stage3_cross_type_session_demonstrative_hijack_and_dynamic_limit_wiring():
    from assistant.application.conversation.Conversation import QueryState, TurnDigest
    from assistant.application.qa import ActionGuard, PromptBuilder
    from assistant.application.query.AgentProtocol import GroundedTarget, PartExperimentsCall

    # Cross-type session.current (experiment 10) still blocks demonstrative part hijack when user names experiment 23
    cross_session = QueryState(current={'type': 'experiment', 'id': '10'})
    hijack = PartExperimentsCall(
        target=GroundedTarget(mode='reference', type='part', source='user_text', referenceBasis='demonstrative'),
    )
    out = ActionGuard.check_terminal(
        hijack, 'For experiment 23, give its registered method.', {'type': 'part', 'id': '58'}, cross_session,
    )
    assert isinstance(out, ActionGuard.FeedbackRetry) and 'target_mismatch' in out.issues

    # PromptBuilder.build_context_payload honors custom dynamic_limit from Settings.dynamic_context_chars
    big_session = QueryState(
        current={'type': 'part', 'id': '58'},
        recent_turns=[
            TurnDigest(turn=i, user_message='M' * 250, page_object=None, status='answer', tool='part_experiments', summary_hint='S' * 150)
            for i in range(1, 7)
        ],
    )
    payload = PromptBuilder.build_context_payload('next question', {'type': 'part', 'id': '58'}, big_session, 'zh', dynamic_limit=600)
    dynamic_part = {k: v for k, v in payload.items() if k in ('currentObject', 'activeTask', 'lastExecutedTask', 'recentTurns', 'currentCandidates')}
    assert len(json.dumps(dynamic_part, ensure_ascii=False, separators=(',', ':'))) <= 600


def test_b01_custom_english_field_preceding_descriptors_pass_one_shot_while_standard_truncation_blocks():
    from assistant.application.qa import TaskMerger

    # 1. Custom identifiers preceded by ordinary English descriptor nouns must NOT be flagged as truncated
    assert TaskMerger.detect_truncated_field('SampleCode', 'Find experiments with record-level environment attribute SampleCode equals X1') is None
    assert TaskMerger.detect_truncated_field('RackSlot', 'Find experiments where property RackSlot = A2') is None
    assert TaskMerger.detect_truncated_field('BatchKey', 'Find experiments where parameter BatchKey = K9') is None
    assert TaskMerger.detect_truncated_field('Zscore', 'Find experiments where biological indicator Zscore >= 2') is None
    assert TaskMerger.detect_truncated_field('Temperature', 'Find experiments where attribute Temperature >= 30 C') is None
    assert TaskMerger.detect_truncated_field('Medium', 'Find experiments where environment parameter Medium = M9') is None
    assert TaskMerger.detect_truncated_field('Medium', 'Find experiments where assay medium = LB') is None
    assert TaskMerger.detect_truncated_field('Temperature', 'Find experiments where target temperature >= 30 C') is None
    assert TaskMerger.detect_truncated_field('Time', 'Find experiments where total time >= 2 h') is None

    # 2. Genuine truncations of known short standard fields & quoted multi-word fields remain caught,
    #    with non-coercive retry feedback asking the model to verify the exact literal field name.
    assert TaskMerger.detect_truncated_field('Medium', 'Find experiments with Culture Medium = LB') == 'Culture Medium'
    assert TaskMerger.detect_truncated_field('Temperature', 'Find experiments with Growth Temperature >= 30 C') == 'Growth Temperature'
    assert TaskMerger.detect_truncated_field('Code', 'Find experiments with "Custom Sample Code" = X1') == 'Custom Sample Code'
    fb = TaskMerger.field_truncated_feedback('Medium', 'Culture Medium')
    assert 'may have been shortened' in fb and 'Culture Medium' in fb

    # 3. End-to-end 1-shot public HTTP verification (no forced rewrite into "attribute SampleCode")
    def gpcs_custom(req: httpx.Request) -> httpx.Response:
        if req.url.path == '/api/experiment/search':
            conds = [json.loads(v) for k, v in req.url.params.multi_items() if k == 'condition']
            assert len(conds) == 1 and conds[0]['field'] == 'SampleCode' and conds[0]['value'] == 'X1'
            return httpx.Response(200, json={
                'generation': 'g-b01',
                'total': 1,
                'hasMore': False,
                'nextCursor': None,
                'conditionFieldChecks': [{'field': 'SampleCode', 'state': 'present'}],
                'items': [{
                    'experimentId': 12,
                    'name': 'Exp12',
                    'methodId': None,
                    'contextIds': [],
                    'recordIds': ['R1'],
                    'conditions': [{'name': 'SampleCode', 'value': 'X1', 'unit': '', 'scope': 'record', 'recordId': 'R1'}],
                }],
            })
        return _base_gpcs(req)

    search_reply = {'action': {
        'kind': 'experiment_search',
        'conditions': [{'field': 'SampleCode', 'op': 'eq', 'value': 'X1'}],
    }}
    client, _, model_log = _make_app(gpcs_custom, [search_reply])
    with client:
        client.get('/assistant/capabilities')
        r = client.post('/assistant/query', json=dict(
            requestId='b01-1', scopeKey='fixture', locale='en',
            message='Find experiments with record-level environment attribute SampleCode equals X1.',
        ))
        assert r.status_code == 200 and r.json()['status'] == 'answer'
        assert len(model_log) == 1


def test_b02_neutral_hierarchy_terms_association_scope_and_duplicate_part_candidates():
    from assistant.application.qa.ActionGuard import _expected_association_scope

    # 1. Neutral Chinese & English hierarchy terms in full-union queries return None (both kinds)
    for union_msg in (
        '查某元件全部关联实验（直接关联和经上级项关联都算）',
        '查元件 48 的关联实验，直接关联与经由上级项关联都包括',
        '查元件 48 的关联实验，直接关联或经上级项关联都算',
        '查元件 48 的关联实验，直接关联和通过所属对象关联都包含',
        '查元件 48 包括直接关联在内的全部关联实验',
        '查元件 48 的关联实验，不排除经上级项关联',
        '不仅直接关联，经上级项关联也算',
        'List all experiments linked to part 48 (both direct and via higher-level contexts)',
        'List experiments for part 48 (both via higher-level contexts and directly)',
        'List experiments for part 48, including both direct and owning objects',
        'List experiments for part 48, include both.',
        'List experiments for part 48, omit the higher-level context column',
        'List experiments for part 48 showing experiment ID, higher-level context column, and source',
        '查元件 48 的关联实验，去掉上级项关联列',
        '查元件 48 的关联实验，输出实验编号、上级项关系列和来源',
        '查元件 48 的关联实验，输出实验编号、所属对象关联列和来源',
    ):
        assert _expected_association_scope(union_msg) is None, f'Expected None for {union_msg!r}'

    # 2. Unilateral neutral hierarchy restriction -> context-records (including negated direct-inclusive & exclude-direct)
    for ctx_msg in (
        '查元件 48 通过所属对象关联的实验',
        '查元件 48 仅经由上级项关联的实验',
        'List experiments linked only via higher-level contexts',
        '查元件 48 的关联实验，不含直接关联在内',
        '查元件 48 的关联实验，不包含直接关联在内',
        '查元件 48 的关联实验，不包括直接关联在内',
        '查元件 48 经上级项关联和排除直接关联的实验',
        '查元件 48 经背景关联和不含直接关联的实验',
        'For part 48, list experiments associated via genetic background and exclude direct ones',
        'For part 48, list experiments via higher-level objects and omit direct records',
    ):
        assert _expected_association_scope(ctx_msg) == {'context-records'}, f'Expected context-records for {ctx_msg!r}'

    # 3. Exclusions & unilateral direct restrictions (even with display "both"/"都要" or "and exclude context") -> direct-records
    for dir_msg in (
        '查元件 48 的关联实验，不含经由上级项关联的',
        '查元件 48 的关联实验，把通过所属对象关联的排除掉',
        '查元件 48 直接关联和排除经上级项关联的实验',
        '查元件 48 直接关联和不要经背景关联的实验',
        '查元件 48 的关联实验，只看直接关联的实验和记录都要显示',
        '仅查元件 48 直接关联的实验编号和名称都要',
        'List experiments for part 48, excluding owning contexts',
        'List experiments for part 48, without higher-level objects',
        'List experiments for part 48, excluding context records, including both ID and name',
        'List experiments for part 48, exclude context records, show both direct links and method IDs',
        'List direct-only experiments for part 48 including both ID and name',
        'List directly associated experiments for part 48 including both ID and name',
        'List both direct-only experiments and their methods for part 48',
        'Find experiments directly associated with part 48 and exclude context-associated ones',
        'Show part 48 experiments that are direct-only and omit higher-level contexts',
        'For part 48, show direct records and drop indirect ones',
        'List only direct experiments and not context-associated ones for part 48',
        'List directly associated experiments and not context-associated ones for part 48',
        'Show part 48 experiments linked directly and without genetic background',
    ):
        assert _expected_association_scope(dir_msg) == {'direct-records'}, f'Expected direct-records for {dir_msg!r}'
    assert _expected_association_scope('查元件 48 关联实验，排除直接关联也排除经上级项关联') == 'conflict'

    # 3b. Cross-turn awaiting_slot scope preservation: display "including both ID and name" must NOT drop origin unilateral scope
    from assistant.application.conversation.Conversation import ActiveTask, QueryState
    from assistant.application.qa import ActionGuard
    from assistant.application.query.AgentProtocol import GroundedTarget, PartExperimentsCall

    awaiting_state = QueryState(
        active_task=ActiveTask(
            status='awaiting_slot',
            base_call=None,
            missing_slots=('result_kind',),
            origin_question='For part 48, only direct-associated items please',
        ),
    )
    full_call = PartExperimentsCall(
        target=GroundedTarget(mode='id', type='part', source='user_text', id='48'),
        relationshipKinds=['direct-records', 'context-records'],
    )
    outcome = ActionGuard.check_terminal(
        full_call,
        'List experiments for part 48 including both ID and name',
        None,
        awaiting_state,
    )
    assert isinstance(outcome, ActionGuard.FeedbackRetry) and 'scope_contradiction' in outcome.issues

    # 4. End-to-end 1-shot full-scope query AND duplicate-name candidate resolution without scope_contradiction
    def gpcs_dup(req: httpx.Request) -> httpx.Response:
        if req.url.path == '/api/part/view' and req.url.params.get('filter') == 'name#SynthDup':
            return httpx.Response(200, json={'items': [
                {'ID': 48, 'name': 'SynthDup'},
                {'ID': 49, 'name': 'SynthDup'},
            ]})
        if req.url.path == '/api/part/detail/48':
            return httpx.Response(200, json={'ID': 48, 'name': 'SynthDup'})
        if req.url.path == '/api/part/detail/49':
            return httpx.Response(200, json={'ID': 49, 'name': 'SynthDup'})
        return _base_gpcs(req)

    full_id_reply = {'action': {
        'kind': 'part_experiments',
        'target': {'mode': 'id', 'type': 'part', 'source': 'user_text', 'id': '48'},
        'relationshipKinds': ['direct-records', 'context-records'],
        'resultRange': 'all',
    }}
    dup_name_reply = {'action': {
        'kind': 'part_experiments',
        'target': {'mode': 'name', 'type': 'part', 'source': 'user_text', 'value': 'SynthDup', 'match': 'exact'},
        'relationshipKinds': ['direct-records', 'context-records'],
        'resultRange': 'all',
    }}
    c1, g1, m1 = _make_app(gpcs_dup, [full_id_reply, dup_name_reply])
    with c1:
        c1.get('/assistant/capabilities')
        r1 = c1.post('/assistant/query', json=dict(
            requestId='b02-1', scopeKey='fixture', locale='zh',
            message='查元件 48 全部关联实验（直接关联和经上级项关联都算）。',
        )).json()
        assert r1['status'] == 'answer' and len(m1) == 1
        assert any(path == '/api/part/48/experiments' and dict(params).get('relation') == 'all' for path, params in g1)

        r2 = c1.post('/assistant/query', json=dict(
            requestId='b02-2', scopeKey='fixture', locale='zh',
            message='查元件 SynthDup 全部关联实验（直接关联和经上级项关联都算）。',
        )).json()
        assert r2['status'] == 'clarification' and len(m1) == 2
        assert {(c['type'], c['id']) for c in r2['candidates']} == {('part', '48'), ('part', '49')}


def test_b03_reference_scope_conflict_natural_language_selection_and_name_drift_preservation():
    state = {'exp13_deleted': False, 'dup_renamed': False}

    def gpcs_b03(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path == '/api/experiment/detail/13':
            if state['exp13_deleted']:
                return httpx.Response(404, json={'message': 'not found'})
            return httpx.Response(200, json={
                'ID': 13,
                'name': 'Synthetic Experiment Thirteen',
                'methodID': 3,
                'records': [{'ID': 'R13_1', 'name': 'OD600', 'value': 0.5, 'unit': ''}],
            })
        if path == '/api/part/view' and req.url.params.get('filter') == 'name#DriftPart':
            return httpx.Response(200, json={'items': [
                {'ID': 48, 'name': 'DriftPart'},
                {'ID': 49, 'name': 'DriftPart'},
            ]})
        if path == '/api/part/detail/48':
            return httpx.Response(200, json={'ID': 48, 'name': 'DriftPart-Renamed' if state['dup_renamed'] else 'DriftPart'})
        if path == '/api/part/detail/49':
            return httpx.Response(200, json={'ID': 49, 'name': 'DriftPart'})
        return _base_gpcs(req)

    # 1. Turn 1 queries exp 12 -> Turn 2 pageObject=exp 13 ambiguous -> Turn 3 natural-language select_candidate picks page exp 13!
    t1_exp12 = {'action': {
        'kind': 'experiment_method',
        'target': {'mode': 'id', 'type': 'experiment', 'source': 'user_text', 'id': '12'},
        'content': 'registration',
    }}
    t2_ambig = {'action': {
        'kind': 'experiment_method',
        'target': {'mode': 'reference', 'type': 'experiment', 'source': 'user_text', 'referenceBasis': 'demonstrative'},
        'content': 'registration',
    }}
    chosen_cid: dict[str, str] = {}

    def t3_nl_select(_req):
        return {'action': {'kind': 'select_candidate', 'candidateId': chosen_cid['page']}}

    c1, g1, m1 = _make_app(gpcs_b03, [t1_exp12, t2_ambig, t3_nl_select])
    with c1:
        c1.get('/assistant/capabilities')
        r1 = c1.post('/assistant/query', json=dict(requestId='b03-1', scopeKey='fixture', locale='zh', message='实验 12 登记的方法是什么？')).json()
        assert r1['status'] == 'answer'
        cid = r1['conversationId']

        g1.clear()
        r2 = c1.post('/assistant/query', json=dict(
            requestId='b03-2', scopeKey='fixture', locale='zh', conversationId=cid,
            pageObject={'type': 'experiment', 'id': '13'}, message='这个实验登记的方法是什么？',
        )).json()
        assert r2['status'] == 'clarification'
        assert not any('/experiment/detail/13' in p for p, _ in g1)
        page_cand = next(c for c in r2['candidates'] if c['id'] == '13' and c.get('referenceScope') == 'page')
        chosen_cid['page'] = page_cand['candidateId']

        r3 = c1.post('/assistant/query', json=dict(
            requestId='b03-3', scopeKey='fixture', locale='zh', conversationId=cid,
            pageObject={'type': 'experiment', 'id': '13'}, message='用当前页面打开的那个实验',
        ))
        assert r3.status_code == 200, r3.text
        ans3 = r3.json()
        assert ans3['status'] == 'answer'
        assert ans3['experimentMethod']['experimentId'] == '13'
        assert ans3['experimentMethod']['methodId'] == '3'

    # 1b. Natural-language selection of previous candidate also succeeds cleanly via public HTTP,
    #     and direct unit check confirms placeholder name=id on scope candidates never triggers 409
    c1b, _, _ = _make_app(gpcs_b03, [
        t1_exp12,
        t2_ambig,
        lambda _r: {'action': {'kind': 'select_candidate', 'candidateId': chosen_cid['prev']}},
    ])
    with c1b:
        c1b.get('/assistant/capabilities')
        r1 = c1b.post('/assistant/query', json=dict(requestId='b03p-1', scopeKey='fixture', locale='zh', message='实验 12 登记的方法是什么？')).json()
        r2 = c1b.post('/assistant/query', json=dict(
            requestId='b03p-2', scopeKey='fixture', locale='zh', conversationId=r1['conversationId'],
            pageObject={'type': 'experiment', 'id': '13'}, message='这个实验登记的方法是什么？',
        )).json()
        chosen_cid['prev'] = next(c['candidateId'] for c in r2['candidates'] if c['id'] == '12' and c.get('referenceScope') == 'previous')
        r3 = c1b.post('/assistant/query', json=dict(
            requestId='b03p-3', scopeKey='fixture', locale='zh', conversationId=r1['conversationId'],
            pageObject={'type': 'experiment', 'id': '13'}, message='选刚才查过的那个实验',
        ))
        assert r3.status_code == 200, r3.text
        ans3b = r3.json()
        assert ans3b['status'] == 'answer' and ans3b['experimentMethod']['experimentId'] == '12'

    # 1c. Unit verification of _verify_selected_candidate with explicit ID-placeholder name='13'
    import asyncio
    from assistant.application.conversation.Conversation import PendingChoice
    from assistant.application.qa.AgentLoop import _verify_selected_candidate
    from assistant.infrastructure.GPCSClient import GPCS

    async def _run_placeholder_verify():
        cfg = Settings(
            _env_file=None,
            access_mode='shared',
            scope_confirmed=True,
            scope_key='fixture',
            gpcs_url='http://gpcs.test',
            model_url='http://model.test/v1',
            model_name='fixture',
        )
        gpcs = GPCS(cfg, httpx.MockTransport(gpcs_b03), asyncio.Semaphore(4))
        choice = PendingChoice(
            question='这个实验登记的方法是什么？',
            intent='overview',
            candidates={
                'cid-page': {'type': 'experiment', 'id': '13', 'name': '13'},
                'cid-prev': {'type': 'experiment', 'id': '12', 'name': '12'},
            },
            scopes={'cid-page': 'page', 'cid-prev': 'previous'},
        )
        verified_page = await _verify_selected_candidate(gpcs, choice, 'cid-page', lambda: None)
        assert verified_page == {'type': 'experiment', 'id': '13', 'name': 'Synthetic Experiment Thirteen'}
        verified_prev = await _verify_selected_candidate(gpcs, choice, 'cid-prev', lambda: None)
        assert verified_prev == {'type': 'experiment', 'id': '12', 'name': 'Temperature gradient sample assay'}
        # A real catalog-resolved name (name != id) on a scope candidate STILL enforces anti-drift
        from assistant.contracts.Failure import Failure
        drifted_choice = PendingChoice(
            question='这个实验登记的方法是什么？',
            intent='overview',
            candidates={'cid-prev': {'type': 'experiment', 'id': '12', 'name': 'Renamed Old Name'}},
            scopes={'cid-prev': 'previous'},
        )
        with pytest.raises(Failure) as exc_info:
            await _verify_selected_candidate(gpcs, drifted_choice, 'cid-prev', lambda: None)
        assert exc_info.value.status == 409 and exc_info.value.code == 'candidate_changed'

    asyncio.run(_run_placeholder_verify())

    # 2. Deleted reference-scope candidate still raises 409 candidate_changed
    c2, _, _ = _make_app(gpcs_b03, [t1_exp12, t2_ambig, t3_nl_select])
    with c2:
        c2.get('/assistant/capabilities')
        r1 = c2.post('/assistant/query', json=dict(requestId='b03d-1', scopeKey='fixture', locale='zh', message='实验 12 登记的方法是什么？')).json()
        r2 = c2.post('/assistant/query', json=dict(
            requestId='b03d-2', scopeKey='fixture', locale='zh', conversationId=r1['conversationId'],
            pageObject={'type': 'experiment', 'id': '13'}, message='这个实验登记的方法是什么？',
        )).json()
        chosen_cid['page'] = next(c['candidateId'] for c in r2['candidates'] if c['id'] == '13')
        state['exp13_deleted'] = True
        r3 = c2.post('/assistant/query', json=dict(
            requestId='b03d-3', scopeKey='fixture', locale='zh', conversationId=r1['conversationId'],
            pageObject={'type': 'experiment', 'id': '13'}, message='用当前页面打开的那个实验',
        ))
        assert r3.status_code == 409 and r3.json()['code'] == 'candidate_changed'
        state['exp13_deleted'] = False

    # 3. Name-search duplicate candidate renamed upstream STILL strictly raises 409 candidate_changed
    dup_call = {'action': {
        'kind': 'part_experiments',
        'target': {'mode': 'name', 'type': 'part', 'source': 'user_text', 'value': 'DriftPart', 'match': 'exact'},
    }}
    dup_cid: dict[str, str] = {}
    c3, _, _ = _make_app(gpcs_b03, [dup_call, lambda _r: {'action': {'kind': 'select_candidate', 'candidateId': dup_cid['id']}}])
    with c3:
        c3.get('/assistant/capabilities')
        r1 = c3.post('/assistant/query', json=dict(requestId='b03n-1', scopeKey='fixture', locale='zh', message='查元件 DriftPart 的关联实验')).json()
        assert r1['status'] == 'clarification'
        dup_cid['id'] = next(c['candidateId'] for c in r1['candidates'] if c['id'] == '48')
        state['dup_renamed'] = True
        r2 = c3.post('/assistant/query', json=dict(
            requestId='b03n-2', scopeKey='fixture', locale='zh', conversationId=r1['conversationId'],
            message='选编号 48 那个',
        ))
        assert r2.status_code == 409 and r2.json()['code'] == 'candidate_changed'


def test_b04_default_all_range_multipage_search_revision_and_explicit_batch_paging():
    from assistant.application.conversation.Conversation import ActiveTask, QueryState
    from assistant.application.qa import ActionGuard, PromptBuilder
    from assistant.application.qa.ActionGuard import _expected_result_range
    from assistant.application.query.AgentProtocol import (
        ExperimentSearchCall,
        GroundedTarget,
        MethodSearchCall,
        PartExperimentsCall,
    )
    from assistant.application.query.QueryPlan import Condition, SearchAction

    # 1. Protocol defaults: v2 defaults to 'all' while legacy QueryPlan.SearchAction stays 'batch'
    assert ExperimentSearchCall().resultRange == 'all'
    assert PartExperimentsCall(target=GroundedTarget(mode='id', type='part', source='user_text', id='48')).resultRange == 'all'
    assert MethodSearchCall(term='PCR').resultRange == 'all'
    assert SearchAction(tool='experiment_search').resultRange == 'batch'
    assert 'default resultRange="all"' in PromptBuilder.SYSTEM_INSTRUCTION

    # 2. Range-cue detection & symmetric guard (ordinary, domain terms, all/no-pagination, batch-only, mixed)
    for neutral_msg in (
        '查宿主标签为 SynthHost、培养基为 YPD 的实验，按编号、名称、来源列成表',
        'Find experiments with host SynthHost and Medium = YPD.',
        'Find experiments where Batch = first batch.',
        'Find experiments from the initial batch with Medium = YPD.',
    ):
        assert _expected_result_range(ActionGuard.clean_semantic_text(neutral_msg)) is None, neutral_msg

    for all_msg in (
        '查全部培养基是 YPD 的实验',
        '列出所有匹配结果',
        '不要分页，查宿主标签为 SynthHost 的实验',
        '不需要分页，列出培养基为 YPD 的实验',
        '不要只看第一页，查宿主标签为 SynthHost 的实验',
        '不要先看第一页，查培养基为 YPD 的实验',
        '别只先看第一批，查全部实验',
        '不要分页，列出全部培养基是 YPD 的实验',
        'List all matching results with Medium = YPD.',
        'Return the complete list of experiments.',
        'Do not paginate, list experiments with Medium = YPD.',
        'Do not show page by page for experiments with Medium = YPD.',
        "Don't browse page by page, list experiments with Medium = YPD.",
        'Do not only show the first page of experiments with Medium = YPD.',
        'Not just the first page, show experiments with Medium = YPD.',
        'Without pagination, find experiments with Medium = YPD.',
        'List experiments for part 48; do not stop at the first page.',
        'List experiments beyond the first page for part 48.',
        'For part 48, show experiments (not paginated).',
    ):
        assert _expected_result_range(ActionGuard.clean_semantic_text(all_msg)) == 'all', all_msg

    for batch_msg in (
        '先看第一批培养基是 YPD 的实验',
        '查宿主为 SynthHost 的实验，只看第一页',
        '查宿主为 SynthHost 的实验，只看第 1 页',
        '查所有培养基是 YPD 的实验，先只看第一批',
        '查宿主为 SynthHost 的实验，第一页就行',
        '查宿主为 SynthHost 的实验，第 1 页就行',
        '分页看培养基是 YPD 的实验',
        'Show only the first page of experiments with Medium = YPD.',
        'Show the first batch of experiments with Medium = YPD.',
        'Find all experiments with Medium = YPD, first batch only.',
        'List experiments with Medium = YPD one page at a time.',
    ):
        assert _expected_result_range(ActionGuard.clean_semantic_text(batch_msg)) == 'batch', batch_msg

    # Cross-turn awaiting_slot: explicit Turn 2 range or no-pagination overrides Turn 1; omitted Turn 2 preserves Turn 1
    awaiting_batch = QueryState(active_task=ActiveTask(
        status='awaiting_slot',
        base_call=ExperimentSearchCall(conditions=[Condition(field='Temperature', op='gt', value=30)]),
        missing_slots=('unit',),
        origin_question='查温度大于 30 的实验，先只看第一页',
    ))
    all_search = ExperimentSearchCall(conditions=[Condition(field='Temperature', op='gt', value=30, unit='C')])
    batch_search = ExperimentSearchCall(conditions=[Condition(field='Temperature', op='gt', value=30, unit='C')], resultRange='batch')
    o_keep_batch = ActionGuard.check_terminal(
        all_search, '摄氏度', None, awaiting_batch,
        origin_question='查温度大于 30 的实验，先只看第一页\n摄氏度', from_incremental=True,
    )
    assert isinstance(o_keep_batch, ActionGuard.FeedbackRetry) and 'range_mismatch' in o_keep_batch.issues
    o_override_all = ActionGuard.check_terminal(
        all_search, '摄氏度，把全部结果都列出来', None, awaiting_batch,
        origin_question='查温度大于 30 的实验，先只看第一页\n摄氏度，把全部结果都列出来', from_incremental=True,
    )
    assert isinstance(o_override_all, ActionGuard.ExecuteTerminal)
    o_cancel_page = ActionGuard.check_terminal(
        all_search, '摄氏度，不要分页', None, awaiting_batch,
        origin_question='查温度大于 30 的实验，先只看第一页\n摄氏度，不要分页', from_incremental=True,
    )
    assert isinstance(o_cancel_page, ActionGuard.ExecuteTerminal)
    o_cancel_page_reject_batch = ActionGuard.check_terminal(
        batch_search, '摄氏度，不要分页', None, awaiting_batch,
        origin_question='查温度大于 30 的实验，先只看第一页\n摄氏度，不要分页', from_incremental=True,
    )
    assert isinstance(o_cancel_page_reject_batch, ActionGuard.FeedbackRetry) and 'range_mismatch' in o_cancel_page_reject_batch.issues

    def _make_search_items(start_id: int, count: int, conds: list[dict]) -> list[dict]:
        return [
            {
                'experimentId': start_id + i,
                'name': f'SynthExp-{start_id + i}',
                'methodId': None,
                'contextIds': [],
                'recordIds': [f'R{start_id + i}'],
                'conditions': [
                    {'name': c['field'], 'value': str(c['value']), 'unit': c.get('unit') or '', 'scope': 'record', 'recordId': f'R{start_id + i}'}
                    for c in conds
                ],
            }
            for i in range(count)
        ]

    # 3. Single-turn ordinary search crossing 20-item boundary -> 2 pages auto-aggregated, status='answer'
    def gpcs_multipage_25(req: httpx.Request) -> httpx.Response:
        if req.url.path == '/api/experiment/search':
            conds = [json.loads(v) for k, v in req.url.params.multi_items() if k == 'condition']
            cursor = req.url.params.get('cursor')
            if len(conds) >= 2:
                return httpx.Response(200, json={
                    'generation': 'g-narrow',
                    'total': 3,
                    'hasMore': False,
                    'nextCursor': None,
                    'items': _make_search_items(101, 3, conds),
                })
            if cursor is None:
                return httpx.Response(200, json={
                    'generation': 'g-wide',
                    'total': 25,
                    'hasMore': True,
                    'nextCursor': 'cur-p2',
                    'items': _make_search_items(101, 20, conds),
                })
            assert cursor == 'cur-p2'
            return httpx.Response(200, json={
                'generation': 'g-wide',
                'total': 25,
                'hasMore': False,
                'nextCursor': None,
                'items': _make_search_items(121, 5, conds),
            })
        return _base_gpcs(req)

    # 3a. Single-turn search (no "全部/all" wording, model omits resultRange) -> aggregates both pages
    single_reply = {'action': {
        'kind': 'experiment_search',
        'hosts': [{'value': 'SynthHost', 'match': 'exact'}],
        'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'YPD', 'scope': 'record'}],
        'display': {'columns': ['experimentId', 'name', 'source']},
    }}
    c1, _, m1 = _make_app(gpcs_multipage_25, [single_reply])
    with c1:
        c1.get('/assistant/capabilities')
        r1 = c1.post('/assistant/query', json=dict(
            requestId='b04-single', scopeKey='fixture', locale='zh',
            message='查宿主标签为 SynthHost、记录级条件 Medium = YPD 的实验，按编号、名称、来源列成表。',
        )).json()
        assert r1['status'] == 'answer' and len(m1) == 1
        assert r1['experimentSearch']['coverage']['complete'] is True
        assert r1['experimentSearch']['coverage']['total'] == 25
        assert r1['experimentSearch']['coverage']['seenCount'] == 25
        assert len(r1['experimentSearch']['items']) == 25
        assert len({s['entityId'] for s in r1['sources'] if s['entityType'] == 'experiment'}) == 25

    # 3b. 2-turn relaxation revision (Turn 1 <= 20 items -> Turn 2 removes 1 condition -> 25 items across 2 pages)
    t1_narrow = {'action': {
        'kind': 'experiment_search',
        'hosts': [{'value': 'SynthHost', 'match': 'exact'}],
        'conditions': [
            {'field': 'Medium', 'op': 'eq', 'value': 'YPD', 'scope': 'record'},
            {'field': 'Temperature', 'op': 'gte', 'value': 30, 'unit': 'C', 'scope': 'record'},
        ],
        'display': {'columns': ['experimentId', 'name', 'source']},
    }}
    t2_relax = {'action': {
        'kind': 'revise_active_query',
        'basis': 'active',
        'removeConditions': [{'field': 'Temperature'}],
    }}
    c2, _, m2 = _make_app(gpcs_multipage_25, [t1_narrow, t2_relax])
    with c2:
        c2.get('/assistant/capabilities')
        r1 = c2.post('/assistant/query', json=dict(
            requestId='b04-rev-1', scopeKey='fixture', locale='zh',
            message='查宿主标签为 SynthHost、Medium = YPD 且温度 >= 30 C 的实验，列编号、名称、来源。',
        )).json()
        assert r1['status'] == 'answer' and len(r1['experimentSearch']['items']) == 3
        r2 = c2.post('/assistant/query', json=dict(
            requestId='b04-rev-2', scopeKey='fixture', locale='zh',
            conversationId=r1['conversationId'],
            message='去掉温度条件，其它保持不变。',
        )).json()
        assert r2['status'] == 'answer' and len(m2) == 2
        assert r2['experimentSearch']['coverage']['complete'] is True
        assert r2['experimentSearch']['coverage']['total'] == 25
        assert len(r2['experimentSearch']['items']) == 25
        assert r2['display']['columns'] == ['experimentId', 'name', 'source']
        assert len({s['entityId'] for s in r2['sources'] if s['entityType'] == 'experiment'}) == 25

    # 3c. Explicit first-page request: Guard challenges accidental default 'all' -> retry with 'batch' -> partial + 0-model pageCursor
    batch_retry_reply = {'action': {
        'kind': 'experiment_search',
        'hosts': [{'value': 'SynthHost', 'match': 'exact'}],
        'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'YPD', 'scope': 'record'}],
        'resultRange': 'batch',
    }}
    c3, _, m3 = _make_app(gpcs_multipage_25, [single_reply, batch_retry_reply])
    with c3:
        c3.get('/assistant/capabilities')
        r1 = c3.post('/assistant/query', json=dict(
            requestId='b04-batch-1', scopeKey='fixture', locale='zh',
            message='查宿主标签为 SynthHost、Medium = YPD 的实验，先只看第一页。',
        )).json()
        assert r1['status'] == 'partial' and len(m3) == 2
        assert r1['experimentSearch']['coverage']['seenCount'] == 20
        assert r1['experimentSearch']['coverage']['hasMore'] is True
        cursor = r1['experimentSearch']['coverage']['nextCursor']
        assert cursor
        r2 = c3.post('/assistant/query', json=dict(
            requestId='b04-batch-2', scopeKey='fixture', locale='zh',
            conversationId=r1['conversationId'],
            message='下一页',
            pageCursor=cursor,
        )).json()
        assert r2['status'] == 'answer' and len(m3) == 2
        assert r2['experimentSearch']['coverage']['complete'] is True
        assert r2['experimentSearch']['coverage']['seenCount'] == 25
        assert len(r2['experimentSearch']['items']) == 5

    # 3d. Over-budget safety: 4 pages (65 items) with http_limit=4 safely returns partial + nextCursor, 0-model pageCursor finishes
    def gpcs_multipage_65(req: httpx.Request) -> httpx.Response:
        if req.url.path == '/api/experiment/search':
            conds = [json.loads(v) for k, v in req.url.params.multi_items() if k == 'condition']
            cursor = req.url.params.get('cursor')
            pages = {
                None: (101, 20, 'p2'),
                'p2': (121, 20, 'p3'),
                'p3': (141, 20, 'p4'),
                'p4': (161, 5, None),
            }
            start_id, count, nxt = pages[cursor]
            return httpx.Response(200, json={
                'generation': 'g-65',
                'total': 65,
                'hasMore': nxt is not None,
                'nextCursor': nxt,
                'items': _make_search_items(start_id, count, conds),
            })
        return _base_gpcs(req)

    c4, _, m4 = _make_app(gpcs_multipage_65, [single_reply], http_limit=5)
    with c4:
        c4.get('/assistant/capabilities')
        r1 = c4.post('/assistant/query', json=dict(
            requestId='b04-budget-1', scopeKey='fixture', locale='zh',
            message='查宿主标签为 SynthHost、Medium = YPD 的实验。',
        )).json()
        assert r1['status'] == 'partial' and len(m4) == 1
        assert r1['experimentSearch']['coverage']['seenCount'] == 40
        assert r1['experimentSearch']['coverage']['total'] == 65
        assert r1['experimentSearch']['coverage']['hasMore'] is True
        cursor = r1['experimentSearch']['coverage']['nextCursor']
        assert cursor
        r2 = c4.post('/assistant/query', json=dict(
            requestId='b04-budget-2', scopeKey='fixture', locale='zh',
            conversationId=r1['conversationId'],
            message='继续下一页',
            pageCursor=cursor,
        )).json()
        assert r2['status'] == 'answer' and len(m4) == 1
        assert r2['experimentSearch']['coverage']['complete'] is True
        assert r2['experimentSearch']['coverage']['seenCount'] == 65
        assert len(r2['experimentSearch']['items']) == 25


def test_b05_record_measurements_contains_lookup_guards_object_details_and_preserves_facts_and_anchor():
    from assistant.application.conversation.Conversation import QueryState
    from assistant.application.qa import ActionGuard
    from assistant.application.query.AgentProtocol import DisplaySpec, GroundedTarget, ObjectDetailsCall

    # 1. Layer 1 retains raw record field dumps without measurement projection columns, multi-field, or segment > 1
    target_exp = GroundedTarget(mode='id', type='experiment', source='user_text', id='12')
    for allowed_call in (
        ObjectDetailsCall(target=target_exp, fields=['records'], recordId='R1'),
        ObjectDetailsCall(target=target_exp, fields=['records', 'name'], recordId='R1', display=DisplaySpec(columns=['value'])),
        ObjectDetailsCall(target=target_exp, fields=['records'], recordId='R1', segment=2, display=DisplaySpec(columns=['value'])),
    ):
        outcome = ActionGuard.check_terminal(allowed_call, '查看实验 12 的记录 R1 原始字段', None, QueryState())
        assert isinstance(outcome, ActionGuard.ExecuteTerminal), outcome

    # 2. End-to-end: model misroutes partial-name record measurement to object_details -> Layer 1 corrects to record_measurements
    #    Turn 1 uses ONLY /api/experiment/view + /api/experiment/summaries (0 detail reads); Turn 2 button click (0 model calls)
    #    returns structured facts, empty-unit columnIssues, and preserves #experiment-records source anchor eligibility.
    def gpcs_b05(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path == '/api/experiment/view' and req.url.params.get('filter') == 'name#SynthRec':
            return httpx.Response(200, json={'items': [
                {'ID': 101, 'name': 'SynthRec Alpha'},
                {'ID': 102, 'name': 'SynthRec Beta'},
            ]})
        if path == '/api/experiment/summaries':
            return httpx.Response(200, json={
                'generation': 'g-b05',
                'items': [
                    {'ID': 101, 'name': 'SynthRec Alpha', 'recordCount': 1},
                    {'ID': 102, 'name': 'SynthRec Beta', 'recordCount': 1},
                ],
            })
        if path == '/api/experiment/detail/101':
            return httpx.Response(200, json={
                'ID': 101,
                'name': 'SynthRec Alpha',
                'methodID': 3,
                'records': [{'ID': 'R1', 'name': 'OD600', 'value': 0.4125, 'unit': '', 'sampleID': 'S1'}],
            })
        return _base_gpcs(req)

    wrong_obj_details = {'action': {
        'kind': 'object_details',
        'target': {'mode': 'name', 'type': 'experiment', 'source': 'user_text', 'value': 'SynthRec', 'match': 'contains'},
        'fields': ['records'],
        'recordId': 'R1',
        'display': {'columns': ['measurementName', 'value', 'unit', 'source']},
    }}
    fixed_rec_meas = {'action': {
        'kind': 'record_measurements',
        'target': {'mode': 'name', 'type': 'experiment', 'source': 'user_text', 'value': 'SynthRec', 'match': 'contains'},
        'recordId': 'R1',
        'display': {'columns': ['measurementName', 'value', 'unit', 'source']},
    }}
    client, gpcs_log, model_log = _make_app(gpcs_b05, [wrong_obj_details, fixed_rec_meas])
    with client:
        client.get('/assistant/capabilities')
        r1 = client.post('/assistant/query', json=dict(
            requestId='b05-1', scopeKey='fixture', locale='zh',
            message='查名称包含 SynthRec 的实验里记录 R1 的测量名称、保存数值、单位和来源，匹配多场先列候选。',
        )).json()
        assert r1['status'] == 'clarification' and len(model_log) == 2
        assert {(c['type'], c['id']) for c in r1['candidates']} == {('experiment', '101'), ('experiment', '102')}
        assert any(p == '/api/experiment/summaries' for p, _ in gpcs_log)
        assert not any(p.startswith('/api/experiment/detail/') for p, _ in gpcs_log)

        cid101 = next(c['candidateId'] for c in r1['candidates'] if c['id'] == '101')
        r2 = client.post('/assistant/query', json=dict(
            requestId='b05-2', scopeKey='fixture', locale='zh',
            conversationId=r1['conversationId'],
            message='选第一个',
            selection={'candidateId': cid101},
        )).json()
        assert r2['status'] == 'answer' and len(model_log) == 2
        assert len(r2['facts']) == 1 and r2['facts'][0]['experimentId'] == '101'
        assert r2['facts'][0]['recordId'] == 'R1' and r2['facts'][0]['value'] == 0.4125
        assert any(ci['column'] == 'unit' and ci['state'] == 'empty' for ci in r2['display']['columnIssues'])
        assert any(s['entityType'] == 'experiment' and s['entityId'] == '101' for s in r2['sources'])


def test_b06_english_drop_remove_direct_and_compound_neutral_context_terms():
    from assistant.application.qa.ActionGuard import _expected_association_scope

    for ctx_msg in (
        'Show experiments linked exclusively via higher-level owning objects (dropping direct links).',
        'List experiments associated via higher-level owning objects, removing direct links.',
        'List experiments associated via a higher-level owning entity, dropping direct links.',
        'List experiments for part 48, dropping direct records.',
        'List experiments for part 48, removing direct associations.',
        'List experiments linked exclusively via higher-level owning entities.',
    ):
        assert _expected_association_scope(ctx_msg) == {'context-records'}, ctx_msg

    for dir_msg in (
        'Show experiments with exclusively direct links (removing higher-level owning objects).',
        'Show experiments with direct-only links, dropping higher-level owning objects.',
        'Show experiments for part 48, dropping any links via higher-level owning objects.',
    ):
        assert _expected_association_scope(dir_msg) == {'direct-records'}, dir_msg

    for union_msg in (
        'List experiments with both direct links and links via higher-level owning objects.',
        'List experiments for part 48 showing experiment ID and higher-level owning object column.',
        'List experiments for part 48 showing experiment ID and higher-level owning entity column.',
        'List experiments for part 48, not exclusively direct records, but also via higher-level owning objects.',
        'List experiments for part 48, not exclusively direct, but also via higher-level contexts.',
        'List experiments for part 48, not solely direct records, also via genetic context.',
    ):
        assert _expected_association_scope(union_msg) is None, union_msg

    for conflict_msg in (
        'For part 48, drop both relationship kinds.',
        'For part 48, remove both association kinds.',
    ):
        assert _expected_association_scope(conflict_msg) == 'conflict', conflict_msg

    # End-to-end 2-turn English scope switch: direct-records -> context-records in 1 model call with columns preserved
    t1_direct = {'action': {
        'kind': 'part_experiments',
        'target': {'mode': 'id', 'type': 'part', 'source': 'user_text', 'id': '48'},
        'relationshipKinds': ['direct-records'],
        'display': {'columns': ['experimentId', 'name', 'source']},
    }}
    t2_switch = {'action': {
        'kind': 'revise_active_query',
        'basis': 'active',
        'relationshipKinds': ['context-records'],
    }}
    client, gpcs_log, model_log = _make_app(_base_gpcs, [t1_direct, t2_switch])
    with client:
        client.get('/assistant/capabilities')
        r1 = client.post('/assistant/query', json=dict(
            requestId='b06-1', scopeKey='fixture', locale='en',
            message='List direct-only experiments for part 48 with experiment ID, name, and source.',
        )).json()
        assert r1['status'] == 'answer' and len(model_log) == 1
        gpcs_log.clear()
        r2 = client.post('/assistant/query', json=dict(
            requestId='b06-2', scopeKey='fixture', locale='en',
            conversationId=r1['conversationId'],
            message='Switch to experiments linked exclusively via higher-level owning objects (dropping direct links), keeping the same columns.',
        )).json()
        assert r2['status'] == 'answer' and len(model_log) == 2
        assert r2['appliedQuery']['relationshipKinds'] == ['context-records']
        assert r2['display']['columns'] == ['experimentId', 'name', 'source']
        assert any(p == '/api/part/48/experiments' and dict(params).get('relation') == 'context' for p, params in gpcs_log)


def test_b07_compound_negated_pagination_passes_one_shot():
    from assistant.application.qa import ActionGuard
    from assistant.application.qa.ActionGuard import _expected_result_range

    for all_msg in (
        '不要分页只看首批',
        '别分批仅列第一页',
        '无需分批仅返回首页',
        '不要分页或只看第一批',
        '不要分页并且只看第一页',
        '别按页只列第 1 页',
        'do not paginate and only return the first batch',
        "don't paginate or show only the first page",
    ):
        assert _expected_result_range(ActionGuard.clean_semantic_text(all_msg)) == 'all', all_msg

    for batch_msg in (
        '不要分页，但先只看第一批',
        'do not paginate, but show only the first page',
    ):
        assert _expected_result_range(ActionGuard.clean_semantic_text(batch_msg)) == 'batch', batch_msg

    # End-to-end 1-shot single-turn execution without range_mismatch retry
    search_reply = {'action': {
        'kind': 'experiment_search',
        'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'YPD', 'scope': 'record'}],
    }}
    client, _, model_log = _make_app(_base_gpcs, [search_reply])
    with client:
        client.get('/assistant/capabilities')
        r1 = client.post('/assistant/query', json=dict(
            requestId='b07-1', scopeKey='fixture', locale='zh',
            message='查记录级条件 Medium = YPD 的实验，不要分页只看首批。',
        )).json()
        assert r1['status'] == 'answer' and len(model_log) == 1


def test_b08_cross_turn_removed_condition_clause_does_not_trigger_potential_dropped_condition():
    from assistant.application.conversation.Conversation import ActiveTask, QueryState
    from assistant.application.qa import ActionGuard
    from assistant.application.query.AgentProtocol import ExperimentSearchCall
    from assistant.application.query.QueryPlan import Condition

    # 1. End-to-end 2-turn Chinese & English condition removal passes in 1 model call (zero potential_dropped_condition)
    t1_two = {'action': {
        'kind': 'experiment_search',
        'conditions': [
            {'field': 'Medium', 'op': 'eq', 'value': 'YPD', 'scope': 'record'},
            {'field': 'Temperature', 'op': 'gte', 'value': 30, 'unit': 'C', 'scope': 'record'},
        ],
    }}
    t2_drop_temp = {'action': {
        'kind': 'revise_active_query',
        'basis': 'active',
        'removeConditions': [{'field': 'Temperature'}],
    }}
    for req_prefix, locale, turn2_msg in (
        ('b08-zh1', 'zh', '去掉温度 >= 30 C 这条限制，保留培养基等于 YPD。'),
        ('b08-zh2', 'zh', '把温度 >= 30 C 删掉，保留培养基 = YPD。'),
        ('b08-en1', 'en', 'Drop Temperature >= 30 C while keeping Medium equals YPD.'),
        ('b08-en2', 'en', 'Remove Temperature >= 30 C and keep Medium = YPD.'),
    ):
        client, _, model_log = _make_app(_base_gpcs, [t1_two, t2_drop_temp])
        with client:
            client.get('/assistant/capabilities')
            r1 = client.post('/assistant/query', json=dict(
                requestId=f'{req_prefix}-1', scopeKey='fixture', locale=locale,
                message='Find experiments with Medium = YPD and Temperature >= 30 C.',
            )).json()
            assert r1['status'] == 'answer' and len(model_log) == 1
            r2 = client.post('/assistant/query', json=dict(
                requestId=f'{req_prefix}-2', scopeKey='fixture', locale=locale,
                conversationId=r1['conversationId'],
                message=turn2_msg,
            )).json()
            assert r2['status'] == 'answer' and len(model_log) == 2

    # 2. Safety retention: unpunctuated conjunctions / replacement / range-bound / >3 conditions MUST NOT be swallowed
    base_conds = (
        Condition(field='Medium', op='eq', value='YPD', scope='record'),
        Condition(field='Temperature', op='gte', value=30, unit='C', scope='record'),
    )
    base_state = QueryState(active_task=ActiveTask(
        status='executed',
        base_call=ExperimentSearchCall(conditions=list(base_conds)),
    ))
    only_medium = ExperimentSearchCall(conditions=[Condition(field='Medium', op='eq', value='YPD', scope='record')])
    for soft_drop_msg in (
        'Remove Temperature >= 30 C and keep Medium = YPD and Time >= 2 h.',
        'Remove Temperature >= 30 C and use Time >= 2 h.',
        'Drop Temperature >= 30 C and switch to Time >= 2 h.',
        'Remove Temperature >= 30 C and apply Time >= 2 h.',
        'Drop Temperature >= 30 C and change pH = 7.',
        '去掉温度 >= 30 C 且要求时间 >= 2 h',
        '去掉温度 >= 30 C 并增加时间 >= 2 h',
        '去掉温度 >= 30 C 只查培养基 = YPD 和时间 >= 2 h',
    ):
        o_missing = ActionGuard.check_terminal(
            only_medium, soft_drop_msg, None, base_state,
            from_incremental=True, base_conditions=base_conds,
        )
        assert isinstance(o_missing, ActionGuard.FeedbackRetry) and 'potential_dropped_condition' in o_missing.issues, soft_drop_msg

    # When the added condition IS emitted alongside the inherited condition, 1-shot passes
    medium_and_time = ExperimentSearchCall(conditions=[
        Condition(field='Medium', op='eq', value='YPD', scope='record'),
        Condition(field='Time', op='gte', value=2, unit='h', scope='record'),
    ])
    o_added_ok = ActionGuard.check_terminal(
        medium_and_time,
        'Remove Temperature >= 30 C and use Time >= 2 h.',
        None,
        base_state,
        from_incremental=True,
        base_conditions=base_conds,
    )
    assert isinstance(o_added_ok, ActionGuard.ExecuteTerminal)

    # Hard Tier 5 (range_bound_dropped) must still catch dropped upper bound after removal phrase
    half_range = ExperimentSearchCall(conditions=[Condition(field='Temperature', op='gte', value=30, unit='C', scope='record')])
    for range_drop_msg in (
        'Remove Medium = YPD and use Temperature 30-37 C.',
        'Drop Medium = YPD and update Temperature to 30-37 C.',
        '去掉 Medium = YPD 并设温度 30-37 C',
        '去掉 Medium = YPD 且要求温度在 30-37 C 之间',
    ):
        o_range = ActionGuard.check_terminal(
            half_range, range_drop_msg, None, base_state,
            from_incremental=True, base_conditions=base_conds,
        )
        assert isinstance(o_range, ActionGuard.FeedbackRetry) and 'range_bound_dropped' in o_range.issues, range_drop_msg

    # Hard Tier 2 (conditions_limit > 3) must still fire when 4 active conditions follow a removal clause
    three_conds = ExperimentSearchCall(conditions=[
        Condition(field='Time', op='gte', value=2, unit='h', scope='record'),
        Condition(field='pH', op='eq', value=7, scope='record'),
        Condition(field='Medium', op='eq', value='YPD', scope='record'),
    ])
    o_limit = ActionGuard.check_terminal(
        three_conds,
        '去掉温度限制且时间 >= 2 h 且 pH = 7 且浓度 >= 5 mM 且培养基 = YPD',
        None,
        base_state,
        from_incremental=True,
        base_conditions=base_conds,
    )
    assert isinstance(o_limit, ActionGuard.FeedbackRetry) and 'conditions_limit' in o_limit.issues

    # Removing a dual-bound English range ("between 30 and 37 C") still strips cleanly without firing range_bound_dropped
    o_drop_between = ActionGuard.check_terminal(
        only_medium,
        'Drop Temperature between 30 and 37 C and keep Medium = YPD.',
        None,
        base_state,
        from_incremental=True,
        base_conditions=base_conds,
    )
    assert isinstance(o_drop_between, ActionGuard.ExecuteTerminal)
