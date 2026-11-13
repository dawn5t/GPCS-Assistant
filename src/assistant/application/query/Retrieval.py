"""Evidence assembled from verified record identities, never model values."""
import json
import re
from collections import Counter

from assistant.application.Access import Failure
from assistant.contracts.Contracts import PartOverview, PartOverviewStrength
from assistant.infrastructure.GPCSClient import UpstreamExperimentMetadata, UpstreamPartOverview


def empty_result(body, conversation):
    return dict(requestId=body.requestId,conversationId=conversation,scopeKey=body.scopeKey,
                status='sources_only',summary=None,candidates=[],sources=[],facts=[],experimentDetails=[],
                coverage={'direct':None,'context':None,'records':None},notices=[],partExperiments=None)


def notice(result, code, text):
    if not any(n['code']==code for n in result['notices']):
        result['notices'].append({'code':code,'text':text})


def part_overview(result, part: UpstreamPartOverview, note_chars: int) -> None:
    identity = str(part.ID)
    excerpt = ' '.join(part.note.split()) if part.note else ''
    if len(excerpt) > note_chars:
        excerpt = excerpt[:note_chars - 1].rstrip() + '…'
    strength = None
    if summary := part.strengthSummary:
        outcome = summary.selectionOutcome
        if outcome in ('display-default', 'first-valid-default'):
            if summary.measurement is None:
                raise Failure(502, 'upstream_invalid', '元件默认强度缺少已选测量。')
            measure = summary.measurement.measure
            strength = PartOverviewStrength(selectionOutcome=outcome, value=measure.value, unit=measure.unit)
        else:
            strength = PartOverviewStrength(selectionOutcome=outcome)
    overview = PartOverview(partId=identity, functionality=part.functionality or None,
                            sequenceLength=len(part.sequence) if part.sequence is not None else None,
                            noteExcerpt=excerpt or None, strength=strength)
    result['partOverview'] = overview.model_dump()
    result['sources'].append(dict(sourceId='part:' + identity, entityType='part', entityId=identity, label=part.name))
    result['status'] = 'answer'


def _experiment_source(result, identity: str, name: str) -> str:
    source = 'experiment:'+identity
    result['sources'].append(dict(sourceId=source,entityType='experiment',entityId=identity,label=name))
    return source


def _literal(value) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return re.sub(r'([\\`*_{}\[\]()#+.!|<>-])', r'\\\1', ' '.join(text.splitlines()).replace('&', '&amp;'))


def experiment_metadata(result, metadata: UpstreamExperimentMetadata, record_count: int, *,
                        conditions: bool, text_limit: int) -> None:
    identity = str(metadata.ID)
    source = _experiment_source(result, identity, metadata.name)
    title = f'## 实验 {_literal(metadata.name)}（实验 {identity}）'
    if not conditions:
        lines = [title, f'- 测量记录数：{record_count}']
        if metadata.date:
            lines.insert(1, f'- 实验日期：{_literal(metadata.date)}')
        result.update(status='answer', summary='\n\n'.join(lines))
        return

    environment = metadata.globalEnvironment
    lines = [title + '的整体条件']
    used_chars = len(lines[0])
    shown = []
    for measure in environment or []:
        value = '未记录' if measure.value is None else _literal(measure.value)
        unit = f' {_literal(measure.unit)}' if measure.unit else ''
        line = f'- {_literal(measure.name)}：{value}{unit}'
        used_chars += len(line) + 2
        if used_chars > text_limit:
            notice(result, 'condition_limit', '仅显示本轮能展示的整体条件，完整记录可在实验详情查看。')
            break
        lines.append(line)
        condition = dict(name=measure.name, value=measure.value, unit=measure.unit)
        if 'distribution' in measure.model_fields_set:
            distribution = measure.distribution
            condition['distribution'] = dict(values=distribution.values, densities=distribution.densities) if distribution else None
        shown.append(condition)
    if not environment:
        lines.append('GPCS 暂无记录该实验的整体条件。')
    result['experimentDetails'].append(dict(experimentId=identity, name=metadata.name,
                                           globalEnvironment=shown if environment is not None else None, sourceIds=[source]))
    result.update(status='partial' if len(shown) < len(environment or []) else 'answer', summary='\n\n'.join(lines))


def experiment(result, data, selected=None):
    identity = str(data['ID'])
    source = _experiment_source(result, identity, data['name'])
    result['experimentDetails'].append(dict(experimentId=identity,name=data['name'],globalEnvironment=data.get('globalEnvironment'),sourceIds=[source]))
    records = data.get('records')
    if not isinstance(records,list) or any(not isinstance(r,dict) for r in records):
        raise Failure(502,'upstream_invalid','实验测量字段无效。')
    counts = Counter(r.get('ID') for r in records if isinstance(r.get('ID'),str) and r.get('ID'))
    if not records:
        notice(result,'missing_measurements','实验未记录测量行。')
    for row in records:
        rid = row.get('ID')
        if not rid or counts[rid]!=1:
            notice(result,'record_identity_missing','记录编号缺失或重复，仅显示实验来源。')
            continue
        if selected is not None and rid not in selected:
            continue
        if 'value' not in row:
            notice(result,'missing_value','测量值字段缺失，未生成该行数值。')
            continue
        result['facts'].append(dict(sourceIds=[source],experimentId=identity,recordId=rid,sampleId=row.get('sampleID'),contextId=row.get('contextID'),partIds=row.get('partIDs',[]),relationshipKinds=sorted(selected[rid]) if selected is not None else [],measureName=row.get('name'),value=row['value'],unit=row.get('unit'),recordEnvironment=row.get('environment')))
    if selected is None:
        result['coverage']['records'] = dict(loaded=len(records),total=len(records),hasMore=False)

