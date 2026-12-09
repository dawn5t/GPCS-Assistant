"""Cursor continuation state, paging transitions, and state byte limits."""
from dataclasses import asdict, dataclass
import json
from uuid import uuid4

from assistant.application.conversation.Conversation import PendingQuery, QueryState
from assistant.application.conversation.Reply import ReplyOptions
from assistant.application.qa.Validation import resolve_reference
from assistant.application.query.Associations import AssociationState
from assistant.application.query.AssociationSummary import SummaryState
from assistant.application.query.Methods import MethodTitlePageState
from assistant.application.query.Pagination import SearchPageState, search_pages
from assistant.application.query.QueryPlan import (
    ExperimentSearch, ObjectAction, QueryPlan, SearchAction, SearchCondition, SessionObject, Target,
)
from assistant.application.query.Retrieval import notice
from assistant.contracts.Failure import Failure
from assistant.i18n.Catalog import text
from assistant.infrastructure.GPCSClient import GPCS

EXPERIMENT_SEARCH_COLUMNS = frozenset({
    'experimentId', 'name', 'matchingRecords', 'matchingConditions', 'methodId', 'source',
})
_SEARCH_OPERATORS = {'eq': '=', 'contains': '#', 'gt': '>', 'gte': '>=', 'lt': '<', 'lte': '<='}


@dataclass(frozen=True)
class ContinuedSearch:
    """Marker indicating an experiment_search cursor page completed the turn."""


@dataclass(frozen=True)
class ResumedQuery:
    pending: PendingQuery
    options: ReplyOptions
    proposal: QueryPlan
    selected_obj: SessionObject | None


def clear_pending_page(session: QueryState) -> None:
    session.pending_page = None


def _applied_search(result, action: SearchAction) -> None:
    if result.get('experimentSearch') is not None:
        result['appliedQuery'] = dict(
            hosts=[host.model_dump() for host in action.hosts],
            conditions=[condition.model_dump() for condition in action.conditions],
            combination='and',
            sameRecord=True,
            resultKind='experiments',
            relationshipKinds=[],
        )


def enforce_continuation_limit(session: QueryState, result, max_state_bytes: int) -> None:
    pending = session.pending_page
    if pending is None or pending.plan is None:
        return
    size = (
        len(pending.plan.model_dump_json().encode())
        + len(pending.token.encode())
        + len((pending.generation or '').encode())
    )
    if pending.state is not None:
        size += len(json.dumps(asdict(pending.state), ensure_ascii=False).encode())
    if size <= max_state_bytes:
        return
    session.pending_page = None
    if result.get('experimentSearch'):
        result['experimentSearch']['coverage']['nextCursor'] = None
    if result.get('partExperiments') and result['partExperiments'].get('coverage'):
        result['partExperiments']['coverage']['nextCursor'] = None
    for field in ('visibleFields', 'methodSearch'):
        if result.get(field):
            result[field]['nextCursor'] = None
    result['status'] = 'partial'
    notice(result, 'continuation_limit', text(result['answerLanguage'], 'continuation_limit'))


async def resume_page(
    gpcs: GPCS,
    body,
    result,
    session: QueryState,
    page: SessionObject | None,
    *,
    max_state_bytes: int,
) -> ContinuedSearch | ResumedQuery:
    pending = session.pending_page
    if pending is None or pending.token != body.pageCursor:
        raise Failure(409, 'page_expired', 'Pagination cursor does not match active state.')
    options = pending.reply
    result.update(answerLanguage=options.language, responseStyle=options.style)
    proposal = pending.plan
    if pending.kind == 'experiment_search':
        if not isinstance(pending.state, SearchPageState):
            raise Failure(409, 'page_expired', 'Experiment search continuation state is missing.')
        try:
            state = await search_pages(
                gpcs,
                result,
                None,
                query_id=pending.state.query_id,
                all_results=isinstance(proposal.action, SearchAction) and proposal.action.resultRange == 'all',
                state=pending.state,
            )
        except Failure as exc:
            if exc.status == 409:
                session.pending_page = None
            raise
        session.pending_page = (
            PendingQuery(state.token, proposal, options, 'experiment_search', state, query_id=state.query_id)
            if state else None
        )
        if proposal:
            result['display'] = dict(
                format=proposal.presentation.format,
                columns=proposal.presentation.columns,
                sourcePlacement=proposal.presentation.sourcePlacement,
                unavailableColumns=[c for c in proposal.presentation.columns if c not in EXPERIMENT_SEARCH_COLUMNS],
                columnIssues=[],
            )
            if isinstance(proposal.action, SearchAction):
                _applied_search(result, proposal.action)
        enforce_continuation_limit(session, result, max_state_bytes)
        return ContinuedSearch()
    selected_obj = (
        resolve_reference(proposal.action.target, page, session.current)
        if isinstance(proposal.action, ObjectAction)
        else None
    )
    return ResumedQuery(pending=pending, options=options, proposal=proposal, selected_obj=selected_obj)


