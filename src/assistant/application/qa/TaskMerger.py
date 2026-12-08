"""
Deterministic cross-turn task merging, field/host/column normalization, and QueryPlan adaptation.

Zero dependency on legacy regex modules; all unchanged server-held task fields
and display projections are inherited by default.
"""

from collections.abc import Sequence
from dataclasses import dataclass
import re
from typing import Literal

from assistant.application.conversation.Conversation import ActiveTask, PendingChoice
from assistant.application.query.AgentProtocol import (
    CatalogSearchCall,
    ClarificationReasonCode,
    ConditionPatch,
    ConditionSelector,
    DisplayPatch,
    DisplaySpec,
    ExperimentMethodCall,
    ExperimentSearchCall,
    FillPendingSlotAction,
    GroundedTarget,
    MAX_DISPLAY_COLUMNS,
    MAX_HOSTS,
    MeasurementsCall,
    MethodSearchCall,
    ObjectDetailsCall,
    PartExperimentsCall,
    RecordMeasurementsCall,
    RelationshipKind,
    ReviseActiveQueryAction,
    SelectCandidateAction,
    TerminalCall,
)
from assistant.application.query.QueryPlan import (
    CatalogAction,
    Condition,
    Host,
    MAX_SEARCH_CONDITIONS,
    MethodAction,
    MissingSlot,
    ObjectAction,
    Presentation,
    QueryPlan,
    SearchAction,
    SessionObject,
    Target,
    TargetKind,
)
from assistant.domain.Vocabulary import (
    CHINESE_CONDITION_FIELD_ALIASES,
    HOST_GROUP_ALIASES,
    SPECIES_HOST_ALIASES,
    UNIT_ALIASES,
)

_UNIT_MAP: dict[str, str] = {
    alias.casefold(): canonical
    for canonical, aliases in UNIT_ALIASES.items()
    for alias in (canonical, *aliases)
}

_COLUMN_ALIASES: dict[str, str] = {
    'experimentid': 'experimentId',
    'experiment id': 'experimentId',
    'experiment number': 'experimentId',
    'owning experiment': 'experimentId',
    '实验编号': 'experimentId',
    '所属实验编号': 'experimentId',
    '所属实验': 'experimentId',
    '实验号': 'experimentId',
    '编号': 'experimentId',
    'id': 'experimentId',
    'name': 'name',
    'experiment name': 'name',
    'experiment title': 'name',
    '实验名称': 'name',
    '所属实验名称': 'name',
    '实验名': 'name',
    '名称': 'name',
    '名字': 'name',
    'relationshipkinds': 'relationshipKinds',
    'relationship': 'relationshipKinds',
    'relationship kind': 'relationshipKinds',
    'relationship kinds': 'relationshipKinds',
    'association kind': 'relationshipKinds',
    'association type': 'relationshipKinds',
    '关联方式': 'relationshipKinds',
    '关联类型': 'relationshipKinds',
    '关联关系': 'relationshipKinds',
    'matchingrecords': 'matchingRecords',
    'matching records': 'matchingRecords',
    '命中记录': 'matchingRecords',
    '匹配记录': 'matchingRecords',
    'matchingconditions': 'matchingConditions',
    'matching conditions': 'matchingConditions',
    '命中条件': 'matchingConditions',
    '匹配条件': 'matchingConditions',
    'methodid': 'methodId',
    'method id': 'methodId',
    'registered method': 'methodId',
    '登记方法': 'methodId',
    '方法编号': 'methodId',
    'recordid': 'recordId',
    'record id': 'recordId',
    '记录号': 'recordId',
    '记录编号': 'recordId',
    '完整记录号': 'recordId',
    'measurementname': 'measurementName',
    'measurement name': 'measurementName',
    'measurement': 'measurementName',
    '测量名': 'measurementName',
    '测量名称': 'measurementName',
    '指标名': 'measurementName',
    '指标名称': 'measurementName',
    'value': 'value',
    'raw value': 'value',
    'saved value': 'value',
    'original value': 'value',
    '原值': 'value',
    '原始值': 'value',
    '测量值': 'value',
    '数值': 'value',
    '值': 'value',
    'unit': 'unit',
    'raw unit': 'unit',
    'original unit': 'unit',
    '单位': 'unit',
    '原单位': 'unit',
    '原始单位': 'unit',
    'source': 'source',
    'sources': 'source',
    'source link': 'source',
    'source links': 'source',
    'link': 'source',
    '来源': 'source',
    '来源链接': 'source',
    '出处': 'source',
    '链接': 'source',
}

