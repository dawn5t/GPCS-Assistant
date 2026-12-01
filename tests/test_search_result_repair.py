import json

import httpx
import pytest

from QueryErrors import assert_plan_unverified, expect_plan_unverified
from test_query_followups import scenario_client
from test_query_planning import planned_client, send


@pytest.mark.parametrize('role', [
    'experiment-list', 'experiment-list-short', 'experiment-list-independent-heading', 'one-record-per-row',
    'heading', 'unquoted-heading', 'heading-tail', 'written-heading-tail', 'example', 'negated',
])
def test_only_verified_experiment_rows_can_repair_the_result_grain(role):
    condition_quote = 'Condition 是 Lot-X/Glu 0.2%_16h'
    replicate_quote = 'BiologicalReplicate 恰为 1'
    requested_columns = '实验编号、命中的原记录号及出处'
    actual_lookup = role.startswith('experiment-list')
    host_quote = '宿主全名等于 DemoHost'
    selection = f'只要{host_quote}的{requested_columns}'
    display = {
        'experiment-list': selection,
        'experiment-list-short': '只要' + requested_columns,
        'experiment-list-independent-heading': selection + '，把方法名作为表头',
        'one-record-per-row': '每条命中的记录一行，显示' + requested_columns,
        'heading': '表头写作「' + requested_columns + '」',
        'unquoted-heading': '表头写成显示' + requested_columns,
        'heading-tail': '将显示' + requested_columns + '作为表头',
        'written-heading-tail': '把列出' + requested_columns + '写在表头',
        'example': '格式示例：给出' + requested_columns,
        'negated': '不要列出' + requested_columns,
    }[role]
    question = f'记录得同时满足两个判据才算：{condition_quote}，{replicate_quote}。'
    if role not in ('experiment-list', 'experiment-list-independent-heading'):
        question += host_quote + '。'
    question += display + '。'
    conditions = [
        {'field': 'Condition', 'op': 'eq', 'value': 'Lot-X/Glu 0.2%_16h', 'scope': 'record'},
        {'field': 'BiologicalReplicate', 'op': 'eq', 'value': 1, 'scope': 'record'},
    ]
    first = {
        'action': {'tool': 'experiment_search', 'hosts': [{'value': 'DemoHost', 'match': 'exact'}],
                   'conditions': conditions, 'combination': 'and', 'sameRecord': True,
                   'resultKind': 'records', 'resultRange': 'batch'},
        'presentation': {'columns': ['experimentId', 'recordId', 'source'], 'sourcePlacement': 'afterTable'},
        'requirements': [
            {'role': role, 'path': path, 'quote': quote, 'source': 'current', 'start': question.index(quote)}
            for role, path, quote in [
                ('filter', 'action.hosts[0].value', host_quote),
                ('filter', 'action.conditions[0].value', condition_quote),
                ('filter', 'action.conditions[1].value', replicate_quote),
                ('presentation', 'presentation.columns', requested_columns),
            ]
        ],
    }
    searches = []
    repair_fields = []

    def model(payload):
        if not payload.get('repair'):
            return first
        assert not searches
        repair_fields.append(payload['allowed'])
        return {'changes': [{'operation': 'set', 'field': 'action.resultKind', 'value': 'experiments',
                             'quote': display + '。'}]}

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert request.method == 'GET' and request.url.path == '/api/experiment/search'
        searches.append((request.url.params.get_list('host'),
                         [json.loads(value) for value in request.url.params.get_list('condition')]))
        return httpx.Response(200, json={
            'items': [{'experimentId': 77, 'name': 'Fixture experiment', 'methodId': None,
                       'contextIds': [], 'recordIds': ['R-11', 'R-12'], 'conditions': []}],
            'total': 1, 'nextCursor': None, 'hasMore': False, 'generation': 'fixture',
        })

    with scenario_client({question: model}, upstream) as client:
        client.get('/assistant/capabilities')
        response = client.post('/assistant/query', json={
            'requestId': 'rs03-grain', 'scopeKey': 'fixture', 'locale': 'zh', 'message': question,
        })
    if not actual_lookup:
        assert_plan_unverified(response, 'rs03-grain')
        assert len(repair_fields) == 1 and 'action.resultKind' not in repair_fields[0]
        assert searches == []
        return

    assert repair_fields == [['action.resultKind']]
    assert response.status_code == 200, response.text
    answer = response.json()
    assert answer['status'] == 'answer'
    assert searches == [(['DemoHost'], [dict(condition, unit=None) for condition in conditions])]
    assert answer['appliedQuery']['hosts'] == [{'value': 'DemoHost', 'match': 'exact'}]
    assert answer['appliedQuery']['combination'] == 'and'
    assert answer['appliedQuery']['sameRecord'] is True
    assert answer['appliedQuery']['resultKind'] == 'experiments'
    assert answer['display']['columns'] == ['experimentId', 'matchingRecords', 'source']
    assert answer['display']['sourcePlacement'] == 'afterTable'
    assert [(item['experimentId'], item['recordIds']) for item in answer['experimentSearch']['items']] == [
        ('77', ['R-11', 'R-12']),
    ]
    assert [item['sourceId'] for item in answer['sources']] == ['experiment:77']


