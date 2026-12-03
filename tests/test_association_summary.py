from QueryErrors import assert_plan_unverified
from ModelReplies import model_content
import json
import pytest
from assistant.infrastructure.History import History
from assistant.contracts.Contracts import Query, Answer
import httpx
from fastapi.testclient import TestClient
from assistant.App import create_app
from assistant.Settings import Settings
from test_query_followups import ask, part_and_experiment, scenario_client


def fixture(total=105, override=None, history_path=None, columns=None, kinds=None, proposals=None, requirements=None):
    calls=[]
    state={'generation':'g1','summary_status':200,'model_calls':0}
    def upstream(req):
        calls.append((req.url.path,list(req.url.params.multi_items())))
        if override:
            response=override(req,state)
            if response is not None:return response
        if req.url.path=='/api/part/view':return httpx.Response(200,json={'items':[]})
        if req.url.path=='/api/part/detail/58':return httpx.Response(200,json={'ID':58,'name':'part'})
        if req.url.path=='/api/part/58/experiments':
            start=int(req.url.params.get('cursor','0'))
            rows=[dict(experimentId=i,name=f'exp{i}',relation='direct' if i==1 else 'context',methodId=None,methodName=None,methodState='unregistered',methodSourceState='null',evidence=dict(recordId='r',recordIndex=0,contextId=None),missing=[]) for i in range(start+1,min(start+50,total)+1)]
            return httpx.Response(200,json=dict(partId=58,generation=state['generation'],items=rows,total=total,counts=dict(directExperiments=min(1,total),contextExperiments=max(0,total-1),allExperiments=total),partial=False,hasMore=start+50<total,nextCursor=str(start+50) if start+50<total else None))
        if req.url.path=='/api/experiment/summaries':
            if state['summary_status']!=200:return httpx.Response(state['summary_status'])
            return httpx.Response(200,json=dict(generation=state['generation'],items=[dict(ID=int(i),name=f'exp{i}',recordCount=1) for i in req.url.params.get_list('ID')]))
        raise AssertionError(str(req.url))
    def model(req):
        state['model_calls']+=1
        p={'action':{'tool':'part_experiments','target':{'mode':'id','type':'part','id':'58'},'relationshipKinds':kinds or ['direct-records','context-records']},'presentation':{'columns':columns or ['experimentId','name','source']}}
        if proposals:
            p['action'].update(proposals[min(state['model_calls']-1, len(proposals)-1)])
        if requirements:
            p['requirements'] = requirements
        return httpx.Response(200,json={'choices':[{'message':{'content':model_content(req, p)},'finish_reason':'stop'}]})
    config=Settings(_env_file=None,access_mode='shared',scope_confirmed=True,scope_key='fixture',gpcs_url='http://fixture',model_url='http://model/v1',model_name='fixture', **({'history_path':history_path} if history_path else {}))
    return TestClient(create_app(config,gpcs_transport=httpx.MockTransport(upstream),model_transport=httpx.MockTransport(model))),calls,state


def scoped_rows(req, state):
    if req.url.path != '/api/part/58/experiments':
        return None
    relation = req.url.params['relation']
    rows = [(1, 'direct'), (3, 'context'), (5, 'direct')]
    selected = [dict(experimentId=i, name=f'Experiment {i}', relation=kind, methodId=None, methodName=None,
                     methodState='unregistered', methodSourceState='null',
                     evidence=dict(recordId='r', recordIndex=0, contextId=4 if kind == 'context' else None),
                     missing=[])
                for i, kind in rows if relation == 'all' or kind == relation]
    return httpx.Response(200, json=dict(partId=58, generation=state['generation'], items=selected,
        total=len(selected), counts=dict(directExperiments=2, contextExperiments=1, allExperiments=3),
        partial=False, hasMore=False, nextCursor=None))


def test_v2_display_wording_does_not_require_a_second_scope_proposal(monkeypatch):
    monkeypatch.setenv('GPCS_ASSISTANT_QUERY_ORCHESTRATOR_MODE', 'v2')
    client, reads, state = fixture(override=scoped_rows, columns=['experimentId', 'source'],
        requirements=[dict(path='action.relationshipKinds', role='filter', quote='直接列给我')])
    with client:
        client.get('/assistant/capabilities')
        response = client.post('/assistant/query', json=dict(requestId='display-scope', scopeKey='fixture',
            message='把 58 号元件关联的实验直接列给我，给实验编号和来源。'))
    assert response.status_code == 200, response.text
    assert state['model_calls'] == 1
    assert response.json()['display']['columns'] == ['experimentId', 'source']
    assert [dict(params)['relation'] for path, params in reads if path.endswith('/experiments')] == ['all']


@pytest.mark.parametrize('instruction,scope', [
    ('Omit the genetic background column from the table.', 'all'),
    ('Exclude experiments associated only through context.', 'direct'),
])
def test_v2_distinguishes_omitted_column_from_excluded_experiments(monkeypatch, instruction, scope):
    monkeypatch.setenv('GPCS_ASSISTANT_QUERY_ORCHESTRATOR_MODE', 'v2')
    client, reads, _ = fixture(override=scoped_rows, columns=['experimentId', 'source'],
        proposals=[{}, {'relationshipKinds': ['direct-records']}])
    with client:
        client.get('/assistant/capabilities')
        response = client.post('/assistant/query', json=dict(requestId='omission', scopeKey='fixture',
            message='List experiments linked to part 58. ' + instruction))
    assert response.status_code == 200, response.text
    assert [dict(params)['relation'] for path, params in reads if path.endswith('/experiments')] == [scope]


def test_v2_explicit_experiment_cannot_bind_to_visible_part(monkeypatch):
    monkeypatch.setenv('GPCS_ASSISTANT_QUERY_ORCHESTRATOR_MODE', 'v2')
    client, reads, _ = fixture(proposals=[{'target': {'mode': 'reference', 'type': 'part', 'reference': 'page'}}])
    with client:
        client.get('/assistant/capabilities')
        response = client.post('/assistant/query', json=dict(requestId='wrong-page', scopeKey='fixture',
            pageObject={'type':'part','id':'58'}, message='For experiment 23, give its registered method.'))
    assert response.status_code == 500
    assert all(path == '/api/part/view' for path, _ in reads)


def _part_measurements_upstream(req):
    path = req.url.path
    if path == '/api/part/view':
        return httpx.Response(200, json={'items': []})
    if path == '/api/part/detail/640':
        return httpx.Response(200, json={'ID': 640, 'name': 'Pa109'})
    if path == '/api/part/640/relationships':
        kind = req.url.params['kind']
        page_size = int(req.url.params['pageSize'])
        items = (
            [{'experimentID': 27, 'recordID': 'Plate13-D1_1', 'partIDs': [640]},
             {'experimentID': 27, 'recordID': 'Plate13-D1_2', 'partIDs': [640]}]
            if kind == 'direct-records' else
            [{'experimentID': 28, 'recordID': 'Ctx-1', 'contextID': 9}]
        )
        return httpx.Response(200, json=dict(
            entityType='part', entityID=640, kind=kind, indexVersion='v1', partial=False, items=items,
            pagination=dict(page=1, pageSize=page_size, total=len(items), hasMore=False),
        ))
    if path == '/api/experiment/detail/27':
        return httpx.Response(200, json=dict(ID=27, name='Direct Exp', records=[
            dict(ID='Plate13-D1_1', name='OD600', value=0.2971, unit='', partIDs=[640]),
            dict(ID='Plate13-D1_2', name='FLUO500/530', value=20292, unit='', partIDs=[640]),
        ]))
    if path == '/api/experiment/detail/28':
        return httpx.Response(200, json=dict(ID=28, name='Context Exp', records=[
            dict(ID='Ctx-1', name='OD600', value=0.5, unit='', contextID=9, partIDs=[]),
        ]))
    raise AssertionError(str(req.url))


def _v2_measurements_client(replies):
    calls = []
    model_events = []
    remaining = list(replies)

    def upstream(req):
        calls.append((req.url.path, list(req.url.params.multi_items())))
        return _part_measurements_upstream(req)

    def model(req):
        body = json.loads(req.content)
        system = body['messages'][0]['content']
        schema_title = json.loads(system.rsplit(' Return only a JSON object matching this schema: ', 1)[1]).get('title')
        user = json.loads(body['messages'][-1]['content'])
        if schema_title == 'Summary':
            output = dict(summary='Verified measurements.', sourceIds=['part:640', 'experiment:27'])
        else:
            output = remaining.pop(0) if remaining else dict(action=dict(tool='measurements', target=dict(mode='id', type='part', id='640')))
        model_events.append(dict(schema=schema_title, feedback=user.get('validationFeedback')))
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(output)}, 'finish_reason': 'stop'}]})

    config = Settings(_env_file=None, access_mode='shared', scope_confirmed=True, scope_key='fixture',
                      query_orchestrator_mode='v2', gpcs_url='http://fixture',
                      model_url='http://model/v1', model_name='fixture')
    return TestClient(create_app(config, gpcs_transport=httpx.MockTransport(upstream),
                                 model_transport=httpx.MockTransport(model))), calls, model_events


@pytest.mark.parametrize('variant', [
    'filter-quote-only', 'scope-quote-first', 'novel-direct-phrase-challenge',
    'unrelated-negation-en', 'unrelated-negation-zh',
])
def test_v2_part_measurements_accept_grounded_direct_scope_phrase(variant):
    message = (
        "For part 640 the experiment count alone won't help. "
        "Show each measurement made directly on the part with its experiment, "
        "record ID, measured quantity, value, unit and source."
    )
    base = {
        'action': {'tool': 'measurements', 'target': {'mode': 'id', 'type': 'part', 'id': '640'},
                   'relationshipKinds': ['direct-records'], 'resultRange': 'all'},
        'presentation': {'language': 'en', 'format': 'table',
                         'columns': ['experimentId', 'recordId', 'measurementName', 'value', 'unit', 'source'],
                         'includeSources': True},
        'continuation': 'new',
    }
    if variant == 'filter-quote-only':
        replies = [{**base, 'requirements': [
            {'quote': 'part 640', 'role': 'target', 'path': 'action.target.id', 'source': 'current', 'start': 5},
            {'quote': 'directly on the part', 'role': 'filter', 'path': 'action.relationshipKinds', 'source': 'current', 'start': 57},
        ]}]
    elif variant == 'scope-quote-first':
        replies = [{**base, 'scopeQuote': 'directly on the part'}]
    elif variant == 'novel-direct-phrase-challenge':
        message = (
            'Show each measurement recorded directly against part 640 with its experiment, '
            'record ID, measured quantity, value, unit and source.'
        )
        replies = [base, {**base, 'scopeQuote': 'directly against part 640'}]
    elif variant == 'unrelated-negation-en':
        message = (
            'I do not want the experiment count but each measurement recorded directly against part 640 '
            'with experiment ID, record ID, value, unit and source.'
        )
        replies = [{**base, 'scopeQuote': 'directly against part 640'}]
    else:
        message = '给我元件 640 未去重的实测测量记录，含实验编号、记录号、测量名、数值、单位和来源。'
        replies = [{**base, 'scopeQuote': '实测'}]
    client, calls, events = _v2_measurements_client(replies)
    with client:
        client.get('/assistant/capabilities')
        response = client.post('/assistant/query', json=dict(requestId='part-measure-' + variant, scopeKey='fixture',
                                                             locale='en', message=message))
    assert response.status_code == 200, response.text
    answer = response.json()
    assert answer['status'] in ('answer', 'sources_only')
    assert answer['appliedQuery']['resultKind'] == 'records'
    assert answer['appliedQuery']['relationshipKinds'] == ['direct-records']
    assert [(row['experimentId'], row['recordId'], row['measureName'], row['value']) for row in answer['facts']] == [
        ('27', 'Plate13-D1_1', 'OD600', 0.2971),
        ('27', 'Plate13-D1_2', 'FLUO500/530', 20292),
    ]
    assert [dict(params)['kind'] for path, params in calls if path.endswith('/relationships')] == ['direct-records']
    assert [path for path, _ in calls if '/experiment/detail/' in path] == ['/api/experiment/detail/27']
    if variant == 'novel-direct-phrase-challenge':
        assert len([e for e in events if e['schema'] == 'V2Proposal']) == 2
    else:
        assert len([e for e in events if e['schema'] == 'V2Proposal']) == 1


