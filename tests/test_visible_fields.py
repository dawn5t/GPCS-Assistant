import pytest
import httpx
from fastapi.testclient import TestClient
from assistant.App import create_app
from test_query import ask, configured


def upstream(request):
    if request.url.path == '/api/part/view':
        return httpx.Response(200,json={'items': []})
    if request.url.path == '/api/part/detail/1211':
        return httpx.Response(200,json={'ID':1211,'name':'fixture','sequence':'ACGT','note':None,'startSite':0,'features':[{'type':'CDS','location':{'start':0,'end':4}}]})
    return httpx.Response(404)


def test_sequence_field_keeps_actual_value_and_source():
    with TestClient(create_app(configured(),gpcs_transport=httpx.MockTransport(upstream))) as client:
        response=ask(client,message='元件1211的序列',pageObject=None)
        assert response.status_code == 200
        result=response.json()
        assert result['visibleFields']['fields']==[{'name':'sequence','value':'ACGT','state':'present','representation':'value','offset':None,'totalCharacters':None}]
        assert result['sources'][0]['sourceId']=='part:1211'
        assert 'ACGT' in result['summary']


def test_null_zero_missing_and_feature_structure_are_distinct():
    with TestClient(create_app(configured(),gpcs_transport=httpx.MockTransport(upstream))) as client:
        for field,state,value in [('备注','null',None),('起始位点','present',0),('区段','missing',None)]:
            answer=ask(client,requestId=field.encode().hex(),message='元件1211的'+field,pageObject=None).json()
            assert answer['visibleFields']['fields'][0]['state']==state
            assert answer['visibleFields']['fields'][0]['value']==value
        feature=ask(client,requestId='feature',message='元件1211的标注',pageObject=None).json()
        assert feature['visibleFields']['fields'][0]['value'][0]['location']['start']==0


def test_segment_and_history_revoke_keep_public_fields_guarded():
    revoked=False
    def handler(request):
        if request.url.path=='/api/part/detail/1211':
            return httpx.Response(403) if revoked else httpx.Response(200,json={'ID':1211,'name':'long','sequence':'A'*100+'C'*100})
        return upstream(request)
    with TestClient(create_app(configured(visible_text_chars=100),gpcs_transport=httpx.MockTransport(handler))) as client:
        answer=ask(client,message='元件1211的序列第2段',pageObject=None).json()
        assert answer['visibleFields']['page']==2
        assert answer['visibleFields']['pageCount']==2
        revoked=True
        history=client.get('/assistant/conversations/'+answer['conversationId'],params={'scopeKey':'fixture-v1'})
        assert history.status_code==403
        assert 'AAAA' not in history.text


def test_calibration_and_originals_sources_are_verified_without_private_paths():
    def handler(request):
        if request.url.path=='/api/calibration/detail/2':
            return httpx.Response(200,json={'ID':2,'name':'calibration fixture','date':'2026-11-13','author':'Lab','partIDs':[1211],'contextIDs':[3],'experimentIDs':[8]})
        if request.url.path=='/api/part/1211/originals':
            return httpx.Response(200,json={'items':[{'uploadID':'upload-1','filename':'test.gb','format':'Genbank','size':10,'sha256':'a'*64,'privatePath':'SECRET'}]})
        return upstream(request)
    with TestClient(create_app(configured(),gpcs_transport=httpx.MockTransport(handler))) as client:
        calibration=ask(client,message='校准2的信息',pageObject=None).json()
        assert calibration['sources'][0]['entityType']=='calibration'
        assert '1211' in calibration['summary']
        originals=ask(client,requestId='original',message='元件1211的原件',pageObject=None).json()
        assert originals['visibleFields']['fields'][0]['value'][0]['filename']=='test.gb'
        assert 'SECRET' not in str(originals)


