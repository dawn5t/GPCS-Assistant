"""Plan a part association read or hand the same first proposal to existing validation."""
from dataclasses import dataclass
from time import perf_counter
from collections.abc import Callable
import re

from assistant.application.agent import ActionGuard
from assistant.application.agent.AssociationIntent import association_intent
from assistant.application.agent.QueryIntent import numbered_mentions
from assistant.application.conversation.Conversation import PendingChoice, PendingClarification, QueryState
from assistant.application.query.QueryPlan import DialogueAction, ObjectAction, PlannedQuery, PlanUnverified, QueryPlan, SessionObject, Target, V2Proposal
from assistant.infrastructure.GPCSClient import GPCS
from assistant.contracts.Failure import Failure


INSTRUCTION = """
Choose one read-only operation. For part_experiments (one row per experiment) and measurements
of a part (one row per measurement), specify the complete literal target or a grounded page reference.
To narrow relationships, put the relevant original words in scopeQuote. Displaying a relationship label
does not narrow the set. With unrestricted links include direct-records AND context-records.
Use resultRange=all when the user requests the whole set. Retain columns in order and use
sourcePlacement=afterTable when requested. In these operations requirements and character offsets
are optional. Do not invent missing constraints. For diagnostics return the COMPLETE proposal again.
If given currentCandidates, use candidateId only when the user selects that entry; preserve the
original operation and output. A different explicit task starts a new query.
For other tools follow the compatibility contract below, including its requirements.
"""


@dataclass
class ProposalContext:
    recent_turns: list[dict[str, str]]
    candidates: dict[str, SessionObject]
    choice: PendingChoice | None
    verify_access: Callable[[], None]
    needs_choice: bool = False


_PICK = re.compile(r'^(?:\s*(?:请|我想|我|那就|就|这次|please\s+|I\s+))?\s*(?:选(?:择)?|用候选|choose|pick|select|take (?:the|option)|use (?:the|option))', re.I)
_NEW_TASK = re.compile(r'改查|换题|另查|先不查|换个问题|instead (?:check|look)|new (?:task|question)|switch to', re.I)


def explicit_part_request(message: str) -> bool:
    return any(ref.type == 'part' for ref, _ in numbered_mentions(message, literal_operands=True))


def _choosing(message: str) -> bool:
    return bool(_PICK.search(message) and not _NEW_TASK.search(message)
                and all(ref.type == 'part' for ref, _ in numbered_mentions(message, literal_operands=True)))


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


async def project_context(gpcs: GPCS, state: QueryState, message: str, verify_access: Callable[[], None]) -> ProposalContext:
    turns = []
    candidates = {}
    choice = state.pending
    verify_access()
    if (choice and _choosing(message) and choice.plan and isinstance(choice.plan.action, ObjectAction)
            and choice.plan.action.target.type == 'part' and choice.plan.action.target.mode == 'name'
            and choice.plan.action.tool in ('part_experiments', 'measurements')):
        # Part choices require current detail-grade identity evidence. Only the item
        # explicitly selected in this request may be checked before planning.
        keys = _indicated_candidates(choice.candidates, message)
        if len(keys) != 1 or gpcs.calls + 1 >= gpcs.http_limit:
            return ProposalContext([], {}, choice, verify_access, needs_choice=True)
        key = keys[0]
        obj = choice.candidates[key]
        try:
            await gpcs.detail('part', obj['id'], target_detail=True, expected_name=obj.get('name'))
        except Failure as exc:
            if exc.code != 'object_not_found':
                raise
            raise Failure(409, 'candidate_changed', 'Selected candidate changed before planning.') from None
        candidates[key] = SessionObject(type='part', id=obj['id'], name=obj.get('name', obj['id']))
    if (state.association_turns and state.current and state.current['type'] == 'part'
            and not _NEW_TASK.search(message) and not numbered_mentions(message, literal_operands=True)
            and ActionGuard.references_context(message) and gpcs.calls + 1 < gpcs.http_limit):
        identity = state.current['id']
        rows = await gpcs.catalog_page('part', 1, 'ID=' + identity, page_size=1)
        if len(rows) == 1 and str(rows[0].ID) == identity:
            turns = [dict(tool=item.tool, partId=identity)
                     for item in state.association_turns if item.part_id == identity]
    verify_access()
    return ProposalContext(turns, candidates, choice, verify_access)