@pytest.mark.parametrize('message,first_kinds,first_quote,second_kinds,second_quote,expected_kinds,expected_records', [
    ('Show each measurement for part 640, excluding measurements made directly on the part.',
     ['direct-records'], 'directly on the part',
     ['context-records'], 'excluding measurements made directly on the part',
     ['context-records'], ['Ctx-1']),
    ('Show each measurement for part 640, excluding measurements, in fact, made directly on the part.',
     ['direct-records'], 'directly on the part',
     ['context-records'], 'excluding measurements, in fact, made directly on the part',
     ['context-records'], ['Ctx-1']),
    ('Show each measurement for part 640, excluding measurements made directly on the part, and show background records.',
     ['direct-records'], 'directly on the part',
     ['context-records'], 'background records',
     ['context-records'], ['Ctx-1']),
    ('直接关联的排除掉，逐条给我元件 640 的测量记录。',
     ['direct-records'], '直接关联',
     ['context-records'], '直接关联的排除掉',
     ['context-records'], ['Ctx-1']),
    ('Show each measurement for part 640. Omit the genetic background column from the table.',
     ['direct-records'], 'Omit the genetic background column',
     ['direct-records', 'context-records'], None,
     ['direct-records', 'context-records'], ['Plate13-D1_1', 'Plate13-D1_2', 'Ctx-1']),
    ('Show each measurement for part 640. Do not show the genetic background column.',
     ['direct-records'], 'Do not show the genetic background column',
     ['direct-records', 'context-records'], None,
     ['direct-records', 'context-records'], ['Plate13-D1_1', 'Plate13-D1_2', 'Ctx-1']),
    ('Show each measurement for part 640. Exclude the background info column.',
     ['direct-records'], 'Exclude the background info column',
     ['direct-records', 'context-records'], None,
     ['direct-records', 'context-records'], ['Plate13-D1_1', 'Plate13-D1_2', 'Ctx-1']),
    ('逐条给我元件 640 的测量记录，省略遗传背景列。',
     ['direct-records'], '省略遗传背景列',
     ['direct-records', 'context-records'], None,
     ['direct-records', 'context-records'], ['Plate13-D1_1', 'Plate13-D1_2', 'Ctx-1']),
    ('Show each measurement for part 640 linked via genetic background and made directly on the part.',
     ['direct-records'], 'made directly on the part',
     ['direct-records', 'context-records'], None,
     ['direct-records', 'context-records'], ['Plate13-D1_1', 'Plate13-D1_2', 'Ctx-1']),
    ('Include each measurement made directly on part 640. Also include genetic background associations.',
     ['direct-records'], 'directly on part 640',
     ['direct-records', 'context-records'], None,
     ['direct-records', 'context-records'], ['Plate13-D1_1', 'Plate13-D1_2', 'Ctx-1']),
    ('Include each measurement recorded directly against part 640. Also include genetic background associations.',
     ['direct-records'], 'directly against part 640',
     ['direct-records', 'context-records'], None,
     ['direct-records', 'context-records'], ['Plate13-D1_1', 'Plate13-D1_2', 'Ctx-1']),
    ('列出元件 640 的实测测量记录。同时也包含通过遗传背景关联的记录。',
     ['context-records'], '通过遗传背景关联',
     ['direct-records', 'context-records'], None,
     ['direct-records', 'context-records'], ['Plate13-D1_1', 'Plate13-D1_2', 'Ctx-1']),
    ('Show each measurement for part 640 without excluding measurements recorded directly against part 640.',
     ['context-records'], 'excluding measurements recorded directly against part 640',
     ['direct-records', 'context-records'], None,
     ['direct-records', 'context-records'], ['Plate13-D1_1', 'Plate13-D1_2', 'Ctx-1']),
    ('Show each measurement for part 640; we cannot exclude measurements recorded directly against part 640.',
     ['context-records'], 'exclude measurements recorded directly against part 640',
     ['direct-records', 'context-records'], None,
     ['direct-records', 'context-records'], ['Plate13-D1_1', 'Plate13-D1_2', 'Ctx-1']),
    ('列出元件 640 的逐条测量记录，不要把直接关联的排除掉。',
     ['context-records'], '直接关联的排除掉',
     ['direct-records', 'context-records'], None,
     ['direct-records', 'context-records'], ['Plate13-D1_1', 'Plate13-D1_2', 'Ctx-1']),
    ('列出元件 640 的逐条测量记录，不能排除直接关联的记录。',
     ['context-records'], '排除直接关联',
     ['direct-records', 'context-records'], None,
     ['direct-records', 'context-records'], ['Plate13-D1_1', 'Plate13-D1_2', 'Ctx-1']),
    ('列出元件 640 非直接的逐条测量记录。',
     ['direct-records'], '非直接',
     ['context-records'], '非直接',
     ['context-records'], ['Ctx-1']),
    ('List each measurement for part 640, not those made directly on the part.',
     ['direct-records'], None,
     ['context-records'], None,
     ['context-records'], ['Ctx-1']),
    ('List each measurement for part 640, not those directly associated with part 640.',
     ['direct-records'], None,
     ['context-records'], None,
     ['context-records'], ['Ctx-1']),
    ('List each measurement for part 640, not those linked via genetic background.',
     ['context-records'], None,
     ['direct-records'], None,
     ['direct-records'], ['Plate13-D1_1', 'Plate13-D1_2']),
    ("Show measurements for part 640 that aren't made directly on the part.",
     ['direct-records'], None,
     ['context-records'], None,
     ['context-records'], ['Ctx-1']),
    ('Show measurements for part 640 that are not linked via genetic background.',
     ['context-records'], None,
     ['direct-records'], None,
     ['direct-records'], ['Plate13-D1_1', 'Plate13-D1_2']),
    ('Show each measurement made directly on part 640, and not those linked via genetic background.',
     ['direct-records', 'context-records'], None,
     ['direct-records'], None,
     ['direct-records'], ['Plate13-D1_1', 'Plate13-D1_2']),
    ('Show measurements for part 640; do not exclude genetic background measurements.',
     ['context-records'], None,
     ['direct-records', 'context-records'], None,
     ['direct-records', 'context-records'], ['Plate13-D1_1', 'Plate13-D1_2', 'Ctx-1']),
    ('Show not only genetic background measurements for part 640.',
     ['context-records'], None,
     ['direct-records', 'context-records'], None,
     ['direct-records', 'context-records'], ['Plate13-D1_1', 'Plate13-D1_2', 'Ctx-1']),
    ('List each measurement for part 640, and label the column header as genetic background.',
     ['context-records'], None,
     ['direct-records', 'context-records'], None,
     ['direct-records', 'context-records'], ['Plate13-D1_1', 'Plate13-D1_2', 'Ctx-1']),
    ('列出元件 640 的逐条测量记录，表头标注背景关联。',
     ['context-records'], None,
     ['direct-records', 'context-records'], None,
     ['direct-records', 'context-records'], ['Plate13-D1_1', 'Plate13-D1_2', 'Ctx-1']),
    ('List each measurement for part 640, excluding non-direct measurements.',
     ['context-records'], None,
     ['direct-records'], 'excluding non-direct measurements',
     ['direct-records'], ['Plate13-D1_1', 'Plate13-D1_2']),
    ('列出元件 640 的逐条测量记录，排除非直接测量的记录。',
     ['context-records'], None,
     ['direct-records'], '排除非直接测量',
     ['direct-records'], ['Plate13-D1_1', 'Plate13-D1_2']),
    ('List each measurement for part 640, excluding non-context measurements.',
     ['direct-records'], None,
     ['context-records'], 'excluding non-context measurements',
     ['context-records'], ['Ctx-1']),
    ('查元件 640 未直接测量的关联测量记录。',
     ['direct-records'], '未直接测量',
     ['context-records'], '未直接测量',
     ['context-records'], ['Ctx-1']),
    ('查元件 640 不直接测量的关联测量记录。',
     ['direct-records'], '不直接测量',
     ['context-records'], '不直接测量',
     ['context-records'], ['Ctx-1']),
    ('Show each measurement for part 640; measurements made directly on the part are not excluded.',
     ['direct-records'], None,
     ['direct-records', 'context-records'], None,
     ['direct-records', 'context-records'], ['Plate13-D1_1', 'Plate13-D1_2', 'Ctx-1']),
    ('I do not need the count and want measurements made directly on part 640.',
     ['context-records'], 'directly on part 640',
     ['direct-records'], 'directly on part 640',
     ['direct-records'], ['Plate13-D1_1', 'Plate13-D1_2']),
    ("For part 640, the experiment count alone won't help and show each measurement made directly on the part.",
     ['context-records'], 'directly on the part',
     ['direct-records'], 'directly on the part',
     ['direct-records'], ['Plate13-D1_1', 'Plate13-D1_2']),
    ('I do not need the experiment count and want measurements recorded directly against part 640.',
     ['context-records'], 'directly against part 640',
     ['direct-records'], 'directly against part 640',
     ['direct-records'], ['Plate13-D1_1', 'Plate13-D1_2']),
    ('Show each measurement with no missing values made directly on part 640.',
     ['context-records'], 'directly on part 640',
     ['direct-records'], 'directly on part 640',
     ['direct-records'], ['Plate13-D1_1', 'Plate13-D1_2']),
    ('Show each measurement with no missing values recorded directly against part 640.',
     ['context-records'], 'directly against part 640',
     ['direct-records'], 'directly against part 640',
     ['direct-records'], ['Plate13-D1_1', 'Plate13-D1_2']),
    ('Show each measurement for part 640 with no direct records.',
     ['direct-records'], 'direct records',
     ['context-records'], 'no direct records',
     ['context-records'], ['Ctx-1']),
    ('Show each measurement for part 640 with no direct links.',
     ['direct-records'], None,
     ['context-records'], None,
     ['context-records'], ['Ctx-1']),
    ('Show each measurement for part 640 with no context records.',
     ['context-records'], 'context records',
     ['direct-records'], 'no context records',
     ['direct-records'], ['Plate13-D1_1', 'Plate13-D1_2']),
    ('Show each measurement for part 640 with no genetic background links.',
     ['context-records'], None,
     ['direct-records'], None,
     ['direct-records'], ['Plate13-D1_1', 'Plate13-D1_2']),
    ('Show each measurement for part 640 with no background records.',
     ['context-records'], 'background records',
     ['direct-records'], 'no background records',
     ['direct-records'], ['Plate13-D1_1', 'Plate13-D1_2']),
    ('Show each measurement for part 640 with no indirect measurements.',
     ['context-records'], 'indirect measurements',
     ['direct-records'], 'no indirect measurements',
     ['direct-records'], ['Plate13-D1_1', 'Plate13-D1_2']),
    ('列出元件 640 的逐条测量记录，排除不直接测量的记录。',
     ['context-records'], None,
     ['direct-records'], '排除不直接测量',
     ['direct-records'], ['Plate13-D1_1', 'Plate13-D1_2']),
    ('列出元件 640 的逐条测量记录，排除未直接测量的记录。',
     ['context-records'], None,
     ['direct-records'], '排除未直接测量',
     ['direct-records'], ['Plate13-D1_1', 'Plate13-D1_2']),
    ('不要只看元件 640 的逐条直接测量记录，通过遗传背景关联的也算。',
     ['context-records'], None,
     ['direct-records', 'context-records'], None,
     ['direct-records', 'context-records'], ['Plate13-D1_1', 'Plate13-D1_2', 'Ctx-1']),
    ('List measurements for part 640; show direct measurements, and do not exclude genetic background measurements.',
     ['direct-records'], None,
     ['direct-records', 'context-records'], None,
     ['direct-records', 'context-records'], ['Plate13-D1_1', 'Plate13-D1_2', 'Ctx-1']),
    ('Show each measurement for part 640; do not exclude non-direct measurements.',
     ['context-records'], None,
     ['direct-records', 'context-records'], None,
     ['direct-records', 'context-records'], ['Plate13-D1_1', 'Plate13-D1_2', 'Ctx-1']),
    ('列出元件 640 的逐条测量记录，不要排除非直接关联。',
     ['context-records'], None,
     ['direct-records', 'context-records'], None,
     ['direct-records', 'context-records'], ['Plate13-D1_1', 'Plate13-D1_2', 'Ctx-1']),
    ('Show each measurement for part 640, excluding measurements, in fact, made directly on the part.',
     ['direct-records'], 'directly on the part',
     ['context-records'], 'directly on the part',
     ['context-records'], ['Ctx-1']),
    ('For part 640, do not list and show direct measurements.',
     ['direct-records'], 'direct measurements',
     ['context-records'], 'do not list and show direct measurements',
     ['context-records'], ['Ctx-1']),
], ids=[
    'exclude-direct-measurements', 'exclude-parenthetical-direct', 'exclude-direct-with-background-clause',
    'exclude-postposed-zh', 'omit-background-display-column', 'do-not-show-background-column',
    'exclude-background-info-column', 'omit-background-column-zh', 'reverse-union', 'cross-sentence-union',
    'cross-sentence-union-non-whitelist-en', 'cross-sentence-union-non-whitelist-zh',
    'double-neg-without-excluding', 'double-neg-cannot-exclude', 'double-neg-zh-buyao-ba',
    'double-neg-zh-buneng-paichu', 'zh-bare-fei-direct-symmetry',
    'not-those-made-directly-on', 'not-those-directly-associated', 'not-those-linked-background',
    'arent-made-directly-on', 'are-not-linked-background', 'direct-and-not-background',
    'do-not-exclude-background', 'not-only-background', 'label-header-as-background',
    'zh-header-biaozhu-background', 'excluding-non-direct', 'zh-paichu-fei-direct',
    'excluding-non-context', 'zh-wei-zhijie-full-quote', 'zh-bu-zhijie-full-quote',
    'en-postposed-are-not-excluded', 'do-not-need-and-want-direct-on', 'wont-help-and-show-direct-on',
    'do-not-need-and-want-direct-against', 'no-missing-values-direct-on', 'no-missing-values-direct-against',
    'with-no-direct-records', 'with-no-direct-links', 'with-no-context-records',
    'with-no-genetic-background-links', 'with-no-background-records', 'with-no-indirect-measurements',
    'zh-paichu-bu-zhijie', 'zh-paichu-wei-zhijie', 'zh-buyao-zhi-plus-background',
    'en-direct-plus-do-not-exclude-background', 'en-do-not-exclude-non-direct', 'zh-buyao-paichu-fei-direct',
    'parenthetical-short-quote', 'shared-negation-list-and-show',
])
def test_v2_part_measurements_distinguish_exclusion_and_omitted_column(
        message, first_kinds, first_quote, second_kinds, second_quote, expected_kinds, expected_records):
    cols = ['experimentId', 'recordId', 'measurementName', 'value', 'unit', 'source']
    first = {'action': {'tool': 'measurements', 'target': {'mode': 'id', 'type': 'part', 'id': '640'},
                        'relationshipKinds': first_kinds, 'resultRange': 'all'},
             'presentation': {'columns': cols}}
    if first_quote is not None:
        first['scopeQuote'] = first_quote
    second = {'action': {'tool': 'measurements', 'target': {'mode': 'id', 'type': 'part', 'id': '640'},
                         'relationshipKinds': second_kinds, 'resultRange': 'all'},
              'presentation': {'columns': cols}}
    if second_quote is not None:
        second['scopeQuote'] = second_quote
    client, calls, events = _v2_measurements_client([first, second])
    with client:
        client.get('/assistant/capabilities')
        response = client.post('/assistant/query', json=dict(requestId='measure-scope-guard', scopeKey='fixture',
                                                             locale='en', message=message))
    assert response.status_code == 200, response.text
    answer = response.json()
    assert answer['appliedQuery']['resultKind'] == 'records'
    assert answer['appliedQuery']['relationshipKinds'] == expected_kinds
    assert [dict(params)['kind'] for path, params in calls if path.endswith('/relationships')] == expected_kinds
    assert [row['recordId'] for row in answer['facts']] == expected_records
    assert len([e for e in events if e['schema'] == 'V2Proposal']) == 2


