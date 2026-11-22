import json
import httpx
import pytest
from fastapi.testclient import TestClient
from assistant.App import create_app
from assistant.Settings import Settings


def test_format_request_preserves_current_experiment_method_target():
    calls=[]
    def upstream(req):
        calls.append(req.url.path)
        if req.url.path == '/api/part/view': return httpx.Response(200,json={'items':[]})
        if req.url.path == '/api/experiment/detail/79': return httpx.Response(200,json={'ID':79,'name':'fixture','records':[],'methodID':None})
        return httpx.Response(404)
    def model(req):
        proposal={'action':{'tool':'experiment_method','target':{'mode':'reference','reference':'page','type':'experiment'}},'presentation':{'columns':[]},'requirements':[]}
        return httpx.Response(200,json={'choices':[{'message':{'content':json.dumps(proposal)},'finish_reason':'stop'}]})
    config=Settings(access_mode='shared',scope_confirmed=True,scope_key='fixture',gpcs_url='http://fixture',model_url='http://model/v1',model_name='fixture')
    with TestClient(create_app(config,gpcs_transport=httpx.MockTransport(upstream),model_transport=httpx.MockTransport(model))) as client:
        client.get('/assistant/capabilities')
        answer=client.post('/assistant/query',json={'requestId':'p1','scopeKey':'fixture','message':'这项实验登记的方法编号是什么？请列成表并附来源。','pageObject':{'type':'experiment','id':'79'}}).json()
    assert answer['experimentMethod']['registrationState']=='unregistered'
    assert '/api/experiment/detail/79' in calls


def planned_client(proposals, upstream, **settings):
    proposals=iter(proposals)
    def model(req):
        return httpx.Response(200,json={'choices':[{'message':{'content':json.dumps(next(proposals))},'finish_reason':'stop'}]})
    config=Settings(access_mode='shared',scope_confirmed=True,scope_key='fixture',gpcs_url='http://fixture',model_url='http://model/v1',model_name='fixture', **settings)
    return TestClient(create_app(config,gpcs_transport=httpx.MockTransport(upstream),model_transport=httpx.MockTransport(model)))


@pytest.mark.parametrize('message',['元件Marker-X8的名称','Show part Marker-X8 information','元件“Marker-X8”的名称'])
def test_explicit_named_target_repairs_page_reference_before_reading_page(message):
    reads=[]
    def upstream(req):
        reads.append(req.url.path)
        if req.url.path=='/api/part/view': return httpx.Response(200,json={'items':[{'ID':32,'name':'Marker-X8'}]} if 'filter' in req.url.params else {'items':[]})
        if req.url.path=='/api/part/detail/32': return httpx.Response(200,json={'ID':32,'name':'Marker-X8'})
        return httpx.Response(404)
    wrong={'action':{'tool':'object_details','target':{'mode':'reference','reference':'page','type':'part'},'fields':['name']}}
    corrected={'action':{'tool':'object_details','target':{'mode':'name','value':'Marker-X8','type':'part'},'fields':['name']}}
    with planned_client([wrong,corrected],upstream) as client:
        answer=send(client,message,pageObject={'type':'part','id':'1211'})
    assert answer['status']=='answer'
    assert '/api/part/detail/1211' not in reads
    assert '/api/part/detail/32' in reads


@pytest.mark.parametrize('message',['当前元件的名称','Show this part information','Show the current part directly with sources','Show the current part associated information','当前元件的名称，格式示例“元件Marker-X8的信息”'])
def test_reference_target_remains_valid_with_a_quoted_format_example(message):
    def upstream(req):
        if req.url.path=='/api/part/view': return httpx.Response(200,json={'items':[]})
        assert req.url.path=='/api/part/detail/1211'
        return httpx.Response(200,json={'ID':1211,'name':'current'})
    proposal={'action':{'tool':'object_details','target':{'mode':'reference','reference':'page','type':'part'},'fields':['name']}}
    with planned_client([proposal],upstream) as client:
        answer=send(client,message,pageObject={'type':'part','id':'1211'})
    assert answer['status']=='answer'


