import json

import httpx
import pytest

from QueryErrors import expect_plan_unverified
from test_query_followups import ask, part_and_experiment, scenario_client
from test_query_planning import planned_client, send


@pytest.mark.parametrize('question,quote,option', [
    ('先按元件 ID 9901 的背景关联找到实验，然后把这些实验中的所有测量记录都列出来，包含不关联这个元件的记录。',
     '背景关联', '实验编号'),
    ('Use genetic context for part #9901 to select experiments. Return all measurements in those experiments, including rows unrelated to that part.',
     'genetic context', 'one experiment by ID'),
    ('Use genetic context for part #9901 to select experiments. For each selected experiment, return every measurement, including rows unrelated to that part.',
     'genetic context', 'one experiment by ID'),
    ('Use part 9901 to select experiments that directly mention it. '
     'Return every record inside the selected experiments, including unrelated records.',
     'directly mention', 'one experiment by ID'),
    ('Use part 9901 to select the experiments it directly references. '
     'Return every record within the selected experiments.',
     'directly references', 'one experiment by ID'),
    ('Use part 9901 to select the experiments it directly references. '
     'Return every record within the selected experiments that directly references part 9902. Exclude unrelated records.',
     'directly references', 'one experiment by ID'),
])
def test_whole_experiment_measurements_do_not_become_part_associated_record_reads(question, quote, option):
    reads = []

    def upstream(req):
        if req.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(req.url.path)
        if req.url.path == '/api/experiment/detail/77':
            return httpx.Response(200, json={'ID': 77, 'name': 'Run 77', 'records': [
                {'ID': 'C_2', 'name': 'Readout', 'value': 0, 'unit': ''}]})
        return httpx.Response(404, json={'detail': 'Not Found'})

    proposed = dict(action=dict(tool='measurements', target=dict(type='part', mode='id', id='9901'),
                                relationshipKinds=['context-records']),
                    requirements=[dict(role='filter', path='action.relationshipKinds', quote=quote)])
    confirmed = dict(continuation='clarification',
                     action=dict(tool='measurements', target=dict(type='experiment', mode='id', id='77')))
    choice = '那就查看实验 77 的所有测量值。'

    def after_clarification(payload):
        assert not payload.get('validationErrors'), payload['validationErrors']
        return confirmed

    with scenario_client({question: [proposed, {'changes': []}], choice: after_clarification}, upstream) as client:
        client.get('/assistant/capabilities')
        reply_language = 'en' if question.startswith('Use') else 'zh'
        first = client.post('/assistant/query', json=dict(requestId='first', scopeKey='fixture',
                            message=question, locale=reply_language))
        answer = first.json()
        assert reads == []
        assert answer.get('status') == 'clarification', answer
        assert option in answer['summary']
        assert answer['facts'] == [] and answer['sources'] == []
        chosen = ask(client, 'confirmed', choice, answer)
    assert reads == ['/api/experiment/detail/77']
    assert chosen['status'] in ('answer', 'sources_only')
    assert [(fact['recordId'], fact['value']) for fact in chosen['facts']] == [('C_2', 0)]
    assert [source['sourceId'] for source in chosen['sources']] == ['experiment:77']


