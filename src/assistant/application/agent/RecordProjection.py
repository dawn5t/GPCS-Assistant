"""Ground the display columns of an exact measurement record."""
import re

from assistant.application.Query import QueryPlan
from assistant.application.agent.AssociationIntent import requests_record_listing
from assistant.application.agent.QueryIntent import QUOTED_NAME, without_format_examples


_ALIASES: dict[str, tuple[str, ...]] = {
    'recordId': ('record id', 'record identifier', 'record number', '记录号', '记录编号', '记录 ID'),
    'measurementName': ('measurement names', 'measurement name', 'name of the measurement', 'measurement', '测量名称', '测量名', '测量项'),
    'value': ('values', 'original value', 'saved value', 'stored value', 'unrounded value', 'reading', '测量值', '原始值', '原值', '原数', '读数', '数值', '值'),
    'unit': ('units', 'measurement unit', '测量单位', '单位'),
    'source': ('sources', 'source link', 'source links', 'link', '来源链接', '数据来源', '来源', '记录出处', '出处', '链接'),
}
RECORD_COLUMNS = frozenset(_ALIASES)
_CANONICAL = {alias.casefold(): name for name, aliases in _ALIASES.items() for alias in (name, *aliases)}
_SEARCH_RECORD_COLUMNS = frozenset(('recordid', 'recordids', 'record ids', 'record identifiers', 'record numbers', *_ALIASES['recordId']))
_PROJECTION_START = re.compile(
    r'\b(?:only\s+)?(?:give|show|list|include|return|report|display|provide|attach|read|retrieve)\s+(?:(?:me|just|only|the|its)\s+)*|'
    r'(?:请\s*)?(?:只|仅)?(?:列出|列|给出|给我|发给?我|显示|提供|输出|附(?:上)?|(?:我想)?核对)\s*', re.I,
)
_PROJECTION_PREFACE = re.compile(r'^\s*(?:(?:现在(?:可以)?|顺便|同时|并且)\s*|(?:now|please|also)\s+)+', re.I)
_CLAUSE_END = re.compile(r'[。；;？！?!\n]|\.(?=\s|$)')
_NEGATED_PROJECTION = re.compile(r"(?:不要|不用|无需|别|\b(?:never|do\s+not|don['’]t|without)\b)", re.I)
_SEPARATOR = re.compile(r'\s*(?:[,，、]\s*(?:and\b\s*)?|\band\b|和|以及|及)\s*', re.I)
_ONLY_PROJECTION = re.compile(r'只|仅|\bonly\b', re.I)
_SOURCE_SUPPLEMENT = re.compile(
    r'\s*(?:(?:请\s*)?(?:另|并)?附(?:上)?\s*(?:来源|来源链接)|'
    r'(?:please\s+)?(?:also\s+)?(?:attach|add)\s+(?:the\s+)?(?:source|source\s+links?))\s*', re.I,
)
_MATCHED_EXPERIMENT_ROWS = re.compile(
    r'(?:给出|列出?|返回|显示)\s*(?:命中(?:的)?|匹配(?:的)?|符合(?:筛选)?条件的)\s*实验(?!\s*(?:测量)?记录)|'
    r'(?:给(?:出|我)?|列出|返回|显示)\s*(?:命中(?:的)?|匹配(?:的)?)?实验编号'
    r'\s*(?:[、，,]|和|及)\s*(?:匹配|命中)(?:的)?(?:测量)?记录(?:号|编号)|'
    r'\b(?:one|a)\s+row\s+per\s+experiment\b|'
    r'\b(?:list|show|return|give)\s+(?:the\s+)?(?:matching|matched|qualifying)\s+experiments?\b'
    r'(?!\s+(?:measurement\s+)?records?\b)', re.I,
)


def matched_experiment_rows(wording: str) -> bool:
    query = QUOTED_NAME.sub(' ', without_format_examples(wording))
    if requests_record_listing(query):
        return False
    return any((match := _MATCHED_EXPERIMENT_ROWS.search(clause))
               and not _NEGATED_PROJECTION.search(clause[:match.start()]) for clause in _CLAUSE_END.split(query))


def only_record_projection(wording: str, *, columns: list[str] | None = None) -> bool:
    """Check that the rest of a reply requests columns of the same record."""
    chosen = [_CANONICAL.get(item.casefold(), item) for item in columns] if columns is not None else None
    available = set(chosen or RECORD_COLUMNS)
    for clause in _CLAUSE_END.split(wording):
        clause = _PROJECTION_PREFACE.sub('', clause.strip()).removesuffix('了').rstrip()
        if not clause:
            continue
        lead = _PROJECTION_START.match(clause)
        labels = clause[lead.end():] if lead else clause
        requested = [_CANONICAL.get(label.strip().casefold()) for label in _SEPARATOR.split(labels)]
        if _SOURCE_SUPPLEMENT.fullmatch(clause):
            requested = ['source']
        if not set(requested) <= available:
            return False
        if chosen is not None and lead and _ONLY_PROJECTION.search(lead[0]) and requested != chosen:
            return False
    return True


def record_projection(plan: QueryPlan, wording: str) -> None:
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
    column = re.compile(
        '(?:' + '|'.join(re.escape(label) for label in sorted(labels, key=len, reverse=True))
        + r'|(?-i:[A-Z][A-Z0-9]{1,19}))(?![A-Za-z0-9_-])',
        re.I,
    )
    request = QUOTED_NAME.sub(lambda quote: ' ' * len(quote[0]), without_format_examples(wording))
    requests: list[list[str]] = []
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
                requests.append(explicit)
    proposed = [labels.get(item.strip().casefold(), item) for item in plan.presentation.columns]
    # Multiple directives may include a revision. Only fill from one clear list.
    if len(requests) == 1:
        explicit = requests[0]
        if set(proposed) <= set(explicit):
            proposed = explicit
        else:
            proposed.extend(item for item in explicit if item not in proposed)
    if append_source and proposed:
        proposed.append('source')
    plan.presentation.columns = list(dict.fromkeys(proposed))
