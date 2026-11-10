import json

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from assistant.App import create_app
from assistant.Contracts import Answer
from test_query import configured, fixture, ask


def relationships(request):
    if request.url.path == '/api/part/detail/12':
        return httpx.Response(200, json={'ID': 12, 'name': 'Fixture part'})
    if request.url.path.endswith('/relationships'):
        rows = [{'experimentID': '7', 'recordID': 'r-zero', 'contextID': '4'}] * 2
        if request.url.params['kind'] == 'direct-records':
            rows.append({'experimentID': '8', 'recordID': 'changed'})
        return httpx.Response(200, json={
            'entityType': 'part', 'entityID': '12', 'kind': request.url.params['kind'],
            'indexVersion': 'fixture-v1', 'partial': False, 'items': rows,
            'pagination': {'page': int(request.url.params['page']), 'pageSize': 20, 'total': len(rows), 'hasMore': False},
        })
    if request.url.path == '/api/experiment/detail/8':
        return httpx.Response(200, json={'ID': 8, 'name': 'Unverified detail', 'globalEnvironment': [], 'records': [
            {'ID': 'changed', 'name': 'signal', 'value': 1, 'unit': 'AU', 'partIDs': [99]},
        ]})
    return fixture(request)


def test_part_table_includes_only_verified_associations_and_merges_relationship_kinds():
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(relationships))) as client:
        response = ask(client, message='part 12', pageObject=None)
        assert response.status_code == 200
        answer = response.json()
        assert answer.get('partExperiments') == {
            'partId': '12', 'experiments': [
                {'experimentId': '7', 'relationshipKinds': ['context-records', 'direct-records']},
            ],
        }
        assert any(source['entityId'] == '8' for source in answer['sources'])
        assert answer['facts'][0]['value'] == 0


def test_part_summary_uses_compact_notes_without_measurement_or_condition_dump():
    def model(request):
        payload = json.loads(request.content)
        data = json.loads(payload['messages'][-1]['content'])
        if 'message' in data:
            content = {'intent': 'part_experiments', 'id': '12'}
        else:
            evidence = data['evidence']
            assert 'facts' not in evidence
            assert 'experimentDetails' not in evidence
            assert evidence['verifiedAssociations'][0]['experimentId'] == '7'
            content = {'notes': ['当前列出已核实的关联。'], 'sourceIds': ['experiment:7']}
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(content)}}]})

    config = configured(model_url='http://model/v1', model_name='fixture')
    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(relationships), model_transport=httpx.MockTransport(model))) as client:
        response = ask(client, message='Which experiments used this part?', pageObject={'type': 'part', 'id': '12'})
        assert response.status_code == 200
        assert response.json()['summary'] == '- 当前列出已核实的关联。'


def test_verified_relationship_survives_a_missing_measurement_value():
    def upstream(request):
        response = relationships(request)
        if request.url.path == '/api/experiment/detail/7':
            data = response.json()
            del data['records'][0]['value']
            return httpx.Response(200, json=data)
        return response

    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(upstream))) as client:
        result = ask(client, message='part 12', pageObject=None).json()
        assert result['facts'] == []
        assert result['partExperiments']['experiments'][0]['experimentId'] == '7'


def test_explicit_part_measurement_request_keeps_data_without_an_experiment_list_view():
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(relationships))) as client:
        result = ask(client, message='part 12 measurement values', pageObject=None).json()
        assert result['partExperiments'] is None
        assert result['presentation'] == 'measurements'
        assert result['facts'][0]['value'] == 0
        assert result['facts'][0]['unit'] == ''


def test_planned_part_measurement_reply_uses_the_verified_values():
    def model(request):
        data = json.loads(json.loads(request.content)['messages'][-1]['content'])
        if 'message' in data:
            result = {'intent': 'part_measurements', 'id': '12'}
        else:
            assert data['evidence']['facts'][0]['value'] == 0
            result = {'summary': '测量值为0，原记录未标注单位。', 'sourceIds': ['experiment:7']}
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(result)}}]})

    config = configured(model_url='http://model/v1', model_name='fixture')
    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(relationships), model_transport=httpx.MockTransport(model))) as client:
        result = ask(client, message='查看这个元件的测量值', pageObject={'type': 'part', 'id': '12'}).json()
        assert result['partExperiments'] is None
        assert result['summary'] == '测量值为0，原记录未标注单位。'


