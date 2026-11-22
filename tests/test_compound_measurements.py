import json

import httpx
import pytest
from fastapi.testclient import TestClient

from assistant.App import create_app
from assistant.Settings import Settings


@pytest.mark.parametrize('repair',[False,True])
@pytest.mark.parametrize('partial',[False,True])
def test_part_association_with_measurement_columns_reads_facts_on_first_question(repair,partial):
    calls=[]
    plans=[]
    columns=['experimentId','name','measurementName','value','unit','source']
    def upstream(req):
        calls.append(req.url.path)
        if req.url.path=='/api/part/view': return httpx.Response(200,json={'items':[]})
        if req.url.path=='/api/part/detail/12': return httpx.Response(200,json={'ID':12,'name':'fixture'})
        if req.url.path.endswith('/relationships'):
            direct=req.url.params['kind']=='direct-records'
            return httpx.Response(200,json={'entityType':'part','entityID':'12','kind':req.url.params['kind'],'indexVersion':'g1','partial':partial,'items':[{'experimentID':'7','recordID':'row','partIDs':[12]}] if direct else [],'pagination':{'page':int(req.url.params['page']),'pageSize':20,'total':1 if direct else 0,'hasMore':False}})
        if req.url.path=='/api/experiment/detail/7':
            return httpx.Response(200,json={'ID':7,'name':'Experiment fixture','records':[{'ID':'row','name':'signal','value':0.211199998855591,'unit':'a.u.','partIDs':[12]}]})
        raise AssertionError(str(req.url))
    def model(req):
        payload=json.loads(req.content)
        schema=json.loads(payload['messages'][0]['content'].split(' Return only a JSON object matching this schema: ')[1])
        if 'action' not in schema.get('properties',{}):
            content={'summary':'Verified signal.','sourceIds':['experiment:7']}
        else:
            plans.append(payload)
            content={'action':{'tool':'part_experiments' if repair and len(plans)==1 else 'measurements','target':{'mode':'id','type':'part','id':'12'}},'presentation':{'columns':columns}}
        return httpx.Response(200,json={'choices':[{'message':{'content':json.dumps(content)},'finish_reason':'stop'}]})
    config=Settings(_env_file=None,access_mode='shared',scope_confirmed=True,scope_key='fixture',gpcs_url='http://fixture',model_url='http://model/v1',model_name='fixture')
    with TestClient(create_app(config,gpcs_transport=httpx.MockTransport(upstream),model_transport=httpx.MockTransport(model))) as client:
        client.get('/assistant/capabilities')
        response=client.post('/assistant/query',json={'requestId':'compound','scopeKey':'fixture','message':'Which experiments used part 12? Include measurement names, values and units with sources.'})
    assert response.status_code==200,response.text
    answer=response.json()
    assert len(plans)==(2 if repair else 1)
    assert answer['presentation']=='measurements'
    assert answer['facts'][0]['value']==0.211199998855591
    assert answer['facts'][0]['unit']=='a.u.'
    assert answer['facts'][0]['sourceIds']==['experiment:7']
    assert answer['display']['columns']==columns
    assert answer['display']['unavailableColumns']==[]
    assert answer['partExperiments'] is None
    assert not any(path.endswith('/experiments') for path in calls)
    if partial: assert answer['status']=='partial'


@pytest.mark.parametrize('kind,value',[('direct-records',11),('context-records',22)])
@pytest.mark.parametrize('chinese',[False,True])
def test_part_measurement_relation_filter_survives_tool_repair(kind,value,chinese):
    reads=[]
    plans=[]
    relation='直接测量关联实验' if kind=='direct-records' else '经遗传背景关联实验'
    def upstream(req):
        if req.url.path=='/api/part/view': return httpx.Response(200,json={'items':[]})
        if req.url.path=='/api/part/detail/12': return httpx.Response(200,json={'ID':12,'name':'fixture'})
        if req.url.path.endswith('/relationships'):
            selected=req.url.params['kind']
            reads.append(selected)
            row={'experimentID':'8','recordID':selected,'contextID':4} if selected=='context-records' else {'experimentID':'7','recordID':selected,'partIDs':[12]}
            return httpx.Response(200,json={'entityType':'part','entityID':'12','kind':selected,'indexVersion':'g1','partial':False,'items':[row],'pagination':{'page':1,'pageSize':20,'total':1,'hasMore':False}})
        if req.url.path=='/api/experiment/detail/7':
            return httpx.Response(200,json={'ID':7,'name':'direct fixture','records':[{'ID':'direct-records','name':'signal','value':11,'unit':'a.u.','partIDs':[12]}]})
        if req.url.path=='/api/experiment/detail/8':
            return httpx.Response(200,json={'ID':8,'name':'context fixture','records':[{'ID':'context-records','name':'signal','value':22,'unit':'a.u.','partIDs':[],'contextID':4}]})
        raise AssertionError(str(req.url))
    def model(req):
        plans.append(json.loads(req.content))
        proposal={'action':{'tool':'part_experiments' if len(plans)==1 else 'measurements','target':{'mode':'id','type':'part','id':'12'},'relationshipKinds':[kind]},'presentation':{'columns':['experimentId','measurementName','value','unit','source']}}
        if chinese:
            proposal['requirements']=[{'quote':'元件12','role':'target','path':'action.target.id'},{'quote':relation,'role':'filter','path':'action.relationshipKinds[0]'}]
        return httpx.Response(200,json={'choices':[{'message':{'content':json.dumps(proposal)},'finish_reason':'stop'}]})
    config=Settings(_env_file=None,access_mode='shared',scope_confirmed=True,scope_key='fixture',gpcs_url='http://fixture',model_url='http://model/v1',model_name='fixture')
    with TestClient(create_app(config,gpcs_transport=httpx.MockTransport(upstream),model_transport=httpx.MockTransport(model))) as client:
        client.get('/assistant/capabilities')
        message=f'只查询元件12{relation}的测量记录，给出实验编号、测量名、值、单位和来源。' if chinese else f'Only {kind} measurements for part 12; include values and units.'
        response=client.post('/assistant/query',json={'requestId':'filtered','scopeKey':'fixture','message':message})
    assert response.status_code==200,response.text
    answer=response.json()
    assert [fact['value'] for fact in answer['facts']]==[value]
    assert answer['facts'][0]['relationshipKinds']==[kind]
    assert reads==[kind]
    other='context' if kind=='direct-records' else 'direct'
    assert answer['coverage'][other] is None


@pytest.mark.parametrize('kinds',[[],['direct-records','direct-records']])
def test_invalid_measurement_relationship_selection_never_reads_data(kinds):
    def upstream(req):
        assert req.url.path=='/api/part/view'
        return httpx.Response(200,json={'items':[]})
    def model(req):
        proposal={'action':{'tool':'measurements','target':{'mode':'id','type':'part','id':'12'},'relationshipKinds':kinds}}
        return httpx.Response(200,json={'choices':[{'message':{'content':json.dumps(proposal)},'finish_reason':'stop'}]})
    config=Settings(_env_file=None,access_mode='shared',scope_confirmed=True,scope_key='fixture',gpcs_url='http://fixture',model_url='http://model/v1',model_name='fixture')
    with TestClient(create_app(config,gpcs_transport=httpx.MockTransport(upstream),model_transport=httpx.MockTransport(model))) as client:
        client.get('/assistant/capabilities')
        response=client.post('/assistant/query',json={'requestId':'invalid','scopeKey':'fixture','message':'Measurements for part 12'})
    assert response.status_code==200
    assert response.json()['status']=='clarification'
    assert response.json()['facts']==[]