_EXACT_HOST_CUE = re.compile(
    r'宿主(?:标签|字面(?:值|名)?)\s*(?:为|是|等于|[=＝])|'
    r'\bexact\s+host(?:\s+(?:label|name|string|literal))?\b',
    re.I,
)
_RETURN_LAST_SUCCESS_CUE = re.compile(
    r'(?:回到|恢复|改回|切回|沿用|基于)\s*(?:上(?:一)?次|刚才|之前|原先)(?:成功|查到|有效)?(?:的)?(?:那(?:个|次)|结果|查询|筛选)|'
    r'\b(?:back\s+to|return\s+to|revert\s+to|use)\s+(?:the\s+)?(?:previous|last)\s+(?:successful\s+)?(?:query|search|result)\b',
    re.I,
)
_LITERAL_FIELD_LOCK = re.compile(
    r'(?:字面字段(?:名|名称)?|字段名(?:称)?|(?:literal|exact|actual)\s+field(?:\s+name)?)'
    r'\s*(?:(?:就是|是|叫|为|\bis\b|[:：])\s*)?$',
    re.I,
)
_SPECIES_HOST_CF: dict[str, str] = {k.casefold(): v.casefold() for k, v in SPECIES_HOST_ALIASES.items()}
_FORMAT_EXAMPLE_RE = re.compile(
    r'[（(]\s*(?:例如|比如|如|示例|举例|格式如|\be\.g\.|\bfor\s+example)[^）)\r\n]{0,80}[）)]',
    re.I,
)
_FIELD_COMPARISON_AFTER = re.compile(
    r'^\s*(?:>=|<=|!=|==?|[<>≥≤]|＝|等于|大于|小于|高于|低于|不低于|不高于|不超过|包含|为|是|改成|改为|'
    r'\b(?:is|are|equals?|above|below|under|over|greater|less|at\s+least|at\s+most|between|contains?|to)\b)',
    re.I,
)
_FIELD_CUE_BEFORE = re.compile(
    r'(?:字段(?:名|名称)?|条件(?:字段)?|\bfield(?:\s+name)?\b|\bcondition\b)\s*(?:为|是|叫|[:：])?\s*$',
    re.I,
)
_NON_FIELD_QUOTE_BEFORE = re.compile(
    r'(?:宿主(?:标签|名|字面(?:值|名)?)?|菌株|物种|实验|元件|样品|方法|项目|'
    r'\b(?:host(?:\s+label)?|strain|organism|species|experiment|part|sample|method|project)\b)'
    r'\s*(?:为|是|叫|等于|named|called|is|=|:)?\s*$',
    re.I,
)
_QUOTED_SPAN = re.compile(r'["“「『`\']([^"”」』`\'\r\n]{1,60})["”」』`\']')
_SHORT_STANDARD_FIELDS = frozenset({
    *(v.casefold() for v in CHINESE_CONDITION_FIELD_ALIASES.values()),
    'temperature', 'temp', 'time', 'duration', 'medium', 'media', 'ph',
    'od', 'od600', 'concentration', 'volume', 'pressure', 'speed', 'rpm',
    'buffer', 'solvent', 'wavelength', 'density', 'ratio', 'rate', 'dose',
    'intensity', 'light', 'power', 'voltage', 'current', 'mass', 'weight',
    'size', 'length', 'age', 'strain', 'host',
})
_PRE_STOPWORDS = frozenset({
    'a', 'an', 'the', 'in', 'on', 'at', 'of', 'for', 'with', 'where', 'when', 'and', 'or', 'by', 'to', 'from',
    'is', 'are', 'was', 'were', 'be', 'been', 'being', 'has', 'have', 'had', 'as', 'that', 'which', 'whose',
    'this', 'these', 'those', 'only', 'just', 'both', 'all', 'any', 'every', 'each', 'some', 'no', 'not',
    'without', 'its', 'their', 'my', 'our', 'your', 'other', 'another', 'also', 'still', 'if', 'then', 'than',
    'but', 'so', 'very', 'more', 'most', 'please', 'pls', 'want', 'need', 'see', 'look', 'looking',
    'record', 'records', 'recorded', 'recording', 'experiment', 'experiments', 'condition', 'conditions',
    'field', 'fields', 'filter', 'filters', 'filtering', 'filtered', 'value', 'values', 'same', 'host', 'hosts',
    'attribute', 'attributes', 'property', 'properties', 'parameter', 'parameters', 'param', 'params',
    'variable', 'variables', 'var', 'key', 'keys', 'entry', 'entries', 'metric', 'metrics', 'tag', 'tags',
    'label', 'labels', 'factor', 'factors', 'item', 'items', 'column', 'columns', 'col', 'setting', 'settings',
    'descriptor', 'descriptors', 'metadata', 'feature', 'features', 'dimension', 'dimensions', 'criterion',
    'criteria', 'constraint', 'constraints', 'clause', 'clauses', 'environment', 'environmental', 'env',
    'name', 'named', 'called', 'identifier', 'spec', 'type', 'kind', 'unit', 'units', 'level', 'levels',
    'data', 'info', 'annotation', 'annotations', 'trait', 'traits', 'marker', 'markers', 'indicator',
    'indicators', 'slot', 'slots', 'channel', 'channels',
    'find', 'finding', 'found', 'list', 'listing', 'listed', 'show', 'showing', 'shown', 'search', 'searching',
    'query', 'querying', 'get', 'getting', 'return', 'returning', 'give', 'giving', 'given', 'take', 'taking',
    'set', 'change', 'changing', 'update', 'updating', 'remove', 'removing', 'drop', 'dropping',
    'add', 'adding', 'keep', 'keeping', 'check', 'checking', 'checked', 'match', 'matching', 'matched',
    'use', 'using', 'used', 'having', 'require', 'requiring', 'required', 'include', 'including', 'included',
    'exclude', 'excluding', 'excluded', 'select', 'selecting', 'selected', 'measure', 'measuring', 'measured',
    'report', 'reporting', 'reported', 'contain', 'containing', 'contains', 'same-record', 'effective',
    'global', 'overall', 'experiment-level', 'record-level', 'measurement', 'measurements', 'under', 'over',
    'above', 'below', 'between', 'within', 'during', 'after', 'before', 'since', 'until', 'exact', 'literal',
    'actual', 'true', 'full', 'complete', 'valid', 'correct', 'right', 'wrong', 'new', 'old', 'first', 'second',
    'third', 'last', 'next', 'previous', 'current', 'target', 'assay', 'total', 'normal', 'typical', 'nominal',
    'observed', 'expected',
})
_OP_GROUP = {'gt': 'lower', 'gte': 'lower', 'lt': 'upper', 'lte': 'upper', 'eq': 'exact', 'contains': 'exact'}


