"""
Session query-state data structures and versioned v2 persistence helpers.

Owns pure session-state models, UTF-8-bounded serialization for SQLite resume,
and safe fallback reconstruction from archived turns for pre-upgrade histories.
"""

from dataclasses import dataclass, field
import json
import logging
from typing import Literal, get_args

from pydantic import TypeAdapter, ValidationError

from assistant.application.conversation.Reply import ReplyOptions, ResponseStyle
from assistant.application.query.AgentProtocol import ConditionOp, ConditionScope, TerminalCall
from assistant.application.query.Associations import AssociationState
from assistant.application.query.AssociationSummary import SummaryState
from assistant.application.query.Methods import MethodTitlePageState
from assistant.application.query.Pagination import SearchPageState
from assistant.application.query.QueryPlan import (
    DataIntent,
    MissingSlot,
    PlannedQuery,
    QueryPlan,
    SessionObject,
    Target,
    TargetKind,
    UnverifiedDraft,
)
from assistant.contracts.Contracts import HistoryTurn, Query
from assistant.domain.Entities import ENTITY_KINDS, TARGET_KINDS

logger = logging.getLogger(__name__)

TurnStatus = Literal['answer', 'empty', 'partial', 'sources_only', 'clarification', 'unsupported', 'failed']

STATE_SCHEMA_VERSION = 1
_RECENT_TURNS_LIMIT = 6
_TERMINAL_CALL_ADAPTER = TypeAdapter(TerminalCall)
_VALID_TARGET_KINDS: frozenset[str] = frozenset(TARGET_KINDS)
_VALID_ENTITY_KINDS: frozenset[str] = frozenset(ENTITY_KINDS)
_VALID_TURN_STATUSES: frozenset[str] = frozenset(get_args(TurnStatus))
_VALID_MISSING_SLOTS: frozenset[str] = frozenset(get_args(MissingSlot))
_VALID_CONDITION_OPS: frozenset[str] = frozenset(get_args(ConditionOp))
_VALID_CONDITION_SCOPES: frozenset[str] = frozenset(get_args(ConditionScope))
_VALID_DATA_INTENTS: frozenset[str] = frozenset(get_args(DataIntent))
_VALID_RESPONSE_STYLES: frozenset[str] = frozenset(get_args(ResponseStyle))
_VALID_METHOD_CONTENTS: frozenset[str] = frozenset(('registration', 'steps'))


@dataclass
class PendingChoice:
    question: str
    intent: DataIntent
    candidates: dict[str, SessionObject]
    reply: ReplyOptions = field(default_factory=ReplyOptions)
    plan: QueryPlan | None = None
    scopes: dict[str, Literal['page', 'previous']] = field(default_factory=dict)
    method_directory: bool = False
    terminal_call: TerminalCall | None = None


@dataclass
class PendingQuery:
    token: str
    plan: QueryPlan
    reply: ReplyOptions
    kind: Literal['experiment_search', 'part_experiments', 'fields', 'method_search']
    state: SearchPageState | AssociationState | SummaryState | MethodTitlePageState | None = None
    query_id: str = ''
    generation: str | None = None


@dataclass(frozen=True)
class PendingClarification:
    question: str
    missing: MissingSlot
    target: TargetKind | None = None
    page: SessionObject | None = None
    plan: QueryPlan | None = None
    previous: SessionObject | None = None
    revision_base: PlannedQuery | None = None
    condition_field: str | None = None
    failed_target: Target | Literal['ambiguous'] | None = None
    condition_options: tuple[str, str] | None = None


@dataclass(frozen=True)
class CandidateDigest:
    candidate_id: str
    entity_type: TargetKind
    entity_id: str
    name: str
    experiment_id: str | None = None
    sample_id: str | None = None
    reference_scope: Literal['page', 'previous'] | None = None


