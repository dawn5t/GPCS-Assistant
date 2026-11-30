import httpx
import pytest

from test_query_followups import ask, scenario_client


@pytest.mark.parametrize('message', [
    '我还没找到实验号，只知道样本号是 77。',
    '要么实验 77，要么实验 78，我还不确定。',
    '实验 77 可以排除，我还不知道是哪一个。',
    'I know only the sample ID, 77.',
])
def test_a_model_guess_cannot_assign_a_record_to_an_unconfirmed_experiment(message):
    question = '记录 QA-2_5 测了什么？'
    first = {'action': {'tool': 'record_measurements', 'recordId': 'QA-2_5',
                        'target': {'type': 'experiment', 'mode': 'reference', 'reference': 'demonstrative'}}}
    guess = {'decision': 'supply', 'experimentId': '77', 'quote': '77'}
    reads = []

    def catalog(request):
        if request.url.path != '/api/part/view':
            reads.append(request.url.path)
        return httpx.Response(200, json={'items': []})

    with scenario_client({question: first, message: guess}, catalog) as client:
        client.get('/assistant/capabilities')
        waiting = ask(client, 'question', question)
        assert waiting['status'] == 'clarification'
        response = client.post('/assistant/query', json=dict(message=message, scopeKey='fixture',
                               requestId='reply', conversationId=waiting['conversationId']))
    assert reads == []
    assert response.json().get('status') not in {'answer', 'empty'}


def test_a_record_id_mentioned_as_a_format_example_cannot_replace_the_saved_id():
    question = '记录 B-5 测了什么？'
    reply = '实验 78。格式示例：记录 B-50。'
    original = {'action': {'tool': 'record_measurements', 'recordId': 'B-5',
                           'target': {'type': 'experiment', 'mode': 'reference', 'reference': 'demonstrative'}}}
    misleading = {'decision': 'supply', 'experimentId': '78', 'quote': '实验 78',
                  'recordId': 'B-50', 'recordQuote': '记录 B-50'}
    reads = []

    def catalog(request):
        if request.url.path != '/api/part/view':
            reads.append(request.url.path)
        return httpx.Response(200, json={'items': []})

    with scenario_client({question: original, reply: misleading}, catalog) as client:
        client.get('/assistant/capabilities')
        waiting = ask(client, 'original', question)
        response = client.post('/assistant/query', json=dict(message=reply, scopeKey='fixture',
                               requestId='example', conversationId=waiting['conversationId']))
    assert not reads
    assert not response.json().get('facts')


def test_an_explicit_new_question_cannot_be_answered_with_the_pending_record():
    first, changed = '记录 B-5 的值呢？', '换个问题，实验 77 的登记方法是什么？'
    initial = {'action': {'tool': 'record_measurements', 'recordId': 'B-5',
                          'target': {'type': 'experiment', 'mode': 'reference', 'reference': 'demonstrative'}}}
    wrong = {'decision': 'supply', 'experimentId': '77', 'quote': '实验 77'}

    def catalog(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        return httpx.Response(200, json={'ID': 77, 'name': 'Experiment 77', 'records': [
            {'ID': 'B-5', 'name': 'Old task', 'value': 99, 'unit': 'AU'}]})

    with scenario_client({first: initial, changed: wrong}, catalog) as client:
        client.get('/assistant/capabilities')
        waiting = ask(client, 'waiting', first)
        response = client.post('/assistant/query', json=dict(message=changed, scopeKey='fixture',
                               requestId='new-question', conversationId=waiting['conversationId']))
    assert not response.json().get('facts'), 'A new request for the registered method returned the old record.'