@pytest.mark.parametrize('message,kinds,quote,requirements', [
    ('把 58 号元件关联的实验直接列给我，给实验编号和来源。', ['direct-records'], '直接列给我', []),
    ('直接把元件 58 的关联实验列出来，给编号和来源。', ['direct-records'], '直接', []),
    ('Directly list all associated experiments for part 58.', ['direct-records'], 'Directly list', []),
    ('Directly return all associated experiments for part 58.', ['direct-records'], 'Directly return', []),
    ('List associated experiments for part 58 directly.', ['direct-records'], 'directly', []),
    ('List associated experiments for part 58. Use directly measures the part as the column label.',
     ['direct-records'], 'directly measures the part', []),
    ('List associated experiments for part 58. Use direct as the column label.', ['direct-records'], 'direct', []),
    ('查元件 58 的关联实验，表头写直接。', ['direct-records'], '直接', []),
    ('List every associated experiment for part 58. Include experiment IDs and sources.', ['direct-records'], 'part 58', []),
    ('List every associated experiment for part 58. Include experiment IDs and sources.', ['direct-records'], '   ', []),
    ('For part 58, list the associated experiments. Directly use the part name as the table heading.',
     ['direct-records'], 'Directly use the part name', []),
    ('For part 58, list the associated experiments. Directly use the part ID in the output.',
     ['direct-records'], 'Directly use the part ID', []),
    ('For part 58, list the associated experiments. Directly use the part number in the output.',
     ['direct-records'], 'Directly use the part number', []),
    ('Show each experiment for part 58, do not include measurements recorded directly against part 58.',
     ['direct-records'], 'directly against part 58', []),
    ('Show each experiment for part 58, without measurements recorded directly against part 58.',
     ['direct-records'], 'directly against part 58', []),
    ('Show each experiment for part 58, not those recorded directly against part 58.',
     ['direct-records'], 'directly against part 58', []),
    ('Show each experiment for part 58, without readings recorded directly against part 58.',
     ['direct-records'], 'directly against part 58', []),
    ("Show each experiment for part 58 that isn't directly against part 58.",
     ['direct-records'], 'directly against part 58', []),
    ('列出元件 58 的关联实验，不含元件 58 的实测记录。',
     ['direct-records'], '实测记录', []),
    ('列出元件 58 未直接测在元件上的关联实验。',
     ['direct-records'], '直接测', []),
    ('Show each experiment for part 58; records recorded directly against part 58 are excluded.',
     ['direct-records'], 'directly against part 58', []),
    ('List associated experiments for part 58. Add a column named genetic background records.',
     ['context-records'], 'genetic background records', []),
    ('List associated experiments for part 58. Add a column called direct measurements.',
     ['direct-records'], 'direct measurements', []),
    ('Show experiments made directly on part 58.', ['direct-records'], 'completely forged quote not in text', []),
    ('Show experiments made directly on part 58.', ['direct-records'], 'part 58', []),
    ('Show experiments made directly on part 58.', ['direct-records'], 'directly on part 58',
     [{'quote': 'part 58', 'role': 'filter', 'path': 'action.relationshipKinds', 'source': 'current'}]),
    ('List associated experiments for part 58 itself, including background context notes.',
     ['direct-records'], 'itself', []),
    ('List associated experiments for part 58 itself, including background context notes.',
     ['context-records'], 'background context', []),
    ('列出元件 58 本身的关联实验，附背景介绍。', ['direct-records'], '本身', []),
    ('列出元件 58 本身的关联实验，附背景介绍。', ['context-records'], '背景介绍', []),
    ('List experiments in this directory for part 58.', ['direct-records'], 'direct', []),
    ('List indirect experiments for part 58.', ['direct-records'], 'direct', []),
    ('Show non-direct associations for part 58.', ['direct-records'], 'direct associations', []),
    ('Show non-direct associations for part 58.', ['direct-records'], 'non-direct associations', []),
    ('列出元件 58 非直接关联的实验。', ['direct-records'], '直接关联', []),
    ('列出元件 58 不直接测该元件的关联实验。', ['direct-records'], '直接测', []),
    ('Show part 58 experiments, not only direct measurements.', ['direct-records'], 'direct measurements', []),
    ('Show part 58 experiments, not only direct measurements.', ['context-records'], 'not only direct measurements', []),
    ('查元件 58 的实验，不要只看直接关联的。', ['direct-records'], '直接关联', []),
    ('Do not exclude direct measurements of part 58.', ['direct-records'], 'direct measurements', []),
    ('Do not exclude direct measurements of part 58.', ['context-records'], 'direct measurements', []),
    ('Do not exclude direct measurements of part 58.', ['context-records'], 'exclude direct measurements', []),
    ('不要排除元件 58 的直接关联实验。', ['direct-records'], '直接关联', []),
    ('不要排除元件 58 的直接关联实验。', ['context-records'], '排除元件 58 的直接关联', []),
    ('For part 58, list only experiment IDs for both direct and background associations.',
     ['direct-records'], 'direct', []),
    ('I do not want the experiment count but each measurement recorded directly against part 58.',
     ['context-records'], 'directly against part 58', []),
    ('查元件 58 的关联实验，直接标出元件和实验的名称。', ['direct-records'], '直接标出', []),
    ('Show experiments recorded directly against part 58.', ['direct-records'], 'directly against part 58',
     [{'quote': 'part 58', 'role': 'filter', 'path': 'action.relationshipKinds', 'source': 'current'}]),
    ('完整列出元件 58 的实验编号和来源；只收直接测过它的，排除仅经背景关联的实验。',
     ['context-records'], '只收直接测过它的，排除仅经背景关联的实验', []),
    ('An older note lists links for part 58. Does the catalogue show any experiments connected to it by either a direct measurement or genetic background? Give the IDs and sources if there are matches.',
     ['direct-records'], 'by either a direct measurement or genetic background', []),
    ('查元件 58 的实验，不要只收直接测过它的，排除仅经背景关联的实验。',
     ['direct-records'], '只收直接测过它的，排除仅经背景关联的实验', []),
    ('List associated experiments for part 58. Add a column labeled only direct, excluding background.',
     ['direct-records'], 'only direct, excluding background', []),
], ids=[
    'zh-direct-list-display', 'zh-direct-ba-display', 'en-directly-list-all', 'en-directly-return-all',
    'en-trailing-directly', 'en-column-label', 'en-bare-direct-label', 'zh-bare-direct-header',
    'unrelated-part-quote', 'whitespace-quote', 'table-heading-display', 'part-id-display',
    'part-number-display', 'do-not-include-direct', 'without-measurements-direct',
    'not-those-recorded-direct', 'without-readings-direct', 'isnt-directly-against',
    'zh-buhan-shice', 'zh-wei-zhijie-ce', 'en-postposed-are-excluded',
    'v2-column-named-background-records', 'v2-column-called-direct-measurements',
    'forged-scope-quote-expected-known', 'unrelated-scope-quote-expected-known',
    'forged-req-quote-expected-known',
    'generic-itself', 'generic-background-context', 'zh-generic-benshen', 'zh-generic-beijing-jieshao',
    'word-boundary-directory', 'word-boundary-indirect', 'non-direct-partial', 'non-direct-full',
    'zh-fei-direct', 'zh-bu-direct', 'not-only-direct-narrow', 'not-only-direct-invert',
    'zh-buyao-zhi-direct', 'double-negation-direct', 'double-negation-partial-context',
    'double-negation-exclude-context', 'zh-double-negation-direct', 'zh-double-negation-context',
    'union-with-only-ids', 'unrelated-negation-no-polarity-flip', 'zh-display-label-names',
    'forged-req-scope-quote', 'combined-quote-wrong-kind', 'combined-union-quote-narrow',
    'combined-quote-under-negated-only', 'combined-quote-under-display-label',
])
def test_v2_rejects_narrow_scope_grounded_only_in_display_or_unrelated_text(
        monkeypatch, message, kinds, quote, requirements):
    monkeypatch.setenv('GPCS_ASSISTANT_QUERY_ORCHESTRATOR_MODE', 'v2')
    def model(req):
        output = {
            'action': {'tool': 'part_experiments', 'target': {'mode': 'id', 'type': 'part', 'id': '58'},
                       'relationshipKinds': kinds},
            'presentation': {'columns': ['experimentId', 'source']},
            'scopeQuote': quote,
            'requirements': requirements,
        }
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(output)}, 'finish_reason': 'stop'}]})
    reads = []
    def upstream(req):
        reads.append(req.url.path)
        return httpx.Response(200, json={'items': []})
    config = Settings(_env_file=None, access_mode='shared', scope_confirmed=True, scope_key='fixture',
                      gpcs_url='http://fixture', model_url='http://model/v1', model_name='fixture')
    client = TestClient(create_app(config, gpcs_transport=httpx.MockTransport(upstream),
                                   model_transport=httpx.MockTransport(model)))
    with client:
        client.get('/assistant/capabilities')
        response = client.post('/assistant/query', json=dict(requestId='reject-scope', scopeKey='fixture', message=message))
    assert_plan_unverified(response, 'reject-scope')
    assert all(path == '/api/part/view' for path in reads)


