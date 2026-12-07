"""
Bounded v2 query orchestration loop with multi-turn self-correction and live candidate verification.

Zero dependency on legacy regex modules; respects max_agent_steps (default 3)
without mutating model.call_limit so optional measurements summaries retain headroom.
"""

from collections.abc import Callable
import json
import re
from time import perf_counter

from assistant.application.conversation.Conversation import PendingChoice, QueryState
from assistant.application.qa import ActionGuard, PromptBuilder, TaskMerger
from assistant.application.qa.ActionGuard import (
    ClarifyAction,
    FeedbackRetry,
    GuardOutcome,
    converge_issues,
)
from assistant.application.query.AgentProtocol import (
    AgentEnvelope,
    AskClarificationAction,
    DirectReplyAction,
    FillPendingSlotAction,
    ReportUnsupportedAction,
    ReviseActiveQueryAction,
    SelectCandidateAction,
    TerminalCall,
)
from assistant.application.query.QueryPlan import SessionObject
from assistant.contracts.Failure import Failure
from assistant.infrastructure.GPCSClient import GPCS
from assistant.infrastructure.ModelClient import Model

_CONDITIONS_LIMIT_ERROR = re.compile(r'conditions:.*at most \d+ items', re.I)


async def _verify_selected_candidate(
    gpcs: GPCS,
    choice: PendingChoice,
    candidate_id: str,
    verify_access: Callable[[], None],
) -> SessionObject:
    """Re-verify a candidate selected in natural language against live GPCS before execution."""
    verify_access()
    obj = choice.candidates[candidate_id]
    kind = obj['type']
    if choice.method_directory and kind == 'method':
        rows = await gpcs.catalog_page('method', 1, 'ID=' + obj['id'], page_size=1)
        expected_name = obj.get('name')
        if (len(rows) != 1 or str(rows[0].ID) != obj['id']
                or (expected_name is not None and rows[0].name.strip().casefold() != expected_name.strip().casefold())):
            raise Failure(409, 'candidate_changed', 'Selected method candidate changed before planning.')
        verify_access()
        return SessionObject(type='method', id=obj['id'], name=obj.get('name', obj['id']))
    if kind == 'sample':
        try:
            await gpcs.detail('experiment', obj['experimentId'], target_detail=True, sample_id=obj.get('sampleId'))
        except Failure as exc:
            if exc.code != 'object_not_found':
                raise
            raise Failure(409, 'candidate_changed', 'Selected sample candidate changed before planning.') from None
        verify_access()
        return SessionObject(
            type='sample',
            id=obj['id'],
            name=obj.get('name', obj['id']),
            experimentId=obj['experimentId'],
            sampleId=obj['sampleId'],
        )
    try:
        await gpcs.detail(kind, obj['id'], target_detail=True, expected_name=obj.get('name'))
    except Failure as exc:
        if exc.code != 'object_not_found':
            raise
        raise Failure(409, 'candidate_changed', 'Selected candidate changed before planning.') from None
    verify_access()
    return SessionObject(type=kind, id=obj['id'], name=obj.get('name', obj['id']))


def _action_fingerprint(envelope: AgentEnvelope) -> str:
    return envelope.model_dump_json(exclude_none=True)


