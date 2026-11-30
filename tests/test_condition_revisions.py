from QueryErrors import expect_plan_unverified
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