def test_v2_preserves_direct_mark_entity_and_aligns_row_grain_and_conflicting_exclusions(monkeypatch):
    monkeypatch.setenv('GPCS_ASSISTANT_QUERY_ORCHESTRATOR_MODE', 'v2')
    # 1. Direct marking of part 58, union-then-narrowing, quoted scope, and display columns keep exact relation.
    for zh_msg, exp_kinds, exp_rel, quote, reqs in (
        ('直接标记元件 58 的实验编号有哪些？', ['direct-records'], 'direct', '直接标记', []),
        ('列出直接标记了元件 58 的实验名称和编号。', ['direct-records'], 'direct', '直接标记了', []),
        ('列出元件 58 用实测或背景关联的实验，这次只查背景关联的实验。', ['context-records'], 'context', '只查背景关联', []),
        ('列出元件 58 用实测或背景关联的实验，这次仅查背景关联的实验。', ['context-records'], 'context', '仅查背景关联', []),
        ('列出元件 58 用实测或背景关联的实验，这次仅保留背景关联的实验。', ['context-records'], 'context', '仅保留背景关联', []),
        ('List experiments with both direct and context associations for part 58, keep only the directly associated ones.',
         ['direct-records'], 'direct', 'directly associated', []),
        ('只列元件 58 的「直接关联」实验，给出编号和来源。', ['direct-records'], 'direct', None,
         [{'quote': '「直接关联」', 'role': 'filter', 'path': 'action.relationshipKinds', 'source': 'current'}]),
        ('List associated experiments for part 58. Add a column named genetic background records.',
         ['direct-records', 'context-records'], 'all', None, []),
        ('List associated experiments for part 58. Add a column called direct measurements.',
         ['direct-records', 'context-records'], 'all', None, []),
        ('An older note lists links for part 58. Does the catalogue show any experiments connected to it by either a direct measurement or genetic background? Give the IDs and sources if there are matches.',
         ['direct-records', 'context-records'], 'all', 'by either a direct measurement or genetic background', []),
        ('For part 58, are any experiments on file through either kind of link? Count direct measurements and genetic background alike. For each experiment found, give its ID and source.',
         ['direct-records', 'context-records'], 'all', None, []),
        ('完整列出元件 58 的实验编号和来源；只收直接测过它的，排除仅经背景关联的实验。',
         ['direct-records'], 'direct', '只收直接测过它的，排除仅经背景关联的实验',
         [{'quote': '只收直接测过它的，排除仅经背景关联的实验', 'role': 'filter', 'path': 'action.relationshipKinds', 'source': 'current'}]),
    ):
        calls = []
        def upstream_mark(req):
            calls.append((req.url.path, list(req.url.params.multi_items())))
            if req.url.path == '/api/part/view':
                return httpx.Response(200, json={'items': []})
            if req.url.path == '/api/part/detail/58':
                return httpx.Response(200, json={'ID': 58, 'name': 'P58'})
            return scoped_rows(req, {'generation': 'g1'})
        def model_mark(req):
            body = json.loads(req.content)
            schema = json.loads(body['messages'][0]['content'].rsplit(' Return only a JSON object matching this schema: ', 1)[1]).get('title')
            if schema == 'Summary':
                out = dict(summary='Verified experiments.', sourceIds=['part:58', 'experiment:1', 'experiment:3', 'experiment:5'])
            else:
                out = dict(
                    action=dict(tool='part_experiments', target=dict(mode='id', type='part', id='58'),
                                relationshipKinds=exp_kinds),
                    presentation=dict(columns=['experimentId', 'source']),
                    requirements=reqs,
                )
                if quote is not None:
                    out['scopeQuote'] = quote
            return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(out)}, 'finish_reason': 'stop'}]})
        cfg = Settings(_env_file=None, access_mode='shared', scope_confirmed=True, scope_key='fixture',
                       gpcs_url='http://fixture', model_url='http://model/v1', model_name='fixture')
        with TestClient(create_app(cfg, gpcs_transport=httpx.MockTransport(upstream_mark),
                                   model_transport=httpx.MockTransport(model_mark))) as client:
            client.get('/assistant/capabilities')
            resp = client.post('/assistant/query', json=dict(requestId='direct-mark', scopeKey='fixture', message=zh_msg))
        assert resp.status_code == 200, (zh_msg, resp.text)
        assert resp.json()['appliedQuery']['relationshipKinds'] == exp_kinds, zh_msg
        assert [dict(p)['relation'] for path, p in calls if path.endswith('/experiments')] == [exp_rel], zh_msg

    # 2. Row grain alignment: measurements listing (and bare 'with measurements.') accept measurements.
    for measure_msg, m_kinds, m_quote in (
        ('Show all measurements made directly on part 640 with experiment IDs, record IDs, values, units and sources.',
         ['direct-records'], 'directly on part 640'),
        ('List the experiments for part 640 with measurements.',
         ['direct-records', 'context-records'], None),
    ):
        m_proposal = {
            'action': {'tool': 'measurements', 'target': {'mode': 'id', 'type': 'part', 'id': '640'},
                       'relationshipKinds': m_kinds, 'resultRange': 'all'},
            'presentation': {'columns': ['experimentId', 'recordId', 'measurementName', 'value', 'unit', 'source']},
        }
        if m_quote is not None:
            m_proposal['scopeQuote'] = m_quote
        wrong_exp = {**m_proposal, 'action': {**m_proposal['action'], 'tool': 'part_experiments'}}
        client, calls, events = _v2_measurements_client([wrong_exp, m_proposal])
        with client:
            client.get('/assistant/capabilities')
            resp = client.post('/assistant/query', json=dict(requestId='grain-measure', scopeKey='fixture',
                                                             locale='en', message=measure_msg))
        assert resp.status_code == 200, (measure_msg, resp.text)
        assert resp.json()['appliedQuery']['resultKind'] == 'records', measure_msg
        assert len([e for e in events if e['schema'] == 'V2Proposal']) == 2

    # 3. Row grain alignment: experiment-row questions reject measurements tool.
    for exp_msg, exp_kinds, exp_quote in (
        ('Which experiments used part 640? Only include those directly measuring the part.',
         ['direct-records'], 'directly measuring the part'),
        ('List experiments for part 640, excluding measurements made directly on the part.',
         ['context-records'], 'excluding measurements made directly on the part'),
        ('List experiments for part 640 with measurements recorded directly against the part.',
         ['direct-records'], 'recorded directly against the part'),
        ('Show each experiment for part 640, excluding direct measurements.',
         ['context-records'], 'excluding direct measurements'),
        ('List experiments for part 640 with no direct measurements.',
         ['context-records'], 'no direct measurements'),
        ('An older note lists links for part 640. Does the catalogue show any experiments connected to it by either a direct measurement or genetic background? Give the IDs and sources if there are matches.',
         ['direct-records', 'context-records'], 'by either a direct measurement or genetic background'),
        ('For part 640, are any experiments on file through either kind of link? Count direct measurements and genetic background alike. For each experiment found, give its ID and source.',
         ['direct-records', 'context-records'], 'Count direct measurements and genetic background alike'),
    ):
        wrong_measure = {
            'action': {'tool': 'measurements', 'target': {'mode': 'id', 'type': 'part', 'id': '640'},
                       'relationshipKinds': exp_kinds, 'resultRange': 'all'},
            'presentation': {'columns': ['experimentId', 'source']},
            'scopeQuote': exp_quote,
        }
        client, calls, _ = _v2_measurements_client([wrong_measure, wrong_measure])
        with client:
            client.get('/assistant/capabilities')
            resp = client.post('/assistant/query', json=dict(requestId='grain-exp', scopeKey='fixture',
                                                             locale='en', message=exp_msg))
        assert_plan_unverified(resp, 'grain-exp')
        assert all(path == '/api/part/view' for path, _ in calls)

    # 4. Conflicting double exclusion (two-clause and single-clause) refuses with 0 business reads.
    for conflict_msg, conflict_kinds, conflict_quote in (
        ('List experiments for part 640, excluding measurements made directly on the part, excluding background records.',
         ['context-records'], 'excluding measurements made directly on the part'),
        ('List experiments for part 640, excluding both direct and background associations.',
         ['direct-records', 'context-records'], None),
        ('List experiments for part 640, only direct measurements and only background measurements.',
         ['direct-records', 'context-records'], None),
        ('List experiments for part 640. Only directly against part 640. Only background records.',
         ['direct-records', 'context-records'], None),
    ):
        conflict_proposal = {
            'action': {'tool': 'part_experiments', 'target': {'mode': 'id', 'type': 'part', 'id': '640'},
                       'relationshipKinds': conflict_kinds},
            'presentation': {'columns': ['experimentId', 'source']},
        }
        if conflict_quote is not None:
            conflict_proposal['scopeQuote'] = conflict_quote
        client, calls, _ = _v2_measurements_client([conflict_proposal, conflict_proposal])
        with client:
            client.get('/assistant/capabilities')
            resp = client.post('/assistant/query', json=dict(requestId='conflict-excl', scopeKey='fixture',
                                                             locale='en', message=conflict_msg))
        assert resp.status_code == 200 and resp.json()['status'] in ('clarification', 'unsupported'), conflict_msg
        assert not resp.json().get('facts') and not resp.json().get('sources')
        assert all(path == '/api/part/view' for path, _ in calls)


