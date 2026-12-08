"""Stage 1 verification for AgentProtocol, Settings budget, ModelClient multi-turn, and Conversation state."""

import asyncio
import json
import logging
from typing import get_args

import httpx
import pytest
from pydantic import ValidationError

from assistant.Settings import Settings
from assistant.application.conversation.Conversation import ActiveTask, CandidateDigest, Conversations, TurnDigest
from assistant.application.query.AgentProtocol import (
    AgentEnvelope,
    ClarificationReasonCode,
    ConditionPatch,
    DirectReplyKind,
    DisplaySpec,
    FillPendingSlotAction,
    GroundedTarget,
    RecordMeasurementsCall,
    UnsupportedReasonCode,
)
from assistant.contracts.Contracts import ObjectRef, Query
from assistant.contracts.Failure import Failure
from assistant.domain.Vocabulary import CHINESE_CONDITION_FIELD_ALIASES, CONDITION_FIELD_ALIASES, SPECIES_HOST_ALIASES
from assistant.i18n.Catalog import error_text, text
from assistant.infrastructure.History import History
from assistant.infrastructure.ModelClient import MAX_RAW_TEXT_CHARS, Model


def _settings(**overrides) -> Settings:
    defaults = dict(
        access_mode='shared',
        gpcs_url='http://gpcs.test',
        model_url='http://model.test/v1',
        model_name='fixture',
        model_provider='local',
        scope_confirmed=True,
        scope_key='shared-test',
        gpcs_authorization='token-test',
    )
    defaults.update(overrides)
    return Settings(**defaults)


def test_agent_envelope_all_14_actions_and_schema_size():
    samples = [
        {'kind': 'part_experiments', 'target': {'mode': 'id', 'type': 'part', 'source': 'user_text', 'id': '48'}},
        {'kind': 'measurements', 'target': {'mode': 'reference', 'type': 'experiment', 'source': 'page', 'referenceBasis': 'explicit_page'}},
        {'kind': 'record_measurements', 'target': {'mode': 'reference', 'type': 'experiment', 'source': 'user_text', 'referenceBasis': 'demonstrative'}},
        {'kind': 'experiment_method', 'target': {'mode': 'id', 'type': 'experiment', 'source': 'user_text', 'id': '12'}, 'content': 'steps'},
        {'kind': 'object_details', 'target': {'mode': 'name', 'type': 'part', 'source': 'user_text', 'value': 'BCD8'}},
        {'kind': 'experiment_search', 'hosts': [{'value': 'Escherichia coli', 'match': 'exact'}], 'conditions': [{'field': 'Medium (rich)', 'op': 'eq', 'value': 'YPD', 'scope': 'record'}]},
        {'kind': 'method_search', 'term': 'PCR', 'searchIn': 'title', 'match': 'contains'},
        {'kind': 'catalog_search', 'entityKind': 'part', 'field': 'name', 'operator': '#', 'value': 'BCD'},
        {'kind': 'fill_pending_slot', 'target': {'mode': 'id', 'type': 'experiment', 'source': 'user_text', 'id': '12'}, 'recordId': 'A7|run-2'},
        {'kind': 'revise_active_query', 'basis': 'active', 'upsertConditions': [{'field': 'Medium', 'value': 'LB'}]},
        {'kind': 'select_candidate', 'candidateId': 'cand-1', 'content': 'steps'},
        {'kind': 'ask_clarification', 'missingSlot': 'record', 'reasonCode': 'missing_record'},
        {'kind': 'report_unsupported', 'reasonCode': 'readonly'},
        {'kind': 'direct_reply', 'replyKind': 'greeting'},
    ]
    for sample in samples:
        env = AgentEnvelope.model_validate_json(json.dumps({'action': sample}))
        assert env.action.kind == sample['kind']

    schema_bytes = len(json.dumps(AgentEnvelope.model_json_schema(), ensure_ascii=False).encode('utf-8'))
    assert 1000 < schema_bytes < 60000


