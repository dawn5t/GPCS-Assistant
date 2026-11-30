from QueryErrors import expect_plan_unverified
import httpx
import pytest

from test_query_followups import ask, part_and_experiment, part_plan, scenario_client


def test_greeting_between_failed_parent_read_and_retry_preserves_the_bound_record():
    first, parent = '查记录 QA-2_5 的读数。', '在 77 号实验里'
    reads = []
    failed = False
    def catalog(request):
        nonlocal failed
        if request.url.path == '/api/experiment/summaries':
            assert request.url.params.get_list('ID') == ['85']
            return httpx.Response(200, json={'generation':'g1','items':[
                {'ID':85,'name':'Fixture experiment','recordCount':1}]})
        if request.url.path == '/api/experiment/detail/77':
            reads.append(request.url.path)
            if not failed:
                failed = True
                raise httpx.ReadTimeout('temporary timeout', request=request)
            return httpx.Response(200, json={'ID': 77, 'name': 'Run 77', 'records': [
                {'ID':'QA-2_5','name':'Readout','value':0,'unit':''}]})
        return part_and_experiment(request)
    original = {'tool':'record_measurements', 'recordId':'QA-2_5', 'target':{
        'type':'experiment', 'mode':'reference', 'reference':'demonstrative'}}
    retry = {'continuation':'revision', 'basis':'failed', 'action':dict(original, target={
        'type':'experiment', 'mode':'reference', 'reference':'previous'})}
    proposals = {
        '列出元件 84 的关联实验。':part_plan('84'), first:{'action':original},
        parent:{'continuation':'clarification','action':dict(original, target={'type':'experiment','mode':'id','id':'77'})},
        '重试刚才失败的查询':retry,
    }
    with scenario_client(proposals, catalog) as client:
        client.get('/assistant/capabilities')
        previous = ask(client, 'earlier', '列出元件 84 的关联实验。')
        pending = ask(client, 'record', first, previous)
        response = client.post('/assistant/query', json={'requestId':'supply-parent','scopeKey':'fixture',
            'message':parent,'conversationId':pending['conversationId']})
        assert response.status_code == 504
        assert response.json()['conversationId'] == pending['conversationId']
        listed = client.get('/assistant/conversations', params={'scopeKey':'fixture'})
        assert listed.json()['items'][0]['turnCount'] == 2
        assert ask(client, 'hello', '你好', pending)['status'] == 'answer'
        answer = ask(client, 'retry', '重试刚才失败的查询', pending)
        assert [item['sourceId'] for item in answer['sources']] == ['experiment:77']
        assert [(r['recordId'], r['value']) for r in answer['facts']] == [('QA-2_5', 0)]
        history = client.get('/assistant/conversations', params={'scopeKey':'fixture'})
        assert history.json()['items'][0]['turnCount'] == 4
    assert reads == ['/api/experiment/detail/77'] * 2