@pytest.mark.parametrize('display,expected', [
    ('Check and give me the experiment IDs with sources if there are matches.', True),
    ('List the individual measurement records with their units and values.', False),
    ('Report the numerical result for each replicate, with the original precision.', False),
    ('What number was recorded for each replicate?', False),
    ('Give me the experiment IDs and the numerical readings for each replicate.', False),
])
def test_direct_measurement_can_describe_why_an_experiment_is_on_the_list(display, expected):
    message = 'Does part 58 occur in any experiment as a direct measurement? ' + display
    client, calls, _ = fixture(override=scoped_rows, kinds=['direct-records'], columns=['experimentId', 'source'],
        requirements=[{'quote': 'part 58', 'role': 'target', 'path': 'action.target.id', 'source': 'current'},
                      {'quote': 'as a direct measurement', 'role': 'filter', 'path': 'action.relationshipKinds',
                       'source': 'current'}])
    with client:
        client.get('/assistant/capabilities')
        response = client.post('/assistant/query', json=dict(requestId='experiment-list', scopeKey='fixture', message=message))
    if not expected:
        assert_plan_unverified(response, 'experiment-list')
        assert all(path == '/api/part/view' for path, _ in calls)
        return
    assert response.status_code == 200, response.text
    result = response.json()
    assert result['status'] == 'answer'
    assert result['display']['columns'] == ['experimentId', 'source']
    assert [row['experimentId'] for row in result['partExperiments']['experiments']] == ['1', '5']
    assert {source['sourceId'] for source in result['sources']} == {'part:58', 'experiment:1', 'experiment:5'}
    assert [(path, dict(params)['relation']) for path, params in calls if path.endswith('/experiments')] == [
        ('/api/part/58/experiments', 'direct'),
    ]


def test_choosing_same_name_part_preserves_measured_or_context_scope():
    target = {'mode': 'name', 'type': 'part', 'value': 'SharedPart'}
    union = ['direct-records', 'context-records']

    def upstream(req, state):
        if req.url.path == '/api/part/view' and 'filter' in req.url.params:
            return httpx.Response(200, json={'items': [{'ID': 57, 'name': 'SharedPart'},
                                                       {'ID': 58, 'name': 'SharedPart'}]})
        if req.url.path in ('/api/part/detail/57', '/api/part/detail/58'):
            return httpx.Response(200, json={'ID': int(req.url.path.rsplit('/', 1)[1]), 'name': 'SharedPart'})
        return scoped_rows(req, state)

    client, calls, state = fixture(override=upstream, proposals=[
        {'target': target, 'relationshipKinds': union},
        {'target': target, 'relationshipKinds': ['context-records']},
    ])
    with client:
        client.get('/assistant/capabilities')
        first = client.post('/assistant/query', json=dict(requestId='first', scopeKey='fixture',
            message='列出元件 SharedPart 用实测或背景关联的实验，有重名先让我选。'))
        assert first.status_code == 200, first.text
        pending = first.json()
        assert pending['status'] == 'clarification'
        assert [item['id'] for item in pending['candidates']] == ['57', '58']
        assert all(not path.endswith('/experiments') for path, _ in calls)
        selected = client.post('/assistant/query', json=dict(requestId='apply', scopeKey='fixture', message='选择元件 58',
            conversationId=pending['conversationId'], selection={'candidateId': pending['candidates'][1]['candidateId']}))
    assert selected.status_code == 200, selected.text
    assert [(path, dict(params)['relation']) for path, params in calls if path.endswith('/experiments')] == [
        ('/api/part/58/experiments', 'all'),
    ]
    answer = selected.json()
    assert answer['appliedQuery']['relationshipKinds'] == union
    assert [row['experimentId'] for row in answer['partExperiments']['experiments']] == ['1', '3', '5']
    assert {source['sourceId'] for source in answer['sources']} == {'part:58', 'experiment:1', 'experiment:3', 'experiment:5'}
    assert state['model_calls'] == 1


def test_both_association_routes_then_narrow_to_the_background_route():
    first = '给元件 58 做一个关联实验编号清单，直接和背景都计入，带来源。'
    narrow = '收窄到遗传背景这一种关联，沿用上面的编号和出处。'
    target = {'mode': 'id', 'type': 'part', 'id': '58'}
    first_plan = {'action': {'tool': 'part_experiments', 'target': target,
                             'relationshipKinds': ['direct-records', 'context-records']},
                  'presentation': {'columns': ['experimentId', 'source']},
                  'requirements': [{'quote': '元件 58', 'role': 'target', 'path': 'action.target.id', 'source': 'current'},
                                   {'quote': '直接和背景都计入', 'role': 'filter', 'path': 'action.relationshipKinds'}]}
    revised = {'continuation': 'revision', 'basis': 'last',
               'action': {'tool': 'part_experiments', 'target': target, 'relationshipKinds': ['context-records']},
               'requirements': [{'quote': '遗传背景这一种关联', 'role': 'filter', 'path': 'action.relationshipKinds'}]}
    actual = []
    corrections = []

    def lookup(req):
        if req.url.path == '/api/part/58/experiments':
            actual.append(req.url.params['relation'])
            return scoped_rows(req, {'generation': 'g1'})
        return part_and_experiment(req)

    def propose(payload):
        if payload.get('validationErrors'):
            corrections.append(payload['validationErrors'])
            return {'changes': []}
        return first_plan if payload['message'] == first else revised

    with scenario_client({first: propose, narrow: propose}, lookup) as client:
        client.get('/assistant/capabilities')
        previous = ask(client, 'both', first)
        answer = ask(client, 'background', narrow, previous)
    assert corrections == []
    assert actual == ['all', 'context']
    assert [row['experimentId'] for row in previous['partExperiments']['experiments']] == ['1', '3', '5']
    assert [row['experimentId'] for row in answer['partExperiments']['experiments']] == ['3']
    assert answer['display']['columns'] == ['experimentId', 'source']
    assert {source['sourceId'] for source in answer['sources']} == {'part:58', 'experiment:3'}


