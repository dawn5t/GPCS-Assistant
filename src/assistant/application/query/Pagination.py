"""Page authorized experiment projections with stateless continuation descriptors."""
from dataclasses import dataclass
from uuid import uuid4

from assistant.application.query.Discovery import discover_experiments
from assistant.application.query.QueryPlan import ExperimentSearch
from assistant.application.query.Retrieval import literal, notice
from assistant.contracts.Contracts import (
    ExperimentMatchCondition, ExperimentSearchCoverage, ExperimentSearchItem, ExperimentSearchResult, MethodCoverage,
)
from assistant.contracts.Failure import Failure
from assistant.i18n.Catalog import text
from assistant.infrastructure.GPCSClient import GPCS, UpstreamConditionFieldCheck

OPERATORS = {'=': 'eq', '#': 'contains', '>': 'gt', '>=': 'gte', '<': 'lt', '<=': 'lte'}


@dataclass
class SearchPageState:
    token: str
    search: ExperimentSearch
    cursor: str
    generation: str
    query_id: str
    total: int
    seen_count: int
    last_id: int


def _clarify_condition_fields(result, search: ExperimentSearch,
                              checks: list[UpstreamConditionFieldCheck] | None = None) -> bool:
    states = {check.field: check.state for check in checks or []}
    absent: list[str] = []
    unverified: list[str] = []
    for condition in search.conditions:
        field = literal(condition.requested_field or condition.field)
        match states.get(condition.field):
            case 'present':
                continue
            case 'absent':
                absent.append(field)
            case _:
                unverified.append(field)
    lines = [text(result['answerLanguage'], key, fields=', '.join(dict.fromkeys(names)))
             for names, key in ((absent, 'condition_fields_absent'), (unverified, 'condition_fields_unverified')) if names]
    if not lines:
        return False
    result.update(status='clarification', summary='\n\n'.join(lines), experimentSearch=None, sources=[], facts=[], notices=[])
    return True


