"""Ground the display columns of an exact measurement record."""
import re

from assistant.application.query.QueryPlan import Presentation, QueryPlan
from assistant.application.qa.AssociationIntent import requests_record_listing
from assistant.application.qa.QueryIntent import QUOTED_NAME, display_operand, without_format_examples


_ALIASES: dict[str, tuple[str, ...]] = {
    'recordId': ('record id', 'record identifier', 'record number', '完整记录号', '记录号', '记录编号', '记录 ID'),
    'measurementName': ('measurement names', 'measurement name', 'name of the measurement', 'saved measurement', 'measured quantity',
                        'metric name', 'measurement', '指标名称', '指标名', '测量名称', '测量名', '测量项', '测量'),
    'value': ('values', 'original value', 'saved value', 'stored value', 'unrounded value', 'reading', '测量值', '原始值', '原值', '原数', '读数', '数值', '值'),
    'unit': ('units', 'measurement unit', 'original unit', 'raw unit', 'recorded unit', '原始单位', '原单位', '测量单位', '单位'),
    'source': ('sources', 'source link', 'source links', 'a source link', 'the source link', 'link', '来源链接', '数据来源', '来源',
               '记录出处', '出处', '链接'),
}
_EXPERIMENT_COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    'experimentId': ('experiment id', 'experiment number', 'owning experiment', 'parent experiment',
                     '所属实验编号', '所属实验', '实验编号', '实验号'),
    'name': ('experiment name', 'experiment title', '所属实验名称', '实验名称', '实验名'),
}
RECORD_COLUMNS = frozenset(_ALIASES)
RECORD_DISPLAY_COLUMNS = RECORD_COLUMNS | frozenset(_EXPERIMENT_COLUMN_ALIASES)
_CANONICAL = {alias.casefold(): name for name, aliases in _ALIASES.items() for alias in (name, *aliases)}
_DISPLAY_CANONICAL = {
    **_CANONICAL,
    **{alias.casefold(): name for name, aliases in _EXPERIMENT_COLUMN_ALIASES.items() for alias in (name, *aliases)},
}
_SEARCH_RECORD_COLUMNS = frozenset(('recordid', 'recordids', 'record ids', 'record identifiers', 'record numbers', *_ALIASES['recordId']))
_PROJECTION_START = re.compile(
    r'\b(?:only\s+)?(?:give|show|list|include|return|report|display|provide|attach|read|retrieve|add)\s+(?:(?:me|just|only|the|its)\s+)*|'
    r'(?P<after_choice>(?:再|确认后(?:再)?)把\s*(?:那|这|该)(?:条|行)(?:记录(?:的)?)?\s*)|'
    r'(?:请\s*)?(?:(?:只|仅)?(?:列出|列|给出|给我|发给?我|显示|提供|输出|包括|附(?:上)?|(?:我想)?核对)|(?:只|仅)给|(?:再|并)?(?:加上|增加|添上|补上|补充))\s*', re.I,
)
_ADD_PROJECTION = re.compile(r'^(?:请\s*)?(?:(?:再|并)?(?:加上|增加|添上|补上|补充)|\badd\b)', re.I)
_PROJECTION_PREFACE = re.compile(
    r'^\s*(?:(?:现在(?:可以)?|顺便|同时|并且)\s*|(?:(?:can|could|would)\s+you|now|please|also)\s+)+', re.I,
)
_AFTER_CHOICE_TAIL = re.compile(r'\s*(?:给我|列给我)(?:吗)?$')
_READING_REQUEST = re.compile(
    r"^(?:what(?:[’']s|\s+(?:is|was))|(?:I|we)\s+(?:need|want)|"
    r"(?:(?:could|can|would)\s+you\s+)(?:please\s+)?(?:recover|check|read|retrieve|show|give)(?:\s+me)?|"
    r'(?:能否|能不能|可以|能)(?:请)?(?:帮我)?(?:查|核对|核实|查看|读出)|(?:我想|我需要)(?:核对|查看|查阅)?)'
    r'\s*(?:(?:the|its|exact|original)\s+)*', re.I,
)
_SAVED_READING_TAIL = re.compile(r'\s+(?:saved|stored|recorded)$', re.I)
RECORD_FIELD_OWNER = re.compile(
    r'\s+(?:of|for|from|in)\s+(?:the\s+)?(?:(?:original|measurement)\s+)?(?:record|row|entry)(?:\s+(?:ID|number))?\s*[:#]?\s*$',
    re.I,
)
_ROW_SOURCE_REQUEST = re.compile(
    r'(?<=[，,、])\s*(?:再|并)?附(?:上)?\s*(?:该|这(?:一)?|那(?:一)?)行(?:的)?(?:入口|链接|来源)(?:吗)?\s*$', re.I,
)
_CLAUSE_END = re.compile(r'[。；;？！?!\n]|\.(?=\s|$)')
_NEGATED_PROJECTION = re.compile(r"(?:不要|不用|无需|别|不(?:列|显示|返回|展示|需要)|\b(?:never|do\s+not|don['’]t|without)\b)", re.I)
_OMIT_FIELD_PROJECTION = re.compile(
    r"(?:不要|不用|无需|别|去掉|去除|删除|排除|省略|不(?:列|显示|返回|展示|需要)|"
    r"\b(?:never|without|omit(?:ting)?|exclud(?:e|es|ing)|skip(?:ping)?|drop(?:ping)?|"
    r"remov(?:e|es|ing)|hid(?:e|ing)|leave\s+out|"
    r"(?:do\s+not|don['’]t)\s+(?:show|list|give|return|include|display|report|output|need|want)|"
    r"no\s+(?:values?|readings?|units?|sources?|measurements?))\b)",
    re.I,
)
_SEPARATOR = re.compile(r'\s*(?:[,，、]\s*(?:(?:and\b|以及|和|及)\s*)?|\band\b|和|以及|及)\s*', re.I)
_ONLY_PROJECTION = re.compile(
    r'只|仅|限(?:于|定为)|\b(?:only|just|solely|limit(?:ed)?\s+(?:the\s+)?(?:output|columns?|fields?|table)\s+to)\b',
    re.I,
)
_COLUMN_LIMIT = re.compile(
    r'(?:(?:只|仅)(?:列出?|给出?|给我|显示|返回|展示|输出|需要|要|保留)|限(?:于|定为))|'
    r'\b(?:(?:only|just|solely)\s+(?:show|list|give|return|report|display|include|output|keep)|'
    r'(?:show|list|give|return|report|display|include|output|keep)\s+(?:me\s+)?(?:only|just|solely)|'
    r'(?:only|just|solely)\s+(?:the\s+)?(?:(?:original|saved|stored)\s+)?(?:values?|readings?|units?|measurement\s+names?)|'
    r'(?:values?|readings?|units?)\s+only|'
    r'limit(?:ed)?\s+(?:the\s+)?(?:output|columns?|fields?|table)\s+to)\b',
    re.I,
)
_RECORD_ONLY_NOTE = re.compile(
    r'\b(?:have|got|lists?|gives?|shows?|contains?)\s+(?:the\s+)?(?:record|row)\b|手[上头边里]|笔记|手记|工作表|抄录',
    re.I,
)
_COLUMN_INDEX = re.compile(r'presentation\.columns\[([0-9]+)\]')
_SOURCE_SUPPLEMENT = re.compile(
    r'\s*(?:(?:请\s*)?(?:另|并)?附(?:上)?\s*(?:来源(?:链接)?|出处|(?:原(?:始)?)?记录链接)|'
    r'(?:please\s+)?(?:also\s+)?(?:attach|add)\s+(?:the\s+)?(?:source|source\s+links?))\s*', re.I,
)
_KEEP_RECORD_PRESENTATION = re.compile(
    r'(?:and\s+)?(?:please\s+)?(?:keep|retain|leave)\s+(?:the\s+)?'
    r'(?:(?:same|original|previous|existing)\s+(?:columns|fields|format)|'
    r'(?:columns|fields|format)\s+(?:(?:that\s+)?(?:I|we)\s+(?:asked\s+for|requested))|'
    r'format|those\s+(?:columns|fields))|'
    r'(?:(?:各|所有|原有(?:的)?|原来(?:的)?|原)\s*)?(?:列|字段|格式)(?:照旧|不变|仍保持不变)|'
    r'(?:保留|沿用)(?:原(?:来|有)?(?:的)?|同样的)(?:列|字段|格式)|'
    r'(?:请\s*)?按(?:照)?(?:原(?:来|有)?|刚才|上一轮)(?:的)?(?:列|字段|格式)(?:重查|重新查询)',
    re.I,
)
_MATCHED_EXPERIMENT_ROWS = re.compile(
    r'(?:给出|列出?|返回|显示)\s*(?:命中(?:的)?|匹配(?:的)?|符合(?:筛选)?条件的)\s*实验(?!\s*(?:测量)?记录)|'
    r'(?:(?:给(?:出|我)?|列出|返回|显示)\s*|'
    r'^\s*(?:请\s*)?(?:只|仅)要\s*'
    r'(?:(?:宿主(?:全名|全称|名称|标签)?\s*(?:等于|为|是|[=＝])|符合|满足)[^，,、]*?的\s*)?)'
    r'(?:命中(?:的)?|匹配(?:的)?)?实验编号'
    r'\s*(?:[、，,]|和|及)\s*(?:匹配|命中)(?:的)?(?:原(?:始)?)?(?:测量)?记录(?:号|编号)|'
    r'\b(?:one|a)\s+row\s+per\s+experiment\b|'
    r'\b(?:list|show|return|give)\s+(?:the\s+)?(?:matching|matched|qualifying)\s+experiments?\b'
    r'(?!\s+(?:measurement\s+)?records?\b)', re.I,
)
_GROUPED_SOURCE_SUFFIX = re.compile(r'\s*(?:[、，,]|和|及|以及|与)\s*(?:来源(?:链接)?|出处|链接)')
_WRITTEN_COLUMN_SUFFIX = re.compile(r'\s*写在\s*(?:表头|列名)')
_EXPLICIT_COLUMN_SPEC = re.compile(r'(?:表格|表头|列名|列标题|字段|(?:一|该|这|单|保留|显示|展示)列|\b(?:columns?|fields?)\b)', re.I)


