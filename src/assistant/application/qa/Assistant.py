"""Read-only query orchestration with validated model proposals."""
import asyncio
from collections.abc import Sequence
from dataclasses import replace
import re

from assistant.application.conversation.Conversation import (
    ActiveTask,
    CandidateDigest,
    PendingClarification,
    QueryState,
    TurnDigest,
)
from assistant.application.conversation.Reply import ReplyOptions, reply_options
from assistant.application.qa import AgentLoop, Continuation, TargetResolution
from assistant.application.qa.ActionGuard import (
    ClarifyAction,
    DirectReplyOutcome,
    ExecuteTerminal,
    OfferConflictChoice,
    UnsupportedAction,
)
from assistant.application.qa.AssociationIntent import association_intent
from assistant.application.qa.Planning import plan
from assistant.application.qa.PromptBuilder import compact_entity
from assistant.application.qa.QueryIntent import (
    OVERALL, has_named_target, numbered_mentions, record_operand_texts, typed_reference,
)
from assistant.application.qa.RecordProjection import RECORD_DISPLAY_COLUMNS
from assistant.application.qa.RecordResume import retain_record_correction
from assistant.application.qa.Summary import summarize
from assistant.application.qa.Validation import resolve_reference
from assistant.application.query.AgentProtocol import (
    ClarificationReasonCode,
    ExperimentSearchCall,
    GroundedTarget,
    RecordMeasurementsCall,
    TerminalCall,
)
from assistant.application.query.Associations import AssociationState, association_page
from assistant.application.query.AssociationSummary import summary_page
from assistant.application.query.Fields import catalog_fields, method_body_search, visible_fields
from assistant.application.query.Measurements import record_measurements
from assistant.application.query.Methods import MethodTitlePageState, experiment_method, method_detail, method_search
from assistant.application.query.QueryPlan import (
    CatalogAction, DataIntent, DialogueAction, MethodAction, NameRef, ObjectAction, PlannedQuery,
    QueryPlan, SearchAction, SessionObject, Target, TargetKind,
)
from assistant.application.query.Retrieval import (
    empty_result, experiment, experiment_metadata, literal, notice, part_experiments, part_overview,
)
from assistant.contracts.Failure import Failure
from assistant.i18n.Catalog import condition_field_label, entity_label, error_text, text
from assistant.infrastructure.GPCSClient import GPCS
from assistant.infrastructure.ModelClient import Model

SUPPORTED_COLUMNS = {
    'part_experiments': {'experimentId', 'name', 'relationshipKinds', 'methodId', 'source'},
    'experiment_search': set(Continuation.EXPERIMENT_SEARCH_COLUMNS),
    'record_measurements': RECORD_DISPLAY_COLUMNS,
}

DIALOGUE = {
    '你好': 'greeting', '您好': 'greeting', '你好呀': 'greeting',
    '早上好': 'greeting', '晚上好': 'greeting', 'hi': 'greeting',
    'hello': 'greeting', 'hey': 'greeting',
    '谢谢': 'thanks', '谢谢你': 'thanks', 'thanks': 'thanks', 'thank you': 'thanks',
    '你是谁': 'help', '你能做什么': 'help', 'what can you do': 'help',
}
_INTERNAL_REASON_CODE = re.compile(r'^[A-Za-z0-9_.-]+$')

_V2_CLARIFICATION_MESSAGES: dict[ClarificationReasonCode, str] = {
    'target': 'target',
    'record_experiment': 'sample_parent',
    'missing_record': 'missing_record',
    'missing_record_in_new_experiment': 'missing_record_in_new_experiment',
    'association_grain': 'association_grain',
    'association_scope': 'association_scope',
    'association_context_measurements': 'association_context_measurements',
    'condition_required': 'condition_required',
    'condition_unit': 'condition_unit',
    'conditions_limit': 'conditions_limit',
    'condition_field_ambiguous': 'condition_field_ambiguous',
    'condition_options': 'condition_combination',
    'missing_condition_value': 'missing_condition_value',
    'missing_condition_to_remove': 'missing_condition_to_remove',
    'page_or_previous': 'target_page_or_previous',
    'invalid_search_name_symbols': 'invalid_search_name_symbols',
}


def _candidate_digests(session: QueryState) -> tuple[CandidateDigest, ...]:
    if session.pending is None:
        return ()
    return tuple(
        CandidateDigest(
            candidate_id=cid,
            entity_type=obj['type'],
            entity_id=obj['id'],
            name=obj.get('name', obj['id']),
            experiment_id=obj.get('experimentId'),
            sample_id=obj.get('sampleId'),
            reference_scope=session.pending.scopes.get(cid),
        )
        for cid, obj in session.pending.candidates.items()
    )


def _verified_entities_from_result(result: dict, obj: SessionObject | None) -> tuple[SessionObject, ...]:
    source_keys = {
        (source['entityType'], source['entityId'])
        for source in result.get('sources', ())
        if source.get('entityType') and source.get('entityId')
    }
    items: list[SessionObject] = []
    seen: set[tuple[str, str]] = set()
    if obj is not None:
        obj_verified = (obj['type'], obj['id']) in source_keys or (
            obj['type'] == 'sample'
            and bool(obj.get('experimentId'))
            and ('experiment', obj['experimentId']) in source_keys
        )
        if obj_verified:
            compact = compact_entity(obj)
            if compact is not None:
                items.append(compact)
                seen.add((compact['type'], compact['id']))
    for source in result.get('sources', ()):
        etype = source.get('entityType')
        eid = source.get('entityId')
        if etype and eid and (etype, eid) not in seen:
            seen.add((etype, eid))
            items.append({'type': etype, 'id': eid})
            if len(items) >= 10:
                break
    return tuple(items)