async def relationship_group(gpcs, part_id):
    versions, groups, coverage = set(), {}, {}
    for kind, label in [('direct-records','direct'),('context-records','context')]:
        loaded,total,more,partial = 0,None,True,False
        for page in range(1,gpcs.config.pages_per_kind+1):
            data = await gpcs.read(f"part/{part_id}/relationships", {'kind':kind,'page':page,'pageSize':gpcs.config.page_size})
            p=data.get('pagination',{})
            if (data.get('entityType')!='part' or str(data.get('entityID'))!=str(part_id) or data.get('kind')!=kind
                or p.get('page')!=page or p.get('pageSize')!=gpcs.config.page_size or not isinstance(p.get('hasMore'),bool)
                or not isinstance(data.get('items'),list) or not isinstance(data.get('partial'),bool) or not isinstance(data.get('indexVersion'),str)):
                raise Failure(502,'upstream_invalid','关系分页字段无法核对。')
            versions.add(data['indexVersion'])
            loaded+=len(data['items']); total=p.get('total'); more=p['hasMore']; partial=partial or data['partial']
            for row in data['items']:
                if not isinstance(row,dict):
                    raise Failure(502,'upstream_invalid','关系条目格式无效。')
                eid=str(row.get('experimentID',''))
                if not eid.isdigit() or int(eid)<1:
                    raise Failure(502,'upstream_invalid','关系实验身份缺失。')
                rid=row.get('recordID')
                if rid is not None and not isinstance(rid,str):
                    raise Failure(502,'upstream_invalid','关系记录编号类型无效。')
                groups.setdefault(eid,{}).setdefault(rid,{}).setdefault(kind,[]).append(row)
            if not more: break
        coverage[label]=dict(loaded=loaded,total=total,hasMore=more,indexPartial=partial)
    return groups,coverage,len(versions)>1


def verified_kinds(record, relations, part_id):
    verified=set()
    for kind, snapshots in relations.items():
        valid=True
        for snapshot in snapshots:
            if kind=='direct-records' and str(part_id) not in {str(value) for value in record.get('partIDs',[])}:
                valid=False
            if kind=='context-records':
                context=snapshot.get('contextID')
                if context is None or record.get('contextID') is None or str(context)!=str(record['contextID']):
                    valid=False
            if 'contextID' in snapshot and str(snapshot['contextID'])!=str(record.get('contextID')):
                valid=False
            if 'partIDs' in snapshot:
                if not isinstance(snapshot['partIDs'],list) or {str(v) for v in snapshot['partIDs']}!={str(v) for v in record.get('partIDs',[])}:
                    valid=False
        if valid: verified.add(kind)
    return verified


async def part_experiments(gpcs, result, part):
    result['sources'].append(dict(sourceId='part:'+str(part['ID']),entityType='part',entityId=str(part['ID']),label=part['name']))
    groups,coverage,details,selected_by_experiment={}, {}, {}, {}
    changed=False
    for attempt in range(2):
        try:
            groups,coverage,inconsistent=await relationship_group(gpcs,part['ID'])
        except Failure as exc:
            if exc.status in (401,403) or not coverage: raise
            result['status']='partial'
            notice(result,exc.code,exc.message)
            break
        details,selected_by_experiment={},{}
        mismatch=False
        for eid, selected in list(groups.items())[:gpcs.config.experiment_limit]:
            try:
                data=await gpcs.detail('experiment',eid)
                details[eid]=data
                records=data['records']
                counts=Counter(row.get('ID') for row in records)
                verified={}
                for rid,relations in selected.items():
                    if not rid or counts[rid]!=1:
                        mismatch=True
                        continue
                    row=next(row for row in records if row.get('ID')==rid)
                    kinds=verified_kinds(row,relations,part['ID'])
                    if kinds!=set(relations): mismatch=True
                    if kinds: verified[rid]=kinds
                selected_by_experiment[eid]=verified
            except Failure as exc:
                if exc.status in (401,403): raise
                result['status']='partial'
                notice(result,exc.code,exc.message)
        if not inconsistent and not mismatch: break
        changed=True
        if attempt==1:
            result['status']='partial'
            notice(result,'index_changed' if inconsistent else 'record_identity_missing',
                   '关系或记录在重读后仍无法一致核对，仅展示已验证的关联与实验来源。')
    result['coverage'].update(coverage)
    if any(v['hasMore'] or v['indexPartial'] for v in coverage.values()) or len(groups)>gpcs.config.experiment_limit:
        result['status']='partial'
        notice(result,'partial_coverage','仅展示本轮预算内已核实记录。')
    associations = []
    for eid,data in details.items():
        selected = selected_by_experiment.get(eid,{})
        experiment(result,data,selected)
        kinds = sorted({kind for verified in selected.values() for kind in verified})
        if kinds:
            associations.append(dict(experimentId=eid, relationshipKinds=kinds))
    result['partExperiments'] = dict(partId=str(part['ID']), experiments=associations)
    if not groups and result['status']!='partial': result['status']='empty'
    if changed: notice(result,'relationship_reread','关系或记录发生变化，已在本轮预算内重新读取一次。')
    notice(result,'snapshot_limit','关系页与实验详情没有跨接口事务快照；请回到来源核对。')