@dataclass(frozen=True)
class ActiveTask:
    status: Literal['awaiting_slot', 'awaiting_candidate', 'executed', 'failed']
    base_call: TerminalCall | None
    bound_target: SessionObject | None = None
    missing_slots: tuple[MissingSlot, ...] = ()
    missing_target: TargetKind | None = None
    condition_field: str | None = None
    condition_options: tuple[str, ...] = ()
    condition_op: ConditionOp | None = None
    condition_scope: ConditionScope | None = None
    origin_page: SessionObject | None = None
    origin_question: str = ''
    requested_field_map: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class TurnDigest:
    turn: int
    user_message: str
    page_object: SessionObject | None
    status: TurnStatus
    tool: str | None
    summary_hint: str
    verified_entities: tuple[SessionObject, ...] = ()
    offered_candidates: tuple[CandidateDigest, ...] = ()


@dataclass
class QueryState:
    pending: PendingChoice | None = None
    related: list[SessionObject] = field(default_factory=list)
    current: SessionObject | None = None
    page: SessionObject | None = None
    pending_page: PendingQuery | None = None
    clarification: PendingClarification | None = None
    last_query: PlannedQuery | None = None
    failed_request: Query | None = None
    failed_plan: PlannedQuery | None = None
    failed_draft: UnverifiedDraft | None = None
    attempting_plan: PlannedQuery | None = None
    active_task: ActiveTask | None = None
    last_executed_task: ActiveTask | None = None
    recent_turns: list[TurnDigest] = field(default_factory=list)
    attempting_task: ActiveTask | None = None


def _encode_session_object(obj: SessionObject | None) -> dict | None:
    if not obj:
        return None
    encoded: dict[str, str] = {'type': obj['type'], 'id': obj['id']}
    if obj.get('name'):
        encoded['name'] = obj['name']
    if obj.get('experimentId'):
        encoded['experimentId'] = obj['experimentId']
    if obj.get('sampleId'):
        encoded['sampleId'] = obj['sampleId']
    return encoded


def _decode_session_object(raw: object) -> SessionObject | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError('SessionObject must be a mapping.')
    kind = raw.get('type')
    identity = raw.get('id')
    if kind not in _VALID_TARGET_KINDS or not isinstance(identity, str) or not identity:
        raise ValueError('SessionObject has invalid type or id.')
    obj: SessionObject = {'type': kind, 'id': identity}
    for key in ('name', 'experimentId', 'sampleId'):
        value = raw.get(key)
        if value is not None:
            if not isinstance(value, str):
                raise ValueError(f'SessionObject.{key} must be a string.')
            obj[key] = value
    return obj


def _encode_active_task(task: ActiveTask | None) -> dict | None:
    if task is None or task.status == 'failed':
        return None
    return {
        'status': task.status,
        'baseCall': task.base_call.model_dump(mode='json') if task.base_call is not None else None,
        'boundTarget': _encode_session_object(task.bound_target),
        'missingSlots': list(task.missing_slots),
        'missingTarget': task.missing_target,
        'conditionField': task.condition_field,
        'conditionOptions': list(task.condition_options),
        'conditionOp': task.condition_op,
        'conditionScope': task.condition_scope,
        'originPage': _encode_session_object(task.origin_page),
        'originQuestion': task.origin_question,
        'requestedFieldMap': [list(pair) for pair in task.requested_field_map],
    }