@pytest.mark.parametrize('comparison,operator,value,result_kind', [
    pytest.param('至少为', 'gte', 5, 'records', id='repair-result-grain'),
    pytest.param('为', 'eq', 1, 'experiments', id='plain-equality-control'),
    pytest.param('恰为', 'eq', 1, 'experiments', id='exact-equality-wording'),
])
def test_experiment_ids_and_matching_record_ids_keep_both_record_filters(comparison, operator, value, result_kind):
    condition_quote = f'BiologicalReplicate {comparison} {value}'
    question = ('找同一条记录上满足两个筛选项的实验。Condition 精确取 ZX-Run_08x，'
                f'{condition_quote}；宿主限定为 Host-X。给实验编号、匹配的记录号和出处。'
                '格式示例：BiologicalReplicate 等于 9。')
    reads = []

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert request.url.path == '/api/experiment/search'
        reads.append((request.url.params.get_list('host'), [json.loads(value) for value in request.url.params.get_list('condition')]))
        return httpx.Response(200, json=dict(items=[dict(experimentId=77, name='Run 77',
            methodId=None, contextIds=[], recordIds=['R-A'], conditions=[])],
            total=1, nextCursor=None, hasMore=False, generation='fixture'))

    conditions = [dict(field='Condition', op='eq', value='ZX-Run_08x'),
                  dict(field='BiologicalReplicate', op=operator, value=value)]
    first = dict(action=dict(tool='experiment_search', hosts=[dict(value='Host-X', match='exact')],
                             conditions=conditions, resultKind=result_kind),
                 presentation=dict(columns=['experimentId', 'matchingRecords', 'source']),
                 requirements=[
                     dict(role='filter', path='action.hosts[0].value', quote='Host-X'),
                     dict(role='filter', path='action.conditions[0].value', quote='Condition 精确取 ZX-Run_08x'),
                     dict(role='filter', path='action.conditions[1].value', quote=condition_quote),
                 ])
    repair = dict(changes=[dict(field='action.resultKind', operation='set', value='experiments',
                                quote='给实验编号、匹配的记录号和出处')]) if result_kind == 'records' else {'changes': []}
    with planned_client([first, repair], upstream) as client:
        answer = send(client, question)
    assert answer.get('status') == 'answer', answer
    assert reads == [(['Host-X'], [dict(condition, scope='record', unit=None) for condition in conditions])]
    assert answer['appliedQuery']['sameRecord'] is True
    assert answer['appliedQuery']['combination'] == 'and'
    assert answer['appliedQuery']['resultKind'] == 'experiments'
    assert answer['display']['columns'] == ['experimentId', 'matchingRecords', 'source']
    assert answer['experimentSearch']['items'][0]['recordIds'] == ['R-A']
    assert [source['sourceId'] for source in answer['sources']] == ['experiment:77']


