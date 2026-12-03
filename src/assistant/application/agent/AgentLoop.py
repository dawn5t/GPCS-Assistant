"""Plan migrated read-only queries in v2 or hand unmigrated proposals to existing validation."""
from collections.abc import Callable
from dataclasses import dataclass
import json
import re
from time import perf_counter
from typing import Literal

from assistant.application.agent import ActionGuard, RecordGuard, SearchGuard
from assistant.application.agent.ActionGuard import (
    ClarifyTask, DialogueReply, ExecutePlan, GuardOutcome, HandoffLegacy, RetryFeedback, SwitchToNew,
)
from assistant.application.agent.AssociationIntent import association_intent
from assistant.application.agent.QueryIntent import numbered_mentions
from assistant.application.agent.RecordGuard import PendingRecordState
from assistant.application.agent.RecordProjection import record_projection
from assistant.application.agent.SearchGuard import PendingSearchState
from assistant.application.conversation.Conversation import PendingChoice, PendingClarification, QueryState
from assistant.application.query.QueryPlan import (
    DialogueAction, ObjectAction, PlannedQuery, PlanUnverified, QueryPlan, SearchAction, SessionObject, Target, V2Proposal,
)
from assistant.contracts.Failure import Failure
from assistant.infrastructure.GPCSClient import GPCS


INSTRUCTION = """
Choose one read-only operation.
For part_experiments (one row per experiment) and measurements of a part (one row per measurement),
specify the complete literal target (with match="exact" for named lookups) or a grounded page reference. To narrow relationships, put the
relevant original words in scopeQuote. Displaying a relationship label does not narrow the set. With
unrestricted links include direct-records AND context-records.
For record_measurements (one saved measurement record of an experiment), bind target (type=experiment)
and the complete literal recordId (including separators like _, -, |). Ignore IDs inside format examples
or wrong/excluded IDs. When the owning experiment is not yet specified, keep record_measurements with
target={mode:"reference",reference:"demonstrative",type:"experiment"} and the literal recordId. When
pendingTask awaits the owning experiment, bind the supplied experiment ID or full literal title (which
may include dates, hyphens or spaces) and preserve the saved recordId unless the user explicitly corrects
it; if the user corrects recordId in the same turn, update recordId too. When revising an executed
record_measurements (including after an empty result), keep the previous experiment unless the user
explicitly switches experiments, and update recordId or columns as requested. If the user expresses
uncertainty, asks a confirming question, excludes an experiment, or names a sample instead of an
experiment, do not guess an experiment ID; keep demonstrative target or ask for clarification.
For experiment_search (discover experiments matching hosts and 1-3 conditions on the same record),
keep resultKind="experiments" and sameRecord=true. Include EVERY stated host and EVERY condition or
chained range bound (for example, BackgroundMedian >= 40 AND BackgroundMedian <= 45 are two conditions
on BackgroundMedian). Copy custom field names and exact literal string values verbatim (including spaces,
slashes, percents and parentheses). Multiple hosts use hosts=[A, B] with combination="and". For two
alternative text values of one field use combination="or" with both values; do not silently turn OR into
AND. Include units on numeric Temperature/Time conditions when given, and set includeMethods=true only
when registered methods are requested. When revising an active experiment_search (changing a bound,
replacing a value, adding or removing one bound/filter), prefer returning the COMPLETE updated hosts and
conditions list (omitting any condition removed by the user and keeping all unchanged ones).
Use resultRange=all when the user requests the whole set. Retain columns in order and use
sourcePlacement=afterTable when requested. In these migrated operations requirements and character
offsets are optional. Do not invent missing constraints. When fixing validationFeedback in the same turn,
return the COMPLETE proposal again changing only the disputed field(s) and keeping the same continuation
and basis as previousPlan (never set continuation="revision" or basis="failed" to describe a retry).
If given currentCandidates, use candidateId only when the user selects that entry; preserve the
original operation and output. A different explicit task starts a new query with continuation="new".
For other tools follow the compatibility contract below, including its requirements.
"""

MAX_CONTEXT_CHARS = 2048
_TOP_LEVEL_UNLOCK = frozenset(('continuation', 'basis', 'presentation'))
_CONDITIONS_LIMIT_ERROR = re.compile(r'action\.(?:experiment_search\.)?conditions:.*at most \d+ items', re.I)


