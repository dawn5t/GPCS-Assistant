"""Discover experiments from bounded, independently verified GPCS records."""
import operator
from dataclasses import dataclass, field

from assistant.application.query.QueryPlan import ExperimentSearch, SearchCondition
from assistant.application.query.Retrieval import literal, notice
from assistant.contracts.Contracts import ExperimentMatchCondition, ExperimentSearchItem, ExperimentSearchCoverage, ExperimentSearchResult
from assistant.contracts.Failure import Failure
from assistant.domain.Vocabulary import HOST_GROUP_ALIASES, HOST_GROUP_TERMS
from assistant.i18n.Catalog import text
from assistant.infrastructure.GPCSClient import GPCS, UpstreamCondition, UpstreamExperimentMetadata, parse_upstream


LEGACY_SPECIES_HOST_TERMS = {
    '酿酒酵母': ('Saccharomyces cerevisiae', '酿酒酵母'),
    '大肠杆菌': ('Escherichia coli', 'E. coli', '大肠杆菌'),
}
LEGACY_CONDITION_FIELDS = {'medium': ('medium', '培养基'), 'strain': ('strain', '菌株'),
                           'temperature': ('temperature', 'temp', '温度'), 'time': ('time', '时间', '培养时间')}
COMPARE = {'=': operator.eq, '>': operator.gt, '<': operator.lt, '>=': operator.ge, '<=': operator.le}


def _host_terms(host: str) -> tuple[str, ...]:
    key = host.casefold()
    group = HOST_GROUP_ALIASES.get(key)
    if group is not None:
        return HOST_GROUP_TERMS[group]
    return LEGACY_SPECIES_HOST_TERMS.get(key, (host,))


@dataclass
class DiscoveryState:
    items: list[ExperimentSearchItem] = field(default_factory=list)
    complete: bool = True
    has_more: bool = False


def _source(result, kind: str, identity: str, name: str) -> None:
    if not any(s['sourceId'] == f'{kind}:{identity}' for s in result['sources']):
        result['sources'].append(dict(sourceId=f'{kind}:{identity}', entityType=kind, entityId=identity, label=name))


def _matches(item: UpstreamCondition, wanted: SearchCondition) -> bool:
    if item.name.strip().casefold() not in LEGACY_CONDITION_FIELDS.get(wanted.field.casefold(), (wanted.field.casefold(),)):
        return False
    if wanted.unit is not None and wanted.unit != item.unit:
        return False
    if item.value is None:
        return False
    if wanted.operator == '#':
        return isinstance(item.value, str) and str(wanted.value).casefold() in item.value.casefold()
    if isinstance(wanted.value, float):
        return isinstance(item.value, (float, int)) and COMPARE[wanted.operator](item.value, wanted.value)
    return wanted.operator == '=' and str(item.value).strip().casefold() == wanted.value.casefold()


def _conditions(data, wanted: SearchCondition) -> list[ExperimentMatchCondition]:
    def parsed(raw):
        if not isinstance(raw, list):
            raise Failure(502, 'upstream_invalid', 'Upstream condition list has invalid type.')
        return [parse_upstream(UpstreamCondition, row, 'Upstream condition item failed validation.') for row in raw]
    # Older records may omit condition fields; explicit null is invalid upstream data.
    global_conditions = parsed(data.get('globalEnvironment', []))
    groups = []
    if wanted.scope == 'experiment':
        groups.append((None, global_conditions))
    else:
        for record in data['records']:
            local = parsed(record.get('environment', []))
            if wanted.scope == 'effective':
                merged = {c.name.strip().casefold(): c for c in global_conditions}
                merged.update({c.name.strip().casefold(): c for c in local})
                local = list(merged.values())
            groups.append((record.get('ID'), local))
        if not data['records'] and wanted.scope == 'effective':
            groups.append((None, global_conditions))
    return [ExperimentMatchCondition(name=c.name, value=c.value, unit=c.unit,
                                    scope=wanted.scope, recordId=identity)
            for identity, values in groups for c in values if _matches(c, wanted)]


def _item(data) -> ExperimentSearchItem:
    fields = parse_upstream(UpstreamExperimentMetadata, data, 'Upstream experiment metadata failed validation.')
    identity = str(fields.methodID) if fields.methodID not in (None, 0, '0', '') else None
    return ExperimentSearchItem(experimentId=str(fields.ID), name=fields.name, methodId=identity)


async def _condition_search(gpcs: GPCS, result, search: ExperimentSearch, state: DiscoveryState) -> None:
    # Legacy environmentFilter coverage is unverified. Scan the ordinary catalog
    # and evaluate effective values from details instead of trusting its totals.
    rows = await gpcs.experiment_catalog()
    state.complete = len(rows) < gpcs.config.page_size
    state.has_more = not state.complete
    seen = set()
    for row in rows:
        if str(row.ID) in seen:
            state.complete = False
            continue
        seen.add(str(row.ID))
        if gpcs.calls >= min(gpcs.config.discovery_http_limit + 1, gpcs.http_limit) or len(state.items) >= gpcs.config.experiment_limit:
            state.complete = False
            state.has_more = True
            break
        data = await gpcs.detail('experiment', str(row.ID), expected_name=row.name, target_detail=True)
        conditions = _conditions(data, search.conditions[0])
        if conditions:
            item = _item(data)
            item.conditions = conditions
            item.recordIds = list(dict.fromkeys(c.recordId for c in conditions if c.recordId))
            state.items.append(item)
            _source(result, 'experiment', item.experimentId, item.name)