@pytest.mark.parametrize('role,field,value,uses_as_filter', [
    ('不要筛选 {}', 'BiologicalReplicate', 1, True),
    ('不要求 {}', 'BiologicalReplicate', 1, True),
    ('列名写作 {}', 'BiologicalReplicate', 1, True),
    ('不要筛选 {}', 'BiologicalReplicate', 1, False),
    ('不要求 {}', 'BiologicalReplicate', 1, False),
    ('列名写作 {}', 'BiologicalReplicate', 1, False),
    ('不要把 {} 当成筛选条件', 'BiologicalReplicate', 1, True),
    ('不要把 {} 当成筛选条件', 'BiologicalReplicate', 1, False),
    ('把 {} 写在表头', 'BiologicalReplicate', 1, True),
    ('把 {} 写在表头', 'BiologicalReplicate', 1, False),
    ('把 {} 写在表头', 'BatchCode', 'Alpha', True),
    ('把 {} 写在表头', 'BatchCode', 'Alpha', False),
    ('把 {} 写在表头', 'Medium', 'Alpha and Beta; Mix', True),
    ('把 {} 写在表头', 'Medium', 'Alpha and Beta; Mix', False),
])
def test_condition_equality_instructions_respect_the_enclosing_role(role, field, value, uses_as_filter):
    literal = f'“{value}”' if isinstance(value, str) else str(value)
    condition_text = f'{field} 恰为 {literal}'
    question = (f'查同一条记录上 Condition 为 Active 的实验。{role.format(condition_text)}。'
                '请给实验编号和来源。')
    first = dict(action=dict(tool='experiment_search', resultKind='experiments',
                             conditions=[dict(field='Condition', op='eq', value='Active')]),
                 presentation=dict(columns=['experimentId', 'source']),
                 requirements=[dict(role='filter', path='action.conditions[0].value', quote='Condition 为 Active')])
    if uses_as_filter:
        first['action']['conditions'].append(dict(field=field, op='eq', value=value))
        first['requirements'].append(dict(role='filter', path='action.conditions[1].value', quote=condition_text))
    reads = []

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert request.url.path == '/api/experiment/search'
        reads.append([json.loads(value) for value in request.url.params.get_list('condition')])
        return httpx.Response(200, json=dict(items=[dict(experimentId=77, name='Run 77',
            methodId=None, contextIds=[], recordIds=['R-A'], conditions=[])],
            total=1, nextCursor=None, hasMore=False, generation='fixture'))

    with planned_client([first, {'changes': []}], upstream) as client:
        if uses_as_filter:
            expect_plan_unverified(client, 'condition-role', question)
        else:
            answer = send(client, question)
            assert answer['status'] == 'answer'
    assert reads == ([] if uses_as_filter else [[dict(field='Condition', op='eq', value='Active',
                                                     scope='record', unit=None)]])


@pytest.mark.parametrize('instruction,keeps_second,expected', [
    ('Use BiologicalReplicate = 1 and experiment ID as the column title.', True, True),
    ('Use BiologicalReplicate = 1 and experiment ID as the column title.', False, False),
    ('BiologicalReplicate 不恰为 1。', False, False),
    ('BiologicalReplicate 不等于 1。', False, False),
])
def test_display_and_unsupported_comparisons_do_not_hide_an_actual_filter(instruction, keeps_second, expected):
    question = f'查同一条记录上 Condition 为 Active 的实验。{instruction}请给实验编号和来源。'
    first = dict(action=dict(tool='experiment_search', resultKind='experiments',
                             conditions=[dict(field='Condition', op='eq', value='Active')]),
                 presentation=dict(columns=['experimentId', 'source']),
                 requirements=[dict(role='filter', path='action.conditions[0].value', quote='Condition 为 Active')])
    if keeps_second:
        first['action']['conditions'].append(dict(field='BiologicalReplicate', op='eq', value=1))
        first['requirements'].append(dict(role='filter', path='action.conditions[1].value',
                                          quote='BiologicalReplicate = 1'))
    reads = []

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert request.url.path == '/api/experiment/search'
        reads.append([json.loads(value) for value in request.url.params.get_list('condition')])
        return httpx.Response(200, json=dict(items=[dict(experimentId=77, name='Run 77',
            methodId=None, contextIds=[], recordIds=['R-A'], conditions=[])],
            total=1, nextCursor=None, hasMore=False, generation='fixture'))

    with planned_client([first, {'changes': []}], upstream) as client:
        if expected:
            assert send(client, question)['status'] == 'answer'
        else:
            expect_plan_unverified(client, 'condition-clause', question)
    assert reads == ([[dict(field='Condition', op='eq', value='Active', scope='record', unit=None),
                       dict(field='BiologicalReplicate', op='eq', value=1, scope='record', unit=None)]] if expected else [])