@pytest.mark.parametrize('followup,explicit,repeat_id', [
    ('回到上次成功的查询，只看直接关联。', True, False),
    ('Go back to the last successful query and show direct associations only.', True, False),
    ('回到元件 84，只看直接关联。', True, True),
    ('只看直接关联。', False, True),
    ('不要回到上次成功的查询，只看直接关联。', False, True),
    ('只看直接关联，表格示例：“上次成功的查询”。', False, False),
    ('虽然上次成功的查询有结果，但这次只看直接关联。', False, False),
    ('上一次成功的查询不是我说的那个，只看直接关联。', False, False),
    ('只看直接关联，表头写元件 84。', False, True),
    ('继续查看这次结果并对比上次成功的查询，只看直接关联。', False, False),
    ('继续查看这次结果并对比元件 84，只看直接关联。', False, True),
    ('继续上次成功的查询，只看直接关联。', True, False),
])
def test_return_to_an_earlier_success_requires_the_user_to_identify_it(followup, explicit, repeat_id):
    first = '列出元件 84 的关联实验。'
    second = '列出元件 85 的关联实验。'
    target = {'type': 'part', 'mode': 'id', 'id': '84'} if repeat_id else {
        'type': 'part', 'mode': 'reference', 'reference': 'previous'}
    revision = {'continuation': 'revision', 'basis': 'last', 'action': {
        'tool': 'part_experiments', 'target': target, 'relationshipKinds': ['direct-records']}}
    if explicit and repeat_id:
        revision['requirements'] = [{'role': 'target', 'path': 'action.target.id', 'quote': '元件 84'}]
    calls = []

    def catalog(request):
        if request.url.path.endswith('/experiments'):
            calls.append((request.url.path, request.url.params['relation']))
            if '/85/' in request.url.path:
                raise httpx.ReadTimeout('unavailable', request=request)
        return part_and_experiment(request)

    with scenario_client({first: part_plan('84'), second: part_plan('85'), followup: revision}, catalog) as client:
        client.get('/assistant/capabilities')
        initial = ask(client, 'first', first)
        assert initial['status'] == 'answer'
        failed = client.post('/assistant/query', json={'requestId': 'second', 'scopeKey': 'fixture',
            'message': second, 'conversationId': initial['conversationId']})
        assert failed.status_code == 504
        calls.clear()
        if explicit:
            answer = ask(client, 'return', followup, initial)
        else:
            expect_plan_unverified(client, 'return', followup, initial)
    if explicit:
        assert answer['status'] == 'answer', answer['summary']
        assert calls == [('/api/part/84/experiments', 'direct')]
    else:
        assert calls == []


def test_new_previous_target_after_preplanning_failure_stays_on_failed_request():
    first, second, followup = '列出元件 84 的关联实验。', '列出元件 85 的关联实验。', '只看直接的。'
    narrowed = {'continuation': 'new', 'action': {'tool': 'part_experiments', 'target': {
        'type': 'part', 'mode': 'reference', 'reference': 'previous'}, 'relationshipKinds': ['direct-records']}}
    fail_probe = False
    paths = []
    def catalog(request):
        if fail_probe and request.url.path == '/api/part/view':
            return httpx.Response(503)
        if request.url.path.endswith('/experiments'):
            paths.append((request.url.path, request.url.params['relation']))
        return part_and_experiment(request)
    with scenario_client({first: part_plan('84'), second: part_plan('85'), followup: narrowed}, catalog) as client:
        client.get('/assistant/capabilities')
        initial = ask(client, 'first', first)
        fail_probe = True
        assert client.post('/assistant/query', json={'requestId': 'second', 'scopeKey': 'fixture', 'message': second,
                           'conversationId': initial['conversationId']}).status_code == 503
        fail_probe = False
        result = ask(client, 'next', followup, initial)
        assert result['status'] == 'answer', result['summary']
    assert paths == [('/api/part/84/experiments', 'all'), ('/api/part/85/experiments', 'direct')]


def test_explicit_selection_of_success_is_preserved_when_model_omits_basis():
    initial='列出元件 84 的关联实验。'
    failed='列出元件 85 的关联实验。'
    change='回到上次成功的查询，只看直接关联。'
    def catalog(request):
        if '/85/experiments' in request.url.path:
            raise httpx.ReadTimeout('unavailable',request=request)
        return part_and_experiment(request)
    proposal={'continuation':'new', 'action':{'tool':'part_experiments', 'target':{
        'type':'part','mode':'reference','reference':'previous'}, 'relationshipKinds':['direct-records']}}
    with scenario_client({initial:part_plan('84'),failed:part_plan('85'),change:proposal},catalog) as client:
        client.get('/assistant/capabilities')
        first=ask(client,'first',initial)
        second=client.post('/assistant/query',json={'requestId':'second','scopeKey':'fixture','message':failed,
                                                  'conversationId':first['conversationId']})
        assert second.status_code == 504
        last=ask(client,'back',change,first)
        assert last['partExperiments']['partId']=='84'