@dataclass
class ProposalContext:
    recent_turns: list[dict[str, str]]
    candidates: dict[str, SessionObject]
    choice: PendingChoice | None
    verify_access: Callable[[], None]
    needs_choice: bool = False
    pending_task: dict | None = None
    active_task: dict | None = None
    failed_task: dict | None = None
    clear_pending: bool = False


_PICK = re.compile(
    r'^(?:\s*(?:请|我想|我|那就|就|这次|please\s+|I\s+))?\s*'
    r'(?:选(?:择)?|用候选|choose|pick|select|take\s+(?:the|option)|use\s+(?:the|option))',
    re.I,
)
_NEW_TASK = re.compile(r'改查|换题|另查|先不查|换个问题|instead\s+(?:check|look)|new\s+(?:task|question)|switch\s+to', re.I)


def is_part_action(action) -> bool:
    return (isinstance(action, ObjectAction) and action.target.type == 'part'
            and action.tool in ('part_experiments', 'measurements'))


def is_record_action(action) -> bool:
    return isinstance(action, ObjectAction) and action.tool == 'record_measurements'


def is_search_action(action) -> bool:
    return isinstance(action, SearchAction)


def is_migrated_action(action) -> bool:
    return is_part_action(action) or is_record_action(action) or is_search_action(action)


def is_migrated_clarification(clarification: PendingClarification) -> bool:
    if (clarification.missing in ('target', 'record')
            and clarification.plan is not None and is_record_action(clarification.plan.action)):
        return True
    if clarification.missing == 'unit':
        return clarification.plan is None or is_search_action(clarification.plan.action)
    if clarification.missing == 'condition':
        if clarification.plan is not None and is_search_action(clarification.plan.action):
            return True
        if clarification.revision_base is not None and is_search_action(clarification.revision_base.plan.action):
            return True
    return False


def explicit_part_request(message: str) -> bool:
    return any(ref.type == 'part' for ref, _ in numbered_mentions(message, literal_operands=True))


def _choosing(message: str, target_type: Literal['part', 'experiment'] = 'part') -> bool:
    return bool(
        _PICK.search(message) and not _NEW_TASK.search(message)
        and all(ref.type == target_type for ref, _ in numbered_mentions(message, literal_operands=True))
    )


def _indicated_candidates(choices: dict[str, SessionObject], message: str) -> list[str]:
    # An excluded object may be the only number the user mentions.
    if re.search(r'别选|不要|排除|略过|跳过|并非|不是|以外|除外|之外|'
                 r'\b(?:not|except|exclud\w*|skip|ignore|other than|other (?:one|candidate))\b', message, re.I):
        return []
    numbered = [key for key, obj in choices.items()
                if re.search(r'(?<![\w.-])' + re.escape(obj['id']) + r'(?![\w-]|\.\w)', message, re.ASCII)]
    if numbered:
        return numbered
    return [key for key, obj in choices.items() if obj.get('name')
            and re.search(r'(?<![A-Za-z0-9_])' + re.escape(obj['name']) + r'(?![A-Za-z0-9_])', message, re.I)]


def _compact_page(obj: SessionObject | None) -> dict[str, str] | None:
    if not obj:
        return None
    return {'type': obj['type'], 'id': obj['id']}


def _project_pending_task(pending: PendingClarification | None) -> dict | None:
    if pending is None or not is_migrated_clarification(pending):
        return None
    data: dict = {
        'question': pending.question,
        'missingSlot': pending.missing,
    }
    if pending.target:
        data['target'] = pending.target
    if pending.page:
        data['pageObject'] = _compact_page(pending.page)
    if pending.condition_field:
        data['conditionField'] = pending.condition_field
    if pending.condition_options:
        data['conditionOptions'] = list(pending.condition_options)
    if pending.plan is not None:
        data['verified'] = pending.plan.model_dump(include={'action', 'presentation'})
    if pending.revision_base is not None:
        data['revisionBase'] = pending.revision_base.plan.model_dump(include={'action', 'presentation'})
    return data


def _project_active_task(last: PlannedQuery | None) -> dict | None:
    if last is None or not is_migrated_action(last.plan.action):
        return None
    return last.plan.model_dump(include={'action', 'presentation'})