async def run_experiment_search(
    gpcs: GPCS,
    result,
    session: QueryState,
    proposal: QueryPlan,
    options: ReplyOptions,
    request_id: str,
    requested_fields: tuple[str, ...],
    *,
    max_state_bytes: int,
) -> None:
    action = proposal.action
    assert isinstance(action, SearchAction)
    search = ExperimentSearch(
        hosts=[host.value for host in action.hosts],
        conditions=[
            SearchCondition(
                condition.field,
                _SEARCH_OPERATORS[condition.op],
                condition.value,
                condition.scope,
                condition.unit,
                requested,
            )
            for condition, requested in zip(action.conditions, requested_fields, strict=True)
        ],
        methods=action.includeMethods,
        host_groups=any(host.match == 'group' for host in action.hosts),
    )
    session.pending_page = None
    try:
        state = await search_pages(
            gpcs,
            result,
            search,
            query_id=request_id,
            all_results=action.resultRange == 'all',
        )
    except Failure as exc:
        if exc.status == 409:
            session.pending_page = None
        raise
    session.pending_page = (
        PendingQuery(state.token, proposal, options, 'experiment_search', state, query_id=state.query_id)
        if state else None
    )
    _applied_search(result, action)
    enforce_continuation_limit(session, result, max_state_bytes)


def save_method_search_page(
    session: QueryState,
    result,
    proposal: QueryPlan,
    options: ReplyOptions,
    query_id: str,
) -> None:
    method_search = result.get('methodSearch')
    if method_search is not None:
        method_search.update(queryId=query_id, nextCursor=None)
    if (method_search or {}).get('hasMore'):
        following = proposal.model_copy(deep=True)
        following.action.page += 1
        token = str(uuid4())
        session.pending_page = PendingQuery(
            token,
            following,
            options,
            'method_search',
            query_id=query_id,
            generation=method_search['generation'],
        )
        method_search.update(queryId=query_id, nextCursor=token)
    else:
        session.pending_page = None


def save_method_title_page(
    session: QueryState,
    proposal: QueryPlan,
    options: ReplyOptions,
    state: MethodTitlePageState | None,
) -> None:
    if state is not None:
        session.pending_page = PendingQuery(
            state.token,
            proposal.model_copy(deep=True),
            options,
            'method_search',
            state=state,
            query_id=state.query_id,
            generation=state.generation,
        )
    else:
        session.pending_page = None


def save_part_experiments_page(
    session: QueryState,
    proposal: QueryPlan,
    options: ReplyOptions,
    part_id: str,
    state: SummaryState | AssociationState | None,
) -> None:
    if state:
        continued = proposal.model_copy(deep=True)
        continued.action.target = Target(mode='id', type='part', id=part_id)
        session.pending_page = PendingQuery(state.token, continued, options, 'part_experiments', state)
    else:
        session.pending_page = None


def save_fields_page(
    session: QueryState,
    result,
    proposal: QueryPlan,
    options: ReplyOptions,
    obj: SessionObject,
    query_id: str,
) -> None:
    signature = result.pop('_continuationGeneration', None)
    fields = result.get('visibleFields')
    if fields:
        fields.update(queryId=query_id, nextCursor=None)
    if fields and fields['page'] < fields['pageCount']:
        following = proposal.model_copy(deep=True)
        following.action.segment += 1
        following.action.target = Target(mode='id', type=obj['type'], id=obj['id'])
        token = str(uuid4())
        session.pending_page = PendingQuery(
            token,
            following,
            options,
            'fields',
            query_id=query_id,
            generation=signature,
        )
        fields.update(queryId=query_id, nextCursor=token)
    else:
        session.pending_page = None