@pytest.mark.parametrize('choice,continuation,will_read,old_quote', [
    ('那就只列直接关联的实验清单，给实验编号和来源。', 'clarification', True, False),
    ('那就只列直接关联的实验清单，给实验编号和来源。', 'new', True, False),
    ('我还不确定查哪个范围。', 'clarification', False, False),
    ('实验清单？我还没决定。', 'clarification', False, False),
    ('Use the experiment list with direct measurement links to the chosen part. Give experiment IDs and sources.',
     'clarification', True, False),
    ('Use the experiment list with direct measurement links to the chosen part. Give experiment IDs and sources.',
     'clarification', True, True),
    ('Use the list option: IDs and links of the experiments that directly measure the original part.',
     'clarification', True, False),
    ('Stop at the directly linked experiment list, with experiment IDs and links.',
     'clarification', True, False),
])
def test_choosing_a_supported_association_list_replaces_the_unavailable_scope(choice, continuation, will_read, old_quote):
    question = '先按元件 ID 84 的背景关联找到实验，再列出这些实验内的全部测量记录。'
    if choice.startswith('Stop at'):
        question = ('Use part 84 to select experiments that directly mention it, then show every record '
                    'inside the selected experiments, including unrelated records.')
    if choice.startswith('Use the list option'):
        question = ('I need every row of every experiment that directly measures part 84, including rows '
                    'for unrelated parts. Can you do that as one lookup?')
    if old_quote:
        question += ' Use the chosen part.'
    first = dict(action=dict(tool='clarification', missingSlot='relationship', reason='association_context_measurements'))
    confirmed = dict(continuation=continuation, action=dict(tool='part_experiments',
        target=dict(type='part', mode='id', id='84'), relationshipKinds=['direct-records']),
        presentation=dict(columns=['experimentId', 'source']),
        requirements=[dict(role='filter', path='action.relationshipKinds', quote='直接关联')] if will_read else [])
    if choice.startswith('Use the list option'):
        confirmed['requirements'] = [
            dict(role='target', path='action.target.id', quote='the experiments that directly measure the original part',
                 source='context'),
            dict(role='filter', path='action.relationshipKinds', quote='directly measure', source='current'),
        ]
    elif choice.startswith('Use'):
        confirmed['requirements'] = [
            dict(role='target', path='action.target.id', quote='the chosen part', source='context'),
            dict(role='filter', path='action.relationshipKinds', quote='direct measurement links', source='current'),
        ]
    elif choice.startswith('Stop at'):
        confirmed['requirements'] = [
            dict(role='target', path='action.target.id', quote='part 84', source='context'),
            dict(role='filter', path='action.relationshipKinds', quote='directly linked', source='current'),
        ]
    reads = []

    def upstream(request):
        if request.url.path.endswith('/experiments'):
            reads.append((request.url.path, request.url.params['relation']))
        return part_and_experiment(request)

    with scenario_client({question: first, choice: [confirmed, {'changes': []}]}, upstream) as client:
        client.get('/assistant/capabilities')
        waiting = ask(client, 'pending-scope', question)
        assert waiting['status'] == 'clarification' and not reads
        answer = ask(client, 'scope-selected', choice, waiting)
    if not will_read:
        assert reads == [] and answer['status'] == 'clarification'
        assert answer['sources'] == []
        return
    assert reads == [('/api/part/84/experiments', 'direct')]
    assert answer['status'] == 'answer'
    assert answer['display']['columns'] == ['experimentId', 'source']
    assert any(source['sourceId'] == 'experiment:85' for source in answer['sources'])


@pytest.mark.parametrize('role', ['range', 'presentation'])
def test_a_confirmed_experiment_list_binds_to_the_association_tool(role):
    prior = '元件 58 的直接关联实验，给编号和来源。'
    question = '我还要元件 84 的关联数据，按实验还是按每条测量整理我还没选，先问一下我需要哪种。'
    choice = '实验列表就好。'
    first = dict(action=dict(tool='part_experiments', target=dict(mode='id', type='part', id='58'),
                             relationshipKinds=['direct-records']))
    ask_grain = dict(action=dict(tool='clarification', missingSlot='relationship', reason='association_context_measurements'))
    selected = dict(continuation='clarification', action=dict(tool='part_experiments',
                    target=dict(mode='id', type='part', id='84'), relationshipKinds=['direct-records', 'context-records']),
                    presentation=dict(columns=['experimentId', 'source']),
                    requirements=[dict(role=role, path='action.resultKind', quote='实验列表', source='current')])
    reads = []

    def lookup(req):
        if req.url.path.endswith('/experiments'):
            reads.append((req.url.path, req.url.params['relation']))
        return part_and_experiment(req)

    with scenario_client({prior: first, question: ask_grain, choice: [selected, {'changes': []}]}, lookup) as client:
        client.get('/assistant/capabilities')
        previous = ask(client, 'other-part', prior)
        waiting = ask(client, 'grain', question, previous)
        assert waiting['status'] == 'clarification' and reads == [('/api/part/58/experiments', 'direct')]
        answer = ask(client, 'selected-grain', choice, waiting)
    assert reads == [('/api/part/58/experiments', 'direct'), ('/api/part/84/experiments', 'all')]
    assert answer['display']['columns'] == ['experimentId', 'source']
    assert {source['sourceId'] for source in answer['sources']} == {'part:84', 'experiment:85'}


