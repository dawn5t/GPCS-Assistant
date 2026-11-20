import json

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from assistant.App import create_app
from test_query import ask, configured, fixture as measurement_fixture
from test_global_query import catalog_fixture
from test_research_queries import method_fixture


@pytest.mark.parametrize("message", [
    "Which experiments used the current part? List only experiment IDs and names. Please answer in English.",
    "Which experiments used this part?",
    "Show experiments associated with the current part.",
    "Please show experiments associated with the current part.",
    "Which experiments used the current part? Please answer briefly.",
    "Which experiments are associated with the current part?",
    "Please answer in English. Which experiments used part BCD8? List only IDs and names.",
])
def test_english_part_references_and_output_requests(message):
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(catalog_fixture))) as client:
        response = ask(client, message=message, pageObject={"type": "part", "id": "32"})
        assert response.status_code == 200
        assert response.json()["partExperiments"]["partId"] == "32"
        assert response.json()["partExperiments"]["experiments"][0]["experimentId"] == "7"


@pytest.mark.parametrize("message", [
    "Which method was used in the current experiment? Please answer briefly in English and include the source link.",
    "Which method was used in this experiment?",
    "Which experimental method was used in the current experiment?",
    "Please tell me which method was used in the current experiment?",
    "What method is registered for the current experiment?",
    "当前实验用了什么方法？请用英文简短回答，并附上来源链接。",
])
def test_english_experiment_method_reference(message):
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(method_fixture))) as client:
        response = ask(client, message=message, pageObject={"type": "experiment", "id": "1"})
        assert response.status_code == 200
        assert [s["sourceId"] for s in response.json()["sources"]] == ["experiment:1", "method:3"]


@pytest.mark.parametrize("name", ["Reply in Englishase", "PreAnswer in English", "Answer in English"])
def test_language_words_in_unquoted_part_names_are_preserved(name):
    def fixture(request):
        if request.url.path == '/api/part/view':
            if 'filter' not in request.url.params:
                return httpx.Response(200, json={'items': []})
            assert request.url.params['filter'] == 'name#' + name
            return httpx.Response(200, json={'items': [{'ID': 301, 'name': name}]})
        if request.url.path == '/api/part/detail/301':
            return httpx.Response(200, json={'ID': 301, 'name': name, 'sequence': 'ACTG'})
        raise AssertionError(str(request.url))
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(fixture))) as client:
        answer = ask(client, message='show part ' + name, pageObject=None).json()
        assert answer['partOverview']['partId'] == '301'
        assert answer['sources'][0]['label'] == name


@pytest.mark.parametrize('message,locale,expected', [
    ('hello', 'en', 'en'), ('你好', 'en', 'en'), ('hello', 'zh', 'zh'),
    ('hello. Please answer in Chinese.', 'en', 'zh'),
    ('你好。请用英文回答。', 'zh', 'en'), ('hello', None, 'en'), ('你好', None, 'zh'),
])
def test_reply_language_is_persisted_and_explicit_request_wins(message, locale, expected):
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(catalog_fixture))) as client:
        answer = ask(client, message=message, locale=locale, pageObject=None).json()
        assert answer['status'] == 'answer'
        assert answer['answerLanguage'] == expected
        assert ('Hello' in answer['summary']) == (expected == 'en')
        history = client.get('/assistant/conversations/' + answer['conversationId'], params={'scopeKey':'fixture-v1', 'locale':'zh'})
        assert history.json()['turns'][0]['answer'] == answer


def test_english_errors_and_locale_conflict_preserve_http_contract():
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(catalog_fixture))) as client:
        invalid = ask(client, message='hello', locale='fr')
        assert invalid.status_code == 422
        scope = ask(client, message='hello', locale='en', scopeKey='wrong')
        assert scope.status_code == 409
        assert scope.json()['code'] == 'scope_changed'
        assert 'scope' in scope.json()['message'].lower()
        answer = ask(client, message='hello', locale='en', pageObject=None).json()
        conflict = ask(client, message='hello', locale='zh', pageObject=None, conversationId=answer['conversationId'])
        assert conflict.status_code == 409
        assert conflict.json()['code'] == 'request_conflict'


@pytest.mark.parametrize('message,expected', [
    ('hello. Please answer in English and Chinese.', 'choose'),
    ('hello. Please answer in French.', 'support'),
])
def test_language_clarification_is_honest(message, expected):
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(catalog_fixture))) as client:
        answer = ask(client, message=message, locale='en', pageObject=None).json()
        assert answer['status'] == 'clarification'
        assert expected in answer['summary'].lower()
        assert answer['sources'] == []


