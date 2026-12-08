"""Regression tests for stateless experiment pagination continuation."""

from dataclasses import asdict
import json
import httpx
from fastapi.testclient import TestClient

from ModelReplies import model_content
from assistant.App import create_app
from assistant.Settings import Settings
from assistant.application.query.Pagination import SearchPageState
from assistant.application.query.QueryPlan import ExperimentSearch, SearchCondition


def _config() -> Settings:
    return Settings(
        access_mode='shared',
        scope_confirmed=True,
        scope_key='fixture',
        query_orchestrator_mode='legacy',
        gpcs_url='http://fixture',
        model_url='http://model/v1',
        model_name='fixture',
    )


def _search_plan(*, result_range: str = 'all', include_methods: bool = True) -> dict:
    return {
        'action': {
            'tool': 'experiment_search',
            'hosts': [],
            'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'YPD', 'scope': 'record'}],
            'resultRange': result_range,
            'includeMethods': include_methods,
        },
        'presentation': {'columns': []},
        'requirements': [
            {'quote': '培养基是 YPD', 'role': 'filter', 'path': 'action.conditions[0].value'},
        ],
    }


def test_search_page_state_is_json_serializable():
    state = SearchPageState(
        token='tok-1',
        search=ExperimentSearch(
            hosts=['Saccharomyces cerevisiae'],
            conditions=[SearchCondition('Medium', '=', 'YPD', 'record', None, '培养基')],
            methods=True,
            host_groups=False,
        ),
        cursor='c-1',
        generation='g-1',
        query_id='q-1',
        total=5,
        seen_count=2,
        last_id=10,
    )
    encoded = json.dumps(asdict(state), ensure_ascii=False)
    decoded = json.loads(encoded)
    assert decoded['token'] == 'tok-1'
    assert decoded['search']['methods'] is True


def test_all_results_page2_interruption_preserves_cursor_and_methods():
    search_calls = 0

    def upstream(request):
        nonlocal search_calls
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        if request.url.path == '/api/experiment/search':
            search_calls += 1
            if search_calls == 2:
                return httpx.Response(503)
            page = 2 if request.url.params.get('cursor') else 1
            return httpx.Response(200, json={
                'items': [{
                    'experimentId': page,
                    'name': f'Exp {page}',
                    'methodId': page + 10,
                    'contextIds': [],
                    'recordIds': ['r1'],
                    'conditions': [{'name': 'Medium', 'value': 'YPD', 'unit': '', 'scope': 'record', 'recordId': 'r1'}],
                }],
                'total': 2,
                'hasMore': page == 1,
                'nextCursor': 'upstream-next' if page == 1 else None,
                'generation': 'version1',
            })
        if request.url.path.startswith('/api/method/detail/'):
            identity = int(request.url.path.rsplit('/', 1)[1])
            return httpx.Response(200, json={'ID': identity, 'name': f'Method {identity}', 'operations': []})
        return httpx.Response(404)

    def model(request):
        proposal = _search_plan(result_range='all', include_methods=True)
        return httpx.Response(200, json={'choices': [{'message': {'content': model_content(request, proposal)}, 'finish_reason': 'stop'}]})

    with TestClient(create_app(_config(), gpcs_transport=httpx.MockTransport(upstream), model_transport=httpx.MockTransport(model))) as client:
        client.get('/assistant/capabilities')
        first = client.post('/assistant/query', json={
            'requestId': 'all-1',
            'scopeKey': 'fixture',
            'message': '找全部培养基是 YPD 的实验及登记方法',
        }).json()
        assert first['status'] == 'partial'
        assert first['experimentSearch']['methodsRequested'] is True
        token = first['experimentSearch']['coverage']['nextCursor']
        assert token
        second = client.post('/assistant/query', json={
            'requestId': 'all-2',
            'scopeKey': 'fixture',
            'conversationId': first['conversationId'],
            'message': '下一页',
            'pageCursor': token,
        }).json()
        assert second['status'] == 'answer'
        assert second['experimentSearch']['methodsRequested'] is True
        assert second['experimentSearch']['methodsCoverage'] == {'requested': 1, 'verified': 1, 'complete': True}
        assert [item['experimentId'] for item in second['experimentSearch']['items']] == ['2']


def test_search_changed_on_continuation_clears_live_session_cursor():
    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        if request.url.path == '/api/experiment/search':
            if request.url.params.get('cursor'):
                return httpx.Response(409)
            return httpx.Response(200, json={
                'items': [{
                    'experimentId': 1,
                    'name': 'Exp 1',
                    'methodId': None,
                    'contextIds': [],
                    'recordIds': ['r1'],
                    'conditions': [{'name': 'Medium', 'value': 'YPD', 'unit': '', 'scope': 'record', 'recordId': 'r1'}],
                }],
                'total': 2,
                'hasMore': True,
                'nextCursor': 'upstream-next',
                'generation': 'version1',
            })
        return httpx.Response(404)

    def model(request):
        proposal = _search_plan(result_range='batch', include_methods=False)
        return httpx.Response(200, json={'choices': [{'message': {'content': model_content(request, proposal)}, 'finish_reason': 'stop'}]})

    with TestClient(create_app(_config(), gpcs_transport=httpx.MockTransport(upstream), model_transport=httpx.MockTransport(model))) as client:
        client.get('/assistant/capabilities')
        first = client.post('/assistant/query', json={
            'requestId': 'chg-1',
            'scopeKey': 'fixture',
            'message': '找培养基是 YPD 的实验',
        }).json()
        token = first['experimentSearch']['coverage']['nextCursor']
        assert token
        changed = client.post('/assistant/query', json={
            'requestId': 'chg-2',
            'scopeKey': 'fixture',
            'conversationId': first['conversationId'],
            'message': '下一页',
            'pageCursor': token,
        })
        assert changed.status_code == 409 and changed.json()['code'] == 'search_changed'
        stale = client.post('/assistant/query', json={
            'requestId': 'chg-3',
            'scopeKey': 'fixture',
            'conversationId': first['conversationId'],
            'message': '下一页',
            'pageCursor': token,
        })
        assert stale.status_code == 409 and stale.json()['code'] == 'page_expired'