@pytest.mark.parametrize('output,placement,expected_columns', [
    ('I only need their IDs and names in the table, then the source links.', 'afterTable', ['experimentId', 'name']),
    ('Give the experiment IDs, names and source links in the table.', 'default', ['experimentId', 'name', 'source']),
    ('Include the source links in the table. It is incorrect that I only need their IDs and names in the table, then the source links.',
     'default', ['experimentId', 'name', 'source']),
    ("Don't only show IDs and names in the table, then the source links.", 'default', ['experimentId', 'name', 'source']),
])
def test_current_part_direct_list_distinguishes_columns_and_sources(output, placement, expected_columns):
    question = 'The part on screen is the scope for this list. Which experiments measure it directly? ' + output
    proposed = dict(action=dict(tool='part_experiments', target=dict(mode='reference', reference='page', type='part'),
                                relationshipKinds=['direct-records']),
                    presentation=dict(format='table', columns=['experimentId', 'name', 'source']),
                    requirements=[dict(role='filter', path='action.relationshipKinds', quote='measure it directly', source='current'),
                                  dict(role='presentation', path='presentation.columns', quote=output, source='current')])
    reads = []

    def lookup(req):
        if req.url.path.endswith('/experiments'):
            reads.append(req.url.params['relation'])
        return part_and_experiment(req)

    with planned_client([proposed, {'changes': []}], lookup) as client:
        answer = send(client, question, pageObject={'type': 'part', 'id': '84'})
    assert reads == ['direct']
    assert answer['display']['columns'] == expected_columns
    assert answer['display']['sourcePlacement'] == placement
    assert {source['sourceId'] for source in answer['sources']} == {'part:84', 'experiment:85'}


def test_an_explicit_measurement_list_cannot_run_as_an_experiment_summary():
    question = 'List the direct measurements linked to part ID 84. Give their experiment IDs and sources.'
    wrong = dict(action=dict(tool='part_experiments', target=dict(type='part', mode='id', id='84'),
                            relationshipKinds=['direct-records']))

    def upstream(request):
        assert request.url.path == '/api/part/view'
        return httpx.Response(200, json={'items': []})

    with scenario_client({question: [wrong, {'changes': []}]}, upstream) as client:
        client.get('/assistant/capabilities')
        expect_plan_unverified(client, 'measurements-needed', question)


@pytest.mark.parametrize('first_tool, first_scope, misplaced', [
    ('part_experiments', ['context-records'], False),
    ('part_experiments', ['context-records'], True),
    ('measurements', ['context-records'], False),
    ('part_experiments', ['context-records', 'direct-records'], False),
    ('part_experiments', ['context-records'], None),
])
def test_part_list_keeps_exclusive_scope_and_puts_sources_after_table(first_tool, first_scope, misplaced):
    reads = []
    def upstream(req):
        reads.append(req.url)
        if req.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        if req.url.path == '/api/part/detail/9901':
            return httpx.Response(200, json={'ID': 9901, 'name': 'Fixture part'})
        if req.url.path == '/api/part/9901/experiments':
            # The summary API classifies an experiment with both paths as direct.
            relation = req.url.params['relation']
            associations = [(1, 'direct'), (2, 'context'), (3, 'direct')]
            rows = [dict(experimentId=i, name=f'E{i}', relation=kind, methodId=None, methodName=None,
                         methodState='unregistered', methodSourceState='null', missing=[],
                         evidence=dict(recordId='r', recordIndex=0, contextId=4 if kind == 'context' else None))
                    for i, kind in associations if relation in ('all', kind)]
            return httpx.Response(200, json=dict(partId=9901, generation='g', items=rows, total=len(rows),
                counts=dict(directExperiments=2, contextExperiments=1, allExperiments=3),
                partial=False, hasMore=False, nextCursor=None))
        raise AssertionError(f'Unexpected data read: {req.url}')

    question = '列出元件 9901 仅经背景关联的实验，给编号和名称，来源放表后'
    first = dict(action=dict(tool=first_tool, target=dict(type='part', mode='id', id='9901'),
                             relationshipKinds=first_scope),
                 presentation=dict(columns=['name'] if misplaced else ['experimentId', 'name'],
                                   sourcePlacement='default' if misplaced else 'afterTable'),
                 requirements=[dict(role='filter', path='action.relationshipKinds', quote='仅经背景关联'),
                               dict(role='presentation', path='presentation.columns', quote='给编号和名称'),
                               dict(role='presentation', path='presentation.sourcePlacement', quote='来源放表后')])
    changes = []
    if misplaced is None:
        # A provider using the original schema can omit the new preference.
        del first['presentation']['sourcePlacement']
        first['requirements'].pop()
        changes.append(dict(field='presentation.sourcePlacement', value='afterTable', quote='来源放表后'))
    if misplaced:
        changes.extend([dict(field='presentation.columns', value=['experimentId', 'name'], quote='给编号和名称'),
                        dict(field='presentation.sourcePlacement', value='afterTable', quote='来源放表后')])
    if first_tool != 'part_experiments':
        changes.append(dict(field='action.tool', value='part_experiments', quote='关联的实验'))
    if len(first_scope) > 1:
        changes.append(dict(field='action.relationshipKinds', value=['context-records'], quote='仅经背景关联'))
    attempts = []
    def replies():
        for proposal in (first, dict(changes=[dict(operation='set', **change) for change in changes])):
            attempts.append(proposal)
            yield proposal
    with planned_client(replies(), upstream) as client:
        answer = send(client, question)
    assert answer.get('status') == 'answer', answer
    assert [url.params['relation'] for url in reads if url.path.endswith('/experiments')] == ['context']
    assert [r['experimentId'] for r in answer['partExperiments']['experiments']] == ['2']
    assert answer['display']['columns'] == ['experimentId', 'name']
    assert answer['display']['sourcePlacement'] == 'afterTable'
    assert {s['sourceId'] for s in answer['sources']} == {'part:9901', 'experiment:2'}
    assert len(attempts) == 1 + bool(changes)


