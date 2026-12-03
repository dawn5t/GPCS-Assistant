"""Continue verified part associations without losing unprocessed relationship rows."""
from collections import Counter
from copy import deepcopy
from dataclasses import asdict, dataclass, field
import json
from time import perf_counter
from uuid import uuid4

from assistant.application.query.Retrieval import notice, verified_kinds
from assistant.contracts.Failure import Failure
from assistant.i18n.Catalog import text
from assistant.infrastructure.GPCSClient import GPCS


@dataclass
class AssociationPosition:
    page: int = 1
    offset: int = 0
    loaded: int = 0
    total: int | None = None
    done: bool = False
    partial: bool = False


@dataclass
class AssociationState:
    query_id: str
    part_id: str
    kinds: tuple[str, ...]
    token: str = ''
    version: str | None = None
    positions: dict[str, AssociationPosition] = field(default_factory=dict)
    seen: dict[str, list[str]] = field(default_factory=dict)
    incomplete: bool = False


def _room(gpcs: GPCS) -> bool:
    return gpcs.calls < gpcs.http_limit and perf_counter() < gpcs.deadline - gpcs.config.response_reserve_seconds


async def _page(gpcs: GPCS, state: AssociationState, kind: str, page: int) -> dict:
    data = await gpcs.read(f'part/{state.part_id}/relationships',
                           {'kind': kind, 'page': page, 'pageSize': gpcs.config.page_size})
    p = data.get('pagination', {})
    if (data.get('entityType') != 'part' or str(data.get('entityID')) != state.part_id
            or data.get('kind') != kind or p.get('page') != page
            or p.get('pageSize') != gpcs.config.page_size
            or type(p.get('total')) is not int or p['total'] < 0
            or type(p.get('hasMore')) is not bool
            or not isinstance(data.get('items'), list) or len(data['items']) > gpcs.config.page_size
            or type(data.get('partial')) is not bool or not data.get('indexVersion')):
        raise Failure(502, 'upstream_invalid', 'Relationship page fields failed verification.')
    if state.version is not None and state.version != data['indexVersion']:
        raise Failure(409, 'search_changed', 'Association index version changed.')
    state.version = data['indexVersion']
    if p['hasMore'] and not data['items']:
        raise Failure(502, 'upstream_invalid', 'Relationship page failed to advance.')
    return data