def _decode_active_task(raw: object) -> ActiveTask | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError('ActiveTask must be a mapping.')
    status = raw.get('status')
    if status not in ('awaiting_slot', 'awaiting_candidate', 'executed'):
        raise ValueError('ActiveTask has invalid status.')
    raw_call = raw.get('baseCall')
    base_call = _TERMINAL_CALL_ADAPTER.validate_python(raw_call) if raw_call is not None else None
    raw_slots = raw.get('missingSlots', [])
    if not isinstance(raw_slots, list) or any(slot not in _VALID_MISSING_SLOTS for slot in raw_slots):
        raise ValueError('ActiveTask.missingSlots invalid.')
    missing_target = raw.get('missingTarget')
    if missing_target is not None and missing_target not in _VALID_TARGET_KINDS:
        raise ValueError('ActiveTask.missingTarget invalid.')
    condition_field = raw.get('conditionField')
    if condition_field is not None and not isinstance(condition_field, str):
        raise ValueError('ActiveTask.conditionField invalid.')
    raw_options = raw.get('conditionOptions', [])
    if not isinstance(raw_options, list) or any(not isinstance(opt, str) for opt in raw_options):
        raise ValueError('ActiveTask.conditionOptions invalid.')
    condition_op = raw.get('conditionOp')
    if condition_op is not None and condition_op not in _VALID_CONDITION_OPS:
        raise ValueError('ActiveTask.conditionOp invalid.')
    condition_scope = raw.get('conditionScope')
    if condition_scope is not None and condition_scope not in _VALID_CONDITION_SCOPES:
        raise ValueError('ActiveTask.conditionScope invalid.')
    origin_question = raw.get('originQuestion', '')
    if not isinstance(origin_question, str):
        raise ValueError('ActiveTask.originQuestion invalid.')
    raw_map = raw.get('requestedFieldMap', [])
    if (
        not isinstance(raw_map, list)
        or any(not isinstance(pair, list) or len(pair) != 2 or not all(isinstance(v, str) for v in pair) for pair in raw_map)
    ):
        raise ValueError('ActiveTask.requestedFieldMap invalid.')
    return ActiveTask(
        status=status,
        base_call=base_call,
        bound_target=_decode_session_object(raw.get('boundTarget')),
        missing_slots=tuple(raw_slots),
        missing_target=missing_target,
        condition_field=condition_field,
        condition_options=tuple(raw_options),
        condition_op=condition_op,
        condition_scope=condition_scope,
        origin_page=_decode_session_object(raw.get('originPage')),
        origin_question=origin_question,
        requested_field_map=tuple((pair[0], pair[1]) for pair in raw_map),
    )


def _encode_turn_digest(turn: TurnDigest) -> dict:
    return {
        'turn': turn.turn,
        'userMessage': turn.user_message,
        'pageObject': _encode_session_object(turn.page_object),
        'status': turn.status,
        'tool': turn.tool,
        'summaryHint': turn.summary_hint,
        'verifiedEntities': [_encode_session_object(entity) for entity in turn.verified_entities if entity],
        'offeredCandidates': [
            {
                'candidateId': cand.candidate_id,
                'entityType': cand.entity_type,
                'entityId': cand.entity_id,
                'name': cand.name,
                'experimentId': cand.experiment_id,
                'sampleId': cand.sample_id,
                'referenceScope': cand.reference_scope,
            }
            for cand in turn.offered_candidates
        ],
    }