def send(client, message, **values):
    client.get('/assistant/capabilities')
    return client.post('/assistant/query',json={'requestId':'p1','scopeKey':'fixture','message':message,**values}).json()


def test_invalid_target_identity_never_queries_a_guessed_object():
    reads=[]
    def upstream(req):
        reads.append(req.url.path)
        return httpx.Response(200,json={'items':[]})
    bad={'action':{'tool':'object_details','target':{'mode':'id','type':'part','id':'58','value':'invented'}}}
    with planned_client([bad,bad],upstream) as client:
        answer=send(client,'当前元件的信息',pageObject={'type':'part','id':'58'})
    assert answer['status']=='clarification'
    assert not any('/detail/' in path for path in reads)


def test_missing_condition_cannot_execute_host_only_search():
    reads=[]
    def upstream(req):
        reads.append(req.url.path)
        return httpx.Response(200,json={'items':[]})
    bad={'action':{'tool':'experiment_search','hosts':[{'value':'Saccharomyces cerevisiae'}]}}
    with planned_client([bad,bad],upstream) as client:
        answer=send(client,'同时满足宿主 Saccharomyces cerevisiae 和 Condition 为 SD-ALL_40h 的实验')
    assert answer['status']=='clarification'
    assert not any('experiment/search' in path for path in reads)


def test_exact_record_keeps_punctuation_value_and_empty_unit():
    rid='sample A-1|x&y'
    def upstream(req):
        if req.url.path=='/api/part/view': return httpx.Response(200,json={'items':[]})
        return httpx.Response(200,json={'ID':12,'name':'fixture','records':[{'ID':rid,'name':'OD600','value':0.211199998855591,'unit':'','sampleID':'s','environment':[],'partIDs':[]}]})
    proposal={'action':{'tool':'record_measurements','target':{'mode':'id','type':'experiment','id':'12'},'recordId':rid},'presentation':{'columns':['measurementName','value','unit','source']}}
    with planned_client([proposal],upstream) as client:
        answer=send(client,'实验 12 的记录 '+rid+' 保存的测量值和单位是什么？')
    assert answer['status']=='answer'
    assert len(answer['facts'])==1
    assert answer['facts'][0]['recordId']==rid
    assert answer['facts'][0]['value']==0.211199998855591
    assert answer['facts'][0]['unit']==''
    assert answer['display']['columnIssues'][0]['state']=='empty'


def test_all_search_reads_every_page_with_both_filters_and_keeps_projection():
    requests=[]
    def upstream(req):
        if req.url.path=='/api/part/view': return httpx.Response(200,json={'items':[]})
        if req.url.path=='/api/experiment/search':
            requests.append(req.url.params)
            number=2 if req.url.params.get('cursor') else 1
            return httpx.Response(200,json={'items':[{'experimentId':number,'name':'E'+str(number),'methodId':None,'contextIds':[], 'recordIds':['r'], 'conditions':[]}], 'total':2,'hasMore':number==1,'nextCursor':'next' if number==1 else None,'generation':'v1'})
        return httpx.Response(404)
    proposal={'action':{'tool':'experiment_search','hosts':[{'value':'host-a'}], 'conditions':[{'field':'Condition','op':'eq','value':'cond-a','scope':'record'}],'resultRange':'all'},'requirements':[{'quote':'host-a','role':'filter','path':'action.hosts[0].value'},{'quote':'cond-a','role':'filter','path':'action.conditions[0].value'}],'presentation':{'columns':['experimentId','source']}}
    with planned_client([proposal],upstream) as client:
        answer=send(client,'全部宿主host-a，Condition为cond-a的实验，编号及来源')
    assert [r['experimentId'] for r in answer['experimentSearch']['items']]==['1','2']
    assert answer['experimentSearch']['coverage']['complete'] is True
    assert answer['experimentSearch']['coverage']['verified']==2
    assert all(params.get_list('host')==['host-a'] for params in requests)
    assert all(json.loads(params['condition'])['value']=='cond-a' for params in requests)
    assert answer['display']['columns']==['experimentId','source']


