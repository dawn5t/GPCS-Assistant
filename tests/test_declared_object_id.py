import httpx
import pytest

from test_query_followups import part_and_experiment, part_plan, scenario_client


@pytest.mark.parametrize('introduction,expected_read', [
    ('笔记里写的元件编号是 731。', True),
    ('已确认，元件的 ID 是 ７３１。', True),
    ('元件编号为 731。', True),
    ('实验编号是 731。', False),
    ('测量浓度是 731 nM。', False),
    ('记录编号是 731_2。', False),
    ('元件编号是 731|R1。', False),
    ('元件编号是 731.25。', False),
    ('格式示例：元件编号是 731。', False),
    ('注释的原文是“元件编号是 731”。', False),
    ('第一份表里元件编号是 731，另一份表里元件编号是 732。', False),
])
def test_context_association_requires_a_unique_typed_integer(introduction, expected_read):
    question = introduction + '请列出仅经背景关联的实验。'
    draft = part_plan('731', requirements=[
        {'role':'filter', 'path':'action.relationshipKinds', 'quote':'仅经背景关联'}])
    draft['action']['relationshipKinds'] = ['context-records']
    reads = []
    def catalog(request):
        if request.url.path != '/api/part/view':
            reads.append((request.url.path, request.url.params.get('relation')))
        if request.url.path.endswith('/experiments'):
            return httpx.Response(200, json={'partId':731, 'generation':'g1', 'items':[
                {'experimentId':18,'name':'Context experiment','relation':'context','methodId':None,
                 'methodName':None,'methodState':'unregistered','methodSourceState':'null',
                 'evidence':{'recordId':'R','recordIndex':0,'contextId':3},'missing':[]}],
                'total':1,'counts':{'directExperiments':0,'contextExperiments':1,'allExperiments':1},
                'partial':False,'hasMore':False,'nextCursor':None})
        return part_and_experiment(request)
    with scenario_client({question:draft}, catalog) as client:
        client.get('/assistant/capabilities')
        response = client.post('/assistant/query', json={'requestId':'declaration','message':question,
                                                       'locale':'zh','scopeKey':'fixture'})
    if expected_read:
        assert response.status_code == 200, response.text
        assert response.json()['status'] == 'answer'
        assert [s['sourceId'] for s in response.json()['sources']] == ['part:731','experiment:18']
        assert reads == [('/api/part/detail/731', None),('/api/part/731/experiments', 'context')]
    else:
        body = response.json()
        assert (response.status_code == 500 and body['code'] == 'plan_unverified') or (
            response.status_code == 200 and body['status'] == 'clarification')
        assert reads == [] and not body.get('sources')


@pytest.mark.parametrize('message,proposed,corrected,expected_reads', [
    ('不要查元件84，改查元件85的名称。', '85', None, ['85']),
    ('不要查元件84，改查元件85的名称。', '84', None, []),
    ('不要查元件84，改查元件85的名称。', '84', '85', ['85']),
    ('不要查元件84的名称。', '84', None, []),
    ('不要查元件84和元件85的名称。', '85', None, []),
    ('元件84和元件85的名称分别是什么？', '85', None, []),
])
def test_only_read_the_selected_part_after_an_explicit_exclusion(message, proposed, corrected, expected_reads):
    seen = []
    def catalog(request):
        if request.url.path != '/api/part/view':
            seen.append(request.url.path)
        return part_and_experiment(request)

    def draft(payload):
        if payload.get('repair') and corrected:
            return {'changes': [{'field':'action.target', 'operation':'set', 'quote':'改查元件85',
                                 'value':{'mode':'id', 'type':'part', 'id':corrected}}]}
        return {'action':{'tool':'object_details', 'target':{'mode':'id','type':'part','id':proposed},
                          'fields':['name']}}

    with scenario_client({message:draft}, catalog) as client:
        client.get('/assistant/capabilities')
        response = client.post('/assistant/query', json=dict(requestId='switch', scopeKey='fixture', message=message))
    assert seen == ['/api/part/detail/' + identity for identity in expected_reads]
    if expected_reads:
        assert response.status_code == 200 and response.json()['status'] == 'answer'
        assert [item['sourceId'] for item in response.json()['sources']] == ['part:85']
    else:
        assert not response.json().get('sources')
