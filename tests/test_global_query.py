from ModelReplies import model_content
from QueryErrors import expect_plan_unverified
from LegacyPlanning import association_identities
import json
import sqlite3

import httpx
import pytest
from fastapi.testclient import TestClient

from assistant.App import create_app
from test_query import ask, configured


def catalog_fixture(request):
    path = request.url.path
    if path.startswith('/api/part/') and path.endswith('/experiments'):
        return httpx.Response(404, json={'detail':'Not Found'})
    if path == '/api/part/view':
        name_filter = request.url.params.get('filter')
        if name_filter is None:
            return httpx.Response(200, json={'items': []})
        assert name_filter.casefold() == 'name#bcd8'
        return httpx.Response(200, json={
            'items': [{'ID': 32, 'name': 'BCD8'}],
            'pagination': {'itemCount': 1530, 'pageCount': 77, 'pageIndex': 1},
        })
    if path == '/api/experiment/view':
        rows = [{'ID': 7, 'name': 'Verified experiment'}] if request.url.params['filter'] == 'name#Verified experiment' else []
        return httpx.Response(200, json={'items': rows})
    if path == '/api/part/detail/1211':
        return httpx.Response(200, json={
            'ID': 1211, 'name': 'Fixture coding part', 'functionality': 'CDS', 'sequence': 'ACTG',
            'strengthSummary': {'version': 1, 'selectionOutcome': 'display-default',
                                'measurement': {'measure': {'value': 0, 'unit': 'RPU'}}},
        })
    if path == '/api/part/detail/32':
        return httpx.Response(200, json={'ID': 32, 'name': 'BCD8', 'functionality': 'RBS', 'sequence': 'ACC'})
    if path == '/api/part/detail/999':
        return httpx.Response(404)
    if path == '/api/part/32/relationships':
        kind = request.url.params['kind']
        rows = [{'experimentID': 7, 'recordID': 'r-zero', 'partIDs': [32]}] if kind == 'direct-records' else []
        return httpx.Response(200, json={
            'entityType': 'part', 'entityID': 32, 'kind': kind, 'indexVersion': 'fixture', 'partial': False,
            'items': rows, 'pagination': {'page': 1, 'pageSize': int(request.url.params['pageSize']),
                                          'total': len(rows), 'hasMore': False},
        })
    if path == '/api/experiment/detail/7':
        return httpx.Response(200, json={
            'ID': 7, 'name': 'Verified experiment', 'globalEnvironment': [{'name': 'temperature', 'value': 0, 'unit': 'C'}],
            'records': [{'ID': 'r-zero', 'sampleID': 'A', 'name': 'signal', 'value': 0, 'unit': 'AU', 'partIDs': [32]}],
        })
    raise AssertionError(f'unexpected GPCS request: {request.url}')


def test_directory_resolves_number_before_part_type_as_overview():
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(catalog_fixture))) as client:
        response = ask(client, message='我想看看编号1211的元件的相关信息', pageObject=None)
        assert response.status_code == 200
        answer = response.json()
        assert answer['status'] == 'answer'
        assert answer['partOverview']['partId'] == '1211'
        assert answer['partOverview']['sequenceLength'] == 4
        assert answer['partOverview']['strength'] == {
            'selectionOutcome': 'display-default', 'value': 0, 'unit': 'RPU',
        }
        assert [source['sourceId'] for source in answer['sources']] == ['part:1211']
        assert answer['partExperiments'] is None
        schema = client.get('/openapi.json').json()['components']['schemas']['PartOverviewStrength']
        assert set(schema['properties']) == {'selectionOutcome', 'value', 'unit'}