@pytest.mark.parametrize('message, relation, expected, first_kinds, fixed_kinds', [
    ('哪些实验的测量记录直接引用了元件 58？列出完整的实验编号和来源。',
     'direct', ['1', '5'], ['direct-records', 'context-records'], ['direct-records']),
    ('只列出元件 58 经遗传背景关联的实验编号和来源。',
     'context', ['3'], ['direct-records', 'context-records'], ['context-records']),
    ('直接列出元件 58 的关联实验，附关系列。格式示例“只列直接关联”。',
     'all', ['1', '3', '5'], ['direct-records'], ['direct-records', 'context-records']),
    ('列出元件 58 的关联实验，直接关联和经遗传背景关联两类都包括。',
     'all', ['1', '3', '5'], ['context-records'], ['direct-records', 'context-records']),
    ('List experiments with both direct and context associations for part 58.',
     'all', ['1', '3', '5'], ['context-records'], ['direct-records', 'context-records']),
    ('List experiments for part 58 with both direct and context associations. Include experiment IDs and sources.',
     'all', ['1', '3', '5'], ['context-records'], ['direct-records', 'context-records']),
    ('List all experiments associated with part 58, counting both measurement and genetic context. Give IDs and sources.',
     'all', ['1', '3', '5'], ['direct-records'], ['direct-records', 'context-records']),
    ('List experiments associated with part 58. Count direct associations. Do not count both measurement and genetic context.',
     'direct', ['1', '5'], ['direct-records', 'context-records'], ['direct-records']),
    ('List all experiments associated with part 58. Keep the whole list and label the genetic-context matches.',
     'all', ['1', '3', '5'], ['context-records'], ['direct-records', 'context-records']),
    ('List all experiments associated with part 58. Add a column named genetic-context matches.',
     'all', ['1', '3', '5'], ['context-records'], ['direct-records', 'context-records']),
    ('List experiments with both genetic-context and direct associations for part 58.',
     'all', ['1', '3', '5'], ['direct-records'], ['direct-records', 'context-records']),
    ('列出元件 58 的直接和遗传背景关联实验。',
     'all', ['1', '3', '5'], ['context-records'], ['direct-records', 'context-records']),
    ('List only the experiments directly associated with part 58.',
     'direct', ['1', '5'], ['direct-records', 'context-records'], ['direct-records']),
    ('For part 58, do any experiments have a context-only link to it? Give experiment IDs and sources, if any.',
     'context', ['3'], ['direct-records', 'context-records'], ['context-records']),
    ('List experiments for part 58. Exclude experiments with a context-only link.',
     'direct', ['1', '5'], ['context-records'], ['direct-records']),
    ('List experiments for part 58. Include both direct and context-only links.',
     'all', ['1', '3', '5'], ['context-records'], ['direct-records', 'context-records']),
    ('List all experiments that used part 58. Use context-only link as the column header.',
     'all', ['1', '3', '5'], ['context-records'], ['direct-records', 'context-records']),
    ('List only experiments associated through genetic context with part 58.',
     'context', ['3'], ['direct-records', 'context-records'], ['context-records']),
    pytest.param('My part number is 58. I only want experiments related through its genetic background. Give IDs and sources.',
                 'context', ['3'], ['context-records'], ['context-records'], id='part-number-background'),
    pytest.param('My part number is 58. Exclude experiments related through its genetic background.',
                 'direct', ['1', '5'], ['context-records'], ['direct-records'], id='exclude-background'),
    pytest.param('My part number is 58. List its experiments. Use through its genetic background as the column heading.',
                 'all', ['1', '3', '5'], ['context-records'], ['direct-records', 'context-records'],
                 id='background-column-heading'),
    ('Which experiments are linked to part #58 solely through a biological background? Give IDs.',
     'context', ['3'], ['direct-records', 'context-records'], ['context-records']),
    ('Which experiments have records that directly name part 58? Give the experiment IDs.',
     'direct', ['1', '5'], ['direct-records', 'context-records'], ['direct-records']),
    ('Which experiments directly use part 58? Give the experiment IDs.',
     'direct', ['1', '5'], ['direct-records'], ['direct-records']),
    ('For part 58, which experiments directly use it? Give the experiment IDs.',
     'direct', ['1', '5'], ['direct-records'], ['direct-records']),
    pytest.param('For part 58 I am only counting experiments with direct measurement links. Give IDs and sources.',
                 'direct', ['1', '5'], ['direct-records'], ['direct-records'], id='part-topic-counts-links'),
    pytest.param('请把元件 58 涉及的实验按编号列一份：直接测量或遗传背景任一关联都算。带名称、关联类型与出处。',
                 'all', ['1', '3', '5'], ['direct-records'], ['direct-records', 'context-records'], id='inclusive-relations'),
    pytest.param('列出元件 58 经背景关联或者实测引用的实验，给编号和来源。',
                 'all', ['1', '3', '5'], ['context-records'], ['direct-records', 'context-records'], id='coordinated-routes'),
    pytest.param('只列元件 58 的直接关联实验，表头写成直接和背景都计入。',
                 'direct', ['1', '5'], ['direct-records'], ['direct-records'], id='counted-routes-as-heading'),
    pytest.param('只列元件 58 的直接关联实验，表头写成实测或背景关联。',
                 'direct', ['1', '5'], ['direct-records'], ['direct-records'], id='coordinated-routes-header'),
    pytest.param('只列元件 58 的背景关联实验，把实测或背景关联作为列名。',
                 'context', ['3'], ['direct-records', 'context-records'], ['context-records'],
                 id='coordinated-routes-preposed-header'),
    pytest.param('只列元件 58 的背景关联实验，表头为实测或背景关联。',
                 'context', ['3'], ['direct-records', 'context-records'], ['context-records'],
                 id='coordinated-routes-header-value'),
    pytest.param('列出元件 58 用实测或背景关联的实验，这次只要背景关联的实验。',
                 'context', ['3'], ['direct-records', 'context-records'], ['context-records'],
                 id='coordinated-routes-with-restriction'),
    pytest.param('列出元件 58 用实测或背景关联的实验，这次只查背景关联的实验。',
                 'context', ['3'], ['direct-records', 'context-records'], ['context-records'],
                 id='coordinated-routes-with-lookup-restriction'),
    pytest.param('列出元件 58 用实测或背景关联的实验，不要只保留背景关联。',
                 'all', ['1', '3', '5'], ['context-records'], ['direct-records', 'context-records'],
                 id='coordinated-routes-negated-restriction'),
    pytest.param('List experiments with both direct and context associations for part 58, not only context associations.',
                 'all', ['1', '3', '5'], ['context-records'], ['direct-records', 'context-records'],
                 id='not-only-one-route'),
    pytest.param('帮我确认元件 58 有没有只从遗传背景查得到的关联实验。以背景关系查询，给编号和出处。',
                 'context', ['3'], ['context-records'], ['context-records'], id='background-as-search-route'),
    pytest.param('列出元件 58 的所有关联实验，表头写成以背景关系查询。',
                 'all', ['1', '3', '5'], ['context-records'], ['direct-records', 'context-records'],
                 id='background-route-header'),
    pytest.param('只列元件 58 的直接关联实验，表头写成直接测量或遗传背景任一关联都算。',
                 'direct', ['1', '5'], ['direct-records', 'context-records'], ['direct-records'],
                 id='union-relation-header'),
    pytest.param('列出元件 58 的关联实验，不以背景关系查询。',
                 'direct', ['1', '5'], ['context-records'], ['direct-records'], id='exclude-background-route'),
    ('For part 58, list the associated experiments. Directly use the part name as the table heading.',
     'all', ['1', '3', '5'], ['direct-records'], ['direct-records', 'context-records']),
    ("Which of the associated experiments don't directly use part 58?",
     'context', ['3'], ['direct-records'], ['context-records']),
    ('列出元件 58 的关联实验，标明直接还是背景关联。',
     'all', ['1', '3', '5'], ['context-records'], ['direct-records', 'context-records']),
    ('列出元件 58 的关联实验，加一列标注是否直接关联。',
     'all', ['1', '3', '5'], ['direct-records'], ['direct-records', 'context-records']),
    ('List associated experiments for part 58. Add a column indicating whether each has a direct association.',
     'all', ['1', '3', '5'], ['direct-records'], ['direct-records', 'context-records']),
    pytest.param('List associated experiments for part 58, with a column named directly measures the part.',
                 'all', ['1', '3', '5'], ['direct-records'], ['direct-records', 'context-records'],
                 id='direct-measure-as-column-name'),
    pytest.param('List associated experiments for part 58. Use directly measures the part as the column label.',
                 'all', ['1', '3', '5'], ['direct-records'], ['direct-records', 'context-records'],
                 id='direct-measure-as-column-label'),
    pytest.param('List the associated experiments for part 58. Exclude experiments that directly measure the part.',
                 'context', ['3'], ['context-records'], ['context-records'], id='exclude-direct-measure'),
    pytest.param('List the associated experiments for part 58. Exclude experiments that measure the part directly.',
                 'context', ['3'], ['direct-records'], ['context-records'], id='repair-excluded-direct-measure'),
    ('List experiments for part 58. Add a column showing whether each is linked through genetic context and keep only the directly associated ones.',
     'direct', ['1', '5'], ['direct-records', 'context-records'], ['direct-records']),
    ('List the experiments for part 58, with experiment IDs and sources.',
     'all', ['1', '3', '5'], ['direct-records'], ['direct-records', 'context-records']),
    ('元件ID58在哪个实验里用过？',
     'all', ['1', '3', '5'], ['direct-records'], ['direct-records', 'context-records']),
    ('58号元件在哪些实验用过？',
     'all', ['1', '3', '5'], ['direct-records'], ['direct-records', 'context-records']),
    ('使用编号 58 这个元件的实验有哪些？只算测量记录中的直接引用。',
     'direct', ['1', '5'], ['direct-records'], ['direct-records']),
    ('哪些实验的测量记录里直接标了元件 58？列全并附出处。',
     'direct', ['1', '5'], ['direct-records'], ['direct-records']),
    ('元件 58 直接涉及多少项实验？按实验去重，列全编号并给我出处。',
     'direct', ['1', '5'], ['direct-records'], ['direct-records']),
    ('哪些实验直接涉及元件 58？给出处。',
     'direct', ['1', '5'], ['direct-records', 'context-records'], ['direct-records']),
    ('查元件 58 的所有关联实验，把“直接涉及多少项实验”用作表头。',
     'all', ['1', '3', '5'], ['direct-records', 'context-records'], ['direct-records', 'context-records']),
    ('查元件 58 的所有关联实验，每项注明是否直接涉及该元件。',
     'all', ['1', '3', '5'], ['direct-records', 'context-records'], ['direct-records', 'context-records']),
    ('查元件 58 的所有关联实验，注明每项是否直接涉及该元件。',
     'all', ['1', '3', '5'], ['direct-records'], ['direct-records', 'context-records']),
    ('查元件 58 的所有关联实验，表头写成直接涉及多少项实验。',
     'all', ['1', '3', '5'], ['direct-records', 'context-records'], ['direct-records', 'context-records']),
    ('查元件 58 的关联实验，直接标出元件和实验的名称。',
     'all', ['1', '3', '5'], ['direct-records', 'context-records'], ['direct-records', 'context-records']),
    ('直接标记元件 58 的实验编号有哪些？',
     'direct', ['1', '5'], ['direct-records', 'context-records'], ['direct-records']),
    ('列出直接标记了元件 58 的实验名称和编号。',
     'direct', ['1', '5'], ['direct-records', 'context-records'], ['direct-records']),
    ('查元件58的关联实验，在表格中直接标记元件名称和实验名称。',
     'all', ['1', '3', '5'], ['direct-records'], ['direct-records', 'context-records']),
    ('元件58的关联实验中，哪些没有直接标记这个元件？',
     'context', ['3'], ['direct-records'], ['context-records']),
    ('元件 58 有没有直接关联的实验？',
     'direct', ['1', '5'], ['context-records'], ['direct-records']),
    ('请把 58 号元件关联的实验直接列出来，每项标清是直接还是背景关联，附来源。',
     'all', ['1', '3', '5'], ['direct-records', 'context-records'], ['direct-records', 'context-records']),
    ('只列元件 58 的「直接关联」实验，给出编号和来源。',
     'direct', ['1', '5'], ['direct-records', 'context-records'], ['direct-records']),
    ('List only the "context-associated" experiments for part 58.',
     'context', ['3'], ['direct-records', 'context-records'], ['context-records']),
    ('List the experiments for part 58, with a "direct association" column.',
     'all', ['1', '3', '5'], ['direct-records'], ['direct-records', 'context-records']),
    ('List experiments associated with part 58. Omit the genetic background associations column.',
     'all', ['1', '3', '5'], ['direct-records', 'context-records'], ['direct-records', 'context-records']),
    ('List experiments associated with part 58. Add a column named genetic background associations.',
     'all', ['1', '3', '5'], ['direct-records', 'context-records'], ['direct-records', 'context-records']),
    ('List experiments associated with part 58. Add a column named background records.',
     'all', ['1', '3', '5'], ['direct-records', 'context-records'], ['direct-records', 'context-records']),
    ('List experiments associated with part 58. Omit the background links column.',
     'all', ['1', '3', '5'], ['direct-records', 'context-records'], ['direct-records', 'context-records']),
])
def test_original_relation_restriction_repairs_plan_before_experiment_summary(
        message, relation, expected, first_kinds, fixed_kinds):
    client, calls, state = fixture(override=scoped_rows,
                                   proposals=[{'relationshipKinds': first_kinds}, {'relationshipKinds': fixed_kinds}])
    with client:
        client.get('/assistant/capabilities')
        response = client.post('/assistant/query', json=dict(requestId='first', scopeKey='fixture', message=message))
    assert response.status_code == 200, response.text
    answer = response.json()
    assert answer['status'] == 'answer'
    assert [row['experimentId'] for row in answer['partExperiments']['experiments']] == expected
    assert {source['sourceId'] for source in answer['sources']} == {'part:58', *(f'experiment:{i}' for i in expected)}
    assert answer['partExperiments']['coverage']['total'] == len(expected)
    assert answer['appliedQuery']['relationshipKinds'] == fixed_kinds
    assert answer['appliedQuery']['resultKind'] == 'experiments'
    assert [dict(params)['relation'] for path, params in calls if path.endswith('/experiments')] == [relation]
    assert state['model_calls'] == (1 if first_kinds == fixed_kinds else 2)
    assert not any(path.endswith('/relationships') or '/experiment/detail/' in path for path, _ in calls)


