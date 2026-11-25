"""Verify the field, comparison and value of explicitly stated conditions."""
import re
from dataclasses import dataclass
from decimal import Decimal

from assistant.application.Query import Condition, DialogueAction, QueryPlan, SearchAction
from assistant.application.agent.QueryIntent import QUOTED_NAME, without_format_examples


FIELD_ALIASES: dict[str, str] = {'培养基': 'Medium'}

# These descriptions were already supported for the two numeric fields.
_FIELD_DESCRIPTIONS = {'温度': 'Temperature', '时间': 'Time'}
_CONDITION_NAMES = {'Condition', *FIELD_ALIASES, *FIELD_ALIASES.values(), *_FIELD_DESCRIPTIONS, *_FIELD_DESCRIPTIONS.values()}
_FIELD_LABEL = re.compile(r'(?:条件(?:字段)?|\bcondition(?:\s+field)?)\s*$', re.I)
_LITERAL_FIELD = re.compile(
    r'(?:字面字段(?:名|名称)?|字段名(?:称)?|(?:literal|exact|actual)\s+field(?:\s+name)?)'
    r'\s*(?:(?:就是|是|叫|为|\bis\b|[:：])\s*)?$', re.I,
)
_COMPARISON = re.compile(
    r'\s*(?:(?:[，,]\s*)?(?:且\s*)?(?:其|它的|该字段的?)?\s*(?:的值|值)\s*|'
    r'(?:with\s+)?(?:a\s+|its\s+)?value\s+)?'
    r'(?:(?P<gte>>=|≥|大于等于|至少|\bat\s+least\b|\bgreater\s+than\s+or\s+equal\s+to\b)|'
    r'(?P<lte><=|≤|小于等于|至多|\bat\s+most\b|\bless\s+than\s+or\s+equal\s+to\b)|'
    r'(?P<gt>>|大于|高于|超过|\bgreater\s+than\b|\babove\b)|'
    r'(?P<lt><|小于|低于|\bless\s+than\b|\bbelow\b)|'
    r'(?P<contains>#|包含|含有|\bcontains?\b)|'
    r'(?P<eq>==?|＝|(?:(?:精确|严格|恰好)\s*)?等于|恰好是|为|是|'
    r'\bis(?:\s+(?:exactly\s+)?equal\s+to)?\b|\b(?:exactly\s+)?equals?(?:\s+to)?\b|'
    r'\b(?:with\s+)?(?:a\s+)?value\s+of\b))\s*', re.I,
)
_NUMBER = re.compile(r'[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?')
_PREDICATE_END = re.compile(
    r'\s*(?:$|[，、。；？！,;?!）)\]]|\.(?![0-9A-Za-z])|'
    r'的(?:同一|所有|全部|实验|记录|数据集)|(?:且|并且|和|及|或)|'
    r'\b(?:and|or|on|in|for|with|please)\b)', re.I,
)
_UNIT_ALIASES = {'C': ('摄氏度', '°C'), 'h': ('小时',), 'min': ('分钟',)}
_FIELD_SCOPES = {
    'experiment': re.compile(r'(?:整体|全局)\s*(?:的\s*)?(?:条件\s*)?$|\b(?:global|overall)\s+(?:condition\s+)?$', re.I),
    'record': re.compile(r'记录(?:内|里|中|的)?\s*(?:的\s*)?(?:条件\s*)?$|\brecord(?:\s+condition)?\s*$', re.I),
    'effective': re.compile(r'有效(?:条件)?\s*$|\beffective(?:\s+condition)?\s*$', re.I),
}
_SAME_RECORD = re.compile(r'同一(?:条)?(?:测量)?记录|\bsame\s+(?:measurement\s+)?record\b', re.I)
_CLAUSE_END = re.compile(r'[，、。；？！,;?!\r\n]|(?:并且|以及|并|且|或)|\b(?:and|or|but)\b', re.I)
_COLUMN_LABEL = re.compile(r'(?:列名|表头|展示列|输出字段|\b(?:column|header)(?:\s+name)?)\s*[:：]?\s*$', re.I)
_DISPLAY_SUFFIX = re.compile(r'\s*(?:这一列|这列|的列名|字段名|(?:column|header|values?)\b)', re.I)
_SET_VALUE = re.compile(r'\s*(?:(?:改|换|替换|设置)(?:成|为|用)|(?:set|change|switch)(?:\s+it)?\s+to)\s*', re.I)
_BARE_VALUE = re.compile(r'\s*([A-Za-z0-9][A-Za-z0-9_.+-]*[A-Za-z0-9_+-]|[A-Za-z0-9])')
_NEGATED = re.compile(r'不(?:是|为|等于|含)|排除|除外|\b(?:not|except|exclude)\b|[!≠]=?', re.I)


@dataclass(frozen=True)
class ConditionMention:
    requested: str
    field: str
    op: str | None
    value_start: int
    scope: str | None
    scope_text: str | None
    explicit: bool
    needs_review: bool
    comparison_text: str
    value_update: bool