@pytest.mark.parametrize('message', [
    '元件BCD8在哪些实验里用过', 'BCD8参与过哪些实验', 'Which experiments used part BCD8?',
    '你好，BCD8参与过哪些实验', '查一下 BCD8 有哪些关联实验', '哪些实验使用了 BCD8', 'Which experiments used BCD8?',
    '元件 BCD8 被用于哪些实验？',
])
def test_directory_resolves_named_part_and_answers_original_association_question(message):
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(catalog_fixture))) as client:
        response = ask(client, message=message, pageObject=None)
        assert response.status_code == 200
        answer = response.json()
        assert answer['candidates'] == []
        assert association_identities(answer['partExperiments']) == {
            'partId': '32',
            'experiments': [{'experimentId': '7', 'relationshipKinds': ['direct-records']}],
        }
        assert any(source['sourceId'] == 'experiment:7' for source in answer['sources'])


@pytest.mark.parametrize('message', ['元件编号１２１１', 'show PART #1211', '看一下元件：1211', 'ID 1211 of part'])
def test_typed_number_variants_override_a_conflicting_page(message):
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(catalog_fixture))) as client:
        answer = ask(client, message=message, pageObject={'type': 'part', 'id': '32'}).json()
        assert answer['partOverview']['partId'] == '1211'
        assert answer['sources'][0]['label'] == 'Fixture coding part'


def test_explicit_query_then_previous_and_current_page_references():
    part_page = {'type': 'part', 'id': '1211'}
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(catalog_fixture))) as client:
        answer = ask(client, message='元件 bcd8 的信息', pageObject=part_page).json()
        assert answer['partOverview']['partId'] == '32'
        cid = answer['conversationId']
        previous = ask(client, requestId='previous', conversationId=cid, pageObject=None,
                       message='刚才那个在哪些实验里用过').json()
        assert previous['partExperiments']['partId'] == '32'
        current = ask(client, requestId='current', conversationId=cid, pageObject=part_page,
                      message='当前页这个元件的概览').json()
        assert current['partOverview']['partId'] == '1211'


@pytest.mark.parametrize('message', [
    '编号1211', '1211', '它用于哪些实验', '比较元件1211和元件32', '元件0',
    'show part #1211 and BCD8', '元件1211、32的概览', '请看看编号1211的信息',
    '元件 BCD8 与 J23119', '看看样本编号1的实验的整体条件',
])
def test_missing_or_conflicting_target_requires_clarification(message):
    def upstream(request):
        assert request.url.path == '/api/part/view' and 'filter' not in request.url.params
        return catalog_fixture(request)

    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(upstream))) as client:
        response = ask(client, message=message, pageObject=None)
        assert response.status_code == 200
        assert response.json()['status'] == 'clarification'
        assert not response.json()['sources']


def test_explicit_missing_object_does_not_fall_back_to_page():
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(catalog_fixture))) as client:
        answer = ask(client, message='元件999', pageObject={'type': 'part', 'id': '32'}).json()
        assert answer['status'] == 'empty'
        assert not answer['sources']


def test_experiment_name_queries_measurements_and_reversed_id_queries_overall_conditions():
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(catalog_fixture))) as client:
        measurements = ask(client, message='实验『Verified experiment』测了什么', pageObject=None).json()
        assert measurements['presentation'] == 'measurements'
        assert measurements['facts'][0]['value'] == 0
        assert measurements['facts'][0]['unit'] == 'AU'
        conditions = ask(client, requestId='conditions', message='看编号7的实验的整体条件', pageObject=None).json()
        assert conditions['status'] == 'answer'
        assert conditions['visibleFields']['fields'][0]['value'][0]['value'] == 0
        assert conditions['visibleFields']['fields'][0]['value'][0]['unit'] == 'C'
        assert not conditions['facts']
        assert conditions['sources'][0]['sourceId'] == 'experiment:7'


def test_sample_question_and_implicit_conditions_keep_the_verified_experiment():
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(catalog_fixture))) as client:
        page = {'type': 'experiment', 'id': '7'}
        first = ask(client, message='实验7的测量值', pageObject=page).json()
        sample = ask(client, requestId='sample', conversationId=first['conversationId'],
                     message='这个实验有哪些样本？', pageObject=page).json()
        assert [item['sampleId'] for item in sample['candidates']] == ['A']
        conditions = ask(client, requestId='conditions', message='实验7有哪些实验条件', pageObject=None).json()
        assert conditions['experimentDetails'][0]['experimentId'] == '7'
        result = ask(client, requestId='follow', conversationId=first['conversationId'], message='条件呢',
                     pageObject={'type': 'experiment', 'id': '8'}).json()
        assert result['experimentDetails'][0]['experimentId'] == '7'


