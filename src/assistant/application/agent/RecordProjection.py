"""Ground the display columns of an exact measurement record."""
import re

from assistant.application.query.QueryPlan import Presentation, QueryPlan
from assistant.application.agent.AssociationIntent import requests_record_listing
from assistant.application.agent.QueryIntent import QUOTED_NAME, display_operand, without_format_examples


_ALIASES: dict[str, tuple[str, ...]] = {
    'recordId': ('record id', 'record identifier', 'record number', '记录号', '记录编号', '记录 ID'),
    'measurementName': ('measurement names', 'measurement name', 'name of the measurement', 'saved measurement', 'measured quantity',
                        'measurement', '测量名称', '测量名', '测量项', '测量'),
    'value': ('values', 'original value', 'saved value', 'stored value', 'unrounded value', 'reading', '测量值', '原始值', '原值', '原数', '读数', '数值', '值'),
    'unit': ('units', 'measurement unit', 'original unit', 'recorded unit', '测量单位', '单位'),
    'source': ('sources', 'source link', 'source links', 'a source link', 'the source link', 'link', '来源链接', '数据来源', '来源',
               '记录出处', '出处', '链接'),
}
RECORD_COLUMNS = frozenset(_ALIASES)
_CANONICAL = {alias.casefold(): name for name, aliases in _ALIASES.items() for alias in (name, *aliases)}
_SEARCH_RECORD_COLUMNS = frozenset(('recordid', 'recordids', 'record ids', 'record identifiers', 'record numbers', *_ALIASES['recordId']))
_PROJECTION_START = re.compile(
    r'\b(?:only\s+)?(?:give|show|list|include|return|report|display|provide|attach|read|retrieve)\s+(?:(?:me|just|only|the|its)\s+)*|'
    r'(?P<after_choice>(?:再|确认后(?:再)?)把\s*(?:那|这|该)(?:条|行)(?:记录(?:的)?)?\s*)|'
    r'(?:请\s*)?(?:只|仅)?(?:列出|列|给出|给我|发给?我|显示|提供|输出|附(?:上)?|(?:我想)?核对)\s*', re.I,
)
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
_ROW_SOURCE_REQUEST = re.compile(
    r'(?<=[，,、])\s*(?:再|并)?附(?:上)?\s*(?:该|这(?:一)?|那(?:一)?)行(?:的)?(?:入口|链接|来源)(?:吗)?\s*$', re.I,
)
_CLAUSE_END = re.compile(r'[。；;？！?!\n]|\.(?=\s|$)')
_NEGATED_PROJECTION = re.compile(r"(?:不要|不用|无需|别|\b(?:never|do\s+not|don['’]t|without)\b)", re.I)
_SEPARATOR = re.compile(r'\s*(?:[,，、]\s*(?:and\b\s*)?|\band\b|和|以及|及)\s*', re.I)
_ONLY_PROJECTION = re.compile(r'只|仅|\b(?:only|just)\b', re.I)
_SOURCE_SUPPLEMENT = re.compile(
    r'\s*(?:(?:请\s*)?(?:另|并)?附(?:上)?\s*(?:来源(?:链接)?|出处|(?:原(?:始)?)?记录链接)|'
    r'(?:please\s+)?(?:also\s+)?(?:attach|add)\s+(?:the\s+)?(?:source|source\s+links?))\s*', re.I,
)
_KEEP_RECORD_PRESENTATION = re.compile(
    r'(?:and\s+)?(?:please\s+)?(?:keep|retain|leave)\s+(?:the\s+)?'
    r'(?:(?:same|original|previous|existing)\s+(?:columns|fields|format)|format|those\s+fields)|'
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
    labels = existing | _CANONICAL
    label_patterns = [re.escape(label) if label != '测量' else r'测量(?=\s*(?:[,，、和及]|以及|给我|列给我|$))'
                      for label in sorted(labels, key=len, reverse=True)]
    column = re.compile(
        '(?:' + '|'.join(label_patterns)
        + r'|(?-i:[A-Z][A-Z0-9]{1,19}))(?![A-Za-z0-9_-])',
        re.I,
    )
    request = QUOTED_NAME.sub(lambda quote: ' ' * len(quote[0]), without_format_examples(wording))
    requests: list[tuple[list[str], bool]] = []
    clauses = [clause for clause in _CLAUSE_END.split(request) if clause.strip()]
    append_source = bool(clauses and _SOURCE_SUPPLEMENT.fullmatch(clauses[-1]))
    after_record = (re.compile(r'(?:测量)?记录(?:号|编号)?\s*' + re.escape(plan.action.recordId) + r'\s*的\s*')
                    if plan.action.recordId else None)
    for clause in clauses[:-1] if append_source else clauses:
        leads = list(_PROJECTION_START.finditer(clause))
        if after_record:
            leads.extend(after_record.finditer(clause))
        for lead in leads:
            if _NEGATED_PROJECTION.search(clause[:lead.start()]):
                continue
            explicit = []
            match = column.match(clause, lead.end())
            while match is not None:
                explicit.append(labels.get(match[0].casefold(), match[0]))
                separator = _SEPARATOR.match(clause, match.end())
                match = column.match(clause, separator.end()) if separator else None
            if explicit and any(item in RECORD_COLUMNS or item.casefold() in existing for item in explicit):
                requests.append((explicit, bool(_ONLY_PROJECTION.search(lead[0]))))
    columns = previous.columns if previous is not None else plan.presentation.columns
    proposed = [labels.get(item.strip().casefold(), item) for item in columns]
    # Multiple directives may include a revision. Only fill from one clear list.
    if len(requests) == 1:
        explicit, exclusive = requests[0]
        keep_columns = (previous is not None and not exclusive
                        and any(keeps_record_presentation(clause) and re.search(r'列|字段|\b(?:columns|fields)\b', clause, re.I)
                                for clause in re.split(r'[,，]|' + _CLAUSE_END.pattern, request)))
        if not keep_columns and (previous is not None or set(proposed) <= set(explicit)):
            proposed = explicit
        else:
            proposed.extend(item for item in explicit if item not in proposed)
    if append_source and proposed:
        proposed.append('source')
    columns = list(dict.fromkeys(proposed))
    if previous is None:
        plan.presentation.columns = columns
    else:
        # The same-experiment correction can request record columns here. Its
        # remaining display settings belong to the successful previous lookup.
        plan.presentation = previous.model_copy(update={'columns': columns})