def test_negating_both_relationships_without_choosing_one_waits_for_scope():
    message = 'List experiments associated with part 58. Do not count both measurement and genetic context.'
    client, calls, _ = fixture(override=scoped_rows)
    with client:
        client.get('/assistant/capabilities')
        response = client.post('/assistant/query', json=dict(requestId='scope', scopeKey='fixture', message=message))
    assert response.status_code == 200, response.text
    assert response.json()['status'] == 'clarification'
    assert response.json()['sources'] == []
    assert all(path == '/api/part/view' for path, _ in calls)


@pytest.mark.parametrize('repair', [
    {'relationshipKinds': ['direct-records', 'context-records']},
    {'relationshipKinds': ['direct-records'], 'target': {'mode': 'id', 'type': 'part', 'id': '12'}},
])
def test_relation_repair_cannot_drop_restriction_or_change_explicit_part(repair):
    def upstream(req, state):
        if req.url.path == '/api/part/detail/12':
            return httpx.Response(200, json={'ID': 12, 'name': 'Other part'})
        if req.url.path.endswith('/experiments'):
            return httpx.Response(404, json={'detail': {'code': 'object_not_found'}})

    client, calls, state = fixture(override=upstream, proposals=[
        {'tool': 'object_details'}, {'tool': 'part_experiments', **repair}])
    with client:
        client.get('/assistant/capabilities')
        response = client.post('/assistant/query', json=dict(requestId='first', scopeKey='fixture',
            message='请列出元件 58 的直接关联实验编号和来源。当前页是元件 12。'))
    assert_plan_unverified(response, 'first')
    assert all(path == '/api/part/view' for path, _ in calls)
    assert state['model_calls'] == 2


@pytest.mark.parametrize('message', [
    'List experiment 7 details for part 58.',
    'Show experiment 7 details. The current page lists experiments for part 58.',
])
def test_part_mention_does_not_change_an_explicit_experiment_detail_request(message):
    def upstream(req, state):
        if req.url.path == '/api/experiment/detail/7':
            return httpx.Response(200, json={'ID': 7, 'name': 'E7', 'records': []})

    client, calls, _ = fixture(override=upstream, proposals=[
        {'tool': 'object_details', 'target': {'mode': 'id', 'type': 'experiment', 'id': '7'}, 'fields': ['name']}])
    with client:
        client.get('/assistant/capabilities')
        answer = client.post('/assistant/query', json=dict(requestId='first', scopeKey='fixture', message=message)).json()
    assert answer['status'] == 'answer'
    assert [source['sourceId'] for source in answer['sources']] == ['experiment:7']
    assert all(not path.endswith('/experiments') for path, _ in calls)


def test_legacy_context_only_list_cannot_establish_exclusive_experiment_scope():
    def upstream(req, state):
        if req.url.path.endswith('/experiments'):
            return httpx.Response(404, json={'detail': 'Not Found'})
        if req.url.path.endswith('/relationships'):
            return httpx.Response(200, json=dict(entityType='part', entityID=58, kind='context-records',
                indexVersion='v1', partial=False, items=[], pagination=dict(page=1, pageSize=20, total=0, hasMore=False)))

    client, calls, _ = fixture(override=upstream, kinds=['context-records'])
    with client:
        client.get('/assistant/capabilities')
        response = client.post('/assistant/query', json=dict(requestId='first', scopeKey='fixture',
            message='元件 58 仅经遗传背景关联的实验有哪些？全部编号和来源。'))
    assert response.status_code == 200, response.text
    answer = response.json()
    assert answer['status'] == 'clarification'
    assert '排除直接关联' in answer['summary']
    assert answer['sources'] == answer['facts'] == []
    assert answer['appliedQuery'] is None
    assert answer['partExperiments'] is None
    assert all(not path.endswith('/relationships') for path, _ in calls)


@pytest.mark.parametrize('total', [0, 151])
def test_direct_scope_survives_empty_result_or_continuation(total):
    def upstream(req, state):
        if req.url.path != '/api/part/58/experiments':
            return None
        start = int(req.url.params.get('cursor', '0'))
        rows = [dict(experimentId=i, name=f'E{i}', relation='direct', methodId=None, methodName=None,
                     methodState='unregistered', methodSourceState='null', missing=[],
                     evidence=dict(recordId='r', recordIndex=0, contextId=None))
                for i in range(start+1, min(start+50, total)+1)]
        more = start+50 < total
        return httpx.Response(200, json=dict(partId=58, generation='g1', items=rows, total=total,
            counts=dict(directExperiments=total, contextExperiments=3, allExperiments=total+3),
            partial=False, hasMore=more, nextCursor=str(start+50) if more else None))

    client, calls, state = fixture(total, override=upstream, kinds=['direct-records'])
    with client:
        client.get('/assistant/capabilities')
        first = client.post('/assistant/query', json=dict(requestId='first', scopeKey='fixture',
            message='List only the experiments directly associated with part 58. Include IDs and sources.')).json()
        assert first['appliedQuery']['relationshipKinds'] == ['direct-records']
        assert first['partExperiments']['coverage']['total'] == total
        if total:
            assert first['status'] == 'partial'
            second = client.post('/assistant/query', json=dict(requestId='next', scopeKey='fixture', message='Next page.',
                conversationId=first['conversationId'], pageCursor=first['partExperiments']['coverage']['nextCursor'])).json()
            assert second['status'] == 'answer'
            assert [row['experimentId'] for row in second['partExperiments']['experiments']] == ['151']
            assert second['appliedQuery']['relationshipKinds'] == ['direct-records']
        else:
            assert first['status'] == 'empty'
            assert first['partExperiments']['experiments'] == []
    assert {dict(params)['relation'] for path, params in calls if path.endswith('/experiments')} == {'direct'}
    assert state['model_calls'] == 1


def test_summary_lists_105_experiments_and_retries_without_full_details():
    client,calls,state=fixture()
    with client:
        client.get('/assistant/capabilities')
        body=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过')
        first=client.post('/assistant/query',json=body)
        assert first.status_code==200,first.text
        answer=first.json()
        assert len(answer['partExperiments']['experiments'])==105
        assert answer['partExperiments']['coverage']['complete']
        assert len([p for p,_ in calls if p.endswith('/experiments')])==3
        assert len(answer['sourceEvidence'])==105
        assert state['model_calls']==1
        retry=client.post('/assistant/query',json=body)
        assert retry.status_code==200,retry.text
        assert len([p for p,_ in calls if p.endswith('/summaries')])==3
        state['generation']='g2'
        changed=client.post('/assistant/query',json=body)
        assert changed.status_code==409 and changed.json()['code']=='source_changed'
        history=client.get('/assistant/conversations/'+answer['conversationId'],params={'scopeKey':'fixture'})
        assert history.status_code==200,history.text
        assert len(history.json()['turns'])==1
        assert history.json()['turns'][0]['answer']['sourceEvidence'][0]['generation']=='g1'


def test_more_than_150_results_continue_without_another_model_plan():
    client,calls,state=fixture(151)
    with client:
        client.get('/assistant/capabilities')
        body=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过')
        first=client.post('/assistant/query',json=body).json()
        assert len(first['partExperiments']['experiments'])==150
        assert first['status']=='partial'
        cursor=first['partExperiments']['coverage']['nextCursor']
        second=client.post('/assistant/query',json=dict(body,requestId='next',conversationId=first['conversationId'],pageCursor=cursor)).json()
        assert [row['experimentId'] for row in second['partExperiments']['experiments']]==['151']
        assert second['partExperiments']['coverage']['complete']
        assert second['partExperiments']['queryId']==first['partExperiments']['queryId']
        assert state['model_calls']==1


def test_changed_source_in_english_requires_a_new_query():
    client,calls,state=fixture(1)
    with client:
        client.get('/assistant/capabilities')
        body=dict(requestId='first',scopeKey='fixture',message='Which experiments used part 58?',locale='en')
        assert client.post('/assistant/query',json=body).status_code==200
        state['generation']='g2'
        changed=client.post('/assistant/query',json=body)
        assert changed.status_code==409
        assert changed.json()['code']=='source_changed'
        assert 'new query' in changed.json()['message']


