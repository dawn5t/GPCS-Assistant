import asyncio
import httpx
from assistant.Settings import Settings
from assistant.infrastructure.GPCSClient import GPCS
from assistant.application.query.Retrieval import empty_result
from assistant.contracts.Contracts import Query
from assistant.application.query.Associations import association_page


def test_all_associations_survive_duplicate_prefix_and_page_budget():
    relations = [{'experimentID': 7, 'recordID': f'r{i}', 'partIDs': [12]} for i in range(45)]
    relations.append({'experimentID': 9, 'recordID': 'last', 'partIDs': [12]})
    def upstream(request):
        if request.url.path.endswith('/relationships'):
            page = int(request.url.params['page'])
            start = (page - 1) * 20
            rows = relations if request.url.params['kind'] == 'direct-records' else []
            return httpx.Response(200, json=dict(entityType='part', entityID=12, kind=request.url.params['kind'],
                indexVersion='v1', partial=False, items=rows[start:start+20],
                pagination=dict(page=page,pageSize=20,total=len(rows),hasMore=start+20<len(rows))))
        identity = int(request.url.path.rsplit('/',1)[-1])
        ids = [f'r{i}' for i in range(45)] if identity == 7 else ['last']
        return httpx.Response(200,json=dict(ID=identity,name=f'exp{identity}',records=[dict(ID=i,name='RPU',value=0,unit='',partIDs=[12]) for i in ids]))
    async def run():
        config = Settings(_env_file=None, gpcs_url='http://fixture', http_limit=5)
        state = None
        seen = set()
        for turn in range(10):
            body=Query(requestId=str(turn),scopeKey='fixture',message='all')
            result=empty_result(body,'session'); result['answerLanguage']='zh'
            state = await association_page(GPCS(config,httpx.MockTransport(upstream)), result,
                {'ID':12,'name':'part'},query_id='q',all_results=True,state=state)
            seen.update(row['experimentId'] for row in result['partExperiments']['experiments'])
            if state is None:
                assert result['partExperiments']['coverage']['complete']
                assert result['partExperiments']['coverage']['seenCount']==2
                break
        assert state is None
        assert seen == {'7','9'}
    asyncio.run(run())


def test_default_batch_advances_past_duplicate_prefix_without_repeating_rows():
    rows = {'direct-records': [dict(experimentID=7, recordID=f'r{i}', partIDs=[12]) for i in range(240)]}
    rows['direct-records'].append(dict(experimentID=9, recordID='last', partIDs=[12]))

    async def run():
        state = None
        observed = []
        for _ in range(3):
            result = answer()
            state = await association_page(service(rows), result, {'ID': 12, 'name': 'p'}, query_id='q', state=state)
            observed.extend(row['experimentId'] for row in result['partExperiments']['experiments'])
            if state is None:
                break
        assert state is None
        assert observed == ['7', '9']
        assert result['partExperiments']['coverage']['complete'] is True

    asyncio.run(run())

import pytest
from dataclasses import asdict
from assistant.contracts.Failure import Failure


def service(rows, *, version='v1', fail_detail=None, limit=20, state_bytes=1048576):
    def upstream(request):
        if request.url.path.endswith('/relationships'):
            kind=request.url.params['kind']; page=int(request.url.params['page'])
            selected=rows.get(kind,[]); start=(page-1)*20
            return httpx.Response(200,json=dict(entityType='part',entityID=12,kind=kind,indexVersion=version,
                partial=False,items=selected[start:start+20],pagination=dict(page=page,pageSize=20,total=len(selected),hasMore=start+20<len(selected))))
        if fail_detail:
            return httpx.Response(fail_detail)
        eid=int(request.url.path.rsplit('/',1)[-1])
        identities={row['recordID'] for entries in rows.values() for row in entries if row['experimentID']==eid}
        return httpx.Response(200,json=dict(ID=eid,name=f'exp{eid}',records=[dict(ID=rid,name='RPU',value=1,unit='',partIDs=[12],contextID=4) for rid in identities]))
    config=Settings(_env_file=None,gpcs_url='http://fixture',http_limit=limit,experiment_limit=1,continuation_state_bytes=state_bytes)
    return GPCS(config,httpx.MockTransport(upstream))


def answer():
    value=empty_result(Query(requestId='r',scopeKey='fixture',message='all'),'session')
    value['answerLanguage']='zh'
    return value


def test_page_interior_resumes_without_skipping_unverified_experiments():
    rows={'direct-records':[dict(experimentID=i,recordID='one',partIDs=[12]) for i in (7,8,9)]}
    async def run():
        state=None; observed=[]
        for _ in range(3):
            result=answer()
            state=await association_page(service(rows),result,{'ID':12,'name':'p'},query_id='q',state=state,all_results=True)
            observed.extend(row['experimentId'] for row in result['partExperiments']['experiments'])
        assert observed==['7','8','9']
        assert state is None
        assert result['partExperiments']['coverage']['total']==3
    asyncio.run(run())