def test_english_fields_and_method_source_text_are_preserved():
    def fixture(request):
        if request.url.path == '/api/part/detail/301':
            return httpx.Response(200, json={'ID':301, 'name':'中文原名', 'note':'原始数据正文' * 50})
        return method_fixture(request)
    with TestClient(create_app(configured(visible_text_chars=100), gpcs_transport=httpx.MockTransport(fixture))) as client:
        first = ask(client, message='part 301 note. Please answer in English.', pageObject=None, locale='zh').json()
        assert first['answerLanguage'] == 'en'
        assert first['visibleFields']['page'] == 1
        assert 'Segment 1/' in first['summary']
        next_page = ask(client, requestId='next', message='part 301 note. Please answer in English, segment 2', pageObject=None, locale='zh').json()
        assert next_page['answerLanguage'] == 'en'
        assert next_page['visibleFields']['page'] == 2
        assert next_page['sources'][0]['label'] == '中文原名'
        method = ask(client, requestId='method', message='method 3 steps', locale='en', pageObject=None).json()
        assert '## Method' in method['summary']
        assert '保留原始流式记录。' in method['summary']
        assert method['sources'][0]['label'] == '酿酒酵母流式检测'


@pytest.mark.parametrize('message,locale,language,status', [
    ('hello, please answer in Chinese.', 'en', 'zh', 'answer'),
    ('你好，请用英文回答。', 'zh', 'en', 'answer'),
    ('hello, please answer briefly in French.', 'en', 'en', 'clarification'),
    ('你好，请用日语回答。', 'zh', 'zh', 'clarification'),
    ('你好，请用中文和英文回答。', 'zh', 'zh', 'clarification'),
    ('hello. Please answer in both English and Chinese.', 'en', 'en', 'clarification'),
])
def test_reply_instruction_variants(message, locale, language, status):
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(catalog_fixture))) as client:
        answer = ask(client, message=message, locale=locale, pageObject=None).json()
        assert answer['answerLanguage'] == language
        assert answer['status'] == status


@pytest.mark.parametrize('message', ['实验1用了什么方法？请简短回答。', '实验1使用了哪个方法？请简短回答。'])
def test_chinese_brief_method_query_keeps_explicit_experiment(message):
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(method_fixture))) as client:
        answer = ask(client, message=message, pageObject=None).json()
        assert answer['responseStyle'] == 'brief'
        assert [s['sourceId'] for s in answer['sources']] == ['experiment:1', 'method:3']


def test_validation_errors_use_non_query_locale_and_invalid_name_is_english():
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(catalog_fixture))) as client:
        client.get('/assistant/capabilities')
        response = client.get('/assistant/conversations', params={'scopeKey':'fixture-v1','locale':'en','offset':'invalid'})
        assert response.status_code == 422
        assert response.json()['message'] == 'The request fields are invalid.'
        answer = ask(client, message='show part "bad#filter"', locale='en', pageObject=None).json()
        assert answer['status'] == 'clarification'
        assert 'typed object ID' in answer['summary']



def test_registered_method_is_brief_but_explicit_steps_keep_original_text():
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(method_fixture))) as client:
        answer = ask(client, message='Which method was used in the current experiment? Please answer briefly in English and include the source link.', pageObject={'type':'experiment','id':'1'}).json()
        assert answer['experimentMethod'] == {'experimentId':'1', 'methodId':'3', 'methodName':'酿酒酵母流式检测', 'registrationState':'verified'}
        assert '保留原始流式记录。' not in answer['summary']
        steps = ask(client, requestId='steps', message='实验1的方法步骤是什么？', pageObject=None).json()
        assert steps['experimentMethod'] is None
        assert '保留原始流式记录。' in steps['summary']
        missing = ask(client, requestId='missing', message='实验2的方法是什么？', pageObject=None).json()
        assert missing['experimentMethod']['registrationState'] == 'unregistered'
        assert missing['experimentMethod']['methodId'] is None


def test_associations_ignore_unsupported_scientific_inference_from_model():
    def model(request):
        return httpx.Response(200, json={'choices':[{'message':{'content':'{"notes":["These dates establish a time series and replicates."],"sourceIds":["experiment:7"]}'}}]})
    with TestClient(create_app(configured(model_url='http://model/v1', model_name='fixture'), gpcs_transport=httpx.MockTransport(catalog_fixture), model_transport=httpx.MockTransport(model))) as client:
        answer = ask(client, message='Which experiments used part BCD8? List only experiment IDs and names. Please answer in English.', pageObject=None).json()
        assert answer['status'] == 'answer'
        assert answer['responseStyle'] == 'ids_names'
        assert answer['summary'] is None
        assert answer['partExperiments']['experiments'][0]['experimentId'] == '7'
        assert 'model_unavailable' not in {n['code'] for n in answer['notices']}