def test_date_at_start_of_experiment_name_uses_catalog_not_detail_id():
    def upstream(request):
        if request.url.path == '/api/experiment/view':
            assert request.url.params['filter'] == 'name#20251026 in Mg1655'
            return httpx.Response(200, json={'items': []})
        return catalog_fixture(request)

    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(upstream))) as client:
        answer = ask(client, message='实验 20251026 in Mg1655', pageObject=None).json()
        assert answer['status'] == 'empty'
        assert not answer['sources']


def test_complete_search_prefers_exact_case_insensitive_name_to_substring():
    def upstream(request):
        if request.url.path == '/api/part/view' and 'filter' in request.url.params:
            assert request.url.params['filter'] == 'name#bCd8'
            return httpx.Response(200, json={'items': [{'ID': 55, 'name': 'BCD80'}, {'ID': 32, 'name': 'BCD8'}]})
        return catalog_fixture(request)

    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(upstream))) as client:
        answer = ask(client, message='当前页查一下bCd8', pageObject={'type': 'part', 'id': '1211'}).json()
        assert answer['partOverview']['partId'] == '32'
        assert not answer['candidates']


@pytest.mark.parametrize('second_page', [True, False])
def test_full_catalog_page_requires_more_evidence_and_choice_preserves_intent(second_page):
    pages = []

    def upstream(request):
        if request.url.path == '/api/part/view' and 'filter' in request.url.params:
            index = int(request.url.params['pageIndex'])
            pages.append(index)
            rows = [{'ID': 32, 'name': 'BCD8'}, {'ID': 55, 'name': 'BCD80'}] if index == 1 else [{'ID': 56, 'name': 'BCD8'}]
            return httpx.Response(200, json={'items': rows, 'pagination': {'itemCount': 0, 'pageCount': 0}})
        if request.url.path in ('/api/part/detail/55', '/api/part/detail/56'):
            identity = int(request.url.path.rsplit('/', 1)[-1])
            return httpx.Response(200, json={'ID': identity, 'name': 'BCD80' if identity == 55 else 'BCD8'})
        return catalog_fixture(request)

    config = configured(page_size=2, name_search_pages=2 if second_page else 1)
    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(upstream))) as client:
        answer = ask(client, message='元件BCD8在哪些实验里用过', pageObject=None).json()
        assert pages == ([1, 2] if second_page else [1])
        assert answer['status'] == 'clarification'
        assert not answer['sources']
        # Exact-name queries never offer the distinct BCD80 object.
        assert [item['id'] for item in answer['candidates']] == (['32', '56'] if second_page else ['32'])
        assert any(item['code'] == 'name_search_partial' for item in answer['notices']) is not second_page
        choice = answer['candidates'][0]['candidateId']
        next_request = dict(requestId='pick', conversationId=answer['conversationId'], pageObject=None,
                            selection={'candidateId': choice}, message='选择：BCD8')
        picked = ask(client, **next_request).json()
        assert picked['partExperiments']['partId'] == '32'
        assert ask(client, **next_request).json() == picked
        assert ask(client, **{**next_request, 'requestId': 'pick-again'}).status_code == 422


@pytest.mark.parametrize('failure', [403, 404, 503])
def test_candidate_visibility_must_be_verified_before_showing_any_match(failure):
    def upstream(request):
        if request.url.path == '/api/part/view' and 'filter' in request.url.params:
            return httpx.Response(200, json={'items': [{'ID': 32, 'name': 'BCD8'}, {'ID': 55, 'name': 'BCD80'}]})
        if request.url.path == '/api/part/detail/55':
            return httpx.Response(failure)
        return catalog_fixture(request)

    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(upstream))) as client:
        response = ask(client, message='找名称包含「BCD」的元件', pageObject=None)
        assert response.status_code == (200 if failure == 404 else failure)
        assert not response.json().get('candidates')
        assert not response.json().get('sources')
        assert 'BCD80' not in response.text


