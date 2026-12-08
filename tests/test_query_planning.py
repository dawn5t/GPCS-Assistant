from QueryErrors import expect_plan_unverified
from ModelReplies import model_content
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
        return httpx.Response(200,json={'choices':[{'message':{'content':model_content(req, proposal)},'finish_reason':'stop'}]})
    config=Settings(access_mode='shared',scope_confirmed=True,scope_key='fixture',query_orchestrator_mode='legacy',gpcs_url='http://fixture',model_url='http://model/v1',model_name='fixture')
    with TestClient(create_app(config,gpcs_transport=httpx.MockTransport(upstream),model_transport=httpx.MockTransport(model))) as client:
        client.get('/assistant/capabilities')
        answer=client.post('/assistant/query',json={'requestId':'p1','scopeKey':'fixture','message':'这项实验登记的方法编号是什么？请列成表并附来源。','pageObject':{'type':'experiment','id':'79'}}).json()
    assert answer['experimentMethod']['registrationState']=='unregistered'
    assert '/api/experiment/detail/79' in calls


def planned_client(proposals, upstream, **settings):
    proposals=iter(proposals)
    def model(req):
        return httpx.Response(200,json={'choices':[{'message':{'content':model_content(req, next(proposals))},'finish_reason':'stop'}]})
    settings.setdefault('query_orchestrator_mode', 'legacy')
    config=Settings(access_mode='shared',scope_confirmed=True,scope_key='fixture',gpcs_url='http://fixture',model_url='http://model/v1',model_name='fixture', **settings)
    return TestClient(create_app(config,gpcs_transport=httpx.MockTransport(upstream),model_transport=httpx.MockTransport(model)))


@pytest.mark.parametrize('path,question,quote,content,expected', [
    ('action.content', '给我实验“Fixture A”的登记方法及来源。', '登记方法及来源', 'registration', 'answer'),
    ('action.tool', 'Show the registered method for experiment "Fixture A".', 'registered method', 'registration', 'answer'),
    ('action.tool', '『Fixture A』这个实验登记了哪个方法？', '登记了哪个方法', 'registration', 'answer'),
    ('action.tool', '表头写「Fixture A」。「Fixture B」这个实验登记了哪个方法？',
     '登记了哪个方法', 'registration', None),
    ('action.content', 'Show the registered method’s steps for experiment "Fixture A".', 'steps', 'steps', 'answer'),
    ('action.content', '查实验“Fixture A”的登记方法。不要步骤。', '登记方法', 'steps', None),
    ('action.content', '查实验“Fixture A”的登记方法。表头写步骤。', '步骤', 'steps', None),
    ('action.content', 'Show an overview of experiment "Fixture A".', 'overview', 'registration', None),
    ('action.tool', '查看实验“Fixture A”的概览。格式示例：登记方法。', '登记方法', 'registration', None),
])
def test_method_operation_evidence_is_bound_to_the_requested_read(path, question, quote, content, expected):
    reads = []

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(request.url.path)
        if request.url.path == '/api/experiment/view':
            return httpx.Response(200, json={'items': [{'ID': 77, 'name': 'Fixture A'}]})
        if request.url.path == '/api/experiment/detail/77':
            return httpx.Response(200, json={'ID': 77, 'name': 'Fixture A', 'records': [], 'methodID': 42})
        assert request.url.path == '/api/method/detail/42'
        return httpx.Response(200, json={'ID': 42, 'name': 'Fixture Method', 'operations': []})

    proposal = dict(action=dict(tool='experiment_method', content=content,
                    target=dict(type='experiment', mode='name', value='Fixture A')),
                    requirements=[dict(path=path, role='presentation', quote=quote)])
    with planned_client([proposal, {'changes': []}], upstream) as client:
        if expected is None:
            expect_plan_unverified(client, 'method-evidence', question)
            assert reads == []
            return
        answer = send(client, question)
    assert answer.get('status') == expected, answer
    assert reads == ['/api/experiment/view', '/api/experiment/detail/77', '/api/method/detail/42']
    assert {item['sourceId'] for item in answer['sources']} == {'experiment:77', 'method:42'}
    if content == 'registration':
        assert answer['experimentMethod']['registrationState'] == 'verified'


@pytest.mark.parametrize('question', [
    '帮我核实实验 77 实际登记的方法，给出实验和方法的入口。',
    '用实验编号 77 查实际登记的方法并把方法名写在表头。',
])
@pytest.mark.parametrize('targets_page', [False, True])
def test_registered_method_for_an_explicit_experiment_overrides_the_page(question, targets_page):
    reads = []

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(request.url.path)
        if request.url.path == '/api/experiment/detail/77':
            return httpx.Response(200, json={'ID': 77, 'name': 'Fixture A', 'records': [], 'methodID': 42})
        if request.url.path == '/api/experiment/detail/78':
            return httpx.Response(200, json={'ID': 78, 'name': 'Fixture B', 'records': [], 'methodID': 42})
        assert request.url.path == '/api/method/detail/42'
        return httpx.Response(200, json={'ID': 42, 'name': 'Fixture Method', 'operations': []})

    proposal = {'action': {'tool': 'experiment_method', 'content': 'registration',
                           'target': {'type': 'experiment', 'mode': 'id', 'id': '77'}},
                'requirements': [{'path': 'action.content', 'role': 'target', 'quote': '实际登记的方法'}]}
    if targets_page:
        proposal['action']['target'] = {'type': 'experiment', 'mode': 'reference', 'reference': 'page'}
    page = {'type': 'experiment', 'id': '78'}
    with planned_client([proposal, {'changes': []}], upstream) as client:
        if targets_page:
            expect_plan_unverified(client, 'registration-page', question, pageObject=page)
            assert reads == []
            return
        answer = send(client, question, pageObject=page)
    assert answer['status'] == 'answer', answer
    assert reads == ['/api/experiment/detail/77', '/api/method/detail/42']
    assert {item['sourceId'] for item in answer['sources']} == {'experiment:77', 'method:42'}


@pytest.mark.parametrize('question,quote,allowed', [
    ('Which method does experiment 77 have on file? Include a source I can open.', 'experiment 77', True),
    ('Which registered method does experiment 77 rely on? Include the source.', 'experiment 77 rely on', True),
    ('Please retrieve the registered method for experiment 77 filed here.', 'experiment 77', True),
    ('实验 77 填报了什么方法？给我来源。', '实验 77', True),
    ('Which method does experiment ７７ have on file?', 'experiment ７７', True),
    ('Which method does experiment 78 have on file?', 'experiment 78', False),
    ('Which method does experiment 177 have on file?', '77', False),
    ('Which methods do experiment 77 rely on and experiment 78 carry?', 'experiment 77', False),
    ('Do not check experiment 77 or read its registered method.', 'experiment 77', False),
    ('Check the method for the experiment on this page. Format example: experiment 77 have on file?',
     'experiment 77', False),
    ('Keep the table heading experiment 77 saved method.', 'experiment 77', False),
    ('Which method does experiment 77 milliliters refer to?', 'experiment 77', False),
    ('Show experiment 77 Blue Run in the directory.', 'experiment 77', False),
    ('For this experiment 77 samples were tested. Which method is registered for the experiment on this page?',
     'experiment 77', False),
    ('Which method does the current experiment use? Do not look at experiment 77 for this.', 'experiment 77', False),
    ('Find the registered method for the experiment named Experiment 77 Pilot.', 'Experiment 77', False),
    ('Find the registered method for the experiment named Experiment 77.', 'Experiment 77', False),
    ('Which method is registered on this page? Use experiment 77 registered method as the caption.',
     'experiment 77', False),
])
def test_id_cited_in_the_query_is_independent_of_the_following_verb(question, quote, allowed):
    reads = []

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(request.url.path)
        if request.url.path == '/api/experiment/detail/77':
            return httpx.Response(200, json={'ID': 77, 'name': 'Fixture', 'records': [], 'methodID': 42})
        assert request.url.path == '/api/method/detail/42'
        return httpx.Response(200, json={'ID': 42, 'name': 'Fixture Method', 'operations': []})

    proposal = {'action': {'tool': 'experiment_method', 'target': {'type': 'experiment', 'mode': 'id', 'id': '77'}},
                'presentation': {'columns': ['methodId', 'source'], 'includeSources': True},
                'requirements': [{'path': 'action.target.id', 'role': 'target', 'quote': quote, 'source': 'current'}]}
    with planned_client([proposal, {'changes': []}], upstream) as client:
        page = {'type': 'experiment', 'id': '78'}
        if not allowed:
            expect_plan_unverified(client, 'typed-experiment-id', question, pageObject=page)
            assert reads == []
            return
        answer = send(client, question, pageObject=page)
    assert reads == ['/api/experiment/detail/77', '/api/method/detail/42']
    assert answer['status'] == 'answer'
    assert answer['experimentMethod']['methodId'] == '42'
    assert answer['display']['columns'] == ['methodId', 'source']
    assert {item['sourceId'] for item in answer['sources']} == {'experiment:77', 'method:42'}