@dataclass(frozen=True)
class MergeSuccess:
    call: TerminalCall
    origin_question: str
    origin_page: SessionObject | None
    requested_field_map: tuple[tuple[str, str], ...]
    bound_target: SessionObject | None = None
    inherited_target: bool = False
    inherited_record_id: bool = False
    from_selection: bool = False
    base_conditions: tuple[Condition, ...] = ()
    base_hosts: tuple[Host, ...] = ()


@dataclass(frozen=True)
class MergeClarify:
    missing_slot: MissingSlot
    reason_code: ClarificationReasonCode
    origin_question: str
    draft_call: TerminalCall | None = None
    missing_target: TargetKind | None = None
    requested_field_map: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class MergeError:
    issues: dict[str, str]


MergeOutcome = MergeSuccess | MergeClarify | MergeError


def normalize_display_column(raw: str) -> str:
    cleaned = raw.strip()
    return _COLUMN_ALIASES.get(cleaned.casefold(), cleaned)


def _dedupe_columns(raw_columns: list[str]) -> list[str]:
    columns: list[str] = []
    seen: set[str] = set()
    for raw in raw_columns:
        col = normalize_display_column(raw)
        key = col.casefold()
        if col and key not in seen:
            seen.add(key)
            columns.append(col)
    return columns


def normalize_display_spec(spec: DisplaySpec) -> DisplaySpec:
    return DisplaySpec(
        format=spec.format,
        columns=_dedupe_columns(spec.columns),
        includeSources=spec.includeSources,
        sourcePlacement=spec.sourcePlacement,
    )


def _patch_display(base: DisplaySpec, patch: DisplayPatch | None) -> DisplaySpec | MergeError:
    base_norm = normalize_display_spec(base)
    if patch is None:
        return base_norm.model_copy(deep=True)
    columns = list(base_norm.columns)
    if patch.setColumns is not None:
        columns = [normalize_display_column(c) for c in patch.setColumns if c.strip()]
    if patch.removeColumns:
        drop = {normalize_display_column(c).casefold() for c in patch.removeColumns if c.strip()}
        columns = [c for c in columns if c.casefold() not in drop]
    if patch.addColumns:
        columns.extend(c for c in patch.addColumns if c.strip())
    deduped = _dedupe_columns(columns)
    if len(deduped) > MAX_DISPLAY_COLUMNS:
        return MergeError({
            'displayPatch': f'Display columns cannot exceed {MAX_DISPLAY_COLUMNS} items.',
        })
    return DisplaySpec(
        format=patch.format if patch.format is not None else base_norm.format,
        columns=deduped,
        includeSources=patch.includeSources if patch.includeSources is not None else base_norm.includeSources,
        sourcePlacement=patch.sourcePlacement if patch.sourcePlacement is not None else base_norm.sourcePlacement,
    )


def normalize_unit(unit: str | None) -> str | None:
    if unit is None:
        return None
    stripped = unit.strip()
    if not stripped:
        return ''
    return _UNIT_MAP.get(stripped.casefold(), stripped)


def requests_exact_host(text: str) -> bool:
    return bool(_EXACT_HOST_CUE.search(text))


def normalize_hosts(hosts: list[Host], origin_text: str) -> list[Host]:
    exact_only = requests_exact_host(origin_text)
    normalized: list[Host] = []
    seen: set[tuple[str, str]] = set()
    for host in hosts:
        raw = host.value.strip()
        match = host.match
        if exact_only:
            value = raw
            match = 'exact'
        else:
            group = HOST_GROUP_ALIASES.get(raw.casefold())
            if group is not None:
                value = group
                match = 'group'
            else:
                value = SPECIES_HOST_ALIASES.get(raw, raw)
        key = (value.casefold(), match)
        if key not in seen:
            seen.add(key)
            normalized.append(Host(value=value, match=match))
    return normalized


def _host_match_keys(raw: str) -> set[str]:
    stripped = raw.strip()
    cf = stripped.casefold()
    keys = {cf}
    species = _SPECIES_HOST_CF.get(cf)
    if species:
        keys.add(species)
    group = HOST_GROUP_ALIASES.get(cf)
    if group:
        keys.add(group.casefold())
    return keys


def _normalize_spaces(text: str) -> str:
    return re.sub(r'\s+', ' ', text).strip()