def _spoken_operand(message: str, unquoted: str, field_end: int) -> tuple[int, str | None, str] | None:
    """Identify a literal operand without requiring a fixed connecting phrase."""
    if _DISPLAY_SUFFIX.match(unquoted, field_end):
        return None
    boundary = _CLAUSE_END.search(unquoted, field_end)
    clause_end = boundary.start() if boundary else len(message)
    assignment = _SET_VALUE.match(message, field_end, clause_end)
    if assignment and assignment.end() < clause_end:
        return assignment.end(), 'eq', ''
    token = _BARE_VALUE.match(message, field_end, clause_end)
    if token and _PREDICATE_END.match(message, token.end()):
        value_start = token.start(1)
    else:
        value = QUOTED_NAME.search(message, field_end, clause_end)
        if not value:
            return None
        value_start = value.start()
    wording = message[field_end:value_start]
    if _NEGATED.search(wording):
        return value_start, 'unsupported', ''
    comparisons = list(_COMPARISON.finditer(wording))
    if comparisons:
        return value_start, comparisons[-1].lastgroup, ''
    if not wording.strip(' \t:：') or _SET_VALUE.fullmatch(wording):
        return value_start, 'eq', ''
    return value_start, None, wording.strip()


def _condition_mentions(message: str, planned: list[Condition]) -> list[ConditionMention]:
    message = without_format_examples(message)
    names = sorted(_CONDITION_NAMES | {condition.field for condition in planned}, key=len, reverse=True)
    planned_names = {name.casefold() for name in names}
    alternatives = '|'.join(re.escape(name) for name in names)
    candidates = re.compile(
        rf'(?<![A-Za-z0-9_.-])(?:{alternatives}|[A-Za-z][A-Za-z0-9_.-]*)(?![A-Za-z0-9_.-])',
        re.I,
    )
    unquoted = QUOTED_NAME.sub(lambda quote: ' ' * len(quote[0]), message)
    default_scope = 'record' if _SAME_RECORD.search(unquoted) else None
    spans = [(match.start(), match.end(), match[0]) for match in candidates.finditer(unquoted)]
    spans.extend((quote.start(), quote.end(), quote[0][1:-1]) for quote in QUOTED_NAME.finditer(message))
    mentions = []
    for start, end, name in sorted(spans):
        prefix = unquoted[:start]
        literal_name = _LITERAL_FIELD.search(prefix) is not None
        labeled = _FIELD_LABEL.search(prefix) is not None
        explicit = literal_name or labeled or name in FIELD_ALIASES or name.casefold() in ('medium', 'condition')
        conventional_name = re.fullmatch(r'[A-Z][A-Za-z0-9_.-]*[A-Z][A-Za-z0-9_.-]*', name)
        comparison = _COMPARISON.match(message, end)
        value_update = name.casefold() in planned_names and _SET_VALUE.match(message, end) is not None
        assignment = comparison is not None and comparison['eq'] in ('=', '==', '＝')
        if name.casefold() not in planned_names and not (literal_name or labeled or conventional_name or assignment):
            continue
        if name.casefold() in ('host', 'label', 'field') and not literal_name:
            continue
        if comparison is None:
            if not (explicit or value_update) or _COLUMN_LABEL.search(prefix):
                continue
            operand = _spoken_operand(message, unquoted, end)
            if operand is None:
                continue
            value_start, op, comparison_text = operand
        else:
            op, value_start = comparison.lastgroup, comparison.end()
            comparison_text = ''
        if value_start == len(message):
            continue
        if _NEGATED.search(_CLAUSE_END.split(prefix)[-1]):
            op = 'unsupported'
        field = name if literal_name else FIELD_ALIASES.get(name, _FIELD_DESCRIPTIONS.get(name, name))
        scope, scope_match = next(((key, match) for key, pattern in _FIELD_SCOPES.items()
                                   if (match := pattern.search(prefix))), (default_scope, None))
        mentions.append(ConditionMention(name, field, op, value_start, scope,
                                         scope_match[0] if scope_match else None, explicit,
                                         comparison is None, comparison_text, value_update))
    return mentions


def _value_span(condition: Condition, message: str, start: int) -> tuple[int, int] | None:
    if isinstance(condition.value, str):
        quote = QUOTED_NAME.match(message, start)
        if quote:
            return (start + 1, quote.end() - 1) if quote[0][1:-1] == condition.value else None
        end = start + len(condition.value)
        if condition.value and message.startswith(condition.value, start) and _PREDICATE_END.match(message, end):
            return start, end
        return None
    number = _NUMBER.match(message, start)
    if not number or Decimal(number[0]) != Decimal(str(condition.value)):
        return None
    if condition.unit:
        units = (condition.unit, *_UNIT_ALIASES.get(condition.unit, ()))
        unit = re.compile(r'\s*(?:' + '|'.join(map(re.escape, units)) + ')').match(message, number.end())
        if unit is None or _PREDICATE_END.match(message, unit.end()) is None:
            return None
    elif _PREDICATE_END.match(message, number.end()) is None:
        return None
    return number.span()


def _unit_matches(unit: str | None, quote: str) -> bool:
    return unit is not None and quote.strip() in (unit, *_UNIT_ALIASES.get(unit, ()))