@pytest.mark.parametrize('message,read_page', [
    ('Which method does experiment 77 have on file?', False),
    ('For this experiment 77 samples were tested. Which method is registered for the experiment on this page?', True),
    ('Which method is registered on this page? Use experiment 77 registered method as the caption.', True),
    ('Read the registered method for experiment ID 77 and use its name as the caption.', False),
    ('Read the registered method for experiment 77 and put the method name in the header.', False),
])
def test_page_plan_is_checked_against_the_requested_experiment(message, read_page):
    reads = []

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(request.url.path)
        return httpx.Response(200, json={'ID': 78, 'name': 'Current page', 'records': [], 'methodID': None})

    wrong_page = {'action': {'tool': 'experiment_method',
                             'target': {'type': 'experiment', 'mode': 'reference', 'reference': 'page'}}}
    with planned_client([wrong_page, {'changes': []}], upstream) as client:
        page = {'type': 'experiment', 'id': '78'}
        if not read_page:
            expect_plan_unverified(client, 'explicit-experiment', message, pageObject=page)
            assert reads == []
            return
        answer = send(client, message, pageObject=page)
    assert reads == ['/api/experiment/detail/78']
    assert [source['sourceId'] for source in answer['sources']] == ['experiment:78']


@pytest.mark.parametrize('question,quote,registered', [
    ('实验号 77；请帮我确认方法登记这一栏究竟是有条目还是空的，给我出处。',
     '方法登记这一栏究竟是有条目还是空的', False),
    ('Experiment 77. Is the method registration field populated or blank? Include the source.',
     'method registration field populated or blank', True),
    ('Read experiment 77 and show its stored methodID. Format example: “method registration field blank”.',
     'stored methodID', None),
    ('实验编号 77。方法登记是有条目还是空的？算了，只查原字段 methodID。', '原字段 methodID', None),
    ('实验编号 77。无论方法登记是有条目还是空的，只查原始方法编号。', '原始方法编号', None),
    ('Experiment 77. Regardless of whether the method registration field is blank, show only the stored method ID.',
     'stored method ID', None),
    ('Experiment 77. Is the method registration field populated or blank? Use methodID as the column heading.',
     'method registration field populated or blank', True),
    ('实验号 77。请确认方法登记这一栏究竟是有条目还是空的，表头写成 methodID。',
     '方法登记这一栏究竟是有条目还是空的', True),
    ('Experiment 77. Do not show the stored methodID. Is the method registration field populated or blank?',
     'method registration field populated or blank', True),
])
def test_method_status_uses_the_verified_registration_when_the_model_picks_the_raw_field(question, quote, registered):
    reads = []

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(request.url.path)
        if request.url.path == '/api/experiment/detail/77':
            return httpx.Response(200, json={'ID': 77, 'name': 'E77', 'records': [],
                                            'methodID': None if registered is False else 42})
        assert request.url.path == '/api/method/detail/42'
        return httpx.Response(200, json={'ID': 42, 'name': 'Fixture Method', 'operations': []})

    proposal = {'action': {'tool': 'object_details', 'target': {'type': 'experiment', 'mode': 'id', 'id': '77'},
                           'fields': ['methodID']},
                'requirements': [{'role': 'presentation', 'quote': quote,
                                  'path': 'action.fields[0]' if registered is None else 'presentation.columns'}]}
    with planned_client([proposal, {'changes': []}], upstream) as client:
        answer = send(client, question, pageObject={'type': 'experiment', 'id': '78'})
    assert answer.get('status') == ('empty' if registered is False else 'answer'), answer
    assert reads == ['/api/experiment/detail/77'] + (['/api/method/detail/42'] if registered else [])
    assert {item['sourceId'] for item in answer['sources']} == (
        {'experiment:77', 'method:42'} if registered else {'experiment:77'}
    )
    if registered is None:
        assert answer['experimentMethod'] is None
    else:
        assert answer['experimentMethod']['registrationState'] == ('verified' if registered else 'unregistered')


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
        expect_plan_unverified(client, 'p1', '当前元件的信息',pageObject={'type':'part','id':'58'})
    assert not any('/detail/' in path for path in reads)


