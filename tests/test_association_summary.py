import json
import pytest
from assistant.infrastructure.History import History
from assistant.contracts.Contracts import Query, Answer
import httpx
from fastapi.testclient import TestClient
from assistant.App import create_app
from assistant.Settings import Settings


def fixture(total=105, override=None, history_path=None, columns=None, kinds=None):
    calls=[]
    state={'generation':'g1','summary_status':200,'model_calls':0}
    def upstream(req):
        calls.append((req.url.path,list(req.url.params.multi_items())))
        if override:
            response=override(req,state)
            if response is not None:return response
        if req.url.path=='/api/part/view':return httpx.Response(200,json={'items':[]})
        if req.url.path=='/api/part/detail/58':return httpx.Response(200,json={'ID':58,'name':'part'})
        if req.url.path=='/api/part/58/experiments':
            start=int(req.url.params.get('cursor','0'))
            rows=[dict(experimentId=i,name=f'exp{i}',relation='direct' if i==1 else 'context',methodId=None,methodName=None,methodState='unregistered',methodSourceState='null',evidence=dict(recordId='r',recordIndex=0,contextId=None),missing=[]) for i in range(start+1,min(start+50,total)+1)]
            return httpx.Response(200,json=dict(partId=58,generation=state['generation'],items=rows,total=total,counts=dict(directExperiments=min(1,total),contextExperiments=max(0,total-1),allExperiments=total),partial=False,hasMore=start+50<total,nextCursor=str(start+50) if start+50<total else None))
        if req.url.path=='/api/experiment/summaries':
            if state['summary_status']!=200:return httpx.Response(state['summary_status'])
            return httpx.Response(200,json=dict(generation=state['generation'],items=[dict(ID=int(i),name=f'exp{i}',recordCount=1) for i in req.url.params.get_list('ID')]))
        raise AssertionError(str(req.url))
    def model(req):
        state['model_calls']+=1
        p={'action':{'tool':'part_experiments','target':{'mode':'id','type':'part','id':'58'},'relationshipKinds':kinds or ['direct-records','context-records']},'presentation':{'columns':columns or ['experimentId','name','source']}}
        return httpx.Response(200,json={'choices':[{'message':{'content':json.dumps(p)},'finish_reason':'stop'}]})
    config=Settings(_env_file=None,access_mode='shared',scope_confirmed=True,scope_key='fixture',gpcs_url='http://fixture',model_url='http://model/v1',model_name='fixture', **({'history_path':history_path} if history_path else {}))
    return TestClient(create_app(config,gpcs_transport=httpx.MockTransport(upstream),model_transport=httpx.MockTransport(model))),calls,state


def test_summary_lists_105_experiments_and_retries_without_full_details():
    client,calls,state=fixture()
    with client:
        client.get('/assistant/capabilities')
        body=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过')
        first=client.post('/assistant/query',json=body)
        assert first.status_code==200,first.text
        answer=first.json()
        assert len(answer['partExperiments']['experiments'])==105
        assert answer['partExperiments']['coverage']['complete']
        assert len([p for p,_ in calls if p.endswith('/experiments')])==3
        assert len(answer['sourceEvidence'])==105
        assert state['model_calls']==1
        retry=client.post('/assistant/query',json=body)
        assert retry.status_code==200,retry.text
        assert len([p for p,_ in calls if p.endswith('/summaries')])==3
        state['generation']='g2'
        changed=client.post('/assistant/query',json=body)
        assert changed.status_code==409 and changed.json()['code']=='source_changed'
        history=client.get('/assistant/conversations/'+answer['conversationId'],params={'scopeKey':'fixture'})
        assert history.status_code==200,history.text
        assert len(history.json()['turns'])==1
        assert history.json()['turns'][0]['answer']['sourceEvidence'][0]['generation']=='g1'


def test_more_than_150_results_continue_without_another_model_plan():
    client,calls,state=fixture(151)
    with client:
        client.get('/assistant/capabilities')
        body=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过')
        first=client.post('/assistant/query',json=body).json()
        assert len(first['partExperiments']['experiments'])==150
        assert first['status']=='partial'
        cursor=first['partExperiments']['coverage']['nextCursor']
        second=client.post('/assistant/query',json=dict(body,requestId='next',conversationId=first['conversationId'],pageCursor=cursor)).json()
        assert [row['experimentId'] for row in second['partExperiments']['experiments']]==['151']
        assert second['partExperiments']['coverage']['complete']
        assert second['partExperiments']['queryId']==first['partExperiments']['queryId']
        assert state['model_calls']==1