async def search_page(gpcs: GPCS, result, search: ExperimentSearch | None, *, query_id: str,
                      state: SearchPageState | None = None) -> SearchPageState | None:
    previous = state
    if previous is not None:
        search = previous.search
    if search is None:
        raise Failure(422, 'invalid_search', 'Experiment search criteria are missing.')
    if search.host_groups:
        if search.conditions or len(search.hosts) > 1:
            result.update(status='clarification', summary=text(result['answerLanguage'], 'host_specific'))
            return None
        await discover_experiments(gpcs, result, search)
        result['status'] = 'partial'
        result['experimentSearch']['coverage'].update(complete=False, total=None)
        result['experimentSearch'].update(queryId=query_id, methodsRequested=search.methods)
        notice(result, 'host_scope', text(result['answerLanguage'], 'host_scope'))
        return None
    hosts = list(search.hosts)
    conditions = [dict(field=c.field, op=OPERATORS[c.operator], value=c.value, unit=c.unit, scope=c.scope) for c in search.conditions]
    try:
        page = await gpcs.experiment_search(hosts, conditions, cursor=previous.cursor if previous else None)
    except Failure as exc:
        if exc.status in (404, 503) and previous is None and not search.hosts and len(search.conditions) == 1:
            # This legacy scan evaluates the same single predicate and scope on details.
            # Its bounded catalog coverage is always partial; exact host queries never use it.
            await discover_experiments(gpcs, result, search)
            if not result['experimentSearch']['items']:
                _clarify_condition_fields(result, search)
                return None
            result['status'] = 'partial'
            result['experimentSearch']['coverage'].update(complete=False, total=None)
            result['experimentSearch'].update(queryId=query_id, methodsRequested=search.methods)
            notice(result, 'search_unavailable', text(result['answerLanguage'], 'search_unavailable'))
            return None
        raise
    if previous and (page.generation != previous.generation or page.total != previous.total):
        raise Failure(409, 'search_changed', 'Experiment search generation or total changed.')
    last_id = previous.last_id if previous else 0
    seen_count = previous.seen_count if previous else 0
    if len(page.items) > min(20, gpcs.config.page_size) or page.hasMore != bool(page.nextCursor):
        raise Failure(502, 'upstream_invalid', 'Experiment search page coverage fields failed verification.')
    items = []
    sources = {}
    for row in page.items:
        if row.experimentId <= last_id or any(identity < 1 for identity in row.contextIds):
            raise Failure(502, 'upstream_invalid', 'Experiment search item IDs or order failed verification.')
        last_id = row.experimentId
        source_id = f'experiment:{row.experimentId}'
        sources[source_id] = dict(sourceId=source_id, entityType='experiment', entityId=str(row.experimentId), label=row.name)
        for identity in row.contextIds:
            source_id = f'context:{identity}'
            sources[source_id] = dict(sourceId=source_id, entityType='context', entityId=str(identity),
                                      label=text(result['answerLanguage'], 'context_label', identity=identity))
        items.append(ExperimentSearchItem(
            experimentId=str(row.experimentId), name=row.name,
            methodId=str(row.methodId) if row.methodId is not None else None,
            contextIds=[str(identity) for identity in row.contextIds], recordIds=row.recordIds,
            conditions=[ExperimentMatchCondition(name=c.name, value=c.value, unit=c.unit, scope=c.scope, recordId=c.recordId)
                        for c in row.conditions],
        ))
    seen_count += len(items)
    if seen_count > page.total or (not page.hasMore and seen_count != page.total) or (page.hasMore and (not items or seen_count >= page.total)):
        raise Failure(502, 'upstream_invalid', 'Experiment search seen count disagrees with total.')
    if page.total == 0 and _clarify_condition_fields(result, search, page.conditionFieldChecks):
        return None
    requested = {item.methodId for item in items if item.methodId is not None} if search.methods else set()
    verified = 0
    for identity in sorted(requested):
        try:
            method = await gpcs.method(identity)
            source_id = f'method:{identity}'
            sources[source_id] = dict(sourceId=source_id, entityType='method', entityId=identity, label=method.name)
            verified += 1
        except Failure as exc:
            if exc.status in (401, 403):
                raise
            notice(result, 'method_unavailable', text(result['answerLanguage'], 'method_partial'))
    token = str(uuid4()) if page.hasMore else None
    resolved_query_id = previous.query_id if previous else query_id
    next_state = (
        SearchPageState(
            token=token, search=search, cursor=page.nextCursor, generation=page.generation,
            query_id=resolved_query_id, total=page.total, seen_count=seen_count, last_id=last_id,
        )
        if token else None
    )
    result.update(
        status='answer' if not page.hasMore and verified == len(requested) else 'partial',
        summary=None,
        sources=list(sources.values()),
        experimentSearch=ExperimentSearchResult(
            queryId=resolved_query_id, methodsRequested=search.methods, items=items,
            coverage=ExperimentSearchCoverage(
                complete=not page.hasMore, total=page.total, verified=len(items), seenCount=seen_count,
                hasMore=page.hasMore, nextCursor=token,
            ),
            methodsCoverage=MethodCoverage(requested=len(requested), verified=verified, complete=verified == len(requested)),
        ).model_dump(),
    )
    if page.total == 0:
        result.update(status='empty', summary=text(result['answerLanguage'], 'experiment_empty'))
    return next_state


async def search_pages(gpcs: GPCS, result, search: ExperimentSearch | None, *, query_id: str,
                       all_results: bool = False, state: SearchPageState | None = None) -> SearchPageState | None:
    """Read additional result pages within the same request's transport budget."""
    active_search = state.search if search is None and state is not None else search
    current = await search_page(gpcs, result, active_search, query_id=query_id, state=state)
    if not all_results or result.get('experimentSearch') is None:
        return current
    merged = result['experimentSearch']['items'][:]
    sources = {s['sourceId']: s for s in result['sources']}
    notices = {n['code']: n for n in result['notices']}
    while current is not None and gpcs.calls + 2 < gpcs.http_limit:
        page_result = dict(result, sources=[], notices=[], experimentSearch=None)
        try:
            next_state = await search_page(gpcs, page_result, None, query_id=current.query_id, state=current)
        except Failure as exc:
            if exc.status in (401, 403, 409) or exc.code not in ('query_timeout', 'tool_budget', 'gpcs_unavailable'):
                raise
            break
        current = next_state
        merged.extend(page_result['experimentSearch']['items'])
        sources.update((s['sourceId'], s) for s in page_result['sources'])
        notices.update((n['code'], n) for n in page_result['notices'])
        result.update(page_result)
    result['experimentSearch']['items'] = merged
    result['experimentSearch']['coverage']['verified'] = len(merged)
    result['sources'] = list(sources.values())
    result['notices'] = list(notices.values())
    requested = {item['methodId'] for item in merged if item['methodId'] is not None} if active_search and active_search.methods else set()
    verified = {source['entityId'] for source in sources.values() if source['entityType'] == 'method'} & requested
    result['experimentSearch']['methodsCoverage'] = dict(requested=len(requested), verified=len(verified), complete=requested == verified)
    if requested != verified:
        result['status'] = 'partial'
    return current