@pytest.mark.parametrize('payload', [
    # Forbid copying pageObject.id into mode=id
    {'mode': 'id', 'type': 'part', 'source': 'page', 'id': '901'},
    # Forbid candidate as target source on terminal/incremental actions
    {'mode': 'id', 'type': 'part', 'source': 'candidate', 'id': '48'},
    # Forbid numeric id / name on sample
    {'mode': 'id', 'type': 'sample', 'source': 'user_text', 'id': '1'},
    {'mode': 'name', 'type': 'sample', 'source': 'user_text', 'value': 'S1'},
    # Forbid invalid IDs
    {'mode': 'id', 'type': 'part', 'source': 'user_text', 'id': '0'},
    {'mode': 'id', 'type': 'part', 'source': 'user_text', 'id': '12a'},
    {'mode': 'id', 'type': 'part', 'source': 'user_text', 'id': '1' * 21},
    # Reference source consistency
    {'mode': 'reference', 'type': 'part', 'source': 'user_text', 'referenceBasis': 'explicit_page'},
    {'mode': 'reference', 'type': 'part', 'source': 'page', 'referenceBasis': 'explicit_previous'},
    # Extra field forbidden
    {'mode': 'id', 'type': 'part', 'source': 'user_text', 'id': '48', 'extraField': 'nope'},
])
def test_grounded_target_rejects_invalid_grounding(payload):
    with pytest.raises(ValidationError):
        GroundedTarget.model_validate(payload)


def test_display_spec_and_strict_scalar_validation():
    spec = DisplaySpec(columns=[' experimentId ', 'DOI', 'source'])
    assert spec.columns == ['experimentId', 'DOI', 'source']
    with pytest.raises(ValidationError):
        DisplaySpec(columns=['DOI', 'doi'])
    with pytest.raises(ValidationError):
        DisplaySpec(columns=['   '])

    # StrictStr | StrictFloat | StrictInt must reject booleans (no silent True -> 1 coercion)
    with pytest.raises(ValidationError):
        ConditionPatch(field='Temperature', value=True)
    with pytest.raises(ValidationError):
        FillPendingSlotAction(conditionValue=False)

    # RecordMeasurementsCall allows recordId=None so Layer 1 can convert to clarification
    call = RecordMeasurementsCall(
        target=GroundedTarget(mode='id', type='experiment', source='user_text', id='12'),
    )
    assert call.recordId is None


def test_closed_enums_map_cleanly_to_bilingual_i18n():
    clarification_keys = {
        'target': ('message', 'target'),
        'record_experiment': ('message', 'sample_parent'),
        'missing_record': ('message', 'missing_record'),
        'missing_record_in_new_experiment': ('message', 'missing_record_in_new_experiment'),
        'association_grain': ('message', 'association_grain'),
        'association_scope': ('message', 'association_scope'),
        'association_context_measurements': ('message', 'association_context_measurements'),
        'condition_required': ('message', 'condition_required'),
        'condition_unit': ('message', 'condition_unit'),
        'conditions_limit': ('message', 'conditions_limit'),
        'condition_field_ambiguous': ('message', 'condition_field_ambiguous'),
        'condition_options': ('message', 'condition_combination'),
        'missing_condition_value': ('message', 'missing_condition_value'),
        'missing_condition_to_remove': ('message', 'missing_condition_to_remove'),
        'page_or_previous': ('message', 'target_page_or_previous'),
        'invalid_search_name_symbols': ('error', 'invalid_search_name_symbols'),
    }
    assert set(clarification_keys) == set(get_args(ClarificationReasonCode))
    for lang in ('zh', 'en'):
        for code, (source, key) in clarification_keys.items():
            if source == 'error':
                rendered = error_text(lang, key)
            elif key == 'missing_condition_value':
                rendered = text(lang, key, field='Medium')
            elif key == 'target_page_or_previous':
                rendered = text(lang, key, page_id='901', previous_id='48')
            else:
                rendered = text(lang, key)
            assert rendered.strip(), f'Empty i18n render for {code} in {lang}'
        for code in get_args(UnsupportedReasonCode):
            assert text(lang, code).strip()
        for kind in get_args(DirectReplyKind):
            assert text(lang, kind).strip()

    assert CONDITION_FIELD_ALIASES == {'培养基': 'Medium'}
    assert CHINESE_CONDITION_FIELD_ALIASES['温度'] == 'Temperature'
    assert SPECIES_HOST_ALIASES['大肠杆菌'] == 'Escherichia coli'


