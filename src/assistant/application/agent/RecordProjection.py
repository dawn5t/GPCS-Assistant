"""Ground the display columns of an exact measurement record."""
import re

from assistant.application.Query import QueryPlan
from assistant.application.agent.QueryIntent import QUOTED_NAME, without_format_examples


_ALIASES: dict[str, tuple[str, ...]] = {
    'recordId': ('record id', 'record identifier', 'record number', '记录号', '记录编号', '记录 ID'),
    'measurementName': ('measurement names', 'measurement name', 'name of the measurement', '测量名称', '测量名'),
    'value': ('values', 'original value', 'saved value', 'stored value', 'unrounded value', '测量值', '原始值', '原值', '数值', '值'),
    'unit': ('units', 'measurement unit', '测量单位', '单位'),
    'source': ('sources', 'source link', 'source links', '来源链接', '数据来源', '来源'),
}
RECORD_COLUMNS = frozenset(_ALIASES)
_CANONICAL = {alias.casefold(): name for name, aliases in _ALIASES.items() for alias in (name, *aliases)}
_PROJECTION_START = re.compile(
    r'\b(?:give|show|list|include|return|report|display|provide|attach)\s+(?:(?:me|just|only|the)\s+)*|'
    r'(?:请\s*)?(?:只|仅)?(?:列出|列|给出|显示|提供|输出|附(?:上)?)\s*', re.I,
)
_CLAUSE_END = re.compile(r'[。；;？！?!\n]|\.(?=\s|$)')
_NEGATED_PROJECTION = re.compile(r"(?:不要|不用|无需|别|\b(?:never|do\s+not|don['’]t|without)\b)", re.I)
_SEPARATOR = re.compile(r'\s*(?:[,，、]\s*(?:and\b\s*)?|\band\b|和|以及|及)\s*', re.I)
_SOURCE_SUPPLEMENT = re.compile(
    r'\s*(?:(?:请\s*)?(?:另|并)?附(?:上)?\s*(?:来源|来源链接)|'
    r'(?:please\s+)?(?:also\s+)?(?:attach|add)\s+(?:the\s+)?(?:source|source\s+links?))\s*', re.I,
)


def record_projection(plan: QueryPlan, wording: str) -> None:
    """Use canonical fields and keep the order of an explicit list of record columns."""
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
    for clause in clauses[:-1] if append_source else clauses:
        for lead in _PROJECTION_START.finditer(clause):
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
