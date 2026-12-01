import json

import httpx
import pytest

from QueryErrors import expect_plan_unverified
from test_query_planning import planned_client, send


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
