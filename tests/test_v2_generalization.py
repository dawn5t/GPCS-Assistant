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
    assert ans['status'] in ('answer', 'sources_only')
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



