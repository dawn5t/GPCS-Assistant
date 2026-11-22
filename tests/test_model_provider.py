import json
import logging

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from assistant.App import create_app
from test_query import ask, configured, fixture
from test_global_query import catalog_fixture



def planning_reply(request):
    body = json.loads(request.content)
    if 'QueryPlan' not in body['messages'][0]['content']:
        return None
    content = json.dumps({'action': {'tool':'measurements', 'target':{'mode':'reference','type':'experiment','reference':'page'}}})
    return httpx.Response(200, json={'done':True,'message':{'content':content}} if 'format' in body else
        {'choices':[{'finish_reason':'stop','message':{'content':content}}]})

@pytest.mark.parametrize('provider,host,model_name', [
    ('deepseek', 'api.deepseek.com', 'deepseek-flash'),
    ('openrouter', 'openrouter.ai', 'deepseek/deepseek-v4.1-flash-1017'),
])
def test_external_summary_uses_provider_parameters_without_local_token_caps(provider, host, model_name):
    requests = []

    def model(request):
        if planned := planning_reply(request):
            return planned
        body = json.loads(request.content)
        requests.append(body)
        assert request.url.host == host
        assert body['model'] == model_name
        assert body['response_format'] == {'type': 'json_object'}
        assert not {'max_tokens', 'max_completion_tokens', 'max_output_tokens', 'options'} & body.keys()
        if provider == 'deepseek':
            assert body['thinking'] == {'type': 'disabled'}
            assert request.headers['Authorization'] == 'Bearer official-fixture'
        else:
            assert body['reasoning'] == {'enabled': False}
            assert body['provider'] == {'require_parameters': True}
            assert request.headers['Authorization'] == 'Bearer router-fixture'
        return httpx.Response(200, json={'model': model_name, 'choices': [{'finish_reason': 'stop',
            'message': {'content': json.dumps({'summary': '已记录的读数为零。', 'sourceIds': ['experiment:7']})}}],
            'usage': {'prompt_tokens': 10, 'completion_tokens': 8}})

    config = configured(model_provider=provider, model_api_key='router-fixture',
                        model_deepseek_api_key='official-fixture', local_model_summary_tokens=128)
    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(fixture),
                               model_transport=httpx.MockTransport(model))) as client:
        response = ask(client)
        assert response.status_code == 200
        assert response.json()['summary'] == '已记录的读数为零。'
        assert response.json()['status'] == 'answer'
        assert len(requests) == 1


@pytest.mark.parametrize('protocol,limit', [('openai', None), ('openai', 300), ('ollama', None), ('ollama', 300)])
def test_local_output_limit_is_optional_and_protocol_specific(protocol, limit):
    def model(request):
        if planned := planning_reply(request):
            return planned
        body = json.loads(request.content)
        if protocol == 'openai':
            assert body.get('max_tokens') == limit
            assert ('max_tokens' in body) == (limit is not None)
        else:
            assert body['options'].get('num_predict') == limit
            assert ('num_predict' in body['options']) == (limit is not None)
        content = json.dumps({'summary': '本地模型总结。', 'sourceIds': ['experiment:7']})
        return httpx.Response(200, json={'choices': [{'finish_reason': 'stop', 'message': {'content': content}}]}
            if protocol == 'openai' else {'done': True, 'done_reason': 'stop', 'message': {'content': content}})

    config = configured(model_provider='local', model_url='http://model/v1', model_name='fixture',
                        model_protocol=protocol, local_model_summary_tokens=limit)
    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(fixture),
                               model_transport=httpx.MockTransport(model))) as client:
        assert ask(client).json()['summary'] == '本地模型总结。'


@pytest.mark.parametrize('finish,content', [
    ('length', '{"summary":"截断结果","sourceIds":["experiment:7"]}'),
    ('stop', ''), ('stop', 'invalid json'),
    ('stop', '{"summary":"虚构","sourceIds":["experiment:999"]}'),
    ('stop', '{"summary":"额外字段","sourceIds":["experiment:7"],"command":"write"}'),
])
def test_unusable_provider_output_falls_back_to_verified_records(finish, content):
    def model(request):
        if planned := planning_reply(request):
            return planned
        return httpx.Response(200, json={'choices': [{'finish_reason': finish, 'message': {'content': content}}]})

    config = configured(model_provider='deepseek', model_deepseek_api_key='fixture')
    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(fixture),
                               model_transport=httpx.MockTransport(model))) as client:
        answer = ask(client).json()
        assert answer['status'] == 'sources_only'
        assert answer['summary'] is None
        assert answer['facts'][0]['value'] == 0


