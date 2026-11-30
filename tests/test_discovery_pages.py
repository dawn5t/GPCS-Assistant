import json
import httpx
import pytest
from fastapi.testclient import TestClient

from assistant.App import create_app
from test_query import configured, ask


def fixture(request):
    if request.url.path == '/api/part/view':
        return httpx.Response(200, json={'items': []})
    if request.url.path == '/api/experiment/search':
        page = 2 if request.url.params.get('cursor') else 1
        return httpx.Response(200, json={'items': [{'experimentId':page, 'name':f'Exp {page}', 'methodId':None,
            'contextIds':[], 'recordIds':['r1'], 'conditions':[{'name':'Medium','value':'YPD','unit':'','scope':'record','recordId':'r1'}]}],
            'total':2,'hasMore':page==1,'nextCursor':'upstream-next' if page==1 else None,'generation':'version1'})
    if request.url.path.startswith('/api/experiment/detail/'):
        identity=int(request.url.path.rsplit('/',1)[1])
        return httpx.Response(200,json={'ID':identity,'name':f'Exp {identity}','records':[]})
    return httpx.Response(404)


@pytest.mark.parametrize('entity', ['experiment', 'experiments'])
def test_english_host_search_retains_language_when_continued(entity):
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(fixture))) as client:
        first = ask(client, message=f'Find {entity}, host is Saccharomyces cerevisiae. Please answer in English.',
                    locale='zh', pageObject=None).json()
        assert first['experimentSearch'] is not None
        assert first['answerLanguage'] == 'en'
        token = first['experimentSearch']['coverage']['nextCursor']
        next_page = ask(client, requestId='english-next', conversationId=first['conversationId'],
                        message='下一页', locale='zh', pageObject=None, pageCursor=token).json()
        assert next_page['answerLanguage'] == 'en'
        assert next_page['experimentSearch']['items'][0]['experimentId'] == '2'


def test_native_search_pages_keep_query_identity_and_retry():
    with TestClient(create_app(configured(),gpcs_transport=httpx.MockTransport(fixture))) as client:
        first=ask(client,message='找培养基是 YPD 的实验',pageObject=None).json()
        search=first['experimentSearch']; token=search['coverage']['nextCursor']
        assert token and token!='upstream-next'
        assert search['queryId']=='r1' and search['coverage']['seenCount']==1
        kwargs=dict(requestId='p2',conversationId=first['conversationId'],message='下一页',pageObject=None,pageCursor=token)
        second=ask(client,**kwargs).json()
        assert second['experimentSearch']['queryId']=='r1'
        assert second['experimentSearch']['coverage']=={'complete':True,'total':2,'verified':1,'seenCount':2,'hasMore':False,'nextCursor':None}
        assert second['experimentSearch']['items'][0]['experimentId']=='2'
        assert ask(client,**kwargs).json()==second


def test_combined_host_and_three_conditions_are_sent_together():
    captured=[]
    def upstream(request):
        if request.url.path=='/api/experiment/search':
            captured.append(request.url.params)
        return fixture(request)
    with TestClient(create_app(configured(),gpcs_transport=httpx.MockTransport(upstream))) as client:
        response=ask(client,message='找宿主是 Saccharomyces cerevisiae，培养基是 YPD，温度大于30 C，时间是5 h 的实验',pageObject=None)
        assert response.status_code==200 and response.json()['experimentSearch'] is not None
        assert captured[0].get_list('host')==['Saccharomyces cerevisiae']
        conditions=[json.loads(c) for c in captured[0].get_list('condition')]
        assert [c['field'] for c in conditions]==['Medium','Temperature','Time']


@pytest.mark.parametrize('failure', [409,403,503,404])
def test_continuation_does_not_silently_fallback(failure):
    def upstream(request):
        if request.url.path=='/api/experiment/search' and request.url.params.get('cursor'):
            return httpx.Response(failure)
        return fixture(request)
    with TestClient(create_app(configured(),gpcs_transport=httpx.MockTransport(upstream))) as client:
        first=ask(client,message='找培养基是 YPD 的实验',pageObject=None).json()
        response=ask(client,requestId='next',conversationId=first['conversationId'],message='下一页',pageObject=None,
            pageCursor=first['experimentSearch']['coverage']['nextCursor'])
        assert response.status_code==failure and 'experimentSearch' not in response.json()


def test_cursor_is_session_bound_expires_and_excludes_selection():
    clock=[0.0]
    with TestClient(create_app(configured(session_ttl=5),clock=lambda:clock[0],gpcs_transport=httpx.MockTransport(fixture))) as client:
        first=ask(client,message='找培养基是 YPD 的实验',pageObject=None).json()
        token=first['experimentSearch']['coverage']['nextCursor']
        assert ask(client,message='下一页',pageObject=None,pageCursor=token).status_code==422
        second=ask(client,requestId='new',message='你好',pageObject=None).json()
        assert ask(client,requestId='bad',message='下一页',pageObject=None,conversationId=second['conversationId'],pageCursor=token).status_code==409
        assert ask(client,requestId='mix',message='下一页',pageObject=None,conversationId=first['conversationId'],pageCursor=token,selection={'candidateId':'x'}).status_code==422
        clock[0]=10
        assert ask(client,requestId='expired',message='下一页',pageObject=None,conversationId=first['conversationId'],pageCursor=token).status_code==409