def _append_v2_turn(
    session: QueryState,
    user_message: str,
    page: SessionObject | None,
    status: str,
    tool: str | None,
    summary_hint: str,
    *,
    verified_entities: tuple[SessionObject, ...] = (),
    offered_candidates: tuple[CandidateDigest, ...] = (),
) -> None:
    next_turn = (session.recent_turns[-1].turn + 1) if session.recent_turns else 1
    compact_page = compact_entity(page)
    session.recent_turns.append(TurnDigest(
        turn=next_turn,
        user_message=user_message[:300],
        page_object=compact_page,
        status=status,
        tool=tool,
        summary_hint=(summary_hint or '')[:200],
        verified_entities=verified_entities,
        offered_candidates=offered_candidates,
    ))
    del session.recent_turns[:-6]


def _bind_call_target(call: TerminalCall | None, obj: SessionObject | None) -> TerminalCall | None:
    if call is None or obj is None or not hasattr(call, 'target'):
        return call
    updates: dict = {}
    if obj['type'] == 'sample':
        updates['target'] = GroundedTarget(mode='reference', type='sample', source='session', referenceBasis='explicit_previous')
    elif obj['id'].isascii() and obj['id'].isdecimal():
        updates['target'] = GroundedTarget(mode='id', type=obj['type'], source='session', id=obj['id'])
    if hasattr(call, 'chooseRelated'):
        updates['chooseRelated'] = None
    return call.model_copy(update=updates) if updates else call


def _ensure_v2_measurement_anchor(result: dict, tool: str) -> None:
    """
    Guarantee /experiment/<id>#experiment-records anchor rendering on frozen GPCS-Web
    for non-empty v2 measurement projections without altering user-requested table columns.
    """
    if tool not in ('record_measurements', 'measurements') or not result.get('facts'):
        return
    display = result.get('display')
    if not isinstance(display, dict):
        return
    columns = display.get('columns') or []
    if not columns:
        return
    if display.get('sourcePlacement') == 'afterTable' and not [c for c in columns if c != 'source']:
        display['sourcePlacement'] = 'default'
    if (any(col in ('experimentId', 'name') for col in columns)
            and 'source' not in columns
            and display.get('sourcePlacement') == 'default'):
        display['sourcePlacement'] = 'afterTable'


def _render_v2_clarification(
    result: dict,
    session: QueryState,
    outcome: ClarifyAction,
    user_message: str,
    page: SessionObject | None,
    options: ReplyOptions,
) -> None:
    lang = options.language
    if outcome.server_template == 'target_failed_ambiguous':
        summary = text(lang, 'target_failed_ambiguous', page_id=outcome.failed_page_id or '')
        result.update(status='clarification', summary=summary)
        _append_v2_turn(session, user_message, page, 'clarification', None, summary)
        return
    if outcome.server_template == 'target_failed_or_page':
        summary = text(
            lang,
            'target_failed_or_page',
            page_id=outcome.failed_page_id or '',
            previous=literal(outcome.failed_previous_label or ''),
        )
        result.update(status='clarification', summary=summary)
        _append_v2_turn(session, user_message, page, 'clarification', None, summary)
        return

    TargetResolution.clear_pending(session)
    Continuation.clear_pending_page(session)
    session.active_task = ActiveTask(
        status='awaiting_slot',
        base_call=outcome.draft_call,
        missing_slots=(outcome.missing_slot,),
        missing_target=outcome.missing_target,
        condition_field=outcome.condition_field,
        condition_options=outcome.condition_options,
        condition_op=outcome.condition_op,
        condition_scope=outcome.condition_scope,
        origin_page=compact_entity(page),
        origin_question=outcome.question[:2000],
        requested_field_map=outcome.requested_field_map,
    )
    code = outcome.reason_code
    if code == 'condition_options':
        header = text(lang, 'condition_combination')
        if outcome.condition_options:
            labels = '\n'.join(f'{idx}. {literal(val)}' for idx, val in enumerate(outcome.condition_options, 1))
            summary = f'{header}\n\n{labels}'
        else:
            summary = header
        result.update(status='unsupported', summary=summary)
    elif code == 'missing_condition_value':
        field_text = literal(condition_field_label(lang, outcome.condition_field or ''))
        summary = text(lang, 'missing_condition_value', field=field_text)
        result.update(status='clarification', summary=summary)
    elif code == 'invalid_search_name_symbols':
        summary = error_text(lang, 'invalid_search_name_symbols')
        result.update(status='clarification', summary=summary)
    elif code == 'page_or_previous':
        if page is not None and session.current is not None and page['id'] != session.current['id']:
            summary = text(lang, 'target_page_or_previous', page_id=page['id'], previous_id=session.current['id'])
        else:
            prompt_key = _target_prompt(outcome.missing_target) if outcome.missing_target else 'target'
            summary = text(lang, prompt_key)
        result.update(status='clarification', summary=summary)
    elif code == 'target':
        prompt_key = _target_prompt(outcome.missing_target) if outcome.missing_target else 'target'
        summary = text(lang, prompt_key)
        result.update(status='clarification', summary=summary)
    else:
        summary = text(lang, _V2_CLARIFICATION_MESSAGES[code])
        result.update(status='clarification', summary=summary)

    tool = outcome.draft_call.kind if outcome.draft_call is not None else None
    _append_v2_turn(session, user_message, page, result['status'], tool, summary)