def detect_truncated_field(raw_field: str, origin_text: str) -> str | None:
    """
    Detect if raw_field is a shortened substring of a longer custom literal field
    in origin_text (quoted span, preceding modifier word, or trailing parenthetical/colon qualifier).
    """
    needle = _normalize_spaces(raw_field)
    if not needle:
        return None
    needle_cf = needle.casefold()
    cleaned_origin = _FORMAT_EXAMPLE_RE.sub(' ', origin_text)

    # 1. Quoted custom field span strictly longer than needle, verified in a condition-field position
    for match in _QUOTED_SPAN.finditer(cleaned_origin):
        span = _normalize_spaces(match.group(1))
        if span.casefold() != needle_cf and re.search(r'(?<![A-Za-z0-9_])' + re.escape(needle) + r'(?![A-Za-z0-9_])', span, re.I):
            if re.search(r'[=<>≥≤≠]', span):
                continue
            before = cleaned_origin[:match.start()]
            after = cleaned_origin[match.end():]
            if _NON_FIELD_QUOTE_BEFORE.search(before):
                continue
            if _FIELD_COMPARISON_AFTER.match(after) or _FIELD_CUE_BEFORE.search(before):
                return span

    # 2. Trailing parenthetical qualifier directly attached to raw_field: e.g. "Medium (rich)"
    paren_pattern = re.compile(
        r'(?<![A-Za-z0-9_])' + re.escape(needle) + r'\s*[\(（][^\)）\r\n]{1,32}[\)）]',
        re.I,
    )
    paren_hit = paren_pattern.search(cleaned_origin)
    if paren_hit:
        span = _normalize_spaces(paren_hit.group(0))
        if span.casefold() != needle_cf:
            return span

    # 3. Trailing colon qualifier followed by an explicit comparison operator: e.g. "Temperature: initial >= 30"
    colon_pattern = re.compile(
        r'(?<![A-Za-z0-9_])' + re.escape(needle) + r'\s*:\s*([A-Za-z][A-Za-z0-9_\- ]{0,24}?)'
        r'(?=\s*(?:>=|<=|!=|==?|[<>≥≤]|等于|大于|小于|高于|低于|包含|\b(?:equals?|above|below|greater|less|contains?)\b))',
        re.I,
    )
    colon_hit = colon_pattern.search(cleaned_origin)
    if colon_hit and colon_hit.group(1).strip():
        return _normalize_spaces(colon_hit.group(0))

    # 4. Preceding English modifier word directly attached to a known short standard field:
    # e.g. "Growth Temperature" truncated to "Temperature", "Culture Medium" truncated to "Medium".
    # Unknown custom identifiers (e.g. "SampleCode", "RackSlot") are exempt so grammatical wrapper
    # nouns like "environment attribute SampleCode" are never prepended.
    if needle.isascii() and ' ' not in needle and needle_cf in _SHORT_STANDARD_FIELDS:
        pre_pattern = re.compile(
            r'\b([A-Za-z][A-Za-z0-9\-]{1,24})\s+' + re.escape(needle) + r'\b',
            re.I,
        )
        for hit in pre_pattern.finditer(cleaned_origin):
            mod = hit.group(1)
            if mod.casefold() in _PRE_STOPWORDS:
                continue
            before = cleaned_origin[:hit.start()]
            after = cleaned_origin[hit.end():]
            if _FIELD_COMPARISON_AFTER.match(after) or _FIELD_CUE_BEFORE.search(before):
                return _normalize_spaces(hit.group(0))
    return None


def field_truncated_feedback(raw_field: str, truncated: str) -> str:
    """Build non-coercive retry feedback asking the model to verify a potentially shortened field name."""
    return (
        f'Condition field "{raw_field}" may have been shortened from "{truncated}" in the user request. '
        f'Check the exact literal field name in the request and keep its complete unmodified name if '
        f'"{truncated}" is a multi-word custom field.'
    )


def _is_literally_locked(raw_field: str, origin_text: str) -> bool:
    for match in re.finditer(re.escape(raw_field), origin_text, re.I):
        before = origin_text[:match.start()]
        if before.endswith(('"', '“', '「', '『', "'", '`')):
            return True
        if _LITERAL_FIELD_LOCK.search(before):
            return True
    return False


def resolve_condition_field(
    raw_field: str,
    origin_text: str,
    base_field_map: dict[str, tuple[str, str]],
) -> tuple[str, str, str | None]:
    """
    Resolve a condition field in strict order:
    1. Inherit canonical casing from base_field_map;
    2. Detect truncation from a longer custom multi-word field;
    3. Map standalone non-literal Chinese aliases via Vocabulary.CHINESE_CONDITION_FIELD_ALIASES;
    4. Pass verbatim otherwise.

    Returns (canonical_field, requested_field, truncation_full_span_or_None).
    """
    cleaned = _normalize_spaces(raw_field)
    key = cleaned.casefold()
    if key in base_field_map:
        canonical, requested = base_field_map[key]
        return canonical, requested, None

    truncated = detect_truncated_field(cleaned, origin_text)
    if truncated is not None:
        return cleaned, cleaned, truncated

    if cleaned in CHINESE_CONDITION_FIELD_ALIASES and not _is_literally_locked(cleaned, origin_text):
        return CHINESE_CONDITION_FIELD_ALIASES[cleaned], cleaned, None

    return cleaned, cleaned, None


def _base_field_lookup(active_task: ActiveTask | None) -> dict[str, tuple[str, str]]:
    if active_task is None or not isinstance(active_task.base_call, ExperimentSearchCall):
        return {}
    req_map = dict(active_task.requested_field_map)
    lookup: dict[str, tuple[str, str]] = {}
    for cond in active_task.base_call.conditions:
        cf = cond.field.casefold()
        req = req_map.get(cf, cond.field)
        lookup[cf] = (cond.field, req)
        lookup[req.casefold()] = (cond.field, req)
    return lookup