def test_title_number_cannot_override_a_page_reference():
    reads = []

    def catalog(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(request.url.path)
        identity = int(request.url.path.rsplit('/', 1)[-1])
        return httpx.Response(200, json={'ID': identity, 'name': 'Current page part'})

    question = '表头写编号 58 这个元件。这个元件的名称是什么？'
    draft = {'action': {'tool': 'object_details', 'fields': ['name'],
                        'target': {'mode': 'id', 'type': 'part', 'id': '58'}}}
    correct = {'changes': [{'operation': 'set', 'field': 'action.target', 'quote': '这个元件的名称',
                             'value': {'mode': 'reference', 'type': 'part', 'reference': 'page'}}]}
    with planned_client([draft, correct], catalog) as client:
        answer = send(client, question, pageObject={'type': 'part', 'id': '99'})
    assert reads == ['/api/part/detail/99']
    assert [source['sourceId'] for source in answer['sources']] == ['part:99']


@pytest.mark.parametrize('kind', ['part', 'experiment'])
def test_postposed_name_binds_the_original_entity_type(kind):
    question = '「Fixture A」这个元件的名称是什么？'
    draft = {'action': {'tool': 'object_details', 'fields': ['name'],
                        'target': {'mode': 'name', 'type': kind, 'value': 'Fixture A'}}}
    reads = []

    def catalog(request):
        path = request.url.path
        if path == '/api/part/view' and not request.url.params.get('filter'):
            return httpx.Response(200, json={'items': []})
        reads.append(path)
        if path.endswith('/view'):
            return httpx.Response(200, json={'items': [{'ID': 85, 'name': 'Fixture A'}]})
        return httpx.Response(200, json={'ID': 85, 'name': 'Fixture A', 'records': []})

    with planned_client([draft, {'changes': []}], catalog) as client:
        if kind == 'experiment':
            expect_plan_unverified(client, 'postposed-type', question)
            assert not reads
            return
        answer = send(client, question)
    assert reads == ['/api/part/view', '/api/part/detail/85']
    assert [source['sourceId'] for source in answer['sources']] == ['part:85']


def test_missing_condition_cannot_execute_host_only_search():
    reads=[]
    def upstream(req):
        reads.append(req.url.path)
        return httpx.Response(200,json={'items':[]})
    bad={'action':{'tool':'experiment_search','hosts':[{'value':'Saccharomyces cerevisiae'}]}}
    with planned_client([bad,bad],upstream) as client:
        expect_plan_unverified(client, 'p1', '同时满足宿主 Saccharomyces cerevisiae 和 Condition 为 SD-ALL_40h 的实验')
    assert not any('experiment/search' in path for path in reads)


@pytest.mark.parametrize('model_combination', [None, 'and', 'or'])
@pytest.mark.parametrize('question', [
    '查培养基为“LB”或者宿主是“Host-A”的实验。',
    'Find experiments where Medium = "LB" or the host is "Host-A".',
    'Find experiments where the host is "Host-A" or the Medium is "LB".',
])
def test_unsupported_condition_combination_explains_the_supported_query(model_combination, question):
    reads = []

    def upstream(request):
        reads.append(request.url.path)
        return httpx.Response(200, json={'items': []})

    proposal = {'action': {'tool': 'unsupported', 'reason': 'condition_combination'}}
    if model_combination:
        proposal = {
            'action': {'tool': 'experiment_search', 'combination': model_combination,
                       'hosts': [{'value': 'Host-A'}],
                       'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'LB'}]},
            'requirements': [
                {'role': 'filter', 'path': 'action.hosts[0].value', 'quote': 'Host-A'},
                {'role': 'filter', 'path': 'action.conditions[0].value', 'quote': 'LB'},
            ],
        }
    with planned_client([proposal, {'changes': []}], upstream) as client:
        answer = send(client, question)
    assert answer['status'] == 'unsupported'
    assert '同一条记录' in answer['summary'] or 'same record' in answer['summary']
    assert answer['sources'] == []
    assert all(path == '/api/part/view' for path in reads)


@pytest.mark.parametrize('model_combination,values', [('or', ['Alpha', 'Beta']), ('and', ['Alpha'])])
@pytest.mark.parametrize('separator', [' ', ', '])
def test_two_alternatives_for_one_condition_report_the_capability_limit(model_combination, values, separator):
    reads = []

    def catalog(request):
        reads.append(request.url.path)
        return httpx.Response(200, json={'items': []})

    action = dict(tool='experiment_search', combination=model_combination, hosts=[dict(value='Host-A')],
                  conditions=[dict(field='Medium', op='eq', value=value) for value in values])
    requirements = [dict(role='filter', path='action.hosts[0].value', quote='Host-A')]
    requirements.extend(dict(role='filter', path=f'action.conditions[{i}].value', quote=value)
                        for i, value in enumerate(values))
    question = f'Find experiments for host Host-A with medium exactly Alpha{separator}or exactly Beta on the same row.'

    with planned_client([dict(action=action, requirements=requirements), {'changes': []}], catalog) as client:
        answer = send(client, question)
    assert answer['status'] == 'unsupported'
    assert 'same record' in answer['summary']
    assert 'Which value should I check first?' in answer['summary']
    assert not answer['sources']
    assert all(path == '/api/part/view' for path in reads)


@pytest.mark.parametrize('reply,proposed,expected', [
    ('先单独查 Beta 这一种，宿主和输出列沿用前面。', 'Beta', 'Beta'),
    ('先查 Alpha。', 'Alpha', 'Alpha'),
    ('先选第二项。仍用原宿主和实验编号、来源。', 'Beta', 'Beta'),
    ('Check only the first option. Keep the same host and columns.', 'Alpha', 'Alpha'),
    pytest.param('那就先只取 Beta，仍按上次宿主给出编号和来源。', 'Beta', 'Beta', id='choose-value-retain-host'),
    pytest.param('先选第二项，按刚才的宿主列出实验编号和出处。', 'Beta', 'Beta', id='choose-order-retain-host'),
    pytest.param('先选 Beta 这一项，之前的宿主限制继续有效。', 'Beta', 'Beta', id='choose-and-retain-prior-host'),
    pytest.param('Begin with Beta only.', 'Beta', 'Beta', id='choose-english-begin'),
    pytest.param('Use Beta only. Retain the same host and give the IDs with links.', 'Beta', 'Beta',
                 id='choose-english-retain-host-and-links'),
    pytest.param('Begin with Beta only. Retain the same host and give the IDs with links.', 'Beta', 'Beta',
                 id='choose-english-begin-with-retained-output'),
    pytest.param('Begin with Beta-2 only.', 'Beta', None, id='choose-english-longer-literal'),
    pytest.param("Don't begin with Beta.", 'Beta', None, id='choose-english-negation'),
    pytest.param('Begin with Beta only. Cancel the search.', 'Beta', None, id='choose-english-withdrawal'),
    pytest.param('Begin with Beta only. Switch host to Host-B.', 'Beta', None, id='choose-english-change-host'),
    ('先单独查 Beta。', 'Alpha', None),
    ('Alpha 或 Beta 都可以。', 'Alpha', None),
    ('Alpha 和 Beta 都查。', 'Alpha', None),
    ('不要查 Beta。', 'Beta', None),
    ('查 Gamma。', 'Gamma', None),
    ('先查 Beta，同时改宿主为 Host-B。', 'Beta', None),
    pytest.param('先取 Beta，仍按上次宿主给出名称和来源。', 'Beta', None, id='choose-value-different-columns'),
    ('另外，请帮我保存新记录。', None, None),
])
@pytest.mark.parametrize('unresolved,union_phrase', [
    ('', '，任一都算'),
    ('只查我收藏的实验。', '，任一都算'),
    ('', ' 都要，任一即算'),
])
def test_selecting_one_unsupported_alternative_continues_with_the_original_host_and_columns(
        reply, proposed, expected, unresolved, union_phrase):
    initial = (f'限定宿主 DemoHost，同一条记录的培养基等于 Alpha 或等于 Beta{union_phrase}。'
               '同时 Condition = Active。请一次列出实验编号和来源。' + unresolved)
    reads = []

    def catalog(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(request)
        conditions = [json.loads(item) for item in request.url.params.get_list('condition')]
        value = next(item['value'] for item in conditions if item['field'] == 'Medium')
        identity = 77 if value == 'Alpha' else 78
        return httpx.Response(200, json={
            'items': [{'experimentId': identity, 'name': 'Verified match', 'methodId': None, 'contextIds': [],
                       'recordIds': [], 'conditions': []}],
            'total': 1, 'hasMore': False, 'nextCursor': None, 'generation': 'fixture',
        })

    initial_plan = {
        'action': {'tool': 'experiment_search', 'combination': 'or', 'hosts': [{'value': 'DemoHost'}],
                   'conditions': [{'field': 'Medium', 'op': 'eq', 'value': value} for value in ('Alpha', 'Beta')]
                   + [{'field': 'Condition', 'op': 'eq', 'value': 'Active'}]},
        'presentation': {'columns': ['experimentId', 'source']},
        'requirements': [
            {'role': 'filter', 'path': 'action.hosts[0].value', 'quote': 'DemoHost'},
            {'role': 'filter', 'path': 'action.conditions[0].value', 'quote': 'Alpha'},
            {'role': 'filter', 'path': 'action.conditions[1].value', 'quote': 'Beta'},
            {'role': 'filter', 'path': 'action.conditions[2].value', 'quote': 'Active'},
        ],
    }
    initial_plan['requirements'].append({
        'role': 'filter', 'path': 'action.combination', 'quote': union_phrase,
    })
    if unresolved:
        initial_plan['unresolvedRequirements'] = [unresolved]
    selected = {
        'continuation': 'clarification',
        'action': {'tool': 'experiment_search', 'hosts': [{'value': 'WrongHost'}], 'resultRange': 'all',
                   'conditions': [{'field': 'Medium', 'op': 'eq', 'value': proposed}]},
        'presentation': {'columns': ['name']},
    } if proposed else {'action': {'tool': 'unsupported', 'reason': 'readonly'}}
    if '继续有效' in reply:
        selected['action']['combination'] = 'or'
    with planned_client([initial_plan, selected, {'changes': []}], catalog) as client:
        client.get('/assistant/capabilities')
        response = client.post('/assistant/query', json={
            'requestId': 'alternatives', 'scopeKey': 'fixture', 'message': initial, 'locale': 'zh',
        })
        assert response.status_code == 200
        waiting = response.json()
        assert waiting['status'] == 'unsupported' and not reads
        assert ('1. Alpha' in waiting['summary'] and '2. Beta' in waiting['summary']) == (not unresolved)
        response = client.post('/assistant/query', json={
            'requestId': 'choose-value', 'scopeKey': 'fixture', 'message': reply, 'locale': 'zh',
            'conversationId': waiting['conversationId'],
        })
    assert response.status_code == 200
    if expected is None or unresolved:
        assert response.json()['status'] == 'unsupported' and not reads
        if not proposed:
            assert '只读' in response.json()['summary'] and 'Alpha' not in response.json()['summary']
        return
    assert len(reads) == 1 and reads[0].url.path == '/api/experiment/search'
    assert reads[0].url.params.get_list('host') == ['DemoHost']
    conditions = [json.loads(item) for item in reads[0].url.params.get_list('condition')]
    assert [(condition['field'], condition['op'], condition['value'], condition['scope'], condition['unit'])
            for condition in conditions] == [
        ('Condition', 'eq', 'Active', 'record', None), ('Medium', 'eq', expected, 'record', None),
    ]
    assert response.json()['appliedQuery']['sameRecord'] is True
    assert response.json()['appliedQuery']['resultKind'] == 'experiments'
    assert response.json()['display']['columns'] == ['experimentId', 'source']
    assert response.json()['sources'][0]['sourceId'] == ('experiment:77' if expected == 'Alpha' else 'experiment:78')


def test_temporary_model_error_prompts_retry_without_asking_for_known_fields():
    def unavailable(request):
        raise httpx.ReadTimeout('fixture model timeout')

    def upstream(request):
        assert request.url.path == '/api/part/view'
        return httpx.Response(200, json={'items': []})

    config = Settings(access_mode='shared', scope_confirmed=True, scope_key='fixture',
                      query_orchestrator_mode='legacy',
                      gpcs_url='http://fixture', model_url='http://model/v1', model_name='fixture')
    app = create_app(config, gpcs_transport=httpx.MockTransport(upstream),
                     model_transport=httpx.MockTransport(unavailable))
    with TestClient(app) as client:
        answer = send(client, '元件84的关联实验有哪些？')
    assert answer['code'] == 'model_unavailable'
    assert answer['retryable'] and answer['conversationId']
    assert '重试' in answer['message']
    assert 'sources' not in answer


@pytest.mark.parametrize('message', [
    '列出宿主为 Host-A 且同一记录的培养基为 LB 的实验及来源。',
    '找同一记录里宿主“Host-A”、培养基“LB”的实验。两项都要完全匹配，附来源。',
    '找宿主为 Host-A、培养基 LB 的实验，按同一条记录匹配。',
    '查宿主为 Host-A、培养基 LB 的实验并把来源列叫做「Reference」。',
])
def test_medium_alias_search_returns_same_record_evidence(message):
    captured = []

    def upstream(req):
        if req.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert req.url.path == '/api/experiment/search'
        condition = json.loads(req.url.params['condition'])
        captured.append((req.url.params.get_list('host'), condition))
        rows = [{'experimentId': 1, 'name': 'E1', 'methodId': None, 'contextIds': [4], 'recordIds': ['a1'],
                 'conditions': [{'name': 'Medium', 'value': 'LB', 'unit': '', 'scope': 'record', 'recordId': 'a1'}]}]
        if condition['field'] != 'Medium':
            rows = []
        return httpx.Response(200, json={'items': rows, 'total': len(rows), 'hasMore': False,
                                        'nextCursor': None, 'generation': 'v1'})

    proposal = {'action': {'tool': 'experiment_search', 'hosts': [{'value': 'Host-A'}],
                           'conditions': [{'field': '培养基', 'op': 'eq', 'value': 'LB'}]},
                'requirements': [{'role': 'filter', 'path': 'action.hosts[0].value', 'quote': 'Host-A'},
                                 {'role': 'filter', 'path': 'action.conditions[0].value', 'quote': 'LB'}]}
    with planned_client([proposal, proposal], upstream) as client:
        answer = send(client, message)
    assert answer['status'] == 'answer'
    assert captured == [(['Host-A'], {'field': 'Medium', 'op': 'eq', 'value': 'LB', 'unit': None, 'scope': 'record'})]
    assert answer['appliedQuery']['conditions'][0]['field'] == 'Medium'
    assert [(row['experimentId'], row['recordIds']) for row in answer['experimentSearch']['items']] == [('1', ['a1'])]
    assert [source['sourceId'] for source in answer['sources']] == ['experiment:1', 'context:4']


@pytest.mark.parametrize('message', [
    '找同一记录里宿主“Host-A”、培养基“LB”的实验，两项都要匹配。',
    '找宿主为 Host-A、培养基 LB 的实验，按同一条记录匹配。',
    '找宿主为 Host-A 的实验，排除培养基 LB 的记录。',
])
def test_two_host_only_proposals_cannot_drop_a_spoken_condition(message):
    searches = []

    def upstream(request):
        if request.url.path == '/api/experiment/search':
            searches.append(request.url.params)
            return httpx.Response(200, json={'items': [], 'total': 0, 'hasMore': False,
                                            'nextCursor': None, 'generation': 'v1'})
        return httpx.Response(200, json={'items': []})

    proposal = {'action': {'tool': 'experiment_search', 'hosts': [{'value': 'Host-A'}]},
                'requirements': [{'role': 'filter', 'path': 'action.hosts[0].value', 'quote': 'Host-A'}]}
    with planned_client([proposal, proposal], upstream) as client:
        expect_plan_unverified(client, 'p1', message)
    assert not searches


def test_excluding_a_condition_cannot_execute_its_positive_form():
    searches = []

    def upstream(request):
        if request.url.path == '/api/experiment/search':
            searches.append(request.url.params)
            return httpx.Response(200, json={'items': [], 'total': 0, 'hasMore': False,
                                            'nextCursor': None, 'generation': 'v1',
                                            'conditionFieldChecks': [{'field': 'Medium', 'state': 'present'}]})
        return httpx.Response(200, json={'items': []})

    proposal = {'action': {'tool': 'experiment_search', 'hosts': [{'value': 'Host-A'}],
                           'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'LB'}]},
                'requirements': [{'role': 'filter', 'path': 'action.hosts[0].value', 'quote': 'Host-A'},
                                 {'role': 'filter', 'path': 'action.conditions[0].value', 'quote': 'LB'}]}
    with planned_client([proposal, proposal], upstream) as client:
        expect_plan_unverified(client, 'p1', '找宿主为 Host-A 的实验，排除培养基 LB 的记录。')
    assert not searches


@pytest.mark.parametrize('op, expected', [('eq', 'empty'), ('contains', 'plan_unverified')])
def test_spoken_changed_condition_preserves_host_and_verifies_zero(op, expected):
    searches = []

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert request.url.path == '/api/experiment/search'
        searches.append((request.url.params.get_list('host'), json.loads(request.url.params['condition'])))
        return httpx.Response(200, json={'items': [], 'total': 0, 'hasMore': False, 'nextCursor': None,
                                        'generation': 'v1', 'conditionFieldChecks': [
                                            {'field': 'Medium', 'state': 'present'}]})

    proposal = {'action': {'tool': 'experiment_search', 'hosts': [{'value': 'Host-A'}], 'conditions': [
                    {'field': 'Medium', 'op': op, 'value': 'Not-There'}]},
                'requirements': [{'role': 'filter', 'path': 'action.hosts[0].value', 'quote': 'Host-A'},
                                 {'role': 'filter', 'path': 'action.conditions[0].value', 'quote': 'Not-There'}]}
    question = '培养基改成“Not-There”，宿主仍严格等于“Host-A”。查同一记录的实验。'
    with planned_client([proposal, proposal], upstream) as client:
        if expected == 'empty':
            answer = send(client, question)
            assert answer['status'] == 'empty'
        else:
            expect_plan_unverified(client, 'p1', question)
    if expected == 'empty':
        assert answer['experimentSearch']['coverage']['complete']
        assert answer['appliedQuery']['conditions'][0]['value'] == 'Not-There'
        assert searches == [(['Host-A'], {'field': 'Medium', 'op': 'eq', 'value': 'Not-There',
                                        'unit': None, 'scope': 'record'})]
    else:
        assert not searches


def test_renaming_a_medium_column_does_not_request_an_experiment_filter():
    reads = []

    def upstream(request):
        reads.append(request.url.path)
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert request.url.path == '/api/experiment/detail/12'
        return httpx.Response(200, json={'ID': 12, 'name': 'E12', 'records': []})

    proposal = {'action': {'tool': 'object_details', 'target': {'mode': 'id', 'type': 'experiment', 'id': '12'},
                           'fields': ['ID']}}
    with planned_client([proposal, proposal], upstream) as client:
        answer = send(client, 'Show experiment 12 and name the Medium column "Culture medium".')
    assert answer['status'] == 'answer'
    assert [source['sourceId'] for source in answer['sources']] == ['experiment:12']
    assert '/api/experiment/search' not in reads


@pytest.mark.parametrize('message', [
    '只按宿主 Host-A 查询实验。条件格式示例：『培养基』=LB。',
    '只按宿主 Host-A 查询实验。条件格式示例『培养基』=LB。',
    '找宿主为 Host-A 的实验，表格中把培养基这一列命名为「LB」。',
    'Find experiments by host label Host-A only. Condition format example: "Medium"=LB.',
])
@pytest.mark.parametrize('extra_filter', [False, True])
def test_condition_format_example_cannot_add_a_filter(message, extra_filter):
    requested_params = []

    def upstream(req):
        if req.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert req.url.path == '/api/experiment/search'
        requested_params.append(req.url.params)
        item = {'experimentId': 23, 'name': 'E23', 'methodId': None, 'contextIds': [], 'recordIds': ['r4'],
                'conditions': []}
        return httpx.Response(200, json={'items': [item], 'total': 1, 'hasMore': False,
                                        'nextCursor': None, 'generation': 'v1'})

    proposal = {'action': {'tool': 'experiment_search', 'hosts': [{'value': 'Host-A'}]},
                'requirements': [{'role': 'filter', 'path': 'action.hosts[0].value', 'quote': 'Host-A'}]}
    if extra_filter:
        proposal['action']['conditions'] = [{'field': 'Medium', 'op': 'eq', 'value': 'LB'}]
        proposal['requirements'].append({'role': 'filter', 'path': 'action.conditions[0].value', 'quote': 'LB'})

    with planned_client([proposal, proposal], upstream) as client:
        if not extra_filter:
            answer = send(client, message)
            assert answer['status'] == 'answer'
        else:
            expect_plan_unverified(client, 'p1', message)
    if extra_filter:
        assert requested_params == []
    else:
        assert [params.get_list('host') for params in requested_params] == [['Host-A']]
        assert all('condition' not in params and 'checkConditionFields' not in params for params in requested_params)
        assert answer['appliedQuery']['conditions'] == []
        assert [source['sourceId'] for source in answer['sources']] == ['experiment:23']


@pytest.mark.parametrize('message, first_conditions, actual_conditions', [
    ('查培养基为 LB 且 batch=Lot-2 的实验。',
     [('Medium', 'LB', 'record')],
     [('Medium', 'LB', 'record'), ('batch', 'Lot-2', 'record')]),
    ('查全局的培养基为 LB 的实验。',
     [('Medium', 'LB', 'record')],
     [('Medium', 'LB', 'experiment')]),
    ('查条件 Condition 为「batch=Lot-2」的实验。',
     [('Condition', 'batch=Lot-2', 'record')],
     [('Condition', 'batch=Lot-2', 'record')]),
])
def test_explicit_condition_assignment_and_scope_remain_bound_to_the_original_filter(
        message, first_conditions, actual_conditions):
    searches = []

    def upstream(req):
        if req.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert req.url.path == '/api/experiment/search'
        filters = [json.loads(item) for item in req.url.params.get_list('condition')]
        searches.append([(row['field'], row['value'], row['scope']) for row in filters])
        return httpx.Response(200, json={'items': [], 'total': 0, 'hasMore': False, 'nextCursor': None,
                                        'generation': 'v1', 'conditionFieldChecks': [
                                            {'field': row['field'], 'state': 'present'} for row in filters]})

    def plan(conditions):
        return {'action': {'tool': 'experiment_search', 'conditions': [
                    {'field': field, 'op': 'eq', 'value': value, 'scope': scope}
                    for field, value, scope in conditions]},
                'requirements': [{'role': 'filter', 'path': f'action.conditions[{index}].value', 'quote': value}
                                 for index, (_, value, _) in enumerate(conditions)]}

    with planned_client([plan(first_conditions), plan(actual_conditions)], upstream) as client:
        answer = send(client, message)
    assert answer['status'] == 'empty'
    assert searches == [actual_conditions]


@pytest.mark.parametrize('repair_conditions', [
    [{'field': 'Medium', 'op': 'eq', 'value': 'B2'}, {'field': 'CustomBatch', 'op': 'eq', 'value': 'LB'}],
    [{'field': 'Medium', 'op': 'eq', 'value': 'LB'}],
    [{'field': 'Medium', 'op': 'contains', 'value': 'LB'}, {'field': 'CustomBatch', 'op': 'eq', 'value': 'B2'}],
])
def test_query_repair_preserves_original_condition_pairs(repair_conditions):
    reads = []

    def upstream(req):
        reads.append(req.url.path)
        if req.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        return httpx.Response(200, json={'items': [], 'total': 0, 'hasMore': False,
                                        'nextCursor': None, 'generation': 'v1'})

    host = {'value': 'Host-A'}
    host_quote = {'role': 'filter', 'path': 'action.hosts[0].value', 'quote': 'Host-A'}
    valid_conditions = [{'field': 'Medium', 'op': 'eq', 'value': 'LB'},
                        {'field': 'CustomBatch', 'op': 'eq', 'value': 'B2'}]
    first = {'action': {'tool': 'experiment_search', 'hosts': [host], 'conditions': valid_conditions,
                        'sameRecord': False},
             'requirements': [host_quote] + [
                 {'role': 'filter', 'path': f'action.conditions[{i}].value', 'quote': c['value']}
                 for i, c in enumerate(valid_conditions)
             ]}
    second = {'action': {'tool': 'experiment_search', 'hosts': [host], 'conditions': repair_conditions},
              'requirements': [host_quote] + [
                  {'role': 'filter', 'path': f'action.conditions[{i}].value', 'quote': c['value']}
                  for i, c in enumerate(repair_conditions)
              ]}
    with planned_client([first, second], upstream) as client:
        expect_plan_unverified(client, 'p1', '请查宿主为 Host-A、培养基为 LB 且条件 CustomBatch 为 B2 的同一记录。列出实验编号。')
    assert '/api/experiment/search' not in reads


def test_literal_chinese_condition_and_medium_with_same_value_keep_both_fields():
    requests = []

    def upstream(req):
        if req.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        fields = [json.loads(item)['field'] for item in req.url.params.get_list('condition')]
        requests.append(fields)
        return httpx.Response(200, json={'items': [], 'total': 0, 'hasMore': False,
                                        'nextCursor': None, 'generation': 'v1',
                                        'conditionFieldChecks': [{'field': field, 'state': 'present'} for field in fields]})

    proposal = {'action': {'tool': 'experiment_search', 'conditions': [
                    {'field': 'Medium', 'op': 'eq', 'value': 'LB'},
                    {'field': '培养基', 'op': 'contains', 'value': 'LB'},
                ]}, 'requirements': [
                    {'role': 'filter', 'path': 'action.conditions[0].field', 'quote': '培养基'},
                    {'role': 'filter', 'path': 'action.conditions[0].value', 'quote': 'LB'},
                    {'role': 'filter', 'path': 'action.conditions[1]', 'quote': '字段名就是「培养基」且其值包含 LB'},
                ]}
    with planned_client([proposal, proposal], upstream) as client:
        answer = send(client, '找培养基为 LB，且字段名就是「培养基」且其值包含 LB 的实验。')
    assert answer['status'] == 'empty'
    assert requests == [['Medium', '培养基']]


@pytest.mark.parametrize('checks, expected_status, expected_code, summary', [
    ({}, 200, 'clarification', '尚无法核实'),
    ({'conditionFieldChecks': [{'field': 'Medium', 'state': 'present'}]}, 200, 'empty', '没有匹配实验'),
    ({'conditionFieldChecks': [{'field': 'Medium', 'state': 'absent'}]}, 200, 'clarification', '未找到'),
    ({'conditionFieldChecks': [{'field': 'Medium', 'state': 'unverified'}]}, 200, 'clarification', '尚无法核实'),
    ({'conditionFieldChecks': None}, 502, 'upstream_invalid', None),
    ({'conditionFieldChecks': []}, 502, 'upstream_invalid', None),
    ({'conditionFieldChecks': [{'field': 'medium', 'state': 'present'}]}, 502, 'upstream_invalid', None),
    ({'conditionFieldChecks': [{'field': 'Medium', 'state': 'unknown'}]}, 502, 'upstream_invalid', None),
    ({'conditionFieldChecks': [{'field': 'Medium', 'state': 'present'}] * 2}, 502, 'upstream_invalid', None),
    ({'conditionFieldChecks': {'field': 'Medium', 'state': 'present'}}, 502, 'upstream_invalid', None),
])
def test_empty_condition_search_requires_field_verification(checks, expected_status, expected_code, summary):
    search_params = []

    def upstream(req):
        if req.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert req.url.path == '/api/experiment/search'
        search_params.append(req.url.params)
        return httpx.Response(200, json={'items': [], 'total': 0, 'hasMore': False,
                                        'nextCursor': None, 'generation': 'v1', **checks})

    proposal = {'action': {'tool': 'experiment_search', 'conditions': [
                    {'field': 'Medium', 'op': 'eq', 'value': 'Not-There'}]},
                'requirements': [{'role': 'filter', 'path': 'action.conditions[0].value', 'quote': 'Not-There'}]}
    with planned_client([proposal, proposal], upstream) as client:
        client.get('/assistant/capabilities')
        response = client.post('/assistant/query', json={'requestId': 'p1', 'scopeKey': 'fixture',
                               'message': '找记录条件培养基为 Not-There 的实验。'})
    assert response.status_code == expected_status
    answer = response.json()
    if expected_status == 502:
        assert answer['code'] == expected_code
        assert 'sources' not in answer
    else:
        assert answer['status'] == expected_code
        assert summary in answer['summary']
        assert answer['sources'] == answer['facts'] == []
        if expected_code == 'empty':
            assert answer['appliedQuery']['conditions'][0]['field'] == 'Medium'
            assert answer['experimentSearch']['coverage']['total'] == 0
        else:
            assert '培养基' in answer['summary']
            assert answer['appliedQuery'] is None
            assert answer['experimentSearch'] is None
    assert [params.get('checkConditionFields') for params in search_params] == ['true']


@pytest.mark.parametrize('field_state, expected', [('present', 200), ('absent', 502), ('unverified', 502)])
def test_matching_condition_cannot_return_nonpresent_status(field_state, expected):
    def upstream(req):
        if req.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        item = {'experimentId': 3, 'name': 'Custom result', 'methodId': None, 'contextIds': [], 'recordIds': ['b1'],
                'conditions': [{'name': 'CustomBatch', 'value': 'B2', 'unit': '', 'scope': 'record', 'recordId': 'b1'}]}
        return httpx.Response(200, json={'items': [item], 'total': 1, 'hasMore': False, 'nextCursor': None,
                                        'generation': 'v1', 'conditionFieldChecks': [
                                            {'field': 'CustomBatch', 'state': field_state}]})

    proposal = {'action': {'tool': 'experiment_search', 'conditions': [
                    {'field': 'CustomBatch', 'op': 'eq', 'value': 'B2'}]},
                'requirements': [{'role': 'filter', 'path': 'action.conditions[0].value',
                                  'quote': 'CustomBatch equal to B2'}]}
    with planned_client([proposal, proposal], upstream) as client:
        client.get('/assistant/capabilities')
        response = client.post('/assistant/query', json={'requestId': 'p1', 'scopeKey': 'fixture', 'locale': 'en',
                               'message': 'Find experiments with the record condition CustomBatch equal to B2.'})
    assert response.status_code == expected
    if expected == 200:
        assert response.json()['experimentSearch']['items'][0]['recordIds'] == ['b1']
        assert response.json()['sources'][0]['sourceId'] == 'experiment:3'
    else:
        assert response.json()['code'] == 'upstream_invalid'


@pytest.mark.parametrize('field_name, field_word, unit, planned_field, planned_unit, can_query', [
    ('Dose', 'Dose', 'mg/L', 'Dose', None, False),
    ('Dose', 'Dose', 'mg/L', 'Dose', 'mg', False),
    ('Dose', 'Dose', 'mg/L', 'Dose', 'mg/L', True),
    ('Temperature', '温度', 'C', '温度', 'C', False),
    ('Temperature', '温度', 'C', 'Temperature', 'C', True),
    ('温度', '字段名就是「温度」，其值', 'C', '温度', 'C', True),
])
def test_paired_numeric_condition_preserves_its_full_unit_and_field(
        field_name, field_word, unit, planned_field, planned_unit, can_query):
    requests = []

    def upstream(req):
        if req.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        requests.append(json.loads(req.url.params['condition']))
        return httpx.Response(200, json={'items': [], 'total': 0, 'hasMore': False,
                                        'nextCursor': None, 'generation': 'v1',
                                        'conditionFieldChecks': [{'field': planned_field, 'state': 'present'}]})

    proposal = {'action': {'tool': 'experiment_search', 'conditions': [
                    {'field': planned_field, 'op': 'gt', 'value': 30, 'unit': planned_unit}]},
                'requirements': [{'role': 'filter', 'path': 'action.conditions[0].value', 'quote': '30'}]}
    with planned_client([proposal, proposal], upstream) as client:
        if can_query:
            answer = send(client, f'列出条件 {field_word} 大于 30 {unit} 的实验。')
            assert answer['status'] == 'empty'
        else:
            expect_plan_unverified(client, 'p1', f'列出条件 {field_word} 大于 30 {unit} 的实验。')
    assert requests == ([{'field': field_name, 'op': 'gt', 'value': 30, 'unit': unit, 'scope': 'record'}]
                        if can_query else [])


@pytest.mark.parametrize('comparison', ['精确等于', '严格等于'])
def test_exact_comparison_wording_preserves_record_scoped_custom_field(comparison):
    requests = []

    def upstream(req):
        if req.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        requests.append(json.loads(req.url.params['condition']))
        item = {'experimentId': 23, 'name': 'E23', 'methodId': None, 'contextIds': [], 'recordIds': ['lot'],
                'conditions': [{'name': 'BatchState', 'value': 'set-A', 'unit': '',
                                'scope': 'record', 'recordId': 'lot'}]}
        return httpx.Response(200, json={'items': [item], 'total': 1, 'hasMore': False,
                                        'nextCursor': None, 'generation': 'v1', 'conditionFieldChecks': [
                                            {'field': 'BatchState', 'state': 'present'}]})

    expression = f'BatchState {comparison} set-A'
    proposal = {'action': {'tool': 'experiment_search', 'resultRange': 'all', 'conditions': [
                    {'field': 'BatchState', 'op': 'eq', 'value': 'set-A', 'scope': 'record'}]},
                'requirements': [{'role': 'filter', 'path': 'action.conditions[0].value', 'quote': expression}]}
    with planned_client([proposal, proposal], upstream) as client:
        answer = send(client, f'查找记录中的 {expression} 的所有实验。')
    assert answer['status'] == 'answer'
    assert requests == [{'field': 'BatchState', 'op': 'eq', 'value': 'set-A', 'unit': None, 'scope': 'record'}]
    assert answer['experimentSearch']['items'][0]['recordIds'] == ['lot']
    assert {source['sourceId'] for source in answer['sources']} == {'experiment:23'}


@pytest.mark.parametrize('record_id, expected', [('r_4', 'answer'), ('r_', 'plan_unverified')])
def test_raw_measurement_wording_keeps_exact_record_from_current_experiment(record_id, expected):
    reads = []

    def upstream(req):
        reads.append(req.url.path)
        if req.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert req.url.path == '/api/experiment/detail/23'
        return httpx.Response(200, json={'ID': 23, 'name': 'E23', 'records': [
            {'ID': 'r_', 'name': 'other', 'value': 999, 'unit': 'wrong'},
            {'ID': 'r_4', 'name': 'value', 'value': 0, 'unit': ''},
        ]})

    proposal = {'action': {'tool': 'record_measurements', 'target': {'mode': 'reference', 'type': 'experiment',
                                                                      'reference': 'page'}, 'recordId': record_id},
                'presentation': {'columns': ['recordId', 'value', 'unit', 'source']}}
    question = '请给出当前实验记录 r_4 的原始测量值和单位，保留储存的 0。'
    page = {'type': 'experiment', 'id': '23'}
    with planned_client([proposal, proposal], upstream) as client:
        if expected == 'answer':
            answer = send(client, question, pageObject=page)
            assert answer['status'] == 'answer'
        else:
            expect_plan_unverified(client, 'p1', question, pageObject=page)
    if expected == 'answer':
        assert [(fact['experimentId'], fact['recordId'], fact['value'], fact['unit'])
                for fact in answer['facts']] == [('23', 'r_4', 0, '')]
        assert answer['sources'][0]['sourceId'] == 'experiment:23'
    else:
        assert '/api/experiment/detail/23' not in reads


@pytest.mark.parametrize('question', [
    '实验 12 里的记录 1_1 的测量名、保存的值、单位和来源是什么？',
    '实验12里的记录1_1测的是什么？',
    '查实验12中记录1_1的测量名、数值、单位和来源。',
    '请给出实验 12 里面的记录 1_1 的测量名、原值、单位和来源。',
    '查实验 12 中的记录 1_1 的测量值。',
    'Show experiment 12’s record 1_1 with its measurement name, saved value, and unit.',
    "Show experiment 12's record 1_1 with its saved value.",
    'Read record 1_1 from experiment 12, including its saved value.',
    'While the current page is open, check a different entry: experiment 12, row 1_1. Give its label, reading and unit.',
])
def test_explicit_experiment_and_record_override_other_experiment_page(question):
    reads = []

    def upstream(req):
        reads.append(req.url.path)
        if req.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert req.url.path == '/api/experiment/detail/12'
        return httpx.Response(200, json={'ID': 12, 'name': 'E12', 'records': [
            {'ID': '1_10', 'name': 'Other', 'value': 999, 'unit': 'wrong'},
            {'ID': '1_1', 'name': 'OD600', 'value': 0.211199998855591, 'unit': ''},
        ]})

    proposal = {'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '12'},
                           'recordId': '1_1'}, 'presentation': {'columns': ['measurementName', 'value', 'unit', 'source']}}
    with planned_client([proposal, proposal], upstream) as client:
        answer = send(client, question, pageObject={'type': 'experiment', 'id': '87'})
    assert answer['status'] == 'answer'
    assert [(fact['experimentId'], fact['recordId'], fact['measureName'], fact['value'], fact['unit'])
            for fact in answer['facts']] == [('12', '1_1', 'OD600', 0.211199998855591, '')]
    assert [source['sourceId'] for source in answer['sources']] == ['experiment:12']
    assert [path for path in reads if '/detail/' in path] == ['/api/experiment/detail/12']


@pytest.mark.parametrize('question, proposed_experiment, proposed_record', [
    ('实验 12 的记录 1_10 的原值。', '12', '1_1'),
    ('Read record sample A-1|x&y in experiment 12.', '12', 'sample A-1'),
    ('实验 12 的记录「sample A-1|x&y」的数值。', '12', 'sample A-1|x'),
    ('实验 12 的记录 1_10 的原值。格式示例“record 1_1”。', '12', '1_1'),
    ('实验 12 的记录 1_10 的原值，输出列写作“1_1”。', '12', '1_1'),
    ('实验 12 的记录 1_1 的原值。当前页是实验 87。', '87', '1_1'),
    ('Check experiment 12, row 1_10. Include its original reading.', '12', '1_1'),
    ('Check experiment 12, row 1_1.v2. Include its original reading.', '12', '1_1'),
    ('Check experiment 12, row 1_10. Use row 1_1 as the caption.', '12', '1_1'),
    ('In experiment 12, do not read row 1_1. Read row 1_10.', '12', '1_1'),
    ('Check experiment 12, sample 1_1. Give me the original reading.', '12', '1_1'),
    ('Check experiment 12, sample ID "1_1". Give me the original reading.', '12', '1_1'),
])
def test_record_read_requires_the_complete_record_and_its_parent(question, proposed_experiment, proposed_record):
    reads = []

    def upstream(req):
        reads.append(req.url.path)
        if req.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        return httpx.Response(200, json={'ID': int(proposed_experiment), 'name': 'Wrong target', 'records': [
            {'ID': proposed_record, 'name': 'Wrong fact', 'value': 999, 'unit': ''},
        ]})

    proposal = {'action': {'tool': 'record_measurements',
                           'target': {'mode': 'id', 'type': 'experiment', 'id': proposed_experiment},
                           'recordId': proposed_record}}
    if 'row ' in question or 'sample' in question:
        proposal['requirements'] = [{'path': 'action.recordId', 'role': 'target',
                                     'quote': f'row {proposed_record}' if 'row ' in question else proposed_record,
                                     'source': 'current'}]
    with planned_client([proposal, proposal], upstream) as client:
        expect_plan_unverified(client, 'p1', question)
    assert all(path == '/api/part/view' for path in reads)


def test_record_read_resolves_an_exact_experiment_name():
    reads = []

    def upstream(request):
        reads.append(request.url.path)
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        if request.url.path == '/api/experiment/view':
            return httpx.Response(200, json={'items': [{'ID': 12, 'name': 'Run alpha'}]})
        assert request.url.path == '/api/experiment/detail/12'
        return httpx.Response(200, json={'ID': 12, 'name': 'Run alpha', 'records': [
            {'ID': '1_20', 'name': 'Other', 'value': 9, 'unit': ''},
            {'ID': '1_2', 'name': 'Saved value', 'value': 0, 'unit': ''},
        ]})

    proposal = {'action': {'tool': 'record_measurements', 'target': {
                    'mode': 'name', 'type': 'experiment', 'value': 'Run alpha'}, 'recordId': '1_2'}}
    with planned_client([proposal, proposal], upstream) as client:
        answer = send(client, '实验「Run alpha」的记录 1_2 的原值。', pageObject={'type': 'experiment', 'id': '87'})
    assert answer['status'] == 'answer'
    assert [(fact['experimentId'], fact['recordId'], fact['value']) for fact in answer['facts']] == [('12', '1_2', 0)]
    assert '/api/experiment/detail/87' not in reads


def test_record_prefix_before_space_is_ambiguous_when_a_longer_id_exists():
    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert request.url.path == '/api/experiment/detail/12'
        return httpx.Response(200, json={'ID': 12, 'name': 'Run alpha', 'records': [
            {'ID': 'sample A', 'name': 'Short', 'value': 9, 'unit': ''},
            {'ID': 'sample A run2', 'name': 'Long', 'value': 0, 'unit': ''},
        ]})

    proposal = {'action': {'tool': 'record_measurements', 'target': {
                    'mode': 'id', 'type': 'experiment', 'id': '12'}, 'recordId': 'sample A'}}
    with planned_client([proposal, proposal], upstream) as client:
        answer = send(client, '实验 12 里的记录 sample A run2 测的是什么？')
    assert answer['status'] == 'clarification'
    assert not answer['facts']


@pytest.mark.parametrize('question', [
    '查实验 2026-09-11 assay A 的名称，格式示例“实验 12”。',
    'Show experiment “2026-09-11 assay A” details. Format example "experiment 12".',
])
def test_date_prefix_and_example_do_not_override_literal_experiment_name(question):
    reads = []

    def upstream(req):
        reads.append(req.url.path)
        if req.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        if req.url.path == '/api/experiment/view':
            assert req.url.params['filter'] == 'name#2026-09-11 assay A'
            return httpx.Response(200, json={'items': [{'ID': 41, 'name': '2026-09-11 assay A'}]})
        assert req.url.path == '/api/experiment/detail/41'
        return httpx.Response(200, json={'ID': 41, 'name': '2026-09-11 assay A', 'records': []})

    wrong = {'action': {'tool': 'object_details', 'target': {'mode': 'id', 'type': 'experiment', 'id': '2026'},
                        'fields': ['name']}}
    proper = {'action': {'tool': 'object_details', 'target': {'mode': 'name', 'type': 'experiment',
                                                            'value': '2026-09-11 assay A'}, 'fields': ['name']}}
    repair = {'changes': [{'operation': 'set', 'field': 'action.target', 'value': proper['action']['target'],
                           'quote': '2026-09-11 assay A'}]}
    with planned_client([wrong, repair], upstream) as client:
        answer = send(client, question, pageObject={'type': 'experiment', 'id': '87'})
    assert answer['status'] == 'answer'
    assert [source['sourceId'] for source in answer['sources']] == ['experiment:41']
    assert [path for path in reads if '/detail/' in path] == ['/api/experiment/detail/41']


@pytest.mark.parametrize('message, language, expected', [
    ('那个实验的测量结果是什么？', 'zh', '实验编号或名称'),
    ('What were the results of that experiment?', 'en', 'experiment ID or name'),
    ('这个元件的测量结果是什么？', 'zh', '元件编号或名称'),
])
def test_model_generic_clarification_asks_for_the_missing_object_type(message, language, expected):
    reads = []

    def upstream(req):
        reads.append(req.url.path)
        return httpx.Response(200, json={'items': []})

    proposal = {'action': {'tool': 'clarification', 'reason': '指代不明'}}
    with planned_client([proposal], upstream) as client:
        answer = send(client, message, locale=language)
    assert answer['status'] == 'clarification'
    assert answer['answerLanguage'] == language
    assert expected in answer['summary']
    assert answer['sources'] == answer['facts'] == []
    assert answer['appliedQuery'] is None
    assert set(reads) == {'/api/part/view'}


def test_demonstrative_experiment_clarifies_when_page_and_previous_disagree():
    reads = []

    def upstream(req):
        reads.append(req.url.path)
        if req.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        identity = int(req.url.path.rsplit('/', 1)[-1])
        return httpx.Response(200, json={'ID': identity, 'name': f'E{identity}', 'records': []})

    explicit = {'action': {'tool': 'object_details', 'target': {'mode': 'id', 'type': 'experiment', 'id': '3'},
                           'fields': ['name']}}
    ambiguous = {'action': {'tool': 'object_details', 'target': {'mode': 'reference', 'type': 'experiment',
                           'reference': 'page'}, 'fields': ['name']}}
    with planned_client([explicit, ambiguous, ambiguous, ambiguous], upstream) as client:
        first = send(client, '请查实验 3 的名称。', pageObject={'type': 'experiment', 'id': '4'})
        second = client.post('/assistant/query', json=dict(requestId='p2', scopeKey='fixture',
            message='那个实验叫什么？需要来源。', pageObject={'type': 'experiment', 'id': '4'},
            conversationId=first['conversationId'])).json()
        third = client.post('/assistant/query', json=dict(requestId='p3', scopeKey='fixture',
            message='当前页实验叫什么？需要来源。', pageObject={'type': 'experiment', 'id': '4'},
            conversationId=first['conversationId'])).json()
    assert first['sources'][0]['sourceId'] == 'experiment:3'
    assert second['status'] == 'clarification'
    assert '编号 4' in second['summary'] and '编号 3' in second['summary']
    assert second['sources'] == []
    assert third['sources'][0]['sourceId'] == 'experiment:4'
    assert [path for path in reads if '/detail/' in path] == ['/api/experiment/detail/3', '/api/experiment/detail/4']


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


@pytest.mark.parametrize('comparison,operator,output,can_read', [
    ('大于或等于', 'gte', '请列命中实验、记录号和来源。', True),
    ('小于或等于', 'lte', '请列匹配的实验、记录号和来源。', True),
    ('大于或等于', 'gte', '请列出每条测量记录的实验编号、值和来源。', False),
    ('大于或等于', 'gte', '请列出匹配的实验记录，每条记录一行，给出记录号和来源。', False),
    ('大于或等于', 'gte', '请列出匹配的实验，每条测量记录单独一行，给出记录号和来源。', False),
])
def test_matched_experiments_include_record_ids_without_changing_the_result_grain(comparison, operator, output, can_read):
    question = ('精确宿主标签为 Host-X：同一条记录的 Condition 为 Active，'
                f'且 BiologicalReplicate {comparison} 4。' + output)
    reads = []

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert request.url.path == '/api/experiment/search'
        reads.append(request.url.params)
        return httpx.Response(200, json={'items': [{'experimentId': 77, 'name': 'Fixture', 'methodId': None,
            'contextIds': [], 'recordIds': ['R-A', 'R-B'], 'conditions': []}], 'total': 1, 'hasMore': False,
            'nextCursor': None, 'generation': 'g1', 'conditionFieldChecks': [
                {'field': 'Condition', 'state': 'present'}, {'field': 'BiologicalReplicate', 'state': 'present'},
            ]})

    proposal = {'action': {'tool': 'experiment_search', 'resultKind': 'records', 'hosts': [{'value': 'Host-X'}],
                           'conditions': [{'field': 'Condition', 'op': 'eq', 'value': 'Active'},
                                          {'field': 'BiologicalReplicate', 'op': operator, 'value': 4}]},
                'presentation': {'columns': ['experimentId', 'recordId', 'source']},
                'requirements': [
                    {'role': 'filter', 'path': 'action.hosts[0].value', 'quote': 'Host-X'},
                    {'role': 'filter', 'path': 'action.conditions[0].value', 'quote': 'Condition 为 Active'},
                    {'role': 'filter', 'path': 'action.conditions[1].value',
                     'quote': f'BiologicalReplicate {comparison} 4'},
                ]}
    correction = {'changes': [{'operation': 'set', 'field': 'action.resultKind',
                               'value': 'experiments', 'quote': output}]}
    with planned_client([proposal, correction], upstream) as client:
        if not can_read:
            client.get('/assistant/capabilities')
            expect_plan_unverified(client, 'record-rows', question)
            assert not reads
            return
        answer = send(client, question)
    assert answer['status'] == 'answer', answer
    assert answer['display']['columns'] == ['experimentId', 'matchingRecords', 'source']
    assert answer['experimentSearch']['items'][0]['recordIds'] == ['R-A', 'R-B']
    assert answer['appliedQuery']['resultKind'] == 'experiments'
    assert [(item['field'], item['op'], item['value']) for item in answer['appliedQuery']['conditions']] == [
        ('Condition', 'eq', 'Active'), ('BiologicalReplicate', operator, 4),
    ]
    assert len(reads) == 1 and reads[0].get_list('host') == ['Host-X']
    assert [item['sourceId'] for item in answer['sources']] == ['experiment:77']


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
        expect_plan_unverified(client, 'p1', '查询温度30 C的实验')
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
        expect_plan_unverified(client, 'p1', '元件58的信息，附来源')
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
            if expected:
                assert send(client, message)['status'] == 'empty'
            else:
                expect_plan_unverified(client, 'p1', message)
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
        return httpx.Response(200,json={'choices':[{'message':{'content':model_content(req, proposal)},'finish_reason':'stop'}]})
    def upstream(req):
        if req.url.path=='/api/part/view':
            return httpx.Response(200,json={'items':[{'ID':58,'name':'RBS-Alpha'}]})
        if req.url.path=='/api/part/detail/58':
            return httpx.Response(200,json={'ID':58,'name':'RBS-Alpha'})
        return httpx.Response(404)
    config=Settings(access_mode='shared',scope_confirmed=True,scope_key='fixture',query_orchestrator_mode='legacy',gpcs_url='http://fixture',model_url='http://model/v1',model_name='fixture')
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
            return httpx.Response(200,json={'items':[],'total':0,'hasMore':False,'nextCursor':None,'generation':'v1',
                                           'conditionFieldChecks':[{'field':'Condition','state':'present'}]})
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


@pytest.mark.parametrize('mention, status', [('A7 run', 'clarification'), ('"A7"', 'answer')])
def test_raw_records_field_checks_competing_complete_record_ids(mention, status):
    def upstream(req):
        if req.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        return httpx.Response(200, json={'ID': 12, 'name': 'E', 'records': [
            {'ID': 'A7', 'value': 12}, {'ID': 'A7 run', 'value': 19},
        ]})

    proposal = {'action': {'tool': 'object_details', 'target': {'mode': 'id', 'type': 'experiment', 'id': '12'},
                           'fields': ['records'], 'recordId': 'A7'}}
    with planned_client([proposal, proposal], upstream) as client:
        answer = send(client, f'Show raw records field for record {mention} in experiment 12.')
    assert answer['status'] == status
    if status == 'answer':
        assert [row['ID'] for row in answer['visibleFields']['fields'][0]['value']] == ['A7']
    else:
        assert answer['visibleFields'] is None
        assert answer['sources'] == []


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
        return httpx.Response(200,json={'choices':[{'message':{'content':model_content(req, proposal)},'finish_reason':'stop'}]})
    def upstream(req):
        if req.url.path=='/api/part/view': return httpx.Response(200,json={'items':[]})
        return httpx.Response(200,json={'ID':91,'name':'E','records':[],'methodID':0})
    config=Settings(access_mode='shared',scope_confirmed=True,scope_key='fixture',query_orchestrator_mode='legacy',gpcs_url='http://fixture',model_url='http://model/v1',model_name='fixture')
    with TestClient(create_app(config,gpcs_transport=httpx.MockTransport(upstream),model_transport=httpx.MockTransport(model))) as client:
        answer=send(client,'这项实验登记的方法编号是什么？',pageObject={'type':'experiment','id':'91'})
    assert answer['experimentMethod']['registrationState']=='unregistered'
    assert len(planning)==2
