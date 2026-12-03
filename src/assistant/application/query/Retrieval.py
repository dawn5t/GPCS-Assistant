"""Evidence assembled from verified record identities, never model values."""
import json
import re
from collections import Counter
from collections.abc import Sequence

from assistant.contracts.Failure import Failure
from assistant.contracts.Contracts import PartOverview, PartOverviewStrength
from assistant.i18n.Catalog import error_text, text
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
                raise Failure(502, 'upstream_invalid', 'Part default strength selection is missing its measurement.')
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


def literal(value) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return re.sub(r'([\\`*_{}\[\]()#+.!|<>-])', r'\\\1', ' '.join(text.splitlines()).replace('&', '&amp;'))


def experiment_metadata(result, metadata: UpstreamExperimentMetadata, record_count: int, *,
                        conditions: bool, text_limit: int) -> None:
    identity = str(metadata.ID)
    source = _experiment_source(result, identity, metadata.name)
    title = text(result['answerLanguage'], 'experiment_heading', name=literal(metadata.name), identity=identity)
    if not conditions:
        lines = [title, text(result['answerLanguage'], 'record_count', count=record_count)]
        if metadata.date:
            lines.insert(1, text(result['answerLanguage'], 'experiment_date', date=literal(metadata.date)))
        result.update(status='answer', summary='\n\n'.join(lines))
        return

    environment = metadata.globalEnvironment
    lines = [text(result['answerLanguage'], 'experiment_conditions_heading', title=title)]
    used_chars = len(lines[0])
    shown = []
    for measure in environment or []:
        value = text(result['answerLanguage'], 'not_recorded') if measure.value is None else literal(measure.value)
        unit = f' {literal(measure.unit)}' if measure.unit else ''
        line = f'- {literal(measure.name)}：{value}{unit}'
        used_chars += len(line) + 2
        if used_chars > text_limit:
            notice(result, 'condition_limit', text(result['answerLanguage'], 'condition_limit'))
            break
        lines.append(line)
        condition = dict(name=measure.name, value=measure.value, unit=measure.unit)
        if 'distribution' in measure.model_fields_set:
            distribution = measure.distribution
            condition['distribution'] = dict(values=distribution.values, densities=distribution.densities) if distribution else None
        shown.append(condition)
    if not environment:
        lines.append(text(result['answerLanguage'], 'no_conditions'))
    result['experimentDetails'].append(dict(experimentId=identity, name=metadata.name,
                                           globalEnvironment=shown if environment is not None else None, sourceIds=[source]))
    result.update(status='partial' if len(shown) < len(environment or []) else 'answer', summary='\n\n'.join(lines))


def experiment(result, data, selected=None):
    identity = str(data['ID'])
    source = _experiment_source(result, identity, data['name'])
    result['experimentDetails'].append(dict(experimentId=identity,name=data['name'],globalEnvironment=data.get('globalEnvironment'),sourceIds=[source]))
    records = data.get('records')
    if not isinstance(records,list) or any(not isinstance(r,dict) for r in records):
        raise Failure(502, 'upstream_invalid', 'Experiment records list is invalid.')
    counts = Counter(r.get('ID') for r in records if isinstance(r.get('ID'),str) and r.get('ID'))
    if not records:
        notice(result,'missing_measurements',text(result['answerLanguage'], 'missing_measurements'))
    for row in records:
        rid = row.get('ID')
        if not rid or counts[rid]!=1:
            notice(result,'record_identity_missing',text(result['answerLanguage'], 'record_identity_missing'))
            continue
        if selected is not None and rid not in selected:
            continue
        if 'value' not in row:
            notice(result,'missing_value',text(result['answerLanguage'], 'missing_value'))
            continue
        result['facts'].append(dict(sourceIds=[source],experimentId=identity,recordId=rid,sampleId=row.get('sampleID'),contextId=row.get('contextID'),partIds=row.get('partIDs',[]),relationshipKinds=sorted(selected[rid]) if selected is not None else [],measureName=row.get('name'),value=row['value'],unit=row.get('unit'),recordEnvironment=row.get('environment')))
    if selected is None:
        result['coverage']['records'] = dict(loaded=len(records),total=len(records),hasMore=False)

