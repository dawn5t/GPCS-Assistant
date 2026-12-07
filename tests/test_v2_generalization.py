"""Behavior tests for v2 generalization across hosts, direct scopes, revisions, clarifications and follow-ups."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from assistant.App import create_app
from assistant.Settings import Settings
from ModelReplies import model_content


def _v2_client(proposals, upstream, **settings):
    calls: list[dict] = []

    def model(request):
        payload = json.loads(json.loads(request.content)['messages'][-1]['content'])
        calls.append(payload)
        entry = proposals[payload['message']]
        if callable(entry):
            reply = entry(payload)
        elif isinstance(entry, list):
            index = min(len([c for c in calls if c['message'] == payload['message']]) - 1, len(entry) - 1)
            reply = entry[index]
        else:
            reply = entry
        content = reply if isinstance(reply, str) else model_content(request, reply)
        return httpx.Response(200, json={'choices': [{'message': {'content': content}, 'finish_reason': 'stop'}]})

    config = Settings(
        access_mode='shared', scope_confirmed=True, scope_key='fixture',
        gpcs_url='http://fixture', model_url='http://model/v1', model_name='fixture',
        query_orchestrator_mode='v2', max_model_calls=2, **settings,
    )
    client = TestClient(create_app(
        config, gpcs_transport=httpx.MockTransport(upstream), model_transport=httpx.MockTransport(model),
    ))
    return client, calls


def _ask(client, request_id, message, prior=None, locale='en', **fields):
    body = {'requestId': request_id, 'scopeKey': 'fixture', 'locale': locale, 'message': message, **fields}
    if prior is not None:
        body['conversationId'] = prior['conversationId']
    response = client.post('/assistant/query', json=body)
    assert response.status_code == 200, response.text
    return response.json()


def _search_upstream(*, items=None):
    queries: list[dict] = []

    def handler(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        if path == '/api/experiment/search':
            hosts = request.url.params.get_list('host')
            conds = [json.loads(v) for v in request.url.params.get_list('condition')]
            queries.append({'hosts': hosts, 'conditions': conds})
            checks = [{'field': field, 'state': 'present'} for field in dict.fromkeys(c['field'] for c in conds)]
            return httpx.Response(200, json={
                'items': items or [], 'total': len(items or []), 'hasMore': False,
                'nextCursor': None, 'generation': 'g1', 'conditionFieldChecks': checks,
            })
        raise AssertionError(f'Unexpected GPCS request: {path}')

    return handler, queries


def _part_assoc_upstream(part_id='21', direct_ids=('101',), context_ids=('102',), duplicate_parts=None):
    calls: list[tuple[str, list[tuple[str, str]]]] = []

    def handler(request):
        path = request.url.path
        params = list(request.url.params.multi_items())
        calls.append((path, params))
        if path == '/api/part/view':
            if request.url.params.get('filter') and duplicate_parts is not None:
                return httpx.Response(200, json={'items': duplicate_parts})
            return httpx.Response(200, json={'items': []})
        if path.startswith('/api/part/detail/'):
            pid = int(path.rsplit('/', 1)[-1])
            matched = next((item for item in (duplicate_parts or []) if item['ID'] == pid), None)
            return httpx.Response(200, json={'ID': pid, 'name': matched['name'] if matched else f'Part-{pid}'})
        if path == f'/api/part/{part_id}/experiments':
            rel = request.url.params.get('relation', 'all')
            rows = []
            if rel in ('all', 'direct'):
                rows.extend({
                    'experimentId': int(eid), 'name': f'Exp-{eid}', 'relation': 'direct',
                    'methodId': None, 'methodName': None, 'methodState': 'unregistered', 'methodSourceState': 'null',
                    'evidence': {'recordId': 'r1', 'recordIndex': 0, 'contextId': None}, 'missing': [],
                } for eid in direct_ids)
            if rel in ('all', 'context'):
                rows.extend({
                    'experimentId': int(eid), 'name': f'Exp-{eid}', 'relation': 'context',
                    'methodId': None, 'methodName': None, 'methodState': 'unregistered', 'methodSourceState': 'null',
                    'evidence': {'recordId': 'r2', 'recordIndex': 1, 'contextId': 5}, 'missing': [],
                } for eid in context_ids)
            return httpx.Response(200, json={
                'partId': int(part_id), 'generation': 'g1', 'items': rows, 'total': len(rows),
                'counts': {
                    'directExperiments': len(direct_ids),
                    'contextExperiments': len(context_ids),
                    'allExperiments': len(set(direct_ids) | set(context_ids)),
                },
                'partial': False, 'hasMore': False, 'nextCursor': None,
            })
        if path == f'/api/part/{part_id}/relationships':
            return httpx.Response(200, json={
                'entityType': 'part', 'entityID': int(part_id), 'kind': request.url.params.get('kind', 'direct-records'),
                'indexVersion': 'v1', 'partial': False,
                'items': [{'experimentID': int(direct_ids[0]), 'recordID': 'r1', 'partIDs': [int(part_id)]}],
                'pagination': {
                    'page': int(request.url.params.get('page', 1)),
                    'pageSize': int(request.url.params.get('pageSize', 20)),
                    'total': 1, 'hasMore': False,
                },
            })
        if path.startswith('/api/experiment/detail/'):
            eid = int(path.rsplit('/', 1)[-1])
            return httpx.Response(200, json={
                'ID': eid, 'name': f'Exp-{eid}', 'methodID': None,
                'records': [{'ID': 'r1', 'name': 'OD600', 'value': 0.5, 'unit': 'AU', 'partIDs': [int(part_id)]}],
            })
        raise AssertionError(f'Unexpected GPCS request: {path}')

    return handler, calls


# --- R1: Exact host literal preservation ---

@pytest.mark.parametrize('question,locale', [
    ('Run a search for exact host E. coli with Strain equal to K12.', 'en'),
    ('请限定宿主精确写作 E. coli，检索 Strain 等于 K12 的实验。', 'zh'),
])
def test_exact_host_abbreviation_is_preserved_verbatim(question, locale):
    proposal = {
        'action': {
            'tool': 'experiment_search',
            'hosts': [{'value': 'E. coli', 'match': 'exact'}],
            'conditions': [{'field': 'Strain', 'op': 'eq', 'value': 'K12'}],
        },
    }
    handler, queries = _search_upstream()
    client, _ = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'exact-ecoli', question, locale=locale)
    assert ans['status'] == 'empty'
    assert queries[0]['hosts'] == ['E. coli']
    assert ans['appliedQuery']['hosts'] == [{'value': 'E. coli', 'match': 'exact'}]


def test_exact_host_request_rejects_unrequested_species_expansion_and_recovers():
    question = 'Find experiments with exact host E. coli where Medium equals M9.'
    bad = {
        'action': {
            'tool': 'experiment_search',
            'hosts': [{'value': 'Escherichia coli', 'match': 'exact'}],
            'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'M9'}],
        },
    }
    good = {
        'action': {
            'tool': 'experiment_search',
            'hosts': [{'value': 'E. coli', 'match': 'exact'}],
            'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'M9'}],
        },
    }
    handler, queries = _search_upstream()
    client, calls = _v2_client({question: [bad, good]}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'reject-expand', question, locale='en')
    assert ans['status'] == 'empty'
    assert len(calls) == 2
    assert queries[0]['hosts'] == ['E. coli']


# --- R2: Direct-association scope symmetry & experiment nouns ---

def test_direct_characterization_verbs_ground_direct_only_scope():
    question = 'List every assay that directly quantified the open part, returning experiment IDs and links.'
    proposal = {
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'reference', 'type': 'part', 'reference': 'page'},
            'relationshipKinds': ['direct-records'],
            'resultRange': 'all',
        },
        'scopeQuote': 'directly quantified',
        'presentation': {'format': 'table', 'columns': ['experimentId', 'source']},
    }
    handler, gpcs_calls = _part_assoc_upstream(part_id='21')
    client, model_calls = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'direct-quant', question, pageObject={'type': 'part', 'id': '21'})
    assert ans['status'] == 'answer'
    assert len(model_calls) == 1
    assert [row['experimentId'] for row in ans['partExperiments']['experiments']] == ['101']
    assert any(path == '/api/part/21/experiments' and ('relation', 'direct') in params for path, params in gpcs_calls)


def test_direct_only_assay_wording_rejects_unrequested_context_scope():
    question = 'Pull up every catalog assay that directly measured part 21 with experiment IDs and links.'
    too_broad = {
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'id', 'type': 'part', 'id': '21'},
            'relationshipKinds': ['direct-records', 'context-records'],
            'resultRange': 'all',
        },
        'scopeQuote': 'directly measured',
        'presentation': {'format': 'table', 'columns': ['experimentId', 'source']},
    }
    fixed = {
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'id', 'type': 'part', 'id': '21'},
            'relationshipKinds': ['direct-records'],
            'resultRange': 'all',
        },
        'scopeQuote': 'directly measured',
        'presentation': {'format': 'table', 'columns': ['experimentId', 'source']},
    }
    handler, gpcs_calls = _part_assoc_upstream(part_id='21')
    client, model_calls = _v2_client({question: [too_broad, fixed]}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'direct-enforce', question)
    assert ans['status'] == 'answer'
    assert len(model_calls) == 2
    assert [row['experimentId'] for row in ans['partExperiments']['experiments']] == ['101']
    assert any(path == '/api/part/21/experiments' and ('relation', 'direct') in params for path, params in gpcs_calls)


# --- R3: SearchGuard regex hardening ---

def test_preposition_under_before_host_does_not_trigger_lt_operator():
    question = 'Check our catalog under exact host label Host-K for any assay whose record-level Medium equals M9.'
    proposal = {
        'action': {
            'tool': 'experiment_search',
            'hosts': [{'value': 'Host-K', 'match': 'exact'}],
            'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'M9', 'scope': 'record'}],
        },
    }
    handler, queries = _search_upstream()
    client, model_calls = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'under-host', question)
    assert ans['status'] == 'empty'
    assert len(model_calls) == 1
    assert queries[0]['hosts'] == ['Host-K']
    assert queries[0]['conditions'][0]['op'] == 'eq'


def test_narrative_group_word_not_double_counted_alongside_member_species():
    question = '为了复核多批次酵母数据，请按精确匹配宿主 Saccharomyces cerevisiae 且 Condition 为 SD-16h 检索实验。'
    proposal = {
        'action': {
            'tool': 'experiment_search',
            'hosts': [{'value': 'Saccharomyces cerevisiae', 'match': 'exact'}],
            'conditions': [{'field': 'Condition', 'op': 'eq', 'value': 'SD-16h'}],
        },
    }
    handler, queries = _search_upstream()
    client, model_calls = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'yeast-prose', question, locale='zh')
    assert ans['status'] == 'empty'
    assert len(model_calls) == 1
    assert queries[0]['hosts'] == ['Saccharomyces cerevisiae']


def test_natural_constraint_removal_verb_lift_accepted_on_search_revision():
    t1 = 'Find experiments for exact host Host-K with Strain equal to MG1 and Role equal to control.'
    t2 = 'Now lift the Role restriction and re-run with the same host and Strain criterion.'
    p1 = {
        'action': {
            'tool': 'experiment_search',
            'hosts': [{'value': 'Host-K', 'match': 'exact'}],
            'conditions': [
                {'field': 'Strain', 'op': 'eq', 'value': 'MG1'},
                {'field': 'Role', 'op': 'eq', 'value': 'control'},
            ],
        },
    }
    p2 = {
        'continuation': 'revision',
        'basis': 'last',
        'action': {
            'tool': 'experiment_search',
            'hosts': [{'value': 'Host-K', 'match': 'exact'}],
            'conditions': [{'field': 'Strain', 'op': 'eq', 'value': 'MG1'}],
            'removeConditions': ['Role'],
        },
    }
    handler, queries = _search_upstream()
    client, _ = _v2_client({t1: p1, t2: p2}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = _ask(client, 'lift-1', t1)
        r2 = _ask(client, 'lift-2', t2, prior=r1)
    assert r2['status'] == 'empty'
    assert [c['field'] for c in queries[1]['conditions']] == ['Strain']


# --- R4: Clarification & retry unlock consistency ---

def test_deferred_condition_value_not_entered_yet_clarifies_and_resumes():
    t1 = 'Filter exact host Saccharomyces cerevisiae by a record-level Medium constraint; I have not entered the Medium string yet.'
    t2 = 'The literal Medium label is M9-Gal.'
    p1 = {
        'action': {
            'tool': 'experiment_search',
            'hosts': [{'value': 'Saccharomyces cerevisiae', 'match': 'exact'}],
            'conditions': [],
        },
        'unresolvedRequirements': ['Medium constraint value (not yet provided)'],
    }
    p2 = {
        'continuation': 'clarification',
        'action': {
            'tool': 'experiment_search',
            'hosts': [{'value': 'Saccharomyces cerevisiae', 'match': 'exact'}],
            'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'M9-Gal', 'scope': 'record'}],
        },
    }
    handler, queries = _search_upstream()
    client, _ = _v2_client({t1: p1, t2: p2}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = _ask(client, 'def-1', t1)
        assert r1['status'] == 'clarification'
        assert queries == []
        r2 = _ask(client, 'def-2', t2, prior=r1)
    assert r2['status'] == 'empty'
    assert queries[0]['hosts'] == ['Saccharomyces cerevisiae']
    assert queries[0]['conditions'][0]['value'] == 'M9-Gal'


def test_unresolved_search_requirements_allows_switching_to_clarification():
    question = 'Search exact host Host-K for a pending custom filter whose exact value is still missing.'
    call1 = {
        'action': {
            'tool': 'experiment_search',
            'hosts': [{'value': 'Host-K', 'match': 'exact'}],
            'conditions': [],
        },
        'unresolvedRequirements': ['Missing exact value for custom filter'],
    }
    call2 = {
        'continuation': 'clarification',
        'action': {'tool': 'clarification', 'reason': 'missing_condition_value', 'missingSlot': 'condition'},
    }
    handler, queries = _search_upstream()
    client, model_calls = _v2_client({question: [call1, call2]}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'unlock-clarify', question)
    assert ans['status'] == 'clarification'
    assert len(model_calls) == 2
    assert queries == []


def test_whole_experiment_measurements_across_other_parts_clarifies_with_assay_noun():
    question = (
        'Can one lookup find every assay that directly measured part 21 and simultaneously '
        'export every internal measurement row from those assays, even rows recorded on completely different parts?'
    )
    proposal = {
        'action': {
            'tool': 'clarification',
            'reason': 'association_context_measurements',
            'missingSlot': 'relationship',
        },
    }
    handler, gpcs_calls = _part_assoc_upstream(part_id='21')
    client, model_calls = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'cross-part-rows', question)
    assert ans['status'] == 'clarification'
    assert len(model_calls) == 1
    assert not any('/experiments' in path for path, _ in gpcs_calls)


# --- R5: Multi-turn target resolution symmetry ---

def test_previous_experiment_id_binding_with_chinese_back_reference_executes():
    t1 = '查实验 77 里记录 2_1 的测量名称、数值、单位和来源。'
    t2 = '顺手也查一下刚才这个实验登记了哪项方法，附上来源链接。'

    def upstream(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        if path == '/api/experiment/detail/77':
            return httpx.Response(200, json={
                'ID': 77, 'name': 'Exp-77', 'methodID': 9,
                'records': [{'ID': '2_1', 'name': 'OD', 'value': 1.2, 'unit': '', 'sampleID': 'S1'}],
            })
        if path == '/api/method/detail/9':
            return httpx.Response(200, json={'ID': 9, 'name': 'Method-9', 'operations': []})
        raise AssertionError(f'Unexpected GPCS request: {path}')

    p1 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '77'}, 'recordId': '2_1'},
        'presentation': {'columns': ['measurementName', 'value', 'unit', 'source']},
    }
    p2 = {
        'action': {'tool': 'experiment_method', 'target': {'mode': 'id', 'type': 'experiment', 'id': '77'}, 'content': 'registration'},
        'targetQuote': '刚才这个实验',
    }
    client, model_calls = _v2_client({t1: p1, t2: p2}, upstream)
    with client:
        client.get('/assistant/capabilities')
        r1 = _ask(client, 'prev-1', t1, locale='zh')
        r2 = _ask(client, 'prev-2', t2, prior=r1, locale='zh')
    assert r2['status'] == 'answer'
    assert r2['experimentMethod']['experimentId'] == '77'
    assert r2['experimentMethod']['methodId'] == '9'
    assert len(model_calls) == 2


def test_planless_target_clarification_rejects_redundant_reask_when_user_gives_explicit_id():
    t1 = 'Two lab notes conflict over row 3_1: one says experiment 11 and the other says experiment 12. Confirm which experiment before fetching.'
    t2 = 'Let us use experiment 12 — please pull row 3_1 with metric name, value, unit and source.'

    def upstream(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        if path == '/api/experiment/detail/12':
            return httpx.Response(200, json={
                'ID': 12, 'name': 'Exp-12', 'methodID': None,
                'records': [{'ID': '3_1', 'name': 'OD', 'value': 0.5, 'unit': '', 'sampleID': 'S1'}],
            })
        raise AssertionError(f'Unexpected GPCS request: {path}')

    p1 = {
        'action': {'tool': 'clarification', 'reason': 'ambiguous_target', 'missingSlot': 'target', 'missingTarget': 'experiment'},
    }
    p2_bad = {
        'continuation': 'clarification',
        'action': {'tool': 'clarification', 'reason': 'ambiguous_target', 'missingSlot': 'target', 'missingTarget': 'experiment'},
    }
    p2_good = {
        'continuation': 'clarification',
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '12'}, 'recordId': '3_1'},
        'presentation': {'columns': ['measurementName', 'value', 'unit', 'source']},
    }
    client, model_calls = _v2_client({t1: p1, t2: [p2_bad, p2_good]}, upstream)
    with client:
        client.get('/assistant/capabilities')
        r1 = _ask(client, 'conflict-1', t1)
        assert r1['status'] == 'clarification'
        r2 = _ask(client, 'conflict-2', t2, prior=r1)
    assert r2['status'] == 'answer'
    assert r2['facts'][0]['experimentId'] == '12'
    assert r2['facts'][0]['recordId'] == '3_1'
    assert len(model_calls) == 3


# --- R6: Named part association wrong tool retry ---

def test_named_part_association_wrong_object_details_recovers_to_duplicate_candidates():
    question = '我想查元件名称 DemoDup 关联到的全部实验，要是库里有多个重名元件请先列出候选项。'
    bad = {
        'action': {
            'tool': 'object_details',
            'target': {'mode': 'name', 'type': 'part', 'value': 'DemoDup', 'match': 'exact'},
            'fields': ['records'],
        },
        'presentation': {'columns': ['experimentId', 'source']},
    }
    good = {
        'continuation': 'revision',
        'basis': 'failed',
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'name', 'type': 'part', 'value': 'DemoDup', 'match': 'exact'},
            'relationshipKinds': ['direct-records', 'context-records'],
            'resultRange': 'all',
        },
        'presentation': {'columns': ['experimentId', 'source']},
    }
    dups = [{'ID': 31, 'name': 'DemoDup'}, {'ID': 32, 'name': 'DemoDup'}]
    handler, _ = _part_assoc_upstream(duplicate_parts=dups)
    client, model_calls = _v2_client({question: [bad, good]}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'dup-part', question, locale='zh')
    assert ans['status'] == 'clarification'
    assert {c['id'] for c in ans['candidates']} == {'31', '32'}
    assert len(model_calls) == 2
    assert 'part_experiments' in ' '.join(model_calls[1]['validationFeedback'])
    assert 'fields' in ' '.join(model_calls[1]['validationFeedback'])


def test_direct_or_context_union_still_runs_both_scopes():
    question = 'List every study associated with part 21 via direct measurement or genetic context.'
    proposal = {
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'id', 'type': 'part', 'id': '21'},
            'relationshipKinds': ['direct-records', 'context-records'],
            'resultRange': 'all',
        },
        'presentation': {'format': 'table', 'columns': ['experimentId', 'source']},
    }
    handler, gpcs_calls = _part_assoc_upstream(part_id='21')
    client, model_calls = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'union-both', question)
    assert ans['status'] == 'answer'
    assert len(model_calls) == 1
    assert any(path == '/api/part/21/experiments' and ('relation', 'all') in params for path, params in gpcs_calls)


def test_page_vs_previous_conflict_with_bare_pronoun_does_not_silently_accept_previous_id():
    t1 = '查实验 77 里记录 2_1 的测量名称、数值、单位和来源。'
    t2 = '它的登记方法是什么？'

    def upstream(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        if path == '/api/experiment/detail/77':
            return httpx.Response(200, json={
                'ID': 77, 'name': 'Exp-77', 'methodID': 9,
                'records': [{'ID': '2_1', 'name': 'OD', 'value': 1.2, 'unit': '', 'sampleID': 'S1'}],
            })
        raise AssertionError(f'Unexpected GPCS request: {path}')

    p1 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '77'}, 'recordId': '2_1'},
        'presentation': {'columns': ['measurementName', 'value', 'unit', 'source']},
    }
    p2_bad = {
        'action': {'tool': 'experiment_method', 'target': {'mode': 'id', 'type': 'experiment', 'id': '77'}, 'content': 'registration'},
    }
    p2_clarify = {
        'action': {'tool': 'experiment_method', 'target': {'mode': 'reference', 'type': 'experiment', 'reference': 'demonstrative'}, 'content': 'registration'},
    }
    client, model_calls = _v2_client({t1: p1, t2: [p2_bad, p2_clarify]}, upstream)
    with client:
        client.get('/assistant/capabilities')
        r1 = _ask(client, 'ambig-1', t1, locale='zh')
        r2 = _ask(client, 'ambig-2', t2, prior=r1, locale='zh', pageObject={'type': 'experiment', 'id': '88'})
    assert r2['status'] == 'clarification'
    assert len(model_calls) == 3


# --- Dual-review regression coverage (R1–R5 edge cases) ---

@pytest.mark.parametrize('question,field,good_op,val,unit', [
    ('Find experiments where Time is under 12 h.', 'Time', 'lt', 12, 'h'),
    ('Find experiments where Temperature is over 30 C.', 'Temperature', 'gt', 30, 'C'),
])
def test_numeric_under_and_over_enforce_strict_bounds_and_reject_eq(question, field, good_op, val, unit):
    bad_eq = {
        'action': {
            'tool': 'experiment_search',
            'hosts': [],
            'conditions': [{'field': field, 'op': 'eq', 'value': val, 'unit': unit}],
        },
    }
    good = {
        'action': {
            'tool': 'experiment_search',
            'hosts': [],
            'conditions': [{'field': field, 'op': good_op, 'value': val, 'unit': unit}],
        },
    }
    handler, queries = _search_upstream()
    client, calls = _v2_client({question: [bad_eq, good]}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, f'num-bound-{good_op}', question)
    assert ans['status'] == 'empty'
    assert len(calls) == 2
    assert queries[0]['conditions'][0]['op'] == good_op


def test_literal_host_cue_preserves_chinese_literal_and_ignores_literal_condition_field():
    q_literal_host = '请限定宿主精确写作 酿酒酵母，检索 Strain 等于 K12 的实验。'
    p_literal_host = {
        'action': {
            'tool': 'experiment_search',
            'hosts': [{'value': '酿酒酵母', 'match': 'exact'}],
            'conditions': [{'field': 'Strain', 'op': 'eq', 'value': 'K12'}],
        },
    }
    q_literal_field = '查找宿主为酿酒酵母且字面字段 Condition 等于 Alpha 的实验。'
    p_literal_field = {
        'action': {
            'tool': 'experiment_search',
            'hosts': [{'value': 'Saccharomyces cerevisiae', 'match': 'exact'}],
            'conditions': [{'field': 'Condition', 'op': 'eq', 'value': 'Alpha'}],
        },
    }
    handler, queries = _search_upstream()
    client, _ = _v2_client({q_literal_host: p_literal_host, q_literal_field: p_literal_field}, handler)
    with client:
        client.get('/assistant/capabilities')
        _ask(client, 'lit-host', q_literal_host, locale='zh')
        _ask(client, 'lit-field', q_literal_field, locale='zh')
    assert queries[0]['hosts'] == ['酿酒酵母']
    assert queries[1]['hosts'] == ['Saccharomyces cerevisiae']


def test_host_label_revision_rejects_unrequested_species_expansion():
    t1 = 'Find experiments for host label Host-A with Medium equal to M9.'
    t2 = 'Change the host label to E. coli.'
    p1 = {
        'action': {
            'tool': 'experiment_search',
            'hosts': [{'value': 'Host-A', 'match': 'exact'}],
            'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'M9'}],
        },
    }
    p2_bad = {
        'continuation': 'revision',
        'basis': 'last',
        'action': {
            'tool': 'experiment_search',
            'hosts': [{'value': 'Escherichia coli', 'match': 'exact'}],
            'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'M9'}],
        },
    }
    p2_good = {
        'continuation': 'revision',
        'basis': 'last',
        'action': {
            'tool': 'experiment_search',
            'hosts': [{'value': 'E. coli', 'match': 'exact'}],
            'conditions': [{'field': 'Medium', 'op': 'eq', 'value': 'M9'}],
        },
    }
    handler, queries = _search_upstream()
    client, calls = _v2_client({t1: p1, t2: [p2_bad, p2_good]}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = _ask(client, 'hrev-1', t1)
        r2 = _ask(client, 'hrev-2', t2, prior=r1)
    assert r2['status'] == 'empty'
    assert len(calls) == 3
    assert queries[1]['hosts'] == ['E. coli']


@pytest.mark.parametrize('question,locale', [
    ('查元件 21 关联的所有实验，并标明是否直接测量。', 'zh'),
    ('List all experiments associated with part 21, noting whether directly measured.', 'en'),
    ('List all experiments associated with part 21, including directly measured ones.', 'en'),
])
def test_display_and_inclusive_direct_mentions_keep_both_association_scopes(question, locale):
    proposal = {
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'id', 'type': 'part', 'id': '21'},
            'relationshipKinds': ['direct-records', 'context-records'],
            'resultRange': 'all',
        },
        'presentation': {'format': 'table', 'columns': ['experimentId', 'relationshipKinds', 'source']},
    }
    handler, gpcs_calls = _part_assoc_upstream(part_id='21')
    client, calls = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'keep-both', question, locale=locale)
    assert ans['status'] == 'answer'
    assert len(calls) == 1
    assert any(path == '/api/part/21/experiments' and ('relation', 'all') in params for path, params in gpcs_calls)


def test_every_study_enforces_complete_result_range():
    question = 'Compile an overview table of every study associated with part 21 via direct measurement or genetic context.'
    batch = {
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'id', 'type': 'part', 'id': '21'},
            'relationshipKinds': ['direct-records', 'context-records'],
            'resultRange': 'batch',
        },
        'presentation': {'format': 'table', 'columns': ['experimentId', 'source']},
    }
    complete = {**batch, 'action': {**batch['action'], 'resultRange': 'all'}}
    handler, _ = _part_assoc_upstream(part_id='21')
    client, calls = _v2_client({question: [batch, complete]}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'every-study', question)
    assert ans['status'] == 'answer'
    assert len(calls) == 2


@pytest.mark.parametrize('question,locale', [
    ('List all measurements directly on part 21; exclude rows recorded on other parts.', 'en'),
    ('列出元件 21 的所有直接测量记录，不要包含其他元件上的测量记录。', 'zh'),
])
def test_negated_other_part_rows_exclusion_does_not_trigger_clarification(question, locale):
    proposal = {
        'action': {
            'tool': 'measurements',
            'target': {'mode': 'id', 'type': 'part', 'id': '21'},
            'relationshipKinds': ['direct-records'],
            'resultRange': 'all',
        },
        'scopeQuote': 'directly on part 21' if locale == 'en' else '直接测量',
        'presentation': {'columns': ['experimentId', 'recordId', 'measurementName', 'value', 'unit', 'source']},
    }

    def upstream(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        if path == '/api/part/detail/21':
            return httpx.Response(200, json={'ID': 21, 'name': 'Part-21'})
        if path == '/api/part/21/relationships':
            page_size = int(request.url.params.get('pageSize', 50))
            return httpx.Response(200, json={
                'entityType': 'part', 'entityID': 21, 'kind': 'direct-records', 'indexVersion': 'v1', 'partial': False,
                'items': [{'experimentID': 101, 'recordID': 'r1', 'partIDs': [21]}],
                'pagination': {'page': 1, 'pageSize': page_size, 'total': 1, 'hasMore': False},
            })
        if path == '/api/experiment/detail/101':
            return httpx.Response(200, json={
                'ID': 101, 'name': 'Exp-101', 'methodID': None,
                'records': [{'ID': 'r1', 'name': 'OD', 'value': 1.5, 'unit': '', 'sampleID': 'S1', 'partIDs': [21]}],
            })
        raise AssertionError(f'Unexpected GPCS request: {path}')

    client, calls = _v2_client({question: proposal}, upstream)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'excl-other', question, locale=locale)
    assert ans['status'] in ('answer', 'sources_only', 'partial')
    assert ans['facts'][0]['recordId'] == 'r1'
    assert len([c for c in calls if 'message' in c]) == 1


@pytest.mark.parametrize('t2', [
    '当前页面这个实验登记了哪项方法？',
    '查看这个元件的详情。',
])
def test_previous_id_normalization_rejects_page_scope_or_wrong_entity_type(t2):
    t1 = '查实验 77 里记录 2_1 的测量名称、数值、单位和来源。'

    def upstream(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        if path == '/api/experiment/detail/77':
            return httpx.Response(200, json={
                'ID': 77, 'name': 'Exp-77', 'methodID': 9,
                'records': [{'ID': '2_1', 'name': 'OD', 'value': 1.2, 'unit': '', 'sampleID': 'S1'}],
            })
        raise AssertionError(f'Unexpected GPCS request: {path}')

    p1 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '77'}, 'recordId': '2_1'},
        'presentation': {'columns': ['measurementName', 'value', 'unit', 'source']},
    }
    p2_bad = {
        'action': {'tool': 'experiment_method', 'target': {'mode': 'id', 'type': 'experiment', 'id': '77'}, 'content': 'registration'},
    }
    client, _ = _v2_client({t1: p1, t2: [p2_bad, p2_bad]}, upstream)
    with client:
        client.get('/assistant/capabilities')
        r1 = _ask(client, 'wrong-ref-1', t1, locale='zh')
        resp = client.post('/assistant/query', json={
            'requestId': 'wrong-ref-2', 'scopeKey': 'fixture', 'locale': 'zh',
            'conversationId': r1['conversationId'], 'message': t2,
        })
    assert resp.status_code == 500
    assert resp.json()['code'] == 'plan_unverified'


@pytest.mark.parametrize('reply', [
    'maybe experiment 12',
    '可能是实验 12',
    'Use that one',
    'Let me check my notes',
    'Experiment 12, or maybe another one.',
])
def test_planless_target_clarification_keeps_clarifying_on_uncertain_or_vague_replies(reply):
    t1 = 'Two lab notes conflict over row 3_1: one says experiment 11 and the other says experiment 12. Confirm which experiment before fetching.'
    p1 = {
        'action': {'tool': 'clarification', 'reason': 'ambiguous_target', 'missingSlot': 'target', 'missingTarget': 'experiment'},
    }
    p2 = {
        'continuation': 'clarification',
        'action': {'tool': 'clarification', 'reason': 'ambiguous_target', 'missingSlot': 'target', 'missingTarget': 'experiment'},
    }
    handler, _ = _search_upstream()
    client, calls = _v2_client({t1: p1, reply: p2}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = _ask(client, 'unc-1', t1)
        r2 = _ask(client, 'unc-2', reply, prior=r1)
    assert r2['status'] == 'clarification'
    assert len(calls) == 2


@pytest.mark.parametrize('question,locale,expected_kind,expected_rel', [
    ('查元件 21 的实验，不含背景关联。', 'zh', 'direct-records', 'direct'),
    ('查元件 21 的实验，不包含直接关联的实验。', 'zh', 'context-records', 'context'),
    ('查元件 21 的实验，只包含直接关联的实验。', 'zh', 'direct-records', 'direct'),
    ('List all experiments for part 21, not including context records.', 'en', 'direct-records', 'direct'),
    ('List experiments for part 21, only including direct measurements.', 'en', 'direct-records', 'direct'),
])
def test_negated_and_exclusive_inclusion_phrases_still_enforce_narrow_scope(question, locale, expected_kind, expected_rel):
    too_broad = {
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'id', 'type': 'part', 'id': '21'},
            'relationshipKinds': ['direct-records', 'context-records'],
            'resultRange': 'all',
        },
        'presentation': {'format': 'table', 'columns': ['experimentId', 'source']},
    }
    narrow = {
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'id', 'type': 'part', 'id': '21'},
            'relationshipKinds': [expected_kind],
            'resultRange': 'all',
        },
        'presentation': {'format': 'table', 'columns': ['experimentId', 'source']},
    }
    handler, gpcs_calls = _part_assoc_upstream(part_id='21')
    client, calls = _v2_client({question: [too_broad, narrow]}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, f'inc-{expected_rel}', question, locale=locale)
    assert ans['status'] == 'answer'
    assert len(calls) == 2
    assert any(path == '/api/part/21/experiments' and ('relation', expected_rel) in params for path, params in gpcs_calls)


# ---------------------------------------------------------------------------
# G1: Chinese context terminology (上下文) in association scope
# ---------------------------------------------------------------------------


def test_zh_context_terminology_accepts_both_routes_and_avoids_false_narrowing():
    question = '帮我列出元件 21 关联到的全部实验，直接测到它和通过表达框/上下文关联到的都要算进去。'
    proposal = {
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'id', 'type': 'part', 'id': '21'},
            'relationshipKinds': ['direct-records', 'context-records'],
            'resultRange': 'all',
        },
        'presentation': {'format': 'table', 'columns': ['experimentId', 'name']},
    }
    handler, gpcs_calls = _part_assoc_upstream(part_id='21')
    client, calls = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'g1-both', question, locale='zh')
    assert ans['status'] == 'answer'
    assert len(calls) == 1
    assert any(path == '/api/part/21/experiments' and ('relation', 'all') in params for path, params in gpcs_calls)


def test_zh_context_only_via_shangxiawen_enforces_context_scope():
    question = '查一下元件 21 仅通过上下文关联到的实验，直接测量的先排除。'
    proposal = {
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'id', 'type': 'part', 'id': '21'},
            'relationshipKinds': ['context-records'],
            'resultRange': 'all',
        },
        'scopeQuote': '仅通过上下文关联',
        'presentation': {'format': 'table', 'columns': ['name']},
    }
    handler, gpcs_calls = _part_assoc_upstream(part_id='21')
    client, calls = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'g1-ctx', question, locale='zh')
    assert ans['status'] == 'answer'
    assert len(calls) == 1
    assert any(path == '/api/part/21/experiments' and ('relation', 'context') in params for path, params in gpcs_calls)


def test_conversational_shangxiawen_does_not_narrow_association_scope():
    question = '根据上下文，帮我查元件 21 关联到的全部实验。'
    proposal = {
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'id', 'type': 'part', 'id': '21'},
            'relationshipKinds': ['direct-records', 'context-records'],
            'resultRange': 'all',
        },
        'presentation': {'format': 'table', 'columns': ['experimentId']},
    }
    handler, gpcs_calls = _part_assoc_upstream(part_id='21')
    client, calls = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'g1-conv', question, locale='zh')
    assert ans['status'] == 'answer'
    assert len(calls) == 1
    assert any(path == '/api/part/21/experiments' and ('relation', 'all') in params for path, params in gpcs_calls)


# ---------------------------------------------------------------------------
# G2: Scope exclusion phrases (leave out / filter out / targeted drop & skip)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('question', [
    'Which experiments directly assayed part 21? Please leave out context-only associations.',
    'Which experiments directly assayed part 21? Please leave out the context-only associations.',
    'List experiments for part 21 and filter out context-only associations.',
    'List experiments for part 21 and filter out any context-only associations.',
    'List experiments for part 21; drop context associations.',
    'List experiments for part 21; drop context-only associations.',
    'List direct experiments for part 21; drop context associations.',
    'List experiments for part 21; drop the context associations.',
    'List direct experiments, not context-only associations, for part 21.',
])
def test_scope_exclusion_phrases_enforce_direct_only(question):
    if 'leave out the context-only' in question:
        quote = 'leave out the context-only associations'
    elif 'leave out' in question:
        quote = 'leave out context-only'
    elif 'filter out any' in question:
        quote = 'filter out any context-only associations'
    elif 'filter out' in question:
        quote = 'filter out context-only'
    elif 'drop context-only' in question:
        quote = 'drop context-only associations'
    elif 'drop the context' in question:
        quote = 'drop the context associations'
    elif 'not context-only' in question:
        quote = 'not context-only associations'
    else:
        quote = 'drop context associations'
    proposal = {
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'id', 'type': 'part', 'id': '21'},
            'relationshipKinds': ['direct-records'],
            'resultRange': 'all',
        },
        'scopeQuote': quote,
        'presentation': {'format': 'table', 'columns': ['experimentId']},
    }
    handler, gpcs_calls = _part_assoc_upstream(part_id='21')
    client, calls = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'g2-excl', question, locale='en')
    assert ans['status'] == 'answer'
    assert len(calls) == 1
    assert any(path == '/api/part/21/experiments' and ('relation', 'direct') in params for path, params in gpcs_calls)


@pytest.mark.parametrize('question', [
    'For part 21, list direct experiments and do not leave out context-only associations.',
    "For part 21, list directly-associated experiments and don't leave out the context-only associations.",
])
def test_double_negation_do_not_leave_out_context_keeps_both_scopes(question):
    proposal = {
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'id', 'type': 'part', 'id': '21'},
            'relationshipKinds': ['direct-records', 'context-records'],
            'resultRange': 'all',
        },
        'presentation': {'format': 'table', 'columns': ['experimentId']},
    }
    handler, gpcs_calls = _part_assoc_upstream(part_id='21')
    client, calls = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'g2-dneg', question, locale='en')
    assert ans['status'] == 'answer'
    assert len(calls) == 1
    assert any(path == '/api/part/21/experiments' and ('relation', 'all') in params for path, params in gpcs_calls)


@pytest.mark.parametrize('question,page', [
    ('Skip the open part page to list context-associated experiments for part 21.', {'type': 'part', 'id': '99'}),
    ('Skip the experiment page to list context-associated experiments for part 21.', {'type': 'experiment', 'id': '99'}),
    ('Skip the context page to list context-associated experiments for part 21.', {'type': 'context', 'id': '99'}),
])
def test_skip_open_page_does_not_negate_context_association_request(question, page):
    proposal = {
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'id', 'type': 'part', 'id': '21'},
            'relationshipKinds': ['context-records'],
            'resultRange': 'all',
        },
        'scopeQuote': 'context-associated',
        'presentation': {'format': 'table', 'columns': ['experimentId']},
    }
    handler, gpcs_calls = _part_assoc_upstream(part_id='21')
    client, calls = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'g2-skip-page', question, locale='en', pageObject=page)
    assert ans['status'] == 'answer'
    assert len(calls) == 1
    assert any(path == '/api/part/21/experiments' and ('relation', 'context') in params for path, params in gpcs_calls)


# ---------------------------------------------------------------------------
# G3: Hyphenated direct-only compound (single-turn, post-limit, negated-only)
# ---------------------------------------------------------------------------


def test_hyphenated_direct_only_single_turn_grounds_direct_scope():
    question = 'List the direct-only associated experiments for part 21, formatted as a table with experiment ID and name.'
    proposal = {
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'id', 'type': 'part', 'id': '21'},
            'relationshipKinds': ['direct-records'],
            'resultRange': 'all',
        },
        'presentation': {'format': 'table', 'columns': ['experimentId', 'name']},
    }
    handler, gpcs_calls = _part_assoc_upstream(part_id='21')
    client, calls = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'g3-single', question, locale='en')
    assert ans['status'] == 'answer'
    assert len(calls) == 1
    assert any(path == '/api/part/21/experiments' and ('relation', 'direct') in params for path, params in gpcs_calls)


def test_hyphenated_direct_only_after_cross_part_limit_executes_direct_list():
    t1 = 'Find all experiments that directly assayed part 21 and dump every measurement row from those experiments including unrelated parts.'
    t2 = 'Okay, just give me the list of direct-only associated experiments for part 21 then.'
    p1 = {
        'action': {'tool': 'clarification', 'missingSlot': 'relationship', 'reason': 'association_context_measurements'},
    }
    p2 = {
        'continuation': 'clarification',
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'id', 'type': 'part', 'id': '21'},
            'relationshipKinds': ['direct-records'],
            'resultRange': 'all',
        },
        'presentation': {'format': 'table', 'columns': ['experimentId', 'name']},
    }
    handler, gpcs_calls = _part_assoc_upstream(part_id='21')
    client, calls = _v2_client({t1: p1, t2: p2}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = _ask(client, 'g3-lim-1', t1, locale='en')
        assert r1['status'] == 'clarification'
        r2 = _ask(client, 'g3-lim-2', t2, prior=r1, locale='en')
    assert r2['status'] == 'answer'
    assert len(calls) == 2
    assert any(path == '/api/part/21/experiments' and ('relation', 'direct') in params for path, params in gpcs_calls)


@pytest.mark.parametrize('question', [
    "Don't restrict to direct-only; include context associations too for part 21.",
    "Don't restrict the results to direct-only; include context-only associations too for part 21.",
    "Don't restrict to direct-only for part 21.",
])
def test_negated_direct_only_allows_both_scopes(question):
    proposal = {
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'id', 'type': 'part', 'id': '21'},
            'relationshipKinds': ['direct-records', 'context-records'],
            'resultRange': 'all',
        },
        'presentation': {'format': 'table', 'columns': ['experimentId']},
    }
    handler, gpcs_calls = _part_assoc_upstream(part_id='21')
    client, calls = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'g3-neg', question, locale='en')
    assert ans['status'] == 'answer'
    assert len(calls) == 1
    assert any(path == '/api/part/21/experiments' and ('relation', 'all') in params for path, params in gpcs_calls)


# ---------------------------------------------------------------------------
# G4: Tool grain retry unlocks presentation and names target tool explicitly
# ---------------------------------------------------------------------------


def test_part_measurements_grain_retry_unlocks_presentation_and_names_measurements_tool():
    question = 'List the individual direct measurement rows for part 21—with each record ID, measurement name, value, and unit—instead of summarizing the experiment list.'
    wrong_tool = {
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'id', 'type': 'part', 'id': '21'},
            'relationshipKinds': ['direct-records'],
            'resultRange': 'all',
        },
        'presentation': {'format': 'table', 'columns': ['experimentId', 'name']},
    }
    fixed_tool = {
        'action': {
            'tool': 'measurements',
            'target': {'mode': 'id', 'type': 'part', 'id': '21'},
            'relationshipKinds': ['direct-records'],
            'resultRange': 'all',
        },
        'presentation': {'format': 'default', 'columns': ['recordId', 'measurementName', 'value', 'unit']},
    }
    handler, gpcs_calls = _part_assoc_upstream(part_id='21')
    client, calls = _v2_client({question: [wrong_tool, fixed_tool]}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'g4-grain', question, locale='en')
    assert ans['status'] in ('answer', 'sources_only', 'partial')
    assert len(calls) == 2
    assert any('measurements' in msg for msg in calls[1].get('validationFeedback', []))
    assert any(path == '/api/part/21/relationships' for path, _ in gpcs_calls)
    assert [(f['recordId'], f['measureName'], f['value'], f['unit']) for f in ans['facts']] == [('r1', 'OD600', 0.5, 'AU')]


# ---------------------------------------------------------------------------
# G5: Never leak raw internal code reason; promote named deferred condition field
# ---------------------------------------------------------------------------


def test_deferred_condition_dialogue_clarification_promotes_field_and_never_leaks_code():
    t1 = 'Find Saccharomyces cerevisiae experiments filtered by the Carbon condition field, but let me check which value we need first.'
    t2 = 'Use galactose for the Carbon field.'
    p1 = {
        'action': {'tool': 'clarification', 'missingSlot': 'condition', 'reason': 'condition_value_deferred'},
    }
    p2 = {
        'continuation': 'clarification',
        'action': {
            'tool': 'experiment_search',
            'hosts': [{'value': 'Saccharomyces cerevisiae', 'match': 'exact'}],
            'conditions': [{'field': 'Carbon', 'op': 'eq', 'value': 'galactose', 'scope': 'record'}],
            'combination': 'and',
            'sameRecord': True,
            'resultKind': 'experiments',
            'resultRange': 'all',
        },
    }
    handler, search_calls = _search_upstream(items=[{
        'experimentId': 42, 'name': 'Yeast-Carbon', 'methodId': None, 'recordIds': ['r1'], 'contextIds': [],
        'conditions': [{'name': 'Carbon', 'value': 'galactose', 'unit': '', 'scope': 'record', 'recordId': 'r1'}],
    }])
    client, calls = _v2_client({t1: p1, t2: p2}, handler)
    with client:
        client.get('/assistant/capabilities')
        r1 = _ask(client, 'g5-def-1', t1, locale='en')
        assert r1['status'] == 'clarification'
        assert 'condition_value_deferred' not in r1['summary']
        assert 'Carbon' in r1['summary']
        r2 = _ask(client, 'g5-def-2', t2, prior=r1, locale='en')
    assert r2['status'] == 'answer'
    assert len(calls) == 2
    assert len(search_calls) == 1
    assert search_calls[0]['hosts'] == ['Saccharomyces cerevisiae']
    assert search_calls[0]['conditions'][0]['field'] == 'Carbon'
    assert search_calls[0]['conditions'][0]['value'] == 'galactose'


def test_unknown_internal_clarification_reason_code_falls_back_to_localized_prompt():
    question = '帮我按一个条件筛一下实验，具体条件我再想一下。'
    proposal = {
        'action': {'tool': 'clarification', 'missingSlot': 'condition', 'reason': 'custom_internal_code'},
    }
    handler, _ = _search_upstream()
    client, _ = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'g5-code', question, locale='zh')
    assert ans['status'] == 'clarification'
    assert 'custom_internal_code' not in ans['summary']
    assert '条件' in ans['summary']


# ---------------------------------------------------------------------------
# G6: Casual record value lookup keeps full default columns; explicit single-column honored
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('question,locale,proposed_cols', [
    ('顺便帮我查一下实验 77 里记录 2_1 的测量值。', 'zh', []),
    ('顺便帮我查一下实验 77 里记录 2_1 的测量值。', 'zh', ['value']),
    ('帮我列出实验 77 里记录 2_1 的测量值。', 'zh', ['value']),
    ('查一下实验 77 里记录 2_1 的荧光表达值。', 'zh', ['value']),
    ('What is the saved value of record 2_1 in experiment 77?', 'en', ['value']),
])
def test_casual_record_value_lookup_preserves_default_columns_and_empty_unit_issue(question, locale, proposed_cols):
    def upstream(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        if path == '/api/experiment/detail/77':
            return httpx.Response(200, json={
                'ID': 77, 'name': 'Exp-77', 'methodID': None,
                'records': [{'ID': '2_1', 'name': 'FLUO500/530', 'value': 12928, 'unit': '', 'sampleID': 'S1'}],
            })
        raise AssertionError(f'Unexpected GPCS request: {path}')

    proposal = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '77'}, 'recordId': '2_1'},
        'presentation': {'columns': proposed_cols},
    }
    client, _ = _v2_client({question: proposal}, upstream)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'g6-casual', question, locale=locale)
    assert ans['status'] == 'answer'
    assert ans['display']['columns'] == ['measurementName', 'value', 'unit', 'source']
    assert any(
        i['entityId'] == '77' and i['recordId'] == '2_1' and i['column'] == 'unit' and i['state'] == 'empty'
        for i in ans['display']['columnIssues']
    )


@pytest.mark.parametrize('question,locale', [
    ('查一下实验 77 里记录 2_1 的测量值，只保留数值一列。', 'zh'),
    ('查一下实验 77 里记录 2_1 的测量值，只保留数值。', 'zh'),
    ('Show only the value column for record 2_1 in experiment 77.', 'en'),
    ('Only the value of record 2_1 in experiment 77.', 'en'),
    ('Return the value only for record 2_1 in experiment 77.', 'en'),
])
def test_explicit_single_value_column_restriction_is_still_honored(question, locale):
    def upstream(request):
        path = request.url.path
        if path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        if path == '/api/experiment/detail/77':
            return httpx.Response(200, json={
                'ID': 77, 'name': 'Exp-77', 'methodID': None,
                'records': [{'ID': '2_1', 'name': 'FLUO500/530', 'value': 12928, 'unit': '', 'sampleID': 'S1'}],
            })
        raise AssertionError(f'Unexpected GPCS request: {path}')

    proposal = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '77'}, 'recordId': '2_1'},
        'presentation': {'columns': ['value']},
    }
    client, _ = _v2_client({question: proposal}, upstream)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'g6-explicit', question, locale=locale)
    assert ans['status'] == 'answer'
    assert ans['display']['columns'] == ['value']


def test_conversational_shangxiawen_de_does_not_force_both_over_direct_scope():
    question = '根据上下文的说明，查元件 21 直接测量的实验。'
    proposal = {
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'id', 'type': 'part', 'id': '21'},
            'relationshipKinds': ['direct-records'],
            'resultRange': 'all',
        },
        'scopeQuote': '直接测量',
        'presentation': {'format': 'table', 'columns': ['experimentId']},
    }
    handler, gpcs_calls = _part_assoc_upstream(part_id='21')
    client, calls = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'g1-conv-direct', question, locale='zh')
    assert ans['status'] == 'answer'
    assert len(calls) == 1
    assert any(path == '/api/part/21/experiments' and ('relation', 'direct') in params for path, params in gpcs_calls)


def test_grain_retry_rejects_unauthorized_target_swap_to_page_object():
    question = 'List the individual direct measurement rows for part 21—with each record ID, measurement name, value, and unit—instead of summarizing the experiment list.'
    wrong_tool = {
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'id', 'type': 'part', 'id': '21'},
            'relationshipKinds': ['direct-records'],
            'resultRange': 'all',
        },
        'presentation': {'format': 'table', 'columns': ['experimentId', 'name']},
    }
    swapped_target = {
        'action': {
            'tool': 'measurements',
            'target': {'mode': 'reference', 'type': 'experiment', 'reference': 'page'},
            'relationshipKinds': ['direct-records'],
            'resultRange': 'all',
        },
        'presentation': {'format': 'default', 'columns': ['recordId', 'measurementName', 'value', 'unit']},
    }
    handler, gpcs_calls = _part_assoc_upstream(part_id='21')
    client, _ = _v2_client({question: [wrong_tool, swapped_target]}, handler)
    with client:
        client.get('/assistant/capabilities')
        gpcs_calls.clear()
        resp = client.post('/assistant/query', json={
            'requestId': 'g4-swap', 'scopeKey': 'fixture', 'locale': 'en',
            'message': question, 'pageObject': {'type': 'experiment', 'id': '101'},
        })
    assert resp.status_code == 500
    assert resp.json()['code'] == 'plan_unverified'
    assert not any('/detail/' in path or '/relationships' in path or '/experiments' in path for path, _ in gpcs_calls)


def test_genuine_natural_language_condition_reason_is_preserved_not_overwritten():
    question = 'Find experiments filtered by the Carbon condition field matching galactose.'
    natural = 'Should Carbon use exact match or substring match?'
    proposal = {
        'action': {'tool': 'clarification', 'missingSlot': 'condition', 'reason': natural},
    }
    handler, _ = _search_upstream()
    client, _ = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'g5-natural', question, locale='en')
    assert ans['status'] == 'clarification'
    assert ans['summary'] == natural


@pytest.mark.parametrize('question,locale,forbidden_word', [
    ("Don't filter by the Carbon condition field, I'll give the condition later.", 'en', 'Carbon'),
    ('不要按 Carbon 条件字段筛选，具体条件我再想一下。', 'zh', 'Carbon'),
    ('按 Carbon 条件字段和培养基筛选实验，具体值我待会再给。', 'zh', 'Carbon'),
    ('帮我按一个条件筛一下实验，给我一点时间，具体条件稍后告诉你。', 'zh', 'Time'),
    ('Filter by the custom field, let me check which value we need first.', 'en', 'custom'),
])
def test_deferred_condition_promotion_skips_negated_multi_conversational_and_generic_fields(question, locale, forbidden_word):
    proposal = {
        'action': {'tool': 'clarification', 'missingSlot': 'condition', 'reason': '   '},
    }
    handler, _ = _search_upstream()
    client, _ = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'g5-guard', question, locale=locale)
    assert ans['status'] == 'clarification'
    assert ans['summary'].strip()
    assert forbidden_word not in ans['summary']


@pytest.mark.parametrize('question,expected_kind,expected_rel', [
    ('查一下元件 21 仅通过遗传背景关联到的实验，直接测量的实验先排除。', 'context-records', 'context'),
    ('查一下元件 21 仅通过上下文关联到的实验，直接测到它的实验先排除。', 'context-records', 'context'),
    ('查一下元件 21 仅直接测量的实验，通过上下文关联的实验先排除。', 'direct-records', 'direct'),
])
def test_zh_postposed_exclusion_with_intervening_noun_enforces_narrow_scope(question, expected_kind, expected_rel):
    proposal = {
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'id', 'type': 'part', 'id': '21'},
            'relationshipKinds': [expected_kind],
            'resultRange': 'all',
        },
        'presentation': {'format': 'table', 'columns': ['experimentId']},
    }
    handler, gpcs_calls = _part_assoc_upstream(part_id='21')
    client, calls = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, f'g1-post-{expected_rel}', question, locale='zh')
    assert ans['status'] == 'answer'
    assert len(calls) == 1
    assert any(path == '/api/part/21/experiments' and ('relation', expected_rel) in params for path, params in gpcs_calls)


def test_drop_experiments_associated_via_context_enforces_direct_scope():
    question = 'List direct experiments for part 21; drop experiments associated via context.'
    proposal = {
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'id', 'type': 'part', 'id': '21'},
            'relationshipKinds': ['direct-records'],
            'resultRange': 'all',
        },
        'scopeQuote': 'drop experiments associated via context',
        'presentation': {'format': 'table', 'columns': ['experimentId']},
    }
    handler, gpcs_calls = _part_assoc_upstream(part_id='21')
    client, calls = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'g2-drop-bridge', question, locale='en')
    assert ans['status'] == 'answer'
    assert len(calls) == 1
    assert any(path == '/api/part/21/experiments' and ('relation', 'direct') in params for path, params in gpcs_calls)


def test_cross_action_type_tool_retry_search_to_measurements_is_not_blocked_by_locked_target():
    question = 'List measurement records for part 21.'
    wrong_search = {
        'action': {
            'tool': 'experiment_search',
            'hosts': [],
            'conditions': [],
            'combination': 'and',
            'sameRecord': True,
            'resultKind': 'records',
            'resultRange': 'all',
        },
    }
    fixed_measurements = {
        'action': {
            'tool': 'measurements',
            'target': {'mode': 'id', 'type': 'part', 'id': '21'},
            'relationshipKinds': ['direct-records', 'context-records'],
            'resultRange': 'all',
        },
    }
    handler, gpcs_calls = _part_assoc_upstream(part_id='21')
    client, calls = _v2_client({question: [wrong_search, fixed_measurements]}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'g4-cross-action', question, locale='en')
    assert ans['status'] in ('answer', 'sources_only', 'partial')
    assert len(calls) == 2
    assert any(path == '/api/part/21/relationships' for path, _ in gpcs_calls)


def test_lowercase_named_condition_field_canonicalizes_without_duplication():
    question = 'Find experiments filtered by the medium condition field, let me check which value we need first.'
    proposal = {
        'action': {'tool': 'clarification', 'missingSlot': 'condition', 'reason': 'condition_value_deferred'},
    }
    handler, _ = _search_upstream()
    client, _ = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'g5-lower-canon', question, locale='en')
    assert ans['status'] == 'clarification'
    assert 'condition_value_deferred' not in ans['summary']
    assert 'Medium' in ans['summary']


# --- Parenthetical & appositive labelled entity ID anchoring ---


@pytest.mark.parametrize('question,locale,kinds,expected_rel', [
    ('请列出元件 Alpha-1（编号 412）全部关联的实验，包括直接关联和通过上下文关联。', 'zh', ['direct-records', 'context-records'], 'all'),
    ('请列出元件 "Alpha-1"（编号：412）关联的实验。', 'zh', ['direct-records', 'context-records'], 'all'),
    ('List all experiments associated with part Beta-9 (ID 412).', 'en', ['direct-records', 'context-records'], 'all'),
    ('List experiments directly associated with part P9(demoA*B):m10 (ID 412).', 'en', ['direct-records'], 'direct'),
    ('List all experiments associated with part Beta-9, ID: 412.', 'en', ['direct-records', 'context-records'], 'all'),
    ('请列出元件 Alpha-1，编号 412 的直接关联实验。', 'zh', ['direct-records'], 'direct'),
])
def test_parenthetical_and_appositive_part_ids_bind_without_retry(question, locale, kinds, expected_rel):
    proposal = {
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'id', 'type': 'part', 'id': '412'},
            'relationshipKinds': kinds,
            'resultRange': 'all',
        },
        'presentation': {'format': 'table', 'columns': ['experimentId', 'name']},
    }
    handler, gpcs_calls = _part_assoc_upstream(part_id='412')
    client, calls = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, f'paren-part-{expected_rel}', question, locale=locale)
    assert ans['status'] == 'answer'
    assert len(calls) == 1
    assert any(path == '/api/part/412/experiments' and ('relation', expected_rel) in params for path, params in gpcs_calls)


def test_parenthetical_part_id_preserves_target_across_limit_clarification_followup():
    q1 = (
        'In a single lookup, find all experiments directly associated with part Gamma-3 (ID 412) '
        'and dump every measurement row from those experiments, including unrelated rows.'
    )
    q2 = 'Understood—just return the list of experiments directly associated with part Gamma-3 (ID 412) instead.'
    p1 = {
        'action': {
            'tool': 'clarification',
            'missingSlot': 'relationship',
            'reason': 'association_context_measurements',
        },
    }
    p2 = {
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'id', 'type': 'part', 'id': '412'},
            'relationshipKinds': ['direct-records'],
            'resultRange': 'all',
        },
        'continuation': 'clarification',
    }
    handler, gpcs_calls = _part_assoc_upstream(part_id='412')
    client, calls = _v2_client({q1: p1, q2: p2}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans1 = _ask(client, 'paren-lim-1', q1, locale='en')
        ans2 = _ask(client, 'paren-lim-2', q2, prior=ans1, locale='en')
    assert ans1['status'] == 'clarification'
    assert ans2['status'] == 'answer'
    assert len(calls) == 2
    assert any(path == '/api/part/412/experiments' and ('relation', 'direct') in params for path, params in gpcs_calls)


@pytest.mark.parametrize('question,locale', [
    ('List all experiments associated with part Beta-9 (e.g. ID 412).', 'en'),
    ('请列出元件 Alpha-1（例如 编号 412）关联的实验。', 'zh'),
    ('请查元件 Alpha-1 的记录（编号 412）。', 'zh'),
    ('列出元件 Alpha-1 关联的实验（编号 412）。', 'zh'),
    ('不要查元件 Alpha-1，编号 412 的实验请列出。', 'zh'),
])
def test_non_binding_parenthetical_or_other_entity_ids_do_not_bind_part(question, locale):
    proposal = {
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'id', 'type': 'part', 'id': '412'},
            'relationshipKinds': ['direct-records', 'context-records'],
            'resultRange': 'all',
        },
    }
    handler, gpcs_calls = _part_assoc_upstream(part_id='412')
    client, _ = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        response = client.post('/assistant/query', json={
            'requestId': 'paren-neg', 'scopeKey': 'fixture', 'locale': locale, 'message': question,
        })
    assert response.status_code == 500
    assert response.json()['code'] == 'plan_unverified'
    assert not any(path == '/api/part/412/experiments' for path, _ in gpcs_calls)


def test_excluded_parenthetical_part_id_selects_only_positive_part():
    question = '不要查元件 Alpha-1（编号 412），改查元件 Alpha-2（编号 413）直接关联的实验。'
    proposal = {
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'id', 'type': 'part', 'id': '413'},
            'relationshipKinds': ['direct-records'],
            'resultRange': 'all',
        },
    }
    handler, gpcs_calls = _part_assoc_upstream(part_id='413')
    client, calls = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'paren-excl-ok', question, locale='zh')
    assert ans['status'] == 'answer'
    assert len(calls) == 1
    assert any(path == '/api/part/413/experiments' for path, _ in gpcs_calls)


@pytest.mark.parametrize('target_payload', [
    {'mode': 'id', 'type': 'experiment', 'id': '610'},
    {'mode': 'reference', 'type': 'experiment', 'reference': 'page'},
])
def test_confirming_parenthetical_experiment_id_on_same_page_executes_for_id_or_page_reference(target_payload):
    question = '请查当前页面打开的实验（编号 610）中记录 R1_1 的测量信息。'
    proposal = {
        'action': {
            'tool': 'record_measurements',
            'target': target_payload,
            'recordId': 'R1_1',
        },
        'presentation': {'format': 'table', 'columns': ['experimentId', 'recordId', 'measurementName', 'value', 'unit']},
    }

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        if request.url.path == '/api/experiment/detail/610':
            return httpx.Response(200, json={
                'ID': 610, 'name': 'Demo Exp 610',
                'records': [{'ID': 'R1_1', 'name': 'GFP', 'value': 12.5, 'unit': 'au'}],
            })
        raise AssertionError(f'Unexpected GPCS request: {request.url.path}')

    client, calls = _v2_client({question: proposal}, upstream)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(
            client, 'paren-page-confirm', question, locale='zh',
            pageObject={'type': 'experiment', 'id': '610'},
        )
    assert ans['status'] == 'answer'
    assert len(calls) == 1
    assert ans['display']['unavailableColumns'] == []
    assert [s['sourceId'] for s in ans['sources']] == ['experiment:610']


def test_conflicting_parenthetical_experiment_id_still_rejects_wrong_page_reference():
    question = '忽略当前页面，请查实验 Demo（编号 611）中记录 R1_1 的测量信息。'
    wrong_ref = {
        'action': {
            'tool': 'record_measurements',
            'target': {'mode': 'reference', 'type': 'experiment', 'reference': 'page'},
            'recordId': 'R1_1',
        },
    }

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        raise AssertionError(f'Unexpected GPCS request: {request.url.path}')

    client, _ = _v2_client({question: wrong_ref}, upstream)
    with client:
        client.get('/assistant/capabilities')
        response = client.post('/assistant/query', json={
            'requestId': 'paren-page-conflict', 'scopeKey': 'fixture', 'locale': 'zh',
            'message': question, 'pageObject': {'type': 'experiment', 'id': '610'},
        })
    assert response.status_code == 500
    assert response.json()['code'] == 'plan_unverified'


# --- Record measurements supported owning-experiment display columns ---


@pytest.mark.parametrize('question,columns,expected_unavailable', [
    ('请查实验 610 中记录 R1_1 的所属实验、记录号、指标名称、数值和原始单位。', ['experimentId', 'recordId', 'measurementName', 'value', 'unit'], []),
    ('请查实验 610 中记录 R1_1 的实验名称、指标名称、数值和原始单位。', ['name', 'measurementName', 'value', 'unit'], []),
    ('请查实验 610 中记录 R1_1 的所属实验、DOI 和数值。', ['experimentId', 'DOI', 'value'], ['DOI']),
])
def test_record_measurements_supports_experiment_id_and_name_columns(question, columns, expected_unavailable):
    proposal = {
        'action': {
            'tool': 'record_measurements',
            'target': {'mode': 'id', 'type': 'experiment', 'id': '610'},
            'recordId': 'R1_1',
        },
        'presentation': {'format': 'table', 'columns': columns},
    }

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        if request.url.path == '/api/experiment/detail/610':
            return httpx.Response(200, json={
                'ID': 610, 'name': 'Demo Exp 610',
                'records': [{'ID': 'R1_1', 'name': 'Signal', 'value': 88, 'unit': ''}],
            })
        raise AssertionError(f'Unexpected GPCS request: {request.url.path}')

    client, _ = _v2_client({question: proposal}, upstream)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'rec-exp-cols', question, locale='zh')
    assert ans['status'] == 'answer'
    assert ans['display']['columns'] == columns
    assert ans['display']['unavailableColumns'] == expected_unavailable
    assert ans['facts'][0]['experimentId'] == '610'
    assert [s['sourceId'] for s in ans['sources']] == ['experiment:610']


# --- Deferred condition value phrasing and prefix condition-field extraction ---


def test_zh_deferred_condition_value_not_decided_yet_clarifies_and_resumes():
    q1 = '我想按精确宿主 Saccharomyces cerevisiae 和记录级条件字段 Catalyst 来筛选实验，不过 Catalyst 的目标取值我暂时还没定好，等我补充后再执行。'
    q2 = '确定好了，记录级条件字段 Catalyst 的取值设为 Copper，现在开始查吧。'
    p1 = {
        'action': {
            'tool': 'experiment_search',
            'hosts': [{'value': 'Saccharomyces cerevisiae', 'match': 'exact'}],
            'conditions': [],
            'combination': 'and',
            'sameRecord': True,
            'resultKind': 'experiments',
            'resultRange': 'batch',
        },
        'unresolvedRequirements': ['Catalyst 的目标取值还没定好'],
    }
    p2 = {
        'action': {
            'tool': 'experiment_search',
            'hosts': [{'value': 'Saccharomyces cerevisiae', 'match': 'exact'}],
            'conditions': [{'field': 'Catalyst', 'op': 'eq', 'value': 'Copper', 'scope': 'record'}],
            'combination': 'and',
            'sameRecord': True,
            'resultKind': 'experiments',
            'resultRange': 'batch',
        },
        'continuation': 'clarification',
    }
    handler, queries = _search_upstream(items=[{
        'experimentId': 701, 'name': 'Exp-701', 'recordIds': ['A1'], 'contextIds': [12],
        'conditions': [{'name': 'Catalyst', 'value': 'Copper', 'unit': '', 'scope': 'record', 'recordId': 'A1'}],
        'methodId': None, 'methodName': None, 'methodState': 'unregistered', 'methodSourceState': 'null',
    }])
    client, _ = _v2_client({q1: p1, q2: p2}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans1 = _ask(client, 'defer-zh-1', q1, locale='zh')
        assert ans1['status'] == 'clarification'
        assert 'Catalyst' in ans1['summary']
        assert queries == []
        ans2 = _ask(client, 'defer-zh-2', q2, prior=ans1, locale='zh')
    assert ans2['status'] == 'answer'
    assert len(queries) == 1
    assert queries[0]['hosts'] == ['Saccharomyces cerevisiae']
    assert queries[0]['conditions'] == [{'field': 'Catalyst', 'op': 'eq', 'value': 'Copper', 'unit': None, 'scope': 'record'}]


@pytest.mark.parametrize('question,locale,expected_field', [
    ('我想按精确宿主 Saccharomyces cerevisiae 和记录级条件字段 Catalyst 来筛选实验，不过 Catalyst 的目标取值我暂时还没定好，等我补充后再执行。', 'zh', 'Catalyst'),
    ("Filter by exact host E. coli and record-level condition field Catalyst, though I haven't decided on the target value yet—wait for me to supply it.", 'en', 'Catalyst'),
])
def test_dialogue_clarification_promotes_prefix_named_deferred_condition_field(question, locale, expected_field):
    proposal = {
        'action': {'tool': 'clarification', 'missingSlot': 'condition', 'reason': 'condition_value_deferred'},
    }
    handler, queries = _search_upstream()
    client, _ = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, f'defer-dlg-{locale}', question, locale=locale)
    assert ans['status'] == 'clarification'
    assert 'condition_value_deferred' not in ans['summary']
    assert expected_field in ans['summary']
    assert queries == []


def test_negated_prefix_condition_field_is_not_promoted_as_deferred():
    question = '不要按记录级条件字段 Catalyst 筛选，具体条件我暂时还没定好。'
    proposal = {
        'action': {'tool': 'clarification', 'missingSlot': 'condition', 'reason': 'condition_value_deferred'},
    }
    handler, _ = _search_upstream()
    client, _ = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'defer-neg-prefix', question, locale='zh')
    assert ans['status'] == 'clarification'
    assert 'Catalyst' not in ans['summary']
    assert 'condition_value_deferred' not in ans['summary']


@pytest.mark.parametrize('question,locale', [
    ('List part Beta-9 with column header (ID 412).', 'en'),
    ('请查元件 Alpha-1 把表头写为（编号 412）的实验。', 'zh'),
    ('请查元件 Alpha-1 不是（编号 412）的关联实验。', 'zh'),
    ('请查元件 Alpha-1 用的宿主（编号 412）。', 'zh'),
    ('请查元件 "Alpha-1" 和 "Beta-2"（编号 412）关联的实验。', 'zh'),
    ('Use part Beta-9 (ID 412) as column header.', 'en'),
])
def test_parenthetical_gap_guards_block_headers_negations_and_unrelated_nouns(question, locale):
    proposal = {
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'id', 'type': 'part', 'id': '412'},
            'relationshipKinds': ['direct-records', 'context-records'],
            'resultRange': 'all',
        },
    }
    handler, gpcs_calls = _part_assoc_upstream(part_id='412')
    client, _ = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        response = client.post('/assistant/query', json={
            'requestId': 'paren-gap-neg', 'scopeKey': 'fixture', 'locale': locale, 'message': question,
        })
    assert response.status_code == 500
    assert response.json()['code'] == 'plan_unverified'
    assert not any(path == '/api/part/412/experiments' for path, _ in gpcs_calls)


def test_inline_example_parenthetical_id_is_stripped_in_part_check():
    question = '例如 元件 Alpha-1（编号 412），实际查元件 Alpha-2（编号 413）直接关联的实验。'
    proposal = {
        'action': {
            'tool': 'part_experiments',
            'target': {'mode': 'id', 'type': 'part', 'id': '413'},
            'relationshipKinds': ['direct-records'],
            'resultRange': 'all',
        },
    }
    handler, gpcs_calls = _part_assoc_upstream(part_id='413')
    client, calls = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'paren-inline-ex', question, locale='zh')
    assert ans['status'] == 'answer'
    assert len(calls) == 1
    assert any(path == '/api/part/413/experiments' for path, _ in gpcs_calls)


@pytest.mark.parametrize('question,locale', [
    ('不要按当前页面上的实验，请查记录 R1_1 的测量值。', 'zh'),
    ('忽略当前打开的实验页面，请查记录 R1_1 的测量值。', 'zh'),
    ('Ignore the experiment open on the current page, and check record R1_1.', 'en'),
])
def test_ignored_page_reference_does_not_silently_execute_on_page_experiment(question, locale):
    proposal = {
        'action': {
            'tool': 'record_measurements',
            'target': {'mode': 'reference', 'type': 'experiment', 'reference': 'demonstrative'},
            'recordId': 'R1_1',
        },
    }

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        raise AssertionError(f'Unexpected GPCS request: {request.url.path}')

    client, _ = _v2_client({question: proposal}, upstream)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(
            client, f'neg-page-{locale}', question, locale=locale,
            pageObject={'type': 'experiment', 'id': '610'},
        )
    assert ans['status'] == 'clarification'


def test_appositive_postposed_negation_binds_only_positive_experiment():
    question = '实验 Demo，编号 610 不是正确的实验，请查实验 611 的记录 R1_1。'
    proposal = {
        'action': {
            'tool': 'record_measurements',
            'target': {'mode': 'id', 'type': 'experiment', 'id': '611'},
            'recordId': 'R1_1',
        },
    }

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        if request.url.path == '/api/experiment/detail/611':
            return httpx.Response(200, json={
                'ID': 611, 'name': 'Exp 611',
                'records': [{'ID': 'R1_1', 'name': 'Signal', 'value': 5, 'unit': 'au'}],
            })
        raise AssertionError(f'Unexpected GPCS request: {request.url.path}')

    client, _ = _v2_client({question: proposal}, upstream)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'appos-post-neg', question, locale='zh')
    assert ans['status'] == 'answer'
    assert [s['sourceId'] for s in ans['sources']] == ['experiment:611']


def test_multiple_explicit_experiment_ids_never_silently_use_page_reference():
    question = '请查当前页面打开的实验（编号 610）和实验 611 中记录 R1_1。'
    proposal = {
        'action': {
            'tool': 'record_measurements',
            'target': {'mode': 'reference', 'type': 'experiment', 'reference': 'page'},
            'recordId': 'R1_1',
        },
    }

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        raise AssertionError(f'Unexpected GPCS request: {request.url.path}')

    client, _ = _v2_client({question: proposal}, upstream)
    with client:
        client.get('/assistant/capabilities')
        response = client.post('/assistant/query', json={
            'requestId': 'multi-exp-page', 'scopeKey': 'fixture', 'locale': 'zh',
            'message': question, 'pageObject': {'type': 'experiment', 'id': '610'},
        })
    assert response.status_code == 500
    assert response.json()['code'] == 'plan_unverified'


def test_named_and_confirming_parenthetical_part_id_allows_page_reference_on_object_details():
    question = '请查当前页面打开的元件 Alpha-1（编号 412）的详情。'
    proposal = {
        'action': {
            'tool': 'object_details',
            'target': {'mode': 'reference', 'type': 'part', 'reference': 'page'},
        },
    }

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        if request.url.path == '/api/part/detail/412':
            return httpx.Response(200, json={'ID': 412, 'name': 'Alpha-1', 'functionality': 'promoter'})
        raise AssertionError(f'Unexpected GPCS request: {request.url.path}')

    client, calls = _v2_client({question: proposal}, upstream)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(
            client, 'named-page-confirm', question, locale='zh',
            pageObject={'type': 'part', 'id': '412'},
        )
    assert ans['status'] == 'answer'
    assert len(calls) == 1
    assert [s['sourceId'] for s in ans['sources']] == ['part:412']


def test_record_measurements_keeps_experiment_id_after_record_columns_and_in_revisions():
    q1 = '请查实验 610 中记录 R1_1，给出记录号、测量名称、数值、单位和实验编号。'
    q2 = '改成只列实验编号、记录号和数值。'
    q3 = '加上实验名称。'
    p1 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'id', 'type': 'experiment', 'id': '610'}, 'recordId': 'R1_1'},
        'presentation': {'format': 'table', 'columns': ['recordId', 'measurementName', 'value', 'unit', 'experimentId']},
    }
    p2 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'reference', 'type': 'experiment', 'reference': 'previous'}, 'recordId': 'R1_1'},
        'continuation': 'revision',
        'presentation': {'format': 'table', 'columns': ['experimentId', 'recordId', 'value']},
    }
    p3 = {
        'action': {'tool': 'record_measurements', 'target': {'mode': 'reference', 'type': 'experiment', 'reference': 'previous'}, 'recordId': 'R1_1'},
        'continuation': 'revision',
        'presentation': {'format': 'table', 'columns': ['experimentId', 'recordId', 'value', 'name']},
    }

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        if request.url.path == '/api/experiment/detail/610':
            return httpx.Response(200, json={
                'ID': 610, 'name': 'Demo Exp 610',
                'records': [{'ID': 'R1_1', 'name': 'Signal', 'value': 88, 'unit': ''}],
            })
        raise AssertionError(f'Unexpected GPCS request: {request.url.path}')

    client, _ = _v2_client({q1: p1, q2: p2, q3: p3}, upstream)
    with client:
        client.get('/assistant/capabilities')
        ans1 = _ask(client, 'rec-col-1', q1, locale='zh')
        ans2 = _ask(client, 'rec-col-2', q2, prior=ans1, locale='zh')
        ans3 = _ask(client, 'rec-col-3', q3, prior=ans2, locale='zh')
    assert ans1['display']['columns'] == ['recordId', 'measurementName', 'value', 'unit', 'experimentId']
    assert ans1['display']['unavailableColumns'] == []
    assert ans2['display']['columns'] == ['experimentId', 'recordId', 'value']
    assert ans2['display']['unavailableColumns'] == []
    assert ans3['display']['columns'] == ['experimentId', 'recordId', 'value', 'name']
    assert ans3['display']['unavailableColumns'] == []


@pytest.mark.parametrize('question,locale,expected_field', [
    ("Filter by record-level condition field Catalyst, I haven't decided on the target value yet.", 'en', 'Catalyst'),
    ("Filter by exact host E. coli and condition field Catalyst, though I haven't decided on the value yet.", 'en', 'Catalyst'),
    ('按记录级条件字段 Addition:pC-HSL(uM) 筛选实验，取值我暂时还没定好，等我补充。', 'zh', 'Addition:pC-HSL(uM)'),
    ('按记录级条件字段 "Addition:pC-HSL(uM)" 筛选实验，取值我暂时还没定好，等我补充。', 'zh', 'Addition:pC-HSL(uM)'),
])
def test_deferred_condition_field_handles_en_modifiers_and_parenthesized_custom_fields(question, locale, expected_field):
    proposal = {
        'action': {'tool': 'clarification', 'missingSlot': 'condition', 'reason': 'condition_value_deferred'},
    }
    handler, _ = _search_upstream()
    client, _ = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, f'defer-en-paren-{locale}', question, locale=locale)
    assert ans['status'] == 'clarification'
    assert expected_field in ans['summary']
    assert 'record-level' not in ans['summary']


@pytest.mark.parametrize('question,unresolved,forbidden', [
    ('按宿主大肠杆菌筛选实验，输出字段 experimentId，不过另一个筛选条件我还没定好，等我补充。', ['筛选条件还没定好'], 'experimentId'),
    ('宿主大肠杆菌，不要按记录级条件字段 Catalyst 筛选，其他条件还没定好。', ['其他条件还没定好'], 'Catalyst'),
    ('按记录级条件字段 Catalyst 和 Metal 筛选实验，但两个取值都还没定好。', ['Catalyst 和 Metal 的值还没定好'], 'Catalyst'),
])
def test_deferred_search_guards_block_output_columns_negated_and_multi_fields(question, unresolved, forbidden):
    proposal = {
        'action': {'tool': 'clarification', 'missingSlot': 'condition', 'reason': 'condition_value_deferred'},
    }
    handler, _ = _search_upstream()
    client, _ = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, 'defer-neg-dlg', question, locale='zh')
    assert ans['status'] == 'clarification'
    assert forbidden not in ans['summary']
    assert 'condition_value_deferred' not in ans['summary']

    search_prop = {
        'action': {
            'tool': 'experiment_search',
            'hosts': [{'value': 'Escherichia coli', 'match': 'exact'}],
            'conditions': [],
            'combination': 'and',
            'sameRecord': True,
            'resultKind': 'experiments',
            'resultRange': 'batch',
        },
        'unresolvedRequirements': unresolved,
    }
    client2, _ = _v2_client({question: [search_prop, proposal]}, handler)
    with client2:
        client2.get('/assistant/capabilities')
        ans2 = _ask(client2, 'defer-neg-search', question, locale='zh')
    assert ans2['status'] == 'clarification'
    assert forbidden not in ans2['summary']


@pytest.mark.parametrize('question,locale,expected_cond', [
    ('List experiments without registered methods where Temperature >= 30 C.', 'en', {'field': 'Temperature', 'op': 'gte', 'value': 30, 'unit': 'C', 'scope': 'record'}),
    ('Filter by host E. coli and Temperature(C) >= 30 C.', 'en', {'field': 'Temperature', 'op': 'gte', 'value': 30, 'unit': 'C', 'scope': 'record'}),
    ('不用附方法直接按记录级条件字段 Solvent 等于 DMSO 筛选实验。', 'zh', {'field': 'Solvent', 'op': 'eq', 'value': 'DMSO', 'unit': None, 'scope': 'record'}),
])
def test_unrelated_earlier_negation_and_unit_suffixed_canonical_fields_still_execute(question, locale, expected_cond):
    hosts = [{'value': 'E. coli', 'match': 'exact'}] if 'E. coli' in question else []
    proposal = {
        'action': {
            'tool': 'experiment_search',
            'hosts': hosts,
            'conditions': [expected_cond],
            'combination': 'and',
            'sameRecord': True,
            'resultKind': 'experiments',
            'resultRange': 'batch',
        },
    }
    handler, queries = _search_upstream(items=[{
        'experimentId': 702, 'name': 'Exp-702', 'recordIds': ['A1'], 'contextIds': [12],
        'conditions': [{'name': expected_cond['field'], 'value': expected_cond['value'], 'unit': expected_cond['unit'] or '', 'scope': 'record', 'recordId': 'A1'}],
        'methodId': None, 'methodName': None, 'methodState': 'unregistered', 'methodSourceState': 'null',
    }])
    client, _ = _v2_client({question: proposal}, handler)
    with client:
        client.get('/assistant/capabilities')
        ans = _ask(client, f'search-nonneg-{locale}', question, locale=locale)
    assert ans['status'] == 'answer'
    assert len(queries) == 1


def test_instead_of_current_experiment_does_not_execute_on_ignored_page():
    q1 = 'Check the registered method for this experiment.'
    q2 = 'Check experiment 611 instead of the current experiment.'
    p1 = {
        'action': {'tool': 'clarification', 'missingSlot': 'target', 'missingTarget': 'experiment'},
    }
    p2 = {
        'action': {'tool': 'experiment_method', 'target': {'mode': 'id', 'type': 'experiment', 'id': '611'}},
        'continuation': 'clarification',
    }

    def upstream(request):
        if request.url.path == '/api/part/view':
            return httpx.Response(200, json={'items': []})
        if request.url.path == '/api/experiment/detail/611':
            return httpx.Response(200, json={'ID': 611, 'name': 'Exp 611', 'methodID': 21, 'records': []})
        if request.url.path == '/api/method/detail/21':
            return httpx.Response(200, json={'ID': 21, 'name': 'Method 21', 'date': '2026-01-01', 'author': 'Tester', 'references': [], 'operations': []})
        raise AssertionError(f'Unexpected GPCS request: {request.url.path}')

    client, _ = _v2_client({q1: p1, q2: p2}, upstream)
    with client:
        client.get('/assistant/capabilities')
        ans1 = _ask(client, 'instead-1', q1, locale='en')
        ans2 = _ask(client, 'instead-2', q2, prior=ans1, locale='en', pageObject={'type': 'experiment', 'id': '610'})
    assert ans1['status'] == 'clarification'
    assert ans2['status'] == 'answer'
    assert any(s['sourceId'] == 'experiment:611' for s in ans2['sources'])
    assert not any(s['sourceId'] == 'experiment:610' for s in ans2['sources'])