def test_settings_effective_model_calls_policy():
    assert Settings(_env_file=None).query_orchestrator_mode == 'v2'
    assert _settings().effective_model_calls() == 4
    assert _settings(query_orchestrator_mode='legacy').effective_model_calls() == 2
    assert _settings(query_orchestrator_mode='legacy', model_calls=1, max_model_calls=4).effective_model_calls() == 1
    assert _settings(query_orchestrator_mode='v2').effective_model_calls() == 4
    assert _settings(query_orchestrator_mode='v2', max_model_calls=3).effective_model_calls() == 3
    assert _settings(query_orchestrator_mode='v2', max_model_calls=2).effective_model_calls() == 2


def test_model_structured_messages_multiturn_cap_and_sanitized_logs(caplog):
    seen_bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen_bodies.append(body)
        if len(seen_bodies) == 1:
            bad_json = '{"action":{"kind":"unknown","blob":"' + ('X' * 3000) + '"}}'
            return httpx.Response(200, json={'model': 'fixture', 'choices': [{'finish_reason': 'stop', 'message': {'content': bad_json}}]})
        good_json = json.dumps({'action': {'kind': 'direct_reply', 'replyKind': 'greeting'}})
        return httpx.Response(200, json={'model': 'fixture', 'choices': [{'finish_reason': 'stop', 'message': {'content': good_json}}]})

    cfg = _settings(query_orchestrator_mode='v2', local_model_plan_tokens=256)
    model = Model(cfg, transport=httpx.MockTransport(handler), request_id='req-1', call_limit=cfg.effective_model_calls())

    async def run():
        caller_msgs = [{'role': 'user', 'content': '{"message":"hi"}'}]
        with caplog.at_level(logging.INFO, logger='uvicorn.error'):
            first = await model.structured_messages('sys', caller_msgs, AgentEnvelope, max_output_tokens=256)
            assert first is None
            assert model.last_failure == 'ValidationError'
            assert model.last_raw_text is not None
            assert len(model.last_raw_text) == MAX_RAW_TEXT_CHARS
            assert len(caller_msgs) == 1  # caller list not mutated

            second_msgs = [
                *caller_msgs,
                {'role': 'assistant', 'content': model.last_raw_text},
                {'role': 'user', 'content': '{"feedback":"fix kind"}'},
            ]
            second = await model.structured_messages('sys', second_msgs, AgentEnvelope, max_output_tokens=256)
            assert second is not None
            assert second.action.kind == 'direct_reply'
            assert len(seen_bodies[1]['messages']) == 4
            assert seen_bodies[1]['max_tokens'] == 256

        with pytest.raises(ValueError):
            await model.structured_messages('sys', [{'role': 'system', 'content': 'bad'}], AgentEnvelope)
        with pytest.raises(ValueError):
            await model.structured_messages('sys', [{'role': 'user', 'content': ''}], AgentEnvelope)
        with pytest.raises(ValueError):
            await model.structured_messages('sys', [], AgentEnvelope)

    asyncio.run(run())
    assert 'XXXXX' not in caplog.text