async def relationship_group(gpcs, part_id, relationship_kinds: Sequence[str]):
    versions, groups, coverage = set(), {}, {}
    for kind, label in [('direct-records','direct'),('context-records','context')]:
        if kind not in relationship_kinds:
            continue
        loaded,total,more,partial = 0,None,True,False
        for page in range(1,gpcs.config.pages_per_kind+1):
            data = await gpcs.read(f"part/{part_id}/relationships", {'kind':kind,'page':page,'pageSize':gpcs.config.page_size})
            p=data.get('pagination',{})
            if (data.get('entityType')!='part' or str(data.get('entityID'))!=str(part_id) or data.get('kind')!=kind
                or p.get('page')!=page or p.get('pageSize')!=gpcs.config.page_size or not isinstance(p.get('hasMore'),bool)
                or not isinstance(data.get('items'),list) or not isinstance(data.get('partial'),bool) or not isinstance(data.get('indexVersion'),str)):
                raise Failure(502, 'upstream_invalid', 'Relationship page metadata failed verification.')
            versions.add(data['indexVersion'])
            loaded+=len(data['items']); total=p.get('total'); more=p['hasMore']; partial=partial or data['partial']
            for row in data['items']:
                if not isinstance(row,dict):
                    raise Failure(502, 'upstream_invalid', 'Relationship row is not an object.')
                eid=str(row.get('experimentID',''))
                if not eid.isdigit() or int(eid)<1:
                    raise Failure(502, 'upstream_invalid', 'Relationship row is missing a valid experimentID.')
                rid=row.get('recordID')
                if rid is not None and not isinstance(rid,str):
                    raise Failure(502, 'upstream_invalid', 'Relationship row recordID must be a string or null.')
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


async def part_experiments(gpcs, result, part, relationship_kinds: Sequence[str]=('direct-records','context-records')):
    result['sources'].append(dict(sourceId='part:'+str(part['ID']),entityType='part',entityId=str(part['ID']),label=part['name']))
    groups,coverage,details,selected_by_experiment={}, {}, {}, {}
    changed=False
    for attempt in range(2):
        try:
            groups,coverage,inconsistent=await relationship_group(gpcs,part['ID'],relationship_kinds)
        except Failure as exc:
            if exc.status in (401,403) or not coverage: raise
            result['status']='partial'
            notice(result, exc.code, error_text(result['answerLanguage'], exc.message_key, fallback_code=exc.code))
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
                notice(result, exc.code, error_text(result['answerLanguage'], exc.message_key, fallback_code=exc.code))
        if not inconsistent and not mismatch: break
        changed=True
        if attempt==1:
            result['status']='partial'
            notice(result,'index_changed' if inconsistent else 'record_identity_missing',
                   text(result['answerLanguage'], 'inconsistent_records'))
    result['coverage'].update(coverage)
    if any(v['hasMore'] or v['indexPartial'] for v in coverage.values()) or len(groups)>gpcs.config.experiment_limit:
        result['status']='partial'
        notice(result,'partial_coverage',text(result['answerLanguage'], 'partial_coverage'))
    associations = []
    for eid,data in details.items():
        selected = selected_by_experiment.get(eid,{})
        experiment(result,data,selected)
        kinds = sorted({kind for verified in selected.values() for kind in verified})
        if kinds:
            associations.append(dict(experimentId=eid, relationshipKinds=kinds))
    result['partExperiments'] = dict(partId=str(part['ID']), experiments=associations)
    if not groups and result['status']!='partial': result['status']='empty'
    if changed: notice(result,'relationship_reread',text(result['answerLanguage'], 'relationship_reread'))
    notice(result,'snapshot_limit',text(result['answerLanguage'], 'snapshot_limit'))