def _merge_conditions(
    base_conditions: list[Condition],
    base_req_map: dict[str, str],
    removals: list[ConditionSelector],
    upserts: list[ConditionPatch],
    origin_text: str,
    base_lookup: dict[str, tuple[str, str]],
) -> tuple[list[Condition], dict[str, str], dict[str, str]]:
    """Apply condition removals and direction-grouped upserts while keeping 1:1 requested_field_map."""
    conditions = [cond.model_copy(deep=True) for cond in base_conditions]
    req_map = dict(base_req_map)
    issues: dict[str, str] = {}

    for sel in removals:
        target_field, _, _ = resolve_condition_field(sel.field, origin_text, base_lookup)
        target_cf = target_field.casefold()
        sel_cf = sel.field.strip().casefold()
        conditions = [
            c for c in conditions
            if not (
                (c.field.casefold() in (target_cf, sel_cf) or req_map.get(c.field.casefold(), '').casefold() == sel_cf)
                and (sel.op is None or c.op == sel.op)
            )
        ]

    for patch in upserts:
        canonical, requested, truncated = resolve_condition_field(patch.field, origin_text, base_lookup)
        if truncated is not None:
            issues['field_truncated'] = field_truncated_feedback(patch.field, truncated)
            continue
        cf = canonical.casefold()
        same_field_indices = [idx for idx, item in enumerate(conditions) if item.field.casefold() == cf]
        patch_group = _OP_GROUP.get(patch.op) if patch.op is not None else None
        matched_idx: int | None = None
        if same_field_indices:
            if patch_group is None:
                matched_idx = same_field_indices[0]
            else:
                for idx in same_field_indices:
                    if _OP_GROUP.get(conditions[idx].op) == patch_group:
                        matched_idx = idx
                        break

        if matched_idx is not None:
            prev = conditions[matched_idx]
            new_op = patch.op if patch.op is not None else prev.op
            new_val = patch.value if patch.value is not None else prev.value
            new_unit = normalize_unit(patch.unit) if patch.unit is not None else prev.unit
            new_scope = patch.scope if patch.scope is not None else prev.scope
            conditions[matched_idx] = Condition(
                field=prev.field,
                op=new_op,
                value=new_val,
                unit=new_unit,
                scope=new_scope,
            )
            req_map.setdefault(prev.field.casefold(), requested)
        else:
            if patch.value is None:
                issues['condition'] = f'Condition patch for "{canonical}" requires a value.'
                continue
            # Inherit unit/scope from an existing condition on the same field when adding the opposite bound.
            peer = conditions[same_field_indices[0]] if same_field_indices else None
            new_op = patch.op or 'eq'
            new_unit = normalize_unit(patch.unit) if patch.unit is not None else (peer.unit if peer else None)
            new_scope = patch.scope if patch.scope is not None else (peer.scope if peer else 'record')
            conditions.append(Condition(
                field=canonical,
                op=new_op,
                value=patch.value,
                unit=new_unit,
                scope=new_scope,
            ))
            req_map[cf] = requested

    active_keys = {c.field.casefold() for c in conditions}
    req_map = {k: v for k, v in req_map.items() if k in active_keys}
    return conditions, req_map, issues


def _requested_fields_for(call: TerminalCall, req_map: dict[str, str]) -> tuple[str, ...]:
    if not isinstance(call, ExperimentSearchCall):
        return ()
    return tuple(req_map.get(cond.field.casefold(), cond.field) for cond in call.conditions)


def _switch_association_tool(
    base: PartExperimentsCall | MeasurementsCall,
    target: GroundedTarget,
    rels: Sequence[RelationshipKind],
    result_tool: Literal['part_experiments', 'measurements'],
    result_range: Literal['batch', 'all'] | None,
    updated_display: DisplaySpec,
    confirmation_note: str | None,
) -> TerminalCall:
    if result_tool == 'part_experiments':
        return PartExperimentsCall(
            target=target,
            relationshipKinds=list(rels),
            resultRange=result_range or (base.resultRange if isinstance(base, PartExperimentsCall) else 'all'),
            display=updated_display,
            confirmationNote=confirmation_note,
        )
    return MeasurementsCall(
        target=target,
        relationshipKinds=list(rels),
        display=updated_display,
        confirmationNote=confirmation_note,
    )