def test_conversations_v2_failure_preserves_awaiting_task_and_isolates_legacy(tmp_path):
    async def run():
        history = History(_settings(history_path=tmp_path / 'h.sqlite3'))
        cfg_v2 = _settings(query_orchestrator_mode='v2', history_path=tmp_path / 'h.sqlite3')
        convs = Conversations(cfg_v2, lambda: 100.0, history)

        async def noop_verify(_answer):
            return None

        # Turn 1: fresh query fails during planning -> active_task(status='failed', base_call=None)
        q1 = Query(
            requestId='r1',
            scopeKey='shared-test',
            message='查记录 A7|run-2',
            pageObject=ObjectRef(type='experiment', id='12'),
        )
        async def fail_planning(_body, _cid, _state):
            raise Failure(503, 'model_unavailable', 'Model down.')

        with pytest.raises(Failure) as exc1:
            await convs.run('owner-1', q1, fail_planning, noop_verify)
        cid = exc1.value.retry_conversation
        assert cid is not None
        session = convs.sessions[cid]
        assert session.query.active_task is not None
        assert session.query.active_task.status == 'failed'
        assert session.query.active_task.base_call is None
        assert session.query.active_task.origin_page == {'type': 'experiment', 'id': '12'}
        assert session.query.active_task.origin_question == '查记录 A7|run-2'
        assert session.query.recent_turns == []

        # Seed an awaiting_slot active_task + last_executed_task; planning failure must preserve awaiting_slot intact!
        pending_call = RecordMeasurementsCall(
            target=GroundedTarget(mode='reference', type='experiment', source='user_text', referenceBasis='demonstrative'),
            recordId='A7|run-2',
        )
        awaiting = ActiveTask(status='awaiting_slot', base_call=pending_call, missing_slots=('target',), missing_target='experiment', origin_question='查记录 A7|run-2')
        last_ok = ActiveTask(status='executed', base_call=pending_call, origin_question='prev ok')
        session.query.active_task = awaiting
        session.query.last_executed_task = last_ok

        q2 = Query(requestId='r2', conversationId=cid, scopeKey='shared-test', message='它在实验 12 里')
        with pytest.raises(Failure):
            await convs.run('owner-1', q2, fail_planning, noop_verify)
        assert session.query.active_task == awaiting
        assert session.query.last_executed_task == last_ok

        # Turn 3: follow-up merged into attempting_task, then GPCS fails -> saves merged failed task & keeps last_ok
        merged_call = RecordMeasurementsCall(
            target=GroundedTarget(mode='id', type='experiment', source='user_text', id='12'),
            recordId='A7|run-2',
        )
        merged_attempt = ActiveTask(status='executed', base_call=merged_call, origin_question='查记录 A7|run-2\n它在实验 12 里')
        async def fail_gpcs(_body, _cid, state):
            state.attempting_task = merged_attempt
            raise Failure(503, 'gpcs_unavailable', 'GPCS down.')

        q3 = Query(requestId='r3', conversationId=cid, scopeKey='shared-test', message='它在实验 12 里')
        with pytest.raises(Failure):
            await convs.run('owner-1', q3, fail_gpcs, noop_verify)
        assert session.query.active_task is not None
        assert session.query.active_task.status == 'failed'
        assert session.query.active_task.base_call == merged_call
        assert 'A7|run-2' in session.query.active_task.origin_question
        assert session.query.last_executed_task == last_ok

        # Legacy mode must never write active_task on failure
        cfg_legacy = _settings(query_orchestrator_mode='legacy', history_path=tmp_path / 'h2.sqlite3')
        convs_legacy = Conversations(cfg_legacy, lambda: 100.0, History(cfg_legacy))
        q_leg = Query(requestId='rl1', scopeKey='shared-test', message='查实验 12')
        with pytest.raises(Failure) as exc_leg:
            await convs_legacy.run('owner-1', q_leg, fail_planning, noop_verify)
        assert convs_legacy.sessions[exc_leg.value.retry_conversation].query.active_task is None

        # CandidateDigest & TurnDigest immutable fields smoke
        cd = CandidateDigest(candidate_id='c1', entity_type='sample', entity_id='S1', name='S1', experiment_id='12', sample_id='S1')
        td = TurnDigest(turn=1, user_message='hi', page_object=None, status='sources_only', tool='measurements', summary_hint='ok', offered_candidates=(cd,))
        assert td.status == 'sources_only'

    asyncio.run(run())


def test_dynamic_context_chars_setting_and_single_source_protocol_limits():
    from assistant.application.qa import TaskMerger
    from assistant.application.query import AgentProtocol

    assert _settings().dynamic_context_chars == 4096
    assert _settings(dynamic_context_chars=2048).dynamic_context_chars == 2048
    with pytest.raises(ValidationError):
        _settings(dynamic_context_chars=128)
    with pytest.raises(ValidationError):
        _settings(dynamic_context_chars=100000)
    assert AgentProtocol.MAX_DISPLAY_COLUMNS == TaskMerger.MAX_DISPLAY_COLUMNS == 20
    assert AgentProtocol.MAX_HOSTS == TaskMerger.MAX_HOSTS == 20