def test_field_cursor_keeps_target_without_new_page_context_or_model_request():
    def upstream(req):
        if req.url.path=='/api/part/view': return httpx.Response(200,json={'items':[]})
        return httpx.Response(200,json={'ID':58,'name':'fixture','note':'x'*15000})
    proposal={'action':{'tool':'object_details','target':{'mode':'reference','type':'part','reference':'page'},'fields':['note']}}
    with planned_client([proposal],upstream) as client:
        first=send(client,'当前元件的备注',pageObject={'type':'part','id':'58'})
        token=first['visibleFields']['nextCursor']
        second=client.post('/assistant/query',json={'requestId':'p2','scopeKey':'fixture','message':'继续','conversationId':first['conversationId'],'pageCursor':token}).json()
    assert second['visibleFields']['page']==2
    assert second['visibleFields']['queryId']=='p1'
    assert second['visibleFields']['nextCursor'] is None
    assert second['visibleFields']['entityId']=='58'


def test_numeric_filter_cannot_drift_from_quoted_value():
    reads=[]
    def upstream(req):
        reads.append(req.url.path)
        return httpx.Response(200,json={'items':[]})
    proposal={'action':{'tool':'experiment_search','conditions':[{'field':'Temperature','op':'eq','value':300,'unit':'C'}]},'requirements':[{'quote':'30 C','role':'filter','path':'action.conditions[0].value'}]}
    with planned_client([proposal,proposal],upstream) as client:
        answer=send(client,'查询温度30 C的实验')
    assert answer['status']=='clarification'
    assert '/api/experiment/search' not in reads


def test_model_language_cannot_override_interface_language():
    proposal={'action':{'tool':'clarification','reason':'Specify an experiment.'},'presentation':{'language':'zh'}}
    with planned_client([proposal],lambda req:httpx.Response(200,json={'items':[]})) as client:
        answer=send(client,'它的测量值？',locale='en')
    assert answer['answerLanguage']=='en'


def test_typographic_quote_repair_keeps_exact_host_value_and_filter():
    captured=[]
    def upstream(req):
        if req.url.path=='/api/part/view': return httpx.Response(200,json={'items':[]})
        if req.url.path=='/api/experiment/search':
            captured.append(req.url.params.get_list('host'))
            return httpx.Response(200,json={'items':[],'total':0,'hasMore':False,'nextCursor':None,'generation':'v1'})
        return httpx.Response(404)
    proposal={'action':{'tool':'experiment_search','hosts':[{'value':'Fungus isolate-A'}]},'requirements':[{'quote':'宿主标签为"Fungus isolate-A"','role':'filter','path':'action.hosts[0].value'}]}
    with planned_client([proposal,proposal],upstream) as client:
        answer=send(client,'查询宿主标签为“Fungus isolate-A”的全部实验。')
    assert answer['status']=='empty'
    assert captured==[['Fungus isolate-A']]


def test_all_pages_preserve_missing_method_verification_from_first_page():
    def upstream(req):
        if req.url.path=='/api/part/view': return httpx.Response(200,json={'items':[]})
        if req.url.path=='/api/experiment/search':
            index=2 if req.url.params.get('cursor') else 1
            return httpx.Response(200,json={'items':[{'experimentId':index,'name':'E'+str(index),'methodId':index,'contextIds':[],'recordIds':[],'conditions':[]}], 'total':2,'hasMore':index==1,'nextCursor':'next' if index==1 else None,'generation':'v1'})
        if req.url.path=='/api/method/detail/2': return httpx.Response(200,json={'ID':2,'name':'M2','operations':[]})
        return httpx.Response(404)
    proposal={'action':{'tool':'experiment_search','hosts':[{'value':'host-a'}],'resultRange':'all','includeMethods':True},'requirements':[{'quote':'host-a','role':'filter','path':'action.hosts[0].value'}]}
    with planned_client([proposal],upstream) as client:
        answer=send(client,'列出host-a全部实验及方法')
    assert answer['status']=='partial'
    assert answer['experimentSearch']['coverage']['complete'] is True
    assert answer['experimentSearch']['methodsCoverage']=={'requested':2,'verified':1,'complete':False}


