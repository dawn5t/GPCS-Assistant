"""Parse bounded experiment discovery separately from single-object intent."""
import re
from dataclasses import dataclass, field
from typing import Literal

from assistant.application.agent.QueryIntent import (
    MIXED_GREETING, NAME_END, QUOTED_NAME, METHOD_ENTITY, EXPERIMENT_ENTITY,
    OVERALL, numbered_mentions, quoted_value,
)


@dataclass(frozen=True)
class SearchCondition:
    field: str
    operator: Literal['=', '#', '>=', '<=', '>', '<']
    value: str | float
    scope: Literal['experiment', 'record', 'effective'] = 'effective'
    unit: str | None = None


@dataclass(frozen=True)
class ExperimentSearch:
    hosts: list[str] = field(default_factory=list)
    conditions: list[SearchCondition] = field(default_factory=list)
    methods: bool = False


HOST_TEXT = r'酿酒酵母|酵母|大肠杆菌|Saccharomyces(?:\s+cerevisiae)?|S\.\s*cerevisiae|yeast|Escherichia\s+coli|E\.\s*coli'

KNOWN_HOST = re.compile(rf'(?:{HOST_TEXT})(?=\s|的|宿主|实验|[,，。?？]|$)', re.I)

NAMED_HOST = re.compile(
    r'(?:宿主(?:是|为|[:：=])|host\s*(?:is|[:=]))\s*'
    r'(?P<value>.+?)(?=\s*的\s*(?:所有)?实验|\s*[,，。?？]|\s*\bexperiments?\b|$)', re.I,
)

CONDITION_CLAUSE = re.compile(
    r'(?:条件\s*)?(?P<field>培养基|菌株|温度|培养时间|时间|\b(?:medium|strain|temperature|time|pH)\b)\s*'
    r'(?P<op>含有|包含|含|至少|至多|大于|小于|高于|低于|不低于|不高于|>=|<=|[=#<>＝＞＜]|是|为|\bis\b|\bcontains\b)'
    r'\s*(?P<value>.+?)(?=\s*的\s*(?:所有)?实验|\s*[,，。?？]|$)', re.I,
)

CUSTOM_CONDITION = re.compile(
    r'条件\s*(?P<field>[^=<>#,，]{1,60}?)\s*(?P<op>>=|<=|[=#<>])\s*'
    r'(?P<value>.+?)(?=\s*的\s*(?:所有)?实验|\s*[,，。?？]|$)', re.I,
)

CONDITION_FIELD = {'培养基': 'Medium', '菌株': 'Strain', '温度': 'Temperature', '时间': 'Time',
                   '培养时间': 'Time', 'medium': 'Medium', 'strain': 'Strain', 'temperature': 'Temperature',
                   'time': 'Time', 'ph': 'pH'}

CONDITION_OP = {'含有': '#', '包含': '#', '含': '#', 'contains': '#', '至少': '>=', '不低于': '>=',
                '至多': '<=', '不高于': '<=', '大于': '>', '高于': '>', '小于': '<', '低于': '<',
                '是': '=', '为': '=', 'is': '=', '＝': '=', '＞': '>', '＜': '<'}

NUMERIC_CONDITION = re.compile(r'([+-]?(?:\d+(?:\.\d*)?|\.\d+))(?:\s*([A-Za-zµμ°%][A-Za-z0-9µμ°/%^-]*|小时|分钟|摄氏度))?')

def analyze_experiment_search(question: str) -> ExperimentSearch | None:
    text = MIXED_GREETING.sub('', question).strip(NAME_END)
    masked = QUOTED_NAME.sub(' ', text)
    has_methods = re.search(METHOD_ENTITY, masked, re.I) is not None
    if not EXPERIMENT_ENTITY.search(masked) and not ('宿主' in masked and has_methods):
        return None
    if numbered_mentions(text):
        return None
    if re.search(r'(?:^|\s)(?:或|or)(?:\s|$)|并且|同时满足|\band\b', masked, re.I):
        raise ValueError('请先给出一项要筛选的实验条件。')
    clauses = list(CONDITION_CLAUSE.finditer(text))
    custom = list(CUSTOM_CONDITION.finditer(text)) if not clauses else []
    host = NAMED_HOST.search(text)
    known = KNOWN_HOST.search(masked)
    has_host = host is not None or (known is not None and ('宿主' in masked or has_methods
                or re.search(r'(?:酵母|yeast)\s*(?:的)?\s*(?:实验|experiments?)', masked, re.I)))
    if len(clauses or custom) > 1 or (has_host and (clauses or custom)):
        raise ValueError('请先给出一项要筛选的实验条件。')
    if has_host:
        value = host['value'] if host else known[0]
        return ExperimentSearch(hosts=[_search_value(value)], methods=has_methods)
    if match := next(iter(clauses or custom), None):
        field = match['field'].strip()
        field = CONDITION_FIELD.get(field.casefold(), field)
        operator = CONDITION_OP.get(match['op'].casefold(), match['op'])
        value = _search_value(match['value'])
        if any(mark in value for mark in ('并且', '并且', '同时', '且', ' 或 ', ' and ', ' or ')):
            raise ValueError('请先给出一项要筛选的实验条件。')
        numeric = NUMERIC_CONDITION.fullmatch(value)
        unit = numeric[2] if numeric and numeric[2] else None
        if numeric and unit is None and field.casefold() in ('temperature', 'time'):
            raise ValueError('请给出该数值条件的记录单位，例如温度 30 C 或时间 5 h。')
        if unit:
            value = numeric[1]
        if operator in ('>=', '<=', '>', '<') and not numeric:
            raise ValueError('数值条件需要给出具体数值和适用单位。')
        scope = 'experiment' if OVERALL.search(masked) else 'record' if '记录条件' in masked else 'effective'
        return ExperimentSearch(conditions=[SearchCondition(field=field, operator=operator, value=float(value) if numeric else value, scope=scope, unit=unit)], methods=has_methods)
    if re.search(r'实验条件\s*(?:是|为)|conditions?\s+(?:is|are)', masked, re.I):
        raise ValueError('请说明要查的是宿主、菌株、培养基，还是其他具体实验条件。')
    return None

def _search_value(value: str) -> str:
    value = value.strip(NAME_END)
    quoted = QUOTED_NAME.fullmatch(value)
    value = quoted_value(quoted) if quoted else value
    if not value or len(value) > 100:
        raise ValueError('请给出 100 字以内的筛选值。')
    return value