def _project_failed_task(state: QueryState) -> dict | None:
    if (state.failed_request is None or state.failed_plan is None
            or not is_migrated_action(state.failed_plan.plan.action)):
        return None
    data: dict = {
        'message': state.failed_request.message,
        'plan': state.failed_plan.plan.model_dump(include={'action', 'presentation'}),
    }
    if state.failed_request.pageObject is not None:
        data['pageObject'] = state.failed_request.pageObject.model_dump()
    return data


def _apply_context_budget(request: dict, limit: int = MAX_CONTEXT_CHARS) -> None:
    """Keep projected task context under the Unicode budget by dropping oldest whole turns."""
    keys = ('recentTurns', 'pendingTask', 'activeTask', 'failedTask', 'currentCandidates')

    def current_size() -> int:
        projected = {k: request[k] for k in keys if k in request}
        return len(json.dumps(projected, ensure_ascii=False, separators=(',', ':')))

    while current_size() > limit and request.get('recentTurns'):
        del request['recentTurns'][0]
        if not request['recentTurns']:
            request.pop('recentTurns', None)
            request.pop('previousObject', None)
    if current_size() > limit and 'activeTask' in request and ('pendingTask' in request or 'failedTask' in request):
        request.pop('activeTask', None)
    # Guarantee <= limit even when accumulated pending/failed question prose is long,
    # without ever touching verified IDs, recordIds, hosts, or condition values.
    for task_key, text_key in (('pendingTask', 'question'), ('failedTask', 'message')):
        if current_size() <= limit:
            break
        task = request.get(task_key)
        if isinstance(task, dict) and isinstance(task.get(text_key), str):
            prose = task[text_key]
            updated = dict(task)
            while current_size() > limit and prose:
                excess = current_size() - limit
                keep = max(0, len(prose) - excess - 4)
                prose = prose[-keep:] if keep > 0 else ''
                updated[text_key] = prose
                request[task_key] = updated


async def project_context(gpcs: GPCS, state: QueryState, message: str, verify_access: Callable[[], None]) -> ProposalContext:
    turns = []
    candidates = {}
    choice = state.pending
    verify_access()
    choice_action = choice.plan.action if choice and choice.plan and isinstance(choice.plan.action, ObjectAction) else None
    choice_kind: Literal['part', 'experiment'] | None = (
        'part'
        if choice_action and is_part_action(choice_action) and choice_action.target.mode == 'name'
        else 'experiment'
        if choice_action and is_record_action(choice_action) and choice_action.target.mode == 'name'
        else None
    )
    if choice and choice_kind and _choosing(message, choice_kind):
        # Duplicate-name choices require current detail-grade identity evidence. Only the item
        # explicitly selected in this request may be checked before planning.
        keys = _indicated_candidates(choice.candidates, message)
        if len(keys) != 1 or gpcs.calls + 1 >= gpcs.http_limit:
            return ProposalContext([], {}, choice, verify_access, needs_choice=True)
        key = keys[0]
        obj = choice.candidates[key]
        try:
            await gpcs.detail(choice_kind, obj['id'], target_detail=True, expected_name=obj.get('name'))
        except Failure as exc:
            if exc.code != 'object_not_found':
                raise
            raise Failure(409, 'candidate_changed', 'Selected candidate changed before planning.') from None
        candidates[key] = SessionObject(type=choice_kind, id=obj['id'], name=obj.get('name', obj['id']))

    last_action = state.last_query.plan.action if state.last_query else None
    part_active = last_action is None or is_part_action(last_action)
    if (state.clarification is None and part_active
            and state.association_turns and state.current and state.current['type'] == 'part'
            and not _NEW_TASK.search(message) and not numbered_mentions(message, literal_operands=True)
            and ActionGuard.references_context(message) and gpcs.calls + 1 < gpcs.http_limit):
        identity = state.current['id']
        rows = await gpcs.catalog_page('part', 1, 'ID=' + identity, page_size=1)
        if len(rows) == 1 and str(rows[0].ID) == identity:
            turns = [dict(tool=item.tool, partId=identity)
                     for item in state.association_turns if item.part_id == identity]

    pending_task = _project_pending_task(state.clarification)
    active_task = _project_active_task(state.last_query)
    failed_task = _project_failed_task(state)
    verify_access()
    return ProposalContext(
        turns, candidates, choice, verify_access,
        pending_task=pending_task, active_task=active_task, failed_task=failed_task,
    )