def test_search_plan_state_limit_clears_continuation_without_claiming_complete():
    def upstream(req):
        if req.url.path=='/api/part/view': return httpx.Response(200,json={'items':[]})
        return httpx.Response(200,json={'items':[{'experimentId':1,'name':'E','methodId':None,'contextIds':[],'recordIds':[],'conditions':[]}],'total':2,'hasMore':True,'nextCursor':'next','generation':'v1'})
    proposal={'action':{'tool':'experiment_search','hosts':[{'value':'host-a'}]},'requirements':[{'quote':'host-a','role':'filter','path':'action.hosts[0].value'}]}
    with planned_client([proposal],upstream,continuation_state_bytes=100) as client:
        answer=send(client,'host-a实验')
    assert answer['status']=='partial'
    assert answer['experimentSearch']['coverage']['nextCursor'] is None
    assert answer['experimentSearch']['coverage']['complete'] is False
    assert any(note['code']=='continuation_limit' for note in answer['notices'])


def test_exact_method_title_lists_distinct_matching_ids_with_filter_requirements():
    def upstream(req):
        if req.url.path=='/api/part/view': return httpx.Response(200,json={'items':[]})
        if req.url.path=='/api/method/view': return httpx.Response(200,json={'items':[{'ID':4,'name':'Shared title'},{'ID':9,'name':'Shared title'}]})
        if req.url.path.startswith('/api/method/detail/'):
            return httpx.Response(200,json={'ID':int(req.url.path.rsplit('/',1)[1]),'name':'Shared title','operations':[]})
        return httpx.Response(404)
    proposal={'action':{'tool':'method_search','term':'Shared title','searchIn':'title','match':'exact','resultRange':'all'},'requirements':[{'quote':'Shared title','role':'filter','path':'action.term'},{'quote':'完整标题','role':'filter','path':'action.match'},{'quote':'全部','role':'range','path':'action.resultRange'}]}
    with planned_client([proposal],upstream) as client:
        answer=send(client,'查找完整标题“Shared title”的全部匹配方法')
    assert answer['status']=='answer'
    assert {s['entityId'] for s in answer['sources']}=={'4','9'}
    assert answer['candidates']==[]


def test_duplicate_projection_columns_are_rejected_before_reading_an_object():
    reads=[]
    def upstream(req):
        reads.append(req.url.path)
        return httpx.Response(200,json={'items':[]})
    proposal={'action':{'tool':'object_details','target':{'mode':'id','type':'part','id':'58'}},'presentation':{'columns':['source','source']}}
    with planned_client([proposal,proposal],upstream) as client:
        answer=send(client,'元件58的信息，附来源')
    assert answer['status']=='clarification'
    assert not any('/detail/' in path for path in reads)


def test_unsupported_requested_column_remains_reported_on_next_page():
    def upstream(req):
        if req.url.path=='/api/part/view': return httpx.Response(200,json={'items':[]})
        index=2 if req.url.params.get('cursor') else 1
        return httpx.Response(200,json={'items':[{'experimentId':index,'name':'E','methodId':None,'contextIds':[],'recordIds':[],'conditions':[]}],'total':2,'hasMore':index==1,'nextCursor':'next' if index==1 else None,'generation':'v1'})
    proposal={'action':{'tool':'experiment_search','hosts':[{'value':'host-a'}]},'requirements':[{'quote':'host-a','role':'filter','path':'action.hosts[0].value'}],'presentation':{'columns':['experimentId','DOI','source']}}
    with planned_client([proposal],upstream) as client:
        first=send(client,'host-a实验，编号 DOI 和来源')
        second=client.post('/assistant/query',json={'requestId':'p2','scopeKey':'fixture','message':'继续','conversationId':first['conversationId'],'pageCursor':first['experimentSearch']['coverage']['nextCursor']}).json()
    assert first['display']['unavailableColumns']==['DOI']
    assert second['display']['unavailableColumns']==['DOI']


