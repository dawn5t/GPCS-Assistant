import json

import httpx
import pytest

from test_query_followups import ask, scenario_client


@pytest.mark.parametrize('change,operation,expected', [
    ('去掉上限。', 'remove', [('gte', 10)]),
    ('去掉 Speed 的下限。', 'remove', [('lte', 80)]),
    ('把 Speed 上限改成 65。', 'replace', [('gte', 10), ('lte', 65)]),
    ('删那条。', 'remove', None),
])
def test_identify_one_bound_of_the_existing_range(change, operation, expected):
    initial = '查记录条件 Speed >= 10 且记录条件 Speed <= 80 的实验。'
    base = {'action': {'tool':'experiment_search', 'conditions': [
        {'field':'Speed','scope':'record','op':op,'value':value} for op, value in [('gte',10),('lte',80)]]},
        'requirements':[{'role':'filter','path':f'action.conditions[{i}]','quote':quote}
                        for i, quote in enumerate(['Speed >= 10','Speed <= 80'])]}
    action = {'tool':'experiment_search'}
    if operation == 'remove':
        action['removeConditions'] = ['Speed']
        path = 'action.removeConditions[0]'
    else:
        action['conditions'] = [{'field':'Speed','scope':'record','op':'lte','value':65}]
        path = 'action.conditions[0]'
    update = {'continuation':'revision','action':action,
              'requirements':[{'role':'filter','path':path,'quote':change}]}
    reads = []
    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items':[]})
        assert request.url.path == '/api/experiment/search'
        conditions = [json.loads(v) for v in request.url.params.get_list('condition')]
        reads.append([(item['op'],item['value']) for item in conditions])
        return httpx.Response(200, json={'total':0,'generation':'g1','items':[],'hasMore':False,
            'nextCursor':None,'conditionFieldChecks':[{'field':'Speed','state':'present'}]})
    with scenario_client({initial:base, change:update}, upstream) as client:
        client.get('/assistant/capabilities')
        first = ask(client, 'range', initial)
        assert first['status'] == 'empty' and reads == [[('gte', 10), ('lte', 80)]]
        result = ask(client, 'revise', change, first)
        if expected is None:
            assert result['status'] == 'clarification' and result['sources'] == []
            assert len(reads) == 1
            done = ask(client, 'clarified', '上限', result)
            assert done['status'] == 'empty' and reads[1:] == [[('gte', 10)]]
        else:
            assert result['status'] == 'empty' and reads[1:] == [expected]


def test_disambiguating_a_failed_range_revises_that_range():
    def search(lower, upper):
        conditions = [dict(field='Speed', scope='record', op=op, value=n) for op,n in [('gte', lower), ('lte', upper)]]
        return dict(action=dict(tool='experiment_search',conditions=conditions), requirements=[
            dict(role='filter',path=f'action.conditions[{i}]', quote=quote)
            for i,quote in enumerate([f'Speed >= {lower}', f'Speed <= {upper}'])])

    first = '查记录条件 Speed >= 10 且记录条件 Speed <= 80 的实验。'
    second = '查记录条件 Speed >= 20 且记录条件 Speed <= 90 的实验。'
    remove = '删那条。'
    calls = []
    def upstream(req):
        if req.url.path == '/api/part/view':
            return httpx.Response(200,json={'items':[]})
        assert req.url.path == '/api/experiment/search', req.url
        calls.append([json.loads(s)['value'] for s in req.url.params.get_list('condition')])
        if len(calls)==2:
            raise httpx.ReadTimeout('fixture',request=req)
        return httpx.Response(200,json={'total':0,'generation':'g1','items':[],'hasMore':False,
            'nextCursor':None,'conditionFieldChecks':[{'field':'Speed','state':'present'}]})

    with scenario_client({first:search(10,80), second:search(20,90), remove:{
            'continuation':'revision','basis':'failed','action':{'tool':'experiment_search','removeConditions':['Speed']},
            'requirements':[{'role':'filter','path':'action.removeConditions[0]','quote':remove}]}}, upstream) as client:
        client.get('/assistant/capabilities')
        first_answer=ask(client,'s1',first)
        response=client.post('/assistant/query',json={'requestId':'s2','scopeKey':'fixture','message':second,'conversationId':first_answer['conversationId']})
        assert response.status_code==504,response.text
        pending=ask(client,'s3',remove,first_answer)
        assert pending['status']=='clarification',pending['summary']
        answer=ask(client,'s4','上限',pending)
        assert calls==[[10,80],[20,90],[20]]