async def run_turn(
    gpcs: GPCS,
    model: Model,
    message: str,
    page: SessionObject | None,
    session: QueryState,
    *,
    language: str,
    verify_access: Callable[[], None],
) -> GuardOutcome:
    """Run the bounded AgentLoop for one natural-language v2 turn."""
    context_payload = PromptBuilder.build_context_payload(message, page, session, language)
    messages: list[dict[str, str]] = [
        {'role': 'user', 'content': json.dumps(context_payload, ensure_ascii=False)},
    ]

    step_limit = model.config.max_agent_steps
    planning_cap = min(step_limit, model.call_limit)
    max_tokens = model.config.local_model_plan_tokens if model.config.model_provider == 'local' else None

    seen_actions: set[str] = set()
    last_error_sig: tuple[str, tuple[str, ...]] | None = None
    last_guard_issues: dict[str, str] | None = None
    last_call: TerminalCall | None = None
    last_suggested: TerminalCall | None = None
    prior_soft_codes: frozenset[str] = frozenset()

    for step in range(step_limit):
        if model.calls >= planning_cap:
            break
        remaining = (
            model.deadline
            - perf_counter()
            - model.config.gpcs_timeout
            - model.config.response_reserve_seconds
        )
        if remaining <= 0:
            raise Failure(504, 'query_timeout', 'Query planning deadline expired.')

        verify_access()
        envelope = await model.structured_messages(
            PromptBuilder.SYSTEM_INSTRUCTION,
            messages,
            AgentEnvelope,
            max_output_tokens=max_tokens,
            timeout_seconds=remaining,
        )
        verify_access()

        if envelope is None:
            if model.last_failure != 'ValidationError':
                if model.last_failure in ('deadline', 'TimeoutError'):
                    raise Failure(504, 'query_timeout', 'Model planning request timed out.')
                raise Failure(503, 'model_unavailable', 'Model planning request failed.')
            if any(_CONDITIONS_LIMIT_ERROR.search(err) for err in model.validation_errors):
                return ClarifyAction('condition', 'conditions_limit', message)
            error_sig = ('schema', tuple(model.validation_errors))
            if error_sig == last_error_sig:
                break
            last_error_sig = error_sig
            if model.last_raw_text:
                messages.append({'role': 'assistant', 'content': model.last_raw_text})
            messages.append({
                'role': 'user',
                'content': json.dumps(
                    {
                        'schemaErrors': model.validation_errors,
                        'instruction': 'Return a valid AgentEnvelope JSON object fixing all schema errors.',
                    },
                    ensure_ascii=False,
                ),
            })
            continue

        fingerprint = _action_fingerprint(envelope)
        if fingerprint in seen_actions and last_guard_issues:
            return converge_issues(last_guard_issues, message, last_call=last_call, suggested_call=last_suggested)
        seen_actions.add(fingerprint)

        action = envelope.action
        outcome: GuardOutcome
        if isinstance(action, (AskClarificationAction, ReportUnsupportedAction, DirectReplyAction)):
            outcome = ActionGuard.check_dialogue(action, message, page, session)
        elif isinstance(action, SelectCandidateAction):
            if session.pending is None or action.candidateId not in session.pending.candidates:
                outcome = FeedbackRetry({
                    'candidateId': 'Invalid candidateId. Choose an exact candidateId from currentCandidates or start a new terminal query.',
                })
            else:
                verified_obj = await _verify_selected_candidate(gpcs, session.pending, action.candidateId, verify_access)
                merged = TaskMerger.merge_select_candidate(action, session.pending, verified_obj, session.active_task, message)
                if isinstance(merged, TaskMerger.MergeError):
                    outcome = FeedbackRetry(merged.issues)
                elif isinstance(merged, TaskMerger.MergeClarify):
                    outcome = ClarifyAction(
                        merged.missing_slot,
                        merged.reason_code,
                        merged.origin_question,
                        missing_target=merged.missing_target,
                        draft_call=merged.draft_call,
                        requested_field_map=merged.requested_field_map,
                    )
                else:
                    last_call = merged.call
                    outcome = ActionGuard.check_terminal(
                        merged.call,
                        message,
                        page,
                        session,
                        origin_question=merged.origin_question,
                        origin_page=merged.origin_page,
                        requested_field_map=merged.requested_field_map,
                        bound_target=merged.bound_target,
                        inherited_target=True,
                        inherited_record_id=merged.inherited_record_id,
                        from_selection=True,
                        from_incremental=True,
                        step=step,
                        prior_soft_codes=prior_soft_codes,
                    )
        elif isinstance(action, FillPendingSlotAction):
            merged = TaskMerger.merge_fill_pending_slot(action, session.active_task, message)
            if isinstance(merged, TaskMerger.MergeError):
                outcome = FeedbackRetry(merged.issues)
            elif isinstance(merged, TaskMerger.MergeClarify):
                outcome = ClarifyAction(
                    merged.missing_slot,
                    merged.reason_code,
                    merged.origin_question,
                    missing_target=merged.missing_target,
                    draft_call=merged.draft_call,
                    requested_field_map=merged.requested_field_map,
                )
            else:
                last_call = merged.call
                outcome = ActionGuard.check_terminal(
                    merged.call,
                    message,
                    page,
                    session,
                    origin_question=merged.origin_question,
                    origin_page=merged.origin_page,
                    requested_field_map=merged.requested_field_map,
                    bound_target=merged.bound_target,
                    inherited_target=merged.inherited_target,
                    inherited_record_id=merged.inherited_record_id,
                    from_incremental=True,
                    base_conditions=merged.base_conditions,
                    base_hosts=merged.base_hosts,
                    step=step,
                    prior_soft_codes=prior_soft_codes,
                )
        elif isinstance(action, ReviseActiveQueryAction):
            merged = TaskMerger.merge_revise_active_query(action, session.active_task, session.last_executed_task, message)
            if isinstance(merged, TaskMerger.MergeError):
                outcome = FeedbackRetry(merged.issues)
            elif isinstance(merged, TaskMerger.MergeClarify):
                outcome = ClarifyAction(
                    merged.missing_slot,
                    merged.reason_code,
                    merged.origin_question,
                    missing_target=merged.missing_target,
                    draft_call=merged.draft_call,
                    requested_field_map=merged.requested_field_map,
                )
            else:
                last_call = merged.call
                outcome = ActionGuard.check_terminal(
                    merged.call,
                    message,
                    page,
                    session,
                    origin_question=merged.origin_question,
                    origin_page=merged.origin_page,
                    requested_field_map=merged.requested_field_map,
                    bound_target=merged.bound_target,
                    inherited_target=merged.inherited_target,
                    inherited_record_id=merged.inherited_record_id,
                    from_incremental=True,
                    base_conditions=merged.base_conditions,
                    base_hosts=merged.base_hosts,
                    step=step,
                    prior_soft_codes=prior_soft_codes,
                )
        else:
            last_call = action
            outcome = ActionGuard.check_terminal(
                action,
                message,
                page,
                session,
                step=step,
                prior_soft_codes=prior_soft_codes,
            )

        if not isinstance(outcome, FeedbackRetry):
            return outcome

        last_guard_issues = outcome.issues
        if outcome.suggested_call is not None:
            last_suggested = outcome.suggested_call
        error_sig = ('guard', tuple(sorted(outcome.issues)))
        if error_sig == last_error_sig:
            return converge_issues(outcome.issues, message, last_call=last_call, suggested_call=last_suggested)
        last_error_sig = error_sig
        prior_soft_codes = outcome.soft_codes
        messages.append({'role': 'assistant', 'content': fingerprint})
        messages.append({
            'role': 'user',
            'content': json.dumps(
                {
                    'validationFeedback': outcome.issues,
                    'instruction': 'Return a corrected AgentEnvelope JSON object resolving every issue.',
                },
                ensure_ascii=False,
            ),
        })

    if last_guard_issues:
        return converge_issues(last_guard_issues, message, last_call=last_call, suggested_call=last_suggested)
    raise Failure(503, 'model_unavailable', 'Model planning could not produce a valid action.')