def test_method_body_search_finds_text_absent_from_title():
    def handler(request):
        if request.url.path=='/api/method/view':
            return httpx.Response(200,json={'items':[{'ID':3,'name':'培养方案'}]})
        if request.url.path=='/api/method/detail/3':
            return httpx.Response(200,json={'ID':3,'name':'培养方案','operations':[{'name':'培养','description':'将酵母置于培养基。'}]})
        return upstream(request)
    with TestClient(create_app(configured(),gpcs_transport=httpx.MockTransport(handler))) as client:
        result=ask(client,message='查找步骤包含酵母的方法',pageObject=None).json()
        assert '将酵母置于培养基' in result['summary']
        assert result['sources'][0]['sourceId']=='method:3'


def test_explicit_catalog_field_query_checks_values_not_just_names():
    def handler(request):
        if request.url.path=='/api/part/view':
            rows=[{'ID':1211,'name':'fixture'}] if request.url.params.get('filter') else []
            return httpx.Response(200,json={'items':rows})
        if request.url.path=='/api/part/detail/1211':
            return httpx.Response(200,json={'ID':1211,'name':'fixture','functionality':'CDS','sequence':'ACGT'})
        return upstream(request)
    with TestClient(create_app(configured(),gpcs_transport=httpx.MockTransport(handler))) as client:
        answer=ask(client,message='查找功能为CDS的元件',pageObject=None).json()
        assert answer['sources'][0]['sourceId']=='part:1211'
        assert 'CDS' in answer['summary']


@pytest.mark.parametrize('kind,word,field,value',[
 ('context','遗传背景','结构',{'name':'plasmid','children':[]}),
 ('experiment','实验','分布',[{'ID':'r1','name':'fluorescence','value':0,'measure':{'value':0,'unit':'AU','distribution':{'values':[0,1],'densities':[2,3]}}}]),
 ('method','方法','作者','Lab'),('part','元件','属性',{'strength':[{'measure':{'value':0,'unit':'RPU'}}]})])
def test_each_object_field_by_id_and_name(kind,word,field,value):
    key={'结构':'unit','分布':'records','作者':'author','属性':'properties'}[field]
    def handler(request):
        if request.url.path==f'/api/{kind}/view':
            return httpx.Response(200,json={'items':[{'ID':7,'name':'field fixture'}] if request.url.params.get('filter') else []})
        if request.url.path==f'/api/{kind}/detail/7':
            return httpx.Response(200,json={'ID':7,'name':'field fixture',key:value})
        return upstream(request)
    with TestClient(create_app(configured(),gpcs_transport=httpx.MockTransport(handler))) as client:
        for index,target in enumerate([word+'7',word+'「field fixture」']):
            result=ask(client,requestId=f'field-{index}',message=target+'的'+field,pageObject=None).json()
            assert result['visibleFields']['fields'][0]['value']==value


def test_context_relationship_fields_keep_page_evidence_and_record_id_selection():
    def handler(request):
        if request.url.path=='/api/context/detail/7':
            return httpx.Response(200,json={'ID':7,'name':'context','host':'yeast'})
        if request.url.path=='/api/context/7/relationships':
            return httpx.Response(200,json={'entityType':'context','entityID':7,'kind':'structural-parts','indexVersion':'g1','partial':False,
                'items':[{'partID':1211,'partName':'fixture','missing':[]}], 'pagination':{'page':1,'pageSize':20,'total':1,'hasMore':False}})
        if request.url.path=='/api/experiment/detail/7':
            return httpx.Response(200,json={'ID':7,'name':'experiment','records':[{'ID':'r1','value':0},{'ID':'r2','value':9}]})
        return upstream(request)
    with TestClient(create_app(configured(),gpcs_transport=httpx.MockTransport(handler))) as client:
        related=ask(client,message='遗传背景7的关联元件',pageObject=None).json()
        assert 'visibleFields' in related, related
        assert related['visibleFields']['fields'][0]['value']['items']==[{'partID':1211,'partName':'fixture','missing':[]}]
        record=ask(client,requestId='record',message='实验7的记录原值，记录ID=r1',pageObject=None).json()
        assert record['visibleFields']['fields'][0]['value']==[{'ID':'r1','value':0}]