def test_first_failed_plan_can_retry_original_search_without_widening_or_duplicating_history(tmp_path):
    filters = []
    def upstream(req):
        if req.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert req.url.path == '/api/experiment/search'
        filters.append((req.url.params.get_list('host'), req.url.params['condition']))
        return httpx.Response(200, json=dict(items=[], total=0, hasMore=False, nextCursor=None, generation='g',
                                            conditionFieldChecks=[dict(field='Medium', state='present')]))

    first = dict(action=dict(tool='experiment_search', hosts=[dict(value='Host-A')]),
                 requirements=[dict(role='filter', path='action.hosts[0].value', quote='Host-A')])
    wrong = dict(changes=[dict(field='action.hosts[0]', operation='set', value=dict(value='Host-B'), quote='Host-A')])
    missing = dict(changes=[dict(field='action.conditions[0]', operation='append',
                                 value=dict(field='Medium', op='eq', value='LB'), quote='培养基为 LB')])
    with planned_client([first, wrong, missing], upstream, history_path=tmp_path/'history.db') as client:
        client.get('/assistant/capabilities')
        request = dict(scopeKey='fixture', requestId='one', message='查宿主为 Host-A、同一条记录培养基为 LB 的实验')
        failed = client.post('/assistant/query', json=request)
        assert failed.status_code == 500
        error = failed.json()
        assert error['requestId'] == 'one' and error['retryable'] and error['code'] == 'plan_unverified'
        assert not error.get('recoverRequest') and not filters
        listing = client.get('/assistant/conversations', params={'scopeKey':'fixture'}).json()
        assert listing['total'] == 0
        request.update(requestId='two', conversationId=error['conversationId'])
        retry = client.post('/assistant/query', json=request)
        assert retry.status_code == 200, retry.text
        assert retry.json()['status'] == 'empty'
        assert len(filters) == 1 and filters[0][0] == ['Host-A'] and 'Medium' in filters[0][1] and 'LB' in filters[0][1]
        listing = client.get('/assistant/conversations', params={'scopeKey':'fixture'}).json()
        assert listing['total'] == 1 and listing['items'][0]['turnCount'] == 1


def test_failed_layout_repair_retains_verified_search_filters():
    question = '查记录条件 Speed >= 10 的实验，来源放表后。'
    first = {'action':{'tool':'experiment_search','conditions':[
        {'field':'Speed','scope':'record','op':'gte','value':10}]},
        'requirements':[{'role':'filter','path':'action.conditions[0]','quote':'Speed >= 10'}]}
    wrong = {'changes':[{'operation':'set','field':'action.conditions[0]',
        'value':{'field':'Speed','scope':'record','op':'gt','value':99}, 'quote':'Speed >= 10'}]}
    calls = []
    def upstream(req):
        if req.url.path == '/api/part/view':
            return httpx.Response(200,json={'items':[]})
        assert req.url.path == '/api/experiment/search',req.url
        calls.append([json.loads(s)['value'] for s in req.url.params.get_list('condition')])
        return httpx.Response(200,json={'total':0,'generation':'g1','items':[],'hasMore':False,
            'nextCursor':None,'conditionFieldChecks':[{'field':'Speed','state':'present'}]})

    with planned_client([first,wrong],upstream) as client:
        client.get('/assistant/capabilities')
        reply=client.post('/assistant/query',json=dict(requestId='onlyDisplay', scopeKey='fixture', message=question))
        data=reply.json()
        assert reply.status_code==200 and calls==[[10]] and any(n['code']=='display_limited' for n in data['notices'])
