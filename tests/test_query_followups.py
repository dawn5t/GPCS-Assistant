from QueryErrors import assert_plan_unverified, expect_plan_unverified
from ModelReplies import model_content
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from assistant.App import create_app
from assistant.Settings import Settings
from assistant.application.qa.Assistant import Assistant


def scenario_client(proposals, upstream, **options):
    def model(request):
        payload = json.loads(json.loads(request.content)['messages'][-1]['content'])
        proposal = proposals[payload['message']]
        if callable(proposal):
            proposal = proposal(payload)
        if isinstance(proposal, list):
            proposal = proposal[1 if payload.get('validationErrors') else 0]
        return httpx.Response(200, json={'choices': [
            {'message': {'content': model_content(request, proposal)}, 'finish_reason': 'stop'},
        ]})

    config = Settings(access_mode='shared', scope_confirmed=True, scope_key='fixture',
                      query_orchestrator_mode='legacy',
                      gpcs_url='http://fixture', model_url='http://model/v1', model_name='fixture')
    return TestClient(create_app(config, gpcs_transport=httpx.MockTransport(upstream),
                                 model_transport=httpx.MockTransport(model)), **options)


def ask(client, request_id, message, prior=None, **fields):
    request = dict(requestId=request_id, scopeKey='fixture', locale='zh', message=message, **fields)
    if prior is not None:
        request['conversationId'] = prior['conversationId']
    response = client.post('/assistant/query', json=request)
    assert response.status_code == 200, response.text
    return response.json()


def part_plan(identity, **fields):
    return {'action': {'tool': 'part_experiments', 'target': {'mode': 'id', 'type': 'part', 'id': identity}},
            **fields}


def part_and_experiment(request):
    path = request.url.path
    if path == '/api/part/view':
        return httpx.Response(200, json={'items': []})
    if path == '/api/experiment/summaries':
        ids = request.url.params.get_list('ID')
        assert ids in (['59'], ['85'])
        return httpx.Response(200, json=dict(generation='g1', items=[
            dict(ID=int(value), name='Fixture experiment', recordCount=1) for value in ids]))
    if '/api/part/detail/' in path:
        identity = int(path.rsplit('/', 1)[-1])
        return httpx.Response(200, json={'ID': identity, 'name': f'part {identity}'})
    if path.endswith('/experiments'):
        part = int(path.split('/')[-2])
        row = dict(experimentId=part + 1, name='Fixture experiment', relation='direct',
                   methodId=None, methodName=None, methodState='unregistered', methodSourceState='null',
                   evidence=dict(recordId='r1', recordIndex=0, contextId=None), missing=[])
        return httpx.Response(200, json=dict(partId=part, generation='g1', items=[row], total=1,
            counts=dict(directExperiments=1, contextExperiments=0, allExperiments=1),
            partial=False, hasMore=False, nextCursor=None))
    raise AssertionError(path)


@pytest.mark.parametrize('known_record', [True, False], ids=['record-plan', 'clarification-only'])
def test_record_parent_reply_completes_the_original_measurement(known_record):
    first, reply = 'QA-2_5 这条记录测了什么？', '在 77 号实验里'
    detail_paths = []
    def upstream(request):
        path = request.url.path
        if path.startswith('/api/experiment/detail/'):
            detail_paths.append(path)
            identity = int(path.rsplit('/', 1)[-1])
            return httpx.Response(200, json={'ID': identity, 'name': f'Run {identity}', 'records': [
                {'ID': 'QA-2_5', 'name': 'Readout', 'value': {77: 0, 78: 9}[identity], 'unit': ''},
                {'ID': 'QA-2_50', 'name': 'Other', 'value': 12, 'unit': 'mm'},
            ]})
        return part_and_experiment(request)

    record = {'tool': 'record_measurements', 'recordId': 'QA-2_5'}
    record_quote = {'role': 'target', 'path': 'action.recordId', 'quote': 'QA-2_5'}
    absent = {'type': 'experiment', 'mode': 'reference', 'reference': 'demonstrative'}
    parent = {'type': 'experiment', 'mode': 'id', 'id': '77'}
    initial = ({'action': dict(record, target=absent), 'requirements': [record_quote]} if known_record else
               {'action': {'tool': 'clarification', 'missingSlot': 'target', 'missingTarget': 'experiment'}})
    supplied = {'continuation': 'clarification', 'action': {'tool': 'object_details', 'target': parent}}
    reconstructed = {'continuation': 'clarification', 'action': dict(record, target=parent),
                     'requirements': [dict(record_quote, source='context')]}
    with scenario_client({first: initial, reply: {'decision':'supply','experimentId':'77','quote':reply}
                          if known_record else [supplied, reconstructed]},
                         upstream) as client:
        client.get('/assistant/capabilities')
        waiting = ask(client, 'record', first)
        assert waiting['status'] == 'clarification' and '实验' in waiting['summary']
        assert not waiting['sources'] and detail_paths == []
        answer = ask(client, 'parent', reply, waiting)
    assert detail_paths == ['/api/experiment/detail/77'], answer['summary']
    assert answer['status'] == 'answer'
    assert [(r['experimentId'], r['recordId'], r['measureName'], r['value'], r['unit'])
            for r in answer['facts']] == [('77', 'QA-2_5', 'Readout', 0, '')]
    assert [s['sourceId'] for s in answer['sources']] == ['experiment:77']