def merge_fill_pending_slot(
    action: FillPendingSlotAction,
    active_task: ActiveTask | None,
    message: str,
) -> MergeOutcome:
    if active_task is None or active_task.status != 'awaiting_slot':
        return MergeError({'action': 'No active awaiting_slot task exists. Call a terminal tool or revise_active_query instead.'})
    if active_task.base_call is None:
        return MergeError({'action': 'The pending clarification has no saved baseCall. Emit the complete terminal tool directly.'})

    base = active_task.base_call.model_copy(deep=True)
    combined_question = (active_task.origin_question + '\n' + message).strip() if active_task.origin_question else message
    req_map = dict(active_task.requested_field_map)
    base_lookup = _base_field_lookup(active_task)
    base_conditions = tuple(base.conditions) if isinstance(base, ExperimentSearchCall) else ()
    base_hosts = tuple(base.hosts) if isinstance(base, ExperimentSearchCall) else ()

    # Preserve display strictly unless displayPatch is explicitly supplied.
    updated_display = _patch_display(base.display, action.displayPatch)
    if isinstance(updated_display, MergeError):
        return updated_display

    # Switch between part_experiments and measurements when filling result_kind
    if action.resultTool is not None and isinstance(base, (PartExperimentsCall, MeasurementsCall)):
        target = action.target or base.target
        rels = action.relationshipKinds or base.relationshipKinds
        switched = _switch_association_tool(
            base, target, rels, action.resultTool, action.resultRange, updated_display, action.confirmationNote,
        )
        return MergeSuccess(
            call=switched,
            origin_question=combined_question,
            origin_page=active_task.origin_page,
            requested_field_map=tuple(req_map.items()),
            bound_target=None if action.target is not None else active_task.bound_target,
            inherited_target=action.target is None,
        )

    updates: dict = {'display': updated_display, 'confirmationNote': action.confirmationNote}
    inherited_target = False
    inherited_record = False
    if hasattr(base, 'target'):
        if action.target is not None:
            updates['target'] = action.target
        else:
            inherited_target = True

    if isinstance(base, RecordMeasurementsCall):
        if action.recordId is not None:
            updates['recordId'] = action.recordId.strip()
        else:
            inherited_record = True
    elif isinstance(base, (PartExperimentsCall, MeasurementsCall)):
        if action.relationshipKinds is not None:
            updates['relationshipKinds'] = list(action.relationshipKinds)
        if isinstance(base, PartExperimentsCall) and action.resultRange is not None:
            updates['resultRange'] = action.resultRange
    elif isinstance(base, ExperimentSearchCall):
        if action.resultRange is not None:
            updates['resultRange'] = action.resultRange
        if action.hosts is not None:
            norm_hosts = normalize_hosts(action.hosts, combined_question)
            if len(norm_hosts) > MAX_HOSTS:
                return MergeError({'hosts': f'Hosts cannot exceed {MAX_HOSTS} items.'})
            updates['hosts'] = norm_hosts
        upserts: list[ConditionPatch] = []
        if action.conditionValue is not None:
            chosen_value = action.conditionValue
            if active_task.condition_options and isinstance(chosen_value, str):
                matched = next(
                    (opt for opt in active_task.condition_options if opt.casefold() == chosen_value.strip().casefold()),
                    None,
                )
                if matched is not None:
                    chosen_value = matched
            field_name = action.conditionField or active_task.condition_field
            if not field_name:
                return MergeError({'conditionField': 'Specify which conditionField this supplied value belongs to.'})
            upserts.append(ConditionPatch(
                field=field_name,
                op=action.conditionOp if action.conditionOp is not None else active_task.condition_op,
                value=chosen_value,
                unit=action.conditionUnit,
                scope=action.conditionScope if action.conditionScope is not None else active_task.condition_scope,
            ))
            updates['combination'] = 'and'
        elif action.conditionUnit is not None:
            unit_norm = normalize_unit(action.conditionUnit)
            filled_any = False
            patched_conditions = []
            for cond in base.conditions:
                target_match = (
                    (action.conditionField and cond.field.casefold() == action.conditionField.strip().casefold())
                    or (not action.conditionField and cond.unit is None and isinstance(cond.value, (int, float)))
                )
                if target_match:
                    patched_conditions.append(cond.model_copy(update={'unit': unit_norm}))
                    filled_any = True
                else:
                    patched_conditions.append(cond)
            if not filled_any:
                return MergeError({'conditionUnit': 'No unitless numeric condition matches the supplied conditionUnit.'})
            updates['conditions'] = patched_conditions
        elif action.conditionField is not None:
            canonical, requested, truncated = resolve_condition_field(action.conditionField, combined_question, base_lookup)
            if truncated is not None:
                return MergeError({
                    'field_truncated': field_truncated_feedback(action.conditionField, truncated),
                })
            target_indices: list[int] = []
            if active_task.condition_field:
                cf_old = active_task.condition_field.casefold()
                target_indices = [i for i, c in enumerate(base.conditions) if c.field.casefold() == cf_old]
            if not target_indices:
                distinct_fields = {c.field.casefold() for c in base.conditions}
                if len(distinct_fields) == 1 and base.conditions:
                    target_indices = list(range(len(base.conditions)))
            if not target_indices:
                return MergeError({
                    'conditionField': 'Cannot determine which pending condition field to rename; supply the condition value or removeConditions.',
                })
            renamed_conditions = list(base.conditions)
            for idx in target_indices:
                prev = renamed_conditions[idx]
                renamed_conditions[idx] = prev.model_copy(update={
                    'field': canonical,
                    'op': action.conditionOp if action.conditionOp is not None else prev.op,
                    'scope': action.conditionScope if action.conditionScope is not None else prev.scope,
                })
            active_keys = {c.field.casefold() for c in renamed_conditions}
            req_map = {k: v for k, v in req_map.items() if k in active_keys}
            req_map[canonical.casefold()] = requested
            updates['conditions'] = renamed_conditions

        if upserts or action.removeConditions:
            conditions, req_map, issues = _merge_conditions(
                updates.get('conditions', base.conditions),
                req_map,
                action.removeConditions,
                upserts,
                combined_question,
                base_lookup,
            )
            if issues:
                return MergeError(issues)
            if len(conditions) > MAX_SEARCH_CONDITIONS:
                return MergeClarify('condition', 'conditions_limit', combined_question)
            updates['conditions'] = conditions
    elif isinstance(base, MethodSearchCall) and action.resultRange is not None:
        updates['resultRange'] = action.resultRange

    merged = base.model_copy(update=updates)
    return MergeSuccess(
        call=merged,
        origin_question=combined_question,
        origin_page=active_task.origin_page,
        requested_field_map=tuple(req_map.items()),
        bound_target=None if action.target is not None else active_task.bound_target,
        inherited_target=inherited_target,
        inherited_record_id=inherited_record,
        base_conditions=base_conditions,
        base_hosts=base_hosts,
    )


