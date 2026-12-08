from QueryErrors import assert_plan_unverified
from ModelReplies import model_content
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from assistant.App import create_app
from assistant.Settings import Settings


@pytest.mark.parametrize('record_grain', [False, True])
def test_identical_experiment_id_columns_keep_the_requested_result_grain(record_grain):
    plans = []
    reads = []
    columns = ['experimentId', 'source']

    def upstream(req):
        path = req.url.path
        reads.append((path, req.url.params))
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        if path == '/api/part/detail/12':
            return httpx.Response(200, json={'ID': 12, 'name': 'Part fixture'})
        if path == '/api/part/12/experiments':
            rows = [dict(experimentId=i, name=f'E{i}', relation='direct', methodId=None, methodName=None,
                         methodState='unregistered', methodSourceState='null', missing=[],
                         evidence=dict(recordId='r', recordIndex=0, contextId=None)) for i in (7, 9)]
            return httpx.Response(200, json=dict(partId=12, generation='g1', items=rows, total=2,
                counts=dict(directExperiments=2, contextExperiments=0, allExperiments=2),
                partial=False, hasMore=False, nextCursor=None))
        if path == '/api/part/12/relationships':
            kind = req.url.params['kind']
            items = [{'experimentID': 7, 'recordID': 'row', 'partIDs': [12]}] if kind == 'direct-records' else []
            return httpx.Response(200, json=dict(entityType='part', entityID=12, kind=kind, indexVersion='g1',
                partial=False, items=items, pagination=dict(page=1, pageSize=20, total=len(items), hasMore=False)))
        if path == '/api/experiment/detail/7':
            return httpx.Response(200, json=dict(ID=7, name='E7',
                records=[dict(ID='row', name='signal', value=1, unit='', partIDs=[12])]))
        raise AssertionError(path)

    def model(req):
        messages = json.loads(req.content)['messages']
        schema = json.loads(messages[0]['content'].split(' Return only a JSON object matching this schema: ')[1])
        if {'action', 'changes'} & schema.get('properties', {}).keys():
            plans.append(messages[1]['content'])
            ordered = ('part_experiments', 'measurements') if record_grain else ('measurements', 'part_experiments')
            content = {'action': {'tool': ordered[min(len(plans)-1, 1)], 'target': {'mode': 'id', 'type': 'part', 'id': '12'},
                                  'relationshipKinds': ['direct-records']}, 'presentation': {'columns': columns}}
        else:
            content = {'summary': 'Verified experiment 7.', 'sourceIds': ['experiment:7']}
        return httpx.Response(200, json={'choices': [{'message': {'content': model_content(req, content)}, 'finish_reason': 'stop'}]})

    config = Settings(_env_file=None, access_mode='shared', scope_confirmed=True, scope_key='fixture',
                      query_orchestrator_mode='legacy',
                      gpcs_url='http://fixture', model_url='http://model/v1', model_name='fixture')
    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(upstream),
                              model_transport=httpx.MockTransport(model))) as client:
        client.get('/assistant/capabilities')
        question = ('对元件 12 直接关联的每条测量记录，列出所属的实验编号和来源。' if record_grain else
                    '哪些实验的测量记录直接引用了元件 12？列出全部实验编号和来源。')
        answer = client.post('/assistant/query', json=dict(requestId='grain', scopeKey='fixture', message=question)).json()
    assert answer['status'] == ('sources_only' if record_grain else 'answer')
    assert answer['display']['columns'] == columns
    if record_grain:
        assert [(fact['experimentId'], fact['recordId']) for fact in answer['facts']] == [('7', 'row')]
        assert answer['appliedQuery']['resultKind'] == 'records'
        assert [params['kind'] for path, params in reads if path.endswith('/relationships')] == ['direct-records']
        assert all(not path.endswith('/experiments') for path, _ in reads)
    else:
        assert [row['experimentId'] for row in answer['partExperiments']['experiments']] == ['7', '9']
        assert answer['appliedQuery']['resultKind'] == 'experiments'
        assert [params['relation'] for path, params in reads if path.endswith('/experiments')] == ['direct']
        assert all(not path.endswith('/relationships') for path, _ in reads)
    assert answer['appliedQuery']['relationshipKinds'] == ['direct-records']
    assert len(plans) == 2


