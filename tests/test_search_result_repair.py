import json

import httpx
import pytest

from QueryErrors import expect_plan_unverified
from test_query_planning import planned_client, send


@pytest.mark.parametrize('question, quote, allowed', [
    ('请给实验编号，筛选记录宿主标签为 Host-X 的实验。', '给实验编号', True),
    ('List experiment IDs for records with host label Host-X.', 'List experiment IDs', True),
    ('List records with host label Host-X; show experiment IDs in a column.', 'show experiment IDs', False),
    ('逐条列出宿主标签为 Host-X 的记录，附实验编号。', '实验编号', False),
    ('请给记录，按宿主标签 Host-X 查询，不要给实验编号。', '实验编号', False),
    ('给出宿主标签为 Host-X 的记录。格式示例：列出实验编号。', '列出实验编号', False),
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