async def association_page(gpcs: GPCS, result: dict, part: dict, *, query_id: str,
                           relationship_kinds=('direct-records', 'context-records'),
                           all_results: bool = False, state: AssociationState | None = None) -> AssociationState | None:
    """
    Return one verified batch and its next state. The caller owns session binding.
    Copy continuation state so a failed request cannot consume a previous token.
    """
    identity = str(part['ID'])
    kinds = tuple(relationship_kinds)
    if not kinds or len(set(kinds)) != len(kinds) or any(k not in ('direct-records', 'context-records') for k in kinds):
        raise Failure(422, 'invalid_search', 'Invalid relationship kinds.')
    continuing = state is not None
    if state is not None:
        if state.part_id != identity or state.query_id != query_id or state.kinds != kinds:
            raise Failure(409, 'page_expired', 'Association continuation state mismatch.')
        current = deepcopy(state)
    else:
        current = AssociationState(query_id, identity, kinds,
                                   positions={kind: AssociationPosition() for kind in kinds})
    # A resume checks the generation even if its first stream was already exhausted.
    if continuing:
        await _page(gpcs, current, kinds[0], 1)
    details: dict[str, dict] = {}
    record_indexes: dict[str, dict[str, dict]] = {}
    record_counts: dict[str, Counter] = {}
    updated: set[str] = set()
    stopped = False
    page_reads = 0
    for kind in kinds:
        position = current.positions[kind]
        while not position.done:
            if not _room(gpcs) or (not all_results and updated and page_reads >= gpcs.config.pages_per_kind * len(kinds)):
                stopped = True
                break
            try:
                page = await _page(gpcs, current, kind, position.page)
            except Failure as exc:
                if exc.status in (401, 403, 409) or exc.code == 'upstream_invalid':
                    raise
                notice(result, exc.code, text(result['answerLanguage'], 'partial_coverage'))
                stopped = True
                break
            page_reads += 1
            position.total = page['pagination']['total']
            position.partial |= page['partial']
            rows = page['items']
            if position.offset > len(rows):
                raise Failure(409, 'search_changed', 'Association page offset exceeded returned rows.')
            while position.offset < len(rows):
                relation = rows[position.offset]
                eid = str(relation.get('experimentID', ''))
                rid = relation.get('recordID')
                if not eid.isdigit() or int(eid) < 1:
                    raise Failure(502, 'upstream_invalid', 'Associated experiment ID is invalid.')
                if eid not in details:
                    if not _room(gpcs) or len(details) >= gpcs.config.experiment_limit:
                        stopped = True
                        break
                    try:
                        details[eid] = await gpcs.detail('experiment', eid, target_detail=True)
                    except Failure as exc:
                        if exc.status in (401, 403):
                            raise
                        if exc.code != 'object_not_found':
                            notice(result, exc.code, text(result['answerLanguage'], 'partial_coverage'))
                            stopped = True
                            break
                        # A missing linked object is an unresolved hole, never an empty match.
                        current.incomplete = True
                        position.offset += 1
                        position.loaded += 1
                        continue
                if eid not in record_indexes:
                    records = details[eid]['records']
                    record_counts[eid] = Counter(row.get('ID') for row in records if isinstance(row.get('ID'), str))
                    record_indexes[eid] = {row['ID']: row for row in records if isinstance(row.get('ID'), str)}
                match = record_indexes[eid].get(rid)
                valid = bool(isinstance(rid, str) and rid and record_counts[eid][rid] == 1 and match is not None
                             and kind in verified_kinds(match, {kind: [relation]}, identity))
                if valid:
                    known = current.seen.setdefault(eid, [])
                    if kind not in known:
                        known.append(kind)
                        updated.add(eid)
                else:
                    current.incomplete = True
                    notice(result, 'record_identity_missing', text(result['answerLanguage'], 'inconsistent_records'))
                position.offset += 1
                position.loaded += 1
            if stopped:
                break
            position.done = not page['pagination']['hasMore']
            position.page += 1
            position.offset = 0
            if position.done and position.loaded != position.total:
                current.incomplete = True
        if stopped:
            break
    traversed = all(p.done for p in current.positions.values())
    complete = traversed and not current.incomplete and not any(p.partial for p in current.positions.values())
    resumable = not traversed
    current.token = str(uuid4())
    if len(json.dumps(asdict(current), ensure_ascii=False).encode('utf-8')) > gpcs.config.continuation_state_bytes:
        resumable = False
        complete = False
        notice(result, 'continuation_limit', text(result['answerLanguage'], 'continuation_limit'))
    result['sources'].append(dict(sourceId='part:' + identity, entityType='part', entityId=identity, label=part['name']))
    associations = []
    for eid in sorted(updated, key=int):
        data = details[eid]
        source_id = 'experiment:' + eid
        result['sources'].append(dict(sourceId=source_id, entityType='experiment', entityId=eid, label=data['name']))
        result['experimentDetails'].append(dict(experimentId=eid, name=data['name'],
                                                globalEnvironment=data.get('globalEnvironment'), sourceIds=[source_id]))
        method = data.get('methodID')
        method_id = None
        issue = None
        if 'methodID' not in data:
            issue = 'missing'
        elif method is None or method == 0 or method == '0':
            # GPCS uses zero as its legacy unregistered-method sentinel.
            issue = 'null'
        elif method == '':
            issue = 'empty'
        elif isinstance(method, (int, str)) and not isinstance(method, bool) and str(method).isdigit() and int(method) > 0:
            method_id = str(method)
        else:
            raise Failure(502, 'upstream_invalid', 'Experiment methodID field is invalid.')
        display = result.get('display')
        if issue and display and 'methodId' in display['columns']:
            display['columnIssues'].append(dict(entityType='experiment', entityId=eid,
                recordId=None, column='methodId', state=issue))
        associations.append(dict(experimentId=eid, relationshipKinds=sorted(current.seen[eid]), methodId=method_id))
    for kind, p in current.positions.items():
        result['coverage']['direct' if kind == 'direct-records' else 'context'] = dict(
            loaded=p.loaded, total=p.total, hasMore=not p.done, indexPartial=p.partial or current.incomplete)
    result['partExperiments'] = dict(partId=identity, queryId=query_id, experiments=associations,
        coverage=dict(complete=complete, total=len(current.seen) if complete else None,
                      verified=len(associations), seenCount=len(current.seen), hasMore=resumable,
                      nextCursor=current.token if resumable else None))
    result['status'] = ('answer' if current.seen else 'empty') if complete else 'partial'
    if not complete:
        notice(result, 'partial_coverage', text(result['answerLanguage'], 'partial_coverage'))
    notice(result, 'snapshot_limit', text(result['answerLanguage'], 'snapshot_limit'))
    return current if resumable else None
