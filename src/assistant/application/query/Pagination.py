"""Page authorized experiment projections using session-bound continuation state."""
from uuid import uuid4

from assistant.application.Conversation import PendingPage, Session
from assistant.application.agent.Discovery import ExperimentSearch
from assistant.application.query.Discovery import discover_experiments
from assistant.application.query.Retrieval import notice
from assistant.contracts.Contracts import ExperimentSearchItem, ExperimentMatchCondition, ExperimentSearchResult, ExperimentSearchCoverage, MethodCoverage
from assistant.contracts.Failure import Failure
from assistant.infrastructure.GPCSClient import GPCS

OPERATORS = {'=':'eq','#':'contains','>':'gt','>=':'gte','<':'lt','<=':'lte'}
EXACT_HOSTS = {'酿酒酵母':'Saccharomyces cerevisiae','大肠杆菌':'Escherichia coli'}


async def search_page(gpcs: GPCS, result, search: ExperimentSearch | None, session: Session, body) -> None:
    previous = session.pending_page if body.pageCursor else None
    if body.pageCursor:
        if previous is None or previous.token != body.pageCursor:
            raise Failure(409, 'page_expired', '续查已失效，请重新提问。')
        search = previous.search
    else:
        session.pending_page = None
    if search is None:
        raise Failure(422, 'invalid_search', '缺少查询条件。')
    if any(host.casefold() in ('酵母','yeast') for host in search.hosts):
        if search.conditions or len(search.hosts) > 1:
            result.update(status='clarification',summary='请先指定具体酵母宿主，例如 Saccharomyces cerevisiae，再组合条件查询。')
            return
        await discover_experiments(gpcs, result, search)
        result['status'] = 'partial'
        result['experimentSearch']['coverage'].update(complete=False, total=None)
        result['experimentSearch'].update(queryId=body.requestId, methodsRequested=search.methods)
        notice(result,'host_scope','酵母包含多种宿主，请指定例如 Saccharomyces cerevisiae，再完整浏览该宿主的实验。')
        return
    hosts = [EXACT_HOSTS.get(host,host) for host in search.hosts]
    conditions = [dict(field=c.field,op=OPERATORS[c.operator],value=c.value,unit=c.unit,scope=c.scope) for c in search.conditions]
    try:
        page = await gpcs.experiment_search(hosts, conditions, cursor=previous.cursor if previous else None)
    except Failure as exc:
        if exc.status in (404,503) and previous is None:
            if len(search.conditions)>1 or (search.hosts and search.conditions) or len(search.hosts)>1:
                raise Failure(503,'search_unavailable','当前服务尚不支持此组合检索，请稍后重试。') from None
            await discover_experiments(gpcs,result,search)
            result['status']='partial'
            result['experimentSearch']['coverage'].update(complete=False,total=None)
            result['experimentSearch'].update(queryId=body.requestId,methodsRequested=search.methods)
            notice(result,'search_unavailable','当前服务未提供完整分页，仅显示已核对的有限结果。')
            return
        if exc.status == 409:
            session.pending_page=None
        raise
    if previous and (page.generation!=previous.generation or page.total!=previous.total):
        session.pending_page=None
        raise Failure(409,'search_changed','实验数据已有变化，请从第一页重新查询。')
    last_id=previous.last_id if previous else 0
    seen_count=previous.seen_count if previous else 0
    if len(page.items)>min(20,gpcs.config.page_size) or page.hasMore != bool(page.nextCursor):
        raise Failure(502,'upstream_invalid','实验分页覆盖字段无法核对。')
    items=[]
    sources={}
    for row in page.items:
        if row.experimentId<=last_id or any(identity<1 for identity in row.contextIds):
            raise Failure(502,'upstream_invalid','实验分页身份或顺序无法核对。')
        last_id=row.experimentId
        source_id=f'experiment:{row.experimentId}'
        sources[source_id]=dict(sourceId=source_id,entityType='experiment',entityId=str(row.experimentId),label=row.name)
        for identity in row.contextIds:
            source_id=f'context:{identity}'
            sources[source_id]=dict(sourceId=source_id,entityType='context',entityId=str(identity),label=f'背景 {identity}')
        items.append(ExperimentSearchItem(experimentId=str(row.experimentId),name=row.name,
            methodId=str(row.methodId) if row.methodId is not None else None,
            contextIds=[str(identity) for identity in row.contextIds],recordIds=row.recordIds,
            conditions=[ExperimentMatchCondition(name=c.name,value=c.value,unit=c.unit,scope=c.scope,recordId=c.recordId) for c in row.conditions]))
    seen_count+=len(items)
    if seen_count>page.total or (not page.hasMore and seen_count!=page.total) or (page.hasMore and (not items or seen_count>=page.total)):
        raise Failure(502,'upstream_invalid','实验分页数量无法核对。')
    requested={item.methodId for item in items if item.methodId is not None} if search.methods else set()
    verified=0
    for identity in sorted(requested):
        try:
            method=await gpcs.method(identity)
            source_id=f'method:{identity}'
            sources[source_id]=dict(sourceId=source_id,entityType='method',entityId=identity,label=method.name)
            verified+=1
        except Failure as exc:
            if exc.status in (401,403): raise
            notice(result,'method_unavailable','部分登记方法详情暂不可读，实验匹配结果仍可核对。')
    token=str(uuid4()) if page.hasMore else None
    query_id=previous.query_id if previous else body.requestId
    session.pending_page=PendingPage(token,previous.question if previous else body.message,search,page.nextCursor,page.generation,
        query_id,page.total,seen_count,last_id) if token else None
    result.update(status='answer' if not page.hasMore and verified==len(requested) else 'partial',summary=None,
        sources=list(sources.values()),experimentSearch=ExperimentSearchResult(queryId=query_id,methodsRequested=search.methods,items=items,
            coverage=ExperimentSearchCoverage(complete=not page.hasMore,total=page.total,verified=len(items),seenCount=seen_count,
                hasMore=page.hasMore,nextCursor=token),
            methodsCoverage=MethodCoverage(requested=len(requested),verified=verified,complete=verified==len(requested))).model_dump())
    if page.total==0:
        result.update(status='empty',summary='当前筛选范围内没有匹配实验。')