def matched_experiment_rows(wording: str) -> bool:
    query = QUOTED_NAME.sub(' ', without_format_examples(wording))
    if requests_record_listing(query):
        return False
    for clause in _CLAUSE_END.split(query):
        for match in _MATCHED_EXPERIMENT_ROWS.finditer(clause):
            prefix = clause[:match.start()]
            suffix = clause[match.end():]
            source = _GROUPED_SOURCE_SUFFIX.match(suffix)
            if source:
                suffix = suffix[source.end():]
            if not (_NEGATED_PROJECTION.search(prefix) or display_operand(prefix, '')
                    or display_operand('', suffix) or _WRITTEN_COLUMN_SUFFIX.match(suffix)):
                return True
    return False


def only_record_projection(wording: str, *, columns: list[str] | None = None, require_field: bool = False) -> bool:
    """Check that the rest of a reply requests columns of the same record."""
    chosen = [_CANONICAL.get(item.casefold(), item) for item in columns] if columns is not None else None
    available = set(chosen or RECORD_COLUMNS)
    has_field = False
    for clause in _CLAUSE_END.split(wording):
        clause = _PROJECTION_PREFACE.sub('', clause.strip()).removesuffix('了').rstrip()
        if not clause:
            continue
        lead = _PROJECTION_START.match(clause)
        labels = clause[lead.end():] if lead else clause
        if lead and lead.lastgroup == 'after_choice':
            labels, count = _AFTER_CHOICE_TAIL.subn('', labels)
            if count != 1:
                return False
        requested = [_CANONICAL.get(label.strip().casefold()) for label in _SEPARATOR.split(labels)]
        if _SOURCE_SUPPLEMENT.fullmatch(clause):
            requested = ['source']
        if not set(requested) <= available:
            return False
        if chosen is not None and lead and _ONLY_PROJECTION.search(lead[0]) and requested != chosen:
            return False
        has_field = True
    return has_field or not require_field