def _decode_turn_digest(raw: object) -> TurnDigest:
    if not isinstance(raw, dict):
        raise ValueError('TurnDigest must be a mapping.')
    turn_no = raw.get('turn')
    user_message = raw.get('userMessage')
    status = raw.get('status')
    tool = raw.get('tool')
    summary_hint = raw.get('summaryHint', '')
    if not isinstance(turn_no, int) or isinstance(turn_no, bool) or turn_no < 1:
        raise ValueError('TurnDigest.turn invalid.')
    if not isinstance(user_message, str) or status not in _VALID_TURN_STATUSES:
        raise ValueError('TurnDigest message or status invalid.')
    if tool is not None and not isinstance(tool, str):
        raise ValueError('TurnDigest.tool invalid.')
    if not isinstance(summary_hint, str):
        raise ValueError('TurnDigest.summaryHint invalid.')
    raw_entities = raw.get('verifiedEntities', [])
    if not isinstance(raw_entities, list):
        raise ValueError('TurnDigest.verifiedEntities invalid.')
    entities = tuple(obj for item in raw_entities if (obj := _decode_session_object(item)) is not None)
    raw_cands = raw.get('offeredCandidates', [])
    if not isinstance(raw_cands, list):
        raise ValueError('TurnDigest.offeredCandidates invalid.')
    cands: list[CandidateDigest] = []
    for item in raw_cands:
        if not isinstance(item, dict):
            raise ValueError('CandidateDigest must be a mapping.')
        cid = item.get('candidateId')
        etype = item.get('entityType')
        eid = item.get('entityId')
        name = item.get('name')
        exp_id = item.get('experimentId')
        sample_id = item.get('sampleId')
        ref_scope = item.get('referenceScope')
        if (
            not isinstance(cid, str) or not cid
            or etype not in _VALID_TARGET_KINDS
            or not isinstance(eid, str) or not eid
            or not isinstance(name, str)
            or (exp_id is not None and not isinstance(exp_id, str))
            or (sample_id is not None and not isinstance(sample_id, str))
            or (ref_scope is not None and ref_scope not in ('page', 'previous'))
        ):
            raise ValueError('CandidateDigest fields invalid.')
        cands.append(CandidateDigest(
            candidate_id=cid,
            entity_type=etype,
            entity_id=eid,
            name=name,
            experiment_id=exp_id,
            sample_id=sample_id,
            reference_scope=ref_scope,
        ))
    return TurnDigest(
        turn=turn_no,
        user_message=user_message,
        page_object=_decode_session_object(raw.get('pageObject')),
        status=status,
        tool=tool,
        summary_hint=summary_hint,
        verified_entities=entities,
        offered_candidates=tuple(cands),
    )


def _encode_pending_choice(choice: PendingChoice | None) -> dict | None:
    if choice is None:
        return None
    # Preserve candidate insertion order as an ordered list of [candidateId, obj] pairs.
    ordered_candidates = [
        [cid, _encode_session_object(obj)]
        for cid, obj in choice.candidates.items()
    ]
    return {
        'question': choice.question,
        'intent': choice.intent,
        'candidates': ordered_candidates,
        'reply': {
            'language': choice.reply.language,
            'style': choice.reply.style,
            'methodContent': choice.reply.methodContent,
        },
        'plan': choice.plan.model_dump(mode='json') if choice.plan is not None else None,
        'scopes': dict(choice.scopes),
        'methodDirectory': choice.method_directory,
        'terminalCall': choice.terminal_call.model_dump(mode='json') if choice.terminal_call is not None else None,
    }


def _decode_pending_choice(raw: object) -> PendingChoice | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError('PendingChoice must be a mapping.')
    question = raw.get('question')
    intent = raw.get('intent')
    if not isinstance(question, str) or intent not in _VALID_DATA_INTENTS:
        raise ValueError('PendingChoice question or intent invalid.')
    raw_cands = raw.get('candidates')
    if not isinstance(raw_cands, list):
        raise ValueError('PendingChoice.candidates must be a list.')
    candidates: dict[str, SessionObject] = {}
    for entry in raw_cands:
        if not isinstance(entry, list) or len(entry) != 2 or not isinstance(entry[0], str) or not entry[0]:
            raise ValueError('PendingChoice candidate entry invalid.')
        obj = _decode_session_object(entry[1])
        if obj is None:
            raise ValueError('PendingChoice candidate target missing.')
        candidates[entry[0]] = obj
    raw_reply = raw.get('reply', {})
    if not isinstance(raw_reply, dict):
        raise ValueError('PendingChoice.reply invalid.')
    lang = raw_reply.get('language', 'zh')
    style = raw_reply.get('style', 'default')
    method_content = raw_reply.get('methodContent', 'registration')
    if (
        lang not in ('zh', 'en')
        or style not in _VALID_RESPONSE_STYLES
        or method_content not in _VALID_METHOD_CONTENTS
    ):
        raise ValueError('PendingChoice.reply fields invalid.')
    raw_plan = raw.get('plan')
    plan = QueryPlan.model_validate(raw_plan) if raw_plan is not None else None
    raw_scopes = raw.get('scopes', {})
    if (
        not isinstance(raw_scopes, dict)
        or any(not isinstance(k, str) or v not in ('page', 'previous') for k, v in raw_scopes.items())
    ):
        raise ValueError('PendingChoice.scopes invalid.')
    method_directory = raw.get('methodDirectory', False)
    if not isinstance(method_directory, bool):
        raise ValueError('PendingChoice.methodDirectory invalid.')
    raw_call = raw.get('terminalCall')
    terminal_call = _TERMINAL_CALL_ADAPTER.validate_python(raw_call) if raw_call is not None else None
    return PendingChoice(
        question=question,
        intent=intent,
        candidates=candidates,
        reply=ReplyOptions(language=lang, style=style, methodContent=method_content),
        plan=plan,
        scopes=dict(raw_scopes),
        method_directory=method_directory,
        terminal_call=terminal_call,
    )