def _selection(proposal: V2Proposal, context: ProposalContext, message: str) -> PlannedQuery:
    candidate = context.candidates.get(proposal.candidateId)
    choice = context.choice
    if not candidate or not choice or not choice.plan or not isinstance(choice.plan.action, ObjectAction):
        raise PlanUnverified()
    saved_kind = choice.plan.action.target.type
    if saved_kind not in ('part', 'experiment') or not _choosing(message, saved_kind):
        raise PlanUnverified()
    # Bind the choice to an identifying value supplied by the user this turn.
    mentioned = _indicated_candidates(context.candidates, message)
    if mentioned != [proposal.candidateId]:
        raise PlanUnverified()
    saved = choice.plan.model_copy(deep=True)
    obj = choice.candidates[proposal.candidateId]
    saved.action.target = Target(mode='id', type=obj['type'], id=obj['id'])
    proposed = proposal.action

    if is_record_action(choice.plan.action):
        if (not RecordGuard.record_read(proposal) or proposed.target.type != 'experiment'
                or (proposed.target.mode == 'id' and proposed.target.id != obj['id'])
                or (proposed.recordId is not None and proposed.recordId != saved.action.recordId)):
            raise PlanUnverified()
        if re.search(r'列|表格|表后|来源|\b(?:columns?|table|sources?|values?|units?)\b', message, re.I):
            record_projection(saved, message, previous=saved.presentation)
        return PlannedQuery(saved, choice.question, bound_target=obj)

    if not ActionGuard.part_read(proposal):
        raise PlanUnverified()
    if (proposed.tool != saved.action.tool or proposed.target.type != 'part'
            or proposed.target.mode == 'id' and proposed.target.id != obj['id']):
        raise PlanUnverified()
    intent = association_intent(message, assumed_part=True)
    if intent and intent.explicit_scope:
        saved.action.relationshipKinds = list(proposed.relationshipKinds)
    elif set(proposed.relationshipKinds) != set(saved.action.relationshipKinds):
        raise PlanUnverified()
    # Display-only edits need current wording; unrequested defaults inherit the saved output.
    if re.search(r'列|表格|表后|来源|\b(?:columns?|table|sources?|IDs?|names?)\b', message, re.I):
        if not proposal.presentation.columns:
            raise PlanUnverified()
        saved.presentation = proposal.presentation
    if proposed.resultRange == 'all' and ActionGuard.requests_complete(message):
        saved.action.resultRange = 'all'
    checked = proposal.model_copy(update={'action': saved.action, 'presentation': saved.presentation})
    if ActionGuard.check(checked, message, None, None, selected=True):
        raise PlanUnverified()
    return PlannedQuery(saved, choice.question, bound_target=obj)


def _fixed_fields(plan: QueryPlan, allowed: set[str]) -> dict:
    # A terminal correction may alter only the disputed business fields.
    values = plan.model_dump(exclude={'requirements', 'unresolvedRequirements'})
    if 'tool' in allowed:
        values.pop('action', None)
    else:
        for field in allowed:
            if field not in _TOP_LEVEL_UNLOCK:
                values['action'].pop(field, None)
    for field in allowed & _TOP_LEVEL_UNLOCK:
        values.pop(field, None)
    return values


def _evaluate_part(proposal: V2Proposal, plan: QueryPlan, message: str,
                   current: SessionObject | None, previous: SessionObject | None,
                   context: ProposalContext) -> GuardOutcome:
    issues = ActionGuard.check(proposal, message, current, previous)
    if (plan.action.target.mode == 'reference' and plan.action.target.reference == 'previous'
            and not context.recent_turns):
        issues['target'] = 'The previous part is unavailable. Ask for its identity.'
    if not issues:
        return ExecutePlan(plan, message)
    if 'capacity' in issues:
        reason = 'association_context_measurements' if issues['capacity'].startswith('Clarify') else 'readonly'
        return DialogueReply(DialogueAction(tool='unsupported', reason=reason), message)
    if issues.get('target', '').startswith('The page and previous'):
        return ClarifyTask(message, 'target', 'part', plan=plan, previous=previous)
    return RetryFeedback(issues, unlock=frozenset(issues))