@pytest.mark.parametrize('parents,reply,record_id,expected_columns', [
    ('', '我查过了，父实验是 77。', 'QA-2_5', ['value', 'unit', 'source']),
    ('中文原问', '我查过了，父实验是 77。', 'QA-2_5', ['measurementName', 'value', 'unit', 'source']),
    (' I am unsure whether record QA-2_5 belongs to experiment 77 or experiment 78.',
     'I checked my notebook: use experiment 77.', 'QA-2_5', ['value', 'unit', 'source']),
    ('', '确定是 77。现在只给我测量名称和记录号。', 'QA-2_5', ['measurementName', 'recordId']),
    ('', 'I checked: use experiment 77. Show only the measurement name and record ID.',
     'QA-2_5', ['measurementName', 'recordId']),
    ('', '我查过了，父实验是 77？', 'QA-2_5', None),
    ('', 'I checked my notebook: do not use experiment 77.', 'QA-2_5', None),
    ('', 'I checked my notebook: use experiment 77.', 'QA-2_50', None),
    (' Only if the host is Host-B.', '我查过了，父实验是 77。', 'QA-2_5', None),
    (' Only if the record passes the Batch = B criterion.', '我查过了，父实验是 77。', 'QA-2_5', None),
])
def test_verified_parent_reply_reconstructs_the_record_from_clarification_only(parents, reply, record_id, expected_columns):
    first = 'Read the value, unit and source for record QA-2_5 once you know its experiment.' + parents
    quote = 'for record QA-2_5'
    if parents == '中文原问':
        first = '我缺记录 QA-2_5 的测量项、数值、单位和链接。能帮我从登记的原记录里找出来吗？'
        quote = '记录 QA-2_5'
    target = {'type': 'experiment', 'mode': 'id', 'id': '77'}
    waiting_plan = {'action': {'tool': 'clarification', 'missingSlot': 'target', 'missingTarget': 'experiment'}}
    read_plan = {'continuation': 'clarification',
                 'action': {'tool': 'record_measurements', 'target': target, 'recordId': record_id},
                 'presentation': {'columns': ['name']},
                 'requirements': [{'role': 'target', 'path': 'action.recordId', 'source': 'context',
                                   'quote': quote}]}
    reads = []

    def catalog(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(request.url.path)
        return httpx.Response(200, json={'ID': 77, 'name': 'Fixture', 'records': [
            {'ID': 'QA-2_5', 'name': 'Readout', 'value': 0, 'unit': ''},
            {'ID': 'QA-2_50', 'name': 'Other', 'value': 11, 'unit': 'AU'}]})

    with scenario_client({first: waiting_plan, reply: [read_plan, {'changes': []}]}, catalog) as client:
        client.get('/assistant/capabilities')
        pending = ask(client, 'pending-record-identity', first)
        assert pending['status'] == 'clarification' and not reads
        if expected_columns is None:
            expect_plan_unverified(client, 'record-parent-confirmation', reply, pending)
            assert not reads
            return
        answer = ask(client, 'record-parent-confirmation', reply, pending)
    assert reads == ['/api/experiment/detail/77']
    assert answer['display']['columns'] == expected_columns
    assert [(f['recordId'], f['value'], f['unit']) for f in answer['facts']] == [('QA-2_5', 0, '')]
    assert [source['sourceId'] for source in answer['sources']] == ['experiment:77']


@pytest.mark.parametrize('selection', ['previous-text', 'button', 'out-of-range', 'new-topic', 'other-session',
                                      'revoked', 'cached', 'after-greeting'])
def test_page_or_previous_choice_uses_only_its_offered_target(selection):
    first, ambiguous = '列出元件 84 的关联实验。', '它关联的实验呢？'
    paths = []
    revoked = False
    def upstream(request):
        if request.url.path != '/api/part/view':
            paths.append(request.url.path)
        if revoked and request.url.path == '/api/part/detail/84':
            return httpx.Response(403)
        return part_and_experiment(request)
    page = {'pageObject': {'type': 'part', 'id': '85'}}
    proposal = {'action': {'tool': 'part_experiments', 'target': {
        'type': 'part', 'mode': 'reference', 'reference': 'demonstrative'}}}
    with scenario_client({first: part_plan('84'), ambiguous: proposal, '列出元件 99 的关联实验。':part_plan('99')},
                         upstream) as client:
        client.get('/assistant/capabilities')
        original = ask(client, 'first', first)
        paths.clear()
        waiting = ask(client, 'ambiguous', ambiguous, original, **page)
        assert waiting['status'] == 'clarification' and waiting['sources'] == [] and paths == []
        offered = {item['id']: item['candidateId'] for item in waiting['candidates']}
        assert set(offered) == {'84', '85'}
        assert {item['id']: item['referenceScope'] for item in waiting['candidates']} == {'85':'page', '84':'previous'}
        conversation = waiting
        if selection == 'cached':
            assert ask(client, 'ambiguous', ambiguous, original, **page) == waiting
            assert paths == ['/api/part/detail/84', '/api/part/detail/85']
            paths.clear()
        if selection == 'after-greeting':
            assert ask(client, 'greeting', '你好', waiting)['status'] == 'answer'
        if selection == 'out-of-range':
            invalid = ask(client, 'out-of-range', '第三个', waiting, **page)
            assert invalid['status'] == 'clarification' and not invalid['sources'] and not paths
            assert {item['id']: item['candidateId'] for item in invalid['candidates']} == offered
        if selection == 'new-topic':
            ask(client, 'new-topic', '列出元件 99 的关联实验。', waiting, **page)
        if selection == 'other-session':
            conversation = ask(client, 'independent', '你好')
        if selection == 'revoked':
            revoked = True
        if selection == 'previous-text':
            answer = ask(client, 'text', '刚才那个', waiting, **page)
        else:
            response = client.post('/assistant/query', json=dict(requestId='click', scopeKey='fixture',
                conversationId=conversation['conversationId'], message='选择', selection={'candidateId': offered['84']}, **page))
            if selection in ('new-topic', 'other-session', 'revoked'):
                assert response.status_code == (403 if revoked else 422)
                assert not response.json().get('sources')
                return
            assert response.status_code == 200, response.text
            answer = response.json()
        assert answer['sources'][0]['sourceId'] == 'part:84'
        assert paths == ['/api/part/detail/84', '/api/part/84/experiments']


@pytest.mark.parametrize('by_button', [False, True])
def test_unplanned_reference_choice_reconstructs_the_original_operation(by_button):
    first, ambiguous = '列出元件 84 的关联实验。', '它关联的实验呢？'
    reads = []
    model_inputs = []
    def upstream(request):
        if request.url.path != '/api/part/view':
            reads.append(request.url.path)
        return part_and_experiment(request)
    def draft(payload):
        model_inputs.append(payload)
        if not payload.get('confirmedSelection'):
            return {'action': {'tool': 'clarification', 'missingSlot': 'target', 'missingTarget': 'part'}}
        assert payload['confirmedSelection'] == {'scope':'previous','type':'part','id':'84'}
        return {'action': {'tool':'part_experiments', 'target': {'mode':'reference','type':'part','reference':'previous'}}}
    page = {'pageObject': {'type':'part','id':'85'}}
    with scenario_client({first:part_plan('84'), ambiguous:draft}, upstream) as client:
        client.get('/assistant/capabilities')
        original = ask(client, 'first', first)
        reads.clear()
        waiting = ask(client, 'ambiguous', ambiguous, original, **page)
        assert reads == [] and waiting['sources'] == []
        assert [item['id'] for item in waiting['candidates']] == ['85', '84']
        if by_button:
            answer = ask(client, 'choice', '选择', waiting, selection={
                'candidateId':waiting['candidates'][1]['candidateId']}, **page)
        else:
            answer = ask(client, 'choice', '刚才那个', waiting, **page)
    assert answer['appliedQuery']['resultKind'] == 'experiments'
    assert [s['sourceId'] for s in answer['sources']] == ['part:84', 'experiment:85']
    assert reads == ['/api/part/detail/84','/api/part/84/experiments']
    assert len(model_inputs) == 2


@pytest.mark.parametrize('column_path', ['presentation.columns', 'presentation.columns[0]'])
def test_unchanged_literal_target_and_display_followup_preserve_the_verified_scope(column_path):
    initial = '列出元件 84 的关联实验。'
    direct = '只看直接的'
    display = '名字给我就行'
    proposal = part_plan('84', continuation='revision',
                         requirements=[dict(quote=direct, role='filter', path='action.relationshipKinds')])
    proposal['action']['relationshipKinds'] = ['direct-records']
    columns = dict(continuation='new', action=dict(tool='part_experiments',
                   target=dict(mode='reference', reference='previous', type='part')),
                   presentation=dict(columns=['name']),
                   requirements=[dict(quote='名字', role='presentation', path=column_path)])
    calls = []

    def upstream(request):
        if request.url.path.endswith('/experiments'):
            calls.append((request.url.path, request.url.params['relation']))
        return part_and_experiment(request)

    with scenario_client({initial: part_plan('84'), direct: proposal, display: columns}, upstream) as client:
        client.get('/assistant/capabilities')
        a = ask(client, 'first', initial)
        b = ask(client, 'second', direct, a)
        c = ask(client, 'third', display, b)
    assert [a['status'], b['status'], c['status']] == ['answer'] * 3
    assert calls == [('/api/part/84/experiments', scope) for scope in ('all', 'direct', 'direct')]
    assert c['display']['columns'] == ['name']


@pytest.mark.parametrize('kinds, grounded', [
    (['direct-records', 'context-records'], False), (['context-records'], True),
])
def test_short_scope_rejects_omitted_or_reversed_filter(kinds, grounded):
    first, follow = '列出元件 84 的关联实验。', '只看直接的。'
    changed = part_plan('84', continuation='revision')
    changed['action']['relationshipKinds'] = kinds
    if grounded:
        changed['requirements'] = [dict(role='filter', quote='直接', path='action.relationshipKinds')]
    calls = []
    def upstream(request):
        if request.url.path.endswith('/experiments'):
            calls.append(request.url.params['relation'])
        return part_and_experiment(request)
    with scenario_client({first:part_plan('84'), follow:changed}, upstream) as client:
        client.get('/assistant/capabilities')
        initial = ask(client, 'first', first)
        expect_plan_unverified(client, 'change', follow, initial)
    assert calls == ['all']


@pytest.mark.parametrize('message,quote,expected', [
    ('列出这个元件的实验，只看直接关联的。', '只看直接关联', 'direct'),
    ('列出这个元件的实验。格式示例：只看直接关联。', '只看直接关联', None),
])
def test_relationship_scope_uses_the_typed_path_and_actual_question(message, quote, expected):
    proposal = {
        'action': {'tool': 'part_experiments',
                   'target': {'type': 'part', 'mode': 'reference', 'reference': 'page'},
                   'relationshipKinds': ['direct-records']},
        'requirements': [{'quote': quote, 'role': 'range', 'path': 'action.relationshipKinds'}],
    }
    reads = []

    def upstream(request):
        if request.url.path.endswith('/experiments'):
            reads.append(request.url.params['relation'])
        return part_and_experiment(request)

    with scenario_client({message: [proposal, {'changes': []}]}, upstream) as client:
        client.get('/assistant/capabilities')
        page = {'type': 'part', 'id': '84'}
        if expected:
            response = ask(client, 'range-role', message, pageObject=page)
            assert response['status'] == 'answer'
            assert any(source['sourceId'] == 'experiment:85' for source in response['sources'])
        else:
            result = client.post('/assistant/query', json=dict(message=message, requestId='format-only',
                                 scopeKey='fixture', pageObject=page, locale='zh'))
            assert result.status_code == 500
    assert reads == ([expected] if expected else [])


def test_part_number_before_a_relationship_phrase_controls_lookup():
    message = 'Which experiments are linked to part 84 through the genetic context alone?'
    proposal = part_plan('84', requirements=[dict(quote='through the genetic context alone',
                                                   role='filter', path='action.relationshipKinds')])
    proposal['action']['relationshipKinds'] = ['context-records']
    reads = []

    def upstream(request):
        if request.url.path.endswith('/experiments'):
            reads.append((request.url.path, request.url.params['relation']))
            return httpx.Response(200, json=dict(partId=84, generation='g1', items=[], total=0,
                counts=dict(directExperiments=0, contextExperiments=0, allExperiments=0),
                partial=False, hasMore=False, nextCursor=None))
        return part_and_experiment(request)

    with scenario_client({message: [proposal, {'changes': []}]}, upstream) as client:
        client.get('/assistant/capabilities')
        answer = ask(client, 'after-id', message, pageObject={'type': 'part', 'id': '85'})
    assert answer['status'] == 'empty'
    assert reads == [('/api/part/84/experiments', 'context')]


@pytest.mark.parametrize('message,lookup', [
    ('For part 58 make a list of experiments with direct measurement links, including IDs and sources.', True),
    ('For part 58 make a list of experiments, or part 84 make the same list. Which one should we use?', False),
    ('For part 58 make a list of experiments, or part 84 from the other list. Which one should we use?', False),
    ('Use part 58 starter as the table heading. Which experiments include the current part?', False),
    ('Table example: For part 58 make a list. Now show the current part and its experiments.', False),
])
def test_a_cited_typed_part_number_does_not_depend_on_the_following_verb(message, lookup):
    proposal = part_plan('58', requirements=[{'quote': 'part 58', 'role': 'target', 'path': 'action.target.id'}])
    if lookup:
        proposal['action']['relationshipKinds'] = ['direct-records']
    reads = []

    def upstream(request):
        if request.url.path != '/api/part/view':
            reads.append(request.url.path)
        return part_and_experiment(request)

    with scenario_client({message: [proposal, {'changes': []}]}, upstream) as client:
        client.get('/assistant/capabilities')
        if not lookup:
            expect_plan_unverified(client, 'typed-part-proof', message, pageObject={'type': 'part', 'id': '84'})
            assert not reads
            return
        answer = ask(client, 'typed-part-proof', message, pageObject={'type': 'part', 'id': '84'})
    assert reads == ['/api/part/detail/58', '/api/part/58/experiments']
    assert [item['experimentId'] for item in answer['partExperiments']['experiments']] == ['59']
    assert {source['sourceId'] for source in answer['sources']} == {'part:58', 'experiment:59'}


def test_record_identifier_needs_fresh_evidence_when_experiment_changes():
    first = '查实验 8 的记录 2_9。'
    replace = '改查实验 12，其他保持不变。'
    def action(identity):
        return dict(tool='record_measurements', target=dict(mode='id', type='experiment', id=identity),
                    recordId='2_9')
    read = []
    def upstream(request):
        if '/api/experiment/detail/' in request.url.path:
            identity = int(request.url.path.rsplit('/', 1)[-1])
            read.append(identity)
            return httpx.Response(200, json=dict(ID=identity, name='Example', records=[
                dict(ID='2_9', name='Saved value', value=1), dict(ID='2_8', name='New value', value=2)]))
        return part_and_experiment(request)
    supplied = '记录 2_8'
    proposals = {first: dict(action=action('8')),
                 supplied: dict(continuation='clarification', action=dict(action('12'), recordId='2_8'),
                                 requirements=[dict(quote='2_8', role='target', path='action.recordId')]),
                 replace: dict(continuation='revision', action=action('12'),
                               requirements=[dict(quote='实验 12', role='target', path='action.target.id')])}
    with scenario_client(proposals, upstream) as client:
        client.get('/assistant/capabilities')
        a = ask(client, 'first', first)
        assert a['status'] == 'answer'
        b = ask(client, 'second', replace, a)
        assert b['status'] == 'clarification' and '记录' in b['summary']
        assert 12 not in read
        done = ask(client, 'record', supplied, b)
        assert [(f['experimentId'],f['recordId']) for f in done['facts']] == [('12','2_8')]


@pytest.mark.parametrize('misread', ['revision', 'new', 'granularity_evidence', 'projection_evidence',
                                     'negated_grain', 'display_label', 'cancelled_grain'])
def test_short_clarification_continues_the_pending_part_and_not_the_previous_one(misread):
    queries = []
    reads = []

    def upstream(request):
        if request.url.path != '/api/part/view':
            reads.append(request.url.path)
        if request.url.path.endswith('/experiments'):
            queries.append(request.url.path)
        return part_and_experiment(request)

    first = '列出元件 58 的关联实验。'
    ambiguous = '我想看元件 84 的关联数据。'
    clarification = {'action': {'tool': 'clarification', 'missingSlot': 'result_kind',
                                'reason': '要看实验清单，还是逐条测量记录？'}}
    wrong = {'continuation': misread, 'action': {'tool': 'part_experiments', 'target': {
        'mode': 'reference', 'type': 'part', 'reference': 'previous'}}}
    repair = {'changes': [
        {'operation': 'set', 'field': 'continuation', 'value': 'clarification', 'quote': '实验清单'},
        {'operation': 'set', 'field': 'action.target', 'value': {'type': 'part', 'mode': 'id', 'id': '84'},
         'quote': '元件 84', 'source': 'context'},
    ]}
    if misread in ('granularity_evidence', 'negated_grain', 'display_label'):
        wrong = {**part_plan('84'), 'continuation': 'clarification', 'requirements': [
            {'role': 'target', 'path': 'action.target.id', 'quote': '元件 84', 'source': 'context'},
            {'role': 'range', 'path': 'action.resultKind', 'quote': '实验清单', 'source': 'current'},
        ]}
        repair = {'changes': [], 'evidence': []}
    if misread in ('projection_evidence', 'cancelled_grain'):
        wrong = {**part_plan('84'), 'continuation': 'clarification', 'requirements': [
            {'role': 'presentation', 'path': 'action.resultKind', 'quote': '实验列表', 'source': 'current'},
        ]}
        repair = {'changes': [], 'evidence': []}
    reply = {'projection_evidence': '实验列表就好。', 'negated_grain': '不要实验清单。',
             'cancelled_grain': '实验列表就好。等等，先别查。',
             'display_label': '先别查，把表头叫做“实验清单”。'}.get(misread, '实验清单')
    proposals = {first: part_plan('58'), ambiguous: clarification, reply: [wrong, repair]}
    if misread == 'cancelled_grain':
        proposals['实验列表'] = wrong
    with scenario_client(proposals, upstream) as client:
        client.get('/assistant/capabilities')
        a = ask(client, 'first', first)
        b = ask(client, 'pending', ambiguous, a)
        if misread in ('negated_grain', 'display_label'):
            prior_reads = reads[:]
            response = client.post('/assistant/query', json={
                'scopeKey': 'fixture', 'requestId': 'follow-up', 'message': reply, 'conversationId': b['conversationId'],
            })
            assert_plan_unverified(response, 'follow-up', b['conversationId'])
            assert reads == prior_reads
            return
        if misread == 'cancelled_grain':
            prior_reads = reads[:]
            paused = ask(client, 'pause', reply, b)
            assert reads == prior_reads
            assert not paused['sources'] and '暂停' in paused['summary']
            resolved = ask(client, 'resume', '实验列表', paused)
        else:
            resolved = ask(client, 'follow-up', reply, b)
    assert a['status'] == 'answer'
    assert b['status'] == 'clarification'
    assert '实验清单' in b['summary']
    assert resolved['status'] == 'answer'
    assert [source['sourceId'] for source in resolved['sources']] == ['part:84', 'experiment:85']
    assert queries == ['/api/part/58/experiments', '/api/part/84/experiments']


def test_excluding_a_named_object_does_not_pause_a_new_lookup():
    first = '我想看元件 84 的关联数据。'
    reply = '改查实验 99 的登记方法，先别查“旧实验”。'
    waiting = {'action': {'tool': 'clarification', 'missingSlot': 'result_kind'}}
    new_lookup = {'action': {'tool': 'experiment_method',
                             'target': {'type': 'experiment', 'mode': 'id', 'id': '99'}}}
    reads = []

    def catalog(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(request.url.path)
        return httpx.Response(200, json={'ID': 99, 'name': 'New experiment', 'records': [], 'methodID': None})

    with scenario_client({first: waiting, reply: new_lookup}, catalog) as client:
        client.get('/assistant/capabilities')
        first_answer = ask(client, 'pending', first)
        answer = ask(client, 'switch', reply, first_answer)
    assert answer['experimentMethod']['experimentId'] == '99'
    assert reads == ['/api/experiment/detail/99']


@pytest.mark.parametrize('followup, evidence, widen_in_repair, relation', [
    ('Keep the experiments whose records directly cite it.', None, False, 'direct'),
    ('Keep just experiments that list it under their own components.', 'list it under their own components', False, 'direct'),
    ('Keep just experiments that list it under their own components.', 'list it under their own components', True, None),
    ('Restrict that list to genetic-context matches. Leave the requested output alone.',
     'genetic-context matches', False, 'context'),
])
def test_association_revision_applies_grounded_scope_and_never_widens_it(followup, evidence, widen_in_repair, relation):
    retrieved = []

    def upstream(request):
        if request.url.path.endswith('/experiments'):
            scope = request.url.params['relation']
            retrieved.append(scope)
            if scope == 'context':
                return httpx.Response(200, json=dict(partId=58, generation='g1', items=[], total=0,
                    counts=dict(directExperiments=0, contextExperiments=0, allExperiments=0),
                    partial=False, hasMore=False, nextCursor=None))
        return part_and_experiment(request)

    initial = 'List experiments that used part 58.'
    kinds = ['context-records'] if relation == 'context' else ['direct-records']
    target = ({'mode': 'id', 'type': 'part', 'id': '58'} if relation == 'context'
              else {'mode': 'reference', 'type': 'part', 'reference': 'previous'})
    revision = {'continuation': 'revision', 'action': {
        'tool': 'part_experiments', 'target': target,
        'relationshipKinds': kinds,
    }}
    if evidence:
        revision['requirements'] = [{'quote': evidence, 'role': 'filter', 'path': 'action.relationshipKinds'}]
    broadened = {'continuation': 'revision', 'action': {
        **revision['action'], 'relationshipKinds': ['direct-records', 'context-records'],
    }}
    repair = broadened if widen_in_repair else revision
    if relation == 'context':
        repair = {'changes': [], 'evidence': [
            {'quote': 'unverified scope', 'role': 'filter', 'path': 'action.relationshipKinds', 'source': 'current'},
        ]}
    with scenario_client({initial: part_plan('58'), followup: [revision, repair]}, upstream) as client:
        client.get('/assistant/capabilities')
        first = ask(client, 'first', initial)
        if relation:
            answer = ask(client, 'revise', followup, first)
        else:
            expect_plan_unverified(client, 'revise', followup, first)
    assert first['status'] == 'answer'
    if relation:
        assert answer['status'] == ('empty' if relation == 'context' else 'answer')
        assert answer['appliedQuery']['relationshipKinds'] == kinds
        assert retrieved == ['all', relation]
    else:
        assert retrieved == ['all']


@pytest.mark.parametrize('output_quote', ['experiment IDs', 'their own source links'])
def test_output_column_quote_cannot_widen_a_verified_association(output_quote):
    retrieved = []

    def upstream(request):
        if request.url.path.endswith('/experiments'):
            retrieved.append(request.url.params['relation'])
        return part_and_experiment(request)

    initial = 'List the experiments directly associated with part 58.'
    first = part_plan('58')
    first['action']['relationshipKinds'] = ['direct-records']
    followup = 'Put it in a table with experiment IDs and their own source links.'
    update = {'continuation': 'revision',
              'action': {'tool': 'part_experiments', 'target': {
                  'mode': 'reference', 'type': 'part', 'reference': 'previous'}},
              'requirements': [{'quote': output_quote, 'role': 'filter', 'path': 'action.relationshipKinds'}]}
    with scenario_client({initial: first, followup: update}, upstream) as client:
        client.get('/assistant/capabilities')
        original = ask(client, 'first', initial)
        answer = ask(client, 'revise', followup, original)
    assert original['status'] == answer['status'] == 'answer'
    assert answer['appliedQuery']['relationshipKinds'] == ['direct-records']
    assert retrieved == ['direct', 'direct']


@pytest.mark.parametrize('continuation, echoes', [('revision', False), ('revision', True), ('new', False)])
def test_change_of_one_condition_keeps_the_other_verified_filters(continuation, echoes):
    queries = []

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert request.url.path == '/api/experiment/search'
        queries.append((request.url.params.get_list('host'),
                        [json.loads(value) for value in request.url.params.get_list('condition')]))
        fields = [{'field': item['field'], 'state': 'present'} for item in queries[-1][1]]
        return httpx.Response(200, json={'items': [], 'total': 0, 'hasMore': False,
                                        'nextCursor': None, 'generation': 'g1', 'conditionFieldChecks': fields})

    first = '查宿主为 Host-A、整体条件培养基为 Before、记录条件 BatchCode = X 的实验。'
    followup = '培养基改成“After”，加一列匹配记录编号，其他照旧。'
    medium = {'field': 'Medium', 'op': 'eq', 'value': 'Before', 'scope': 'experiment'}
    batch = {'field': 'BatchCode', 'op': 'eq', 'value': 'X', 'scope': 'record'}
    initial = {'action': {'tool': 'experiment_search', 'hosts': [{'value': 'Host-A'}],
                          'conditions': [medium, batch]},
               'requirements': [{'role': 'filter', 'path': f'action.{path}', 'quote': quote}
                                for path, quote in (('hosts[0].value', 'Host-A'),
                                                    ('conditions[0].value', 'Before'), ('conditions[1].value', 'X'))]}
    changed = {'action': {'tool': 'experiment_search', 'conditions': [dict(medium, value='After', scope='record')]},
               'requirements': [{'role': 'filter', 'path': 'action.conditions[0].value', 'quote': 'After'}],
               'continuation': continuation}
    if echoes:
        changed['action']['hosts'] = [{'value': 'Host-A'}]
        changed['requirements'].append({'role': 'filter', 'path': 'action.hosts[0].value', 'quote': 'Host-A'})
        changed['requirements'].append({'role': 'filter', 'path': 'action.conditions[0].scope', 'quote': '记录'})
    with scenario_client({first: initial, followup: [changed, {'changes': []}]}, upstream) as client:
        client.get('/assistant/capabilities')
        before = ask(client, 'first', first)
        if continuation == 'revision':
            after = ask(client, 'changed', followup, before)
        else:
            expect_plan_unverified(client, 'changed', followup, before)
    assert before['status'] == 'empty'
    actual = [(hosts, [(value['field'], value['value'], value['scope']) for value in conditions])
              for hosts, conditions in queries]
    assert actual[0] == (['Host-A'], [('Medium', 'Before', 'experiment'), ('BatchCode', 'X', 'record')])
    if continuation == 'revision':
        assert after['status'] == 'empty'
        assert actual[1:] == [(['Host-A'], [('Medium', 'After', 'experiment'), ('BatchCode', 'X', 'record')])]
    else:
        assert actual[1:] == []


@pytest.mark.parametrize('old, requested, proposed, status', [
    ('', 'Host-C', None, 'plan_unverified'),
    ('从 Host-A ', 'Host-C', 'Host-A', 'plan_unverified'),
    ('从 Host-A ', 'Host-AA', 'Host-A', 'plan_unverified'),
    ('从 Host-A ', '「Host-A+」', 'Host-A', 'plan_unverified'),
    ('从 Host-A ', '「Host-A Run 2」', 'Host-A', 'plan_unverified'),
    ('从 Host-A ', '「Host-A/2」', 'Host-A', 'plan_unverified'),
    ('从 Host-A ', 'Host-C', 'Host-C', 'empty'),
    ('从 Host-A ', '「Host-A Run 2」', 'Host-A Run 2', 'empty'),
])
def test_explicit_host_change_cannot_rerun_unchanged_host(old, requested, proposed, status):
    requests = []

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert request.url.path == '/api/experiment/search'
        requests.append(request.url.params.get_list('host'))
        return httpx.Response(200, json={'items': [], 'total': 0, 'hasMore': False,
                                        'nextCursor': None, 'generation': 'g1'})

    first = '查宿主为“Host-A”的实验。'
    change = f'把宿主{old}换成 {requested}，其他条件不变。'
    proposals = {
        first: {'action': {'tool': 'experiment_search', 'hosts': [{'value': 'Host-A'}]},
                'requirements': [{'role': 'filter', 'path': 'action.hosts[0].value', 'quote': 'Host-A'}]},
        change: {'continuation': 'revision', 'action': {'tool': 'experiment_search'}},
    }
    if proposed:
        proposals[change]['action']['hosts'] = [{'value': proposed}]
        proposals[change]['requirements'] = [{'role': 'filter', 'path': 'action.hosts[0].value', 'quote': proposed}]
    with scenario_client(proposals, upstream) as client:
        client.get('/assistant/capabilities')
        original = ask(client, 'first', first)
        if status == 'empty':
            assert ask(client, 'changed', change, original)['status'] == 'empty'
        else:
            expect_plan_unverified(client, 'changed', change, original)
    assert requests == ([['Host-A'], [proposed]] if status == 'empty' else [['Host-A']])


def test_quoted_host_is_not_truncated_and_changing_one_host_keeps_the_other():
    requests = []

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert request.url.path == '/api/experiment/search'
        requests.append(request.url.params.get_list('host'))
        return httpx.Response(200, json={'items': [], 'total': 0, 'hasMore': False,
                                        'nextCursor': None, 'generation': 'g1'})

    def search(hosts, continuation='new'):
        return {'continuation': continuation,
                'action': {'tool': 'experiment_search', 'hosts': [{'value': value} for value in hosts]},
                'requirements': [{'role': 'filter', 'path': f'action.hosts[{i}].value', 'quote': value}
                                 for i, value in enumerate(hosts)]}

    first = '查宿主为「Host-A」或「Host-B」的所有实验。'
    wrong = '查宿主标签为「Host-A Run 2」的实验。'
    revise = '把宿主从「Host-A」换成「Host-C」，保留 Host-B，其他条件不变。'
    proposals = {first: search(['Host-A', 'Host-B']), wrong: search(['Host-A']),
                 revise: search(['Host-C'], 'revision')}
    with scenario_client(proposals, upstream) as client:
        client.get('/assistant/capabilities')
        expect_plan_unverified(client, 'wrong', wrong)
        initial = ask(client, 'first', first)
        assert ask(client, 'revision', revise, initial)['status'] == 'empty'
    assert requests == [['Host-A', 'Host-B'], ['Host-C', 'Host-B']]


@pytest.mark.parametrize('op, unit', [('eq', None), ('eq', 'C'), ('gt', 'C')])
def test_numeric_value_revision_inherits_previous_unit_and_comparison(op, unit):
    conditions = []

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert request.url.path == '/api/experiment/search'
        conditions.extend(json.loads(item) for item in request.url.params.get_list('condition'))
        return httpx.Response(200, json={'items': [], 'total': 0, 'hasMore': False, 'nextCursor': None,
            'generation': 'g1', 'conditionFieldChecks': [{'field': 'Temperature', 'state': 'present'}]})

    def search(value, comparison, degrees, continuation):
        return {'continuation': continuation,
                'action': {'tool': 'experiment_search', 'conditions': [
                    {'field': 'Temperature', 'op': comparison, 'value': value, 'unit': degrees}]},
                'requirements': [{'role': 'filter', 'path': 'action.conditions[0].value', 'quote': str(value)}]}

    first = '查记录温度高于 37 °C 的实验。'
    revised = '把记录条件「Temperature」换成 30，其他条件不变。'
    proposals = {first: search(37, 'gt', 'C', 'new'), revised: search(30, op, unit, 'revision')}
    with scenario_client(proposals, upstream) as client:
        client.get('/assistant/capabilities')
        initial = ask(client, 'initial', first)
        assert initial['status'] == 'empty'
        answer = ask(client, 'revised', revised, initial)
    assert answer['status'] == 'empty'
    assert answer['appliedQuery']['conditions'] == [
        {'field': 'Temperature', 'op': 'gt', 'value': 30, 'scope': 'record', 'unit': 'C'}]
    assert [(condition['value'], condition['unit']) for condition in conditions] == [(37, 'C'), (30, 'C')]


@pytest.mark.parametrize('unit, status', [('C', 'empty'), ('h', 'plan_unverified')])
def test_short_unit_answer_is_bound_to_the_missing_unit(unit, status):
    conditions = []

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert request.url.path == '/api/experiment/search'
        conditions.extend(json.loads(item) for item in request.url.params.get_list('condition'))
        return httpx.Response(200, json={'items': [], 'total': 0, 'hasMore': False,
            'nextCursor': None, 'generation': 'g1', 'conditionFieldChecks': [{'field': 'Temperature', 'state': 'present'}]})

    question = '查记录温度高于 37 的实验。'
    proposals = {
        question: {'action': {'tool': 'clarification', 'missingSlot': 'unit', 'reason': '温度使用什么单位？'}},
        '摄氏度': {'continuation': 'clarification',
                'action': {'tool': 'experiment_search', 'conditions': [
                    {'field': 'Temperature', 'op': 'gt', 'value': 37, 'unit': unit, 'scope': 'record'}]},
                'requirements': [{'role': 'filter', 'path': 'action.conditions[0].value', 'quote': '37'}]},
    }
    with scenario_client(proposals, upstream) as client:
        client.get('/assistant/capabilities')
        pending = ask(client, 'initial', question)
        if status == 'empty':
            assert ask(client, 'unit', '摄氏度', pending)['status'] == 'empty'
        else:
            expect_plan_unverified(client, 'unit', '摄氏度', pending)
    assert pending['status'] == 'clarification'
    actual = [(field['field'], field['value'], field['unit'], field['scope']) for field in conditions]
    assert actual == ([('Temperature', 37, 'C', 'record')] if unit == 'C' else [])


def test_untyped_missing_target_gets_a_localized_actionable_question():
    question = '它登记了什么方法？'
    proposal = {'action': {'tool': 'clarification', 'missingSlot': 'target',
                           'reason': 'The pronoun lacks a referent.'}}
    with scenario_client({question: proposal}, part_and_experiment) as client:
        client.get('/assistant/capabilities')
        answer = ask(client, 'ambiguous', question)
    assert answer['status'] == 'clarification'
    assert '实验' in answer['summary'] and '编号' in answer['summary'] and '名称' in answer['summary']
    assert answer['sources'] == []


@pytest.mark.parametrize('question', [
    '请把它对应实验的登记方法和出处列给我。',
    '给我它所属实验登记的方法和来源。',
])
def test_method_clarification_asks_for_the_experiment_and_keeps_the_operation(question):
    follow = '实验 77'
    wrong_hint = {'action': {'tool': 'clarification', 'missingSlot': 'target', 'missingTarget': 'part'}}
    only_identity = {'action': {'tool': 'object_details',
                                'target': {'type': 'experiment', 'mode': 'id', 'id': '77'}}}
    reads = []

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(request.url.path)
        assert request.url.path == '/api/experiment/detail/77'
        return httpx.Response(200, json={'ID': 77, 'name': 'Run 77', 'records': [], 'methodID': None})

    with scenario_client({question: wrong_hint, follow: only_identity}, upstream) as client:
        client.get('/assistant/capabilities')
        first = ask(client, 'method-missing-parent', question)
        assert first['status'] == 'clarification' and '哪个实验' in first['summary'] and not reads
        answer = ask(client, 'method-parent', follow, first)
    assert reads == ['/api/experiment/detail/77']
    assert answer['experimentMethod']['registrationState'] == 'unregistered'
    assert [source['sourceId'] for source in answer['sources']] == ['experiment:77']


@pytest.mark.parametrize('question', [
    '不查它对应实验的登记方法。请查这个元件的基本信息。',
    '它对应实验的登记方法不用查。我要这个元件的基本信息。',
])
def test_a_negated_registration_does_not_change_the_missing_object(question):
    proposal = {'action': {'tool': 'clarification', 'missingSlot': 'target', 'missingTarget': 'part'}}
    with scenario_client({question: proposal}, part_and_experiment) as client:
        client.get('/assistant/capabilities')
        answer = ask(client, 'negated-registration', question)
    assert answer['status'] == 'clarification' and '哪个元件' in answer['summary']


@pytest.mark.parametrize('first,reply,echoes', [
    ('查精确宿主为 Host-X 且 Batch >= 4 的实验，还要限定培养基。'
     '请列实验编号和来源，培养基名称我下一条补。', '培养基名称是 Broth-A。', False),
    ('查精确宿主为 Host-X 且 Batch >= 4 的实验，还要限定培养基。'
     '请列实验编号和来源，培养基名称我下一条补。', '培养基名称是 Broth-A。', True),
    ('Find experiments with exact host label Host-X and Batch >= 4. '
     'Give experiment IDs and sources. I still have to say which Medium.', 'Medium is Broth-A.', False),
    ('Find experiments with exact host label Host-X and Batch >= 4. '
     'Give experiment IDs and sources. I still have to say which Medium.', 'The medium is Broth-A.', False),
    ("Find experiments with exact host label Host-X and Batch >= 4. "
     "Filter Medium on that row, but I haven't given you the medium value yet.", 'Medium = Broth-A.', False),
    ("Find experiments with exact host label Host-X and Batch >= 4. "
     "Filter Medium on that row, but I haven't given you the medium value yet.", 'Exactly Broth-A.', False),
    ("Find experiments with exact host label Host-X and Batch >= 4. "
     "Filter Medium on that row, but I haven't given you the medium value yet.", 'Precisely Broth-A.', False),
    ("Find experiments with exact host label Host-X and Batch >= 4. "
     "Filter Medium on that row, but I haven't given you the medium value yet.", '"Exactly Broth-A".', False),
    ("Find experiments with exact host label Host-X and Batch >= 4. "
     "Filter Medium on that row, but I haven't given you the medium value yet.", 'Use Broth-A for Medium.', False),
    ("Find experiments with exact host label Host-X and Batch >= 4. "
     "Filter Medium on that row, but I haven't given you the medium value yet.", 'Use Broth-A(Lot1) for Medium.', False),
    ("Find experiments with exact host label Host-X and Batch >= 4. "
     "Filter Medium on that row, but I haven't given you the medium value yet.", 'Use Broth-A for Batch.', False),
    ("Find experiments with exact host label Host-X and Batch >= 4. "
     "Filter Medium on that row, but I haven't given you the medium value yet.", 'Use Broth-A(Lot1) for Batch.', False),
    ("Find experiments with exact host label Host-X and Batch >= 4. "
     "Filter Medium on that row, but I haven't given you the medium value yet.",
     'Use Broth-A for Medium; remove the host.', False),
    ('找精确宿主标签为 Host-X、Batch >= 4 的实验，列编号和来源。'
     '我会补一项培养基的取值。', '用“Broth-A”作为培养基。', False),
    ('Find experiments with exact host label Host-X and Batch >= 4. '
     'Give experiment IDs and sources. I still have to say which Medium.',
     'The medium I meant for this search is Broth-A.', False),
    ('找精确宿主标签为 Host-X、Batch >= 4 的实验，列编号和来源。'
     '我会补一项培养基的取值。', 'Broth-A', False),
    ('找精确宿主标签为 Host-X、Batch >= 4 的实验，列编号和来源。'
     '我会补一项培养基的取值。', '就取 Broth-A(Lot1)。', False),
    ('Find experiments with exact host label Host-X and Batch >= 4. '
     'Give experiment IDs and sources. I still have to say which Medium.',
     'The Medium value I want is Broth-A.', False),
    ('Find experiments with exact host label Host-X and Batch >= 4. '
     'Give experiment IDs and sources. I still have to say which Medium.',
     'The medium is Broth-A. Switch the host from Host-X to Host-Y.', False),
])
def test_an_incomplete_search_waits_for_the_value_and_retains_verified_filters(first, reply, echoes):
    medium_value = 'Broth-A(Lot1)' if '(Lot1)' in reply else 'Broth-A'
    rejected_values = {
        'Precisely Broth-A.': 'Precisely Broth-A',
        'Use Broth-A for Batch.': 'Broth-A',
        'Use Broth-A(Lot1) for Batch.': 'Broth-A(Lot1) for Batch',
        'Use Broth-A for Medium; remove the host.': 'Broth-A for Medium; remove the host',
    }
    if reply in rejected_values:
        medium_value = rejected_values[reply]
    elif reply == '"Exactly Broth-A".':
        medium_value = 'Exactly Broth-A'
    partial = dict(action=dict(tool='experiment_search', hosts=[dict(value='Host-X', match='exact')],
                   conditions=[dict(field='Batch', op='gte', value=4)]),
                   presentation=dict(columns=['experimentId', 'source']),
                   requirements=[
                       dict(role='filter', path='action.hosts[0].value', quote='Host-X'),
                       dict(role='filter', path='action.conditions[0].value', quote='Batch >= 4'),
                   ], unresolvedRequirements=['Medium value not provided'])
    filled_action = dict(tool='experiment_search',
                         conditions=[dict(field='Medium', op='eq', value=medium_value)])
    index = 0
    if echoes:
        filled_action['hosts'] = [dict(value='Host-Y', match='exact')]
        filled_action['conditions'].insert(0, dict(field='Batch', op='gt', value=40))
        index = 1
    host_edit = 'Switch the host' in reply
    if host_edit:
        filled_action['hosts'] = [dict(value='Host-Y', match='exact')]
    filled = dict(continuation='clarification', action=filled_action,
                  requirements=[dict(role='filter', path=f'action.conditions[{index}].value',
                                     quote=medium_value, source='current')])
    if host_edit:
        filled['requirements'].append(dict(role='filter', path='action.hosts[0].value', quote='Host-Y', source='current'))
    uncertain = '我还没选。'
    guessed = dict(continuation='clarification', action=dict(tool='experiment_search',
                    conditions=[dict(field='Medium', op='eq', value='我还没选')]))
    alternatives = 'Broth-A or Broth-B'
    guessed_combined = dict(continuation='clarification', action=dict(tool='experiment_search',
                             conditions=[dict(field='Medium', op='eq', value=alternatives)]))
    searches = []

    def catalog(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert request.url.path == '/api/experiment/search'
        searches.append((request.url.params.get_list('host'),
                         [json.loads(value) for value in request.url.params.get_list('condition')]))
        return httpx.Response(200, json=dict(items=[dict(experimentId=77, name='Run 77',
            methodId=None, contextIds=[], recordIds=['R-A'], conditions=[])],
            total=1, nextCursor=None, hasMore=False, generation='fixture'))

    with scenario_client({first: [partial, {'changes': []}], uncertain: guessed, alternatives: guessed_combined,
                          reply: [filled, {'changes': []}]}, catalog) as client:
        client.get('/assistant/capabilities')
        waiting = ask(client, 'await-medium', first)
        assert waiting['status'] == 'clarification' and '培养基' in waiting['summary']
        assert searches == [] and waiting['sources'] == []
        if echoes:
            waiting = ask(client, 'undecided-medium', uncertain, waiting)
            assert waiting['status'] == 'clarification' and searches == []
            waiting = ask(client, 'medium-alternatives', alternatives, waiting)
            assert waiting['status'] == 'clarification' and searches == []
        answer = ask(client, 'fill-medium', reply, waiting)
    if reply in rejected_values:
        assert answer['status'] == 'clarification' and searches == []
        return
    assert answer['status'] == 'answer'
    assert answer['display']['columns'] == ['experimentId', 'source']
    assert [item['sourceId'] for item in answer['sources']] == ['experiment:77']
    assert searches == [(['Host-Y' if host_edit else 'Host-X'], [
        dict(field='Batch', op='gte', value=4, scope='record', unit=None),
        dict(field='Medium', op='eq', value=medium_value, scope='record', unit=None),
    ])]


def test_spoken_condition_value_fills_the_pending_field_then_can_change_again():
    first = '筛实验时宿主标签必须精确是 Host-Fixture，培养基也要在同条记录里筛，我下一条给培养基值。'
    reply = '就 Broth-A。'
    change = '那用 Broth-B 吧。'
    def search(value, continuation):
        action = {'tool': 'experiment_search', 'conditions': [{'field': 'Medium', 'op': 'eq', 'value': value}]}
        requirements = [{'quote': value, 'role':'filter', 'path':'action.conditions[0].value'}]
        if continuation == 'clarification':
            action['hosts'] = [{'value': 'Host-Fixture'}]
            requirements.extend([{'quote':'Host-Fixture', 'role':'filter', 'path':'action.hosts[0].value'},
                                 {'quote':'培养基', 'role':'filter', 'path':'action.conditions[0].field'}])
        return {'continuation': continuation, 'action': action, 'requirements': requirements}
    proposals = {first: {'action': {'tool':'clarification','missingSlot':'condition','reason':'培养基的值是什么？'}},
                 reply: search('Broth-A', 'clarification'), change: search('Broth-B', 'revision')}
    queries = []
    def catalog(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items':[]})
        assert request.url.path == '/api/experiment/search'
        condition = json.loads(request.url.params['condition'])
        queries.append((request.url.params['host'], condition['field'], condition['value'], condition['scope']))
        return httpx.Response(200,json={'items':[], 'total':0, 'hasMore':False,'nextCursor':None,
            'generation':'g1','conditionFieldChecks':[{'field':'Medium','state':'present'}]})
    with scenario_client(proposals, catalog) as client:
        client.get('/assistant/capabilities')
        pending = ask(client, 'ask', first)
        assert pending['summary'] == '培养基的值是什么？'
        answer = ask(client, 'value', reply, pending)
        assert answer['status'] == 'empty', answer['summary']
        revised = ask(client, 'change', change, answer)
        assert revised['status'] == 'empty', revised['summary']
    assert queries == [('Host-Fixture','Medium','Broth-A','record'), ('Host-Fixture','Medium','Broth-B','record')]


def test_switching_to_page_part_keeps_direct_scope_and_columns():
    first = '列出元件 915 直接关联的实验，只要实验编号和名称。'
    change = 'Use the part on this page instead.'
    columns = ['experimentId', 'name']
    initial = part_plan('915', presentation={'format': 'table', 'columns': columns})
    initial['action']['relationshipKinds'] = ['direct-records']
    revision = {'continuation': 'revision', 'action': {'tool': 'part_experiments',
                'target': {'mode': 'reference', 'type': 'part', 'reference': 'page'}},
                'requirements': [{'role': 'target', 'path': 'action.target', 'quote': 'the part on this page'}]}
    calls = []

    def catalog(request):
        if request.url.path.endswith('/experiments'):
            calls.append((request.url.path, request.url.params['relation']))
        return part_and_experiment(request)

    with scenario_client({first: initial, change: revision}, catalog) as client:
        client.get('/assistant/capabilities')
        previous = ask(client, 'first', first)
        current = ask(client, 'switch', change, previous, pageObject={'type': 'part', 'id': '916'})
    assert calls == [('/api/part/915/experiments', 'direct'), ('/api/part/916/experiments', 'direct')]
    assert current['display']['columns'] == columns
    assert {s['sourceId'] for s in current['sources']} == {'part:916', 'experiment:917'}


@pytest.mark.parametrize('model_scope, continuation', [('page', 'new'), ('previous', 'revision')])
@pytest.mark.parametrize('pronoun', ['它', '这个元件'])
def test_ambiguous_page_and_previous_object_asks_and_resumes_selection(model_scope, continuation, pronoun):
    retrieved = []

    def upstream(request):
        if request.url.path.endswith('/experiments'):
            retrieved.append(request.url.path)
        return part_and_experiment(request)

    original = '元件 84 在哪里用过？'
    unclear = f'用表格列出{pronoun}关联的实验编号和来源。'

    def scoped(reference, followup):
        return {'continuation': followup, 'action': {'tool': 'part_experiments', 'target': {
            'mode': 'reference', 'type': 'part', 'reference': reference}}}

    ambiguous = scoped(model_scope, continuation)
    ambiguous['presentation'] = {'format': 'table', 'columns': ['experimentId', 'source']}
    ambiguous['requirements'] = [{'role': 'presentation', 'path': 'presentation', 'quote': '用表格'}]
    revision = scoped('previous', 'revision')
    revision['action']['relationshipKinds'] = ['direct-records']
    proposals = {original: part_plan('84'), unclear: ambiguous,
                 '刚才那个': scoped('previous', 'clarification'),
                 '列出当前元件的关联实验。': [scoped('previous', 'new'), scoped('page', 'new')],
                 '刚才那个，只看直接关联。': revision}
    page = {'pageObject': {'type': 'part', 'id': '85'}}
    with scenario_client(proposals, upstream) as client:
        client.get('/assistant/capabilities')
        first = ask(client, 'initial', original, **page)
        waiting = ask(client, 'ambiguous', unclear, first, **page)
        assert waiting['status'] == 'clarification'
        assert '84' in waiting['summary'] and '85' in waiting['summary'] and waiting['sources'] == []
        previous = ask(client, 'previous', '刚才那个', waiting, **page)
        assert previous['sources'][0]['sourceId'] == 'part:84'
        assert previous['display']['format'] == 'table'
        assert previous['display']['columns'] == ['experimentId', 'source']
        narrower = ask(client, 'narrower', '刚才那个，只看直接关联。', previous, **page)
        assert narrower['sources'][0]['sourceId'] == 'part:84'
        assert narrower['appliedQuery']['relationshipKinds'] == ['direct-records']
        current = ask(client, 'current', '列出当前元件的关联实验。', narrower, **page)
        assert current['sources'][0]['sourceId'] == 'part:85'
    assert retrieved == ['/api/part/84/experiments'] * 3 + ['/api/part/85/experiments']


def test_possessive_reference_after_page_change_waits_before_reading_either_part():
    question = 'List its associated experiments.'
    first = 'Which experiments used part 84?'
    requests = []

    def catalog(request):
        requests.append(request.url.path)
        return part_and_experiment(request)

    page_guess = {'action': {'tool': 'part_experiments', 'target': {
        'mode': 'reference', 'type': 'part', 'reference': 'page'}}}
    with scenario_client({first: part_plan('84'), question: page_guess}, catalog) as client:
        client.get('/assistant/capabilities')
        previous = ask(client, 'directory', first)
        assert previous['sources'][0]['sourceId'] == 'part:84'
        requests.clear()
        waiting = ask(client, 'new-page', question, previous, pageObject={'type': 'part', 'id': '85'})
        assert waiting['status'] == 'clarification'
        assert {candidate['id'] for candidate in waiting['candidates']} == {'84', '85'}
        assert set(requests) <= {'/api/part/view'}


@pytest.mark.parametrize('question', [
    'For part 84, show directly measurement-linked experiments. Table: names only. Place the citations underneath.',
    'List experiments directly referencing part 84 in a measurement. One name per experiment. Put the sources underneath.',
])
def test_measurement_link_description_keeps_an_experiment_list(question):
    proposal = part_plan('84', presentation=dict(format='table', columns=['name'], sourcePlacement='afterTable'))
    proposal['action']['relationshipKinds'] = ['direct-records']
    reads = []

    def catalog(request):
        reads.append((request.url.path, request.url.params.get('relation')))
        return part_and_experiment(request)

    with scenario_client({question: [proposal, {'changes': []}]}, catalog) as client:
        client.get('/assistant/capabilities')
        answer = ask(client, 'experiment-grain', question)
    assert answer['appliedQuery']['resultKind'] == 'experiments'
    assert answer['appliedQuery']['relationshipKinds'] == ['direct-records']
    assert answer['display']['columns'] == ['name'] and answer['display']['sourcePlacement'] == 'afterTable'
    assert answer['partExperiments']['experiments'][0]['experimentId'] == '85'
    assert 'experiment:85' in {source['sourceId'] for source in answer['sources']}
    assert ('/api/part/84/experiments', 'direct') in reads
    assert all(not path.endswith('/relationships') for path, _ in reads)


@pytest.mark.parametrize('instruction,model_columns,expected,unavailable', [
    ('Give the measurement name, value, unit, and source link.',
     [], ['measurementName', 'value', 'unit', 'source'], []),
    ('List the measurement name, stored value, unit, and source.',
     ['measurement name', 'value', 'unit'], ['measurementName', 'value', 'unit', 'source'], []),
    ('请列出单位、测量名称、原始值和来源链接。',
     ['测量名称', 'value', 'unit'], ['unit', 'measurementName', 'value', 'source'], []),
    ('这个记录里的信号名、读数和单位分别是什么？请附来源。',
     ['measurement name', 'value', 'unit'], ['measurementName', 'value', 'unit', 'source'], []),
    ('请列出测量名称、原始值和单位。请附来源。',
     ['measurementName', 'value', 'unit'], ['measurementName', 'value', 'unit', 'source'], []),
    ('List measurement name, value and unit. Attach the source link.',
     ['measurementName', 'value', 'unit'], ['measurementName', 'value', 'unit', 'source'], []),
    ('Show the measurement name and unit without source links.',
     ['measurement name', 'unit'], ['measurementName', 'unit'], []),
    ('Include measurement name, DOI, unit, and source.',
     ['measurement name', 'DOI', 'unit'], ['measurementName', 'DOI', 'unit', 'source'], ['DOI']),
    ('The caption is “Show measurement name and unit”. Give the original value.',
     ['value'], ['value'], []),
    ('Do not include the unit or show the source. Give only the original value.',
     ['value'], ['value'], []),
    ('Give the value for now. Actually, show only the source link.',
     ['source'], ['source'], []),
    ('Show the unit, DOI, and source link.',
     ['unit'], ['unit', 'DOI', 'source'], ['DOI']),
    ('Show QA-1_8 as stored.',
     [], ['measurementName', 'value', 'unit', 'source'], []),
    ('Show QA-1_8 as stored.',
     ['value'], ['value'], []),
])
def test_exact_record_keeps_requested_columns_and_order(instruction, model_columns, expected, unavailable):
    question = 'Read record QA-1_8 in experiment 77. ' + instruction
    reads = []

    def upstream(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(path)
        assert path == '/api/experiment/detail/77'
        return httpx.Response(200, json={'ID': 77, 'name': 'Fixture experiment', 'records': [
            {'ID': 'QA-1_8', 'name': 'Signal', 'value': 0, 'unit': 'au'},
            {'ID': 'QA-1_9', 'name': 'Other signal', 'value': 55, 'unit': 'au'},
        ]})

    proposal = dict(
        action=dict(tool='record_measurements', target=dict(mode='id', type='experiment', id='77'), recordId='QA-1_8'),
        presentation=dict(format='table', columns=model_columns),
        requirements=([dict(role='presentation', path='presentation.columns', quote=instruction)]
                      if not instruction.endswith('as stored.') else []),
    )
    repair = {'changes': []}
    with scenario_client({question: [proposal, repair]}, upstream) as client:
        client.get('/assistant/capabilities')
        answer = ask(client, 'record-projection', question)
    assert reads == ['/api/experiment/detail/77']
    assert answer['display']['columns'] == expected and answer['display']['unavailableColumns'] == unavailable
    assert [(fact['recordId'], fact['value']) for fact in answer['facts']] == [('QA-1_8', 0)]
    assert [source['sourceId'] for source in answer['sources']] == ['experiment:77']


@pytest.mark.parametrize('first,proposed_name,choice,expected', [
    ('查实验“Fixture Prior”的登记方法。', 'Fixture Prior', '刚才那个',
     ['/api/experiment/view', '/api/experiment/detail/88']),
    ('查实验“Fixture Prior”的登记方法。', 'Fixture Prior', '当前页', ['/api/experiment/detail/77']),
    ('不用查实验“Fixture Wrong”。请查实验“Fixture Prior”的登记方法。',
     'Fixture Wrong', '刚才那个', ['/api/experiment/view', '/api/experiment/detail/88']),
    ('查实验“Fixture Prior”的登记方法，表头写“Fixture Wrong”。',
     'Fixture Wrong', '刚才那个', ['/api/experiment/view', '/api/experiment/detail/88']),
    ('查实验“Fixture Prior”的登记方法。', 'Imaginary Name', '刚才那个',
     ['/api/experiment/view', '/api/experiment/detail/88']),
    ('Check the registered method for experiment 88.', '88', '刚才那个',
     ['/api/experiment/detail/88']),
    ('Check experiment 88 with its registered method.', '88', '刚才那个',
     ['/api/experiment/detail/88']),
    ('查实验“Fixture Prior”或“Fixture Other”的登记方法。',
     'Fixture Prior', None, []),
    ('查实验 Fixture Prior 或 Fixture Other 的登记方法。',
     'Fixture Prior', None, []),
    ('查实验 Fixture Prior 或 Fixture Other 的登记方法。',
     'Fixture Other', None, []),
    ('查实验 Fixture Prior 或 Fixture Other 的登记方法。',
     'Fixture', None, []),
    ('表头写实验 88。查实验的登记方法。', '88', None, []),
])
def test_failed_named_experiment_and_page_are_both_possible_referents(first, proposed_name, choice, expected):
    follow = '它呢？'
    possible_target = (dict(mode='id', id=proposed_name) if proposed_name.isdecimal()
                       else dict(mode='name', value=proposed_name))
    failed = dict(action=dict(tool='experiment_method', target=dict(type='experiment', **possible_target)),
        requirements=[dict(role='target', path='action.tool', quote='invented evidence')])
    ambiguous = dict(action=dict(tool='experiment_method',
        target=dict(type='experiment', mode='reference', reference='page')))
    reads = []

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(request.url.path)
        if request.url.path == '/api/experiment/view':
            assert request.url.params['filter'] == 'name#Fixture Prior'
            return httpx.Response(200, json={'items': [{'ID': 88, 'name': 'Fixture Prior'}]})
        identity = int(request.url.path.rsplit('/', 1)[-1])
        return httpx.Response(200, json={'ID': identity, 'name': 'Fixture Prior' if identity == 88 else 'Page experiment',
                                         'records': [], 'methodID': None})

    proposals = {first: [failed, {'changes': []}], follow: ambiguous}
    if choice:
        proposals[choice] = ambiguous
    with scenario_client(proposals, upstream) as client:
        client.get('/assistant/capabilities')
        page = {'type': 'experiment', 'id': '77'}
        response = client.post('/assistant/query', json=dict(requestId='failed-name', scopeKey='fixture',
                               locale='zh', message=first, pageObject=page))
        assert response.status_code == 500 and not reads
        waiting = ask(client, 'ambiguous-after-failure', follow, response.json(), pageObject=page)
        assert waiting['status'] == 'clarification'
        assert reads == [] and waiting['sources'] == []
        if not choice:
            assert 'Fixture Prior' not in waiting['summary'] and '#88' not in waiting['summary']
            still_waiting = ask(client, 'unidentified-previous', '刚才那个', waiting, pageObject=page)
            assert still_waiting['status'] == 'clarification' and still_waiting['sources'] == [] and not reads
            picked_page = ask(client, 'after-unknown-prior', '当前页', still_waiting, pageObject=page)
            assert picked_page['experimentMethod']['registrationState'] == 'unregistered'
            assert reads == ['/api/experiment/detail/77']
            return
        assert '当前' in waiting['summary'] and '刚才' in waiting['summary']
        answer = ask(client, 'confirm-object', choice, waiting, pageObject=page)
    assert reads == expected
    assert answer['experimentMethod']['registrationState'] == 'unregistered'


@pytest.mark.parametrize('bridge', ['even though', 'although', 'while'])
@pytest.mark.parametrize('first_plan_fails', [False, True])
def test_conflicting_page_keeps_the_experiment_identity_before_an_aside(bridge, first_plan_fails):
    first = (f'For this first lookup, use experiment 88 {bridge} another experiment is open: '
             'what registered method does 88 cite?')
    referent = 'Could you check the method on this one as well?'
    explicit = {'action': {'tool': 'experiment_method', 'target': {'type': 'experiment', 'mode': 'id', 'id': '88'}}}
    if first_plan_fails:
        explicit['requirements'] = [{'role': 'target', 'path': 'action.tool', 'quote': 'invented evidence'}]
    guessed_page = {'action': {'tool': 'experiment_method',
                               'target': {'type': 'experiment', 'mode': 'reference', 'reference': 'page'}}}
    reads = []

    def upstream(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(path)
        identity = int(path.rsplit('/', 1)[-1])
        return httpx.Response(200, json={'ID': identity, 'name': f'Experiment {identity}', 'records': [],
                                         'methodID': None})

    with scenario_client({first: [explicit, {'changes': []}], referent: guessed_page}, upstream) as client:
        client.get('/assistant/capabilities')
        page = {'type': 'experiment', 'id': '77'}
        if not first_plan_fails:
            answer = ask(client, 'explicit-first', first, pageObject=page)
            assert answer['experimentMethod']['experimentId'] == '88'
            assert reads == ['/api/experiment/detail/88']
            return
        failed = client.post('/assistant/query', json={
            'requestId': 'failed-first', 'scopeKey': 'fixture', 'message': first, 'pageObject': page,
        })
        assert failed.status_code == 500 and not reads
        waiting = ask(client, 'unresolved-reference', referent, failed.json(), pageObject=page)
        assert waiting['status'] == 'clarification' and not waiting['sources'] and not reads
        selected = ask(client, 'select-failed-experiment', '刚才那个', waiting, pageObject=page)
        assert selected['experimentMethod']['experimentId'] == '88'
        assert reads == ['/api/experiment/detail/88']


@pytest.mark.parametrize('choose_page,page_id', [(False, '77'), (True, '77'), (True, '88')])
def test_named_exclusion_does_not_authorize_an_experiment_before_an_aside(choose_page, page_id):
    message = 'Use the current page for its registered method, not experiment 88 even though I mentioned it earlier.'
    reads = []

    def upstream(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(path)
        identity = int(path.rsplit('/', 1)[-1])
        return httpx.Response(200, json={'ID': identity, 'name': f'Experiment {identity}', 'records': [],
                                         'methodID': None})

    scope = ({'mode': 'reference', 'reference': 'page'} if choose_page else {'mode': 'id', 'id': '88'})
    proposed = {'action': {'tool': 'experiment_method', 'target': {'type': 'experiment', **scope}}}
    page = {'type': 'experiment', 'id': page_id}
    with scenario_client({message: [proposed, {'changes': []}]}, upstream) as client:
        client.get('/assistant/capabilities')
        if not choose_page:
            expect_plan_unverified(client, 'exclude-other', message, pageObject=page)
            assert not reads
            return
        answer = ask(client, 'select-page', message, pageObject=page)
    if page_id == '88':
        assert answer['status'] == 'clarification' and not reads
        return
    assert answer['experimentMethod']['experimentId'] == '77'
    assert reads == ['/api/experiment/detail/77']


@pytest.mark.parametrize('message,lookup', [
    ('I need the catalog entry for experiment 77 as a citation, does it have a registered method at all?', True),
    ('Please take experiment 77 from that list and check which method is registered for it. Link both entries.', True),
    ('The report mentions experiment 77 from last week. Show the registered method for the experiment on screen.', False),
    ('Do not take experiment 77 from that list. Show the registered method for the current experiment.', False),
    ('The title for the current experiment is experiment 77 from last week. What method is registered for this experiment?', False),
    ('Please take experiment 77 from that list, or experiment 88 from the other list. Which one should we check for a registered method?', False),
    ('Take note that experiment 77 from last week was archived. Show the registered method for the experiment on screen.', False),
    ('Take the title experiment 77 from yesterday’s report as the column heading. What method is registered for the experiment on screen?', False),
    ('Use experiment 77 as a citation in the column heading. What registered method does the current page use?', False),
    ('Use experiment 77 as a citation in the column title. What registered method does the current page use?', False),
])
def test_experiment_citation_wording_keeps_the_explicit_method_target(message, lookup):
    proposed = {'action': {'tool': 'experiment_method',
                           'target': {'type': 'experiment', 'mode': 'id', 'id': '77'}},
                'requirements': [{'role': 'target', 'path': 'action.target.id', 'quote': 'experiment 77'}]}
    reads = []

    def catalog(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(request.url.path)
        return httpx.Response(200, json={'ID': 77, 'name': 'Citation experiment', 'records': [], 'methodID': None})

    with scenario_client({message: [proposed, {'changes': []}]}, catalog) as client:
        client.get('/assistant/capabilities')
        if not lookup:
            expect_plan_unverified(client, 'citation-heading', message, pageObject={'type': 'experiment', 'id': '78'})
            assert not reads
            return
        answer = ask(client, 'citation', message, pageObject={'type': 'experiment', 'id': '78'})
    assert answer['status'] == 'empty'
    assert reads == ['/api/experiment/detail/77']
    assert [source['sourceId'] for source in answer['sources']] == ['experiment:77']


@pytest.mark.parametrize('instruction,requires_choice', [
    ('If there are multiple matches, let me choose before showing details.', True),
    ('If there are multiple matches, ask me to pick one before returning details.', True),
    ('If more than one matches, ask me which one.', True),
    ('同名的先列出来，我有目录编号可以选。', True),
    ('先把同名方法列给我，我会按编号选择。', True),
    ('If several matches have this title, put the options in front of me and I can pick by ID.', True),
    ('If there are multiple matches, select all matching titles.', False),
    ('If there are multiple matches, do not ask me to choose.', False),
    ('If there are multiple matches, no need to ask me to choose. Show all matches.', False),
    ('若有同名方法，别让我选，全部列出来。', False),
    ('同名的全部列出来，不用由我选择。', False),
    ('同名的我有目录编号可以选，不过这次不用选，请直接显示全部。', False),
    ('I can pick a column format later. For multiple matches, show all matching methods.', False),
    ('If there are multiple matches, let me choose. Do not wait for my selection. Show all matches.', False),
    ('如果有多个匹配，让我先选择表头，所有匹配方法都要。', False),
])
@pytest.mark.parametrize('tool,exact', [('method_search', True), ('catalog_search', True), ('catalog_search', False)])
def test_duplicate_method_titles_wait_for_selection_before_returning_sources(instruction, requires_choice, tool, exact):
    wording = 'Find the exact method title "Fixture Method". ' if exact else 'Find methods whose titles contain "Fixture Method". '
    question = wording + instruction
    names = {i: ('Fixture Method' if exact else f'Fixture Method {i}') for i in (42, 43)}
    if tool == 'catalog_search':
        proposal = dict(action=dict(tool=tool, kind='method', field='name', operator='#', value='Fixture Method'))
        if requires_choice:
            proposal['requirements'] = [dict(path='action.value', role='target', quote='Fixture Method')]
    else:
        proposal = dict(action=dict(tool=tool, term='Fixture Method', searchIn='title', match='exact'))
    reads = []

    def upstream(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(path)
        if path == '/api/method/view':
            assert request.url.params['filter'] == 'name#Fixture Method'
            return httpx.Response(200, json={'items': [{'ID': i, 'name': name} for i, name in names.items()]})
        assert path in ('/api/method/detail/42', '/api/method/detail/43')
        identity = int(path.rsplit('/', 1)[-1])
        return httpx.Response(200, json={'ID': identity, 'name': names[identity], 'operations': []})

    with scenario_client({question: proposal}, upstream) as client:
        client.get('/assistant/capabilities')
        waiting = ask(client, 'matched-methods', question)
        if not requires_choice:
            assert waiting['status'] == 'answer' and not waiting['candidates']
            assert {source['sourceId'] for source in waiting['sources']} == {'method:42', 'method:43'}
            return
        assert waiting['status'] == 'clarification' and waiting['sources'] == []
        assert {row['id'] for row in waiting['candidates']} == {'42', '43'}
        assert reads == ['/api/method/view']
        choice = next(row for row in waiting['candidates'] if row['id'] == '43')
        reads.clear()
        answer = ask(client, 'chosen-method', 'Fixture Method', waiting, selection={'candidateId': choice['candidateId']})
    assert reads == ['/api/method/detail/43']
    assert [source['sourceId'] for source in answer['sources']] == ['method:43']


@pytest.mark.parametrize('event', [
    'select', 'single-match', 'wrong-quote', 'wrong-match', 'switch', 'revoked',
    'display-heading', 'display-fragment', 'format-example', 'declined-choice',
    'substring-mismatch', 'substring-after-heading', 'negated-substring',
])
def test_named_part_duplicate_choice_preserves_both_relationships(event):
    name = 'Fixture-P9'
    choose = '若目录中有重名，请让我先选'
    match = '请按完整名称精确匹配'
    instruction = {
        'display-heading': f'列名写成{choose}',
        'display-fragment': f'列名写成{choose}',
        'format-example': f'表格示例：{choose}',
        'declined-choice': f'{choose}。改为不用让我选，直接列出',
    }.get(event, choose)
    choice_quote = {
        'wrong-quote': '实验编号及来源',
        'display-fragment': '请让我先选',
    }.get(event, choose)
    naming = '名称包含' if event == 'substring-mismatch' else '名为'
    question = f'要查{naming}“{name}”的元件，列出它用实测或背景关联的实验编号及来源。{instruction}。'
    if event == 'wrong-match':
        question += match + '。'
    if event == 'substring-mismatch':
        question += '请按包含匹配，所有名称含这段文字的元件都算。'
    elif event == 'substring-after-heading':
        question += '表头写作实验编号，实际查找请按包含匹配，所有名称含这段文字的元件都算。'
    elif event == 'negated-substring':
        question += '不要用包含匹配。'
    proposal = {
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'name', 'type': 'part', 'value': name,
                       'match': 'contains' if event == 'wrong-match' else 'exact'},
            'relationshipKinds': ['direct-records', 'context-records'],
            'resultRange': 'all',
        },
        'presentation': {'columns': ['experimentId', 'source'], 'includeSources': True},
        'requirements': [
            {'quote': f'{naming}“{name}”的元件', 'role': 'target', 'path': 'action.target.value', 'source': 'current'},
            {'quote': '用实测或背景关联', 'role': 'filter', 'path': 'action.relationshipKinds', 'source': 'current'},
            {'quote': '实验编号及来源', 'role': 'presentation', 'path': 'presentation.columns', 'source': 'current'},
            {'quote': choice_quote, 'role': 'presentation', 'path': 'action.target.match', 'source': 'current'},
        ],
    }
    switch = '请查元件 58 的登记名称。'
    new = {'action': {'tool': 'object_details', 'target': {'type': 'part', 'mode': 'id', 'id': '58'},
                      'fields': ['name']}}
    reads = []
    revoked = False

    def upstream(request):
        path = request.url.path
        if path == '/api/part/view' and 'filter' not in request.url.params:
            return httpx.Response(403 if revoked else 200, json={'items': []})
        reads.append((path, request.url.params.get('relation')))
        if path == '/api/part/view':
            assert request.url.params['filter'] == f'name#{name}'
            if event in ('substring-mismatch', 'substring-after-heading'):
                return httpx.Response(200, json={'items': [
                    {'ID': 84, 'name': name},
                    {'ID': 58, 'name': f'{name}-B'},
                    {'ID': 59, 'name': f'{name}-B'},
                ]})
            identities = (84,) if event == 'single-match' else (58, 84)
            return httpx.Response(200, json={'items': [{'ID': identity, 'name': name} for identity in identities]})
        if path.startswith('/api/part/detail/'):
            return httpx.Response(200, json={'ID': int(path.rsplit('/', 1)[-1]), 'name': name})
        return part_and_experiment(request)

    with scenario_client({question: [proposal, {'changes': []}], switch: new}, upstream) as client:
        client.get('/assistant/capabilities')
        if event in ('wrong-quote', 'wrong-match', 'display-heading', 'display-fragment', 'format-example', 'declined-choice',
                     'substring-mismatch', 'substring-after-heading'):
            expect_plan_unverified(client, 'part-mismatched-evidence', question)
            assert reads == []
            return
        waiting = ask(client, 'matched-parts', question)
        if event == 'single-match':
            answer = waiting
        else:
            assert waiting['status'] == 'clarification'
            assert not waiting['sources'] and waiting['partExperiments'] is None
            assert [row['id'] for row in waiting['candidates']] == ['58', '84']
            assert reads == [('/api/part/view', None), ('/api/part/detail/58', None), ('/api/part/detail/84', None)]
            choice = next(row for row in waiting['candidates'] if row['id'] == '84')
            if event == 'switch':
                assert ask(client, 'new-part-query', switch, waiting)['status'] == 'answer'
            revoked = event == 'revoked'
            reads.clear()
            response = client.post('/assistant/query', json={
                'requestId': 'chosen-part', 'scopeKey': 'fixture', 'message': '选择元件',
                'conversationId': waiting['conversationId'], 'selection': {'candidateId': choice['candidateId']},
            })
            if event in ('switch', 'revoked'):
                assert response.status_code == (403 if revoked else 422)
                assert reads == []
                return
            assert response.status_code == 200, response.text
            answer = response.json()
    assert answer['status'] == 'answer'
    assert [(path, relation) for path, relation in reads if path.endswith('/experiments')] == [
        ('/api/part/84/experiments', 'all'),
    ]
    assert answer['appliedQuery']['relationshipKinds'] == ['direct-records', 'context-records']
    assert answer['display']['columns'] == ['experimentId', 'source']
    assert {source['sourceId'] for source in answer['sources']} == {'part:84', 'experiment:85'}


@pytest.mark.parametrize('instruction,ids,status', [
    ('Wait for my selection before opening any details, even if there is only one match.', [42], 'clarification'),
    ('List the methods with the same title. Wait for my selection before opening any details.', [42], 'clarification'),
    ('请先列出同名的方法，等我选了再读详情。', [42], 'clarification'),
    ('If there are multiple exact matches, let me choose.', [42], 'answer'),
    ('If there are multiple exact matches, show the choices.', [42, 43], 'clarification'),
])
@pytest.mark.parametrize('proposed_tool', ['object_details', 'method_search'])
def test_named_method_exact_match_and_unconditional_confirmation(instruction, ids, status, proposed_tool):
    question = 'Find the exact method title "Fixture Method". ' + instruction
    proposal = {'action': {'tool': 'object_details',
                           'target': {'type': 'method', 'mode': 'name', 'value': 'Fixture Method', 'match': 'contains'}}}
    if proposed_tool == 'method_search':
        proposal = {'action': {'tool': 'method_search', 'term': 'Fixture Method', 'searchIn': 'title', 'match': 'exact'}}
    reads = []

    def upstream(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(path)
        if path == '/api/method/view':
            rows = [{'ID': identity, 'name': 'Fixture Method'} for identity in ids]
            rows.append({'ID': 44, 'name': 'Fixture Method Annex'})
            return httpx.Response(200, json={'items': rows})
        identity = int(path.rsplit('/', 1)[-1])
        assert identity in ids
        return httpx.Response(200, json={'ID': identity, 'name': 'Fixture Method', 'operations': []})

    with scenario_client({question: proposal}, upstream) as client:
        client.get('/assistant/capabilities')
        result = ask(client, 'exact-method', question)
        assert result['status'] == status
        if status == 'answer':
            assert reads == ['/api/method/view', '/api/method/detail/42']
            assert [item['sourceId'] for item in result['sources']] == ['method:42']
            return
        assert reads == ['/api/method/view'] and not result['sources']
        assert [int(row['id']) for row in result['candidates']] == ids
        selection = {'candidateId': result['candidates'][-1]['candidateId']}
        answer = ask(client, 'selected-exact-method', '选择', result, selection=selection)
    assert reads == ['/api/method/view', f'/api/method/detail/{ids[-1]}']
    assert [item['sourceId'] for item in answer['sources']] == [f'method:{ids[-1]}']


@pytest.mark.parametrize('event,expected_status', [
    ('retry', 200), ('history', 200), ('rename-on-retry', 409), ('missing-on-retry', 409),
    ('directory-denied', 403), ('selected-detail-denied', 403), ('history-with-details-denied', 403),
])
def test_only_method_candidate_identity_is_rechecked_until_selection(event, expected_status):
    question = 'Find methods whose titles contain "Fixture Method". Let me pick one before showing details.'
    plan = {'action': {'tool': 'object_details',
                       'target': {'type': 'method', 'mode': 'name', 'value': 'Fixture Method', 'match': 'contains'}}}
    names = {'42': 'Fixture Method, development', '43': 'Fixture Method #final'}
    reads = []
    changed = False

    def upstream(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(path)
        if path == '/api/method/view':
            filter_text = request.url.params['filter']
            if filter_text == 'name#Fixture Method':
                return httpx.Response(200, json={'items': [{'ID': i, 'name': name} for i, name in names.items()]})
            prefix, identity = filter_text.split('=')
            assert prefix == 'ID' and identity in names and request.url.params['pageSize'] == '1'
            if changed and event == 'directory-denied':
                return httpx.Response(403)
            name = 'Renamed method' if changed and event == 'rename-on-retry' and identity == '43' else names[identity]
            rows = [] if changed and event == 'missing-on-retry' and identity == '43' else [{'ID': identity, 'name': name}]
            return httpx.Response(200, json={'items': rows})
        assert path in ('/api/method/detail/42', '/api/method/detail/43')
        identity = path.rsplit('/', 1)[-1]
        if changed and identity == '43':
            return httpx.Response(403)
        return httpx.Response(200, json={'ID': identity, 'name': names[identity], 'operations': []})

    with scenario_client({question: plan}, upstream) as client:
        client.get('/assistant/capabilities')
        waiting = ask(client, 'method-name-choice', question)
        assert reads == ['/api/method/view']
        assert not waiting['sources'] and {row['id'] for row in waiting['candidates']} == {'42', '43'}
        candidate_id = next(row['candidateId'] for row in waiting['candidates'] if row['id'] == '43')
        chosen = dict(requestId='pick-method', scopeKey='fixture', conversationId=waiting['conversationId'],
                      message='选择', selection={'candidateId': candidate_id})
        if event == 'history-with-details-denied':
            response = client.post('/assistant/query', json=chosen)
            assert response.status_code == 200 and response.json()['sources'][0]['sourceId'] == 'method:43'
            assert reads[-1] == '/api/method/detail/43'
        reads.clear()
        changed = True
        if event.startswith('history'):
            response = client.get('/assistant/conversations/' + waiting['conversationId'], params={'scopeKey': 'fixture'})
        elif event == 'selected-detail-denied':
            response = client.post('/assistant/query', json=chosen)
        else:
            response = client.post('/assistant/query', json=dict(scopeKey='fixture', locale='zh',
                                   requestId='method-name-choice', message=question))

    assert response.status_code == expected_status, response.text
    if event in ('selected-detail-denied', 'history-with-details-denied'):
        assert [path for path in reads if '/detail/' in path] == ['/api/method/detail/43']
        assert not response.json().get('sources') and not response.json().get('turns')
    else:
        assert reads and set(reads) == {'/api/method/view'}
    if event == 'retry':
        assert response.json() == waiting
    elif event == 'history':
        assert response.json()['turns'][0]['answer'] == waiting
    elif event in ('rename-on-retry', 'missing-on-retry'):
        assert response.json()['code'] == 'candidate_changed'


@pytest.mark.parametrize('text,title,valid', [
    ('Optical response in A. borealis. Give me the entries to choose between; I will pick the one whose catalogue number matches my notes.',
     'Optical response in A. borealis', True),
    ('Optical response in A. borealis.', 'Optical response in A. borealis', True),
    ('Optical response in A. borealis. Give me the entries to choose between.', 'Optical response in A', False),
    ('Optical response.v2. Give me the entries to choose between.', 'Optical response', False),
    ('Optical response. Extended calibration. Give me the entries to choose between.', 'Optical response', False),
    ('Optical response. How to verify calibration. Find that entire two-sentence title.', 'Optical response', False),
    ('Optical response. Give me Revised response instead. Do not open the first method.', 'Optical response', False),
    ('Optical response II. Give me the entries to choose between.', 'Optical response', False),
], ids=['sentence-followed-by-request', 'final-stop', 'abbreviation', 'version', 'title-after-stop',
        'title-that-looks-like-a-request', 'replaced-target', 'longer-title'])
def test_unquoted_method_title_must_end_before_sentence_punctuation(text, title, valid):
    question = 'In the methods catalogue I have a title but it belongs to two entries: ' + text
    proposal = {'action': {'tool': 'object_details', 'fields': ['ID', 'name'],
                           'target': {'type': 'method', 'mode': 'name', 'value': title, 'match': 'exact'}},
                'requirements': [{'role': 'target', 'path': 'action.target.value', 'quote': title}]}
    reads = []

    def upstream(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(path)
        assert path == '/api/method/view' and request.url.params['filter'] == 'name#' + title
        return httpx.Response(200, json={'items': [{'ID': 42, 'name': title}, {'ID': 43, 'name': title}]})

    with scenario_client({question: [proposal, {'changes': []}]}, upstream) as client:
        client.get('/assistant/capabilities')
        if not valid:
            expect_plan_unverified(client, 'truncated-title', question)
            assert reads == []
            return
        answer = ask(client, 'complete-title', question)
    assert answer['status'] == 'clarification'
    assert [row['id'] for row in answer['candidates']] == ['42', '43']
    assert reads == ['/api/method/view']


@pytest.mark.parametrize('question,kind,valid', [
    ('Find the method named Optical response.', 'method', True),
    ('Do not open the method named Optical response.', 'method', False),
    ('Find the method named Revised response, not the method named Optical response.', 'method', False),
    ('The requested column heading is: Optical response.', 'method', False),
    ('Do not read the following method:\nOptical response.', 'method', False),
    ('Use the following only as a column heading:\nOptical response.', 'method', False),
    ('Find the method named Optical response.', 'experiment', False),
    ('Find both the method named Revised response and the method named Optical response.', 'method', False),
    ('Find the method named Revised response. Then find the method named Optical response.', 'method', False),
    ('Exclude the method with the following title: Optical response.', 'method', False),
    ('Do not open the method. Give this column the title: Optical response.', 'method', False),
    ('Find both methods, first title: Revised response; second title: Optical response.', 'method', False),
])
def test_full_stop_preserves_one_affirmative_typed_name(question, kind, valid):
    proposal = {'action': {'tool': 'object_details', 'target': {
        'type': kind, 'mode': 'name', 'value': 'Optical response', 'match': 'exact'}},
        'requirements': [{'path': 'action.target.value', 'role': 'target', 'quote': 'Optical response'}]}
    reads = []

    def upstream(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(path)
        if path == f'/api/{kind}/view':
            return httpx.Response(200, json={'items': [{'ID': 42, 'name': 'Optical response'}]})
        return httpx.Response(200, json={'ID': 42, 'name': 'Optical response', 'operations': [], 'records': []})

    with scenario_client({question: [proposal, {'changes': []}]}, upstream) as client:
        client.get('/assistant/capabilities')
        if not valid:
            expect_plan_unverified(client, 'title-is-not-target', question)
            assert reads == []
            return
        answer = ask(client, 'single-typed-title', question)
    assert [row['sourceId'] for row in answer['sources']] == ['method:42']
    assert reads == ['/api/method/view', '/api/method/detail/42']


@pytest.mark.parametrize('switch_before_choice', [False, True])
def test_missing_experiment_name_and_candidate_keep_the_record_identity(switch_before_choice):
    details = []
    summaries = []

    def upstream(request):
        path = request.url.path
        if path == '/api/experiment/view':
            return httpx.Response(200, json={'items': [{'ID': 12, 'name': 'Run alpha'}, {'ID': 13, 'name': 'Run alpha'}]})
        if path == '/api/experiment/summaries':
            identities = request.url.params.get_list('ID')
            summaries.append(identities)
            return httpx.Response(200, json={'generation': 'g1', 'items': [
                {'ID': int(identity), 'name': 'Run alpha', 'recordCount': 1} for identity in identities
            ]})
        if '/api/experiment/detail/' in path:
            details.append(path)
            identity = int(path.rsplit('/', 1)[-1])
            return httpx.Response(200, json={'ID': identity, 'name': 'Run alpha', 'records': [
                {'ID': '1_2', 'name': 'Saved value', 'value': identity, 'unit': ''},
            ]})
        return part_and_experiment(request)

    first = '记录 1_2 测了啥？'
    name = '实验「Run alpha」'
    new = '列出元件 58 的关联实验。'
    proposals = {
        first: {'action': {'tool': 'record_measurements', 'target': {
            'mode': 'reference', 'type': 'experiment', 'reference': 'demonstrative'}, 'recordId': '1_2'}},
        name: {'decision':'supply','experimentName':'Run alpha','quote':name},
        new: part_plan('58'),
    }
    with scenario_client(proposals, upstream) as client:
        client.get('/assistant/capabilities')
        question = ask(client, 'record', first)
        candidates = ask(client, 'name', name, question)
        assert candidates['status'] == 'clarification'
        assert candidates['facts'] == []
        assert details == [] and summaries == [['12', '13']]
        choice = next(item for item in candidates['candidates'] if item['id'] == '13')
        if switch_before_choice:
            assert ask(client, 'switch', new, candidates)['status'] == 'answer'
        response = client.post('/assistant/query', json=dict(
            requestId='select', scopeKey='fixture', message='选择实验',
            conversationId=candidates['conversationId'], selection={'candidateId': choice['candidateId']}))
    if switch_before_choice:
        assert response.status_code == 422
        assert details == []
    else:
        assert response.json()['status'] == 'answer'
        assert [(item['experimentId'], item['recordId'], item['value']) for item in response.json()['facts']] == [
            ('13', '1_2', 13)]
        assert details == ['/api/experiment/detail/13']


@pytest.mark.parametrize('message,identity,record', [
    ('我查过了，就是 77 那个', '77', 'QA-2_5'),
    ("I checked, it's 77.", '77', 'QA-2_5'),
    ('我不知道名字，但实验编号是77。', '77', 'QA-2_5'),
    ('不是实验77，是实验78。', '78', 'QA-2_5'),
    ('Experiment 77.', '77', 'QA-2_5'),
    ('所属实验编号 77。请按先前的记录号接着核对。', '77', 'QA-2_5'),
    ('父实验是实验 77。请按上面的记录号继续查询。', '77', 'QA-2_5'),
    ('实验 77，刚才说错了，记录是 QA-2_6。', '77', 'QA-2_6'),
    ('实验 77，刚才的记录号写错了，应当是 QA-2_6。', '77', 'QA-2_6'),
    ('实验 77，刚才的记录号写错了，应当是 QA-2_50。', '77', 'QA-2_50'),
])
def test_verified_parent_reply_preserves_or_explicitly_corrects_the_record(message, identity, record):
    question = '记录 QA-2_5 测了什么？'
    first = {'action':{'tool':'record_measurements','recordId':'QA-2_5','target':{
        'type':'experiment','mode':'reference','reference':'demonstrative'}}}
    proposal = {'decision':'supply','experimentId':identity,'quote':identity}
    if message == 'Experiment 77.':
        proposal = {'decision':'new'}
    elif message.startswith('所属实验编号'):
        proposal = {'decision': 'unclear'}
    if record != 'QA-2_5':
        if record == 'QA-2_50':
            proposal = {'decision':'correct', 'experimentId':'77', 'experimentName':None,
                        'quote':message, 'recordId':'QA-2_50', 'recordQuote':'应当是 QA-2_50'}
        elif '应当' in message:
            proposal = {'decision':'correct', 'recordId':record, 'recordQuote':'刚才的记录号写错了，应当是 QA-2_6'}
        else:
            proposal.update(recordId=record, recordQuote='记录是 QA-2_6')
    reads = []
    def catalog(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items':[]})
        reads.append(request.url.path)
        return httpx.Response(200, json={'ID':int(identity),'name':'Fixture experiment','records':[
            {'ID':'QA-2_5','name':'First','value':0,'unit':''}, {'ID':'QA-2_6','name':'Revised','value':6,'unit':'AU'},
            {'ID':'QA-2_50','name':'Revised','value':50,'unit':'AU'}]})
    with scenario_client({question:first,message:proposal}, catalog) as client:
        client.get('/assistant/capabilities')
        waiting = ask(client, 'question', question)
        answer = ask(client, 'answer', message, waiting)
    assert reads == ['/api/experiment/detail/' + identity]
    assert [(r['experimentId'],r['recordId']) for r in answer['facts']] == [(identity,record)]


def test_record_can_be_corrected_before_the_experiment_is_known():
    question, change = '记录 B-5 的值？', '不是 B-5，记录是 B-50，实验号我再查。'
    initial = {'action':{'tool':'record_measurements','target':{
        'type':'experiment','mode':'reference','reference':'demonstrative'}, 'recordId':'B-5'}}
    corrected = {'decision':'correct', 'recordId':'B-50', 'recordQuote':'记录是 B-50'}
    def supply(payload):
        assert payload['missingExperiment']['recordId'] == 'B-50'
        return {'decision':'supply','experimentId':'77','quote':'77'}
    reads = []
    def catalog(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items':[]})
        reads.append(request.url.path)
        return httpx.Response(200, json={'ID':77,'name':'Fixture','records':[
            {'ID':'B-5','name':'Older','value':5,'unit':''}, {'ID':'B-50','name':'Correct','value':50,'unit':''}]})
    with scenario_client({question:initial, change:corrected, '77':supply}, catalog) as client:
        client.get('/assistant/capabilities')
        first = ask(client, 'first', question)
        waiting = ask(client, 'change', change, first)
        assert waiting['status'] == 'clarification' and reads == []
        answer = ask(client, 'parent', '77', waiting)
    assert reads == ['/api/experiment/detail/77']
    assert [(r['recordId'],r['value']) for r in answer['facts']] == [('B-50',50)]


@pytest.mark.parametrize('reply,decision', [('先别查实验 77', 'supply'), ('请改查实验 77 的登记方法', 'supply'),
    ('Experiment 77, I am not sure.', 'supply'), ('实验 77，记录要换成 B-50', 'supply'),
    ('Experiment 77, I am not sure.', 'new'), ('What is the registered method for experiment 77?', 'supply'),
    ('My interest is the registration on experiment 77.', 'supply'),
    ('Experiment 77. My interest is its registration.', 'supply')])
def test_partial_parent_proposal_cannot_trigger_the_superseded_measurement(reply, decision):
    first = '查记录 B-5 的测量值。'
    record = {'action':{'tool':'record_measurements','recordId':'B-5','target':{
        'type':'experiment','mode':'reference','reference':'demonstrative'}}}
    reads = []
    def catalog(request):
        if request.url.path != '/api/part/view':
            reads.append(request.url.path)
        return httpx.Response(200, json={'items':[]})
    def proposal(payload):
        if 'missingExperiment' in payload or reply.startswith(('请', 'What')):
            return {'decision':decision,'experimentId':'77' if decision == 'supply' else '88','quote':'77'}
        return {'action':{'tool':'object_details','target':{'type':'experiment','mode':'id','id':'77'},'fields':['name']}}
    with scenario_client({first:record, reply:proposal},catalog) as client:
        client.get('/assistant/capabilities')
        waiting = ask(client, 'first', first)
        answer = client.post('/assistant/query', json={'conversationId':waiting['conversationId'],
            'requestId':'parent', 'scopeKey':'fixture', 'message':reply})
        assert not reads and not answer.json().get('facts')


@pytest.mark.parametrize('changed', [
    'Could you show me the registered method for experiment 77?',
    'Leave that reading for now. Which Methods entry was registered in experiment 77? Give the source.',
])
def test_method_question_with_an_experiment_id_is_planned_as_a_new_request(changed):
    first = '查记录 B-5 的测量值。'
    record = {'action':{'tool':'record_measurements','recordId':'B-5','target':{
        'type':'experiment','mode':'reference','reference':'demonstrative'}}}
    def proposal(payload):
        if 'missingExperiment' in payload:
            return {'decision':'supply','experimentId':'77','quote':'77'}
        return {'action':{'tool':'experiment_method','target':{'type':'experiment','mode':'id','id':'77'}}}
    def catalog(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items':[]})
        assert request.url.path == '/api/experiment/detail/77'
        return httpx.Response(200, json={'ID':77, 'name':'Fixture', 'methodID':None,
                              'records':[{'ID':'B-5','name':'Old task','value':8,'unit':''}]})
    with scenario_client({first:record, changed:proposal},catalog) as client:
        client.get('/assistant/capabilities')
        waiting = ask(client, 'first', first)
        answer = ask(client, 'new', changed, waiting)
    assert not answer['facts']
    assert answer['experimentMethod']['registrationState'] == 'unregistered'


@pytest.mark.parametrize('failure, http_status', [('projection', 500), ('timeout', 504)])
def test_revision_uses_retryable_failed_task_or_last_valid_result(monkeypatch, failure, http_status):
    paths = []
    first = '列出元件 58 的关联实验。'
    different = '列出元件 84 的关联实验。'
    followup = '只看直接关联。'
    original = Assistant.execute

    async def with_failure(self, body, cid, session, **options):
        answer = await original(self, body, cid, session, **options)
        if body.message == different:
            if failure == 'timeout':
                raise TimeoutError
            answer['status'] = 'invalid_projection'
        return answer

    def upstream(request):
        if request.url.path.endswith('/experiments'):
            paths.append((request.url.path, request.url.params['relation']))
        return part_and_experiment(request)

    monkeypatch.setattr(Assistant, 'execute', with_failure)
    revision = {'continuation': 'revision', 'action': {'tool': 'part_experiments', 'target': {
        'mode': 'reference', 'type': 'part', 'reference': 'previous'}, 'relationshipKinds': ['direct-records']}}
    with scenario_client({first: part_plan('58'), different: part_plan('84'), followup: revision},
                         upstream, raise_server_exceptions=False) as client:
        client.get('/assistant/capabilities')
        initial = ask(client, 'first', first)
        failed = client.post('/assistant/query', json={'requestId': 'different', 'scopeKey': 'fixture',
            'message': different, 'conversationId': initial['conversationId']})
        assert failed.status_code == http_status
        narrowed = ask(client, 'follow-up', followup, initial)
    assert narrowed['status'] == 'answer'
    expected_part = '84' if failure == 'timeout' else '58'
    assert narrowed['partExperiments']['partId'] == expected_part
    assert paths == [('/api/part/58/experiments', 'all'), ('/api/part/84/experiments', 'all'),
                     (f'/api/part/{expected_part}/experiments', 'direct')]
