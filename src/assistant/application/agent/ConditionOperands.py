"""Locate the complete condition operand in the original query text."""

import re
from decimal import Decimal

from assistant.application.agent.QueryIntent import QUOTED_NAME
from assistant.application.query.QueryPlan import Condition


_NUMBER = re.compile(r'[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?')
_PREDICATE_END = re.compile(
    r'\s*(?:$|[，、。；？！,;?!）)\]]|\.(?![0-9A-Za-z])|'
    r'(?:吧|即可|就行)\s*(?=$|[，、。；？！,;?!]|\.(?![0-9A-Za-z]))|'
    r'的(?:同一|所有|全部|实验|记录|数据集)|(?:且|并且|和|及|或)|'
    r'\b(?:and|or|on|in|for|with|please)\b)', re.I,
)
_UNIT_ALIASES = {'C': ('摄氏度', '°C'), 'h': ('小时',), 'min': ('分钟',)}


def predicate_ends_at(text: str, index: int) -> bool:
    return _PREDICATE_END.match(text, index) is not None


def value_span(condition: Condition, text: str, start: int) -> tuple[int, int] | None:
    """Return the half-open value span, excluding any quotes or verified unit."""
    if isinstance(condition.value, str):
        quote = QUOTED_NAME.match(text, start)
        if quote:
            return (start + 1, quote.end() - 1) if quote[0][1:-1] == condition.value else None
        end = start + len(condition.value)
        if condition.value and text.startswith(condition.value, start) and predicate_ends_at(text, end):
            return start, end
        return None
    number = _NUMBER.match(text, start)
    if not number or Decimal(number[0]) != Decimal(str(condition.value)):
        return None
    if condition.unit:
        units = (condition.unit, *_UNIT_ALIASES.get(condition.unit, ()))
        unit = re.compile(r'\s*(?:' + '|'.join(map(re.escape, units)) + ')').match(text, number.end())
        if unit is None or not predicate_ends_at(text, unit.end()):
            return None
    elif not predicate_ends_at(text, number.end()):
        return None
    return number.span()


def unit_matches(unit: str | None, quote: str) -> bool:
    return unit is not None and quote.strip() in (unit, *_UNIT_ALIASES.get(unit, ()))
