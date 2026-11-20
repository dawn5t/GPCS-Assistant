import httpx
import pytest
from fastapi.testclient import TestClient

from assistant.App import create_app
from test_query import ask, configured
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