@pytest.mark.parametrize('locale,language,summary', [('en','English','The recorded signal is 0.'), ('zh','Chinese','记录的信号值为0。')])
def test_measurement_model_uses_reply_language_and_preserves_evidence(locale, language, summary):
    def model(request):
        payload = json.loads(request.content)
        assert 'Write the reply in ' + language in payload['messages'][0]['content']
        assert 'Do not infer time series' in payload['messages'][0]['content']
        assert 'Do not round' in payload['messages'][0]['content']
        evidence = json.loads(payload['messages'][-1]['content'])['evidence']
        assert 'verifiedAssociations' not in evidence
        assert 'targetPartIds' not in evidence
        assert [row['value'] for row in evidence['facts']] == [0, None]
        assert [row['unit'] for row in evidence['facts']] == ['', None]
        return httpx.Response(200,json={'choices':[{'message':{'content':json.dumps({'summary':summary,'sourceIds':['experiment:7']})}}]})
    with TestClient(create_app(configured(model_url='http://model/v1',model_name='fixture'), gpcs_transport=httpx.MockTransport(measurement_fixture),model_transport=httpx.MockTransport(model))) as client:
        answer = ask(client, message='Show measurements for experiment 7.',locale=locale,pageObject=None).json()
        assert answer['summary'] == summary
        assert answer['answerLanguage'] == locale
        assert [row['value'] for row in answer['facts']] == [0, None]


@pytest.mark.parametrize('message', [
    'method 3 steps',
    'Show method 3 steps. Please answer in English.',
    'Show the method steps for experiment 1. Please answer in English.',
])
def test_explicit_method_steps_are_not_changed_by_model_suggestions(message):
    def model(request):
        proposal = {'intent': 'find', 'target': {'type': 'method', 'id': '3'}}
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(proposal)}}]})
    config = configured(model_url='http://model/v1', model_name='fixture')
    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(method_fixture),
                               model_transport=httpx.MockTransport(model))) as client:
        response = ask(client, message=message, locale='en', pageObject={'type': 'part', 'id': '32'})
        assert response.status_code == 200
        answer = response.json()
        assert answer['status'] == 'answer'
        assert answer['experimentMethod'] is None
        assert '保留原始流式记录。' in answer['summary']
        assert answer['answerLanguage'] == 'en'


@pytest.mark.parametrize('status', [401, 403, 404, 503])
def test_method_registration_failure_never_invents_a_verified_method(status):
    def fixture(request):
        if request.url.path == '/api/method/detail/3':
            return httpx.Response(status)
        return method_fixture(request)
    with TestClient(create_app(configured(),gpcs_transport=httpx.MockTransport(fixture))) as client:
        response = ask(client,message='Which method was used in experiment 1?',locale='en',pageObject=None)
        if status in (401,403):
            assert response.status_code == status
            assert 'experimentMethod' not in response.json()
            assert 'sources' not in response.json()
        else:
            answer = response.json()
            assert answer['status'] == 'partial'
            assert answer['experimentMethod'] == {'experimentId':'1','methodId':'3','methodName':None,'registrationState':'unavailable'}
            assert [source['sourceId'] for source in answer['sources']] == ['experiment:1']



def test_legacy_association_note_environment_still_starts_but_unknown_keys_fail(tmp_path):
    legacy = tmp_path / 'legacy.env'
    legacy.write_text('GPCS_ASSISTANT_SUMMARY_NOTE_ITEMS=1\nGPCS_ASSISTANT_SUMMARY_NOTE_CHARS=20\n', encoding='utf-8')
    config = configured(_env_file=legacy)
    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(catalog_fixture))) as client:
        answer = ask(client, message='Which experiments used part BCD8?', pageObject=None).json()
        assert answer['status'] == 'answer'
        assert answer['partExperiments']['experiments'][0]['experimentId'] == '7'
        assert 'Direct associations' in answer['summary']
    legacy.write_text('GPCS_ASSISTANT_UNKNOWN_SETTING=1\n', encoding='utf-8')
    with pytest.raises(ValidationError):
        configured(_env_file=legacy)