@pytest.mark.parametrize('question, quote, allowed', [
    ('请给实验编号，筛选记录宿主标签为 Host-X 的实验。', '给实验编号', True),
    ('List experiment IDs for records with host label Host-X.', 'List experiment IDs', True),
    ('List records with host label Host-X; show experiment IDs in a column.', 'show experiment IDs', False),
    ('逐条列出宿主标签为 Host-X 的记录，附实验编号。', '实验编号', False),
    ('请给记录，按宿主标签 Host-X 查询，不要给实验编号。', '实验编号', False),
    ('给出宿主标签为 Host-X 的记录。格式示例：列出实验编号。', '列出实验编号', False),
    pytest.param('只查宿主标签为 Host-X 的数据。按记录输出，给实验编号、匹配的记录号和出处。',
                 '给实验编号、匹配的记录号和出处', False, id='explicit-record-grain'),
])
def test_repair_search_grain_keeps_exact_host(question, quote, allowed):
    reads = []
    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert request.url.path == '/api/experiment/search'
        reads.append(request.url.params.get_list('host'))
        return httpx.Response(200, json=dict(items=[], total=0, nextCursor=None, hasMore=False, generation='g'))

    first = dict(action=dict(tool='experiment_search', resultKind='records', hosts=[dict(value='Host-X')]),
                 requirements=[dict(role='filter', path='action.hosts[0].value', quote='Host-X')])
    repair = dict(changes=[dict(field='action.resultKind', operation='set', value='experiments', quote=quote)])
    with planned_client([first, repair], upstream) as client:
        if allowed:
            answer = send(client, question)
            assert answer.get('status') == 'empty', answer
        else:
            expect_plan_unverified(client, 'result-grain', question)
    assert reads == ([['Host-X']] if allowed else [])


def test_experiment_rows_preserve_both_record_filters_and_zero_matches():
    queries = []
    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert request.url.path == '/api/experiment/search'
        queries.append((request.url.params.get_list('host'), json.loads(request.url.params['condition'])))
        return httpx.Response(200, json=dict(items=[], total=0, nextCursor=None, hasMore=False, generation='g',
                                            conditionFieldChecks=[dict(field='Medium', state='present')]))

    condition = dict(field='Medium', op='eq', value='Broth-F')
    first = dict(action=dict(tool='experiment_search', resultKind='records', hosts=[dict(value='Host-X')],
                             conditions=[condition]), requirements=[
                     dict(role='filter', path='action.hosts[0].value', quote='Host-X'),
                     dict(role='filter', path='action.conditions[0].value', quote='Broth-F')])
    repair = dict(changes=[dict(field='action.resultKind', operation='set', value='experiments', quote='给出实验编号')])
    with planned_client([first, repair], upstream) as client:
        answer = send(client, '同一记录宿主为 Host-X、培养基为 Broth-F，给出实验编号。')
        assert answer.get('status') == 'empty', answer
        assert answer['experimentSearch']['coverage']['complete']
    assert queries == [(['Host-X'], dict(condition, unit=None, scope='record'))]


@pytest.mark.parametrize('question,host_quote,condition_quote,result_quote', [
    ('请查找同时满足宿主标签 Host-X 和 Condition 为 Run-X 的记录。它们属于哪些实验？',
     '宿主标签 Host-X', 'Condition 为 Run-X', '它们属于哪些实验'),
    ('List experiment IDs for records with host label Host-X and Condition = Run-X. Do not list records.',
     'host label Host-X', 'Condition = Run-X', 'List experiment IDs'),
])
def test_experiment_result_grain_is_not_a_display_column(question, host_quote, condition_quote, result_quote):
    reads = []

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert request.url.path == '/api/experiment/search'
        reads.append((request.url.params.get_list('host'), json.loads(request.url.params['condition'])))
        return httpx.Response(200, json=dict(items=[dict(experimentId=77, name='Run 77',
            methodId=None, contextIds=[], recordIds=['R-A'], conditions=[])],
            total=1, nextCursor=None, hasMore=False, generation='fixture'))

    proposal = dict(action=dict(tool='experiment_search', hosts=[dict(value='Host-X', match='exact')],
        conditions=[dict(field='Condition', op='eq', value='Run-X')], resultKind='experiments'),
        requirements=[
            dict(role='filter', path='action.hosts[0].value', quote=host_quote),
            dict(role='filter', path='action.conditions[0].value', quote=condition_quote),
            dict(role='presentation', path='action.resultKind', quote=result_quote),
        ])
    with planned_client([proposal, {'changes': []}], upstream) as client:
        answer = send(client, question)
    assert answer.get('status') == 'answer', answer
    assert [row['experimentId'] for row in answer['experimentSearch']['items']] == ['77']
    assert [source['sourceId'] for source in answer['sources']] == ['experiment:77']
    assert reads == [(['Host-X'], dict(field='Condition', op='eq', value='Run-X', unit=None, scope='record'))]


