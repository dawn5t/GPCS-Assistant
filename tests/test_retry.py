import httpx
from fastapi.testclient import TestClient
from LegacyPlanning import planned_app
from assistant.App import create_app
from test_query import configured, fixture


def test_failed_first_probe_returns_a_retryable_conversation_and_retries_once():
    failed = False
    details = []

    def upstream(request):
        if failed:
            return httpx.Response(503)
        if request.url.path == '/api/experiment/detail/7':
            details.append(request.url.path)
        return fixture(request)

    with TestClient(planned_app(create_app, configured(), gpcs_transport=httpx.MockTransport(upstream))) as client:
        client.get('/assistant/capabilities')
        body = {'scopeKey': 'fixture-v1', 'requestId': 'first', 'message': '查看测量与条件',
                'pageObject': {'type': 'experiment', 'id': '7'}}
        failed = True
        error = client.post('/assistant/query', json=body)
        assert error.status_code == 503
        assert error.json()['retryable'] is True
        assert details == []
        failed = False
        retry = dict(body, requestId='second', conversationId=error.json()['conversationId'])
        result = client.post('/assistant/query', json=retry).json()
        assert result['sources'][0]['entityId'] == '7'
        assert len(details) == 1
        assert client.post('/assistant/query', json=retry).json() == result


def test_cache_verification_retries_same_request_and_cached_failure_checks_permission():
    probe_status = 200
    detail_status = 200

    def upstream(request):
        if request.url.path == '/api/part/view' and probe_status != 200:
            return httpx.Response(probe_status)
        if request.url.path.endswith('/detail/7') and detail_status != 200:
            return httpx.Response(detail_status)
        return fixture(request)

    with TestClient(planned_app(create_app, configured(), gpcs_transport=httpx.MockTransport(upstream))) as client:
        client.get('/assistant/capabilities')
        body = {'scopeKey': 'fixture-v1', 'requestId': 'a1', 'message': '查看测量与条件',
                'pageObject': {'type': 'experiment', 'id': '7'}}
        answer = client.post('/assistant/query', json=body).json()
        body['conversationId'] = answer['conversationId']
        detail_status = 503
        unavailable = client.post('/assistant/query', json=body)
        assert unavailable.status_code == 503
        assert unavailable.json()['recoverRequest'] is True
        detail_status = 200
        assert client.post('/assistant/query', json=body).json() == answer
        body['requestId'] = 'b2'
        probe_status = 503
        assert client.post('/assistant/query', json=body).json()['retryable'] is True
        probe_status = 403
        denial = client.post('/assistant/query', json=body)
        assert denial.status_code == 403
        assert 'retryable' not in denial.json()
        probe_status = 200
        assert client.post('/assistant/query', json=body).json()['code'] == 'conversation_expired'


def test_fixed_read_limit_does_not_offer_another_identical_attempt():
    with TestClient(planned_app(create_app, configured(http_limit=1),
                                gpcs_transport=httpx.MockTransport(fixture))) as client:
        client.get('/assistant/capabilities')
        response = client.post('/assistant/query', json={
            'scopeKey': 'fixture-v1', 'requestId': 'limited', 'message': '查看测量与条件',
            'pageObject': {'type': 'experiment', 'id': '7'},
        })
        assert response.status_code == 422
        assert response.json()['code'] == 'tool_budget'
        assert 'retryable' not in response.json()