def test_known_chinese_species_name_can_map_but_explicit_label_is_literal():
    for message,expected in [('查酿酒酵母的实验',True),('查宿主标签为酿酒酵母的实验',False)]:
        captured=[]
        def upstream(req):
            if req.url.path=='/api/part/view': return httpx.Response(200,json={'items':[]})
            captured.append(req.url.params.get_list('host'))
            return httpx.Response(200,json={'items':[],'total':0,'hasMore':False,'nextCursor':None,'generation':'v1'})
        proposal={'action':{'tool':'experiment_search','hosts':[{'value':'Saccharomyces cerevisiae'}]},'requirements':[{'quote':'酿酒酵母','role':'filter','path':'action.hosts[0].value'}]}
        with planned_client([proposal,proposal],upstream) as client:
            answer=send(client,message)
        assert answer['status']==('empty' if expected else 'clarification')
        assert captured==([['Saccharomyces cerevisiae']] if expected else [])


def test_schema_repair_explains_name_used_as_numeric_identifier():
    planning=[]
    def model(req):
        payload=json.loads(json.loads(req.content)['messages'][1]['content'])
        planning.append(payload)
        if len(planning)==1:
            target={'mode':'id','type':'part','id':'RBS-Alpha'}
        else:
            assert any('positive' in error.lower() and 'name' in error.lower() for error in payload['validationErrors'])
            target={'mode':'name','type':'part','value':'RBS-Alpha'}
        proposal={'action':{'tool':'object_details','target':target}}
        return httpx.Response(200,json={'choices':[{'message':{'content':json.dumps(proposal)},'finish_reason':'stop'}]})
    def upstream(req):
        if req.url.path=='/api/part/view':
            return httpx.Response(200,json={'items':[{'ID':58,'name':'RBS-Alpha'}]})
        if req.url.path=='/api/part/detail/58':
            return httpx.Response(200,json={'ID':58,'name':'RBS-Alpha'})
        return httpx.Response(404)
    config=Settings(access_mode='shared',scope_confirmed=True,scope_key='fixture',gpcs_url='http://fixture',model_url='http://model/v1',model_name='fixture')
    with TestClient(create_app(config,gpcs_transport=httpx.MockTransport(upstream),model_transport=httpx.MockTransport(model))) as client:
        answer=send(client,'元件 RBS-Alpha 的信息')
    assert answer['status']=='answer'
    assert len(planning)==2
    assert answer['sources'][0]['entityId']=='58'


def test_chinese_species_proposal_uses_canonical_host_without_changing_literal_labels():
    for message,host in [('宿主为酿酒酵母且Condition为medium-A的实验','Saccharomyces cerevisiae'),
                         ('宿主标签为酿酒酵母且Condition为medium-A的实验','酿酒酵母')]:
        captured=[]
        def upstream(req):
            if req.url.path=='/api/part/view': return httpx.Response(200,json={'items':[]})
            captured.append(req.url.params)
            return httpx.Response(200,json={'items':[],'total':0,'hasMore':False,'nextCursor':None,'generation':'v1'})
        proposal={'action':{'tool':'experiment_search','hosts':[{'value':'酿酒酵母'}],
                   'conditions':[{'field':'Condition','op':'eq','value':'medium-A','scope':'record'}]},
                  'requirements':[{'quote':'酿酒酵母','role':'filter','path':'action.hosts[0].value'},
                                  {'quote':'medium-A','role':'filter','path':'action.conditions[0].value'}]}
        with planned_client([proposal],upstream) as client:
            answer=send(client,message)
        assert answer['status']=='empty'
        assert captured[0].get_list('host')==[host]
        assert json.loads(captured[0]['condition'])['value']=='medium-A'
        assert answer['appliedQuery']['hosts']==[{'value':host,'match':'exact'}]


def test_raw_records_field_requirement_is_executable_and_pageable():
    def upstream(req):
        if req.url.path=='/api/part/view': return httpx.Response(200,json={'items':[]})
        return httpx.Response(200,json={'ID':12,'name':'E','records':[{'ID':'r','value':'x'*16000}]})
    proposal={'action':{'tool':'object_details','target':{'mode':'id','type':'experiment','id':'12'},'fields':['records']},
              'requirements':[{'quote':'raw records field','role':'filter','path':'action.fields'}]}
    with planned_client([proposal,proposal],upstream) as client:
        answer=send(client,'Show the raw records field of experiment 12. Please answer in English.')
    assert answer['status']=='partial'
    assert answer['visibleFields']['nextCursor']