def test_a_list_request_mentioning_measurement_experiments_stays_a_list_without_a_model():
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(relationships))) as client:
        result = ask(client, message='元件12用于哪些测量实验？', pageObject=None).json()
        assert result['partExperiments'] is not None


def test_choosing_a_part_preserves_the_original_measurement_question():
    def upstream(request):
        if request.url.path == '/api/part/view' and 'filter' in request.url.params:
            return httpx.Response(200, json={'items': [{'ID': 12, 'name': 'Fixture part'}]})
        return relationships(request)

    def model(request):
        data = json.loads(json.loads(request.content)['messages'][-1]['content'])
        if 'message' in data:
            message = data['message']
            if 'Fixture part' in message and not message.startswith('选择'):
                content = {'intent': 'find_part', 'name': 'Fixture part'}
            else:
                content = {'intent': 'part_measurements' if '测量值' in message else 'part_experiments', 'id': '12'}
        else:
            content = {'summary': '所选元件测量值为0。', 'sourceIds': ['experiment:7']}
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(content)}}]})

    config = configured(model_url='http://model/v1', model_name='fixture')
    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(upstream), model_transport=httpx.MockTransport(model))) as client:
        first = ask(client, message='查看Fixture part的测量值', pageObject=None).json()
        selected = ask(client, requestId='selection', message='选择: Fixture part', pageObject=None,
                       conversationId=first['conversationId'], selection={'candidateId': first['candidates'][0]['candidateId']}).json()
        assert selected['partExperiments'] is None
        assert selected['summary'] == '所选元件测量值为0。'


def test_empty_part_result_has_a_verified_empty_list():
    def upstream(request):
        if request.url.path.endswith('/relationships'):
            data = relationships(request).json()
            data['items'] = []
            data['pagination']['total'] = 0
            return httpx.Response(200, json=data)
        return relationships(request)

    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(upstream))) as client:
        result = ask(client, message='part 12', pageObject=None).json()
        assert result['status'] == 'empty'
        assert result['partExperiments'] == {'partId': '12', 'experiments': []}


@pytest.mark.parametrize('content', [
    {'notes': ['Unsupported reference'], 'sourceIds': ['invented']},
    {'notes': ['x' * 161], 'sourceIds': ['experiment:7']},
    {'notes': ['same'] * 5, 'sourceIds': ['experiment:7']},
    {'notes': ['See https://unverified.example'], 'sourceIds': ['experiment:7']},
])
def test_invalid_notes_never_remove_the_verified_table(content):
    def model(request):
        data = json.loads(json.loads(request.content)['messages'][-1]['content'])
        result = {'intent': 'part_experiments', 'id': '12'} if 'message' in data else content
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(result)}}]})

    config = configured(model_url='http://model/v1', model_name='fixture')
    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(relationships), model_transport=httpx.MockTransport(model))) as client:
        result = ask(client, message='part 12', pageObject=None).json()
        assert result['summary'] is None
        assert result['partExperiments']['experiments'][0]['experimentId'] == '7'
        assert 'model_unavailable' in {notice['code'] for notice in result['notices']}


def test_old_answers_and_new_association_history_remain_readable_after_restart():
    app = create_app(configured(), gpcs_transport=httpx.MockTransport(relationships))
    with TestClient(app) as client:
        result = ask(client, message='part 12', pageObject=None).json()
        legacy = dict(result)
        del legacy['partExperiments']
        del legacy['presentation']
        assert Answer.model_validate(legacy).partExperiments is None
        assert Answer.model_validate(legacy).presentation == 'text'
        invalid = dict(result)
        invalid['partExperiments'] = {'partId': '12', 'experiments': [{'experimentId': '999', 'relationshipKinds': ['direct-records']}]}
        with pytest.raises(ValidationError):
            Answer.model_validate(invalid)
        cookies = dict(client.cookies)
        cid = result['conversationId']
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(relationships))) as restarted:
        restarted.cookies.update(cookies)
        history = restarted.get('/assistant/conversations/' + cid, params={'scopeKey': 'fixture-v1'})
        assert history.status_code == 200
        assert history.json()['resumable'] is False
        assert history.json()['turns'][0]['answer'] == result
