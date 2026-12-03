"""Consume verified experiment-level pages within one ordinary query budget."""
from dataclasses import dataclass, replace
from uuid import uuid4
from assistant.contracts.Failure import Failure
from assistant.application.query.Retrieval import notice
from assistant.i18n.Catalog import text

@dataclass
class SummaryState:
    query_id: str
    part_id: str
    relation: str
    generation: str | None = None
    cursor: str | None = None
    total: int | None = None
    seen: int = 0
    last_id: int = 0
    partial: bool = False
    direct_seen: int = 0
    context_seen: int = 0
    counts: tuple[int, int, int] | None = None
    token: str = ''


async def summary_page(gpcs, result, part, *, query_id, relationship_kinds, state=None):
    relation = {('direct-records',): 'direct', ('context-records',): 'context'}.get(tuple(relationship_kinds), 'all')
    if len(relationship_kinds) != len(set(relationship_kinds)) or set(relationship_kinds) not in ({'direct-records'}, {'context-records'}, {'direct-records','context-records'}):
        raise Failure(422, 'invalid_search', 'Invalid association relation kinds.')
    identity = str(part['ID'])
    if state and (state.part_id != identity or state.relation != relation or state.query_id != query_id):
        raise Failure(409, 'page_expired', 'Association summary continuation state mismatch.')
    current = replace(state) if state else SummaryState(query_id, identity, relation)
    items = []
    for _ in range(gpcs.config.association_pages_per_turn):
        try:
            page = await gpcs.association_summary(identity, relation, current.cursor)
        except Failure as exc:
            if exc.code in ('query_timeout', 'tool_budget') and items:
                break
            raise
        if current.generation is not None and (page.generation != current.generation or page.total != current.total):
            raise Failure(409, 'source_changed', 'Association summary generation or total changed.')
        counts = page.counts
        current_counts = (counts.directExperiments, counts.contextExperiments, counts.allExperiments)
        if current.counts is not None and current.counts != current_counts:
            raise Failure(502, 'upstream_invalid', 'Conflicting association counts within the same generation.')
        current.counts = current_counts
        if (page.partId != int(identity) or counts.directExperiments + counts.contextExperiments != counts.allExperiments
                or page.total != {'all': counts.allExperiments, 'direct': counts.directExperiments, 'context': counts.contextExperiments}[relation]
                or len(page.items) > gpcs.config.association_page_size or page.hasMore != bool(page.nextCursor)):
            raise Failure(502, 'upstream_invalid', 'Association summary page counts failed verification.')
        for item in page.items:
            if item.experimentId <= current.last_id or (relation != 'all' and item.relation != relation):
                raise Failure(502, 'upstream_invalid', 'Association summary item identity or relation failed verification.')
            if item.missing and not page.partial:
                raise Failure(502, 'upstream_invalid', 'Missing association source cannot be marked complete.')
            current.last_id = item.experimentId
            if item.relation == 'direct': current.direct_seen += 1
            else: current.context_seen += 1
        if current.direct_seen > counts.directExperiments or current.context_seen > counts.contextExperiments:
            raise Failure(502, 'upstream_invalid', 'Association relation counts exceeded declared totals.')
        if not page.hasMore and ((relation in ('all','direct') and current.direct_seen != counts.directExperiments) or
                                (relation in ('all','context') and current.context_seen != counts.contextExperiments)):
            raise Failure(502, 'upstream_invalid', 'Final association relation totals failed verification.')
        current.seen += len(page.items)
        if current.seen > page.total or (not page.hasMore and current.seen != page.total) or (page.hasMore and (not page.items or current.seen >= page.total or page.nextCursor == current.cursor)):
            raise Failure(502, 'upstream_invalid', 'Association summary pagination failed to advance.')
        current.generation, current.total = page.generation, page.total
        current.partial |= page.partial
        current.cursor = page.nextCursor
        items.extend(page.items)
        if not page.hasMore:
            break
    result['sources'].append(dict(sourceId='part:'+identity, entityType='part', entityId=identity, label=part['name']))
    result['sourceEvidence'] = []
    associations = []
    for item in items:
        eid = str(item.experimentId)
        sid = 'experiment:'+eid
        result['sources'].append(dict(sourceId=sid, entityType='experiment', entityId=eid, label=item.name))
        result['sourceEvidence'].append(dict(entityType='experiment', entityId=eid, mode='association-summary', scopeKey=result['scopeKey'], generation=current.generation))
        result['experimentDetails'].append(dict(experimentId=eid, name=item.name, globalEnvironment=None, sourceIds=[sid]))
        method_id = str(item.methodId) if item.methodId is not None else None
        associations.append(dict(experimentId=eid, relationshipKinds=['direct-records' if item.relation=='direct' else 'context-records'], methodId=method_id))
        display = result.get('display')
        if display and 'methodId' in display['columns']:
            issue = {'absent':'missing','null':'null','empty':'empty','unknown':'unknown'}.get(item.methodSourceState)
            if item.methodState == 'missing': issue = 'unavailable'
            if issue:
                display['columnIssues'].append(dict(entityType='experiment',entityId=eid,recordId=None,column='methodId',state=issue))
        if item.methodSourceState == 'zero':
            notice(result, 'method_zero_sentinel', text(result['answerLanguage'], 'method_zero_sentinel'))
    more = current.cursor is not None
    current.token = str(uuid4()) if more else ''
    complete = not more and not current.partial
    result['partExperiments'] = dict(partId=identity,queryId=current.query_id,generation=current.generation,experiments=associations,
        coverage=dict(complete=complete,total=current.total,verified=len(items),seenCount=current.seen,hasMore=more,nextCursor=current.token or None))
    result['status'] = ('answer' if items else 'empty') if complete else 'partial'
    if not complete:
        notice(result,'partial_coverage',text(result['answerLanguage'],'partial_coverage'))
    return current if more else None