def test_only_context_experiment_measurements_require_clarifying_the_result_scope():
    reads = []

    def upstream(req):
        reads.append(req.url.path)
        return httpx.Response(200, json={'items': []})

    def model(req):
        content = {'action': {'tool': 'measurements', 'target': {'mode': 'id', 'type': 'part', 'id': '12'},
                              'relationshipKinds': ['context-records']}}
        return httpx.Response(200, json={'choices': [{'message': {'content': model_content(req, content)}, 'finish_reason': 'stop'}]})

    config = Settings(_env_file=None, access_mode='shared', scope_confirmed=True, scope_key='fixture',
                      query_orchestrator_mode='legacy',
                      gpcs_url='http://fixture', model_url='http://model/v1', model_name='fixture')
    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(upstream),
                              model_transport=httpx.MockTransport(model))) as client:
        client.get('/assistant/capabilities')
        answer = client.post('/assistant/query', json=dict(requestId='scope', scopeKey='fixture',
            message='请核对元件 12 仅经遗传背景关联的实验中的所有测量记录和原值。')).json()
    assert answer['status'] == 'clarification'
    assert all(label in answer['summary'] for label in ('实验清单', '实验编号', '背景关联记录'))
    assert answer['sources'] == answer['facts'] == []
    assert answer['appliedQuery'] is None
    assert set(reads) == {'/api/part/view'}


@pytest.mark.parametrize('repair',[False,True])
@pytest.mark.parametrize('partial',[False,True])
@pytest.mark.parametrize('question,kinds', [
    ('Which experiments used part 12? Include measurement names, values and units with sources.', None),
    ('Use part 12 to select the experiments it directly references. Return every record within the selected '
     'experiments that directly references part 12. Exclude unrelated records.', ['direct-records']),
])
def test_part_association_with_measurement_columns_reads_facts_on_first_question(repair, partial, question, kinds):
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
        if not {'action', 'changes'} & schema.get('properties', {}).keys():
            content={'summary':'Verified signal.','sourceIds':['experiment:7']}
        else:
            plans.append(payload)
            content={'action':{'tool':'part_experiments' if repair and len(plans)==1 else 'measurements','target':{'mode':'id','type':'part','id':'12'}},'presentation':{'columns':columns}}
            if kinds is not None:
                content['action']['relationshipKinds'] = kinds
        return httpx.Response(200,json={'choices':[{'message':{'content':model_content(req, content)},'finish_reason':'stop'}]})
    config=Settings(_env_file=None,access_mode='shared',scope_confirmed=True,scope_key='fixture',query_orchestrator_mode='legacy',gpcs_url='http://fixture',model_url='http://model/v1',model_name='fixture')
    with TestClient(create_app(config,gpcs_transport=httpx.MockTransport(upstream),model_transport=httpx.MockTransport(model))) as client:
        client.get('/assistant/capabilities')
        response=client.post('/assistant/query',json={'requestId':'compound','scopeKey':'fixture','message':question})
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
@pytest.mark.parametrize('wording',['codes','chinese','spoken'])
def test_part_measurement_relation_filter_survives_tool_repair(kind,value,wording):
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
        if wording == 'chinese':
            proposal['requirements']=[{'quote':'元件12','role':'target','path':'action.target.id'},{'quote':relation,'role':'filter','path':'action.relationshipKinds[0]'}]
        return httpx.Response(200,json={'choices':[{'message':{'content':model_content(req, proposal)},'finish_reason':'stop'}]})
    config=Settings(_env_file=None,access_mode='shared',scope_confirmed=True,scope_key='fixture',query_orchestrator_mode='legacy',gpcs_url='http://fixture',model_url='http://model/v1',model_name='fixture')
    with TestClient(create_app(config,gpcs_transport=httpx.MockTransport(upstream),model_transport=httpx.MockTransport(model))) as client:
        client.get('/assistant/capabilities')
        if wording == 'chinese':
            message=f'只查询元件12{relation}的测量记录，给出实验编号、测量名、值、单位和来源。'
        elif wording == 'spoken':
            source = ('whose record directly lists part #12' if kind == 'direct-records'
                      else 'linked to part #12 solely via a genetic background')
            message = f'List each measurement {source}; include values and units.'
        else:
            message = f'Only {kind} measurements for part 12; include values and units.'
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
        return httpx.Response(200,json={'choices':[{'message':{'content':model_content(req, proposal)},'finish_reason':'stop'}]})
    config=Settings(_env_file=None,access_mode='shared',scope_confirmed=True,scope_key='fixture',query_orchestrator_mode='legacy',gpcs_url='http://fixture',model_url='http://model/v1',model_name='fixture')
    with TestClient(create_app(config,gpcs_transport=httpx.MockTransport(upstream),model_transport=httpx.MockTransport(model))) as client:
        client.get('/assistant/capabilities')
        response=client.post('/assistant/query',json={'requestId':'invalid','scopeKey':'fixture','message':'Measurements for part 12'})
    assert_plan_unverified(response, 'invalid')