def merge_revise_active_query(
    action: ReviseActiveQueryAction,
    active_task: ActiveTask | None,
    last_executed_task: ActiveTask | None,
    message: str,
) -> MergeOutcome:
    if action.basis == 'last_executed':
        if (active_task is not None and active_task.status == 'failed'
                and last_executed_task is not None and not _RETURN_LAST_SUCCESS_CUE.search(message)):
            return MergeError({
                'basis': 'An unqualified revision refers to the failed activeTask. Use basis="active" unless the user explicitly returns to the previous successful query.',
            })
        chosen_task = last_executed_task
    else:
        chosen_task = active_task if active_task is not None else last_executed_task

    if chosen_task is None:
        return MergeError({'basis': 'No prior active or executed task exists to revise. Call a terminal tool directly.'})
    if chosen_task.base_call is None:
        return MergeError({
            'basis': 'The failed task has no saved baseCall. Reconstruct the full request from activeTask.originQuestion and call a terminal tool directly.',
        })

    base = chosen_task.base_call.model_copy(deep=True)
    origin_question = (chosen_task.origin_question + '\n' + message).strip() if chosen_task.origin_question else message
    req_map = dict(chosen_task.requested_field_map)
    base_lookup = _base_field_lookup(chosen_task)
    base_conditions = tuple(base.conditions) if isinstance(base, ExperimentSearchCall) else ()
    base_hosts = tuple(base.hosts) if isinstance(base, ExperimentSearchCall) else ()
    updated_display = _patch_display(base.display, action.displayPatch)
    if isinstance(updated_display, MergeError):
        return updated_display

    # Record lookup switching owning experiment without supplying a new recordId -> ask for new record ID.
    if isinstance(base, RecordMeasurementsCall) and action.target is not None and action.recordId is None:
        target_changed = action.target != base.target
        if target_changed:
            draft = RecordMeasurementsCall(target=action.target, recordId=None, display=updated_display)
            return MergeClarify(
                missing_slot='record',
                reason_code='missing_record_in_new_experiment',
                origin_question=origin_question,
                draft_call=draft,
            )

    # Switching tool grain between part_experiments and measurements
    if action.resultTool is not None and isinstance(base, (PartExperimentsCall, MeasurementsCall)):
        target = action.target or base.target
        rels = action.relationshipKinds or base.relationshipKinds
        merged = _switch_association_tool(
            base, target, rels, action.resultTool, action.resultRange, updated_display, action.confirmationNote,
        )
        return MergeSuccess(
            call=merged,
            origin_question=origin_question,
            origin_page=chosen_task.origin_page,
            requested_field_map=tuple(req_map.items()),
            bound_target=None if action.target is not None else chosen_task.bound_target,
            inherited_target=action.target is None,
        )

    updates: dict = {'display': updated_display, 'confirmationNote': action.confirmationNote}
    inherited_target = False
    inherited_record = False
    if hasattr(base, 'target'):
        if action.target is not None:
            updates['target'] = action.target
        else:
            inherited_target = True

    if isinstance(base, RecordMeasurementsCall):
        if action.recordId is not None:
            updates['recordId'] = action.recordId.strip()
        else:
            inherited_record = True
    elif isinstance(base, PartExperimentsCall):
        if action.relationshipKinds is not None:
            updates['relationshipKinds'] = list(action.relationshipKinds)
        if action.resultRange is not None:
            updates['resultRange'] = action.resultRange
    elif isinstance(base, MeasurementsCall):
        if action.relationshipKinds is not None:
            updates['relationshipKinds'] = list(action.relationshipKinds)
    elif isinstance(base, ExperimentMethodCall):
        if action.content is not None:
            updates['content'] = action.content
    elif isinstance(base, ObjectDetailsCall):
        if action.fields is not None:
            updates['fields'] = list(action.fields)
        if action.segment is not None:
            updates['segment'] = action.segment
        if action.recordId is not None:
            updates['recordId'] = action.recordId.strip()
        else:
            inherited_record = base.recordId is not None
    elif isinstance(base, ExperimentSearchCall):
        hosts = [h.model_copy(deep=True) for h in base.hosts]
        if action.setHosts is not None:
            hosts = normalize_hosts(action.setHosts, message)
        if action.replaceHost is not None:
            old_keys = _host_match_keys(action.replaceHost.old)
            new_norm = normalize_hosts([action.replaceHost.new], message)[0]
            replaced = False
            next_hosts: list[Host] = []
            for h in hosts:
                if h.value.casefold() in old_keys:
                    next_hosts.append(new_norm)
                    replaced = True
                else:
                    next_hosts.append(h)
            if not replaced:
                next_hosts.append(new_norm)
            hosts = next_hosts
        if action.removeHosts:
            drop_hosts: set[str] = set()
            for item in action.removeHosts:
                drop_hosts |= _host_match_keys(item)
            hosts = [h for h in hosts if h.value.casefold() not in drop_hosts]
        if action.addHosts:
            hosts = normalize_hosts([*hosts, *action.addHosts], message)
        if len(hosts) > MAX_HOSTS:
            return MergeError({'hosts': f'Hosts cannot exceed {MAX_HOSTS} items.'})
        updates['hosts'] = hosts

        if action.upsertConditions or action.removeConditions:
            conditions, req_map, issues = _merge_conditions(
                base.conditions,
                req_map,
                action.removeConditions,
                action.upsertConditions,
                message,
                base_lookup,
            )
            if issues:
                return MergeError(issues)
            if len(conditions) > MAX_SEARCH_CONDITIONS:
                return MergeClarify('condition', 'conditions_limit', origin_question)
            updates['conditions'] = conditions
        if action.resultRange is not None:
            updates['resultRange'] = action.resultRange
        if action.includeMethods is not None:
            updates['includeMethods'] = action.includeMethods
    elif isinstance(base, MethodSearchCall):
        if action.term is not None:
            updates['term'] = action.term
        if action.match is not None:
            updates['match'] = action.match
        if action.searchIn is not None:
            updates['searchIn'] = action.searchIn
        if action.resultRange is not None:
            updates['resultRange'] = action.resultRange
        if action.page is not None:
            updates['page'] = action.page
    elif isinstance(base, CatalogSearchCall):
        if action.page is not None:
            updates['page'] = action.page

    merged = base.model_copy(update=updates)
    return MergeSuccess(
        call=merged,
        origin_question=origin_question,
        origin_page=chosen_task.origin_page,
        requested_field_map=tuple(req_map.items()),
        bound_target=None if action.target is not None else chosen_task.bound_target,
        inherited_target=inherited_target,
        inherited_record_id=inherited_record,
        base_conditions=base_conditions,
        base_hosts=base_hosts,
    )


