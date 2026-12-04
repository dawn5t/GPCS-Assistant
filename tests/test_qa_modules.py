"""Behavioral unit tests for qa TargetResolution, Continuation, and Validation modules."""
import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from assistant.App import create_app
from assistant.Settings import Settings
from assistant.application.conversation.Conversation import PendingQuery, QueryState
from assistant.application.conversation.Reply import ReplyOptions
from assistant.application.qa import Continuation, TargetResolution
from assistant.application.qa.Validation import validate_plan
from assistant.application.query.Pagination import SearchPageState
from assistant.application.query.QueryPlan import (
    CatalogAction,
    ExperimentSearch,
    MethodAction,
    NameRef,
    ObjectAction,
    Presentation,
    QueryPlan,
    Requirement,
    SearchAction,
    SearchCondition,
    Target,
)
from assistant.application.query.Retrieval import empty_result
from assistant.contracts.Contracts import Query, Selection
from assistant.contracts.Failure import Failure
from assistant.infrastructure.GPCSClient import GPCS
from assistant.infrastructure.ModelClient import Model


def _settings(**overrides) -> Settings:
    base = dict(
        access_mode='shared',
        scope_confirmed=True,
        scope_key='fixture',
        gpcs_url='http://fixture',
        model_url='http://model/v1',
        model_name='fixture',
    )
    base.update(overrides)
    return Settings(**base)


def _gpcs(handler, **overrides) -> GPCS:
    cfg = _settings(**overrides)
    return GPCS(cfg, httpx.MockTransport(handler), asyncio.Semaphore(cfg.gpcs_concurrency))


def _model(handler=None) -> Model:
    cfg = _settings()
    transport = httpx.MockTransport(handler or (lambda req: httpx.Response(500)))
    return Model(cfg, transport, deadline=10**9, request_id='req-1')


def _query(message: str = 'hello', **fields) -> Query:
    return Query(requestId='req-1', scopeKey='fixture', locale='zh', message=message, **fields)


def _part_plan(part_id: str = '7') -> QueryPlan:
    return QueryPlan(
        action=ObjectAction(tool='part_experiments', target=Target(mode='id', type='part', id=part_id)),
        presentation=Presentation(columns=['experimentId']),
    )


def test_resolve_selection_handles_page_cursor_missing_pending_and_ordinal_bounds():
    session = QueryState()
    body_select = _query('选第一个', selection=Selection(candidateId='missing'))
    result = empty_result(body_select, 'cid-1')
    result.update(answerLanguage='zh', responseStyle='default')

    # Explicit selection with no active pending choice raises 422.
    with pytest.raises(Failure) as exc_info:
        asyncio.run(TargetResolution.resolve_selection(body_select, _model(), result, session, None))
    assert exc_info.value.status == 422 and exc_info.value.code == 'invalid_request'

    # Offer two candidates with a bound plan.
    plan = _part_plan('84')
    plan.action.chooseRelated = 'experiment'
    TargetResolution.offer_choice(
        result,
        session,
        '查 DupPart',
        'part_experiments',
        [{'type': 'part', 'id': '84', 'name': 'DupPart'}, {'type': 'part', 'id': '85', 'name': 'DupPart'}],
        plan=plan,
    )
    assert session.pending is not None
    candidate_ids = list(session.pending.candidates)

    # Defensive guard: pageCursor short-circuits selection resolution even if session.pending exists.
    body_cursor = _query('下一页', conversationId='cid-1', pageCursor='tok-1')
    cursor_result = empty_result(body_cursor, 'cid-1')
    cursor_result.update(answerLanguage='zh', responseStyle='default')
    assert asyncio.run(TargetResolution.resolve_selection(body_cursor, _model(), cursor_result, session, None)) is None

    # Out-of-range ordinal returns SelectionClarified, keeps session.pending intact, and re-emits candidates.
    body_oob = _query('第3个')
    oob_result = empty_result(body_oob, 'cid-1')
    oob_result.update(answerLanguage='en', responseStyle='default')
    oob = asyncio.run(TargetResolution.resolve_selection(body_oob, _model(), oob_result, session, None))
    assert isinstance(oob, TargetResolution.SelectionClarified)
    assert oob_result['status'] == 'clarification'
    assert oob_result['answerLanguage'] == 'zh'
    assert [c['candidateId'] for c in oob_result['candidates']] == candidate_ids
    assert session.pending is not None

    # Valid natural ordinal selects candidate, clears chooseRelated, and records attempting_plan.
    body_pick = _query('第二个')
    pick_result = empty_result(body_pick, 'cid-1')
    pick_result.update(answerLanguage='zh', responseStyle='default')
    selected = asyncio.run(TargetResolution.resolve_selection(body_pick, _model(), pick_result, session, None))
    assert isinstance(selected, TargetResolution.SelectedTarget)
    assert selected.obj['id'] == '85'
    assert selected.proposal.action.chooseRelated is None
    assert session.attempting_plan is not None and session.attempting_plan.bound_target == selected.obj