def _evaluate_proposal(proposal: V2Proposal, plan: QueryPlan, message: str,
                       current: SessionObject | None, previous: SessionObject | None,
                       context: ProposalContext, *,
                       pending: PendingClarification | None,
                       last: PlannedQuery | None,
                       failed_request,
                       failed_plan: PlannedQuery | None,
                       allow_dialogue_reply: bool) -> GuardOutcome:
    if (pending is not None and pending.missing in ('target', 'record')
            and pending.plan is not None and is_record_action(pending.plan.action)):
        state = PendingRecordState(pending.question, pending.missing, pending.plan, pending.page, pending.previous)
        return RecordGuard.check_record_continuation(proposal, message, state, current, previous)

    if (pending is not None and pending.missing in ('condition', 'unit')
            and is_migrated_clarification(pending)):
        search_state = PendingSearchState(
            pending.question, pending.missing, pending.plan, pending.revision_base,
            pending.condition_field, pending.condition_options,
        )
        return SearchGuard.check_search_clarification(proposal, message, search_state)

    if pending is not None and proposal.continuation == 'clarification':
        return HandoffLegacy(plan, clear_pending=False)

    failed_search = (
        failed_plan if failed_request is not None and failed_plan is not None
        and is_search_action(failed_plan.plan.action) else None
    )
    last_search = last if last is not None and is_search_action(last.plan.action) else None
    search_base = failed_search or last_search
    if (search_base is not None and len(search_base.plan.action.conditions) > 1
            and SearchGuard.is_unspecified_removal(message)):
        return ClarifyTask(message, 'condition', revision_base=search_base)

    if allow_dialogue_reply and isinstance(proposal.action, DialogueAction) and proposal.action.tool in ('unsupported', 'clarification'):
        return DialogueReply(proposal.action, message)

    if ActionGuard.part_read(proposal) and proposal.continuation == 'new':
        return _evaluate_part(proposal, plan, message, current, previous, context)

    if RecordGuard.record_read(proposal):
        failed_record = (
            failed_plan if failed_request is not None and failed_plan is not None
            and is_record_action(failed_plan.plan.action) else None
        )
        last_record = last if last is not None and is_record_action(last.plan.action) else None
        record_base = failed_record or last_record
        if record_base is not None and RecordGuard.looks_like_record_revision(proposal, message, record_base):
            return RecordGuard.check_record_revision(
                proposal, message, record_base, current, previous,
                last=last_record,
                failed_request_message=failed_request.message if failed_record is not None else None,
            )
        return RecordGuard.check_record_new(proposal, message, current, previous)

    if SearchGuard.search_read(proposal):
        if search_base is not None and SearchGuard.looks_like_search_revision(proposal, message, search_base):
            return SearchGuard.check_search_revision(
                proposal, message, search_base,
                last=last_search,
                failed_request_message=failed_request.message if failed_search is not None else None,
            )
        return SearchGuard.check_search_new(proposal, message)

    return HandoffLegacy(plan, clear_pending=False)