def _selection(proposal, context, message):
    candidate = context.candidates.get(proposal.candidateId)
    choice = context.choice
    if (not candidate or not _choosing(message) or not choice or not choice.plan
            or not isinstance(choice.plan.action, ObjectAction) or not ActionGuard.part_read(proposal)):
        raise PlanUnverified()
    # Bind the choice to an identifying value supplied by the user this turn.
    mentioned = _indicated_candidates(context.candidates, message)
    if mentioned != [proposal.candidateId]:
        raise PlanUnverified()
    saved = choice.plan.model_copy(deep=True)
    obj = choice.candidates[proposal.candidateId]
    saved.action.target = Target(mode='id', type=obj['type'], id=obj['id'])
    proposed = proposal.action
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
    for field in allowed:
        values['action'].pop(field, None)
    return values


async def propose(model, message, payload, legacy_instruction, current, previous, context: ProposalContext):
    request = {key: payload[key] for key in ('message', 'pageObject', 'answerLanguage', 'publicFields')}
    if context.recent_turns and previous:
        request['previousObject'] = {'type': previous['type'], 'id': previous['id']}
    if context.recent_turns:
        request['recentTurns'] = context.recent_turns
    if context.candidates:
        request['currentCandidates'] = [dict(candidateId=key, **value) for key, value in context.candidates.items()]
    instruction = INSTRUCTION + '\nCompatibility contract (other tools only):\n' + legacy_instruction
    baseline = None
    allowed = set()
    last_failure = None
    for _ in range(model.config.max_agent_steps):
        remaining = model.deadline - perf_counter() - model.config.gpcs_timeout - model.config.response_reserve_seconds
        if remaining <= 0:
            raise Failure(504, 'query_timeout', 'Query planning deadline expired.')
        if model.calls >= model.call_limit:
            break
        context.verify_access()
        proposal = await model.structured(instruction, request, V2Proposal, timeout_seconds=remaining,
            max_output_tokens=model.config.local_model_plan_tokens if model.config.model_provider == 'local' else None)
        context.verify_access()
        if proposal is None:
            if model.last_failure != 'ValidationError':
                raise Failure(503, 'model_unavailable', 'Model planning request failed.')
            errors = model.validation_errors
        else:
            plan = proposal.query_plan()
            if baseline and _fixed_fields(plan, allowed) != _fixed_fields(baseline, allowed):
                raise PlanUnverified()
            if proposal.candidateId:
                if baseline:
                    raise PlanUnverified()
                return _selection(proposal, context, message)
            if context.candidates:
                raise PlanUnverified()
            if not ActionGuard.part_read(proposal) or proposal.continuation != 'new':
                if baseline:
                    raise PlanUnverified()
                return plan
            issues = ActionGuard.check(proposal, message, current, previous)
            if (plan.action.target.mode == 'reference' and plan.action.target.reference == 'previous'
                    and not context.recent_turns):
                issues['target'] = 'The previous part is unavailable. Ask for its identity.'
            if not issues:
                return PlannedQuery(plan, message)
            if 'capacity' in issues:
                reason = 'association_context_measurements' if issues['capacity'].startswith('Clarify') else 'readonly'
                return PlannedQuery(QueryPlan(action=DialogueAction(tool='unsupported', reason=reason)), message)
            if issues.get('target', '').startswith('The page and previous'):
                return PendingClarification(message, 'target', 'part', current, plan, previous)
            if baseline is None:
                baseline, allowed = plan, set(issues)
            errors = list(issues.values())
            request['previousPlan'] = proposal.model_dump(exclude_defaults=True)
        if errors == last_failure:
            break
        last_failure = errors
        request['validationFeedback'] = errors
    raise PlanUnverified()