def test_resolve_name_returns_distinct_outcomes_and_catches_search_failures():
    def upstream(request: httpx.Request) -> httpx.Response:
        flt = request.url.params.get('filter', '')
        if request.url.path == '/api/part/view':
            if 'UniquePart' in flt:
                return httpx.Response(200, json={'items': [{'ID': 11, 'name': 'UniquePart'}]})
            if 'DupPart' in flt:
                return httpx.Response(200, json={'items': [
                    {'ID': 11, 'name': 'DupPart'},
                    {'ID': 12, 'name': 'DupPart'},
                ]})
        if request.url.path in ('/api/part/detail/11', '/api/part/detail/12'):
            pid = int(request.url.path.rsplit('/', 1)[-1])
            return httpx.Response(200, json={'ID': pid, 'name': 'DupPart'})
        return httpx.Response(404, json={'detail': 'Not Found'})

    gpcs = _gpcs(upstream)
    body = _query('查 UniquePart')
    plan = _part_plan('11')

    # Unique match resolves directly without touching session.pending.
    session = QueryState()
    result = empty_result(body, 'cid-1')
    result.update(answerLanguage='zh', responseStyle='default')
    resolved = asyncio.run(TargetResolution.resolve_name(
        gpcs, result, session, body.message, 'part_experiments',
        NameRef(type='part', name='UniquePart'), candidate_limit=5, proposal=plan,
    ))
    assert resolved == TargetResolution.NameResolution(
        obj={'type': 'part', 'id': '11', 'name': 'UniquePart'},
        offered_choice=False,
    )
    assert session.pending is None

    # Duplicate match offers choice, attaches plan, and marks offered_choice=True.
    dup_session = QueryState()
    dup_result = empty_result(body, 'cid-1')
    dup_result.update(answerLanguage='zh', responseStyle='default')
    dup = asyncio.run(TargetResolution.resolve_name(
        gpcs, dup_result, dup_session, '查 DupPart', 'part_experiments',
        NameRef(type='part', name='DupPart'), candidate_limit=5, proposal=plan,
    ))
    assert dup == TargetResolution.NameResolution(obj=None, offered_choice=True)
    assert dup_session.pending is not None and dup_session.pending.plan is plan
    assert {c['id'] for c in dup_result['candidates']} == {'11', '12'}

    # Invalid search name symbols caught internally -> clarification, offered_choice=False, session.pending stays None.
    bad_session = QueryState()
    bad_result = empty_result(body, 'cid-1')
    bad_result.update(answerLanguage='en', responseStyle='default')
    bad = asyncio.run(TargetResolution.resolve_name(
        gpcs, bad_result, bad_session, '查 A=B', 'part_experiments',
        NameRef(type='part', name='A=B'), candidate_limit=5, proposal=plan,
    ))
    assert bad == TargetResolution.NameResolution(obj=None, offered_choice=False)
    assert bad_result['status'] == 'clarification'
    assert 'typed object ID' in bad_result['summary']
    assert bad_session.pending is None