def test_record_rows_cannot_be_replaced_with_experiments_because_of_an_id_column():
    def upstream(request):
        assert request.url.path == '/api/part/view'
        return httpx.Response(200, json={'items': []})

    question = 'List records with host label Host-X; show experiment IDs in a column.'
    proposal = dict(action=dict(tool='experiment_search', hosts=[dict(value='Host-X', match='exact')],
        resultKind='experiments'), requirements=[
            dict(role='filter', path='action.hosts[0].value', quote='host label Host-X'),
            dict(role='presentation', path='action.resultKind', quote='show experiment IDs'),
        ])
    with planned_client([proposal, {'changes': []}], upstream) as client:
        expect_plan_unverified(client, 'record-rows-id-column', question)


@pytest.mark.parametrize('question,operator', [
    ('List experiments where Condition must equal Run-X and Batch must be at least 4 in the same record.', 'gte'),
    ('The Condition column must equal Run-X and Batch must be at least 4 in the same record. Which experiments match?', 'gte'),
    ('The Condition column must equal Run-X and Batch must be at least 4 in the same record. Which experiments match?', 'gt'),
    ('The Condition column must equal Run-X and Batch must be at least 4 in the same record. Which experiments match?', None),
])
def test_a_modal_comparison_does_not_become_a_second_condition_field(question, operator):
    reads = []

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert request.url.path == '/api/experiment/search'
        reads.append([json.loads(value) for value in request.url.params.get_list('condition')])
        return httpx.Response(200, json=dict(items=[dict(experimentId=77, name='Run 77',
            methodId=None, contextIds=[], recordIds=['R-A'], conditions=[])],
            total=1, nextCursor=None, hasMore=False, generation='fixture'))

    conditions = [dict(field='Condition', op='eq', value='Run-X')]
    if operator:
        conditions.append(dict(field='Batch', op=operator, value=4))
    proposal = dict(action=dict(tool='experiment_search', conditions=conditions),
                    requirements=[
                        dict(role='filter', path='action.conditions[0].value', quote='Run-X'),
                        dict(role='filter', path='action.conditions[1].value', quote='at least 4'),
                    ])
    if not operator:
        proposal['requirements'].pop()
    with planned_client([proposal, {'changes': []}], upstream) as client:
        if operator != 'gte':
            expect_plan_unverified(client, 'stricter-bound', question)
            assert not reads
            return
        answer = send(client, question)
    assert answer.get('status') == 'answer', answer
    assert [source['sourceId'] for source in answer['sources']] == ['experiment:77']
    assert reads == [[dict(condition, scope='record', unit=None) for condition in conditions]]


@pytest.mark.parametrize('edit', ['evidence', 'same_match', 'broaden', 'wrong_mode_evidence', 'narrow'])
def test_repair_method_match_role_keeps_exact_title(edit):
    reads = []
    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert request.url.path == '/api/method/view'
        reads.append(request.url.params)
        assert request.url.params['filter'] == 'name#Fixture B'
        return httpx.Response(200, json={'items': [{'ID': 9, 'name': 'Fixture B extended'}]})

    evidence = dict(quote='完整标题', role='filter', path='action.match')
    first = dict(action=dict(tool='method_search', term='Fixture B', searchIn='title', match='exact'),
                 requirements=[dict(evidence, role='presentation')])
    if edit in ('wrong_mode_evidence', 'narrow'):
        first['action']['match'] = 'contains'
    repair = dict(changes=[], evidence=[evidence]) if edit in ('evidence', 'wrong_mode_evidence') else dict(changes=[
        dict(operation='set', field='action.match', value='contains' if edit == 'broaden' else 'exact', quote='完整标题')])
    question = '按完整标题“Fixture B”查找登记的方法。'
    with planned_client([first, repair], upstream) as client:
        if edit in ('broaden', 'wrong_mode_evidence'):
            expect_plan_unverified(client, 'match', question)
        else:
            answer = send(client, question)
            assert answer.get('status') == 'empty', answer
    assert len(reads) == (0 if edit in ('broaden', 'wrong_mode_evidence') else 1)