@pytest.mark.parametrize('mutation', ['generation','duplicate','empty_more','total'])
def test_invalid_native_continuation_is_never_complete(mutation):
    def upstream(request):
        response=fixture(request)
        if request.url.path=='/api/experiment/search' and request.url.params.get('cursor'):
            data=response.json()
            if mutation=='generation': data['generation']='version2'
            if mutation=='duplicate': data['items'][0]['experimentId']=1
            if mutation=='empty_more': data.update(items=[],hasMore=True,nextCursor='next')
            if mutation=='total': data['total']=3
            return httpx.Response(200,json=data)
        return response
    with TestClient(create_app(configured(),gpcs_transport=httpx.MockTransport(upstream))) as client:
        first=ask(client,message='找培养基是 YPD 的实验',pageObject=None).json()
        response=ask(client,requestId='next',conversationId=first['conversationId'],message='下一页',pageObject=None,pageCursor=first['experimentSearch']['coverage']['nextCursor'])
        assert response.status_code in (409,502) and 'experimentSearch' not in response.json()


def test_native_empty_is_complete_and_explicit_host_union_is_preserved():
    captured=[]
    def upstream(request):
        if request.url.path=='/api/experiment/search':
            captured.extend(request.url.params.get_list('host'))
            return httpx.Response(200,json={'items':[],'total':0,'hasMore':False,'nextCursor':None,'generation':'v1'})
        return fixture(request)
    with TestClient(create_app(configured(),gpcs_transport=httpx.MockTransport(upstream))) as client:
        answer=ask(client,message='找宿主是 Saccharomyces cerevisiae 或 Escherichia coli 的实验',pageObject=None).json()
        assert answer['status']=='empty'
        assert answer['experimentSearch']['coverage']['complete'] is True
        assert captured==['Saccharomyces cerevisiae','Escherichia coli']


def test_method_coverage_is_independent_of_experiment_coverage():
    def upstream(request):
        if request.url.path=='/api/experiment/search':
            data=fixture(request).json();data.update(total=1,hasMore=False,nextCursor=None);data['items'][0]['methodId']=3
            return httpx.Response(200,json=data)
        return fixture(request)
    with TestClient(create_app(configured(),gpcs_transport=httpx.MockTransport(upstream))) as client:
        answer=ask(client,message='宿主是 Saccharomyces cerevisiae 的实验实际用了哪些方法',pageObject=None).json()
        assert answer['status']=='partial'
        assert answer['experimentSearch']['coverage']['complete'] is True
        assert answer['experimentSearch']['methodsCoverage']=={'requested':1,'verified':0,'complete':False}
        assert answer['experimentSearch']['items'][0]['methodId']=='3'


def test_paged_history_survives_restart_but_continuation_does_not(tmp_path):
    config=configured(history_path=tmp_path/'pages.sqlite3')
    with TestClient(create_app(config,gpcs_transport=httpx.MockTransport(fixture))) as client:
        first=ask(client,message='找培养基是 YPD 的实验',pageObject=None).json()
        token=first['experimentSearch']['coverage']['nextCursor']
        cookies=dict(client.cookies)
    with TestClient(create_app(config,gpcs_transport=httpx.MockTransport(fixture))) as client:
        client.cookies.update(cookies)
        history=client.get('/assistant/conversations/'+first['conversationId'],params={'scopeKey':'fixture-v1'})
        assert history.status_code==200
        assert history.json()['turns'][0]['answer']['experimentSearch']==first['experimentSearch']
        assert not history.json()['resumable']
        assert ask(client,requestId='restart-next',conversationId=first['conversationId'],message='下一页',pageObject=None,pageCursor=token).status_code==409


def test_each_combined_condition_preserves_its_own_scope():
    captured=[]
    def upstream(request):
        if request.url.path=='/api/experiment/search':
            captured.extend(json.loads(c) for c in request.url.params.get_list('condition'))
        return fixture(request)
    with TestClient(create_app(configured(),gpcs_transport=httpx.MockTransport(upstream))) as client:
        ask(client,message='找整体条件培养基是 YPD，记录条件温度大于30 C 的实验',pageObject=None)
        assert [c['scope'] for c in captured]==['experiment','record']


def test_ambiguous_host_combination_is_not_silently_reduced_to_host_only():
    with TestClient(create_app(configured(),gpcs_transport=httpx.MockTransport(fixture))) as client:
        answer=ask(client,message='找宿主是 酵母，培养基是 YPD 的实验',pageObject=None).json()
        assert answer['status']=='clarification'
        assert answer['sources']==[]

@pytest.mark.parametrize('message,fields', [
    ('培养基是 YPD，条件Antibiotic=Kan 的实验', ['Medium', 'Antibiotic']),
    ('条件Antibiotic=Kan，条件培养基=YPD，温度大于30 C 的实验', ['Antibiotic', 'Medium', 'Temperature']),
])
def test_mixed_known_and_custom_conditions_are_all_sent(message, fields):
    captured=[]
    def upstream(request):
        if request.url.path=='/api/experiment/search':
            captured.extend(json.loads(c) for c in request.url.params.get_list('condition'))
        return fixture(request)
    with TestClient(create_app(configured(),gpcs_transport=httpx.MockTransport(upstream))) as client:
        response=ask(client,message=message,pageObject=None)
        assert response.status_code==200
        assert [c['field'] for c in captured]==fields


def test_mixed_conditions_count_towards_shared_limit():
    def upstream(request):
        assert request.url.path == '/api/part/view'
        return fixture(request)

    with TestClient(create_app(configured(),gpcs_transport=httpx.MockTransport(upstream))) as client:
        answer=ask(client,message='培养基是 YPD，温度是30 C，条件Antibiotic=Kan，条件Gain=80 的实验',pageObject=None).json()
        assert answer['status']=='clarification'
        assert '三项' in answer['summary']
        assert answer['sources']==[]