def test_record_measurements_duplicate_name_does_not_conflict_with_clarification():
    def upstream(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        if path == '/api/experiment/view':
            return httpx.Response(200, json={'items': [
                {'ID': 77, 'name': 'Shared Run'},
                {'ID': 78, 'name': 'Shared Run'},
            ]})
        if path == '/api/experiment/summaries':
            return httpx.Response(200, json={'generation': 'g1', 'items': [
                {'ID': 77, 'name': 'Shared Run', 'recordCount': 1},
                {'ID': 78, 'name': 'Shared Run', 'recordCount': 1},
            ]})
        if path == '/api/experiment/detail/78':
            return httpx.Response(200, json={
                'ID': 78,
                'name': 'Shared Run',
                'records': [{'ID': 'QA-2_5', 'name': 'Readout', 'value': 3.5, 'unit': 'AU'}],
            })
        return httpx.Response(404, json={'detail': 'Not Found'})

    q1 = '查实验“Shared Run”里记录 QA-2_5 的测量值。'
    p1 = {
        'action': {
            'tool': 'record_measurements',
            'target': {'mode': 'name', 'type': 'experiment', 'value': 'Shared Run', 'match': 'exact'},
            'recordId': 'QA-2_5',
        },
        'targetQuote': 'Shared Run',
    }
    model_calls: list[dict] = []

    def model(request: httpx.Request) -> httpx.Response:
        payload = json.loads(json.loads(request.content)['messages'][-1]['content'])
        model_calls.append(payload)
        return httpx.Response(200, json={'choices': [
            {'message': {'content': json.dumps(p1)}, 'finish_reason': 'stop'},
        ]})

    cfg = _settings(query_orchestrator_mode='v2')
    with TestClient(create_app(cfg, gpcs_transport=httpx.MockTransport(upstream),
                               model_transport=httpx.MockTransport(model))) as client:
        client.get('/assistant/capabilities')
        r1 = client.post('/assistant/query', json={
            'requestId': 'rm-1', 'scopeKey': 'fixture', 'locale': 'zh', 'message': q1,
        })
        assert r1.status_code == 200
        a1 = r1.json()
        assert a1['status'] == 'clarification'
        assert {c['id'] for c in a1['candidates']} == {'77', '78'}
        choice_78 = next(c['candidateId'] for c in a1['candidates'] if c['id'] == '78')

        # Selecting candidate 78 executes directly without stale clarification interference or extra model calls.
        r2 = client.post('/assistant/query', json={
            'requestId': 'rm-2', 'scopeKey': 'fixture', 'locale': 'zh',
            'conversationId': a1['conversationId'], 'message': '选 78',
            'selection': {'candidateId': choice_78},
        })
        assert r2.status_code == 200
        a2 = r2.json()
        assert a2['status'] == 'answer'
        assert [(f['recordId'], f['value']) for f in a2['facts']] == [('QA-2_5', 3.5)]
        assert len(model_calls) == 1

    # Also verify v2 natural-language selection sees pendingTask.kind == 'candidate_choice' (not stale clarification).
    seen_pending_tasks: list[dict | None] = []

    def nl_model(request: httpx.Request) -> httpx.Response:
        payload = json.loads(json.loads(request.content)['messages'][-1]['content'])
        if payload['message'] == q1:
            reply = p1
        else:
            seen_pending_tasks.append(payload.get('pendingTask'))
            cid = payload['currentCandidates'][0]['candidateId']
            reply = {
                'candidateId': cid,
                'continuation': 'clarification',
                'action': {
                    'tool': 'record_measurements',
                    'target': {'mode': 'id', 'type': 'experiment', 'id': '78'},
                    'recordId': 'QA-2_5',
                },
            }
        return httpx.Response(200, json={'choices': [
            {'message': {'content': json.dumps(reply)}, 'finish_reason': 'stop'},
        ]})

    with TestClient(create_app(cfg, gpcs_transport=httpx.MockTransport(upstream),
                               model_transport=httpx.MockTransport(nl_model))) as client2:
        client2.get('/assistant/capabilities')
        w1 = client2.post('/assistant/query', json={
            'requestId': 'rm-nl-1', 'scopeKey': 'fixture', 'locale': 'zh', 'message': q1,
        }).json()
        assert w1['status'] == 'clarification' and {c['id'] for c in w1['candidates']} == {'77', '78'}
        w2 = client2.post('/assistant/query', json={
            'requestId': 'rm-nl-2', 'scopeKey': 'fixture', 'locale': 'zh',
            'conversationId': w1['conversationId'], 'message': '选 78',
        }).json()
        assert w2['status'] == 'answer'
        assert seen_pending_tasks and seen_pending_tasks[0]['kind'] == 'candidate_choice'
        assert [(f['recordId'], f['value']) for f in w2['facts']] == [('QA-2_5', 3.5)]


def test_continuation_resume_experiment_search_and_page_savers():
    # 1. Missing or mismatched cursor raises 409 page_expired.
    session = QueryState()
    body = _query('下一页', conversationId='cid-1', pageCursor='stale-token')
    result = empty_result(body, 'cid-1')
    result.update(answerLanguage='zh', responseStyle='default')
    with pytest.raises(Failure) as exc_info:
        asyncio.run(Continuation.resume_page(_gpcs(lambda req: httpx.Response(200)), body, result, session, None, max_state_bytes=4096))
    assert exc_info.value.status == 409 and exc_info.value.code == 'page_expired'

    # 2. Experiment search resume updates token, display, appliedQuery, and clears pending_page on 409.
    search_plan = QueryPlan(
        action=SearchAction(
            tool='experiment_search',
            conditions=[{'field': 'Medium', 'op': 'eq', 'value': 'LB', 'scope': 'record'}],
        ),
        presentation=Presentation(columns=['experimentId', 'DOI']),
    )
    state = SearchPageState(
        token='tok-1',
        search=ExperimentSearch(
            hosts=[],
            conditions=[SearchCondition('Medium', '=', 'LB', 'record', None, 'Medium')],
            methods=False,
        ),
        cursor='c-page-2',
        generation='g1',
        query_id='req-0',
        total=2,
        seen_count=1,
        last_id=10,
    )
    session.pending_page = PendingQuery('tok-1', search_plan, ReplyOptions(language='en', style='default'), 'experiment_search', state, query_id='req-0')

    def search_upstream(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/api/experiment/search':
            return httpx.Response(200, json={
                'items': [{'experimentId': 11, 'name': 'Exp 11', 'methodId': None, 'contextIds': [],
                           'recordIds': ['r1'], 'conditions': []}],
                'total': 2, 'hasMore': False, 'nextCursor': None, 'generation': 'g1',
                'conditionFieldChecks': [{'field': 'Medium', 'state': 'present'}],
            })
        return httpx.Response(404)

    body_ok = _query('next', conversationId='cid-1', pageCursor='tok-1')
    res_ok = empty_result(body_ok, 'cid-1')
    outcome = asyncio.run(Continuation.resume_page(_gpcs(search_upstream), body_ok, res_ok, session, None, max_state_bytes=4096))
    assert isinstance(outcome, Continuation.ContinuedSearch)
    assert session.pending_page is None
    assert res_ok['answerLanguage'] == 'en'
    assert res_ok['display']['unavailableColumns'] == ['DOI']
    assert res_ok['appliedQuery']['conditions'][0]['field'] == 'Medium'

    # 3. save_fields_page unconditionally pops _continuationGeneration even when visibleFields is None.
    field_plan = QueryPlan(
        action=ObjectAction(tool='object_details', target=Target(mode='name', type='part', value='P1'), fields=['sequence'], segment=1),
    )
    res_empty_fields = {'_continuationGeneration': 'sig-1', 'visibleFields': None}
    Continuation.save_fields_page(session, res_empty_fields, field_plan, ReplyOptions(), {'type': 'part', 'id': '7'}, 'q-1')
    assert '_continuationGeneration' not in res_empty_fields
    assert session.pending_page is None

    res_more_fields = {'_continuationGeneration': 'sig-2', 'visibleFields': {'page': 1, 'pageCount': 2}}
    Continuation.save_fields_page(session, res_more_fields, field_plan, ReplyOptions(), {'type': 'part', 'id': '7'}, 'q-1')
    assert '_continuationGeneration' not in res_more_fields
    assert session.pending_page is not None
    assert session.pending_page.kind == 'fields'
    assert session.pending_page.plan.action.segment == 2
    assert session.pending_page.plan.action.target == Target(mode='id', type='part', id='7')
    assert res_more_fields['visibleFields']['nextCursor'] == session.pending_page.token

    # 4. save_method_search_page safely handles None and saves next cursor when hasMore=True.
    method_plan = QueryPlan(action=MethodAction(tool='method_search', term='PCR', searchIn='body', match='contains', page=1))
    res_none_method = {'methodSearch': None}
    Continuation.save_method_search_page(session, res_none_method, method_plan, ReplyOptions(), 'q-2')
    assert session.pending_page is None

    res_more_method = {'methodSearch': {'hasMore': True, 'generation': 'm-g1'}}
    Continuation.save_method_search_page(session, res_more_method, method_plan, ReplyOptions(), 'q-2')
    assert session.pending_page is not None and session.pending_page.plan.action.page == 2
    assert res_more_method['methodSearch']['nextCursor'] == session.pending_page.token

    # 5. enforce_continuation_limit clears pending_page and nextCursor on byte budget overflow.
    overflow_result = {
        'answerLanguage': 'en',
        'status': 'answer',
        'notices': [],
        'methodSearch': {'nextCursor': session.pending_page.token},
    }
    Continuation.enforce_continuation_limit(session, overflow_result, max_state_bytes=1)
    assert session.pending_page is None
    assert overflow_result['methodSearch']['nextCursor'] is None
    assert overflow_result['status'] == 'partial'
    assert any(item['code'] == 'continuation_limit' for item in overflow_result['notices'])


def test_validate_plan_checks_raw_quotes_before_stripping_format_examples():
    # Quote inside a format example is checked against raw message, while action target uses cleaned message.
    question = '查看元件 84 的关联实验，格式示例：仅列编号。'
    plan = QueryPlan(
        action=ObjectAction(tool='part_experiments', target=Target(mode='id', type='part', id='84')),
        presentation=Presentation(columns=['experimentId']),
        requirements=[
            Requirement(quote='元件 84', role='target', path='action.target'),
            Requirement(quote='仅列编号', role='presentation', path='presentation.columns'),
        ],
    )
    repair_fields: set[str] = set()
    assert validate_plan(plan, question, repair_fields=repair_fields) == []

    # Method and catalog sub-validators continue rejecting unsupported modes and missing evidence.
    bad_method = QueryPlan(action=MethodAction(tool='method_search', term='PCR', searchIn='body', match='exact'))
    assert any('Exact method-body matching' in err for err in validate_plan(bad_method, 'PCR', repair_fields=set()))

    bad_catalog = QueryPlan(action=CatalogAction(tool='catalog_search', kind='part', field='name', operator='#', value='Absent'))
    assert any('Catalog value lacks question evidence' in err for err in validate_plan(bad_catalog, '列出元件', repair_fields=set()))