def _commit_v2_turn(
    result: dict,
    session: QueryState,
    *,
    user_message: str,
    page: SessionObject | None,
    question: str,
    tool: str,
    v2_call: TerminalCall | None,
    v2_req_map: tuple[tuple[str, str], ...],
    obj: SessionObject | None,
    is_paging: bool = False,
    record_name_failed: bool = False,
) -> None:
    """Single v2 exit hook committing ActiveTask, last_executed_task, and TurnDigest across all outcomes."""
    status = result['status']
    if is_paging:
        _append_v2_turn(
            session,
            user_message,
            page,
            status,
            tool,
            result.get('summary') or f'{tool}:{status}',
            verified_entities=_verified_entities_from_result(result, obj),
        )
        return

    origin_page = compact_entity(page)
    if session.pending is not None and status == 'clarification':
        session.active_task = ActiveTask(
            status='awaiting_candidate',
            base_call=v2_call,
            bound_target=compact_entity(obj),
            origin_page=origin_page,
            origin_question=question[:2000],
            requested_field_map=v2_req_map,
        )
        _append_v2_turn(
            session,
            user_message,
            page,
            status,
            tool,
            result.get('summary') or '',
            offered_candidates=_candidate_digests(session),
        )
        return

    if record_name_failed and isinstance(v2_call, RecordMeasurementsCall):
        reset_call = v2_call.model_copy(update={
            'target': GroundedTarget(mode='reference', type='experiment', source='user_text', referenceBasis='demonstrative'),
        })
        session.active_task = ActiveTask(
            status='awaiting_slot',
            base_call=reset_call,
            missing_slots=('target',),
            missing_target='experiment',
            origin_page=origin_page,
            origin_question=question[:2000],
            requested_field_map=v2_req_map,
        )
        _append_v2_turn(session, user_message, page, status, tool, result.get('summary') or '')
        return

    bound_call = _bind_call_target(v2_call, obj)
    compact_obj = compact_entity(obj)

    if status == 'clarification':
        missing = (
            'record' if tool == 'record_measurements'
            else 'relationship' if tool in ('part_experiments', 'measurements')
            else 'condition' if tool == 'experiment_search'
            else 'target'
        )
        absent_field: str | None = None
        if isinstance(bound_call, ExperimentSearchCall) and result.get('summary'):
            req_lookup = dict(v2_req_map)
            matched_fields: list[str] = []
            seen_cf: set[str] = set()
            for cond in bound_call.conditions:
                cf = cond.field.casefold()
                if cf in seen_cf:
                    continue
                display_field = req_lookup.get(cf, cond.field)
                if literal(display_field) in result['summary'] or literal(cond.field) in result['summary']:
                    seen_cf.add(cf)
                    matched_fields.append(cond.field)
            if len(matched_fields) == 1:
                absent_field = matched_fields[0]
        session.active_task = ActiveTask(
            status='awaiting_slot',
            base_call=bound_call,
            bound_target=compact_obj,
            missing_slots=(missing,),
            condition_field=absent_field,
            origin_page=origin_page,
            origin_question=question[:2000],
            requested_field_map=v2_req_map,
        )
        _append_v2_turn(session, user_message, page, status, tool, result.get('summary') or '')
        return

    if status == 'empty':
        session.active_task = ActiveTask(
            status='executed',
            base_call=bound_call,
            bound_target=compact_obj,
            origin_page=origin_page,
            origin_question=question[:2000],
            requested_field_map=v2_req_map,
        )
        _append_v2_turn(
            session,
            user_message,
            page,
            status,
            tool,
            result.get('summary') or '',
            verified_entities=_verified_entities_from_result(result, obj),
        )
        return

    if status in ('answer', 'partial', 'sources_only'):
        executed = ActiveTask(
            status='executed',
            base_call=bound_call,
            bound_target=compact_obj,
            origin_page=origin_page,
            origin_question=question[:2000],
            requested_field_map=v2_req_map,
        )
        session.active_task = executed
        session.last_executed_task = ActiveTask(
            status='executed',
            base_call=bound_call.model_copy(deep=True) if bound_call is not None else None,
            bound_target=dict(compact_obj) if compact_obj is not None else None,
            origin_page=dict(origin_page) if origin_page is not None else None,
            origin_question=question[:2000],
            requested_field_map=v2_req_map,
        )
        _append_v2_turn(
            session,
            user_message,
            page,
            status,
            tool,
            result.get('summary') or f'{tool}:{status}',
            verified_entities=_verified_entities_from_result(result, obj),
        )
        return

    _append_v2_turn(session, user_message, page, status, tool, result.get('summary') or '')


def _target_prompt(kind: TargetKind) -> str:
    return 'sample_parent' if kind == 'sample' else f'target_{kind}'


def _missing_target_prompt(question: str, page, session: QueryState, hint: TargetKind | None = None) -> str | None:
    target = typed_reference(question)
    if target is None and hint is not None:
        target = Target(mode='reference', type=hint, reference='demonstrative')
    if target and not numbered_mentions(question) and not has_named_target(question) and resolve_reference(target, page, session.current) is None:
        return _target_prompt(target.type)
    return None


def _remember_query(
    session: QueryState,
    result,
    plan: QueryPlan,
    question: str,
    fields: tuple[str, ...] = (),
    obj: SessionObject | None = None,
) -> None:
    if result['status'] not in ('answer', 'empty', 'partial', 'sources_only'):
        return
    if not (result['sources'] or result.get('experimentSearch') is not None):
        return
    # Preserve the executed identity and parameters independently of tokens.
    saved = plan.model_copy(deep=True)
    if obj is not None and isinstance(saved.action, ObjectAction):
        if obj['type'] == 'sample' or not (obj['id'].isascii() and obj['id'].isdecimal()):
            session.last_query = None
            return
        saved.action.target = Target(mode='id', type=obj['type'], id=obj['id'])
        saved.action.chooseRelated = None
    session.last_query = PlannedQuery(saved, question, fields)


