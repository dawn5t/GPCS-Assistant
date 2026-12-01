from QueryErrors import assert_plan_unverified, expect_plan_unverified
import json

import httpx
import pytest

from test_query_followups import ask, scenario_client


def search(fields):
    return {'action': {'tool': 'experiment_search',
                       'conditions': [{'field': field, 'op': 'eq', 'value': value} for field, value in fields]},
            'requirements': [{'role': 'filter', 'path': f'action.conditions[{index}].value', 'quote': value}
                             for index, (_, value) in enumerate(fields)]}


def catalog(calls):
    def lookup(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert request.url.path == '/api/experiment/search'
        fields = [json.loads(item)['field'] for item in request.url.params.get_list('condition')]
        calls.append(fields)
        return httpx.Response(200, json={'items': [], 'total': 0, 'hasMore': False, 'nextCursor': None,
                                        'generation': 'fixture',
                                        'conditionFieldChecks': [{'field': field, 'state': 'present'} for field in fields]})
    return lookup


@pytest.mark.parametrize('removed,valid', [([], False), (['Condition'], False), (['Medium'], True)])
def test_remove_only_the_named_filter(removed, valid):
    initial = '查培养基为 LB 且 Condition = Active 的实验'
    change = '去掉培养基，保留 Condition。'
    revise = {'continuation': 'revision', 'action': {'tool': 'experiment_search', 'removeConditions': removed},
              'requirements': [{'role': 'filter', 'quote': change, 'path': f'action.removeConditions[{i}]'}
                               for i, _ in enumerate(removed)]}
    calls = []
    with scenario_client({initial: search([('Medium', 'LB'), ('Condition', 'Active')]), change: revise}, catalog(calls)) as client:
        client.get('/assistant/capabilities')
        first = ask(client, 'initial', initial)
        assert first['status'] == 'empty', first['summary']
        if valid:
            assert ask(client, 'revise', change, first)['status'] == 'empty'
        else:
            expect_plan_unverified(client, 'revise', change, first)
        assert calls == ([['Medium', 'Condition'], ['Condition']] if valid else [['Medium', 'Condition']])


def test_value_evidence_must_point_to_the_real_filter_occurrence():
    message = '查培养基为 LB 的实验。表格示例：培养基为 LB。'
    proposal = search([('Medium', 'LB')])
    proposal['requirements'][0].update(source='current', start=message.rindex('LB'))
    calls = []
    with scenario_client({message: proposal}, catalog(calls)) as client:
        client.get('/assistant/capabilities')
        expect_plan_unverified(client, 'example', message)
    assert calls == []


@pytest.mark.parametrize('binding,expected', [
    ('叫', True), ('名为', True), ('不叫', False), ('叫我先抄成', False),
])
def test_quoted_condition_name_binds_the_exact_same_record_value(binding, expected):
    phrase = f'同一条记录的培养基{binding}“Broth-A(Lot1)”'
    message = f'我只想看宿主为 Host-X、{phrase}的实验。列实验号和来源。'
    condition = {'field': 'Medium', 'op': 'eq', 'value': 'Broth-A(Lot1)', 'scope': 'record', 'unit': None}
    proposal = {
        'action': {'tool': 'experiment_search', 'hosts': [{'value': 'Host-X', 'match': 'exact'}],
                   'conditions': [condition]},
        'presentation': {'columns': ['experimentId', 'source']},
        'requirements': [
            {'quote': '宿主为 Host-X', 'role': 'filter', 'path': 'action.hosts[0].value', 'source': 'current'},
            {'quote': phrase, 'role': 'filter', 'path': 'action.conditions[0].value', 'source': 'current', 'start': 4},
        ],
    }
    calls = []
    corrections = []
    recorded = catalog(calls)

    def propose(payload):
        if payload.get('validationErrors'):
            corrections.append(payload['validationErrors'])
            return {'changes': []}
        return proposal

    def upstream(request):
        if request.url.path == '/api/experiment/search':
            assert request.url.params.get_list('host') == ['Host-X']
            assert json.loads(request.url.params['condition']) == condition
        return recorded(request)

    with scenario_client({message: propose}, upstream) as client:
        client.get('/assistant/capabilities')
        if expected:
            answer = ask(client, 'named-condition', message)
            assert answer['status'] == 'empty'
            assert answer['display']['columns'] == ['experimentId', 'source']
        else:
            expect_plan_unverified(client, 'named-condition', message)
    assert calls == ([['Medium']] if expected else [])
    if expected:
        assert corrections == []


@pytest.mark.parametrize('placeholder,keep_batch', [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize('future_value', [
    'tell', 'send', 'quoted-value', 'collapsed-value', 'collapsed-next-sentence', 'asserted-equality', 'collapsed-entry',
    'cannot-supply', 'quoted-cannot-supply', 'referenced-entry', 'collapsed-entry-source', 'quoted-entry-source',
])
def test_deferred_value_does_not_submit_an_empty_model_placeholder(placeholder, keep_batch, future_value):
    first = ('Show experiment IDs and links for exact host Host-X, '
             + ('Batch >= 4, ' if keep_batch else '')
             + 'restricted to one Medium value in its records. I still need to tell you the value.')
    reply = 'Use Broth-A for Medium.'
    if future_value != 'tell':
        first = ('Please find experiments in the exact host Host-X. '
                 + ('Keep Batch >= 4. ' if keep_batch else '')
                 + 'I need a record-level equality filter on Medium and will send the value in my next message. '
                 + 'Show the IDs and links.')
        reply = 'The value on my sheet is Broth-A.'
    if future_value == 'collapsed-next-sentence':
        reply += ' Also show the experiment names.'
    elif future_value == 'quoted-value':
        reply = 'The value on my sheet is “Broth A. Variant B”.'
    elif future_value in ('asserted-equality', 'collapsed-entry', 'cannot-supply', 'quoted-cannot-supply'):
        first = ('Show experiment IDs and links for exact host Host-X. '
                 + ('Keep Batch >= 4. ' if keep_batch else '')
                 + 'Each matching record must have Medium equal to the value I will provide. I have not supplied it yet.')
        reply = 'Broth-A(Lot1) is the entry on the sheet.'
        if future_value == 'cannot-supply':
            reply = 'I cannot supply it yet.'
        elif future_value == 'quoted-cannot-supply':
            reply = '"I cannot supply it yet."'
    elif future_value in ('referenced-entry', 'collapsed-entry-source', 'quoted-entry-source'):
        first = ('For exact host Host-X, show experiment IDs and sources. '
                 + ('Keep Batch >= 4. ' if keep_batch else '')
                 + "A record must have Medium equal to an entry on a second sheet. I'll supply that entry next.")
        reply = 'Use the literal entry Broth-A from the sheet.'
        if future_value == 'quoted-entry-source':
            reply = 'Use the literal entry “Broth-A from the sheet”.'
    conditions = [{'field': 'Medium', 'op': 'eq', 'value': ''}] if placeholder else []
    evidence = [{'role': 'filter', 'path': 'action.hosts[0].value', 'quote': 'Host-X'}]
    if placeholder:
        evidence.append({'role': 'filter', 'path': 'action.conditions[0].field', 'quote': 'Medium'})
    if keep_batch:
        evidence.append({'role': 'filter', 'path': f'action.conditions[{len(conditions)}].value', 'quote': 'Batch >= 4'})
        conditions.append({'field': 'Batch', 'op': 'gte', 'value': 4})
    partial = {
        'action': {'tool': 'experiment_search', 'hosts': [{'value': 'Host-X'}], 'conditions': conditions},
        'presentation': {'columns': ['experimentId', 'source']},
        'requirements': evidence,
        'unresolvedRequirements': ['Medium value not provided'],
    }
    model_value = {'collapsed-value': reply.rstrip('.'),
                   'collapsed-next-sentence': 'Broth-A. Also show the experiment names',
                   'collapsed-entry': reply.rstrip('.'),
                   'collapsed-entry-source': 'Broth-A from the sheet',
                   'quoted-entry-source': 'Broth-A from the sheet',
                   'cannot-supply': reply,
                   'quoted-cannot-supply': 'I cannot supply it yet.',
                   'quoted-value': 'Broth A. Variant B', 'asserted-equality': 'Broth-A(Lot1)'}.get(future_value, 'Broth-A')
    supplied = search([('Medium', model_value)])
    supplied['continuation'] = 'clarification'
    calls = []
    with scenario_client({first: [partial, {'changes': []}], reply: supplied}, catalog(calls)) as client:
        client.get('/assistant/capabilities')
        pending = ask(client, 'defer', first)
        assert pending['status'] == 'clarification'
        assert pending['sources'] == [] and calls == []
        answer = ask(client, 'supply', reply, pending)
    if future_value.startswith('collapsed-') or future_value == 'cannot-supply':
        assert answer['status'] == 'clarification' and not calls
        return
    assert answer['status'] == 'empty'
    assert answer['appliedQuery']['hosts'] == [{'value': 'Host-X', 'match': 'exact'}]
    assert answer['appliedQuery']['conditions'][-1] == {
        'field': 'Medium', 'op': 'eq', 'value': model_value, 'scope': 'record', 'unit': None,
    }
    assert answer['display']['columns'] == ['experimentId', 'source']
    assert calls == [['Batch', 'Medium'] if keep_batch else ['Medium']]


@pytest.mark.parametrize('binding', ['quoted-value', 'guessed-value', 'omitted-filter'])
@pytest.mark.parametrize('timing', ['', ' later', ' in the next message'])
def test_deferred_equality_is_never_used_as_an_unquoted_literal(binding, timing):
    value = 'the value I will provide' + timing
    operand = f'"{value}"' if binding == 'quoted-value' else value
    question = f'Return experiments with exact host Host-X where Medium equals {operand}.'
    proposal = search([] if binding == 'omitted-filter' else [('Medium', value)])
    proposal['action']['hosts'] = [{'value': 'Host-X'}]
    proposal['requirements'].append({'role': 'filter', 'path': 'action.hosts[0].value', 'quote': 'Host-X'})
    calls = []
    with scenario_client({question: [proposal, {'changes': []}]}, catalog(calls)) as client:
        client.get('/assistant/capabilities')
        if binding == 'quoted-value':
            answer = ask(client, 'literal-filter', question)
            assert answer['appliedQuery']['conditions'][0]['value'] == value
        else:
            expect_plan_unverified(client, 'missing-filter', question)
    assert calls == ([['Medium']] if binding == 'quoted-value' else [])


@pytest.mark.parametrize('reply,choice,expected', [
    ('Choose Alpha for this pass. Keep the same host and return the requested columns.', 'Alpha', 'Alpha'),
    ('Choose Beta(Lot1) for this pass. Keep the same host and return the requested columns.', 'Beta(Lot1)', 'Beta(Lot1)'),
    ('Choose Beta(Lot1) for this pass.', 'Beta', None),
    ('Choose Alpha for this pass, then change the host to Host-Y.', 'Alpha', None),
])
def test_either_in_one_condition_waits_for_one_verified_literal(reply, choice, expected):
    first = ('In the exact host Host-X, return a single experiment list for records where Medium equals '
             'either Alpha or Beta(Lot1). Include an ID and a source per hit.')
    initial = search([('Medium', 'Alpha'), ('Medium', 'Beta(Lot1)')])
    initial['action'].update(combination='or', hosts=[{'value': 'Host-X', 'match': 'exact'}])
    initial['requirements'].append({'role': 'filter', 'path': 'action.hosts[0].value', 'quote': 'Host-X'})
    initial['presentation'] = {'columns': ['experimentId', 'source']}
    selected = search([('Medium', choice)])
    selected['continuation'] = 'clarification'
    calls = []

    def lookup(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert request.url.path == '/api/experiment/search'
        calls.append((request.url.params.get_list('host'),
                      [json.loads(item) for item in request.url.params.get_list('condition')]))
        return httpx.Response(200, json={'items': [], 'total': 0, 'hasMore': False, 'nextCursor': None,
                                        'generation': 'fixture', 'conditionFieldChecks': [{'field': 'Medium', 'state': 'present'}]})

    with scenario_client({first: [initial, {'changes': []}], reply: selected}, lookup) as client:
        client.get('/assistant/capabilities')
        pending = ask(client, 'either-choice', first)
        assert pending['status'] == 'unsupported' and r'Beta\(Lot1\)' in pending['summary'] and not calls
        result = ask(client, 'select-choice', reply, pending)
    if expected is None:
        assert result['status'] == 'unsupported' and not calls
        return
    assert result['status'] == 'empty'
    assert result['display']['columns'] == ['experimentId', 'source']
    assert calls == [(['Host-X'], [{'field': 'Medium', 'op': 'eq', 'value': expected, 'scope': 'record', 'unit': None}])]


@pytest.mark.parametrize('extra_constraint', [None, 'bookmarked', 'batch', 'non-record', 'negated-record', 'effective-equality'])
@pytest.mark.parametrize('evidence_field', ['field', 'scope'])
def test_describing_a_record_level_filter_keeps_the_host_while_waiting_for_the_value(extra_constraint, evidence_field):
    first = ('The exact host is Catalog Host For Fixture. '
             'I want the experiment IDs with sources after a record-level Medium filter. '
             'I will give you the Medium value next.')
    if extra_constraint == 'bookmarked':
        first += ' Only show my bookmarked experiments.'
    elif extra_constraint == 'batch':
        first += ' I will also supply Batch later.'
    elif extra_constraint == 'non-record':
        first = first.replace('after a record-level Medium filter', 'after an experiment-level Medium filter, not a record-level Medium filter')
    elif extra_constraint == 'negated-record':
        first = first.replace('after a record-level Medium filter', 'after not a record-level Medium filter')
    elif extra_constraint == 'effective-equality':
        first = first.replace('after a record-level Medium filter', 'after an effective equality filter on Medium')
    reply = 'Use Broth-A for Medium.'
    partial = {
        'action': {'tool': 'experiment_search', 'hosts': [{'value': 'Catalog Host For Fixture'}]},
        'presentation': {'columns': ['experimentId', 'source'], 'sourcePlacement': 'afterTable'},
        'requirements': [
            {'role': 'filter', 'path': 'action.hosts[0].value', 'quote': 'Catalog Host For Fixture'},
            {'role': 'filter', 'path': f'action.conditions[0].{evidence_field}',
             'quote': 'effective equality filter on Medium' if extra_constraint == 'effective-equality'
             else 'record-level Medium filter'},
        ],
        'unresolvedRequirements': ['Medium value not provided'],
    }
    if extra_constraint == 'bookmarked':
        partial['unresolvedRequirements'][0] += '; Only show my bookmarked experiments'
    selected = search([('Medium', 'Broth-A')])
    selected['continuation'] = 'clarification'
    calls = []
    with scenario_client({first: [partial, {'changes': []}], reply: selected}, catalog(calls)) as client:
        client.get('/assistant/capabilities')
        if extra_constraint:
            blocked = client.post('/assistant/query', json={
                'scopeKey': 'fixture', 'requestId': 'defer', 'message': first,
            })
            assert_plan_unverified(blocked, 'defer')
            expect_plan_unverified(client, 'supply', reply, blocked.json())
            assert not calls
            return
        waiting = ask(client, 'defer', first)
        assert waiting['status'] == 'clarification' and not calls
        result = ask(client, 'supply', reply, waiting)
    assert result['status'] == 'empty' and calls == [['Medium']]
    assert result['appliedQuery']['hosts'] == [{'value': 'Catalog Host For Fixture', 'match': 'exact'}]
    assert result['appliedQuery']['conditions'] == [
        {'field': 'Medium', 'op': 'eq', 'scope': 'record', 'value': 'Broth-A', 'unit': None},
    ]
    assert result['display']['columns'] == ['experimentId', 'source']
    assert result['display']['sourcePlacement'] == 'afterTable'


@pytest.mark.parametrize('ending', [
    'Include a Medium restriction. Also filter on Temperature. I still need to tell you both values.',
    'Include a Medium restriction. I will provide the Temperature and Medium values later.',
    'Filter on Temperature and Medium. I still need to tell you both values.',
    'Filter on Temperature and Medium. I will provide the values later.',
    'Filter on Temperature and Medium. I will send the values in my next message.',
])
def test_an_empty_placeholder_cannot_hide_another_deferred_field(ending):
    question = 'Show experiments for exact host Host-X. ' + ending
    partial = {
        'action': {'tool': 'experiment_search', 'hosts': [{'value': 'Host-X'}],
                   'conditions': [{'field': 'Medium', 'op': 'eq', 'value': ''}]},
        'requirements': [{'role': 'filter', 'path': 'action.hosts[0].value', 'quote': 'Host-X'}],
        'unresolvedRequirements': ['Medium value not provided'],
    }
    calls = []
    with scenario_client({question: [partial, {'changes': []}]}, catalog(calls)) as client:
        client.get('/assistant/capabilities')
        expect_plan_unverified(client, 'defer-two', question)
    assert calls == []


@pytest.mark.parametrize('wording,replace_with,retained', [
    ('Beta', 'Beta', '其他照旧'),
    ('Beta-X', 'Beta-X', '其他照刚才'),
    ('“Beta, supplemented”', 'Beta, supplemented', '其他照旧'),
])
def test_medium_revisions_accept_a_sentence_particle_and_keep_the_confirmed_host(wording, replace_with, retained):
    initial = '查宿主标签精确为 Host-A、培养基为 Alpha 的实验，给实验编号和来源。'
    change = f'培养基换成 {wording} 吧，{retained}。'
    next_change = ('那就用 Gamma，依旧只换培养基。' if retained == '其他照刚才'
                   else '培养基改成 Gamma 吧，其他照旧。')
    initial_plan = search([('Medium', 'Alpha')])
    initial_plan['action']['hosts'] = [{'value': 'Host-A'}]
    initial_plan['requirements'].append({'role': 'filter', 'path': 'action.hosts[0].value', 'quote': 'Host-A'})
    initial_plan['presentation'] = {'format': 'table', 'columns': ['experimentId', 'source']}
    updates = {change: replace_with, next_change: 'Gamma'}
    proposals = {initial: initial_plan}
    for message, value in updates.items():
        revised = search([('Medium', value)])
        revised['continuation'] = 'revision'
        revised['action']['resultRange'] = 'all'
        revised['presentation'] = {'columns': ['name']}
        revised['requirements'].extend([
            {'role': 'range', 'path': 'action.resultRange', 'quote': message},
            {'role': 'presentation', 'path': 'presentation.columns', 'quote': message},
        ])
        proposals[message] = [revised, {'changes': [
            {'operation': 'set', 'field': 'action.conditions[0].value', 'value': value, 'quote': value},
            {'operation': 'set', 'field': 'action.hosts', 'value': [{'value': 'Host-A'}], 'quote': value},
        ]}]
    calls = []

    def lookup(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert request.url.path == '/api/experiment/search'
        conditions = [json.loads(item) for item in request.url.params.get_list('condition')]
        calls.append((request.url.params.get_list('host'), [(item['field'], item['value']) for item in conditions]))
        return httpx.Response(200, json={'items': [{'experimentId': 77, 'name': 'Synthetic experiment',
                                          'methodId': None, 'contextIds': [], 'recordIds': [], 'conditions': []}],
                                        'total': 1, 'hasMore': False, 'nextCursor': None, 'generation': 'fixture'})

    with scenario_client(proposals, lookup) as client:
        client.get('/assistant/capabilities')
        first = ask(client, 'initial-filter', initial)
        second = ask(client, 'change-medium', change, first)
        third = ask(client, 'change-medium-again', next_change, second)
    assert calls == [(['Host-A'], [('Medium', value)]) for value in ('Alpha', replace_with, 'Gamma')]
    for answer in (second, third):
        assert answer['display']['columns'] == ['experimentId', 'source']
        assert [source['sourceId'] for source in answer['sources']] == ['experiment:77']


@pytest.mark.parametrize('suffix', ['去掉宿主', '这次只按实验级条件查', '或者换成 Gamma'])
@pytest.mark.parametrize('includes_suffix', [False, True])
def test_single_value_revision_does_not_skip_another_clause(suffix, includes_suffix):
    initial = '查宿主标签精确为 Host-A、培养基为 Alpha 的实验。'
    change = f'培养基换成 Beta 吧，{suffix}。'
    initial_plan = search([('Medium', 'Alpha')])
    initial_plan['action']['hosts'] = [{'value': 'Host-A'}]
    initial_plan['requirements'].append({'role': 'filter', 'path': 'action.hosts[0].value', 'quote': 'Host-A'})
    value = f'Beta 吧，{suffix}' if includes_suffix else 'Beta'
    revised = search([('Medium', value)])
    revised['continuation'] = 'revision'
    model_calls = []

    def propose(payload):
        model_calls.append(payload.get('repair', False))
        if not payload.get('repair'):
            return revised
        return {'changes': [{'operation': 'set', 'field': 'action.hosts', 'value': [{'value': 'Host-A'}], 'quote': 'Beta'}]}

    calls = []
    with scenario_client({initial: initial_plan, change: propose}, catalog(calls)) as client:
        client.get('/assistant/capabilities')
        first = ask(client, 'initial', initial)
        expect_plan_unverified(client, 'revise', change, first)
    assert model_calls == [False, True]
    assert calls == [['Medium']]


@pytest.mark.parametrize('edit', ['named', 'host-change', 'referenced', 'referenced-with-host-evidence', 'referenced-now',
                                  'value-and-columns', 'spoken-column'])
def test_repeated_confirmed_host_does_not_need_new_literal_evidence_for_a_value_change(edit):
    initial = '查宿主标签精确为 Host-A、培养基为 Alpha 的实验，给实验编号和来源。'
    request_different_host = edit == 'host-change'
    host_quote = '只查宿主' if request_different_host else '保留宿主'
    change = ('培养基改为 Beta，只查宿主为 Host-B 的实验。' if request_different_host
              else '只把培养基替换为 Beta，保留宿主及原列。')
    middle = 'Beta'
    columns_quote = host_quote if request_different_host else '及原列'
    if edit == 'value-and-columns':
        columns_quote = '其他条件及列都保留'
        change = f'培养基值换成 Beta，{columns_quote}。'
        host_quote = None
    if edit.startswith('referenced'):
        columns_quote = 'leave the host and columns as they are'
        change = f'Use Beta instead for that field. Please {columns_quote}.'
        host_quote = columns_quote if edit == 'referenced-with-host-evidence' else None
    change_again = '刚才那次为空。培养基再改为 Gamma，宿主仍不动。'
    if edit == 'referenced-now':
        change_again = 'Try Gamma for the same field now, keeping the rest of that search.'
    elif edit == 'value-and-columns':
        change_again = '同一个条件再改成 Gamma，还是要实验编号和出处。'
    elif edit == 'spoken-column':
        middle = 'Beta(Lot1)'
        change = f'刚才的培养基栏改成 {middle}，别动原来的宿主与列。'
        host_quote = '别动原来的宿主'
        columns_quote = '别动原来的...列'
        change_again = '最后请把那个值订正为 Gamma，其他保持。'
    proposals = {}
    model_calls = []
    reads = []

    def first_plan(value, *, revision=False, host_quote='Host-A', columns_quote='给实验编号和来源'):
        plan = search([('Medium', value)])
        plan['action']['hosts'] = [{'value': 'Host-A', 'match': 'exact'}]
        plan['presentation'] = {'columns': ['experimentId', 'source']}
        if host_quote:
            plan['requirements'].append(
                {'role': 'filter', 'path': 'action.hosts[0].value', 'source': 'current', 'quote': host_quote})
        if columns_quote:
            plan['requirements'].append(
                {'role': 'presentation', 'path': 'presentation.columns', 'source': 'current', 'quote': columns_quote})
        if revision:
            plan.update(continuation='revision', basis='last')
        return plan

    def propose(payload):
        wording = payload['message']
        model_calls.append((wording, payload.get('repair', False)))
        return {'changes': []} if payload.get('repair') else proposals[wording]

    def lookup(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert request.url.path == '/api/experiment/search'
        conditions = [json.loads(item) for item in request.url.params.get_list('condition')]
        reads.append((request.url.params.get_list('host'), [(item['field'], item['value']) for item in conditions]))
        return httpx.Response(200, json={
            'items': [], 'total': 0, 'hasMore': False, 'nextCursor': None, 'generation': 'fixture',
            'conditionFieldChecks': [{'field': 'Medium', 'state': 'present'}],
        })

    proposals[initial] = first_plan('Alpha')
    proposals[change] = first_plan(middle, revision=True, host_quote=host_quote, columns_quote=columns_quote)
    if edit.startswith('referenced'):
        proposals[change]['requirements'][0]['quote'] = 'Use Beta instead for that field'
    evidence = None if edit in ('referenced-now', 'value-and-columns', 'spoken-column') else '宿主仍不动'
    final_columns = '还是要实验编号和出处' if edit == 'value-and-columns' else evidence
    proposals[change_again] = first_plan('Gamma', revision=True, host_quote=evidence, columns_quote=final_columns)
    with scenario_client({wording: propose for wording in proposals}, lookup) as client:
        client.get('/assistant/capabilities')
        first = ask(client, 'confirm-original', initial)
        if request_different_host:
            expect_plan_unverified(client, 'replace-value', change, first)
            assert reads == [(['Host-A'], [('Medium', 'Alpha')])]
            return
        second = ask(client, 'replace-value', change, first)
        third = ask(client, 'replace-value-again', change_again, second)
    assert model_calls == [(wording, False) for wording in proposals]
    assert reads == [(['Host-A'], [('Medium', value)]) for value in ('Alpha', middle, 'Gamma')]
    assert [answer['display']['columns'] for answer in (first, second, third)] == [['experimentId', 'source']] * 3


@pytest.mark.parametrize('corrected,unit', [(False, None), (True, None), (True, 'mL')])
def test_confirmed_filter_revision_does_not_repeat_the_old_value_if_the_model_echoes_it(corrected, unit):
    first = '查记录的培养基等于 Alpha 的实验，给实验编号和来源。'
    reply = '同一个条件再改成 Gamma，还是要实验编号和出处。'
    initial = search([('Medium', 'Alpha')])
    initial['presentation'] = {'columns': ['experimentId', 'source']}
    echo = search([('Medium', 'Alpha')])
    echo.update(continuation='revision', basis='last')
    repair = {'changes': []}
    if corrected:
        repair['changes'].append({
            'operation': 'append', 'field': 'action.conditions[0]', 'quote': 'Gamma',
            'value': {'field': 'Medium', 'op': 'eq', 'scope': 'record', 'value': 'Gamma', 'unit': unit},
        })
    values = []

    def lookup(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert request.url.path == '/api/experiment/search'
        values.append(json.loads(request.url.params['condition'])['value'])
        return httpx.Response(200, json={'items': [], 'total': 0, 'hasMore': False, 'nextCursor': None,
                                        'generation': 'fixture',
                                        'conditionFieldChecks': [{'field': 'Medium', 'state': 'present'}]})

    with scenario_client({first: initial, reply: [echo, repair]}, lookup) as client:
        client.get('/assistant/capabilities')
        prior = ask(client, 'initial-value', first)
        assert prior['status'] == 'empty'
        if corrected and unit is None:
            answer = ask(client, 'corrected-value', reply, prior)
            assert answer['display']['columns'] == ['experimentId', 'source']
        else:
            expect_plan_unverified(client, 'stale-value', reply, prior)
    assert values == (['Alpha', 'Gamma'] if corrected and unit is None else ['Alpha'])


@pytest.mark.parametrize('field,valid', [('培养基', True), ('Condition', False)])
def test_value_before_a_named_field_still_requires_matching_the_field(field, valid):
    initial = '查 Condition = Active 且培养基为 Alpha 的实验。'
    change = f'那就用 Gamma，依旧只换{field}。'
    revised = search([('Medium', 'Gamma')])
    revised['continuation'] = 'revision'
    calls = []
    with scenario_client({initial: search([('Condition', 'Active'), ('Medium', 'Alpha')]),
                          change: [revised, {'changes': []}]}, catalog(calls)) as client:
        client.get('/assistant/capabilities')
        first = ask(client, 'initial', initial)
        if valid:
            answer = ask(client, 'revise', change, first)
            assert [(item['field'], item['value']) for item in answer['appliedQuery']['conditions']] == [
                ('Condition', 'Active'), ('Medium', 'Gamma'),
            ]
        else:
            expect_plan_unverified(client, 'revise', change, first)
    assert calls == [['Condition', 'Medium']] * (2 if valid else 1)


def test_value_before_a_named_field_cannot_include_a_second_value():
    initial = '查 Condition = Active 且培养基为 Alpha 的实验。'
    change = '那就用 Gamma，或者改成 Delta，依旧只换培养基。'
    revised = search([('Medium', 'Gamma，或者改成 Delta')])
    revised['continuation'] = 'revision'
    calls = []
    with scenario_client({initial: search([('Condition', 'Active'), ('Medium', 'Alpha')]),
                          change: [revised, {'changes': []}]}, catalog(calls)) as client:
        client.get('/assistant/capabilities')
        first = ask(client, 'initial', initial)
        expect_plan_unverified(client, 'revise', change, first)
    assert calls == [['Condition', 'Medium']]


@pytest.mark.parametrize('field,value,valid', [
    ('action.conditions[0].value', 'Gamma', True),
    ('action.conditions[0].value', 'Delta', False),
    ('action.hosts[0].value', 'Gamma', False),
])
@pytest.mark.parametrize('change', [
    '那就用 Gamma，依旧只换培养基。',
    '只把培养基替换为 Gamma，保留宿主及原列。',
    '刚才那次为空。培养基再改为 Gamma，宿主仍不动。',
])
def test_named_filter_repair_can_move_a_value_from_host_to_its_actual_slot(field, value, valid, change):
    initial = '查宿主标签精确为 Host-A、培养基为 Beta 的实验，给实验编号和来源。'
    initial_plan = search([('Medium', 'Beta')])
    initial_plan['action']['hosts'] = [{'value': 'Host-A'}]
    initial_plan['requirements'].append({'role': 'filter', 'path': 'action.hosts[0].value', 'quote': 'Host-A'})
    initial_plan['presentation'] = {'format': 'table', 'columns': ['experimentId', 'source']}
    misplaced = search([('Medium', 'Beta')])
    misplaced['continuation'] = 'revision'
    misplaced['action']['hosts'] = [{'value': 'Gamma', 'match': 'exact'}]
    misplaced['action']['resultRange'] = 'all'
    misplaced['presentation'] = {'columns': ['name']}
    misplaced['requirements'] = [
        {'role': 'filter', 'path': 'action.hosts[0].value', 'quote': 'Gamma'},
        {'role': 'presentation', 'path': 'presentation.columns', 'quote': change},
        {'role': 'range', 'path': 'action.resultRange', 'quote': change},
    ]
    model_calls = []

    def propose(payload):
        model_calls.append(payload)
        if not payload.get('repair'):
            return misplaced
        return {'changes': [{'operation': 'set', 'field': field, 'value': value, 'quote': change}]}

    calls = []
    with scenario_client({initial: initial_plan, change: propose}, catalog(calls)) as client:
        client.get('/assistant/capabilities')
        first = ask(client, 'initial', initial)
        if valid:
            answer = ask(client, 'revise', change, first)
            assert answer['appliedQuery']['hosts'] == [{'value': 'Host-A', 'match': 'exact'}]
            assert answer['appliedQuery']['conditions'] == [
                {'field': 'Medium', 'value': 'Gamma', 'op': 'eq', 'scope': 'record', 'unit': None},
            ]
            assert answer['display']['columns'] == ['experimentId', 'source']
        else:
            expect_plan_unverified(client, 'revise', change, first)
    assert len(model_calls) == 2
    assert model_calls[1]['allowed'] == ['action.conditions[0].value']
    assert model_calls[1]['previousPlan']['action']['resultRange'] == 'batch'
    assert model_calls[1]['previousPlan']['presentation']['columns'] == ['experimentId', 'source']
    assert calls == [['Medium']] * (2 if valid else 1)


def test_bare_value_cannot_choose_between_two_unfilled_fields():
    initial = '我要按培养基和温度筛实验，值稍后给。'
    reply = '就 LB。'
    proposal = search([('Medium', 'LB')])
    proposal['continuation'] = 'clarification'
    complete = '培养基为 LB，记录温度等于 37 °C。'
    both = search([('Medium', 'LB'), ('Temperature', 37)])
    both['continuation'] = 'clarification'
    both['action']['conditions'][1]['unit'] = 'C'
    both['requirements'][1]['quote'] = '37 °C'
    calls = []
    with scenario_client({initial: {'action': {'tool': 'clarification', 'missingSlot': 'condition',
                                              'reason': '筛选条件的值是什么？'}}, reply: proposal,
                          complete:both}, catalog(calls)) as client:
        client.get('/assistant/capabilities')
        pending = ask(client, 'initial', initial)
        assert pending['status'] == 'clarification'
        clarify = ask(client, 'answer', reply, pending)
        assert clarify['status'] == 'clarification' and calls == []
        done = ask(client, 'both-fields', complete, clarify)
        assert done['status'] == 'empty'
    assert calls == [['Medium','Temperature']]
