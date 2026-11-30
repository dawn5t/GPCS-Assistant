def assert_plan_unverified(response, request_id, conversation_id=None):
    assert response.status_code == 500, response.text
    error = response.json()
    assert error['code'] == 'plan_unverified'
    assert error['retryable'] is True and error['requestId'] == request_id
    assert error['conversationId']
    if conversation_id is not None:
        assert error['conversationId'] == conversation_id
    assert 'sources' not in error and 'facts' not in error


def expect_plan_unverified(client, request_id, message, prior=None, *, scope_key='fixture', **fields):
    client.get('/assistant/capabilities')

    def stored_turns():
        response = client.get('/assistant/conversations', params={'scopeKey': scope_key})
        assert response.status_code == 200, response.text
        return {row['conversationId']: row['turnCount'] for row in response.json()['items']}

    before = stored_turns()
    request = dict(scopeKey=scope_key, requestId=request_id, message=message, **fields)
    if prior:
        request['conversationId'] = prior['conversationId']
    response = client.post('/assistant/query', json=request)
    assert_plan_unverified(response, request_id, request.get('conversationId'))
    assert stored_turns() == before