def _apply_pending_clarification(
    result,
    session: QueryState,
    prepared: PendingClarification,
    options: ReplyOptions,
) -> None:
    TargetResolution.clear_pending(session)
    Continuation.clear_pending_page(session)
    session.clarification = prepared
    if prepared.plan and prepared.plan.continuation == 'new' and not prepared.failed_target:
        session.failed_request = session.failed_plan = None
    if prepared.condition_options:
        summary = text(options.language, 'condition_combination')
        labels = '\n'.join(f'{index}. {literal(value)}' for index, value in enumerate(prepared.condition_options, 1))
        result.update(status='unsupported', summary=f'{summary}\n\n{labels}')
        return
    summary = text(options.language, _target_prompt(prepared.target) if prepared.target else 'target')
    if prepared.failed_target == 'ambiguous' and prepared.page:
        summary = text(options.language, 'target_failed_ambiguous', page_id=prepared.page['id'])
    elif isinstance(prepared.failed_target, Target) and prepared.page:
        alternative = literal(prepared.failed_target.value or prepared.failed_target.id)
        summary = text(options.language, 'target_failed_or_page', page_id=prepared.page['id'], previous=alternative)
    if prepared.condition_field:
        field = condition_field_label(options.language, prepared.condition_field)
        summary = text(options.language, 'missing_condition_value', field=field)
    if prepared.missing == 'unit':
        summary = text(options.language, 'condition_unit')
    elif prepared.missing == 'record':
        summary = text(options.language, 'missing_record_in_new_experiment')
    elif prepared.missing == 'result_kind':
        summary = text(options.language, 'association_grain')
    elif prepared.missing == 'relationship':
        if (prepared.plan is not None and isinstance(prepared.plan.action, DialogueAction)
                and prepared.plan.action.reason == 'association_context_measurements'):
            summary = text(options.language, 'association_context_measurements')
        else:
            summary = text(options.language, 'association_scope')
    elif prepared.revision_base:
        summary = text(options.language, 'missing_condition_to_remove')
    elif prepared.missing == 'condition' and not prepared.condition_field:
        summary = text(options.language, 'condition_required')
    if prepared.previous and prepared.page:
        TargetResolution.offer_choice(
            result,
            session,
            prepared.question,
            'overview',
            [prepared.page, prepared.previous],
            page_or_previous=True,
            plan=prepared.plan,
        )
        summary = text(
            options.language,
            'target_page_or_previous',
            page_id=prepared.page['id'],
            previous_id=prepared.previous['id'],
        )
    result.update(status='clarification', summary=summary)


def _handle_dialogue_action(
    result,
    session: QueryState,
    proposal: QueryPlan,
    action: DialogueAction,
    question: str,
    page: SessionObject | None,
    options: ReplyOptions,
    max_reply_chars: int,
) -> None:
    if action.tool == 'unsupported':
        reason = action.reason if action.reason in (
            'condition_combination', 'method_body_exact', 'association_context_measurements',
        ) else 'readonly'
        missing = {
            'condition_combination': 'condition',
            'method_body_exact': 'condition',
            'association_context_measurements': 'relationship',
        }.get(reason)
        if missing:
            session.clarification = PendingClarification(
                question[:2000],
                missing,
                None,
                page,
                proposal if reason == 'association_context_measurements' else None,
            )
        result.update(status='unsupported', summary=text(options.language, reason))
        return
    if action.tool == 'clarification':
        result.update(status='clarification', summary=text(options.language, 'target'))
        missing = action.missingSlot or ('target' if action.missingTarget else None)
        if missing:
            session.clarification = PendingClarification(
                question[:2000],
                missing,
                action.missingTarget,
                page,
                proposal if action.reason == 'association_context_measurements' else None,
            )
        if missing == 'target':
            prompt = _missing_target_prompt(question, page, session, action.missingTarget) or 'target'
        elif missing == 'result_kind':
            prompt = 'association_grain'
        elif missing == 'relationship':
            prompt = (
                'association_context_measurements'
                if action.reason == 'association_context_measurements'
                else 'association_scope'
            )
        elif missing in ('condition', 'unit'):
            if action.reason == 'conditions_limit':
                prompt = 'conditions_limit'
            elif action.reason == 'condition_unit':
                prompt = 'condition_unit'
            elif action.reason == 'condition_required':
                prompt = 'condition_required'
            elif action.reason == 'condition_field_ambiguous':
                prompt = 'condition_field_ambiguous'
            elif action.reason == 'invalid_search_name_symbols':
                result['summary'] = error_text(options.language, 'invalid_search_name_symbols')
                return
            else:
                reason = (action.reason or '').strip()
                is_internal = not reason or bool(_INTERNAL_REASON_CODE.fullmatch(reason))
                prompt = ('condition_unit' if missing == 'unit' else 'condition_required') if is_internal else None
        else:
            prompt = _missing_target_prompt(question, page, session, action.missingTarget)
            association = association_intent(question)
            if not prompt and association:
                prompt = association.clarification
        reason = (action.reason or '').strip()
        if not prompt and (not reason or _INTERNAL_REASON_CODE.fullmatch(reason)):
            prompt = 'missing_record_in_new_experiment' if missing == 'record' else 'target'
        if prompt:
            result['summary'] = text(options.language, prompt)
        elif reason:
            result['summary'] = literal(reason[:max_reply_chars])
        return
    reason = action.reason if action.reason in ('greeting', 'thanks', 'help', 'query_paused') else 'help'
    result.update(status='answer', summary=text(options.language, reason))