def test_changed_source_in_english_requires_a_new_query():
    client,calls,state=fixture(1)
    with client:
        client.get('/assistant/capabilities')
        body=dict(requestId='first',scopeKey='fixture',message='Which experiments used part 58?',locale='en')
        assert client.post('/assistant/query',json=body).status_code==200
        state['generation']='g2'
        changed=client.post('/assistant/query',json=body)
        assert changed.status_code==409
        assert changed.json()['code']=='source_changed'
        assert 'new query' in changed.json()['message']


@pytest.mark.parametrize('status,payload',[(503,{'detail':{'code':'association_summary_unavailable'}}),(404,{'detail':{'code':'object_not_found'}}),(404,{'detail':'Unexpected'}),(409,{'detail':{'code':'source_changed'}}),(401,{}),(403,{})])
def test_business_failures_never_fall_back_to_record_scanning(status,payload):
    def override(req,state):
        if req.url.path.endswith('/experiments'):return httpx.Response(status,json=payload)
    client,calls,state=fixture(override=override)
    with client:
        client.get('/assistant/capabilities')
        response=client.post('/assistant/query',json=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过'))
        assert not any(path.endswith('/relationships') for path,_ in calls)
        if status==404 and isinstance(payload['detail'],dict):
            assert response.status_code==200 and response.json()['status']=='empty'
        else:
            assert response.status_code in (401,403,409,502,503)
            assert 'sources' not in response.json()


@pytest.mark.parametrize('bad_ids',[[1,2],[1,1],[1,3],[2,1]])
def test_cached_batch_rejects_missing_extra_duplicate_or_unsorted_identity(bad_ids):
    def override(req,state):
        if req.url.path.endswith('/summaries'):return httpx.Response(200,json=dict(generation='g1',items=[dict(ID=i,name='x',recordCount=1) for i in bad_ids]))
    client,calls,state=fixture(3,override)
    with client:
        client.get('/assistant/capabilities')
        body=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过')
        assert client.post('/assistant/query',json=body).status_code==200
        retry=client.post('/assistant/query',json=body)
        assert retry.status_code==502
        assert 'sources' not in retry.json()


def test_history_survives_restart_and_uses_summary_access(tmp_path):
    location=tmp_path/'history.sqlite3'
    first,calls,state=fixture(history_path=location)
    with first:
        first.get('/assistant/capabilities')
        answer=first.post('/assistant/query',json=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过')).json()
        cookies=dict(first.cookies)
    second,calls,state=fixture(history_path=location)
    with second:
        second.cookies.update(cookies)
        response=second.get('/assistant/conversations/'+answer['conversationId'],params={'scopeKey':'fixture'})
        assert response.status_code==200,response.text
        assert response.json()['resumable'] is False
        assert len(response.json()['turns'][0]['answer']['sourceEvidence'])==105
        assert len([p for p,_ in calls if p.endswith('/summaries')])==3


@pytest.mark.parametrize('status',[401,403,404,503])
def test_later_batch_failure_releases_no_cached_answer(status):
    def override(req,state):
        if req.url.path.endswith('/summaries') and '51' in req.url.params.get_list('ID'):
            return httpx.Response(status,json={'detail':{'code':'object_not_found'}})
    client,calls,state=fixture(105,override)
    with client:
        client.get('/assistant/capabilities')
        body=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过')
        assert client.post('/assistant/query',json=body).status_code==200
        retry=client.post('/assistant/query',json=body)
        assert retry.status_code>=400
        assert 'sources' not in retry.json()


def test_generation_change_mid_pages_discards_partial_list():
    def override(req,state):
        if req.url.path.endswith('/experiments') and req.url.params.get('cursor'):
            state['generation']='g2'
    client,calls,state=fixture(105,override)
    with client:
        client.get('/assistant/capabilities')
        response=client.post('/assistant/query',json=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过'))
        assert response.status_code==409
        assert 'sources' not in response.json()


def test_history_mixed_record_evidence_uses_strict_detail(tmp_path):
    def override(req,state):
        if req.url.path=='/api/experiment/detail/1':
            return httpx.Response(403)
    client,calls,state=fixture(1,override,history_path=tmp_path/'mixed.sqlite3')
    with client:
        client.get('/assistant/capabilities')
        answer=client.post('/assistant/query',json=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过')).json()
        # A legacy archived answer for the same entity is a stricter evidence consumer.
        history=History(Settings(_env_file=None,history_path=tmp_path/'mixed.sqlite3'))
        old=Answer.model_validate(dict(answer,requestId='old',sourceEvidence=None))
        history.append(client.cookies['gpcs_assistant_browser'],Query(requestId='old',scopeKey='fixture',message='legacy',conversationId=answer['conversationId']),old)
        response=client.get('/assistant/conversations/'+answer['conversationId'],params={'scopeKey':'fixture'})
        assert response.status_code==403
        assert any(path=='/api/experiment/detail/1' for path,_ in calls)
        assert not any(path.endswith('/summaries') for path,_ in calls)


@pytest.mark.parametrize('status,payload',[(404,{'detail':'Not Found'}),(501,{'detail':'Not Implemented'})])
def test_only_explicit_unregistered_route_uses_legacy_records(status,payload):
    def override(req,state):
        if req.url.path.endswith('/experiments'):return httpx.Response(status,json=payload)
        if req.url.path.endswith('/relationships'):
            kind=req.url.params['kind']
            return httpx.Response(200,json=dict(entityType='part',entityID=58,kind=kind,indexVersion='v1',partial=False,items=[],pagination=dict(page=1,pageSize=20,total=0,hasMore=False)))
    client,calls,state=fixture(override=override)
    with client:
        client.get('/assistant/capabilities')
        response=client.post('/assistant/query',json=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过'))
        assert response.status_code==200,response.text
        assert response.json()['status']=='empty'
        assert len([p for p,_ in calls if p.endswith('/relationships')])==2
        assert response.json()['sourceEvidence'] is None


def test_summary_method_zero_remains_zero_without_method_link():
    def override(req,state):
        if req.url.path.endswith('/experiments'):
            item=dict(experimentId=1,name='exp1',relation='direct',methodId=0,methodName=None,methodState='unknown',methodSourceState='zero',evidence=dict(recordId=None,recordIndex=0,contextId=None),missing=[])
            return httpx.Response(200,json=dict(partId=58,generation='g1',items=[item],total=1,counts=dict(directExperiments=1,contextExperiments=0,allExperiments=1),partial=False,hasMore=False,nextCursor=None))
    client,calls,state=fixture(1,override)
    with client:
        client.get('/assistant/capabilities')
        answer=client.post('/assistant/query',json=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过')).json()
        assert answer['partExperiments']['experiments'][0]['methodId']=='0'
        assert all(source['entityType']!='method' for source in answer['sources'])
        assert any(note['code']=='method_zero_sentinel' for note in answer['notices'])


def test_later_summary_batch_generation_change_rejects_history():
    def override(req,state):
        if req.url.path.endswith('/summaries') and '51' in req.url.params.get_list('ID'):
            state['generation']='g2'
    client,calls,state=fixture(105,override)
    with client:
        client.get('/assistant/capabilities')
        answer=client.post('/assistant/query',json=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过')).json()
        history=client.get('/assistant/conversations/'+answer['conversationId'],params={'scopeKey':'fixture'})
        assert history.status_code==409
        assert 'turns' not in history.json()


def test_failed_continuation_preserves_token_for_retry_with_new_request_id():
    def override(req,state):
        if req.url.path.endswith('/experiments') and req.url.params.get('cursor')=='150' and state.get('fail'):
            return httpx.Response(503,json={'detail':{'code':'association_summary_unavailable'}})
    client,calls,state=fixture(151,override)
    with client:
        client.get('/assistant/capabilities')
        body=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过')
        answer=client.post('/assistant/query',json=body).json()
        follow=dict(body,requestId='next',conversationId=answer['conversationId'],pageCursor=answer['partExperiments']['coverage']['nextCursor'])
        state['fail']=True
        assert client.post('/assistant/query',json=follow).status_code==503
        state['fail']=False
        result=client.post('/assistant/query',json=dict(follow,requestId='retry')).json()
        assert result['partExperiments']['coverage']['complete']
        assert [row['experimentId'] for row in result['partExperiments']['experiments']]==['151']


def test_empty_summary_cached_retry_checks_generation():
    client,calls,state=fixture(0)
    with client:
        client.get('/assistant/capabilities')
        body=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过')
        first=client.post('/assistant/query',json=body)
        assert first.status_code==200 and first.json()['status']=='empty'
        state['generation']='g2'
        retry=client.post('/assistant/query',json=body)
        assert retry.status_code==409 and retry.json()['code']=='source_changed'


def test_read_but_indeterminate_method_state_is_not_budget_unread():
    def override(req,state):
        if req.url.path.endswith('/experiments'):
            item=dict(experimentId=1,name='exp1',relation='direct',methodId=None,methodName=None,methodState='unknown',methodSourceState='unknown',evidence=dict(recordId=None,recordIndex=0,contextId=None),missing=[])
            return httpx.Response(200,json=dict(partId=58,generation='g1',items=[item],total=1,counts=dict(directExperiments=1,contextExperiments=0,allExperiments=1),partial=False,hasMore=False,nextCursor=None))
    client,calls,state=fixture(1,override,columns=['experimentId','methodId','source'])
    with client:
        client.get('/assistant/capabilities')
        response=client.post('/assistant/query',json=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过，列出方法编号'))
        assert response.status_code==200,response.text
        issues=response.json()['display']['columnIssues']
        assert issues[0]['state']=='unknown'


def test_duplicate_relation_kind_does_not_expand_direct_query():
    client,calls,state=fixture(kinds=['direct-records','direct-records'])
    with client:
        client.get('/assistant/capabilities')
        response=client.post('/assistant/query',json=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过'))
        assert response.status_code==422,response.text
        assert not any(path.endswith('/experiments') for path,_ in calls)


def test_unknown_output_column_does_not_block_supported_association_list():
    client,calls,state=fixture(1,columns=['experimentId','DOI','source'])
    with client:
        client.get('/assistant/capabilities')
        response=client.post('/assistant/query',json=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过，附DOI与来源'))
        assert response.status_code==200,response.text
        assert response.json()['status']=='answer'
        assert response.json()['display']['unavailableColumns']==['DOI']
        assert state['model_calls']==1


def test_irrelevant_experiment_page_context_uses_summary_access_for_history():
    client,calls,state=fixture()
    with client:
        client.get('/assistant/capabilities')
        body=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过',pageObject={'type':'experiment','id':'1'})
        answer=client.post('/assistant/query',json=body).json()
        response=client.get('/assistant/conversations/'+answer['conversationId'],params={'scopeKey':'fixture'})
        assert response.status_code==200,response.text
        assert not any('/experiment/detail/' in path for path,_ in calls)
        assert len([path for path,_ in calls if path.endswith('/summaries')])==3


@pytest.mark.parametrize('total',[0,2])
def test_page_only_experiment_history_and_cached_retry_keep_access_checks(total):
    def override(req,state):
        if req.url.path.endswith('/summaries') and '87' in req.url.params.get_list('ID') and state.get('deny_page'):
            return httpx.Response(403)
    client,calls,state=fixture(total,override)
    with client:
        client.get('/assistant/capabilities')
        body=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过',pageObject={'type':'experiment','id':'87'})
        first=client.post('/assistant/query',json=body)
        assert first.status_code==200,first.text
        answer=first.json()
        assert not any(source['entityId']=='87' for source in answer['sources'])
        path='/assistant/conversations/'+answer['conversationId']
        assert client.get(path,params={'scopeKey':'fixture'}).status_code==200
        assert client.post('/assistant/query',json=body).status_code==200
        assert any(path.endswith('/summaries') and ('ID','87') in params for path,params in calls)
        state['deny_page']=True
        denied=client.get(path,params={'scopeKey':'fixture'})
        assert denied.status_code==403
        assert 'turns' not in denied.json()
