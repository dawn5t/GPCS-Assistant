import json

import httpx
import pytest
from fastapi.testclient import TestClient

from assistant.App import create_app
from assistant.Settings import Settings


@pytest.mark.parametrize('values,state', [({}, 'missing'), ({'value': None}, 'null'), ({'value': ''}, 'empty'), ({'value': 0}, None)])
def test_exact_record_retains_row_and_distinct_missing_value_state(values, state):
    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        return httpx.Response(200, json={'ID': 12, 'name': 'States', 'records': [
            {'ID': 'r-1', 'name': 'OD600', 'unit': '', **values}]})

    def model(request):
        proposal = {'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '12'},
                              'recordId': 'r-1'}, 'presentation': {'columns': ['recordId', 'value', 'unit', 'source']}}
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(proposal)}, 'finish_reason': 'stop'}]})

    config = Settings(access_mode='shared', scope_confirmed=True, scope_key='fixture',
                      query_orchestrator_mode='legacy', gpcs_url='http://fixture',
                      model_url='http://model/v1', model_name='fixture')
    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(upstream), model_transport=httpx.MockTransport(model))) as client:
        client.get('/assistant/capabilities')
        response = client.post('/assistant/query', json={'requestId': 'state', 'scopeKey': 'fixture',
                                                       'message': '实验12的记录r-1的数值、单位及来源'})
    assert response.status_code == 200
    answer = response.json()
    assert len(answer['facts']) == 1
    assert answer['facts'][0]['recordId'] == 'r-1'
    assert answer['facts'][0]['value'] == values.get('value')
    issues = [issue for issue in answer['display']['columnIssues'] if issue['column'] == 'value']
    assert [issue['state'] for issue in issues] == ([state] if state else [])