@pytest.mark.parametrize('proposal,selected', [
    ({'type': 'part', 'name': 'BCD8'}, True),
    ({'type': 'part', 'name': 'BCD'}, False),
    ({'type': 'experiment', 'id': '7'}, False),
])
def test_model_fallback_requires_a_literal_complete_target(proposal, selected):
    def model(request):
        target = {'mode':'name','type':proposal['type'],'value':proposal['name']} if 'name' in proposal else {'mode':'id',**proposal}
        content = model_content(request, {'action': {'tool':'object_details','target':target}})
        return httpx.Response(200, json={'choices': [{'message': {'content': content}}]})

    config = configured(model_url='http://model/v1', model_name='fixture')
    def upstream(request):
        if not selected:
            assert request.url.path == '/api/part/view' and 'filter' not in request.url.params
        return catalog_fixture(request)

    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(upstream),
                               model_transport=httpx.MockTransport(model))) as client:
        question = '在库里可否帮我确认 BCD8 这条有没有公开的资料'
        if selected:
            answer = ask(client, message=question, pageObject=None).json()
            assert answer['status'] == 'answer'
            assert [source['entityId'] for source in answer['sources']] == ['32']
        else:
            expect_plan_unverified(client, 'r1', question, scope_key='fixture-v1')


@pytest.mark.parametrize('name', ['BCD8 Variant', 'BCD8 in Mg1655'])
def test_model_cannot_shorten_a_multiword_name(name):
    def model(request):
        content = model_content(request, {'action': {'tool':'object_details','target':{'mode':'name','type':'part','value':'BCD8'}}})
        return httpx.Response(200, json={'choices': [{'message': {'content': content}}]})

    config = configured(model_url='http://model/v1', model_name='fixture')
    def upstream(request):
        assert request.url.path == '/api/part/view' and 'filter' not in request.url.params
        return catalog_fixture(request)

    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(upstream),
                               model_transport=httpx.MockTransport(model))) as client:
        expect_plan_unverified(client, 'r1', f'在库里可否帮我确认 {name} 这条有没有公开的资料', scope_key='fixture-v1')


@pytest.mark.parametrize('removed', [False, True])
def test_retry_and_selection_refuse_changed_catalog_matches(removed):
    changed = False

    def upstream(request):
        if request.url.path == '/api/part/detail/32' and changed:
            return httpx.Response(404) if removed else httpx.Response(200, json={'ID': 32, 'name': 'Renamed'})
        if request.url.path == '/api/part/view' and request.url.params.get('filter') == 'name#BCD':
            return httpx.Response(200, json={'items': [{'ID': 32, 'name': 'BCD8'}]})
        return catalog_fixture(request)

    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(upstream))) as client:
        question = dict(message='找名称包含 BCD 的元件', pageObject=None)
        first = ask(client, **question).json()
        candidate = first['candidates'][0]['candidateId']
        changed = True
        retry = ask(client, **question)
        assert retry.status_code == 409
        assert retry.json()['code'] == 'candidate_changed'
        selected = ask(client, requestId='pick', conversationId=first['conversationId'],
                       selection={'candidateId': candidate}, **question).json()
        assert selected['status'] == 'clarification'
        assert not selected['sources']