def test_failed_detail_keeps_position_and_permission_failure_does_not_mutate_state():
    rows={'direct-records':[dict(experimentID=i,recordID='one',partIDs=[12]) for i in (7,8)]}
    async def run():
        state=await association_page(service(rows),answer(),{'ID':12,'name':'p'},query_id='q',all_results=True)
        before=asdict(state)
        result=answer()
        retry=await association_page(service(rows,fail_detail=503),result,{'ID':12,'name':'p'},query_id='q',state=state,all_results=True)
        assert retry.positions['direct-records'].offset==1
        assert asdict(state)==before
        with pytest.raises(Failure) as denied:
            await association_page(service(rows,fail_detail=403),answer(),{'ID':12,'name':'p'},query_id='q',state=state,all_results=True)
        assert denied.value.status==403
        assert asdict(state)==before
    asyncio.run(run())


def test_changed_generation_and_state_limit_never_claim_complete():
    rows={'direct-records':[dict(experimentID=i,recordID='one',partIDs=[12]) for i in (7,8)]}
    async def run():
        state=await association_page(service(rows),answer(),{'ID':12,'name':'p'},query_id='q',all_results=True)
        with pytest.raises(Failure) as changed:
            await association_page(service(rows,version='v2'),answer(),{'ID':12,'name':'p'},query_id='q',state=state,all_results=True)
        assert changed.value.code=='search_changed'
        result=answer()
        state=await association_page(service(rows,state_bytes=1),result,{'ID':12,'name':'p'},query_id='q',all_results=True)
        assert state is None
        assert result['status']=='partial'
        assert result['partExperiments']['coverage']['complete'] is False
        assert result['partExperiments']['coverage']['nextCursor'] is None
    asyncio.run(run())


def test_same_experiment_relationship_types_merge_without_double_count():
    rows={kind:[dict(experimentID=7,recordID='one',partIDs=[12],contextID=4)] for kind in ('direct-records','context-records')}
    async def run():
        result=answer()
        state=await association_page(service(rows),result,{'ID':12,'name':'p'},query_id='q',all_results=True)
        assert state is None
        assert result['partExperiments']['experiments']==[dict(experimentId='7',relationshipKinds=['context-records','direct-records'],methodId=None)]
        assert result['partExperiments']['coverage']['seenCount']==1
    asyncio.run(run())

def test_requested_method_column_preserves_registered_id_and_source_absence():
    rows={'direct-records':[dict(experimentID=7,recordID='one',partIDs=[12])]}
    async def run():
        for source, expected, issue in [({'methodID':42},'42',None),({},None,'missing'),({'methodID':None},None,'null'),({'methodID':''},None,'empty'),({'methodID':0},None,'null')]:
            client=service(rows)
            original=client.transport.handler
            def upstream(request):
                response=original(request)
                if '/experiment/detail/' in request.url.path:
                    body=response.json();body.update(source)
                    return httpx.Response(200,json=body)
                return response
            client.transport=httpx.MockTransport(upstream)
            result=answer();result['display']={'columns':['methodId'],'columnIssues':[]}
            await association_page(client,result,{'ID':12,'name':'p'},query_id='q',all_results=True)
            assert result['partExperiments']['experiments'][0]['methodId']==expected
            assert result['display']['columnIssues']==([] if issue is None else [dict(entityType='experiment',entityId='7',recordId=None,column='methodId',state=issue)])
    asyncio.run(run())

def test_large_duplicate_set_finishes_through_bounded_requests():
    rows={'direct-records':[dict(experimentID=7,recordID=f'r{i}',partIDs=[12]) for i in range(1300)] + [dict(experimentID=9,recordID='tail',partIDs=[12])]}
    async def run():
        state=None;seen=set();previous_token=None
        for turn in range(35):
            client=service(rows,limit=6)
            result=answer()
            state=await association_page(client,result,{'ID':12,'name':'p'},query_id='q',state=state,all_results=True)
            assert client.calls <= 6
            seen.update(row['experimentId'] for row in result['partExperiments']['experiments'])
            coverage=result['partExperiments']['coverage']
            if state is None:
                assert coverage['complete'] and coverage['total']==2
                break
            assert coverage['complete'] is False and coverage['total'] is None
            assert state.token != previous_token
            previous_token=state.token
        assert state is None
        assert seen=={'7','9'}
    asyncio.run(run())


@pytest.mark.parametrize('bad', [{'items':[None]}, {'items':[3]}, {'indexVersion':42}, {'pagination':[]}])
def test_invalid_relationship_response_is_reported_as_upstream_failure(bad):
    async def run():
        client=service({'direct-records':[dict(experimentID=7,recordID='one',partIDs=[12])]})
        original=client.transport.handler
        def upstream(request):
            response=original(request)
            if request.url.path.endswith('/relationships'):
                body=response.json();body.update(bad)
                return httpx.Response(200,json=body)
            return response
        client.transport=httpx.MockTransport(upstream)
        with pytest.raises(Failure) as invalid:
            await association_page(client,answer(),{'ID':12,'name':'p'},query_id='q',all_results=True)
        assert invalid.value.code=='upstream_invalid'
    asyncio.run(run())


def test_association_list_omits_unrequested_measurement_values():
    async def run():
        result=answer()
        client=service({'direct-records':[dict(experimentID=7,recordID='one',partIDs=[12])]})
        await association_page(client,result,{'ID':12,'name':'p'},query_id='q',all_results=True)
        assert result['facts']==[]
        assert result['partExperiments']['experiments'][0]['experimentId']=='7'
        assert any(source['sourceId']=='experiment:7' for source in result['sources'])
    asyncio.run(run())
