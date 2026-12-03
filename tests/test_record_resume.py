import httpx
import pytest

from assistant.application.agent.RecordProjection import matched_experiment_rows, record_projection
from assistant.application.agent.Validation import validate_plan
from assistant.application.query.QueryPlan import QueryPlan
from QueryErrors import assert_plan_unverified, expect_plan_unverified
from test_query_followups import ask, scenario_client


@pytest.mark.parametrize('repair,expected', [
    ('evidence', True), ('unique-quote-wrong-position', True),
    ('replace-target', False), ('invent-quote', False), ('replace-role', False),
    ('quote-display-instruction', False),
    ('cut-a-longer-record', False),
])
def test_record_evidence_repair_keeps_the_valid_identity_and_display(repair, expected):
    question = 'Read record QA-2_5 in experiment 742. Include the value and source.'
    if repair == 'cut-a-longer-record':
        question += ' Caption: QA-2_50.'
    target = {'type': 'experiment', 'mode': 'id', 'id': '742'}
    draft = {'action': {'tool': 'record_measurements', 'target': target, 'recordId': 'QA-2_5'},
             'presentation': {'format': 'table', 'columns': ['value', 'source']},
             'requirements': [{'role': 'target', 'path': 'action.recordId', 'quote': 'QA-2_5', 'source': 'context'}]}
    reads = []

    def catalog(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(path)
        return httpx.Response(200, json={'ID': 742, 'name': 'Fixture', 'records': [
            {'ID': 'QA-2_5', 'name': 'Reading', 'value': 0, 'unit': ''}]})

    def model(payload):
        if not payload.get('repair'):
            return draft
        evidence = {'role': 'filter' if repair == 'replace-role' else 'target',
                    'path': 'action.recordId', 'source': 'current',
                    'quote': {'invent-quote': 'fabricated evidence',
                              'quote-display-instruction': 'the value and source'}.get(repair, 'QA-2_5')}
        if repair == 'cut-a-longer-record':
            evidence['start'] = question.index('QA-2_50')
        elif repair == 'unique-quote-wrong-position':
            evidence['start'] = question.index('QA-2_5') + 1
        changes = []
        if repair == 'replace-target':
            changes.append({'operation': 'set', 'field': 'action.target', 'quote': '742',
                            'value': {**target, 'id': '743'}})
        return {'changes': changes, 'evidence': [evidence]}

    with scenario_client({question: model}, catalog) as client:
        client.get('/assistant/capabilities')
        if not expected:
            expect_plan_unverified(client, 'record-evidence', question)
            assert not reads
            return
        answer = ask(client, 'record-evidence', question)
    assert reads == ['/api/experiment/detail/742']
    assert answer['display']['columns'] == ['value', 'source']
    assert [(fact['recordId'], fact['value']) for fact in answer['facts']] == [('QA-2_5', 0)]
    assert [source['sourceId'] for source in answer['sources']] == ['experiment:742']


@pytest.mark.parametrize('confirmation', ['same-record', 'different-record', 'missing-evidence', 'different-quote', 'set'])
def test_evidence_only_reply_can_restate_the_record_without_replacing_it(confirmation):
    quote = '实际要查的是 TX_5'
    question = f'我正在看另一页。请查实验 742 的 TX_5。表格排版参考 TX_8，{quote}。'
    target = {'type': 'experiment', 'mode': 'id', 'id': '742'}
    proposal = {'action': {'tool': 'record_measurements', 'target': target, 'recordId': 'TX_5'},
                'presentation': {'format': 'table', 'columns': ['value', 'source']},
                'requirements': [{'role': 'target', 'path': 'action.recordId', 'quote': 'TX_5',
                                  'source': 'current', 'start': question.index('742')}]}
    evidence = {'role': 'target', 'path': 'action.recordId', 'quote': quote, 'source': 'current'}
    change = {'operation': 'set' if confirmation == 'set' else 'confirm', 'field': 'action.recordId',
              'value': 'TX_8' if confirmation == 'different-record' else 'TX_5',
              'quote': 'TX_5' if confirmation == 'different-quote' else quote, 'source': 'current'}
    repair = {'changes': [change], 'evidence': [] if confirmation == 'missing-evidence' else [evidence]}
    reads = []

    def catalog(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(request.url.path)
        return httpx.Response(200, json={'ID': 742, 'name': 'Example', 'records': [
            {'ID': 'TX_5', 'name': 'Reading', 'value': 0, 'unit': ''}]})

    with scenario_client({question: [proposal, repair]}, catalog) as client:
        client.get('/assistant/capabilities')
        page = {'type': 'experiment', 'id': '743'}
        if confirmation != 'same-record':
            expect_plan_unverified(client, 'repeated-record-evidence', question, pageObject=page)
            assert not reads
            return
        answer = ask(client, 'repeated-record-evidence', question, pageObject=page)
    assert reads == ['/api/experiment/detail/742']
    assert answer['display']['columns'] == ['value', 'source']
    assert [(fact['recordId'], fact['value']) for fact in answer['facts']] == [('TX_5', 0)]
    assert [source['sourceId'] for source in answer['sources']] == ['experiment:742']


@pytest.mark.parametrize('citation,correction,can_read', [
    ('misplaced', 'none', False),
    ('misplaced', 'evidence', True),
    ('duplicated', 'old-record', False),
    ('duplicated', 'evidence', True),
    ('missing', 'evidence', True),
    ('wrong-id', 'old-record', False),
    ('wrong-id', 'old-record-from-context', False),
    ('wrong-id', 'correct-id', True),
])
def test_record_revision_checks_that_the_quote_covers_the_replacement_id(citation, correction, can_read):
    question = 'Read record QA-2_5 in experiment 742. Include the value and source.'
    reply = 'Keep the previous experiment. Read record QA-2_6. Keep the same columns.'
    target = {'type': 'experiment', 'mode': 'id', 'id': '742'}
    presentation = {'format': 'table', 'columns': ['value', 'source']}
    first = {'action': {'tool': 'record_measurements', 'target': target, 'recordId': 'QA-2_5'},
             'presentation': presentation}
    evidence = {'role': 'target', 'path': 'action.recordId', 'source': 'current'}
    record_id = 'QA-2_60' if citation == 'wrong-id' else 'QA-2_6'
    quotes = {'duplicated': ['Keep the same columns', 'Keep the previous experiment'], 'missing': []}
    replacement = {'action': {'tool': 'record_measurements', 'target': target, 'recordId': record_id},
                   'continuation': 'revision', 'basis': 'last', 'presentation': presentation,
                   'requirements': [{**evidence, 'quote': quote}
                                    for quote in quotes.get(citation, ['Keep the same columns'])]}
    reads = []
    repairs = []

    def catalog(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(request.url.path)
        return httpx.Response(200, json={'ID': 742, 'name': 'Fixture', 'records': [
            {'ID': 'QA-2_5', 'name': 'Initial', 'value': 1, 'unit': ''},
            {'ID': 'QA-2_6', 'name': 'Corrected', 'value': 0, 'unit': ''}]})

    def model(payload):
        if not payload.get('repair'):
            return replacement
        repairs.append(payload)
        assert not reads
        if correction == 'evidence':
            return {'changes': [], 'evidence': [{**evidence, 'quote': 'Read record QA-2_6'}]}
        if correction.startswith('old-record'):
            source = 'context' if correction == 'old-record-from-context' else 'current'
            quote = 'Read record QA-2_5' if source == 'context' else 'Keep the same columns'
            return {'changes': [{'operation': 'set', 'field': 'action.recordId', 'value': 'QA-2_5',
                                 'quote': quote, 'source': source}]}
        if correction == 'correct-id':
            return {'changes': [{'operation': 'set', 'field': 'action.recordId', 'value': 'QA-2_6',
                                 'quote': 'Read record QA-2_6'}]}
        return {'changes': []}

    with scenario_client({question: first, reply: model}, catalog) as client:
        client.get('/assistant/capabilities')
        initial = ask(client, 'original-quote', question)
        assert reads == ['/api/experiment/detail/742']
        reads.clear()
        page = {'type': 'experiment', 'id': '743'}
        if can_read:
            answer = ask(client, 'replacement-quote', reply, initial, pageObject=page)
        else:
            response = client.post('/assistant/query', json=dict(requestId='replacement-quote', scopeKey='fixture',
                                   message=reply, conversationId=initial['conversationId'], pageObject=page))
            assert_plan_unverified(response, 'replacement-quote', initial['conversationId'])
    assert len(repairs) == 1
    assert repairs[0]['evidenceOnly'] == ['action.recordId']
    assert ('action.recordId' in repairs[0]['allowed']) == (citation == 'wrong-id')
    if can_read:
        assert reads == ['/api/experiment/detail/742']
        assert answer['display']['columns'] == ['value', 'source']
        assert [(fact['recordId'], fact['value']) for fact in answer['facts']] == [('QA-2_6', 0)]
        assert [source['sourceId'] for source in answer['sources']] == ['experiment:742']
    else:
        assert not reads


@pytest.mark.parametrize('instruction,replacement,expected,parent_phrase', [
    ('Use Y_9', 'Y_9', True, 'in the same experiment'),
    ('Use Y_9', 'Y_9', True, 'in that same experiment'),
    ('Use Y_9', 'Y_9', True, 'in the same experiment instead'),
    ('Use Y_9', 'Y_9', False, 'in the same experiment instead of experiment 743'),
    ('Use Y_9', 'Y', False, 'in the same experiment'),
    ("Do not use Y_9", 'Y_9', False, 'in the same experiment'),
    ('Use Y_9 or Z_4', 'Y_9', False, 'in the same experiment'),
    ('Use Y_9 and Z_4', 'Y_9', False, 'in the same experiment'),
    ('Use Y_9, plus Z_4', 'Y_9', False, 'in the same experiment'),
    ('Use Y_9, Z_4 and W_6', 'Y_9', False, 'in the same experiment'),
    ("Use Y_9, actually don't use it", 'Y_9', False, 'in the same experiment'),
    ('Use sample Y_9', 'Y_9', False, 'in the same experiment'),
    ('Use Y_9 as the column header', 'Y_9', False, 'in the same experiment'),
    ('实验没抄错，但是记录该用 Y_9。请按刚才的列重查。', 'Y_9', True, None),
    ('That was the correct experiment, but the record number should be Y_9. Keep the same columns.', 'Y_9', True, None),
    ('I transposed the row number: I meant Y_9 of that same experiment. Keep the format.', 'Y_9', True, None),
    ('Correction to the record ID: use Y_9 in the same experiment. Keep the same columns.', 'Y_9', True, None),
    ('Do not change the row number: I meant Y_9 of that same experiment.', 'Y_9', False, None),
    ('I transposed the row number: I meant Y_9 or Z_4 of that same experiment.', 'Y_9', False, None),
    ('I transposed the row number: I meant Y_9 of that same experiment. Also show its registered method.',
     'Y_9', False, None),
    ('I transposed the row number: I meant Y_9 of that same experiment. Check experiment 743 instead.',
     'Y_9', False, None),
    ('I transposed the row number: I meant Y_9 of that same experiment. Only if the host is Host-B.',
     'Y_9', False, None),
    ('I transposed the row number: I meant Y_9 of that same experiment?', 'Y_9', False, None),
    ('First show its registered method. I transposed the row number: I meant Y_9 of that same experiment.',
     'Y_9', False, None),
    ('That was the correct experiment, but the record number should be Y_9 or W_7.', 'Y_9', False, None),
    ('That was the correct experiment? But the record number should be Y_9.', 'Y_9', False, None),
    ('That was the correct experiment. The record number should be Y_9?', 'Y_9', False, None),
    ('That was the correct experiment, but the record number should be Y_9. Only if the host is Host-B.', 'Y_9', False, None),
    ('That was the correct experiment. Also show its registered method. But the record number should be Y_9.',
     'Y_9', False, None),
    ('实验没抄错，但是记录该用 Y_9。等等，别查。', 'Y_9', False, None),
    ('实验没抄错，但是记录该用 Y_9。还需要同实验的登记方法。', 'Y_9', False, None),
])
def test_record_revision_reuses_the_confirmed_experiment_and_display(instruction, replacement, expected, parent_phrase):
    question = 'Read record X_1 in experiment 742 and show the value, unit and source.'
    reply = instruction if parent_phrase is None else f'{instruction} {parent_phrase}, and keep those fields.'
    source = {'type': 'experiment', 'mode': 'id', 'id': '742'}
    original = {'action': {'tool': 'record_measurements', 'recordId': 'X_1', 'target': source},
                'presentation': {'format': 'table', 'columns': ['value', 'unit', 'source']}}
    change = {'continuation': 'revision',
              'action': {'tool': 'record_measurements', 'recordId': replacement, 'target': source},
              'requirements': [{'role': 'target', 'path': 'action.recordId',
                                'quote': 'Y_9' if '记录该用' not in instruction else '记录该用 Y_9'}]}
    reads = []

    def catalog(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(request.url.path)
        return httpx.Response(200, json={'ID': 742, 'name': 'Fixture', 'records': [
            {'ID': 'X_1', 'name': 'Original', 'value': 8, 'unit': 'AU'},
            {'ID': 'Y_9', 'name': 'Replacement', 'value': 0, 'unit': ''},
        ]})

    with scenario_client({question: original, reply: [change, {'changes': []}]}, catalog) as client:
        client.get('/assistant/capabilities')
        initial = ask(client, 'confirmed-record', question)
        assert [fact['recordId'] for fact in initial['facts']] == ['X_1']
        reads.clear()
        page = {'type': 'experiment', 'id': '743'}
        if not expected:
            result = client.post('/assistant/query', json=dict(requestId='record-revision',
                scopeKey='fixture', message=reply, conversationId=initial['conversationId'], pageObject=page))
            if reply.endswith('别查。'):
                assert result.status_code == 200 and '暂停' in result.json()['summary']
            else:
                assert_plan_unverified(result, 'record-revision', initial['conversationId'])
            assert not reads
            return
        answer = ask(client, 'record-revision', reply, initial, pageObject=page)
    assert reads == ['/api/experiment/detail/742']
    assert [(fact['recordId'], fact['value'], fact['unit']) for fact in answer['facts']] == [('Y_9', 0, '')]
    assert [source['sourceId'] for source in answer['sources']] == ['experiment:742']
    assert answer['display']['columns'] == ['value', 'unit', 'source']


@pytest.mark.parametrize('reply,record_quote,target_id,display_quote,expected_columns,display_override', [
    ('更正一下孔位，还是刚才的实验，该抄的是 Plate18-H11_1。各列照旧。',
     '该抄的是 Plate18-H11_1', '97', '各列照旧', ['measurementName', 'value', 'unit', 'source'], None),
    ('更正一下孔位，还是刚才的实验，该抄的是 Plate18-H11_1。各列照旧。',
     '该抄的是 Plate18-H11_1', '97', '照旧', ['measurementName', 'value', 'unit', 'source'], None),
    ('更正一下孔位，还是刚才的实验，该抄的是 Plate18-H11_1。各列照旧。',
     '该抄的是 Plate18-H11_1', '97', '该抄的是 Plate18-H11_1', ['measurementName', 'value', 'unit', 'source'], None),
    ('还是刚才的实验，记录号换成 Plate18-H11_1。只给我测量名称。',
     '记录号换成 Plate18-H11_1', '97', '只给我测量名称', ['measurementName'], None),
    ('还是刚才的实验，记录号换成 Plate18-H11_1。只给我测量名称。',
     '记录号换成 Plate18-H11_1', '97', '', ['measurementName'], None),
    ('还是刚才的实验，记录号换成 Plate18-H11_1。各列照旧。并且给我记录编号。',
     '记录号换成 Plate18-H11_1', '97', '', ['measurementName', 'value', 'unit', 'source', 'recordId'], None),
    ('Keep the previous experiment. Correct the record number to Plate18-H11_1. '
     'Keep the same columns. Show just the record ID.',
     'Correct the record number to Plate18-H11_1', '97', '', ['recordId'], None),
    ('更正一下孔位，还是刚才的实验，该抄的是 Plate18-H11_1。原有格式不变。',
     '该抄的是 Plate18-H11_1', '97', '原有格式不变', ['measurementName', 'value', 'unit', 'source'],
     ('format', 'brief')),
    ('更正一下孔位，还是刚才的实验，该抄的是 Plate18-H11_1。原有格式不变。',
     '该抄的是 Plate18-H11_1', '97', '原有格式不变', ['measurementName', 'value', 'unit', 'source'],
     ('sourcePlacement', 'afterTable')),
    ('Keep the previous experiment. Correct the record number to Plate18-H11_1. Keep the same columns.',
     'Correct the record number to Plate18-H11_1', '97', 'Keep the same columns', ['measurementName', 'value', 'unit', 'source'], None),
    ('One correction to my note: in that same experiment it was Plate18-H11_1. '
     'Could you give me that row with the same columns?',
     'Plate18-H11_1', '97', 'same columns', ['measurementName', 'value', 'unit', 'source'], None),
    ('In the same experiment the row I need is Plate18-H11_1. Could you show that entry?',
     'Plate18-H11_1', '97', '', ['measurementName', 'value', 'unit', 'source'], None),
    ('In the same experiment was it Plate18-H11_1? Keep the same columns.',
     'Plate18-H11_1', '97', 'same columns', None, None),
    ('In that same experiment it was Plate18-H11_1. Could you also give me the registered method?',
     'Plate18-H11_1', '97', '', None, None),
    ('Put Plate18-H11_1 in the caption for that same experiment.',
     'Plate18-H11_1', '97', '', None, None),
    ("In that same experiment it wasn't Plate18-H11_1. Keep the same columns.",
     'Plate18-H11_1', '97', '', None, None),
    ('在同一实验不用 Plate18-H11_1。沿用原列。',
     'Plate18-H11_1', '97', '', None, None),
    ("I don't think it was Plate18-H11_1 in that same experiment. Keep the same columns.",
     'Plate18-H11_1', '97', '', None, None),
    ('In the same experiment the sample was Plate18-H11_1. Show that row.',
     'Plate18-H11_1', '97', '', None, None),
    ('In the same experiment the caption was Plate18-H11_1. Show that row.',
     'Plate18-H11_1', '97', '', None, None),
    ('Read the experiment overview first and in that same experiment it was Plate18-H11_1.',
     'Plate18-H11_1', '97', '', None, None),
    ('上一轮的实验照旧，记录号换成 Plate18-H11_1。',
     '记录号换成 Plate18-H11_1', '97', '', ['measurementName', 'value', 'unit', 'source'], None),
    ('更正一下孔位，还是刚才的实验，该抄的是 Plate18-H11_1。各列照旧。',
     '该抄的是 Plate18-H11_1', '98', '各列照旧', None, None),
    ('不是刚才的实验，改看当前页，记录号换成 Plate18-H11_1。',
     '记录号换成 Plate18-H11_1', '97', '', None, None),
    ('仍是刚才的实验，该抄的是 Plate18-H11_1。也要 Plate18-H12_1。',
     '该抄的是 Plate18-H11_1', '97', '', None, None),
    ('还是刚才的实验，用 Plate18-H11_1 作为列名。',
     'Plate18-H11_1', '97', '', None, None),
    ('还是刚才的实验，该抄的是 Plate18-H11_1。只在宿主是 Host-B 时查。',
     '该抄的是 Plate18-H11_1', '97', '', None, None),
], ids=['captured', 'truncated-retention-quote', 'record-quote-as-presentation', 'explicit-new-column',
        'missing-column-quote', 'keep-and-add-column', 'english-exclusive', 'keep-format', 'keep-source-placement', 'english',
        'same-experiment-note', 'same-experiment-paraphrase', 'uncertain-record', 'another-query',
        'caption-only', 'negated-assignment', 'reject-replacement', 'tentative-assignment', 'sample-id',
        'caption-text', 'compound-read', 'short-correction', 'wrong-parent', 'changed-scope', 'two-records', 'column-label',
        'additional-filter'])
def test_record_revision_verifies_the_changed_record_and_keeps_the_executed_parent(
        reply, record_quote, target_id, display_quote, expected_columns, display_override):
    question = '给实验 97 做条目校对，先从 Plate18-H10_1 抄测量、值、单位、出处。'
    columns = ['measurementName', 'value', 'unit', 'source']
    target = {'mode': 'id', 'type': 'experiment', 'id': '97'}
    first = {'action': {'tool': 'record_measurements', 'target': target, 'recordId': 'Plate18-H10_1'},
             'presentation': {'columns': columns},
             'requirements': [{'role': 'target', 'path': 'action.target.id', 'quote': '实验 97', 'source': 'current'},
                              {'role': 'target', 'path': 'action.recordId', 'quote': 'Plate18-H10_1', 'source': 'current'}]}
    replacement = {'action': {'tool': 'record_measurements', 'target': {**target, 'id': target_id},
                              'recordId': 'Plate18-H11_1'}, 'continuation': 'revision', 'basis': 'last',
                   'presentation': {'columns': ['measurementName']},
                   'requirements': [{'role': 'target', 'path': 'action.recordId', 'quote': record_quote,
                                     'source': 'current', 'start': 0}]}
    display_path = 'columns'
    if display_override is not None:
        display_path, value = display_override
        replacement['presentation'][display_path] = value
    if display_quote:
        replacement['requirements'].append({'role': 'presentation', 'path': f'presentation.{display_path}',
                                            'quote': display_quote, 'source': 'current'})
    reads = []

    def catalog(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(path)
        assert path == '/api/experiment/detail/97'
        return httpx.Response(200, json={'ID': 97, 'name': 'Fixture 97', 'records': [
            {'ID': 'Plate18-H10_1', 'name': 'Initial', 'value': 8, 'unit': 'AU'},
            {'ID': 'Plate18-H11_1', 'name': 'Corrected', 'value': 0, 'unit': ''},
            {'ID': 'Plate18-H11_10', 'name': 'Longer identifier', 'value': 12, 'unit': 'AU'},
        ]})

    with scenario_client({question: first, reply: [replacement, {'changes': []}]}, catalog) as client:
        client.get('/assistant/capabilities')
        initial = ask(client, 'original-record-revision', question)
        assert reads == ['/api/experiment/detail/97']
        assert [row['recordId'] for row in initial['facts']] == ['Plate18-H10_1']
        reads.clear()
        page = {'type': 'experiment', 'id': '98'}
        if expected_columns is None:
            request_id = 'replacement-record-revision'
            response = client.post('/assistant/query', json=dict(requestId=request_id, scopeKey='fixture', message=reply,
                                   conversationId=initial['conversationId'], pageObject=page))
            assert_plan_unverified(response, request_id, initial['conversationId'])
            assert not reads
            return
        answer = ask(client, 'replacement-record-revision', reply, initial, pageObject=page)
    assert reads == ['/api/experiment/detail/97']
    assert answer['display']['columns'] == expected_columns
    assert answer['display']['format'] == initial['display']['format']
    assert answer['display']['sourcePlacement'] == initial['display']['sourcePlacement']
    assert [(row['recordId'], row['value'], row['unit']) for row in answer['facts']] == [('Plate18-H11_1', 0, '')]
    assert [row['sourceId'] for row in answer['sources']] == ['experiment:97']


@pytest.mark.parametrize('reply,choice,record_id,first_extra,can_read', [
    ('我刚对过纸上的实验编号，确认取 175。', '175', '4_1', '', True),
    ('我核对过笔记上的编号。选 161。', '161', '4_1', '', True),
    ('175', '175', '4_1', '', True),
    ('确认取 176。', '176', '4_1', '', False),
    ('176', '176', '4_1', '', False),
    ('确认取 175 个样本。', '175', '4_1', '', False),
    ('确认取 175.5。', '175', '4_1', '', False),
    ('不要用 175。', '175', '4_1', '', False),
    ('选 175 还是 161？', '175', '4_1', '', False),
    ('选 175，再读记录 4_2。', '175', '4_1', '', False),
    ('选 175。', '175', '4_10', '', False),
    ('选 175。', '175', '4_1', '还要看登记方法。', False),
    ('选 175。', '175', '4_1', '仅限宿主为 Host-B 的结果。', False),
], ids=['captured', 'other-choice', 'standalone', 'unoffered-choice', 'unoffered-standalone',
        'quantity', 'decimal', 'excluded', 'unsettled', 'new-record-clause', 'wrong-record',
        'original-other-task', 'original-filter'])
def test_confirming_an_experiment_in_the_original_pair_reads_only_its_original_record(
        reply, choice, record_id, first_extra, can_read):
    question = ('实验 161 与 175 的笔记夹在一起，两边都像是记录 4_1 的出处。'
                '能先让我确认实验，再把那条测量和单位、值、来源给我吗？' + first_extra)
    waiting_plan = {'action': {'tool': 'clarification', 'missingSlot': 'target', 'missingTarget': 'experiment'},
                    'requirements': [{'role': 'target', 'path': 'action.target.id', 'quote': '实验 161 与 175'},
                                     {'role': 'target', 'path': 'action.recordId', 'quote': '记录 4_1'}]}
    quote = reply.rstrip('。')
    if reply.startswith('我刚对过'):
        quote = '确认取 175'
    elif reply.startswith('我核对'):
        quote = '选 161'
    proposal = {'continuation': 'clarification',
                'action': {'tool': 'record_measurements', 'recordId': record_id,
                           'target': {'type': 'experiment', 'mode': 'id', 'id': choice}},
                'presentation': {'columns': ['measurementName', 'value', 'unit', 'source']},
                'requirements': [{'role': 'target', 'path': 'action.target.id', 'quote': quote,
                                  'source': 'current', 'start': 0},
                                 {'role': 'presentation', 'path': 'presentation.columns',
                                  'quote': '那条测量和单位、值、来源', 'source': 'context'}]}
    reads = []

    def catalog(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(path)
        assert path == f'/api/experiment/detail/{choice}'
        return httpx.Response(200, json={'ID': int(choice), 'name': f'Fixture {choice}', 'records': [
            {'ID': '4_1', 'name': 'Selected reading', 'value': 0, 'unit': ''},
            {'ID': '4_10', 'name': 'Different reading', 'value': 8, 'unit': 'AU'},
        ]})

    with scenario_client({question: waiting_plan, reply: [proposal, {'changes': []}]}, catalog) as client:
        client.get('/assistant/capabilities')
        pending = ask(client, 'choose-original-parent', question)
        assert pending['status'] == 'clarification' and reads == []
        page = {'type': 'experiment', 'id': '77'}
        if not can_read:
            expect_plan_unverified(client, 'resolve-parent-choice', reply, pending, pageObject=page)
            assert reads == []
            return
        answer = ask(client, 'resolve-parent-choice', reply, pending, pageObject=page)
    assert reads == [f'/api/experiment/detail/{choice}']
    assert answer['display']['columns'] == ['measurementName', 'unit', 'value', 'source']
    assert [(row['recordId'], row['value'], row['unit']) for row in answer['facts']] == [('4_1', 0, '')]
    assert [row['sourceId'] for row in answer['sources']] == [f'experiment:{choice}']


@pytest.mark.parametrize('reply,choice,accepted', [
    ('核定好了，取后面那个编号，也就是 175。', '175', True),
    ('核定好了，取后面那个编号，也就是实验 175。', '175', True),
    ('第一个编号是 161，用这一项。', '161', True),
    ('175', '175', True),
    ('核定好了，取后面那个编号，也就是 176。', '176', False),
    ('核定好了，取前面那个编号，也就是 175。', '175', False),
    ('核定好了，不取后面那个编号，也就是 175。', '175', False),
    ('取后面那个编号，也就是 175 个样本。', '175', False),
    ('取后面那个编号，也就是 175。仅在宿主为 Host-B 时查。', '175', False),
    ('取后面那个编号，也就是 175。还要记录 4_2。', '175', False),
], ids=['captured', 'explicit-parent-type', 'first', 'standalone', 'unoffered', 'conflicting-choice', 'rejected', 'quantity',
        'additional-filter', 'additional-record'])
def test_confirming_a_candidate_number_keeps_the_original_record_and_output(reply, choice, accepted):
    question = ('我需要引用记录 4_1 的测量名称、数值和单位，并附出处。'
                '笔记上有两个可能的实验，分别是 161 和 175；请等我核定哪一个再查。')
    columns = ['measurementName', 'value', 'unit', 'source']
    original_evidence = [
        {'role': 'target', 'path': 'action.recordId', 'quote': '记录 4_1'},
        {'role': 'presentation', 'path': 'presentation.columns', 'quote': '测量名称、数值和单位'},
        {'role': 'presentation', 'path': 'presentation.includeSources', 'quote': '附出处'},
    ]
    wait = {'action': {'tool': 'clarification', 'missingSlot': 'target', 'missingTarget': 'experiment'},
            'presentation': {'columns': columns}, 'requirements': original_evidence,
            'unresolvedRequirements': ['需要确认记录 4_1 所属的实验（161 或 175）']}
    proposal = {
        'action': {'tool': 'record_measurements', 'recordId': '4_1',
                   'target': {'type': 'experiment', 'mode': 'id', 'id': choice}},
        'presentation': {'columns': columns}, 'continuation': 'clarification',
        'requirements': [{'role': 'target', 'path': 'action.target.id', 'quote': choice, 'source': 'current'},
                         *[{**evidence, 'source': 'context'} for evidence in original_evidence]],
    }
    reads = []

    def catalog(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(path)
        return httpx.Response(200, json={'ID': int(path.rsplit('/', 1)[-1]), 'name': 'Fixture', 'records': [
            {'ID': '4_1', 'name': 'Expected record', 'value': 0, 'unit': ''},
            {'ID': '4_10', 'name': 'Other record', 'value': 8, 'unit': 'AU'},
        ]})

    with scenario_client({question: wait, reply: [proposal, {'changes': []}]}, catalog) as client:
        client.get('/assistant/capabilities')
        pending = ask(client, 'propose-parent-options', question)
        assert pending['status'] == 'clarification'
        assert not reads
        response = client.post('/assistant/query', json={
            'requestId': 'confirm-parent-option', 'scopeKey': 'fixture',
            'message': reply, 'conversationId': pending['conversationId'],
            'pageObject': {'type': 'experiment', 'id': '77'},
        })
        if not accepted:
            assert not reads
            if response.status_code == 500:
                assert_plan_unverified(response, 'confirm-parent-option', pending['conversationId'])
            else:
                assert response.status_code == 200
                assert response.json()['status'] == 'clarification'
            return
        assert response.status_code == 200, response.text
        answer = response.json()
    assert reads == [f'/api/experiment/detail/{choice}']
    assert answer['display']['columns'] == columns
    assert [(row['recordId'], row['value'], row['unit']) for row in answer['facts']] == [('4_1', 0, '')]
    assert [source['sourceId'] for source in answer['sources']] == [f'experiment:{choice}']


@pytest.mark.parametrize('message', [
    '实验七十七里的记录 QA-2_5 测到了什么？',
    '七十七号实验里的记录 QA-2_5 测到了什么？',
    '实验编号七七里的记录 QA-2_5 测到了什么？',
    '要查的是实验 77 内的记录 QA-2_5，给出测量名称和来源。',
    'For experiment 77 check record QA-2_5, with measurement name and source.',
])
def test_typed_experiment_number_selects_the_exact_record(message):
    proposal = {'action': {'tool': 'record_measurements', 'recordId': 'QA-2_5',
                           'target': {'type': 'experiment', 'mode': 'id', 'id': '77'}}}
    reads = []

    def catalog(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(request.url.path)
        return httpx.Response(200, json={'ID': 77, 'name': 'Run 77', 'records': [
            {'ID': 'QA-2_5', 'name': 'Readout', 'value': 0, 'unit': ''}]})

    with scenario_client({message: [proposal, {'changes': []}]}, catalog) as client:
        client.get('/assistant/capabilities')
        answer = ask(client, 'spoken-id', message, pageObject={'type': 'experiment', 'id': '78'})
    assert reads == ['/api/experiment/detail/77']
    assert [(fact['recordId'], fact['value']) for fact in answer['facts']] == [('QA-2_5', 0)]
    assert [source['sourceId'] for source in answer['sources']] == ['experiment:77']


@pytest.mark.parametrize('reply,proposed_id,record_id,use_quote,can_read', [
    ('确定是 77。现在可以给我测量名称、值、单位和记录出处了。', '77', 'QA-2_5', False, True),
    ("I confirmed it's 77. Give the measurement name, value, unit, and source.", '77', 'QA-2_5', True, True),
    ('I checked: experiment 77 is the right one.', '77', 'QA-2_5', True, True),
    ('I checked: experiment 77 is not the right one.', '77', 'QA-2_5', True, False),
    ('确定是 77。现在可以给我测量名称、值、单位和记录出处了。', '78', 'QA-2_5', True, False),
    ('确定是 77。现在可以给我测量名称、值、单位和记录出处了。', '77', 'QA-2_50', False, False),
    ('确定是 77。现在可以给我测量名称、值、单位和记录出处了。', '77', 'ALT_6', True, False),
    ('可能是 77。现在可以给我测量名称、值、单位和记录出处了。', '77', 'QA-2_5', True, False),
    ('确定是 77？', '77', 'QA-2_5', True, False),
    ('确定是 77。也查实验 78 的详情。', '77', 'QA-2_5', True, False),
    ('确定是 77。把记录改为 QA-2_50。', '77', 'QA-2_5', True, False),
])
@pytest.mark.parametrize('record_wording,record_chosen', [
    ('有一条测量记录 QA-2_5', True),
    ('不要查记录 ALT_6，要查记录 QA-2_5', True),
    ('有一条测量记录可能是 QA-2_5 或 ALT_6', False),
    ('可能要查记录 QA-2_5 或记录 ALT_6', False),
    ('要查测量记录 QA-2_5 和 ALT_6', False),
    ('要查测量记录 QA-2_5 以及 ALT_6', False),
])
def test_confirmation_resolves_the_original_record_parent(
        reply, proposed_id, record_id, use_quote, can_read, record_wording, record_chosen):
    first = record_wording + '，父实验可能是实验 77，也可能是实验 78。请让我先确认是哪一个，再查原记录。表头名称是“ALT_6”。'
    reads = []

    def catalog(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(request.url.path)
        return httpx.Response(200, json={'ID': int(proposed_id), 'name': 'Confirmed experiment', 'records': [
            {'ID': 'QA-2_5', 'name': 'Recorded value', 'value': 0, 'unit': ''},
        ]})

    clarification = {'action': {'tool': 'clarification', 'missingSlot': 'target', 'missingTarget': 'experiment'}}
    lookup = {'continuation': 'clarification',
              'action': {'tool': 'record_measurements', 'recordId': record_id,
                         'target': {'type': 'experiment', 'mode': 'id', 'id': proposed_id}},
              'presentation': {'columns': ['measurementName', 'value', 'unit', 'source']},
              'requirements': ([{'role': 'target', 'path': 'action.recordId',
                                 'source': 'context', 'quote': record_id}] if use_quote else [])}
    with scenario_client({first: clarification, reply: [lookup, {'changes': []}]}, catalog) as client:
        client.get('/assistant/capabilities')
        waiting = ask(client, 'ambiguous-parent', first)
        assert waiting['status'] == 'clarification' and not reads
        if not can_read or not record_chosen:
            expect_plan_unverified(client, 'confirm-parent', reply, waiting)
            assert not reads
            return
        answer = ask(client, 'confirm-parent', reply, waiting, pageObject={'type': 'experiment', 'id': '78'})
    assert reads == ['/api/experiment/detail/77']
    assert [(fact['recordId'], fact['value']) for fact in answer['facts']] == [('QA-2_5', 0)]
    assert answer['display']['columns'] == ['measurementName', 'value', 'unit', 'source']
    assert [source['sourceId'] for source in answer['sources']] == ['experiment:77']


@pytest.mark.parametrize('expression,guessed', [
    ('七到九号实验', '9'),
    ('负七十七号实验', '77'),
    ('二点五号实验', '5'),
    ('实验七或八', '7'),
    ('实验七八', '78'),
    ('实验一百二', '102'),
])
def test_a_partial_or_ambiguous_quantity_is_not_an_experiment_id(expression, guessed):
    message = f'{expression}里的记录 QA-2_5 测到了什么？'
    proposal = {'action': {'tool': 'record_measurements', 'recordId': 'QA-2_5',
                           'target': {'type': 'experiment', 'mode': 'id', 'id': guessed}}}
    reads = []

    def catalog(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(request.url.path)
        return httpx.Response(200, json={'ID': int(guessed), 'name': expression, 'records': [
            {'ID': 'QA-2_5', 'name': 'Readout', 'value': 0, 'unit': ''}]})

    with scenario_client({message: [proposal, {'changes': []}]}, catalog) as client:
        client.get('/assistant/capabilities')
        expect_plan_unverified(client, 'quantity-guess', message)
    assert reads == []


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


@pytest.mark.parametrize('locale,variant', [
    ('zh', 'parent-missing'),
    ('en', 'parent-missing'),
    ('zh', 'previous-proposal'),
    ('en', 'previous-proposal'),
    ('zh', 'another-slot'),
    ('en', 'unknown-limit'),
    ('en', 'another-object'),
    ('zh', 'pause'),
], ids=['experiment-number', 'experiment-title', 'previous-number', 'previous-title',
        'another-slot', 'unknown-limit', 'another-object', 'pause'])
def test_record_lookup_waits_for_only_its_experiment_and_preserves_the_saved_request(locale, variant):
    record_id = 'MX-8_6'
    parent_id = '642'
    title = 'Demo Sapphire Readings'
    columns = ['measurementName', 'value', 'unit', 'source']
    if locale == 'zh':
        record_quote = f'记录 {record_id}'
        column_quote = '测量项、值和单位'
        source_quote = '附原记录链接'
        note = '我的手记上只记了行号。'
        question = f'请找{record_quote}的{column_quote}，{source_quote}。{note}'
        marker = f'action.target: 未提供{record_quote}所属的实验'
        reply = f'补上所属实验号：{parent_id}。'
        supplied = {'decision': 'correct', 'experimentId': parent_id, 'recordId': record_id, 'recordQuote': reply}
        correction = {'changes': [], 'unresolvedRequirements': [marker], 'evidence': [],
                      'clarification': {'tool': 'clarification', 'reason': 'Please identify the owning experiment.',
                                        'missingSlot': 'target', 'missingTarget': 'experiment'}}
    else:
        record_quote = f'entry {record_id}'
        column_quote = 'saved measurement, value and unit'
        source_quote = 'with its source'
        note = "The experiment's title is listed on another page of my notebook."
        question = f'Could you retrieve the {column_quote} in {record_quote}, {source_quote}? {note}'
        marker = 'Experiment identity not supplied (its title is elsewhere in my notebook)'
        reply = f'Found the exact title: {title}'
        supplied = {'decision': 'supply', 'experimentName': title, 'quote': reply}
        correction = {'changes': [], 'evidence': [{'quote': note, 'role': 'target', 'path': 'action.target',
                                                   'source': 'current', 'start': question.index(note)}]}
    unresolved = [marker] if variant != 'previous-proposal' else []
    if variant == 'another-slot':
        unresolved.append('action.recordId: 尚需复核记录编号')
        correction['unresolvedRequirements'] = unresolved
    elif variant == 'unknown-limit':
        question += ' Apply my usual acceptance rule as well.'
    elif variant == 'another-object':
        question += ' Also check the details of experiment 643.'
    elif variant == 'pause':
        question += ' 先别查。'
    requirements = [
        {'role': role, 'path': path, 'quote': quote, 'source': 'current', 'start': question.index(quote)}
        for role, path, quote in [('target', 'action.recordId', record_quote),
                                  ('presentation', 'presentation.columns', column_quote),
                                  ('presentation', 'presentation.includeSources', source_quote)]
    ]
    proposal = {
        'action': {'tool': 'record_measurements', 'recordId': record_id,
                   'target': {'type': 'experiment', 'mode': 'reference', 'reference': 'demonstrative'}},
        'presentation': {'columns': columns, 'includeSources': True, 'language': locale},
        'requirements': requirements, 'unresolvedRequirements': unresolved, 'continuation': 'new',
    }
    reads = []

    def supply_experiment(payload):
        assert payload['missingExperiment'] == {
            'question': question, 'tool': 'record_measurements', 'recordId': record_id,
            'presentation': {'columns': columns, 'language': locale},
        }
        return supplied

    def catalog(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(path)
        if path == '/api/experiment/view':
            assert locale == 'en' and request.url.params['filter'] == f'name#{title}'
            return httpx.Response(200, json={'items': [
                {'ID': 643, 'name': title + ' Archive'}, {'ID': int(parent_id), 'name': title},
            ]})
        assert path == f'/api/experiment/detail/{parent_id}'
        return httpx.Response(200, json={'ID': int(parent_id), 'name': title, 'records': [
            {'ID': record_id + '0', 'name': 'Similar record', 'value': 8, 'unit': 'AU'},
            {'ID': record_id, 'name': 'Saved reading', 'value': 0, 'unit': ''},
        ]})

    with scenario_client({question: [proposal, correction], reply: supply_experiment}, catalog) as client:
        client.get('/assistant/capabilities', params={'locale': locale})
        initial = client.post('/assistant/query', json={
            'requestId': 'record-without-parent', 'scopeKey': 'fixture', 'message': question, 'locale': locale,
        })
        assert not reads
        if variant in ('another-slot', 'unknown-limit', 'another-object'):
            assert_plan_unverified(initial, 'record-without-parent')
            return
        assert initial.status_code == 200, initial.text
        waiting = initial.json()
        assert not waiting['facts'] and not waiting['sources']
        if variant == 'pause':
            assert waiting['status'] == 'answer' and '暂停' in waiting['summary']
            return
        assert waiting['status'] == 'clarification'
        response = client.post('/assistant/query', json={
            'requestId': 'supply-record-parent', 'scopeKey': 'fixture', 'message': reply, 'locale': locale,
            'conversationId': waiting['conversationId'],
        })
        assert response.status_code == 200, response.text
        answer = response.json()

    prefix = ['/api/experiment/view'] if locale == 'en' else []
    assert reads == prefix + [f'/api/experiment/detail/{parent_id}']
    assert answer['status'] == 'answer' and answer['display']['columns'] == columns
    expected_source = f'experiment:{parent_id}'
    assert [(fact['experimentId'], fact['recordId'], fact['measureName'], fact['value'],
             fact['unit'], fact['sourceIds']) for fact in answer['facts']] == [
        (parent_id, record_id, 'Saved reading', 0, '', [expected_source]),
    ]
    assert [(source['sourceId'], source['entityId']) for source in answer['sources']] == [
        (expected_source, parent_id),
    ]


@pytest.mark.parametrize('diagnostic,parent_note,extra,can_resume', [
    ('Experiment identity not provided', 'I know which experiment to fill in if the record number alone is insufficient.', '', True),
    ('Owning experiment still unknown', 'I can supply the parent experiment later.', '', True),
    ('Experiment identity not provided', 'I know which experiment to fill in if the record number alone is insufficient.',
     'Compare to record 7_1 as well.', False),
    ('Experiment identity not provided', 'I can supply the parent experiment later.', 'Use experiment 99.', False),
    ('experiment missing; action.recordId also missing', 'I can supply the parent experiment later.', '', False),
    ('presentation.columns', 'I can supply the parent experiment later.', '', False),
], ids=['live-proposal', 'same-missing-slot', 'extra-record', 'explicit-experiment', 'additional-slot', 'different-slot'])
def test_verified_record_can_wait_for_one_parent_without_interpreting_model_prose(
        diagnostic, parent_note, extra, can_resume):
    question = f'Could you cite record 5_1 with its measurement name, value and unit? {parent_note} {extra}'.strip()
    reply = 'Parent experiment ID: 189.'
    draft = {
        'action': {'tool': 'record_measurements', 'recordId': '5_1',
                   'target': {'mode': 'reference', 'reference': 'demonstrative', 'type': 'experiment'}},
        'presentation': {'columns': ['measurementName', 'value', 'unit'], 'includeSources': True},
        'requirements': [
            {'quote': 'record 5_1', 'role': 'target', 'path': 'action.recordId', 'source': 'current'},
            {'quote': 'measurement name, value and unit', 'role': 'presentation',
             'path': 'presentation.columns', 'source': 'current'},
        ],
        'unresolvedRequirements': [diagnostic],
    }
    reads = []

    def supply_experiment(payload):
        assert payload['missingExperiment']['recordId'] == '5_1'
        return {'decision': 'supply', 'experimentId': '189', 'quote': 'Parent experiment ID: 189'}

    def catalog(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(path)
        assert path == '/api/experiment/detail/189'
        return httpx.Response(200, json={'ID': 189, 'name': 'Run 189', 'records': [
            {'ID': '5_10', 'name': 'Other reading', 'value': 42, 'unit': 'AU'},
            {'ID': '5_1', 'name': 'Measured response', 'value': 0, 'unit': ''},
        ]})

    with scenario_client({question: [draft, {'changes': [], 'unresolvedRequirements': [diagnostic]}],
                          reply: supply_experiment}, catalog) as client:
        client.get('/assistant/capabilities')
        page = {'type': 'experiment', 'id': '99'}
        if not can_resume:
            expect_plan_unverified(client, 'record-needs-review', question, pageObject=page)
            assert reads == []
            return
        waiting = ask(client, 'identify-the-parent', question, pageObject=page)
        assert waiting['status'] == 'clarification' and reads == []
        answer = ask(client, 'resume-the-saved-record', reply, waiting, pageObject=page)

    assert reads == ['/api/experiment/detail/189']
    assert answer['display']['columns'] == ['measurementName', 'value', 'unit']
    assert [(f['recordId'], f['measureName'], f['value'], f['unit']) for f in answer['facts']] == [
        ('5_1', 'Measured response', 0, '')]
    assert [source['sourceId'] for source in answer['sources']] == ['experiment:189']


@pytest.mark.parametrize('locale,difference', [
    ('zh', 'none'), ('en', 'none'), ('zh', 'identity-only'), ('zh', 'extra-filter'),
    ('en', 'aggregate'), ('en', 'another-record'), ('en', 'negated'), ('en', 'wrong-evidence'),
    ('en', 'empty-display-evidence'), ('zh', 'filler-display-evidence'),
])
def test_record_identity_and_reading_request_can_be_confirmed_across_sentences(locale, difference):
    columns = ['measurementName', 'value', 'unit', 'source']
    if locale == 'zh':
        record_id, parent_id, title = 'TG_21', '638', '2031-02 Laboratory fixture'
        identity = '手边的手记只写了行号 TG_21。'
        reading = '可以帮我核实测量名、数值、单位，再附上这行的链接吗？'
        record_quote, display_quote = '行号 TG_21', '测量名、数值、单位'
        reply = f'完整标题是《{title}》。' if difference == 'none' else f'所属实验编号 {parent_id}。'
    else:
        record_id, parent_id, title = 'LT-3_9', '741', None
        identity = 'What was the original value recorded for row LT-3_9? '
        reading = 'We need the measurement name, recorded unit and a source link.'
        record_quote, display_quote = 'row LT-3_9', 'measurement name'
        reply = f'Parent experiment ID: {parent_id}.'

    if difference == 'filler-display-evidence':
        reading, display_quote = '我想现在。', '现在'
    question = identity + ('' if difference == 'identity-only' else reading)
    question += {
        'extra-filter': '另按宿主标签筛选。',
        'aggregate': ' Also count all experiments.',
        'another-record': ' Also read row OTHER_82.',
        'negated': ' Do not read this record.',
    }.get(difference, '')
    read_expected = difference == 'none'
    missing = ['action.target: owning experiment is missing' if locale == 'en' else '所属实验编号未提供']
    draft = {
        'action': {'tool': 'record_measurements', 'recordId': record_id,
                   'target': {'type': 'experiment', 'mode': 'reference', 'reference': 'demonstrative'}},
        'presentation': {'columns': columns, 'includeSources': True},
        'requirements': [
            {'role': 'target', 'path': 'action.recordId', 'quote': record_quote, 'source': 'current', 'start': 1},
        ],
        'unresolvedRequirements': missing,
    }
    if difference != 'identity-only':
        draft['requirements'].append({
            'role': 'target' if difference == 'wrong-evidence' else 'presentation',
            'path': 'action.target' if difference == 'wrong-evidence' else 'presentation.columns',
            'quote': '?' if difference == 'empty-display-evidence' else display_quote,
            'source': 'current', 'start': 1,
        })
    reads, first_calls, reply_calls = [], [], []

    def primary_model(payload):
        repair = bool(payload.get('validationErrors'))
        first_calls.append(repair)
        return {'changes': [], 'unresolvedRequirements': missing} if repair else draft

    def continuation_model(payload):
        reply_calls.append(payload.get('missingExperiment'))
        if reply_calls[-1] is None:
            return {'action': {'tool': 'clarification', 'missingSlot': 'target', 'missingTarget': 'experiment'}}
        if title:
            return {'decision': 'supply', 'experimentName': title, 'quote': reply}
        return {'decision': 'supply', 'experimentId': parent_id, 'quote': reply}

    def lookup(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(path)
        if title and path == '/api/experiment/view':
            assert request.url.params['filter'].split('#', 1)[1] == title
            return httpx.Response(200, json={'items': [
                {'ID': int(parent_id), 'name': title}, {'ID': 499, 'name': title + '-Archive'},
            ]})
        assert path == f'/api/experiment/detail/{parent_id}'
        return httpx.Response(200, json={'ID': int(parent_id), 'name': title or 'Test experiment', 'records': [
            {'ID': record_id + '0', 'name': 'Unrelated', 'value': 8, 'unit': 'AU'},
            {'ID': record_id, 'name': 'Original reading', 'value': 0, 'unit': ''},
        ]})

    with scenario_client({question: primary_model, reply: continuation_model}, lookup) as client:
        client.get('/assistant/capabilities')
        common = {'scopeKey': 'fixture', 'locale': locale}
        first = client.post('/assistant/query', json=common | {'requestId': 'first', 'message': question})
        assert reads == []
        if read_expected:
            assert first.status_code == 200 and first.json()['status'] == 'clarification'
            assert not first.json()['facts'] and not first.json()['sources']
            assert first_calls == [False]
        else:
            assert_plan_unverified(first, 'first')
            assert first_calls == [False, True]
        second = client.post('/assistant/query', json=common | {
            'requestId': 'second', 'message': reply, 'conversationId': first.json()['conversationId'],
        })
    if not read_expected:
        assert not reads and not any(reply_calls)
        return
    assert second.status_code == 200, second.text
    result = second.json()
    assert len(reply_calls) == 1
    assert reply_calls[0]['question'] == question and reply_calls[0]['recordId'] == record_id
    assert reply_calls[0]['presentation']['columns'] == columns
    assert reads == (['/api/experiment/view'] if title else []) + [f'/api/experiment/detail/{parent_id}']
    assert result['status'] == 'answer' and result['display']['columns'] == columns
    assert [(row['recordId'], row['value'], row['unit']) for row in result['facts']] == [(record_id, 0, '')]
    assert [row['sourceId'] for row in result['sources']] == [f'experiment:{parent_id}']


@pytest.mark.parametrize('extra,other_missing,annotation,can_resume', [
    ('', False, None, True),
    ('', False, 'action.target: 实验全称未提供', True),
    ('', False, 'action.target: 未指明记录 RUN_B2 所属的实验', True),
    ('还要按待补的宿主标签筛选。', True, 'action.target: 实验全称未提供', False),
    ('也给我 RUN_C3 的原值。', False, None, False),
    ('但先别查这条记录。', False, None, False),
    ('刚才的编号是对照标签，记录号还没给。', False, None, False),
    ('要等另一个字段再查。', False, None, False),
    ('', False, 'action.target: 实验全称未提供；action.recordId: 尚待确认', False),
    ('', False, 'action.target: 实验全称未提供；action.conditions[0].value: 尚待确认', False),
    ('', False, 'action.target\n: 实验全称未提供', False),
], ids=['only-parent', 'qualified-field', 'unlabelled-record', 'missing-other-filter',
        'additional-record', 'pause', 'display-label', 'extra-dependency',
        'declared-record-too', 'declared-condition-too', 'split-field-marker'])
def test_a_record_plan_with_a_missing_parent_waits_for_the_title(extra, other_missing, annotation, can_resume):
    question = (f'要查原记录 RUN_B2 的读数、单位和测量名，顺便附来源。{extra}'
                '我手上有实验全称，但还没抄过来。')
    title = '2030-08-17-Catalog-Run'
    reply = f'完整标题是《{title}》。'
    draft = {
        'action': {'tool': 'record_measurements', 'recordId': 'RUN_B2',
                   'target': {'type': 'experiment', 'mode': 'reference', 'reference': 'demonstrative'}},
        'presentation': {'columns': ['measurementName', 'value', 'unit', 'source']},
        'requirements': [
            {'role': 'target', 'path': 'action.recordId', 'quote': '原记录 RUN_B2', 'source': 'current'},
            {'role': 'presentation', 'path': 'presentation.columns', 'quote': '读数、单位和测量名'},
            {'role': 'presentation', 'path': 'presentation.includeSources', 'quote': '附来源'},
        ],
        'unresolvedRequirements': ['实验全称未提供（用于定位记录所属实验）'],
    }
    if annotation:
        draft['unresolvedRequirements'] = [annotation]
    if annotation and 'RUN_B2' in annotation:
        question = '库里那条 RUN_B2 记的是哪项测量？我想核对原数和单位，发我来源。'
        draft['requirements'][0]['quote'] = 'RUN_B2'
        draft['requirements'][1]['quote'] = '哪项测量'
        draft['requirements'][2]['quote'] = '来源'
    if other_missing:
        draft['unresolvedRequirements'].append('宿主标签未提供')
    reads = []

    def lookup(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(path)
        if path == '/api/experiment/view':
            assert request.url.params['filter'].split('#', 1)[1] == title
            return httpx.Response(200, json={'items': [
                {'ID': 77, 'name': title}, {'ID': 99, 'name': title + '-Archive'},
            ]})
        return httpx.Response(200, json={'ID': 77, 'name': title, 'records': [
            {'ID': 'RUN_B20', 'name': 'Another reading', 'value': 8, 'unit': 'AU'},
            {'ID': 'RUN_B2', 'name': 'Readout', 'value': 0, 'unit': ''},
        ]})

    def propose_reply(payload):
        if 'missingExperiment' in payload:
            return {'decision': 'supply', 'experimentName': title, 'quote': reply}
        return {'action': {'tool': 'clarification', 'missingSlot': 'target', 'missingTarget': 'experiment'}}

    with scenario_client({question: [draft, {'changes': [], 'unresolvedRequirements': draft['unresolvedRequirements']}],
                          reply: propose_reply}, lookup) as client:
        client.get('/assistant/capabilities')
        page = {'type': 'experiment', 'id': '99'}
        if not can_resume:
            expect_plan_unverified(client, 'incomplete-record', question, pageObject=page)
            assert not reads
            return
        waiting = ask(client, 'incomplete-record', question, pageObject=page)
        assert waiting['status'] == 'clarification' and not reads
        answer = ask(client, 'exact-title-for-record', reply, waiting, pageObject=page)

    assert reads == ['/api/experiment/view', '/api/experiment/detail/77']
    assert answer['status'] == 'answer'
    assert answer['display']['columns'] == ['measurementName', 'value', 'unit', 'source']
    assert [(f['recordId'], f['measureName'], f['value'], f['unit']) for f in answer['facts']] == [
        ('RUN_B2', 'Readout', 0, '')]
    assert [source['sourceId'] for source in answer['sources']] == ['experiment:77']


@pytest.mark.parametrize('original,allowed,title_form', [
    ('库里那条 1_2 记的是哪项测量？我想核对原数和单位，发我来源。', True, None),
    ('请把记录 1_2 的测量值和 1_3 的测量值作比较。', False, None),
    ('1_2 是对照标签，记录号还没给。我要核对记录的测量值。', False, None),
    ('请核对记录 1_2 的测量值，并列出相关的元件名称。', False, None),
    ('只查归属于样本 S77 的记录 1_2 的测量值。', False, None),
    ('我要查记录 1_2 的测量值以及它所用的实验方法。', False, None),
    ('请等我同意后才查记录 1_2 的测量值。', False, None),
    ('请查记录 1_2 的测量值但现在暂时不要读取。', False, None),
    ('查记录 1_2 的测量值。只列原值和单位。', False, None),
    ('查记录 1_2 的测量值。', False, '{title}？'),
    ('查记录 1_2 的测量值。', False, '也许是 {title}。'),
    ('查记录 1_2 的测量值。', False, '不要查 {title}。'),
    ('查记录 1_2 的测量值。', False, '{title}。另列所用方法。'),
])
def test_a_generic_clarification_reconstructs_the_original_request_after_the_title(original, allowed, title_form):
    title = '2030.08.17 Lagoon-X9 Set B'
    reply = title_form.format(title=title) if title_form else title + '。'
    waiting_plan = {'action': {'tool': 'clarification', 'missingSlot': 'target', 'missingTarget': 'experiment'},
                    'requirements': [{'role': 'target', 'path': 'action.recordId', 'quote': '1_2', 'source': 'current'}]}
    reconstructed = {
        'continuation': 'clarification',
        'action': {'tool': 'record_measurements', 'recordId': '1_2',
                   'target': {'type': 'experiment', 'mode': 'name', 'value': title}},
        'presentation': {'columns': ['measurementName', 'value', 'unit', 'source']},
        'requirements': [
            {'role': 'target', 'path': 'action.recordId', 'quote': '1_2', 'source': 'context'},
            {'role': 'target', 'path': 'action.target.value', 'quote': title, 'source': 'current'},
        ],
    }
    if '只列原值和单位' in original:
        reconstructed['presentation']['columns'] = ['name']
    reply_plan = {'action': {'tool': 'clarification', 'missingSlot': 'condition'}}
    reads = []

    def lookup(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(path)
        if path == '/api/experiment/view':
            assert request.url.params['filter'].split('#', 1)[1] == title
            return httpx.Response(200, json={'items': [{'ID': 77, 'name': title}]})
        return httpx.Response(200, json={'ID': 77, 'name': title, 'records': [
            {'ID': '1_2', 'name': 'Readout', 'value': 0, 'unit': ''},
            {'ID': '1_3', 'name': 'Other reading', 'value': 9, 'unit': 'AU'},
        ]})

    proposed = reconstructed if title_form else [reply_plan, reconstructed]
    with scenario_client({original: waiting_plan, reply: proposed}, lookup) as client:
        client.get('/assistant/capabilities')
        waiting = ask(client, 'unplanned-parent', original)
        assert waiting['status'] == 'clarification' and not reads
        if not allowed:
            response = client.post('/assistant/query', json={'requestId': 'title-reply', 'scopeKey': 'fixture',
                'conversationId': waiting['conversationId'], 'message': reply})
            assert response.json().get('status') == 'clarification' or response.json().get('code') == 'plan_unverified'
            assert not reads
            return
        answer = ask(client, 'title-reply', reply, waiting)

    assert reads == ['/api/experiment/view', '/api/experiment/detail/77']
    assert answer['status'] == 'answer'
    assert answer['display']['columns'] == ['measurementName', 'value', 'unit', 'source']
    assert [(f['recordId'], f['measureName'], f['value'], f['unit']) for f in answer['facts']] == [
        ('1_2', 'Readout', 0, '')]
    assert [source['sourceId'] for source in answer['sources']] == ['experiment:77']


@pytest.mark.parametrize('wording,slot,literal,allowed', [
    ('实验是 742 号，请继续查上一行。', 'experimentId', '742', True),
    ('实验是 742 号，请继续查刚才的那行。', 'experimentId', '742', True),
    ('属于实验 742，接着查即可。', 'experimentId', '742', True),
    ('I checked: experiment 742 is the right one.', 'experimentId', '742', True),
    ('Parent experiment ID: 742.', 'experimentId', '742', True),
    ('Do not use parent experiment ID: 742.', 'experimentId', '742', False),
    ('Its parent experiment is named “demo-catalog-title”.', 'experimentName', 'demo-catalog-title', True),
    ('The full experiment title is “demo-catalog-title”.', 'experimentName', 'demo-catalog-title', True),
    ('Found the exact title: demo-catalog-title', 'experimentName', 'demo-catalog-title', True),
    ('It belongs to the experiment named “demo-catalog-title”.', 'experimentName', 'demo-catalog-title', True),
    ('This record comes from an experiment called “demo-catalog-title”.', 'experimentName', 'demo-catalog-title', True),
    ('The measurement record was recorded in the experiment named “demo-catalog-title”.',
     'experimentName', 'demo-catalog-title', True),
    ('It belongs to the experiment named “demo-title?” .', 'experimentName', 'demo-title?', True),
    ('实验是 742 号，可能是 743 号。', 'experimentId', '742', False),
    ('Its parent experiment is not named “demo-catalog-title”.', 'experimentName', 'demo-catalog-title', False),
    ('The full experiment title is not “demo-catalog-title”.', 'experimentName', 'demo-catalog-title', False),
    ('For the table header, use the exact title: demo-catalog-title.', 'experimentName', 'demo-catalog-title', False),
    ('Found the exact title: demo-catalog-title Archive.', 'experimentName', 'demo-catalog-title', False),
    ('Found the exact title: demo-catalog-title. It is not the parent experiment.', 'experimentName', 'demo-catalog-title', False),
    ('Found the exact title: demo-catalog-title. Do not use it.', 'experimentName', 'demo-catalog-title', False),
    ('Found the exact title: demo-catalog-title. That is not the parent but experiment 743 is.',
     'experimentName', 'demo-catalog-title', False),
    ('It might belong to the experiment named “demo-catalog-title”.', 'experimentName', 'demo-catalog-title', False),
    ('It belongs to the experiment named “demo-catalog-title”?', 'experimentName', 'demo-catalog-title', False),
    ('It belongs to the experiment named “demo-catalog-title”, but I meant record Y_9.',
     'experimentName', 'demo-catalog-title', False),
    ('实验是 742 号，请查另一个实验。', 'experimentId', '742', False),
    ('属于实验 742，接着查实验 743 即可。', 'experimentId', '742', False),
])
@pytest.mark.parametrize('whole_quote', [False, True])
def test_parent_assertion_completes_only_the_pending_record(wording, slot, literal, allowed, whole_quote):
    question = 'What is the value and unit of record QA-2_5?'
    draft = {'action': {'tool': 'record_measurements', 'recordId': 'QA-2_5',
                        'target': {'type': 'experiment', 'mode': 'reference', 'reference': 'demonstrative'}},
             'presentation': {'format': 'table', 'columns': ['value', 'unit']}}
    supplied = {'decision': 'supply', slot: literal, 'quote': wording if whole_quote else literal}
    reads = []
    title = literal if slot == 'experimentName' else 'demo-catalog-title'

    def catalog(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(path)
        if path == '/api/experiment/view':
            return httpx.Response(200, json={'items': [{'ID': 742, 'name': title}]})
        return httpx.Response(200, json={'ID': 742, 'name': title, 'records': [
            {'ID': 'QA-2_5', 'name': 'Readout', 'value': 0, 'unit': ''}]})

    def proposal(payload):
        if 'missingExperiment' in payload:
            return supplied
        return {'action': {'tool': 'clarification', 'missingSlot': 'target', 'missingTarget': 'experiment'}}

    with scenario_client({question: draft, wording: proposal}, catalog) as client:
        client.get('/assistant/capabilities')
        waiting = ask(client, 'parent-missing', question)
        assert waiting['status'] == 'clarification' and not reads
        answer = ask(client, 'parent-assertion', wording, waiting)
    if not allowed:
        assert answer['status'] == 'clarification' and not reads
        return
    assert reads == (['/api/experiment/view'] if slot == 'experimentName' else []) + ['/api/experiment/detail/742']
    assert answer['display']['columns'] == ['value', 'unit']
    assert [(f['recordId'], f['value'], f['unit']) for f in answer['facts']] == [('QA-2_5', 0, '')]
    assert [s['sourceId'] for s in answer['sources']] == ['experiment:742']


@pytest.mark.parametrize('wording,allowed', [
    ('补上实验号：742。', True),
    ('补充实验编号：７４２。', True),
    ('742', True),
    ('７４２', True),
    ('补上实验号：743。', False),
    ('补上样本号：742。', False),
    ('先别查实验号：742。', False),
    ('表头写成实验号：742。', False),
    ('补上实验号：742。但它不是父实验。', False),
    ('补上实验号：742。但先不要查。', False),
    ('补上实验号：742，不是实验743。', True),
    ('补上实验号：742。但不是它而是实验 743。', False),
], ids=['parent-id', 'full-width-id', 'bare-id', 'bare-full-width-id', 'wrong-parent', 'sample-id', 'negated', 'display', 'withdraw', 'do-not-read', 'exclude-other',
        'replace-parent'])
@pytest.mark.parametrize('evidence_turn', ['current', 'previous'])
def test_a_parent_reply_cannot_turn_an_echo_of_the_saved_record_into_a_change(wording, allowed, evidence_turn):
    question = '请查记录 QA-2_5 的值和单位，带原记录链接。'
    initial = {'action': {'tool': 'record_measurements', 'recordId': 'QA-2_5',
                          'target': {'type': 'experiment', 'mode': 'reference', 'reference': 'demonstrative'}},
               'presentation': {'format': 'table', 'columns': ['value', 'unit', 'source']}}
    reply = {'decision': 'correct', 'experimentId': '742', 'recordId': 'QA-2_5',
             'recordQuote': wording if evidence_turn == 'current' else question}
    reads = []

    def catalog(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(request.url.path)
        return httpx.Response(200, json={'ID': 742, 'name': 'Run 742', 'records': [
            {'ID': 'QA-2_5', 'name': 'Measurement', 'value': 0, 'unit': ''}]})

    with scenario_client({question: initial, wording: reply}, catalog) as client:
        client.get('/assistant/capabilities')
        pending = ask(client, 'record-without-parent', question)
        assert pending['status'] == 'clarification' and not reads
        answer = ask(client, 'record-parent', wording, pending)
    if not allowed:
        assert answer['status'] == 'clarification' and not reads
        return
    assert reads == ['/api/experiment/detail/742']
    assert answer['display']['columns'] == ['value', 'unit', 'source']
    assert [(fact['recordId'], fact['value']) for fact in answer['facts']] == [('QA-2_5', 0)]
    assert [source['sourceId'] for source in answer['sources']] == ['experiment:742']


@pytest.mark.parametrize('shape', [
    'echoed-record', 'parent-only', 'replacement-without-quote',
    'two-parent-fields', 'conflicting-selection', 'negated-parent', 'history-only',
])
def test_correct_label_can_complete_only_the_saved_record(shape):
    record_id, other_record, parent = 'QB-8_6', 'QB-8_60', '638'
    columns = ['measurementName', 'value', 'unit', 'source']
    record_quote = f'记录 {record_id}'
    question = f'请查{record_quote}的测量名称、数值和单位，附来源。我的手记上只记了行号。'
    reply = f'补上所属实验号：{parent}。'
    decision = {'decision': 'correct', 'experimentId': parent, 'quote': reply}
    if shape == 'echoed-record':
        decision.update(recordId=record_id, recordQuote=None)
    elif shape == 'replacement-without-quote':
        decision.update(recordId=other_record, recordQuote=None)
    elif shape == 'two-parent-fields':
        decision['experimentName'] = 'Another fixture experiment'
    elif shape == 'conflicting-selection':
        reply += '也可以用实验 639。'
    elif shape == 'negated-parent':
        reply = f'不是实验 {parent}。'
        decision['quote'] = reply
    elif shape == 'history-only':
        reply = '我得再核对一下。'
        decision['quote'] = question

    draft = {
        'action': {'tool': 'record_measurements', 'recordId': record_id,
                   'target': {'type': 'experiment', 'mode': 'reference', 'reference': 'demonstrative'}},
        'presentation': {'columns': columns, 'includeSources': True},
        'requirements': [
            {'role': 'target', 'path': 'action.recordId', 'quote': record_quote, 'source': 'current'},
            {'role': 'presentation', 'path': 'presentation.columns', 'quote': '测量名称、数值和单位'},
            {'role': 'presentation', 'path': 'presentation.includeSources', 'quote': '附来源'},
        ],
        'unresolvedRequirements': ['action.target: 所属实验未提供'],
    }
    reads = []
    model_calls = []

    def supply(payload):
        pending = payload['missingExperiment']
        assert pending['question'] == question and pending['tool'] == 'record_measurements'
        assert pending['recordId'] == record_id and pending['presentation']['columns'] == columns
        assert pending['presentation'].get('includeSources', True)
        model_calls.append(payload.get('validationErrors'))
        return decision

    def catalog(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(request.url.path)
        assert request.url.path == f'/api/experiment/detail/{parent}'
        return httpx.Response(200, json={'ID': int(parent), 'name': 'Fixture experiment', 'records': [
            {'ID': other_record, 'name': 'Neighbor', 'value': 8, 'unit': 'AU'},
            {'ID': record_id, 'name': 'Saved reading', 'value': 0, 'unit': ''},
        ]})

    with scenario_client({question: draft, reply: supply}, catalog) as client:
        client.get('/assistant/capabilities')
        waiting = ask(client, 'record-needs-parent', question)
        assert waiting['status'] == 'clarification' and not waiting['facts'] and not waiting['sources']
        assert not reads
        response = client.post('/assistant/query', json={
            'requestId': 'correct-labelled-parent', 'scopeKey': 'fixture',
            'conversationId': waiting['conversationId'], 'message': reply,
        })

    if shape not in ('echoed-record', 'parent-only'):
        assert not reads and model_calls
        if response.status_code == 200:
            answer = response.json()
            assert answer['status'] == 'clarification' and not answer['facts'] and not answer['sources']
        else:
            assert_plan_unverified(response, 'correct-labelled-parent', waiting['conversationId'])
        return
    assert response.status_code == 200 and model_calls == [None], (response.status_code, model_calls)
    answer = response.json()
    assert reads == [f'/api/experiment/detail/{parent}']
    assert answer['status'] == 'answer' and answer['display']['columns'] == columns
    source_id = f'experiment:{parent}'
    assert [(row['recordId'], row['value'], row['unit'], row['sourceIds']) for row in answer['facts']] == [
        (record_id, 0, '', [source_id]),
    ]
    assert [item['sourceId'] for item in answer['sources']] == [source_id]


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


@pytest.mark.parametrize('reply,expected', [
    ('2030.08.17 Lagoon-X9 Set B。', 'match'),
    ('2030.08.17 Lagoon-X9 Set C。', 'no-match'),
    ('2030.08.17 Lagoon-X9 Set D。', 'ambiguous-title'),
    ('实验「Missing Lagoon」，记录更正为 DEMO-B。', 'corrected-no-match'),
    ('Maybe 2030.08.17 Lagoon-X9 Set B.', 'blocked'),
    ('Not 2030.08.17 Lagoon-X9 Set B.', 'blocked'),
    ('Sample 2030.08.17 Lagoon-X9 Set B.', 'blocked'),
    ("I don't know.", 'blocked'),
])
def test_abstention_checks_only_a_complete_title_for_an_exact_match(reply, expected):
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
            _, needle = request.url.params['filter'].split('#', 1)
            names = [
                {'ID': 77, 'name': title}, {'ID': 78, 'name': '2030.08.17 Lagoon-X9 Set C Archive'},
                {'ID': 79, 'name': '2030.08.17 Lagoon-X9 Set D'},
                {'ID': 80, 'name': '2030.08.17 Lagoon-X9 Set D'},
            ]
            return httpx.Response(200, json={'items': [item for item in names if needle in item['name']]})
        if path == '/api/experiment/summaries':
            return httpx.Response(404, json={'detail': 'Not Found'})
        assert path == '/api/experiment/detail/77'
        return httpx.Response(200, json={'ID': 77, 'name': title, 'records': [
            {'ID': 'DEMO-A', 'name': 'Readout', 'value': 0, 'unit': ''},
            {'ID': 'DEMO-B', 'name': 'Corrected readout', 'value': 2, 'unit': ''},
        ]})

    attempts = []

    def abstain(payload):
        attempts.append(payload['message'])
        if expected == 'corrected-no-match':
            return {'decision': 'correct', 'experimentName': 'Missing Lagoon', 'quote': '实验「Missing Lagoon」',
                    'recordId': 'DEMO-B', 'recordQuote': '记录更正为 DEMO-B'}
        return {'decision': 'unclear', 'quote': reply}

    supply = {'decision': 'supply', 'experimentId': '77', 'quote': '77'}
    with scenario_client({question: draft, reply: abstain, '77': supply}, catalog) as client:
        client.get('/assistant/capabilities')
        waiting = ask(client, 'waiting', question)
        assert waiting['status'] == 'clarification' and not reads
        answer = ask(client, 'title', reply, waiting)
        if expected == 'blocked':
            assert answer['status'] == 'clarification' and not reads
            return
        if expected != 'match':
            assert answer['status'] == 'clarification'
            assert reads == (['/api/experiment/view', '/api/experiment/summaries']
                             if expected == 'ambiguous-title' else ['/api/experiment/view'])
            assert not answer['facts'] and not answer['candidates']
            if expected == 'ambiguous-title':
                assert '实验编号' in answer['summary']
            reads.clear()
            answer = ask(client, 'supply-id', '77', answer)
    assert answer['status'] == 'answer' and attempts == [reply]
    if expected == 'match':
        assert reads.pop(0) == '/api/experiment/view'
    assert set(reads) == {'/api/experiment/detail/77'}
    assert [(item['recordId'], item['value']) for item in answer['facts']] == (
        [('DEMO-B', 2)] if expected == 'corrected-no-match' else [('DEMO-A', 0)])
    assert [item['sourceId'] for item in answer['sources']] == ['experiment:77']


@pytest.mark.parametrize('mode', ['legacy', 'v2'])
@pytest.mark.parametrize('variant,reply,allowed', [
    ('indexed-all-columns', 'Could you use experiment 17, please? Keep the columns I asked for.', True),
    ('indexed-missing-value', 'Could you use experiment 17, please? Keep the columns I asked for.', True),
    ('quoted-record-missing-value', 'Could you use experiment 17, and keep the columns I asked for?', True),
    ('single-quoted-record-missing-value', 'Could you use experiment 17, please? Keep the columns I asked for.', True),
    ('missing-exp-note-missing-value', 'Use experiment 17 please.', True),
    ('indexed-all-columns', 'Could you check experiment 17 is the right one?', False),
    ('indexed-all-columns', 'Could you use experiment 17, thanks?', False),
    ('indexed-all-columns', "Please don't use experiment 17.", False),
    ('indexed-all-columns', 'Could it be experiment 17?', False),
    ('indexed-all-columns', 'Experiment 17, please?', False),
], ids=[
    'indexed-all-polite', 'indexed-missing-value-polite', 'quoted-record-and-keep',
    'single-quoted-record-polite', 'missing-exp-note-use-please', 'check-is-right-one-rejected',
    'polite-thanks-question-rejected', 'contraction-dont-rejected', 'uncertain-could-it-be',
    'bare-please-question',
])
def test_record_missing_experiment_accepts_indexed_column_quotes_and_polite_reply(monkeypatch, mode, variant, reply, allowed):
    monkeypatch.setenv('GPCS_ASSISTANT_QUERY_ORCHESTRATOR_MODE', mode)
    first = 'What’s the exact reading saved for record 4_2? I need the measurement name, original unit and a source link.'
    record_quote = 'record 4_2'
    if variant == 'quoted-record-missing-value':
        first = 'What’s the exact reading saved for record "4_2"? I need the measurement name, original unit and a source link.'
        record_quote = 'record "4_2"'
    elif variant == 'single-quoted-record-missing-value':
        first = "What’s the exact reading saved for record '4_2'? I need the measurement name, original unit and a source link."
        record_quote = "record '4_2'"
    elif variant == 'missing-exp-note-missing-value':
        first = 'I will supply the experiment ID later. What’s the exact reading saved for record 4_2? I need the measurement name, original unit and a source link.'
    if variant in ('indexed-missing-value', 'quoted-record-missing-value', 'single-quoted-record-missing-value', 'missing-exp-note-missing-value'):
        columns = ['measurementName', 'unit', 'source']
        requirements = [
            {'quote': record_quote, 'role': 'target', 'path': 'action.recordId', 'source': 'current'},
            {'quote': 'measurement name', 'role': 'presentation', 'path': 'presentation.columns[0]', 'source': 'current'},
            {'quote': 'original unit', 'role': 'presentation', 'path': 'presentation.columns[1]', 'source': 'current'},
            {'quote': 'source link', 'role': 'presentation', 'path': 'presentation.columns[2]', 'source': 'current'},
        ]
    else:
        columns = ['measurementName', 'value', 'unit', 'source']
        requirements = [
            {'quote': 'record 4_2', 'role': 'target', 'path': 'action.recordId', 'source': 'current'},
            {'quote': 'measurement name', 'role': 'presentation', 'path': 'presentation.columns[0]', 'source': 'current'},
            {'quote': 'original unit', 'role': 'presentation', 'path': 'presentation.columns[2]', 'source': 'current'},
            {'quote': 'source link', 'role': 'presentation', 'path': 'presentation.columns[3]', 'source': 'current'},
        ]
    draft = {
        'action': {'tool': 'record_measurements', 'recordId': '4_2',
                   'target': {'mode': 'reference', 'reference': 'demonstrative', 'type': 'experiment'}},
        'presentation': {'columns': columns, 'includeSources': True},
        'requirements': requirements,
        'unresolvedRequirements': ['Owning experiment not identified'],
        'continuation': 'new',
    }
    reads = []

    def catalog(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(path)
        assert path == '/api/experiment/detail/17'
        return httpx.Response(200, json={'ID': 17, 'name': '2022.10.12 MG1655 M9-glu 11h', 'records': [
            {'ID': '4_2', 'name': 'FLUO500/530', 'value': 10140, 'unit': ''},
            {'ID': '4_20', 'name': 'OD600', 'value': 0.5, 'unit': ''},
        ]})

    def second_turn(payload):
        if mode == 'v2':
            assert 'pendingTask' in payload
            assert payload['pendingTask']['verified']['action']['recordId'] == '4_2'
            return {
                'continuation': 'clarification',
                'action': {'tool': 'record_measurements', 'recordId': '4_2',
                           'target': {'mode': 'id', 'type': 'experiment', 'id': '17'}},
            }
        assert 'missingExperiment' in payload
        assert payload['missingExperiment']['recordId'] == '4_2'
        return {'decision': 'supply', 'experimentId': '17', 'experimentName': None, 'quote': 'experiment 17'}

    with scenario_client({first: [draft, {'changes': []}], reply: second_turn}, catalog) as client:
        client.get('/assistant/capabilities')
        common = {'scopeKey': 'fixture', 'locale': 'en'}
        first_resp = client.post('/assistant/query', json=common | {'requestId': 'record-resume-t1', 'message': first})
        assert first_resp.status_code == 200, first_resp.text
        waiting = first_resp.json()
        assert waiting['status'] == 'clarification' and 'experiment' in waiting['summary'].casefold()
        assert not waiting['facts'] and not waiting['sources'] and reads == []
        second_resp = client.post('/assistant/query', json=common | {
            'requestId': 'record-resume-t2', 'message': reply, 'conversationId': waiting['conversationId'],
        })
        assert second_resp.status_code == 200, second_resp.text
        answer = second_resp.json()

    if not allowed:
        assert answer['status'] == 'clarification' and reads == []
        assert not answer['facts'] and not answer['sources']
        return
    assert reads == ['/api/experiment/detail/17']
    assert answer['status'] == 'answer'
    assert answer['display']['columns'] == ['measurementName', 'value', 'unit', 'source']
    assert [(f['experimentId'], f['recordId'], f['measureName'], f['value'], f['unit'])
            for f in answer['facts']] == [('17', '4_2', 'FLUO500/530', 10140, '')]
    assert [s['sourceId'] for s in answer['sources']] == ['experiment:17']


@pytest.mark.parametrize('reply,allowed', [
    ('Could you use "Growth assay", please? Keep the columns I asked for.', True),
    ('Could you use "Growth assay" please?', True),
    ("Could you use 'Growth assay', please?", True),
    ('Could you check "Growth assay" is the right one?', False),
    ('Please don\'t use "Growth assay".', False),
], ids=['quoted-title-comma-please', 'quoted-title-please', 'single-quoted-title-please', 'quoted-title-check-right', 'quoted-title-dont'])
def test_record_missing_experiment_polite_quoted_title_reply(reply, allowed):
    first = 'What’s the exact reading saved for record 4_2? I need the measurement name, original unit and a source link.'
    draft = {
        'action': {'tool': 'record_measurements', 'recordId': '4_2',
                   'target': {'mode': 'reference', 'reference': 'demonstrative', 'type': 'experiment'}},
        'presentation': {'columns': ['measurementName', 'unit', 'source'], 'includeSources': True},
        'requirements': [
            {'quote': 'record 4_2', 'role': 'target', 'path': 'action.recordId', 'source': 'current'},
            {'quote': 'measurement name', 'role': 'presentation', 'path': 'presentation.columns[0]', 'source': 'current'},
            {'quote': 'original unit', 'role': 'presentation', 'path': 'presentation.columns[1]', 'source': 'current'},
            {'quote': 'source link', 'role': 'presentation', 'path': 'presentation.columns[2]', 'source': 'current'},
        ],
        'unresolvedRequirements': ['Owning experiment not identified'],
        'continuation': 'new',
    }
    reads = []

    def catalog(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        reads.append(path)
        if path == '/api/experiment/view':
            return httpx.Response(200, json={'items': [{'ID': 17, 'name': 'Growth assay'}]})
        return httpx.Response(200, json={'ID': 17, 'name': 'Growth assay', 'records': [
            {'ID': '4_2', 'name': 'FLUO500/530', 'value': 10140, 'unit': ''},
        ]})

    supply = {'decision': 'supply', 'experimentName': 'Growth assay', 'quote': 'Growth assay'}
    with scenario_client({first: [draft, {'changes': []}], reply: supply}, catalog) as client:
        client.get('/assistant/capabilities')
        waiting = ask(client, 'title-t1', first)
        assert waiting['status'] == 'clarification' and reads == []
        answer = ask(client, 'title-t2', reply, waiting)
    if not allowed:
        assert answer['status'] == 'clarification' and reads == []
        return
    assert reads == ['/api/experiment/view', '/api/experiment/detail/17']
    assert answer['status'] == 'answer'
    assert answer['display']['columns'] == ['measurementName', 'value', 'unit', 'source']


@pytest.mark.parametrize('message,initial_columns,quotes,expected_columns', [
    ("What's the exact reading saved for record 4_2 in experiment 17? Omit the value; show the measurement name and unit.",
     ['measurementName', 'unit'], [('measurement name', 0), ('unit', 1)], ['measurementName', 'unit']),
    ("What's the exact reading saved for record 4_2 in experiment 17? Limit the output to measurement name and unit.",
     ['measurementName', 'unit'], [('measurement name', 0), ('unit', 1)], ['measurementName', 'unit']),
    ("What's the exact reading saved for record 4_2 in experiment 17? No values needed; show measurement name and unit.",
     ['measurementName', 'unit'], [('measurement name', 0), ('unit', 1)], ['measurementName', 'unit']),
    ("What's the exact reading saved for record 4_2 in experiment 17? Leave out the value; show measurement name and unit.",
     ['measurementName', 'unit'], [('measurement name', 0), ('unit', 1)], ['measurementName', 'unit']),
    ("What's the exact reading saved for record 4_2 in experiment 17? Hide the value; show measurement name and unit.",
     ['measurementName', 'unit'], [('measurement name', 0), ('unit', 1)], ['measurementName', 'unit']),
    ('查实验 17 中记录 4_2 的读数。去掉数值，只给测量名和单位。',
     ['measurementName', 'unit'], [('测量名', 0), ('单位', 1)], ['measurementName', 'unit']),
    ("What's the exact reading and saved value for record 4_2 in experiment 17? I need the measurement name, unit and source link.",
     ['measurementName', 'unit', 'source'], [('measurement name', 0), ('unit', 1), ('source link', 2)],
     ['measurementName', 'value', 'unit', 'source']),
    ("I don't know the experiment for record ID 4_2. What's the exact reading saved for record 4_2 in experiment 17? I need the measurement name, unit, and source link.",
     ['measurementName', 'unit', 'source'], [('measurement name', 0), ('unit', 1), ('source link', 2)],
     ['measurementName', 'value', 'unit', 'source']),
    ("I don't have the experiment ID, only the record ID 4_2. What's the exact reading saved for record 4_2 in experiment 17? I need the measurement name, unit, and source link.",
     ['measurementName', 'unit', 'source'], [('measurement name', 0), ('unit', 1), ('source link', 2)],
     ['measurementName', 'value', 'unit', 'source']),
], ids=[
    'omit-value', 'limit-output', 'no-values-plural', 'leave-out-value', 'hide-value', 'zh-drop-value',
    'duplicate-value-synonym-index-shift', 'dont-know-exp-keeps-value', 'dont-have-only-record-id-keeps-value',
])
def test_record_projection_respects_explicit_value_omission_and_column_index_alignment(
        message, initial_columns, quotes, expected_columns):
    target_quote = '实验 17' if '实验 17' in message else 'experiment 17'
    record_quote = '记录 4_2' if '记录 4_2' in message else 'record 4_2'
    draft = {
        'action': {'tool': 'record_measurements', 'recordId': '4_2',
                   'target': {'mode': 'id', 'type': 'experiment', 'id': '17'}},
        'presentation': {'columns': initial_columns, 'includeSources': 'source' in expected_columns},
        'requirements': [
            {'quote': target_quote, 'role': 'target', 'path': 'action.target.id', 'source': 'current'},
            {'quote': record_quote, 'role': 'target', 'path': 'action.recordId', 'source': 'current'},
            *[{'quote': quote, 'role': 'presentation', 'path': f'presentation.columns[{index}]', 'source': 'current'}
              for quote, index in quotes],
        ],
    }
    plan = QueryPlan.model_validate(draft)
    record_projection(plan, message)
    assert plan.presentation.columns == expected_columns
    expected_paths = ['action.target.id', 'action.recordId'] + (
        ['presentation.columns[0]', 'presentation.columns[2]', 'presentation.columns[3]']
        if 'value' in expected_columns else
        ['presentation.columns[0]', 'presentation.columns[1]']
    )
    assert [item.path for item in plan.requirements] == expected_paths
    assert validate_plan(plan, message, repair_fields=set()) == []

    def catalog(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        assert request.url.path == '/api/experiment/detail/17'
        return httpx.Response(200, json={'ID': 17, 'name': 'Exp 17', 'records': [
            {'ID': '4_2', 'name': 'FLUO500/530', 'value': 10140, 'unit': ''},
        ]})

    with scenario_client({message: draft}, catalog) as client:
        client.get('/assistant/capabilities')
        answer = ask(client, 'proj-public', message)
    assert answer['status'] == 'answer'
    assert answer['display']['columns'] == expected_columns


@pytest.mark.parametrize('message,expected', [
    ('排除空值，列出命中的实验。', True),
    ('去掉冗余列，给出命中实验编号和匹配记录号。', True),
    ('Omit the source column, list the matching experiments.', True),
    ("Don't list the matching experiments.", False),
    ('don’t list the matching experiments.', False),
])
def test_matched_experiment_rows_ignores_omitted_field_in_earlier_comma_clause(message, expected):
    assert matched_experiment_rows(message) is expected