@pytest.mark.parametrize('kind,question',[('part','元件1211的原件'),('context','遗传背景7的结构'),('experiment','实验7的作者'),('method','方法7的引用'),('calibration','校准7的信息')])
def test_field_permission_denial_returns_no_evidence(kind,question):
    def handler(request):
        if request.url.path.startswith(f'/api/{kind}/detail/'):
            return httpx.Response(403)
        return upstream(request)
    with TestClient(create_app(configured(),gpcs_transport=httpx.MockTransport(handler))) as client:
        response=ask(client,message=question,pageObject=None)
        assert response.status_code==403
        assert 'sources' not in response.json()


@pytest.mark.parametrize('question', ['查找步骤包含酵母的方法第2页', '查找步骤包含酵母的方法，第2页'])
def test_native_method_body_pages_follow_generation_cursor_and_keep_original_steps(question):
    def handler(request):
        if request.url.path=='/api/method/search':
            second=request.url.params.get('cursor')=='next'
            return httpx.Response(200,json={'items':[{'methodId':4 if second else 3,'name':'方法B' if second else '方法A','steps':[{'index':2,'name':'培养','description':'酵母原始步骤'}]}], 'total':2,'hasMore':not second,'nextCursor':None if second else 'next','generation':'g1'})
        if request.url.path=='/api/method/detail/4':
            return httpx.Response(200,json={'ID':4,'name':'方法B','operations':[{'name':'准备','description':'准备'},{'name':'培养','description':'酵母原始步骤'}]})
        return upstream(request)
    with TestClient(create_app(configured(),gpcs_transport=httpx.MockTransport(handler))) as client:
        result=ask(client,message=question,pageObject=None).json()
        assert {key: result['methodSearch'][key] for key in ('page','pageSize','total','hasMore','generation')}=={'page':2,'pageSize':8,'total':2,'hasMore':False,'generation':'g1'}
        assert result['methodSearch']['queryId']
        assert result['methodSearch']['nextCursor'] is None
        assert result['sources'][0]['sourceId']=='method:4'
        assert '酵母原始步骤' in result['summary']


@pytest.mark.parametrize('failure',[403,409])
def test_method_search_denial_or_generation_change_never_returns_partial_evidence(failure):
    def handler(request):
        if request.url.path=='/api/method/search':
            if request.url.params.get('cursor'):
                return httpx.Response(failure)
            return httpx.Response(200,json={'items':[],'total':2,'hasMore':True,'nextCursor':'next','generation':'v1'})
        return upstream(request)
    with TestClient(create_app(configured(),gpcs_transport=httpx.MockTransport(handler))) as client:
        response=ask(client,message='查找步骤包含酵母的方法第2页',pageObject=None)
        assert response.status_code==failure
        assert 'sources' not in response.json()


def test_all_metadata_preserves_fields_and_long_record_segments():
    def handler(request):
        if request.url.path=='/api/experiment/detail/7':
            return httpx.Response(200,json={'ID':7,'name':'bulk','author':'Lab','date':'2026-11-13','methodID':0,'references':[],
                'records':[{'ID':f'r{i}','value':i,'name':'x'*40,'methodID':None} for i in range(20)]})
        return upstream(request)
    with TestClient(create_app(configured(visible_text_chars=100),gpcs_transport=httpx.MockTransport(handler))) as client:
        result=ask(client,message='实验7的全部字段第2段',pageObject=None).json()
        assert result['visibleFields']['page']==2
        field=result['visibleFields']['fields'][0]
        assert field['representation']=='json-fragment'
        assert len(field['value'])<=100
        assert len(str(result))<3000