def _dump_json(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(',', ':'))


def serialize_query_state(state: QueryState, *, max_bytes: int) -> str | None:
    """
    Serialize durable v2 QueryState into a versioned JSON string bounded by max_bytes UTF-8 bytes.

    Never mutates the live QueryState. Trims copies in priority order:
    recent_turns (oldest first) -> last_executed_task -> active_task.origin_question.
    Returns None if the state still exceeds max_bytes.
    """
    payload: dict = {
        'version': STATE_SCHEMA_VERSION,
        'current': _encode_session_object(state.current),
        'activeTask': _encode_active_task(state.active_task),
        'lastExecutedTask': _encode_active_task(state.last_executed_task),
        'recentTurns': [_encode_turn_digest(turn) for turn in state.recent_turns[-_RECENT_TURNS_LIMIT:]],
        'pending': _encode_pending_choice(state.pending),
    }
    encoded = _dump_json(payload)
    if len(encoded.encode('utf-8')) <= max_bytes:
        return encoded

    while payload['recentTurns'] and len(encoded.encode('utf-8')) > max_bytes:
        payload['recentTurns'].pop(0)
        encoded = _dump_json(payload)
    if len(encoded.encode('utf-8')) <= max_bytes:
        return encoded

    if payload['lastExecutedTask'] is not None:
        payload['lastExecutedTask'] = None
        encoded = _dump_json(payload)
    if len(encoded.encode('utf-8')) <= max_bytes:
        return encoded

    if isinstance(payload['activeTask'], dict) and payload['activeTask'].get('originQuestion'):
        prose = payload['activeTask']['originQuestion']
        while prose and len(encoded.encode('utf-8')) > max_bytes:
            excess = len(encoded.encode('utf-8')) - max_bytes
            # Trim conservatively in characters (UTF-8 CJK characters are up to 3 bytes each).
            drop = max(1, min(len(prose), (excess + 2) // 3))
            prose = prose[drop:]
            payload['activeTask']['originQuestion'] = prose
            encoded = _dump_json(payload)
    if len(encoded.encode('utf-8')) <= max_bytes:
        return encoded
    return None


def deserialize_query_state(raw_json: str) -> QueryState | None:
    """
    Deserialize a versioned v2 QueryState snapshot.

    Bounded degradation: returns None (with a sanitized warning log) when the snapshot
    schema version is unsupported or JSON structure is corrupted so callers can rebuild
    verified state from archived turns without mutating history.
    """
    try:
        payload = json.loads(raw_json)
        if not isinstance(payload, dict) or payload.get('version') != STATE_SCHEMA_VERSION:
            logger.warning('Unsupported persisted session state version; falling back to turn rebuild.')
            return None
        current = _decode_session_object(payload.get('current'))
        active_task = _decode_active_task(payload.get('activeTask'))
        last_executed_task = _decode_active_task(payload.get('lastExecutedTask'))
        raw_turns = payload.get('recentTurns', [])
        if not isinstance(raw_turns, list):
            raise ValueError('recentTurns must be a list.')
        recent_turns = [_decode_turn_digest(item) for item in raw_turns[-_RECENT_TURNS_LIMIT:]]
        pending = _decode_pending_choice(payload.get('pending'))
        return QueryState(
            current=current,
            active_task=active_task,
            last_executed_task=last_executed_task,
            recent_turns=recent_turns,
            pending=pending,
        )
    except (json.JSONDecodeError, ValidationError, ValueError, TypeError):
        logger.warning('Invalid persisted session state payload; falling back to turn rebuild.')
        return None


def _primary_entity_from_turn(turn: HistoryTurn) -> SessionObject | None:
    answer = turn.answer
    if answer.status not in ('answer', 'partial', 'sources_only'):
        return None
    if answer.partOverview is not None:
        return {'type': 'part', 'id': answer.partOverview.partId}
    if answer.partExperiments is not None:
        return {'type': 'part', 'id': answer.partExperiments.partId}
    if answer.experimentMethod is not None:
        return {'type': 'experiment', 'id': answer.experimentMethod.experimentId}
    if answer.visibleFields is not None and answer.visibleFields.entityType in _VALID_ENTITY_KINDS:
        return {'type': answer.visibleFields.entityType, 'id': answer.visibleFields.entityId}
    unique_sources: list[SessionObject] = []
    seen: set[tuple[str, str]] = set()
    for src in answer.sources:
        if src.entityType not in _VALID_ENTITY_KINDS:
            continue
        key = (src.entityType, src.entityId)
        if key not in seen:
            seen.add(key)
            unique_sources.append({'type': src.entityType, 'id': src.entityId})
    if len(unique_sources) == 1:
        return unique_sources[0]
    return None


def rebuild_query_state_from_turns(turns: list[HistoryTurn]) -> QueryState:
    """
    Reconstruct minimal durable QueryState from archived turns (ascending by sequence).

    Used when resuming pre-upgrade conversations where state_json is NULL or on snapshot
    degradation. Extracts verified source entities and clarification candidate IDs without
    guessing ambiguous targets.
    """
    ordered = sorted(turns, key=lambda item: item.sequence)[-_RECENT_TURNS_LIMIT:]
    digests: list[TurnDigest] = []
    for turn in ordered:
        answer = turn.answer
        page_obj: SessionObject | None = (
            {'type': turn.pageObject.type, 'id': turn.pageObject.id}
            if turn.pageObject is not None
            else None
        )
        verified: list[SessionObject] = []
        seen_entities: set[tuple[str, str]] = set()
        for src in answer.sources:
            if src.entityType not in _VALID_ENTITY_KINDS:
                continue
            key = (src.entityType, src.entityId)
            if key not in seen_entities:
                seen_entities.add(key)
                verified.append({'type': src.entityType, 'id': src.entityId})
        offered: list[CandidateDigest] = []
        for cand in answer.candidates:
            if cand.type not in _VALID_TARGET_KINDS:
                continue
            offered.append(CandidateDigest(
                candidate_id=cand.candidateId,
                entity_type=cand.type,
                entity_id=cand.id,
                name=cand.name,
                experiment_id=cand.experimentId,
                sample_id=cand.sampleId,
                reference_scope=cand.referenceScope,
            ))
        summary_hint = (answer.summary or '')[:240]
        digests.append(TurnDigest(
            turn=turn.sequence,
            user_message=turn.message[:500],
            page_object=page_obj,
            status=answer.status,
            tool=None,
            summary_hint=summary_hint,
            verified_entities=tuple(verified[:12]),
            offered_candidates=tuple(offered),
        ))
    current = _primary_entity_from_turn(ordered[-1]) if ordered else None
    return QueryState(current=current, recent_turns=digests)