async def _host_search(gpcs: GPCS, result, search: ExperimentSearch, state: DiscoveryState) -> None:
    terms = list(dict.fromkeys(term for host in search.hosts for term in _host_terms(host)))
    contexts = {}
    discovery_calls = 0
    for term in terms:
        if len(contexts) >= gpcs.config.host_context_limit or discovery_calls >= gpcs.config.discovery_http_limit:
            state.complete = False
            state.has_more = True
            break
        rows = await gpcs.hosts(term, 1)
        discovery_calls += 1
        if len(rows) >= gpcs.config.page_size:
            state.complete = False
            state.has_more = True
        for row in rows:
            if len(contexts) >= gpcs.config.host_context_limit and str(row.ID) not in contexts:
                state.complete = False
                state.has_more = True
                break
            contexts[str(row.ID)] = row
    candidates = {}
    versions = set()
    for identity, catalog in contexts.items():
        if discovery_calls >= gpcs.config.discovery_http_limit or gpcs.calls + 4 >= gpcs.http_limit:
            state.complete = False
            state.has_more = True
            break
        context = await gpcs.context(identity, expected_name=catalog.name)
        if not any(term.casefold() in context.host.casefold() for term in terms):
            state.complete = False
            continue
        page = await gpcs.context_records(identity, 1)
        versions.add(page.indexVersion)
        discovery_calls += 1
        state.complete &= not page.partial and not page.pagination.hasMore and len(versions) == 1
        state.has_more |= page.pagination.hasMore
        for relation in page.items:
            if relation.recordID is None:
                state.complete = False
                continue
            candidates.setdefault(str(relation.experimentID), {})[(identity, relation.recordID)] = context
    for identity, references in candidates.items():
        method_reserve = len({item.methodId for item in state.items if item.methodId}) + 1 if search.methods else 0
        if gpcs.calls >= gpcs.http_limit - method_reserve or len(state.items) >= gpcs.config.experiment_limit:
            state.complete = False
            state.has_more = True
            break
        data = await gpcs.detail('experiment', identity, target_detail=True)
        item = _item(data)
        for record in data['records']:
            key = (str(record.get('contextID')), record.get('ID'))
            context = references.get(key)
            if context is not None:
                if key[0] not in item.contextIds:
                    item.contextIds.append(key[0])
                if key[1] not in item.recordIds:
                    item.recordIds.append(key[1])
                item.conditions.append(ExperimentMatchCondition(name='host', value=context.host, scope='context', recordId=key[1]))
                _source(result, 'context', key[0], context.name)
        if item.recordIds:
            state.items.append(item)
            _source(result, 'experiment', identity, item.name)
        else:
            state.complete = False
    notice(result, 'host_terms', text(result['answerLanguage'], 'host_terms', terms=', '.join(terms)))


async def discover_experiments(gpcs: GPCS, result, search: ExperimentSearch) -> None:
    state = DiscoveryState()
    try:
        if search.hosts:
            await _host_search(gpcs, result, search, state)
        else:
            await _condition_search(gpcs, result, search, state)
    except Failure as exc:
        if exc.status in (401, 403) or exc.code not in ('query_timeout', 'tool_budget', 'object_not_found', 'gpcs_unavailable'):
            raise
        state.complete = False
    lines = []
    methods = {}
    if search.methods:
        for item in state.items:
            if item.methodId is not None:
                methods.setdefault(item.methodId, []).append(item.experimentId)
        lines = [text(result['answerLanguage'], 'experiment_methods')]
        for identity, experiments in methods.items():
            try:
                method = await gpcs.method(identity)
                _source(result, 'method', identity, method.name)
                lines.append(text(result['answerLanguage'], 'discovery_method', name=literal(method.name), identity=identity) + '、'.join(experiments))
            except Failure as exc:
                if exc.status in (401, 403):
                    raise
                state.complete = False
                lines.append(text(result['answerLanguage'], 'registered_unavailable', experiments='、'.join(experiments)))
    if not state.items:
        lines.append(text(result['answerLanguage'], 'discovery_empty'))
    if not state.complete:
        notice(result, 'experiment_search_partial', text(result['answerLanguage'], 'experiment_search_partial'))
    else:
        notice(result, 'experiment_search_complete', text(result['answerLanguage'], 'experiment_search_complete'))
    result.update(status='partial' if not state.complete else 'answer' if state.items else 'empty',
                  summary='\n\n'.join(lines) or None, experimentSearch=ExperimentSearchResult(items=state.items,
                      coverage=ExperimentSearchCoverage(complete=state.complete, total=len(state.items) if state.complete else None,
                                                        verified=len(state.items), hasMore=state.has_more)).model_dump())