def test_experiment_id_followed_by_registration_verb_is_not_rejected():
    def upstream(req):
        if req.url.path=='/api/part/view': return httpx.Response(200,json={'items':[]})
        return httpx.Response(200,json={'ID':12,'name':'E','methodID':None,'records':[]})
    proposal={'action':{'tool':'experiment_method','target':{'mode':'id','type':'experiment','id':'12'}}}
    with planned_client([proposal,proposal],upstream) as client:
        answer=send(client,'请查实验 12 登记了哪个方法，给方法编号、标题以及来源链接。')
    assert answer['experimentMethod']['registrationState']=='unregistered'


def test_named_previous_object_and_same_page_have_the_same_identity():
    def upstream(req):
        if req.url.path=='/api/part/view': return httpx.Response(200,json={'items':[{'ID':58,'name':'RBS-Alpha'}]})
        return httpx.Response(200,json={'ID':58,'name':'RBS-Alpha'})
    proposals=[{'action':{'tool':'object_details','target':{'mode':'name','type':'part','value':'RBS-Alpha'}}},
               {'action':{'tool':'object_details','target':{'mode':'reference','type':'part','reference':'demonstrative'}}}]
    with planned_client(proposals,upstream) as client:
        first=send(client,'元件 RBS-Alpha 的信息')
        second=client.post('/assistant/query',json={'requestId':'p2','scopeKey':'fixture','conversationId':first['conversationId'],
                           'message':'这个元件的信息','pageObject':{'type':'part','id':'58'}}).json()
    assert second['status']=='answer'
    assert second['sources'][0]['entityId']=='58'


def test_method_registration_preserves_source_states_and_legacy_zero():
    for values,state in [({},'missing'),({'methodID':None},'null'),({'methodID':''},'empty'),({'methodID':0},None)]:
        def upstream(req):
            if req.url.path=='/api/part/view': return httpx.Response(200,json={'items':[]})
            return httpx.Response(200,json={'ID':12,'name':'E','records':[],**values})
        proposal={'action':{'tool':'experiment_method','target':{'mode':'id','type':'experiment','id':'12'}}}
        with planned_client([proposal],upstream) as client:
            answer=send(client,'实验12的方法编号')
        assert answer['experimentMethod']['registrationState']=='unregistered'
        assert not any(source['entityType']=='method' for source in answer['sources'])
        if state:
            assert answer['display']['columnIssues']==[{'entityType':'experiment','entityId':'12','recordId':None,'column':'methodId','state':state}]
        else:
            assert any(note['code']=='method_zero_sentinel' for note in answer['notices'])


def test_empty_column_reference_repair_identifies_the_parameter_and_keeps_tool():
    planning=[]
    def model(req):
        payload=json.loads(json.loads(req.content)['messages'][1]['content'])
        planning.append(payload)
        proposal={'action':{'tool':'experiment_method','target':{'mode':'reference','type':'experiment','reference':'page'}},
                  'requirements':[{'quote':'方法编号','role':'presentation','path':'presentation.columns'}]}
        if len(planning)>1:
            assert any('presentation.columns' in error and 'populate' in error.lower() for error in payload['validationErrors'])
            proposal['presentation']={'columns':['methodId']}
        return httpx.Response(200,json={'choices':[{'message':{'content':json.dumps(proposal)},'finish_reason':'stop'}]})
    def upstream(req):
        if req.url.path=='/api/part/view': return httpx.Response(200,json={'items':[]})
        return httpx.Response(200,json={'ID':91,'name':'E','records':[],'methodID':0})
    config=Settings(access_mode='shared',scope_confirmed=True,scope_key='fixture',gpcs_url='http://fixture',model_url='http://model/v1',model_name='fixture')
    with TestClient(create_app(config,gpcs_transport=httpx.MockTransport(upstream),model_transport=httpx.MockTransport(model))) as client:
        answer=send(client,'这项实验登记的方法编号是什么？',pageObject={'type':'experiment','id':'91'})
    assert answer['experimentMethod']['registrationState']=='unregistered'
    assert len(planning)==2
