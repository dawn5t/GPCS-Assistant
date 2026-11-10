import json

import httpx
import pytest
from fastapi.testclient import TestClient

from assistant.App import create_app
from test_query import configured, fixture, ask


def test_greeting_on_part_page_does_not_require_entity_details():
    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        return httpx.Response(403)

    def model(request):
        content = json.dumps({'intent': 'conversation', 'reply': '你好！我可以帮你检索 GPCS。'})
        return httpx.Response(200, json={'choices': [{'message': {'content': content}}]})

    config = configured(model_url='http://model/v1', model_name='fixture')
    app = create_app(config, gpcs_transport=httpx.MockTransport(upstream),
                     model_transport=httpx.MockTransport(model))
    with TestClient(app) as client:
        client.get('/assistant/capabilities')
        response = client.post('/assistant/query', json={
            'requestId': 'hello-1', 'scopeKey': 'fixture-v1', 'message': '你好？',
            'pageObject': {'type': 'part', 'id': '32'},
        })
        assert response.status_code == 200
        answer = response.json()
        assert answer['status'] == 'answer'
        assert '你好' in answer['summary']
        assert answer['sources'] == []
        assert answer['facts'] == []


@pytest.mark.parametrize('message', ['你好', '您好！', '  你好呀？ ', '早上好', '晚上好', 'HI!', 'hello', 'Hey?', '谢谢', '谢谢你。', 'thanks', 'Thank you!', '你是谁？', '你能做什么', 'what can you do?'])
def test_lightweight_dialogue_has_a_useful_fallback_without_a_model(message):
    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        return httpx.Response(403)

    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(upstream))) as client:
        result = ask(client, message=message, pageObject=None).json()
        assert result['status'] == 'answer'
        assert 'GPCS' in result['summary']
        assert result['sources'] == []
        assert result['facts'] == []


@pytest.mark.parametrize('reply', ['', '   ', 'x' * 101])
def test_empty_or_oversized_greeting_reply_uses_the_short_fallback(reply):
    def model(request):
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps({'intent': 'conversation', 'reply': reply})}}]})

    config = configured(model_url='http://model/v1', model_name='fixture', chat_reply_chars=100)
    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(fixture), model_transport=httpx.MockTransport(model))) as client:
        result = ask(client, message='hello', pageObject=None).json()
        assert result['status'] == 'answer'
        assert 'GPCS' in result['summary']
        assert len(result['summary']) <= 100


def test_greeting_prefix_and_a_followup_still_use_verified_experiment_data():
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(fixture))) as client:
        first = ask(client, message='你好，查看实验7的测量').json()
        assert [fact['value'] for fact in first['facts']] == [0, None]
        greeting = ask(client, requestId='hello', message='你好', conversationId=first['conversationId']).json()
        assert greeting['sources'] == []
        after = ask(client, requestId='after', message='继续查看测量', conversationId=first['conversationId']).json()
        assert after['sources'][0]['entityId'] == '7'
        assert [fact['value'] for fact in after['facts']] == [0, None]


def test_an_ungrounded_model_greeting_cannot_invent_experimental_values():
    def model(request):
        content = json.dumps({'intent': 'conversation', 'reply': '实验7测量值是999。'})
        return httpx.Response(200, json={'choices': [{'message': {'content': content}}]})

    config = configured(model_url='http://model/v1', model_name='fixture')
    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(fixture), model_transport=httpx.MockTransport(model))) as client:
        result = ask(client, message='你好', pageObject=None).json()
        assert result['status'] == 'answer'
        assert '999' not in result['summary']
        assert '你好' in result['summary']
        assert result['sources'] == []