def test_model_can_supply_an_intent_without_replacing_a_typed_target():
    def model(request):
        data = json.loads(json.loads(request.content)['messages'][-1]['content'])
        if data.get('repair'):
            content = {'changes': [{'operation': 'set', 'field': 'action.target', 'quote': '元件编号32',
                                    'value': {'mode': 'id', 'type': 'part', 'id': '32'}}]}
        elif 'message' in data:
            content = {'action': {'tool':'part_experiments','target':{'mode':'id','type':'part','id':'1211'}}}
        else:
            content = {'notes': ['Unverified design assertion'], 'sourceIds': ['experiment:7']}
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(content)}}]})

    config = configured(model_url='http://model/v1', model_name='fixture')
    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(catalog_fixture),
                               model_transport=httpx.MockTransport(model))) as client:
        answer = ask(client, message='请介绍元件编号32主要在哪些场景应用', pageObject=None).json()
        assert answer['partExperiments']['partId'] == '32'
        assert answer['summary'] == '- 直接关联来自已核实的测量记录。'


def test_archived_overview_and_pre_overview_answers_roundtrip(tmp_path):
    config = configured(history_path=tmp_path / 'catalog-history.sqlite3')
    transport = httpx.MockTransport(catalog_fixture)
    with TestClient(create_app(config, gpcs_transport=transport)) as client:
        overview = ask(client, message='元件1211', pageObject=None).json()
        cid = overview['conversationId']
        ask(client, requestId='legacy', conversationId=cid, message='实验7的测量值', pageObject=None)
        cookies = dict(client.cookies)

    # Emulate a row saved before the optional overview field existed.
    with sqlite3.connect(config.history_path) as db:
        query, body = db.execute("SELECT query_json, answer_json FROM turns WHERE request_id='legacy'").fetchone()
        previous = json.loads(body)
        del previous['partOverview']
        previous['display'].pop('sourcePlacement', None)
        archived = json.dumps(previous, ensure_ascii=False)
        size = len(query.encode('utf-8')) + len(archived.encode('utf-8'))
        db.execute("UPDATE turns SET answer_json=?, body_bytes=? WHERE request_id='legacy'", (archived, size))

    with TestClient(create_app(config, gpcs_transport=transport)) as restarted:
        restarted.cookies.update(cookies)
        response = restarted.get('/assistant/conversations/' + cid, params={'scopeKey': 'fixture-v1'})
        assert response.status_code == 200
        history = response.json()
        assert history['resumable'] is False
        assert history['turns'][0]['answer'] == overview
        assert history['turns'][1]['answer'] == {
            **previous, 'partOverview': None, 'display': {**previous['display'], 'sourcePlacement': 'default'}}


def test_archived_strength_with_legacy_key_returns_selection_outcome(tmp_path):
    config = configured(history_path=tmp_path / 'legacy-strength.sqlite3')
    transport = httpx.MockTransport(catalog_fixture)
    with TestClient(create_app(config, gpcs_transport=transport)) as client:
        response = ask(client, message='元件1211', pageObject=None)
        assert response.status_code == 200
        answer = response.json()
        cid = answer['conversationId']
        cookies = dict(client.cookies)

    # Seed the archive format used before selectionOutcome.
    with sqlite3.connect(config.history_path) as db:
        query, body = db.execute('SELECT query_json, answer_json FROM turns WHERE conversation_id=?', (cid,)).fetchone()
        saved = json.loads(body)
        strength = saved['partOverview']['strength']
        strength['reason'] = strength.pop('selectionOutcome')
        legacy_body = json.dumps(saved, ensure_ascii=False)
        size = len(query.encode('utf-8')) + len(legacy_body.encode('utf-8'))
        db.execute('UPDATE turns SET answer_json=?, body_bytes=? WHERE conversation_id=?', (legacy_body, size, cid))

    with TestClient(create_app(config, gpcs_transport=transport)) as restarted:
        restarted.cookies.update(cookies)
        response = restarted.get('/assistant/conversations/' + cid, params={'scopeKey': 'fixture-v1'})
        assert response.status_code == 200
        assert response.json()['turns'][0]['answer'] == answer
    with sqlite3.connect(config.history_path) as db:
        stored = db.execute('SELECT answer_json FROM turns WHERE conversation_id=?', (cid,)).fetchone()[0]
        assert stored == legacy_body