class Assistant:
    def __init__(self, config, gpcs_transport=None, model_transport=None):
        self.config, self.gpcs_transport, self.model_transport = config, gpcs_transport, model_transport
        self.gpcs_semaphore = asyncio.Semaphore(config.gpcs_concurrency)

    async def execute(self, body, cid, session: QueryState, *, gpcs=None, verify_access=None):
        options = reply_options(body.message, body.locale)
        result = empty_result(body, cid)
        result.update(answerLanguage=options.language, responseStyle=options.style)
        if options.clarification:
            result.update(status='clarification', summary=text(options.language, options.clarification))
            return result
        page = {'type': body.pageObject.type, 'id': body.pageObject.id} if body.pageObject else None
        gpcs = gpcs or GPCS(self.config, self.gpcs_transport, self.gpcs_semaphore)
        model = Model(
            self.config,
            self.model_transport,
            gpcs.deadline,
            request_id=body.requestId,
            call_limit=self.config.effective_model_calls(),
            session_id=cid,
        )
        v2_mode = self.config.query_orchestrator_mode == 'v2'
        clarification = session.clarification
        question = body.message
        requested_fields = ()
        pending = None
        from_selection = False
        is_paging = False
        v2_call: TerminalCall | None = None
        v2_req_map: tuple[tuple[str, str], ...] = ()

        if body.pageCursor:
            is_paging = True
            resumed = await Continuation.resume_page(
                gpcs,
                body,
                result,
                session,
                page,
                max_state_bytes=self.config.continuation_state_bytes,
            )
            if isinstance(resumed, Continuation.ContinuedSearch):
                if v2_mode:
                    _commit_v2_turn(
                        result, session, user_message=body.message, page=page, question=question,
                        tool='experiment_search', v2_call=None, v2_req_map=(), obj=None, is_paging=True,
                    )
                return result
            pending = resumed.pending
            options = resumed.options
            proposal = resumed.proposal
            selected_obj = resumed.selected_obj
        else:
            selected = await TargetResolution.resolve_selection(body, model, result, session, page)
            if isinstance(selected, TargetResolution.SelectionClarified):
                if v2_mode:
                    _append_v2_turn(
                        session,
                        body.message,
                        page,
                        'clarification',
                        None,
                        result.get('summary') or '',
                        offered_candidates=_candidate_digests(session),
                    )
                return result
            if isinstance(selected, TargetResolution.SelectedTarget):
                from_selection = True
                question = selected.question
                options = selected.options
                proposal = selected.proposal
                selected_obj = selected.obj
                page = selected.page
                v2_call = selected.terminal_call
                v2_req_map = session.active_task.requested_field_map if session.active_task is not None else ()
                if v2_mode and v2_call is not None:
                    session.attempting_task = ActiveTask(
                        status='executed',
                        base_call=_bind_call_target(v2_call, selected_obj),
                        bound_target=compact_entity(selected_obj),
                        origin_page=compact_entity(page),
                        origin_question=question[:2000],
                        requested_field_map=v2_req_map,
                    )
            else:
                dialogue = DIALOGUE.get(body.message.strip().casefold().rstrip('!?！？。.,，;；').strip())
                if dialogue:
                    reply = text(options.language, dialogue)[:self.config.chat_reply_chars]
                    result.update(status='answer', summary=reply)
                    if v2_mode:
                        _append_v2_turn(session, body.message, page, 'answer', 'direct_reply', reply)
                    return result
                if v2_mode:
                    outcome = await AgentLoop.run_turn(
                        gpcs,
                        model,
                        body.message,
                        page,
                        session,
                        language=options.language,
                        verify_access=verify_access or (lambda: None),
                    )
                    if isinstance(outcome, DirectReplyOutcome):
                        reply = text(options.language, outcome.reply_kind)[:self.config.chat_reply_chars]
                        result.update(status='answer', summary=reply)
                        _append_v2_turn(session, body.message, page, 'answer', 'direct_reply', reply)
                        return result
                    if isinstance(outcome, UnsupportedAction):
                        reply = text(options.language, outcome.reason_code)
                        result.update(status='unsupported', summary=reply)
                        _append_v2_turn(session, body.message, page, 'unsupported', None, reply)
                        return result
                    if isinstance(outcome, ClarifyAction):
                        _render_v2_clarification(result, session, outcome, body.message, page, options)
                        return result
                    if isinstance(outcome, OfferConflictChoice):
                        TargetResolution.clear_pending(session)
                        Continuation.clear_pending_page(session)
                        TargetResolution.offer_choice(
                            result,
                            session,
                            outcome.question,
                            'overview',
                            [outcome.page, outcome.previous],
                            page_or_previous=True,
                            plan=outcome.plan,
                            terminal_call=outcome.call,
                        )
                        summary = text(
                            options.language,
                            'target_page_or_previous',
                            page_id=outcome.page['id'],
                            previous_id=outcome.previous['id'],
                        )
                        result.update(status='clarification', summary=summary)
                        _commit_v2_turn(
                            result, session, user_message=body.message, page=outcome.page,
                            question=outcome.question, tool=outcome.call.kind,
                            v2_call=outcome.call, v2_req_map=(), obj=None,
                        )
                        return result
                    assert isinstance(outcome, ExecuteTerminal)
                    proposal = outcome.plan
                    question = outcome.question
                    requested_fields = outcome.requested_fields
                    page = outcome.page
                    selected_obj = outcome.bound_target
                    from_selection = outcome.from_selection
                    v2_call = outcome.call
                    v2_req_map = outcome.requested_field_map
                    session.attempting_task = ActiveTask(
                        status='executed',
                        base_call=v2_call,
                        bound_target=compact_entity(selected_obj),
                        origin_page=compact_entity(page),
                        origin_question=question[:2000],
                        requested_field_map=v2_req_map,
                    )
                    session.failed_request = session.failed_plan = None
                    TargetResolution.clear_pending(session)
                    Continuation.clear_pending_page(session)
                    session.clarification = None
                else:
                    prepared = await plan(
                        model,
                        body.message,
                        page,
                        session.current,
                        language=options.language,
                        pending=clarification,
                        last=session.last_query,
                        failed_request=session.failed_request,
                        failed_plan=session.failed_plan,
                        failed_draft=session.failed_draft,
                    )
                    if isinstance(prepared, PendingClarification):
                        _apply_pending_clarification(result, session, prepared, options)
                        return result
                    proposal, question = prepared.plan, prepared.question
                    if prepared.display_limited:
                        result['notices'].append(dict(code='display_limited', text=text(options.language, 'display_limited')))
                    page, selected_obj = prepared.page, prepared.bound_target
                    requested_fields = prepared.requested_fields
                    if not (isinstance(proposal.action, DialogueAction) and proposal.action.tool == 'conversation'):
                        session.attempting_plan = prepared
                        session.failed_request = session.failed_plan = None
                        TargetResolution.clear_pending(session)
                        Continuation.clear_pending_page(session)
                        session.clarification = None

        action = proposal.action
        columns = proposal.presentation.columns
        result['display'] = dict(
            format=proposal.presentation.format,
            columns=columns,
            sourcePlacement=proposal.presentation.sourcePlacement,
            unavailableColumns=[c for c in columns if c not in SUPPORTED_COLUMNS.get(action.tool, set(columns))],
            columnIssues=[],
        )
        if isinstance(action, DialogueAction):
            _handle_dialogue_action(result, session, proposal, action, question, page, options, self.config.chat_reply_chars)
            return result
        if isinstance(action, SearchAction):
            await Continuation.run_experiment_search(
                gpcs,
                result,
                session,
                proposal,
                options,
                body.requestId,
                requested_fields,
                max_state_bytes=self.config.continuation_state_bytes,
            )
            if v2_mode:
                _commit_v2_turn(
                    result, session, user_message=body.message, page=page, question=question,
                    tool='experiment_search', v2_call=v2_call, v2_req_map=v2_req_map, obj=None, is_paging=is_paging,
                )
            else:
                _remember_query(session, result, proposal, question, requested_fields)
            return result
        if isinstance(action, CatalogAction):
            await catalog_fields(gpcs, result, action)
            if v2_mode:
                _commit_v2_turn(
                    result, session, user_message=body.message, page=page, question=question,
                    tool='catalog_search', v2_call=v2_call, v2_req_map=v2_req_map, obj=None, is_paging=is_paging,
                )
            else:
                _remember_query(session, result, proposal, question)
            return result
        if isinstance(action, MethodAction):
            if action.searchIn == 'body':
                await method_body_search(
                    gpcs,
                    result,
                    action.term,
                    action.page,
                    expected_generation=pending.generation if body.pageCursor else None,
                )
                query_id = pending.query_id if body.pageCursor else body.requestId
                Continuation.save_method_search_page(session, result, proposal, options, query_id)
            else:
                title_state = pending.state if (body.pageCursor and pending is not None and isinstance(pending.state, MethodTitlePageState)) else None
                query_id = pending.query_id if (body.pageCursor and pending is not None) else body.requestId
                next_state = await method_search(
                    gpcs,
                    result,
                    action.term,
                    exact=action.match == 'exact',
                    all_results=action.resultRange == 'all',
                    state=title_state,
                    query_id=query_id,
                )
                Continuation.save_method_title_page(session, proposal, options, next_state)
            Continuation.enforce_continuation_limit(session, result, self.config.continuation_state_bytes)
            if v2_mode:
                _commit_v2_turn(
                    result, session, user_message=body.message, page=page, question=question,
                    tool='method_search', v2_call=v2_call, v2_req_map=v2_req_map, obj=None, is_paging=is_paging,
                )
            elif not body.pageCursor:
                _remember_query(session, result, proposal, question)
            return result

        target = action.target
        obj = selected_obj
        if target.mode == 'name' and not from_selection:
            intent = {
                'part_experiments': 'part_experiments',
                'experiment_method': 'experiment_method',
                'measurements': 'measurements',
                'record_measurements': 'record_measurements',
            }.get(action.tool, 'overview')
            if target.match == 'contains':
                intent = 'find'
            resolved = await TargetResolution.resolve_name(
                gpcs,
                result,
                session,
                question,
                intent,
                NameRef(type=target.type, name=target.value),
                match=target.match,
                candidate_limit=self.config.name_candidate_limit,
                proposal=proposal,
                terminal_call=v2_call,
            )
            obj = resolved.obj
            if not resolved.offered_choice and obj is None and action.tool == 'record_measurements' and not v2_mode:
                if (clarification and clarification.missing == 'target' and clarification.target == 'experiment'
                        and proposal.continuation == 'clarification'):
                    retained = retain_record_correction(clarification, proposal, question)
                    session.clarification = retained if retained.plan else replace(retained, plan=proposal)
                    result['status'] = 'clarification'
                elif result['status'] == 'clarification':
                    kept = proposal.model_copy(deep=True)
                    session.clarification = PendingClarification(question, 'target', 'experiment', page, kept)
            if obj is None:
                if v2_mode:
                    _commit_v2_turn(
                        result,
                        session,
                        user_message=body.message,
                        page=page,
                        question=question,
                        tool=action.tool,
                        v2_call=v2_call,
                        v2_req_map=v2_req_map,
                        obj=None,
                        record_name_failed=not resolved.offered_choice and action.tool == 'record_measurements',
                    )
                return result
        if action.chooseRelated:
            await TargetResolution.offer_related(
                gpcs, result, session, body.message, action.chooseRelated, obj, proposal=proposal, terminal_call=v2_call,
            )
            if v2_mode:
                _commit_v2_turn(
                    result, session, user_message=body.message, page=page, question=question,
                    tool=action.tool, v2_call=v2_call, v2_req_map=v2_req_map, obj=obj,
                )
            return result
        target_verified = True
        try:
            if action.tool == 'part_experiments':
                part = await gpcs.detail('part', obj['id'], target_detail=True, expected_name=obj.get('name'))
                previous = pending.state if body.pageCursor else None
                query_id = previous.query_id if previous else body.requestId
                try:
                    if isinstance(previous, AssociationState):
                        raise Failure(501, 'summary_unsupported', 'Continue the previously selected legacy stream.')
                    state = await summary_page(
                        gpcs,
                        result,
                        part,
                        query_id=query_id,
                        relationship_kinds=action.relationshipKinds,
                        state=previous,
                    )
                except Failure as exc:
                    if exc.code == 'source_changed':
                        Continuation.clear_pending_page(session)
                    if exc.code != 'summary_unsupported' or (previous is not None and not isinstance(previous, AssociationState)):
                        raise
                    if action.relationshipKinds == ['context-records']:
                        Continuation.clear_pending_page(session)
                        result.update(status='clarification', summary=text(options.language, 'legacy_context_association'))
                        if v2_mode:
                            _commit_v2_turn(
                                result, session, user_message=body.message, page=page, question=question,
                                tool=action.tool, v2_call=v2_call, v2_req_map=v2_req_map, obj=obj, is_paging=is_paging,
                            )
                        return result
                    state = await association_page(
                        gpcs,
                        result,
                        part,
                        query_id=query_id,
                        relationship_kinds=action.relationshipKinds,
                        all_results=action.resultRange == 'all',
                        state=previous,
                    )
                Continuation.save_part_experiments_page(session, proposal, options, obj['id'], state)
                result['appliedQuery'] = dict(
                    hosts=[],
                    conditions=[],
                    combination='and',
                    sameRecord=True,
                    resultKind='experiments',
                    relationshipKinds=action.relationshipKinds,
                )
                kinds = {kind for row in result['partExperiments']['experiments'] for kind in row['relationshipKinds']}
                if options.style != 'ids_names':
                    result['summary'] = '\n'.join(
                        '- ' + text(options.language, key)
                        for kind, key in [('direct-records', 'direct_association'), ('context-records', 'context_association')]
                        if kind in kinds
                    ) or None
                session.related = [
                    {'type': 'experiment', 'id': item['experimentId'], 'name': item['name']}
                    for item in result['experimentDetails']
                ]
            elif action.tool == 'record_measurements':
                operand_text = question if body.message in question else (question + '\n' + body.message)
                operands = record_operand_texts(operand_text, action.recordId)
                await record_measurements(gpcs, result, obj, action.recordId, operand_texts=operands)
            elif action.tool == 'experiment_method':
                await experiment_method(
                    gpcs,
                    result,
                    obj.get('experimentId', obj['id']),
                    expected_name=obj.get('name') if obj['type'] == 'experiment' else None,
                    steps=action.content == 'steps',
                )
            elif action.tool == 'object_details' and action.fields:
                operand_text = question if body.message in question else (question + '\n' + body.message)
                operands = record_operand_texts(operand_text, action.recordId) if action.recordId else ()
                await visible_fields(
                    gpcs,
                    result,
                    obj,
                    '',
                    action.fields,
                    segment=action.segment,
                    expected_signature=pending.generation if body.pageCursor else None,
                    record_id=action.recordId,
                    operand_texts=operands,
                )
                query_id = pending.query_id if body.pageCursor else body.requestId
                Continuation.save_fields_page(session, result, proposal, options, obj, query_id)
            else:
                target_verified = await self._retrieve(
                    gpcs,
                    model,
                    result,
                    session,
                    page,
                    obj,
                    question,
                    'measurements' if action.tool == 'measurements' else 'overview',
                    relationship_kinds=action.relationshipKinds,
                )
        except Failure as exc:
            if exc.code != 'object_not_found':
                raise
            TargetResolution.clear_pending(session)
            result.update(
                status='clarification' if from_selection else 'empty',
                summary=(
                    text(options.language, 'match_changed')
                    if from_selection
                    else text(options.language, 'object_empty', kind=entity_label(options.language, obj['type']), identity=obj['id'])
                ),
            )
            if v2_mode:
                _commit_v2_turn(
                    result, session, user_message=body.message, page=page, question=question,
                    tool=action.tool, v2_call=v2_call, v2_req_map=v2_req_map, obj=None, is_paging=is_paging,
                )
            return result
        TargetResolution.clear_pending(session)
        if target_verified:
            session.current, session.page = obj, page
        Continuation.enforce_continuation_limit(session, result, self.config.continuation_state_bytes)
        if v2_mode:
            _ensure_v2_measurement_anchor(result, action.tool)
            _commit_v2_turn(
                result, session, user_message=body.message, page=page, question=question,
                tool=action.tool, v2_call=v2_call, v2_req_map=v2_req_map,
                obj=obj if target_verified else None, is_paging=is_paging,
            )
        elif not body.pageCursor:
            _remember_query(session, result, proposal, question, obj=obj)
        return result

    async def _retrieve(
        self,
        gpcs,
        model,
        result,
        session,
        page,
        obj,
        question,
        intent: DataIntent,
        *,
        candidate=False,
        relationship_kinds: Sequence[str] = ('direct-records', 'context-records'),
    ) -> bool:
        kind = obj['type']
        if intent == 'find' or (intent == 'part_experiments' and kind != 'part') or (intent == 'experiment_method' and kind not in ('experiment', 'sample')):
            result.update(status='clarification', summary=text(result['answerLanguage'], 'query_target'))
            return False
        try:
            related = await self._retrieve_evidence(
                gpcs, model, result, obj, question, intent, relationship_kinds=relationship_kinds,
            )
        except Failure as exc:
            if exc.code != 'object_not_found':
                raise
            TargetResolution.clear_pending(session)
            if candidate or 'name' in obj:
                result.update(status='clarification', summary=text(result['answerLanguage'], 'match_changed'))
            else:
                result.update(
                    status='empty',
                    summary=text(result['answerLanguage'], 'object_empty', kind=entity_label(result['answerLanguage'], kind), identity=obj['id']),
                )
            return False

        current: SessionObject = {'type': kind, 'id': obj['id']}
        if kind == 'sample':
            current.update(experimentId=obj['experimentId'], sampleId=obj['sampleId'])
        session.current, session.page = current, page
        TargetResolution.clear_pending(session)
        session.related = related
        return True

    async def _retrieve_evidence(
        self,
        gpcs,
        model,
        result,
        obj: SessionObject,
        question: str,
        intent: DataIntent,
        *,
        relationship_kinds: Sequence[str] = ('direct-records', 'context-records'),
    ) -> list[SessionObject]:
        kind = obj['type']
        if intent == 'experiment_method':
            await experiment_method(
                gpcs,
                result,
                obj.get('experimentId', obj['id']),
                expected_name=obj.get('name') if kind == 'experiment' else None,
                steps=reply_options(question).methodContent == 'steps',
            )
            return []
        if kind == 'context':
            context = await gpcs.context(obj['id'], expected_name=obj.get('name'))
            result['sources'].append(dict(
                sourceId=f'context:{context.ID}', entityType='context', entityId=str(context.ID), label=context.name,
            ))
            result.update(
                status='answer',
                summary=text(
                    result['answerLanguage'],
                    'context_overview',
                    identity=context.ID,
                    name=literal(context.name),
                    host=literal(context.host),
                ),
            )
            return []
        if kind == 'method':
            await method_detail(gpcs, result, obj['id'], expected_name=obj.get('name'))
            return []
        if kind == 'part' and intent == 'overview':
            part = await gpcs.part_overview(obj['id'], expected_name=obj.get('name'))
            part_overview(result, part, self.config.overview_note_chars)
            return []
        if ((kind == 'experiment' and intent in ('overview', 'experiment_conditions'))
                or (kind == 'sample' and intent == 'experiment_conditions' and OVERALL.search(question))):
            fields, count = await gpcs.experiment_metadata(
                obj.get('experimentId', obj['id']),
                expected_name=obj.get('name') if kind == 'experiment' else None,
                sample_id=obj.get('sampleId'),
            )
            experiment_metadata(
                result,
                fields,
                count,
                conditions=intent == 'experiment_conditions',
                text_limit=self.config.evidence_chars,
            )
            return []

        data = await TargetResolution.checked_detail(gpcs, obj)
        associations_only = kind == 'part' and intent != 'measurements'
        if kind == 'part':
            await part_experiments(gpcs, result, data, relationship_kinds)
            result['appliedQuery'] = dict(
                hosts=[],
                conditions=[],
                combination='and',
                sameRecord=True,
                resultKind='records',
                relationshipKinds=list(relationship_kinds),
            )
            verified_ids = {row['experimentId'] for row in result['partExperiments']['experiments']}
            related = [
                {'type': 'experiment', 'id': item['experimentId'], 'name': item['name']}
                for item in result['experimentDetails']
                if item['experimentId'] in verified_ids
            ]
        else:
            experiment(result, data)
            if kind == 'sample':
                result['facts'] = [fact for fact in result['facts'] if fact['sampleId'] == obj['sampleId']]
            samples = dict.fromkeys(fact['sampleId'] for fact in result['facts'] if fact['sampleId'])
            related = [
                {'type': 'sample', 'id': sample, 'name': sample, 'experimentId': str(data['ID']), 'sampleId': sample}
                for sample in samples
            ]
        if associations_only:
            kinds = {kind for row in result['partExperiments']['experiments'] for kind in row['relationshipKinds']}
            notes = [
                text(result['answerLanguage'], key)
                for kind, key in [('direct-records', 'direct_association'), ('context-records', 'context_association')]
                if kind in kinds
            ]
            result['summary'] = '\n'.join('- ' + note for note in notes) if result['responseStyle'] != 'ids_names' and notes else None
            if result['status'] not in ('empty', 'partial'):
                result['status'] = 'answer'
        elif result['status'] != 'empty':
            result['summary'] = await summarize(model, question, result)
            if result['summary'] and result['status'] != 'partial':
                result['status'] = 'answer'
            elif not result['summary']:
                notice(result, 'model_unavailable', text(result['answerLanguage'], 'model_unavailable'))
        if not associations_only:
            result.update(presentation='measurements', partExperiments=None)
        return related