@pytest.mark.parametrize('status,payload',[(503,{'detail':{'code':'association_summary_unavailable'}}),(404,{'detail':{'code':'object_not_found'}}),(404,{'detail':'Unexpected'}),(409,{'detail':{'code':'source_changed'}}),(401,{}),(403,{})])
def test_business_failures_never_fall_back_to_record_scanning(status,payload):
    def override(req,state):
        if req.url.path.endswith('/experiments'):return httpx.Response(status,json=payload)
    client,calls,state=fixture(override=override)
    with client:
        client.get('/assistant/capabilities')
        response=client.post('/assistant/query',json=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过'))
        assert not any(path.endswith('/relationships') for path,_ in calls)
        if status==404 and isinstance(payload['detail'],dict):
            assert response.status_code==200 and response.json()['status']=='empty'
        else:
            assert response.status_code in (401,403,409,502,503)
            assert 'sources' not in response.json()


@pytest.mark.parametrize('bad_ids',[[1,2],[1,1],[1,3],[2,1]])
def test_cached_batch_rejects_missing_extra_duplicate_or_unsorted_identity(bad_ids):
    def override(req,state):
        if req.url.path.endswith('/summaries'):return httpx.Response(200,json=dict(generation='g1',items=[dict(ID=i,name='x',recordCount=1) for i in bad_ids]))
    client,calls,state=fixture(3,override)
    with client:
        client.get('/assistant/capabilities')
        body=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过')
        assert client.post('/assistant/query',json=body).status_code==200
        retry=client.post('/assistant/query',json=body)
        assert retry.status_code==502
        assert 'sources' not in retry.json()


def test_history_survives_restart_and_uses_summary_access(tmp_path):
    location=tmp_path/'history.sqlite3'
    first,calls,state=fixture(history_path=location)
    with first:
        first.get('/assistant/capabilities')
        answer=first.post('/assistant/query',json=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过')).json()
        cookies=dict(first.cookies)
    second,calls,state=fixture(history_path=location)
    with second:
        second.cookies.update(cookies)
        response=second.get('/assistant/conversations/'+answer['conversationId'],params={'scopeKey':'fixture'})
        assert response.status_code==200,response.text
        assert response.json()['resumable'] is False
        assert len(response.json()['turns'][0]['answer']['sourceEvidence'])==105
        assert len([p for p,_ in calls if p.endswith('/summaries')])==3


@pytest.mark.parametrize('status',[401,403,404,503])
def test_later_batch_failure_releases_no_cached_answer(status):
    def override(req,state):
        if req.url.path.endswith('/summaries') and '51' in req.url.params.get_list('ID'):
            return httpx.Response(status,json={'detail':{'code':'object_not_found'}})
    client,calls,state=fixture(105,override)
    with client:
        client.get('/assistant/capabilities')
        body=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过')
        assert client.post('/assistant/query',json=body).status_code==200
        retry=client.post('/assistant/query',json=body)
        assert retry.status_code>=400
        assert 'sources' not in retry.json()


def test_generation_change_mid_pages_discards_partial_list():
    def override(req,state):
        if req.url.path.endswith('/experiments') and req.url.params.get('cursor'):
            state['generation']='g2'
    client,calls,state=fixture(105,override)
    with client:
        client.get('/assistant/capabilities')
        response=client.post('/assistant/query',json=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过'))
        assert response.status_code==409
        assert 'sources' not in response.json()


def test_history_mixed_record_evidence_uses_strict_detail(tmp_path):
    def override(req,state):
        if req.url.path=='/api/experiment/detail/1':
            return httpx.Response(403)
    client,calls,state=fixture(1,override,history_path=tmp_path/'mixed.sqlite3')
    with client:
        client.get('/assistant/capabilities')
        answer=client.post('/assistant/query',json=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过')).json()
        # A legacy archived answer for the same entity is a stricter evidence consumer.
        history=History(Settings(_env_file=None,history_path=tmp_path/'mixed.sqlite3'))
        old=Answer.model_validate(dict(answer,requestId='old',sourceEvidence=None))
        history.append(client.cookies['gpcs_assistant_browser'],Query(requestId='old',scopeKey='fixture',message='legacy',conversationId=answer['conversationId']),old)
        response=client.get('/assistant/conversations/'+answer['conversationId'],params={'scopeKey':'fixture'})
        assert response.status_code==403
        assert any(path=='/api/experiment/detail/1' for path,_ in calls)
        assert not any(path.endswith('/summaries') for path,_ in calls)


@pytest.mark.parametrize('status,payload',[(404,{'detail':'Not Found'}),(501,{'detail':'Not Implemented'})])
def test_only_explicit_unregistered_route_uses_legacy_records(status,payload):
    def override(req,state):
        if req.url.path.endswith('/experiments'):return httpx.Response(status,json=payload)
        if req.url.path.endswith('/relationships'):
            kind=req.url.params['kind']
            return httpx.Response(200,json=dict(entityType='part',entityID=58,kind=kind,indexVersion='v1',partial=False,items=[],pagination=dict(page=1,pageSize=20,total=0,hasMore=False)))
    client,calls,state=fixture(override=override)
    with client:
        client.get('/assistant/capabilities')
        response=client.post('/assistant/query',json=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过'))
        assert response.status_code==200,response.text
        assert response.json()['status']=='empty'
        assert len([p for p,_ in calls if p.endswith('/relationships')])==2
        assert response.json()['sourceEvidence'] is None


def test_summary_method_zero_remains_zero_without_method_link():
    def override(req,state):
        if req.url.path.endswith('/experiments'):
            item=dict(experimentId=1,name='exp1',relation='direct',methodId=0,methodName=None,methodState='unknown',methodSourceState='zero',evidence=dict(recordId=None,recordIndex=0,contextId=None),missing=[])
            return httpx.Response(200,json=dict(partId=58,generation='g1',items=[item],total=1,counts=dict(directExperiments=1,contextExperiments=0,allExperiments=1),partial=False,hasMore=False,nextCursor=None))
    client,calls,state=fixture(1,override)
    with client:
        client.get('/assistant/capabilities')
        answer=client.post('/assistant/query',json=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过')).json()
        assert answer['partExperiments']['experiments'][0]['methodId']=='0'
        assert all(source['entityType']!='method' for source in answer['sources'])
        assert any(note['code']=='method_zero_sentinel' for note in answer['notices'])


def test_later_summary_batch_generation_change_rejects_history():
    def override(req,state):
        if req.url.path.endswith('/summaries') and '51' in req.url.params.get_list('ID'):
            state['generation']='g2'
    client,calls,state=fixture(105,override)
    with client:
        client.get('/assistant/capabilities')
        answer=client.post('/assistant/query',json=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过')).json()
        history=client.get('/assistant/conversations/'+answer['conversationId'],params={'scopeKey':'fixture'})
        assert history.status_code==409
        assert 'turns' not in history.json()


def test_failed_continuation_preserves_token_for_retry_with_new_request_id():
    def override(req,state):
        if req.url.path.endswith('/experiments') and req.url.params.get('cursor')=='150' and state.get('fail'):
            return httpx.Response(503,json={'detail':{'code':'association_summary_unavailable'}})
    client,calls,state=fixture(151,override)
    with client:
        client.get('/assistant/capabilities')
        body=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过')
        answer=client.post('/assistant/query',json=body).json()
        follow=dict(body,requestId='next',conversationId=answer['conversationId'],pageCursor=answer['partExperiments']['coverage']['nextCursor'])
        state['fail']=True
        assert client.post('/assistant/query',json=follow).status_code==503
        state['fail']=False
        result=client.post('/assistant/query',json=dict(follow,requestId='retry')).json()
        assert result['partExperiments']['coverage']['complete']
        assert [row['experimentId'] for row in result['partExperiments']['experiments']]==['151']


def test_empty_summary_cached_retry_checks_generation():
    client,calls,state=fixture(0)
    with client:
        client.get('/assistant/capabilities')
        body=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过')
        first=client.post('/assistant/query',json=body)
        assert first.status_code==200 and first.json()['status']=='empty'
        state['generation']='g2'
        retry=client.post('/assistant/query',json=body)
        assert retry.status_code==409 and retry.json()['code']=='source_changed'


def test_read_but_indeterminate_method_state_is_not_budget_unread():
    def override(req,state):
        if req.url.path.endswith('/experiments'):
            item=dict(experimentId=1,name='exp1',relation='direct',methodId=None,methodName=None,methodState='unknown',methodSourceState='unknown',evidence=dict(recordId=None,recordIndex=0,contextId=None),missing=[])
            return httpx.Response(200,json=dict(partId=58,generation='g1',items=[item],total=1,counts=dict(directExperiments=1,contextExperiments=0,allExperiments=1),partial=False,hasMore=False,nextCursor=None))
    client,calls,state=fixture(1,override,columns=['experimentId','methodId','source'])
    with client:
        client.get('/assistant/capabilities')
        response=client.post('/assistant/query',json=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过，列出方法编号'))
        assert response.status_code==200,response.text
        issues=response.json()['display']['columnIssues']
        assert issues[0]['state']=='unknown'


def test_duplicate_relation_kind_does_not_expand_direct_query():
    client,calls,state=fixture(kinds=['direct-records','direct-records'])
    with client:
        client.get('/assistant/capabilities')
        response=client.post('/assistant/query',json=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过'))
        assert response.status_code==422,response.text
        assert not any(path.endswith('/experiments') for path,_ in calls)


def test_unknown_output_column_does_not_block_supported_association_list():
    client,calls,state=fixture(1,columns=['experimentId','DOI','source'])
    with client:
        client.get('/assistant/capabilities')
        response=client.post('/assistant/query',json=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过，附DOI与来源'))
        assert response.status_code==200,response.text
        assert response.json()['status']=='answer'
        assert response.json()['display']['unavailableColumns']==['DOI']
        assert state['model_calls']==1


def test_irrelevant_experiment_page_context_uses_summary_access_for_history():
    client,calls,state=fixture()
    with client:
        client.get('/assistant/capabilities')
        body=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过',pageObject={'type':'experiment','id':'1'})
        answer=client.post('/assistant/query',json=body).json()
        response=client.get('/assistant/conversations/'+answer['conversationId'],params={'scopeKey':'fixture'})
        assert response.status_code==200,response.text
        assert not any('/experiment/detail/' in path for path,_ in calls)
        assert len([path for path,_ in calls if path.endswith('/summaries')])==3


@pytest.mark.parametrize('total',[0,2])
def test_page_only_experiment_history_and_cached_retry_keep_access_checks(total):
    def override(req,state):
        if req.url.path.endswith('/summaries') and '87' in req.url.params.get_list('ID') and state.get('deny_page'):
            return httpx.Response(403)
    client,calls,state=fixture(total,override)
    with client:
        client.get('/assistant/capabilities')
        body=dict(requestId='first',scopeKey='fixture',message='元件58在哪些实验里用过',pageObject={'type':'experiment','id':'87'})
        first=client.post('/assistant/query',json=body)
        assert first.status_code==200,first.text
        answer=first.json()
        assert not any(source['entityId']=='87' for source in answer['sources'])
        path='/assistant/conversations/'+answer['conversationId']
        assert client.get(path,params={'scopeKey':'fixture'}).status_code==200
        assert client.post('/assistant/query',json=body).status_code==200
        assert any(path.endswith('/summaries') and ('ID','87') in params for path,params in calls)
        state['deny_page']=True
        denied=client.get(path,params={'scopeKey':'fixture'})
        assert denied.status_code==403
        assert 'turns' not in denied.json()
