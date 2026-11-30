import httpx
import pytest

from test_query_followups import ask, scenario_client


def test_answering_the_parent_question_executes_the_saved_record_query():
    question = 'Can you check the reading for record QA-2_5?'
    reply = '77'
    reads = []
    draft = {'action': {'tool': 'record_measurements', 'recordId': 'QA-2_5',
                        'target': {'type': 'experiment', 'mode': 'reference', 'reference': 'demonstrative'}}}

    def interpret(payload):
        if 'missingExperiment' in payload:
            return {'decision': 'supply', 'experimentId': '77', 'quote': '77'}
        if payload.get('repair'):
            return {'changes': []}
        return {'continuation': 'clarification', 'action': {'tool': 'clarification', 'missingSlot': 'target',
                                                             'missingTarget': 'experiment'}}

    def catalog(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(request.url.path)
        return httpx.Response(200, json={'ID': 77, 'name': 'Run 77', 'records': [
            {'ID': 'QA-2_50', 'name': 'Other', 'value': 9, 'unit': 'AU'},
            {'ID': 'QA-2_5', 'name': 'Readout', 'value': 0, 'unit': ''}]})

    with scenario_client({question: draft, reply: interpret}, catalog) as client:
        client.get('/assistant/capabilities')
        waiting = ask(client, 'missing-parent', question)
        assert waiting['status'] == 'clarification' and not reads
        answer = ask(client, 'supply-parent', reply, waiting)
    assert reads == ['/api/experiment/detail/77']
    assert [(f['recordId'], f['measureName'], f['value'], f['unit']) for f in answer['facts']] == [
        ('QA-2_5', 'Readout', 0, '')]
    assert [s['sourceId'] for s in answer['sources']] == ['experiment:77']


@pytest.mark.parametrize('reply,decision,experiment_quote,record_quote,resume', [
    ('实验 78，记录号我写错了，是 B-50。', 'supply', '实验 78', '记录号我写错了，是 B-50', True),
    ('更正一下，记录是 B-50，实验78。按更正后的查。', 'correct', '实验78', '记录是 B-50', True),
    ('更正一下，记录是 B-50，实验78。其实这次只要该实验的记录总数。', 'correct', '实验78', '记录是 B-50', False),
])
def test_parent_and_corrected_record_keep_the_original_requested_columns(reply, decision, experiment_quote, record_quote, resume):
    question = '查记录 B-5 的值和单位，只列这两列。'
    draft = {'action': {'tool': 'record_measurements', 'recordId': 'B-5',
                        'target': {'type': 'experiment', 'mode': 'reference', 'reference': 'demonstrative'}},
             'presentation': {'format': 'table', 'columns': ['value', 'unit']}}
    supplied = {'decision': decision, 'experimentId': '78', 'quote': experiment_quote,
                'recordId': 'B-50', 'recordQuote': record_quote}
    reads = []

    def catalog(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(request.url.path)
        return httpx.Response(200, json={'ID': 78, 'name': 'Run 78', 'records': [
            {'ID': 'B-5', 'name': 'Before', 'value': 4, 'unit': 'AU'},
            {'ID': 'B-50', 'name': 'After', 'value': 0, 'unit': ''}]})

    with scenario_client({question: draft, reply: supplied}, catalog) as client:
        client.get('/assistant/capabilities')
        waiting = ask(client, 'waiting', question)
        answer = ask(client, 'answer', reply, waiting)
    if not resume:
        assert not reads and not answer['facts']
        assert answer['status'] == 'clarification'
        return
    assert reads == ['/api/experiment/detail/78']
    assert answer['display']['columns'] == ['value', 'unit']
    assert [(f['recordId'], f['value'], f['unit']) for f in answer['facts']] == [('B-50', 0, '')]


@pytest.mark.parametrize('reply,eligible', [
    ('2030.08.17 Lagoon-X9 Set B。', True),
    ('Maybe 2030.08.17 Lagoon-X9 Set B.', False),
    ('Not 2030.08.17 Lagoon-X9 Set B.', False),
    ('Sample 2030.08.17 Lagoon-X9 Set B.', False),
])
def test_abstention_rechecks_a_complete_title_without_reading_ambiguous_targets(reply, eligible):
    question = '查记录 DEMO-A 的测量值。'
    title = '2030.08.17 Lagoon-X9 Set B'
    draft = {'action': {'tool': 'record_measurements', 'recordId': 'DEMO-A',
                        'target': {'type': 'experiment', 'mode': 'reference', 'reference': 'demonstrative'}}}
    reads = []

    def catalog(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(path)
        if path == '/api/experiment/view':
            return httpx.Response(200, json={'items': [{'ID': 77, 'name': title}]})
        assert path == '/api/experiment/detail/77'
        return httpx.Response(200, json={'ID': 77, 'name': title, 'records': [
            {'ID': 'DEMO-A', 'name': 'Readout', 'value': 0, 'unit': ''}]})

    proposals = [{'decision': 'unclear'}, {'decision': 'supply', 'experimentName': title, 'quote': title}]
    with scenario_client({question: draft, reply: proposals}, catalog) as client:
        client.get('/assistant/capabilities')
        waiting = ask(client, 'waiting', question)
        assert waiting['status'] == 'clarification' and not reads
        answer = ask(client, 'title', reply, waiting)
    if eligible:
        assert answer['status'] == 'answer'
        assert reads[0] == '/api/experiment/view' and set(reads[1:]) == {'/api/experiment/detail/77'}
        assert [(item['recordId'], item['value']) for item in answer['facts']] == [('DEMO-A', 0)]
        assert [item['sourceId'] for item in answer['sources']] == ['experiment:77']
    else:
        assert answer['status'] == 'clarification' and not reads
