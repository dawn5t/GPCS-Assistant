"""Public HTTP behavior tests for v2 method_search routing and full/paginated title retrieval."""

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from assistant.App import create_app
from assistant.Settings import Settings


SCOPE = 'v2-method-search-fixture'


def _configured(**changes) -> Settings:
    return Settings(
        access_mode='shared',
        scope_confirmed=True,
        scope_key=SCOPE,
        gpcs_url='http://fixture',
        model_url='http://model/v1',
        model_name='fixture',
        query_orchestrator_mode='v2',
        **changes,
    )


def _model_reply(action: dict) -> httpx.Response:
    return httpx.Response(
        200,
        json={'choices': [{'message': {'content': json.dumps({'action': action}, ensure_ascii=False)}}]},
    )


def _make_method_upstream(count: int, *, prefix: str = '酿酒酵母方法', drift_after: list[bool] | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        if request.url.path == '/api/method/view':
            page_index = int(request.url.params.get('pageIndex', '1'))
            page_size = int(request.url.params.get('pageSize', '20'))
            start = (page_index - 1) * page_size
            end = min(count, start + page_size)
            drifted = bool(drift_after and drift_after[0])
            items = [
                {'ID': i, 'name': f'{prefix} {"变更" if drifted and i == 1 else ""}{i}'}
                for i in range(start + 1, end + 1)
            ]
            return httpx.Response(200, json={'items': items})
        if request.url.path.startswith('/api/method/detail/'):
            identity = int(request.url.path.rsplit('/', 1)[1])
            drifted = bool(drift_after and drift_after[0])
            return httpx.Response(
                200,
                json={
                    'ID': identity,
                    'name': f'{prefix} {"变更" if drifted and identity == 1 else ""}{identity}',
                    'operations': [],
                    'references': [],
                },
            )
        if request.url.path == '/api/experiment/search':
            return httpx.Response(
                200,
                json={
                    'items': [
                        {
                            'experimentId': 10,
                            'name': 'YeastExp',
                            'methodId': 1,
                            'contextIds': [],
                            'recordIds': ['r1'],
                            'conditions': [],
                        },
                    ],
                    'total': 1,
                    'hasMore': False,
                    'nextCursor': None,
                    'generation': 'g1',
                },
            )
        if request.url.path == '/api/context/view':
            flt = request.url.params.get('filter', '')
            items = [{'ID': 9, 'name': 'YeastCtx', 'host': 'Saccharomyces cerevisiae'}] if 'Saccharomyces' in flt else []
            return httpx.Response(200, json={'items': items})
        if request.url.path == '/api/context/detail/9':
            return httpx.Response(200, json={'ID': 9, 'name': 'YeastCtx', 'host': 'Saccharomyces cerevisiae'})
        if request.url.path == '/api/context/9/relationships':
            return httpx.Response(
                200,
                json={
                    'entityType': 'context',
                    'entityID': 9,
                    'kind': 'records',
                    'indexVersion': 'g1',
                    'partial': False,
                    'items': [{'experimentID': 10, 'recordID': 'r1', 'contextID': 9, 'partIDs': []}],
                    'pagination': {'page': 1, 'pageSize': 20, 'total': 1, 'hasMore': False},
                },
            )
        if request.url.path == '/api/experiment/summaries':
            return httpx.Response(
                200,
                json={'items': [{'ID': 10, 'name': 'YeastExp', 'methodID': 1}]},
            )
        if request.url.path == '/api/experiment/detail/10':
            return httpx.Response(
                200,
                json={
                    'ID': 10,
                    'name': 'YeastExp',
                    'methodID': 1,
                    'records': [{'ID': 'r1', 'contextID': 9, 'environment': []}],
                    'globalEnvironment': [],
                },
            )
        return httpx.Response(404)

    return handler


@pytest.mark.parametrize('include_methods', [True, False])
def test_method_catalog_question_steers_stray_experiment_search_to_method_search(include_methods):
    seen_feedback: list[dict] = []

    def model(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode('utf-8'))
        messages = body['messages']
        if len(messages) == 2:
            return _model_reply({
                'kind': 'experiment_search',
                'hosts': [{'value': 'yeast', 'match': 'group'}],
                'conditions': [],
                'includeMethods': include_methods,
            })
        seen_feedback.append(json.loads(messages[-1]['content']))
        return _model_reply({
            'kind': 'method_search',
            'term': '酵母',
            'searchIn': 'title',
            'match': 'contains',
            'resultRange': 'all',
        })

    app = create_app(
        _configured(),
        gpcs_transport=httpx.MockTransport(_make_method_upstream(3)),
        model_transport=httpx.MockTransport(model),
    )
    with TestClient(app) as client:
        client.get('/assistant/capabilities')
        resp = client.post(
            '/assistant/query',
            json={'requestId': 'm1', 'scopeKey': SCOPE, 'message': '酵母的实验方法有哪些？'},
        )
        assert resp.status_code == 200
        answer = resp.json()
        assert answer['status'] == 'answer'
        assert len(seen_feedback) == 1
        assert 'tool_mismatch' in seen_feedback[0]['validationFeedback']
        assert [s['sourceId'] for s in answer['sources']] == ['method:1', 'method:2', 'method:3']
        assert '酿酒酵母方法 1' in answer['summary']


@pytest.mark.parametrize('question', [
    '列出酵母相关的实验及其登记方法',
    '酵母宿主的实验实际用了哪些方法？',
    'List yeast experiments and their registered methods',
    'Which protocols are used in yeast assays?',
])
def test_genuine_experiment_method_discovery_is_not_blocked_by_method_catalog_guard(question):
    calls = [0]

    def model(request: httpx.Request) -> httpx.Response:
        calls[0] += 1
        return _model_reply({
            'kind': 'experiment_search',
            'hosts': [{'value': 'yeast', 'match': 'group'}],
            'conditions': [],
            'includeMethods': True,
            'resultRange': 'all',
        })

    app = create_app(
        _configured(),
        gpcs_transport=httpx.MockTransport(_make_method_upstream(3)),
        model_transport=httpx.MockTransport(model),
    )
    with TestClient(app) as client:
        client.get('/assistant/capabilities')
        resp = client.post(
            '/assistant/query',
            json={'requestId': 'exp1', 'scopeKey': SCOPE, 'message': question},
        )
        assert resp.status_code == 200
        answer = resp.json()
        assert calls[0] == 1
        assert answer['experimentSearch'] is not None
        assert answer['experimentSearch']['items'][0]['experimentId'] == '10'


def test_stubborn_experiment_search_for_method_catalog_converges_cleanly_to_method_clarification():
    def model(request: httpx.Request) -> httpx.Response:
        return _model_reply({
            'kind': 'experiment_search',
            'hosts': [{'value': 'yeast', 'match': 'group'}],
            'conditions': [],
            'includeMethods': True,
        })

    app = create_app(
        _configured(),
        gpcs_transport=httpx.MockTransport(_make_method_upstream(3)),
        model_transport=httpx.MockTransport(model),
    )
    with TestClient(app) as client:
        client.get('/assistant/capabilities')
        resp = client.post(
            '/assistant/query',
            json={'requestId': 'stubborn', 'scopeKey': SCOPE, 'message': '酵母的实验方法有哪些？'},
        )
        assert resp.status_code == 200
        answer = resp.json()
        assert answer['status'] == 'clarification'
        assert '方法' in answer['summary']


def test_v2_method_title_search_all_results_verifies_more_than_eight_in_one_turn():
    def model(request: httpx.Request) -> httpx.Response:
        return _model_reply({
            'kind': 'method_search',
            'term': '酵母',
            'searchIn': 'title',
            'match': 'contains',
            'resultRange': 'all',
        })

    app = create_app(
        _configured(),
        gpcs_transport=httpx.MockTransport(_make_method_upstream(12)),
        model_transport=httpx.MockTransport(model),
    )
    with TestClient(app) as client:
        client.get('/assistant/capabilities')
        resp = client.post(
            '/assistant/query',
            json={'requestId': 'all12', 'scopeKey': SCOPE, 'message': '酵母相关的方法有哪些？'},
        )
        assert resp.status_code == 200
        answer = resp.json()
        assert answer['status'] == 'answer'
        assert len(answer['sources']) == 12
        assert [s['sourceId'] for s in answer['sources']] == [f'method:{i}' for i in range(1, 13)]
        assert answer.get('methodSearch') is None or answer['methodSearch']['nextCursor'] is None


def test_v2_method_title_search_paginates_across_http_budget_with_zero_model_continuation_and_drift_check():
    model_calls = [0]
    drifted = [False]

    def model(request: httpx.Request) -> httpx.Response:
        model_calls[0] += 1
        return _model_reply({
            'kind': 'method_search',
            'term': '酵母',
            'searchIn': 'title',
            'match': 'contains',
            'resultRange': 'all',
        })

    app = create_app(
        _configured(http_limit=20, page_size=20),
        gpcs_transport=httpx.MockTransport(_make_method_upstream(25, drift_after=drifted)),
        model_transport=httpx.MockTransport(model),
    )
    with TestClient(app) as client:
        client.get('/assistant/capabilities')
        first = client.post(
            '/assistant/query',
            json={'requestId': 'page1', 'scopeKey': SCOPE, 'message': '酵母相关的方法有哪些？'},
        )
        assert first.status_code == 200
        body1 = first.json()
        assert body1['status'] == 'partial'
        assert len(body1['sources']) == 17
        assert [s['sourceId'] for s in body1['sources']] == [f'method:{i}' for i in range(1, 18)]
        ms1 = body1['methodSearch']
        assert ms1 is not None
        assert ms1['page'] == 1
        assert ms1['pageSize'] == 17
        assert ms1['total'] == 25
        assert ms1['hasMore'] is True
        assert ms1['generation']
        assert ms1['nextCursor']

        second = client.post(
            '/assistant/query',
            json={
                'requestId': 'page2',
                'scopeKey': SCOPE,
                'conversationId': body1['conversationId'],
                'message': '酵母相关的方法有哪些？',
                'pageCursor': ms1['nextCursor'],
            },
        )
        assert second.status_code == 200
        body2 = second.json()
        assert model_calls[0] == 1
        assert body2['status'] == 'answer'
        assert len(body2['sources']) == 8
        assert [s['sourceId'] for s in body2['sources']] == [f'method:{i}' for i in range(18, 26)]
        assert body2['methodSearch']['page'] == 2
        assert body2['methodSearch']['hasMore'] is False
        assert body2['methodSearch']['nextCursor'] is None

        # Start another search and verify catalog drift raises 409 search_changed
        fresh = client.post(
            '/assistant/query',
            json={'requestId': 'drift1', 'scopeKey': SCOPE, 'message': '酵母相关的方法有哪些？'},
        ).json()
        drifted[0] = True
        conflict = client.post(
            '/assistant/query',
            json={
                'requestId': 'drift2',
                'scopeKey': SCOPE,
                'conversationId': fresh['conversationId'],
                'message': '酵母相关的方法有哪些？',
                'pageCursor': fresh['methodSearch']['nextCursor'],
            },
        )
        assert conflict.status_code == 409
        assert conflict.json()['code'] == 'search_changed'
        assert '方法' in conflict.json()['message']
        # Reusing the cleared cursor after search_changed returns 409 page_expired
        reused = client.post(
            '/assistant/query',
            json={
                'requestId': 'drift3',
                'scopeKey': SCOPE,
                'conversationId': fresh['conversationId'],
                'message': '酵母相关的方法有哪些？',
                'pageCursor': fresh['methodSearch']['nextCursor'],
            },
        )
        assert reused.status_code == 409
        assert reused.json()['code'] == 'page_expired'


def test_v2_method_title_search_incomplete_catalog_emits_no_dead_cursor():
    def model(request: httpx.Request) -> httpx.Response:
        return _model_reply({
            'kind': 'method_search',
            'term': '酵母',
            'searchIn': 'title',
            'match': 'contains',
            'resultRange': 'all',
        })

    # name_search_pages=1, page_size=10 with 10 items => search.complete is False,
    # yet all 10 fetched matches are verified in Turn 1 (no dead cursor).
    app = create_app(
        _configured(name_search_pages=1, page_size=10, http_limit=20),
        gpcs_transport=httpx.MockTransport(_make_method_upstream(10)),
        model_transport=httpx.MockTransport(model),
    )
    with TestClient(app) as client:
        client.get('/assistant/capabilities')
        resp = client.post(
            '/assistant/query',
            json={'requestId': 'incomp', 'scopeKey': SCOPE, 'message': '酵母相关的方法有哪些？'},
        )
        assert resp.status_code == 200
        answer = resp.json()
        assert answer['status'] == 'partial'
        assert len(answer['sources']) == 10
        assert any(n['code'] == 'name_search_partial' for n in answer['notices'])
        assert answer.get('methodSearch') is None or answer['methodSearch']['nextCursor'] is None


def test_v2_method_title_search_zero_remaining_budget_returns_tool_budget_422():
    def model(request: httpx.Request) -> httpx.Response:
        return _model_reply({
            'kind': 'method_search',
            'term': '酵母',
            'searchIn': 'title',
            'match': 'contains',
            'resultRange': 'all',
        })

    # http_limit=2: 1 probe + 1 /method/view = 2 calls -> 0 remaining to verify 3 methods.
    app = create_app(
        _configured(http_limit=2),
        gpcs_transport=httpx.MockTransport(_make_method_upstream(3)),
        model_transport=httpx.MockTransport(model),
    )
    with TestClient(app) as client:
        client.get('/assistant/capabilities')
        resp = client.post(
            '/assistant/query',
            json={'requestId': 'budget0', 'scopeKey': SCOPE, 'message': '酵母相关的方法有哪些？'},
        )
        assert resp.status_code == 422
        assert resp.json()['code'] == 'tool_budget'


def test_v2_method_title_search_explicit_batch_keeps_candidate_limit():
    def model(request: httpx.Request) -> httpx.Response:
        return _model_reply({
            'kind': 'method_search',
            'term': '酵母',
            'searchIn': 'title',
            'match': 'contains',
            'resultRange': 'batch',
        })

    app = create_app(
        _configured(),
        gpcs_transport=httpx.MockTransport(_make_method_upstream(12)),
        model_transport=httpx.MockTransport(model),
    )
    with TestClient(app) as client:
        client.get('/assistant/capabilities')
        resp = client.post(
            '/assistant/query',
            json={'requestId': 'batch8', 'scopeKey': SCOPE, 'message': '先看第一批酵母相关的方法'},
        )
        assert resp.status_code == 200
        answer = resp.json()
        assert answer['status'] == 'partial'
        assert len(answer['sources']) == 8