def test_mixed_sequence_length_and_note_keep_both_fields():
    with TestClient(create_app(configured(),gpcs_transport=httpx.MockTransport(upstream))) as client:
        result=ask(client,message='元件1211序列长度和备注',pageObject=None).json()
        fields={item['name']:item for item in result['visibleFields']['fields']}
        assert fields['sequenceLength']['value']==4
        assert fields['note']['state']=='null'
        assert 'sequence' not in fields


@pytest.mark.parametrize('records',[None,[],[{'ID':'r1','value':0}]])
def test_record_selection_handles_null_empty_and_known_records(records):
    def handler(request):
        if request.url.path=='/api/experiment/detail/7':
            return httpx.Response(200,json={'ID':7,'name':'exp','records':records})
        return upstream(request)
    with TestClient(create_app(configured(),gpcs_transport=httpx.MockTransport(handler))) as client:
        response=ask(client,message='实验7的记录原值，记录ID=r1',pageObject=None)
        assert response.status_code==(502 if records is None else 200)


def test_long_sequence_fragments_reconstruct_exact_value_without_repeating_whole_field():
    value='ACGT'*80
    def handler(request):
        if request.url.path=='/api/part/detail/1211':
            return httpx.Response(200,json={'ID':1211,'name':'long','sequence':value})
        return upstream(request)
    pieces=[]
    with TestClient(create_app(configured(visible_text_chars=100),gpcs_transport=httpx.MockTransport(handler))) as client:
        for page in range(1,5):
            answer=ask(client,requestId=f'fragment{page}',message=f'元件1211的序列第{page}段',pageObject=None).json()
            field=answer['visibleFields']['fields'][0]
            assert len(field['value'])<=100
            assert field['offset']==(page-1)*100
            pieces.append(field['value'])
    assert ''.join(pieces)==value


@pytest.mark.parametrize('item,status', [({'partID':1211,'partName':'p','missing':[],'privatePath':'SECRET'},200),({'partID':1211},502)])
def test_structural_relationship_projection_rejects_missing_fields_and_drops_private_keys(item,status):
    def handler(request):
        if request.url.path=='/api/context/detail/7':
            return httpx.Response(200,json={'ID':7,'name':'context','host':'yeast'})
        if request.url.path=='/api/context/7/relationships':
            return httpx.Response(200,json={'entityType':'context','entityID':7,'kind':'structural-parts','indexVersion':'g1','partial':False,
                'items':[item], 'pagination':{'page':1,'pageSize':20,'total':1,'hasMore':False}})
        return upstream(request)
    with TestClient(create_app(configured(),gpcs_transport=httpx.MockTransport(handler))) as client:
        response=ask(client,message='遗传背景7的关联元件',pageObject=None)
        assert response.status_code==status
        assert 'SECRET' not in response.text


def test_nested_public_projection_drops_private_fields_but_retains_zero_distribution_and_qualifiers():
    def handler(request):
        if request.url.path=='/api/experiment/detail/7':
            return httpx.Response(200,json={'ID':7,'name':'exp','records':[{'ID':'r1','privatePath':'SECRET','value':0,'measure':{'value':0,'privatePath':'SECRET','distribution':{'values':[0],'densities':[1]}}}]})
        if request.url.path=='/api/part/detail/1211':
            return httpx.Response(200,json={'ID':1211,'name':'p','sourceFiles':[{'format':'Genbank','privatePath':'SECRET'}], 'features':[{'qualifiers':{'custom':['retained']}}]})
        return upstream(request)
    with TestClient(create_app(configured(),gpcs_transport=httpx.MockTransport(handler))) as client:
        record=ask(client,message='实验7的记录原值',pageObject=None).json()
        assert 'SECRET' not in str(record)
        assert record['visibleFields']['fields'][0]['value'][0]['measure']['distribution']['values']==[0]
        part=ask(client,requestId='private-part',message='元件1211的来源文件和标注',pageObject=None).json()
        assert 'SECRET' not in str(part)
        assert 'retained' in str(part)
