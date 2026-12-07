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
from assistant.application.qa.PromptBuilder import MAX_DYNAMIC_CONTEXT_CHARS, apply_dynamic_budget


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
    apply_dynamic_budget(dynamic, limit=MAX_DYNAMIC_CONTEXT_CHARS)
    assert len(json.dumps(dynamic, ensure_ascii=False, separators=(',', ':'))) <= MAX_DYNAMIC_CONTEXT_CHARS
    assert dynamic['activeTask']['baseCall']['recordId'] == 'A7|run-2'