def condition_change_evidence(condition: Condition, attribute: str, quote: str, message: str) -> bool:
    if quote.strip() == str(condition.value):
        return False
    if attribute == 'scope':
        return any(mention.field.casefold() == condition.field.casefold() and mention.scope == condition.scope
                   and mention.scope_text and quote.strip() in mention.scope_text
                   and _value_span(condition, message, mention.value_start) is not None
                   for mention in _condition_mentions(message, [condition]))
    if attribute == 'op':
        comparison = _COMPARISON.fullmatch(quote)
        return comparison is not None and comparison.lastgroup == condition.op
    return _unit_matches(condition.unit, quote)


def previous_condition(condition: Condition, previous: SearchAction | None) -> Condition | None:
    if previous is None:
        return None
    name = FIELD_ALIASES.get(condition.field, condition.field).casefold()
    matches = [item for item in previous.conditions if item.field.casefold() == name]
    return matches[0] if len(matches) == 1 else None


def _matched_conditions(plan: QueryPlan, message: str, mentions: list[ConditionMention],
                        unit_reply: str | None, previous: SearchAction | None) -> list[ConditionMention | None]:
    if not isinstance(plan.action, SearchAction):
        return []
    available = mentions[:]
    matched = []
    supplemented = []
    for index, condition in enumerate(plan.action.conditions):
        prior = previous_condition(condition, previous)
        path = f'conditions[{index}]'
        quotes = [
            item.quote for item in plan.requirements if item.role == 'filter' and item.quote
            and item.path.removeprefix('action.') in ('conditions', path, path + '.value')
        ]
        occurrences = [span.span() for quote in quotes for span in re.finditer(re.escape(quote), message)]
        match = None
        field = condition.field.casefold()
        for mention in sorted(available, key=lambda mention: mention.field.casefold() != field):
            names = (mention.field.casefold(), mention.requested.casefold()) if mention.requested in FIELD_ALIASES else (mention.field.casefold(),)
            retained_operator = mention.value_update and prior is not None and condition.op == prior.op
            if field not in names or (mention.op is not None and condition.op != mention.op and not retained_operator):
                continue
            if mention.scope is not None and condition.scope != mention.scope:
                continue
            if mention.comparison_text and not any(
                item.role == 'filter' and item.path.removeprefix('action.') in (path, path + '.op')
                and mention.comparison_text in item.quote for item in plan.requirements
            ):
                continue
            span = _value_span(condition, message, mention.value_start)
            from_reply = span is None and unit_reply is not None and _unit_matches(condition.unit, unit_reply)
            retained_unit = mention.value_update and prior is not None and condition.unit == prior.unit
            if from_reply or (span is None and retained_unit and condition.unit):
                span = _value_span(condition.model_copy(update={'unit': None}), message, mention.value_start)
            if span is not None and any(start <= span[0] and end >= span[1] for start, end in occurrences):
                match = mention
                available.remove(mention)
                if from_reply:
                    supplemented.append(index)
                break
        matched.append(match)
    if len(supplemented) > 1:
        for index in supplemented:
            matched[index] = None
    return matched


def condition_errors(plan: QueryPlan, message: str, *, reviewed: bool = False,
                     unit_reply: str | None = None, previous: SearchAction | None = None) -> list[str]:
    action = plan.action
    if isinstance(action, DialogueAction) and (action.tool == 'unsupported' or (reviewed and action.tool == 'clarification')):
        return []
    mentions = _condition_mentions(message, action.conditions if isinstance(action, SearchAction) else [])
    if not isinstance(action, SearchAction):
        if any(mention.explicit for mention in mentions) and re.search(r'实验|\bexperiments?\b', message, re.I):
            return ['An explicit experiment condition filter requires experiment_search. Preserve the original condition and any host.']
        return []
    matched = _matched_conditions(plan, message, mentions, unit_reply, previous)
    errors = [
        f'action.conditions[{i}] requires evidence for its paired field, comparison, exact value and any unit or scope.'
        for i, match in enumerate(matched) if match is None
    ]
    errors.extend(f'Retain the original {mention.requested} condition with its value and comparison.'
                  for mention in mentions if mention not in matched)
    if not reviewed and any(mention is not None and mention.needs_review for mention in matched):
        errors.append('Independently check the comparison and scope of the original condition wording. '
                      'Preserve every condition and host, with exact field/value pairs.')
    return errors


def normalize_condition_fields(plan: QueryPlan, message: str, *, unit_reply: str | None = None,
                               previous: SearchAction | None = None) -> list[str]:
    """Apply the known alias to the validated, request-owned search plan."""
    if not isinstance(plan.action, SearchAction):
        return []
    mentions = _condition_mentions(message, plan.action.conditions)
    matches = _matched_conditions(plan, message, mentions, unit_reply, previous)
    requested_fields = []
    for condition, mention in zip(plan.action.conditions, matches, strict=True):
        requested_fields.append(mention.requested if mention is not None else condition.field)
        if mention is not None and mention.requested in FIELD_ALIASES:
            condition.field = mention.field
    return requested_fields