@pytest.mark.parametrize('options', [
    {'model_provider': 'deepseek', 'model_url': 'https://unrelated.invalid'},
    {'model_provider': 'openrouter', 'model_protocol': 'ollama'},
    {'model_provider': 'deepseek', 'model_url': 'https://api.deepseek.com/?token=secret'},
    {'model_provider': 'local', 'local_model_plan_tokens': 0},
    {'model_provider': 'local', 'local_model_summary_tokens': -1},
])
def test_invalid_provider_configuration_fails_without_exposing_values(options):
    with pytest.raises(ValidationError) as error:
        configured(**options)
    assert 'token=secret' not in str(error.value)


def test_official_provider_does_not_reuse_openrouter_credential():
    with pytest.raises(ValidationError):
        configured(model_provider='deepseek', model_api_key='router-fixture')


def test_local_planning_and_summary_receive_distinct_budgets_through_query():
    seen = []

    def model(request):
        body = json.loads(request.content)
        payload = json.loads(body['messages'][-1]['content'])
        if 'message' in payload:
            assert body['max_tokens'] == 200
            seen.append('plan')
            content = {'action': {'tool':'measurements','target':{'mode':'id','type':'experiment','id':'7'}}}
        else:
            assert body['max_tokens'] == 500
            seen.append('summary')
            content = {'summary': '测量值为0。', 'sourceIds': ['experiment:7']}
        return httpx.Response(200, json={'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(content)}}]})

    config = configured(model_provider='local', model_url='http://model/v1', model_name='fixture',
                        local_model_plan_tokens=200, local_model_summary_tokens=500)
    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(catalog_fixture),
                               model_transport=httpx.MockTransport(model))) as client:
        answer = ask(client, message='请解释实验编号7的测定情况', pageObject=None).json()
        assert answer['facts'][0]['value'] == 0
        assert answer['summary'] == '测量值为0。'
        assert seen == ['plan', 'summary']


@pytest.mark.parametrize('status', [401, 429, 500])
def test_provider_failure_preserves_verified_data_and_redacts_logs(status, caplog):
    caplog.set_level(logging.INFO, logger='uvicorn.error')
    def model(request):
        if planned := planning_reply(request):
            return planned
        return httpx.Response(status, text='sensitive-response-text')

    config = configured(model_provider='openrouter', model_api_key='sensitive-fixture-key')
    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(fixture),
                               model_transport=httpx.MockTransport(model))) as client:
        answer = ask(client).json()
        assert answer['status'] == 'sources_only'
        assert answer['sources'][0]['entityId'] == '7'
    assert 'sensitive-response-text' not in caplog.text
    assert 'sensitive-fixture-key' not in caplog.text


@pytest.mark.parametrize('protocol', ['openai', 'ollama'])
def test_truncated_output_retains_known_usage_in_metadata_log(protocol, caplog):
    caplog.set_level(logging.INFO, logger='uvicorn.error')

    def model(request):
        if planned := planning_reply(request):
            return planned
        content = json.dumps({'summary': 'private-fixture-text', 'sourceIds': ['experiment:7']})
        data = {'choices': [{'finish_reason': 'length', 'message': {'content': content}}],
                'usage': {'prompt_tokens': 17, 'completion_tokens': 9}} if protocol == 'openai' else {
                'done': True, 'done_reason': 'length', 'message': {'content': content},
                'prompt_eval_count': 17, 'eval_count': 9}
        return httpx.Response(200, json=data)

    config = configured(model_provider='local', model_url='http://model/v1', model_name='fixture', model_protocol=protocol)
    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(fixture),
                               model_transport=httpx.MockTransport(model))) as client:
        assert ask(client).json()['status'] == 'sources_only'
    assert 'error=incomplete_output' in caplog.text
    assert 'input_tokens=17 output_tokens=9' in caplog.text
    assert 'private-fixture-text' not in caplog.text