def merge_select_candidate(
    action: SelectCandidateAction,
    pending: PendingChoice,
    verified_obj: SessionObject,
    active_task: ActiveTask | None,
    message: str,
) -> MergeOutcome:
    base = pending.terminal_call or (active_task.base_call if active_task is not None else None)
    if base is None:
        return MergeError({'candidateId': 'Pending choice has no saved base call to resume.'})
    call = base.model_copy(deep=True)
    updated_display = _patch_display(call.display, action.displayPatch)
    if isinstance(updated_display, MergeError):
        return updated_display

    if verified_obj['type'] == 'sample':
        bound_target = GroundedTarget(mode='reference', type='sample', source='session', referenceBasis='explicit_previous')
    else:
        bound_target = GroundedTarget(mode='id', type=verified_obj['type'], source='session', id=verified_obj['id'])

    updates: dict = {'display': updated_display, 'confirmationNote': action.confirmationNote}
    if hasattr(call, 'target'):
        updates['target'] = bound_target
    if hasattr(call, 'chooseRelated'):
        updates['chooseRelated'] = None
    if isinstance(call, PartExperimentsCall):
        if action.relationshipKinds is not None:
            updates['relationshipKinds'] = list(action.relationshipKinds)
        if action.resultRange is not None:
            updates['resultRange'] = action.resultRange
    elif isinstance(call, MeasurementsCall):
        if action.relationshipKinds is not None:
            updates['relationshipKinds'] = list(action.relationshipKinds)
    elif isinstance(call, ExperimentMethodCall) and action.content is not None:
        updates['content'] = action.content

    merged = call.model_copy(update=updates)
    origin_question = (pending.question + '\n' + message).strip() if pending.question else message
    return MergeSuccess(
        call=merged,
        origin_question=origin_question,
        origin_page=active_task.origin_page if active_task is not None else None,
        requested_field_map=active_task.requested_field_map if active_task is not None else (),
        bound_target=verified_obj,
        inherited_target=True,
        inherited_record_id=isinstance(merged, RecordMeasurementsCall),
        from_selection=True,
    )


def _adapt_target(target: GroundedTarget, bound_target: SessionObject | None) -> Target:
    if target.type == 'sample' or (bound_target is not None and bound_target['type'] == 'sample'):
        return Target(mode='reference', type='sample', reference='previous')
    if bound_target is not None and bound_target['id'].isascii() and bound_target['id'].isdecimal():
        return Target(mode='id', type=bound_target['type'], id=bound_target['id'])
    if target.mode == 'id':
        return Target(mode='id', type=target.type, id=target.id)
    if target.mode == 'name':
        return Target(mode='name', type=target.type, value=target.value, match=target.match)
    ref_map = {'explicit_page': 'page', 'explicit_previous': 'previous', 'demonstrative': 'demonstrative'}
    return Target(mode='reference', type=target.type, reference=ref_map[target.referenceBasis or 'demonstrative'])


def terminal_to_query_plan(
    call: TerminalCall,
    *,
    bound_target: SessionObject | None = None,
    requested_field_map: tuple[tuple[str, str], ...] = (),
) -> tuple[QueryPlan, tuple[str, ...]]:
    """Deterministically translate a validated TerminalCall to the downstream QueryPlan contract."""
    display = normalize_display_spec(call.display)
    presentation = Presentation(
        format=display.format,
        columns=list(display.columns),
        includeSources=display.includeSources,
        sourcePlacement=display.sourcePlacement,
    )
    req_map = dict(requested_field_map)
    if isinstance(call, PartExperimentsCall):
        action = ObjectAction(
            tool='part_experiments',
            target=_adapt_target(call.target, bound_target),
            relationshipKinds=list(call.relationshipKinds),
            resultRange=call.resultRange,
        )
        return QueryPlan(action=action, presentation=presentation), ()
    if isinstance(call, MeasurementsCall):
        action = ObjectAction(
            tool='measurements',
            target=_adapt_target(call.target, bound_target),
            relationshipKinds=list(call.relationshipKinds),
            chooseRelated=call.chooseRelated,
        )
        return QueryPlan(action=action, presentation=presentation), ()
    if isinstance(call, RecordMeasurementsCall):
        action = ObjectAction(
            tool='record_measurements',
            target=_adapt_target(call.target, bound_target),
            recordId=call.recordId,
        )
        return QueryPlan(action=action, presentation=presentation), ()
    if isinstance(call, ExperimentMethodCall):
        action = ObjectAction(
            tool='experiment_method',
            target=_adapt_target(call.target, bound_target),
            content=call.content,
        )
        return QueryPlan(action=action, presentation=presentation), ()
    if isinstance(call, ObjectDetailsCall):
        action = ObjectAction(
            tool='object_details',
            target=_adapt_target(call.target, bound_target),
            fields=list(call.fields),
            segment=call.segment,
            recordId=call.recordId,
            chooseRelated=call.chooseRelated,
        )
        return QueryPlan(action=action, presentation=presentation), ()
    if isinstance(call, ExperimentSearchCall):
        action = SearchAction(
            tool='experiment_search',
            hosts=[h.model_copy(deep=True) for h in call.hosts],
            conditions=[c.model_copy(deep=True) for c in call.conditions],
            combination=call.combination,
            sameRecord=call.sameRecord,
            resultKind=call.resultKind,
            resultRange=call.resultRange,
            includeMethods=call.includeMethods,
        )
        return QueryPlan(action=action, presentation=presentation), _requested_fields_for(call, req_map)
    if isinstance(call, MethodSearchCall):
        action = MethodAction(
            tool='method_search',
            term=call.term,
            searchIn=call.searchIn,
            match=call.match,
            resultRange=call.resultRange,
            page=call.page,
        )
        return QueryPlan(action=action, presentation=presentation), ()
    assert isinstance(call, CatalogSearchCall)
    action = CatalogAction(
        tool='catalog_search',
        kind=call.entityKind,
        field=call.field,
        operator=call.operator,
        value=call.value,
        page=call.page,
    )
    return QueryPlan(action=action, presentation=presentation), ()