async def propose(model, message, payload, legacy_instruction, current, previous, context: ProposalContext, *,
                  pending: PendingClarification | None = None,
                  last: PlannedQuery | None = None,
                  failed_request=None,
                  failed_plan: PlannedQuery | None = None) -> PlannedQuery | PendingClarification | QueryPlan:
    request = {key: payload[key] for key in ('message', 'pageObject', 'answerLanguage', 'publicFields')}
    if context.recent_turns and previous:
        request['previousObject'] = {'type': previous['type'], 'id': previous['id']}
    if context.recent_turns:
        request['recentTurns'] = list(context.recent_turns)
    if context.candidates:
        request['currentCandidates'] = [dict(candidateId=key, **value) for key, value in context.candidates.items()]
    if context.pending_task:
        request['pendingTask'] = context.pending_task
    elif 'pendingClarification' in payload:
        request['pendingClarification'] = payload['pendingClarification']
    if context.active_task:
        request['activeTask'] = context.active_task
    if context.failed_task:
        request['failedTask'] = context.failed_task
    _apply_context_budget(request)

    instruction = INSTRUCTION + '\nCompatibility contract (other tools only):\n' + legacy_instruction
    baseline = None
    allowed: set[str] = set()
    last_failure = None
    active_pending = pending
    active_last = last
    active_failed_request = failed_request
    active_failed_plan = failed_plan
    for _ in range(model.config.max_agent_steps):
        remaining = model.deadline - perf_counter() - model.config.gpcs_timeout - model.config.response_reserve_seconds
        if remaining <= 0:
            raise Failure(504, 'query_timeout', 'Query planning deadline expired.')
        if model.calls >= model.call_limit:
            break
        context.verify_access()
        proposal = await model.structured(
            instruction, request, V2Proposal, timeout_seconds=remaining,
            max_output_tokens=model.config.local_model_plan_tokens if model.config.model_provider == 'local' else None,
        )
        context.verify_access()
        if proposal is None:
            if model.last_failure != 'ValidationError':
                raise Failure(503, 'model_unavailable', 'Model planning request failed.')
            if any(_CONDITIONS_LIMIT_ERROR.search(err) for err in model.validation_errors):
                return PlannedQuery(
                    QueryPlan(action=DialogueAction(tool='clarification', missingSlot='condition', reason='conditions_limit')),
                    message,
                )
            errors = model.validation_errors
        else:
            plan = proposal.query_plan()
            if (baseline is not None and active_last is None and active_failed_request is None
                    and 'continuation' not in allowed and 'basis' not in allowed
                    and baseline.continuation == 'new' and baseline.basis is None
                    and plan.continuation == 'revision' and plan.basis in (None, 'failed')):
                plan.continuation = 'new'
                plan.basis = None
                proposal = proposal.model_copy(update={'continuation': 'new', 'basis': None})
            effective_allowed = (
                allowed | {'presentation'}
                if ('tool' in allowed and isinstance(plan.action, DialogueAction))
                else allowed
            )
            if baseline and _fixed_fields(plan, effective_allowed) != _fixed_fields(baseline, effective_allowed):
                raise PlanUnverified()
            if proposal.candidateId:
                if baseline:
                    raise PlanUnverified()
                return _selection(proposal, context, message)
            if context.candidates:
                raise PlanUnverified()

            outcome = _evaluate_proposal(
                proposal, plan, message, current, previous, context,
                pending=active_pending, last=active_last,
                failed_request=active_failed_request, failed_plan=active_failed_plan,
                allow_dialogue_reply=baseline is not None and 'tool' in allowed,
            )
            if isinstance(outcome, SwitchToNew):
                active_pending = None
                active_last = None
                active_failed_request = None
                active_failed_plan = None
                context.clear_pending = True
                request.pop('pendingTask', None)
                request.pop('activeTask', None)
                request.pop('failedTask', None)
                plan.continuation = 'new'
                proposal = proposal.model_copy(update={'continuation': 'new'})
                outcome = _evaluate_proposal(
                    proposal, plan, message, current, previous, context,
                    pending=None, last=None, failed_request=None, failed_plan=None,
                    allow_dialogue_reply=False,
                )
                if isinstance(outcome, HandoffLegacy):
                    outcome = HandoffLegacy(plan, clear_pending=True)

            if isinstance(outcome, ExecutePlan):
                return PlannedQuery(
                    outcome.plan, outcome.question, outcome.requested_fields, outcome.bound_target, outcome.page,
                )
            if isinstance(outcome, ClarifyTask):
                if outcome.keep_pending and active_pending is not None:
                    return active_pending
                return PendingClarification(
                    outcome.question, outcome.missing, outcome.target, current, outcome.plan,
                    outcome.previous, outcome.revision_base, outcome.condition_field,
                    condition_options=outcome.condition_options,
                )
            if isinstance(outcome, DialogueReply):
                return PlannedQuery(QueryPlan(action=outcome.action), outcome.question)
            if isinstance(outcome, HandoffLegacy):
                if baseline:
                    raise PlanUnverified()
                if outcome.clear_pending:
                    context.clear_pending = True
                return outcome.plan

            assert isinstance(outcome, RetryFeedback)
            if baseline is None:
                baseline, allowed = plan, set(outcome.unlock)
            errors = list(outcome.issues.values())
            request['previousPlan'] = proposal.model_dump(exclude_defaults=True)
        if errors == last_failure:
            break
        last_failure = errors
        request['validationFeedback'] = errors
    raise PlanUnverified()