def record_reading_request(wording: str, *, columns: list[str]) -> bool:
    """Check an affirmative request whose requested subjects are record fields."""
    lead = _READING_REQUEST.match(wording)
    if not lead:
        return False
    labels = _SAVED_READING_TAIL.sub('', wording[lead.end():]).rstrip()
    labels = _ROW_SOURCE_REQUEST.sub('来源', labels)
    return only_record_projection(labels, columns=columns, require_field=True)


def record_operand(clause: str, identity: str) -> re.Match[str] | None:
    """Locate a complete record identifier token inside one clause."""
    return re.search(r'(?<![A-Za-z0-9_.|+/-])' + re.escape(identity) + r'(?![A-Za-z0-9_.|+/-])', clause)


def keeps_record_presentation(phrase: str) -> bool:
    """Recognize a display-only instruction to retain the earlier columns or format."""
    return bool(_KEEP_RECORD_PRESENTATION.fullmatch(phrase.strip(' \t\r\n.。')))


def record_projection(plan: QueryPlan, wording: str, *, previous: Presentation | None = None) -> None:
    """Ground record columns for exact lookups and grouped experiment results."""
    if plan.action.tool == 'experiment_search' and matched_experiment_rows(wording):
        columns = ('matchingRecords' if column.strip().casefold() in _SEARCH_RECORD_COLUMNS else column
                   for column in plan.presentation.columns)
        plan.presentation.columns = list(dict.fromkeys(columns))
        return
    if plan.action.tool != 'record_measurements':
        return
    existing = {column.strip().casefold(): column for column in plan.presentation.columns if column.strip()}
    labels = existing | _DISPLAY_CANONICAL
    label_patterns = [re.escape(label) if label != '测量' else r'测量(?=\s*(?:[,，、和及]|以及|给我|列给我|$))'
                      for label in sorted(labels, key=len, reverse=True)]
    known_column = re.compile('(?:' + '|'.join(label_patterns) + r')(?![A-Za-z0-9_-])', re.I)
    column = re.compile(
        '(?:' + '|'.join(label_patterns)
        + r'|(?-i:[A-Z][A-Z0-9]{1,19}))(?![A-Za-z0-9_-])',
        re.I,
    )
    request = QUOTED_NAME.sub(lambda quote: ' ' * len(quote[0]), without_format_examples(wording))
    requests: list[tuple[list[str], bool, bool]] = []
    clauses = [clause for clause in _CLAUSE_END.split(request) if clause.strip()]
    append_source = bool(clauses and _SOURCE_SUPPLEMENT.fullmatch(clauses[-1]))
    after_record = (re.compile(r'(?:测量)?记录(?:号|编号)?\s*' + re.escape(plan.action.recordId) + r'\s*的\s*')
                    if plan.action.recordId else None)
    for clause in clauses[:-1] if append_source else clauses:
        leads = list(_PROJECTION_START.finditer(clause))
        if after_record:
            leads.extend(after_record.finditer(clause))
        for lead in leads:
            local_prefix = clause[:lead.start()].rsplit('，', 1)[-1].rsplit(',', 1)[-1]
            if _OMIT_FIELD_PROJECTION.search(local_prefix):
                continue
            explicit = []
            match = column.match(clause, lead.end())
            while match is not None:
                explicit.append(labels.get(match[0].casefold(), match[0]))
                separator = _SEPARATOR.match(clause, match.end())
                match = column.match(clause, separator.end()) if separator else None
            if explicit and any(item in RECORD_DISPLAY_COLUMNS or item.casefold() in existing for item in explicit):
                requests.append((explicit, bool(_ONLY_PROJECTION.search(lead[0])), bool(_ADD_PROJECTION.match(lead[0]))))
    columns = previous.columns if previous is not None else plan.presentation.columns
    proposed = list(dict.fromkeys(labels.get(item.strip().casefold(), item) for item in columns))
    negated_column = any(
        _OMIT_FIELD_PROJECTION.search(segment) and known_column.search(segment)
        for clause in clauses for segment in re.split(r'[，,]', clause)
    )
    # Multiple directives may include a revision. Only fill from one clear list.
    if len(requests) == 1:
        explicit, exclusive, additive = requests[0]
        keep_columns = (previous is not None and not exclusive
                        and any(keeps_record_presentation(clause) and re.search(r'列|字段|\b(?:columns|fields)\b', clause, re.I)
                                for clause in re.split(r'[,，]|' + _CLAUSE_END.pattern, request)))
        if additive and previous is not None and not exclusive:
            proposed.extend(item for item in explicit if item not in proposed)
        elif not keep_columns and (previous is not None or set(proposed) <= set(explicit)):
            proposed = list(dict.fromkeys(explicit))
        elif not negated_column:
            proposed.extend(item for item in explicit if item not in proposed)
    if append_source and proposed and 'source' not in proposed:
        proposed.append('source')
    restricted_columns = (
        negated_column
        or any(exclusive for _, exclusive, _ in requests)
        or any(
            _COLUMN_LIMIT.search(clause)
            or (
                _ONLY_PROJECTION.search(clause)
                and known_column.search(clause)
                and not _RECORD_ONLY_NOTE.search(clause)
                and not (plan.action.recordId and record_operand(clause, plan.action.recordId))
                and not re.search(r'(?:只|仅)有', clause)
            )
            for clause in clauses
        )
    )
    if (previous is None and proposed and set(proposed) <= RECORD_DISPLAY_COLUMNS and plan.action.recordId
            and not restricted_columns):
        raw_clauses = [clause for clause in _CLAUSE_END.split(without_format_examples(wording)) if clause.strip()]
        for clause in raw_clauses:
            hit = record_operand(clause, plan.action.recordId)
            if hit is None:
                continue
            lead_prefix = clause[:hit.start()].rstrip(' \t「『“"《‘\'`')
            lead_owner = RECORD_FIELD_OWNER.search(lead_prefix)
            if lead_owner is None:
                continue
            head = lead_prefix[:lead_owner.start()].strip()
            reading = _READING_REQUEST.match(head)
            if reading is None:
                continue
            raw_labels = _SAVED_READING_TAIL.sub('', head[reading.end():]).rstrip()
            fields = [_CANONICAL.get(label.strip().casefold()) for label in _SEPARATOR.split(raw_labels)]
            if fields and all(item in RECORD_COLUMNS for item in fields):
                missing = list(dict.fromkeys(item for item in fields if item not in proposed))
                if missing:
                    insert_at = proposed.index('measurementName') + 1 if 'measurementName' in proposed else 0
                    proposed[insert_at:insert_at] = missing
                    shift = len(missing)
                    for item in plan.requirements:
                        indexed = _COLUMN_INDEX.fullmatch(item.path)
                        if indexed and int(indexed[1]) >= insert_at:
                            item.path = f'presentation.columns[{int(indexed[1]) + shift}]'
    columns = list(dict.fromkeys(proposed))
    if (previous is None and plan.presentation.format == 'default' and columns == ['value']
            and not restricted_columns and not _EXPLICIT_COLUMN_SPEC.search(request)):
        columns = []
    if previous is None:
        plan.presentation.columns = columns
    else:
        # The same-experiment correction can request record columns here. Its
        # remaining display settings belong to the successful previous lookup.
        plan.presentation = previous.model_copy(update={'columns': columns})
