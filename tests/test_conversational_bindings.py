from itertools import repeat

import httpx
import pytest

from test_query_planning import planned_client, send


def reads_for(question, proposal, **context):
    requests = []

    def upstream(request):
        requests.append(request.url)
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        return httpx.Response(404)

    with planned_client(repeat(proposal), upstream) as client:
        send(client, question, **context)
    return [url for url in requests if url.path != '/api/part/view']


@pytest.mark.parametrize('clause', ['同一条记录用的是 LB 培养基', '同一条记录培养基叫“LB”',
                                    '同一条记录的培养基选用的那款叫 LB'])
def test_spoken_field_order_preserves_the_literal_condition(clause):
    proposal = {'action': {'tool': 'experiment_search',
                           'hosts': [{'value': 'Host-A'}],
                           'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'LB'}]},
                'requirements': [{'role': 'filter', 'path': 'action.hosts[0]', 'quote': '宿主为 Host-A'},
                                 {'role': 'filter', 'path': 'action.conditions[0]', 'quote': clause}]}
    reads = reads_for(f'找宿主为 Host-A、{clause}的实验', proposal)
    assert any('experiment/search' in url.path and 'Medium' in str(url) for url in reads)


@pytest.mark.parametrize('display', [False, True])
def test_repeated_omission_or_display_classification_cannot_drop_a_filter(display):
    question = '列出宿主为 Host-A、同一条记录的培养基选用的那款叫 LB 的实验'
    requirements = [{'role':'filter', 'path':'action.hosts[0]', 'quote':'宿主为 Host-A'}]
    if display:
        requirements.append({'role':'presentation','path':'presentation.columns','quote':'培养基选用的那款叫 LB'})
    omitted = {'action':{'tool':'experiment_search','hosts':[{'value':'Host-A'}]},
               'presentation':{'columns':['matchingConditions']}, 'requirements': requirements}
    assert not reads_for(question, omitted)


@pytest.mark.parametrize('question,record,parent,context', [
    ('查实验 8 里的 2_9。格式示例：“记录 2_8”。', '2_9', {'mode':'id','id':'8'}, {}),
    ('What did “QC File|A01|02_1” measure in the current experiment?', 'QC File|A01|02_1',
     {'mode':'reference','reference':'page'}, {'pageObject':{'type':'experiment','id':'8'}}),
])
def test_complete_record_identity_without_required_noun(question, record, parent, context):
    proposal = {'action': {'tool': 'record_measurements', 'target': {'type':'experiment', **parent},
                           'recordId':record}, 'requirements': [
        {'role':'target','path':'action.recordId','quote':record}]}
    assert any('/experiment/detail/8' in url.path for url in reads_for(question, proposal, **context))


@pytest.mark.parametrize('join,should_read', [('and', True), ('or', False)])
def test_comparison_words_and_logical_join_keep_their_original_meaning(join, should_read):
    conditions = [{'field':'Condition','op':'eq','value':'demo'}, {'field':'RunOrdinal','op':'gte','value':2}]
    proposal = {'action':{'tool':'experiment_search','conditions':conditions},
                'requirements':[{'role':'filter','path':'action.conditions[0]','quote':'Condition equal to "demo"'},
                                {'role':'filter','path':'action.conditions[1]','quote':'RunOrdinal at least 2'}]}
    reads = reads_for(f'List experiments with Condition equal to "demo" {join} RunOrdinal at least 2.', proposal)
    assert any('experiment/search' in url.path for url in reads) == should_read


def test_record_number_inside_display_example_cannot_supply_the_requested_identity():
    question = '查实验 8 的 2_9。表格示例里可以写记录号 2_8，实际查 2_9。'
    plan = {'action':{'tool':'record_measurements','target':{'type':'experiment','mode':'id','id':'8'},
                      'recordId':'2_8'},'requirements':[{'quote':'2_8','role':'target','path':'action.recordId'}]}
    assert not reads_for(question, plan)


def test_host_as_an_output_column_does_not_require_a_host_filter():
    clause = '培养基为 LB'
    proposal = {'action': {'tool': 'experiment_search', 'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'LB'}]},
                'presentation': {'columns': ['host']}, 'requirements': [
                    {'role': 'filter', 'path': 'action.conditions[0]', 'quote': clause},
                    {'role': 'presentation', 'path': 'presentation.columns', 'quote': '表头显示宿主'}]}
    assert reads_for(f'查{clause}的实验，表头显示宿主。', proposal)


def test_unique_verbatim_quote_is_located_even_when_the_model_miscounts_characters():
    clause = '培养基为 LB'
    proposal = {'action': {'tool': 'experiment_search', 'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'LB'}]},
                'requirements': [{'role': 'filter', 'path':'action.conditions[0].value', 'quote':clause,
                                  'source':'current','start':99}]}
    assert any(url.path.endswith('/experiment/search') for url in reads_for(f'查{clause}的实验。', proposal))


def test_format_example_supplies_neither_a_target_nor_a_second_filter():
    obj = {'action': {'tool': 'object_details', 'target': {'type':'part','mode':'id','id':'12'}},
           'requirements': [{'role':'target','path':'action.target.id','quote':'元件 12','start':99}]}
    assert not reads_for('给我当前页元件的详情。格式示例：元件 12。', obj, pageObject={'type':'part','id':'8'})
    search = {'action': {'tool':'experiment_search','hosts':[{'value':'Host-A'}],
                         'conditions':[{'field':'Medium','op':'eq','value':'LB'}]},
              'requirements':[{'role':'filter','path':'action.hosts[0].value','quote':'Host-A','start':99},
                              {'role':'filter','path':'action.conditions[0].value','quote':'培养基为 LB'}]}
    assert not reads_for('查培养基为 LB 的实验。格式示例：“Host-A”。', search)


def test_hosts_and_other_conditions_do_not_silently_change_or_into_and():
    host = '宿主为 Host-A'
    medium = '培养基为 LB'
    proposal = {'action': {'tool': 'experiment_search', 'hosts': [{'value': 'Host-A'}],
                           'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'LB'}]},
                'requirements': [{'role': 'filter', 'path': 'action.hosts[0]', 'quote': host},
                                 {'role': 'filter', 'path': 'action.conditions[0]', 'quote': medium}]}
    assert not reads_for(f'查{host}或{medium}的实验。', proposal)


@pytest.mark.parametrize('op, valid', [('lte', False), ('gte', True)])
def test_inclusive_bound_keeps_its_direction_after_review(op, valid):
    clause = 'Speed 应该不少于 30'
    plan = {'action': {'tool': 'experiment_search', 'conditions': [{'field': 'Speed', 'op': op, 'value': 30}]},
            'requirements': [{'role': 'filter', 'path': 'action.conditions[0]', 'quote': clause}]}
    assert bool(reads_for(f'找记录条件 {clause}，列实验。', plan)) == valid
