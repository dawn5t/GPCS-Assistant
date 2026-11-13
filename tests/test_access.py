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


def test_browser_context_headers_never_override_server_shared_authorization():
    seen=[]
    def upstream(request):
        seen.append(request.headers.get('authorization'))
        return httpx.Response(200,json={'items':[]})
    config=Settings(access_mode='shared',scope_confirmed=True,scope_key='fixture-v1',
                    gpcs_url='http://fixture',gpcs_authorization='Context server-shared')
    with TestClient(create_app(config,gpcs_transport=httpx.MockTransport(upstream))) as client:
        client.headers.update({'Authorization':'Context forged-private','Context':'forged-private',
                               'X-User-ID':'administrator','X-Scope-Key':'forged-private'})
        assert client.get('/assistant/capabilities').json()['scopeKey']=='fixture-v1'
        response=client.post('/assistant/query',json={'requestId':'shared','scopeKey':'fixture-v1','message':'你好'})
        assert response.status_code==200
        assert seen and set(seen)=={'Context server-shared'}


def test_authenticated_mode_remains_closed_for_all_data_routes_despite_browser_claims():
    def forbidden(request):
        raise AssertionError('Unresolved authenticated access must not read GPCS')
    config=Settings(access_mode='authenticated',scope_confirmed=True,scope_key='private',gpcs_url='http://fixture')
    with TestClient(create_app(config,gpcs_transport=httpx.MockTransport(forbidden))) as client:
        client.headers.update({'Authorization':'Context private','X-User-ID':'trusted-looking'})
        assert client.get('/assistant/capabilities').json()['available'] is False
        responses=[
            client.post('/assistant/query',json={'requestId':'query','scopeKey':'private','message':'查看实验7'}),
            client.get('/assistant/conversations',params={'scopeKey':'private'}),
            client.get('/assistant/conversations/foreign',params={'scopeKey':'private'}),
            client.delete('/assistant/conversations/foreign',params={'scopeKey':'private'}),
        ]
        for response in responses:
            assert response.status_code==503
            assert response.json()['code']=='scope_unresolved'
            assert set(response.json())=={'requestId','code','message'}
