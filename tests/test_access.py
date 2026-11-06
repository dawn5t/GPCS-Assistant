import httpx
from fastapi.testclient import TestClient
from assistant.App import create_app
from assistant.Settings import Settings


def test_shared_access_requires_explicit_confirmation():
    config = Settings(access_mode='shared', scope_confirmed=True, scope_key='fixture-v1', gpcs_url='http://fixture')
    with TestClient(create_app(config,gpcs_transport=httpx.MockTransport(lambda request: httpx.Response(200,json={'items':[]})))) as client:
        response = client.get('/assistant/capabilities')
        assert response.json()['available'] is True
        assert 'HttpOnly' in response.headers['set-cookie']
        assert client.post('/assistant/query', json={'requestId':'r1','scopeKey':'forged','message':'hi'}).status_code == 409
