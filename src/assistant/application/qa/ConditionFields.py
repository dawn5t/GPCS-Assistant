"""Verify the field, comparison and value of explicitly stated conditions."""
import re
from dataclasses import dataclass

from assistant.application.query.QueryPlan import MAX_SEARCH_CONDITIONS, Condition, DialogueAction, QueryPlan, Requirement, SearchAction
from assistant.application.qa.ConditionOperands import predicate_ends_at, unit_matches, value_span
from assistant.application.qa.QueryIntent import QUOTED_NAME, display_operand, without_format_examples
from assistant.domain.Vocabulary import CONDITION_FIELD_ALIASES as FIELD_ALIASES


# These descriptions were already supported for the two numeric fields.
_FIELD_DESCRIPTIONS = {'温度': 'Temperature', '时间': 'Time'}
_CONDITION_NAMES = {'Condition', *FIELD_ALIASES, *FIELD_ALIASES.values(), *_FIELD_DESCRIPTIONS, *_FIELD_DESCRIPTIONS.values()}
_FIELD_LABEL = re.compile(r'(?:条件(?:字段)?|\bcondition(?:\s+field)?)\s*$', re.I)
_LITERAL_FIELD = re.compile(
    r'(?:字面字段(?:名|名称)?|字段名(?:称)?|(?:literal|exact|actual)\s+field(?:\s+name)?)'
    r'\s*(?:(?:就是|是|叫|为|\bis\b|[:：])\s*)?$', re.I,
)
_EQUALITY_COPULA = r'(?:恰(?:好)?\s*)?(?:为|是)'
_COMPARISON = re.compile(
    r'\s*(?:(?:[，,]\s*)?(?:且\s*)?(?:其|它的|该字段的?)?\s*(?:的值|值)\s*|'
    r'(?:with\s+)?(?:a\s+|its\s+)?value\s+)?'
    r'(?:(?:column|field)\s+)?(?P<modal>(?:must|should)\s+(?:be\s+)?)?'
    rf'(?:(?P<unsupported>不(?:{_EQUALITY_COPULA}|等于)|!=|<>|≠|\b(?:is\s+)?not\s+equal\s+to\b)|'
    r'(?P<gte>>=|≥|大于(?:或)?等于|不(?:少|低|小)于|至少(?:\s*为)?|\bat\s+least\b|\bgreater\s+than\s+or\s+equal\s+to\b)|'
    r'(?P<lte><=|≤|小于(?:或)?等于|不(?:多|高|大)于|不超过|至多(?:\s*为)?|\bat\s+most\b|\bless\s+than\s+or\s+equal\s+to\b)|'
    r'(?P<gt>>|大于|高于|超过|\bgreater\s+than\b|\babove\b)|'
    r'(?P<lt><|小于|低于|\bless\s+than\b|\bbelow\b)|'
    r'(?P<contains>#|包含|含有|\bcontains?\b)|'
    rf'(?P<eq>==?|＝|(?:(?:精确|严格|恰好)\s*)?等于|精确\s*取|{_EQUALITY_COPULA}|'
    r'(?:名为|叫(?:作|做)?)(?=\s*["“「『])|'
    r'\bis(?:\s+(?:exactly\s+)?equal\s+to)?\b|\b(?:exactly\s+)?equals?(?:\s+to)?\b|'
    r'\b(?:must|should)\s+be(?:\s+exactly)?\b|'
    r'\b(?:with\s+)?(?:a\s+)?value\s+of\b))\s*', re.I,
)
_FIELD_FILTER_TAIL = r'(?:(?:equality\s+)?filter\s+(?:on|for)\s+)?$'
_FIELD_SCOPES = {
    'experiment': re.compile(r'(?:整体|全局|实验级)\s*(?:的\s*)?(?:条件\s*)?$|'
                             rf'\b(?:global|overall|experiment[-\s]+level)\s+(?:condition\s+)?{_FIELD_FILTER_TAIL}', re.I),
    'record': re.compile(r'记录(?:内|里|中|的|级)?\s*(?:的\s*)?(?:条件\s*)?$|'
                         rf'\brecord(?:[-\s]+(?:condition|level))?\s*{_FIELD_FILTER_TAIL}', re.I),
    'effective': re.compile(r'有效(?:条件)?\s*$|'
                            rf'\beffective(?:\s+condition)?\s*{_FIELD_FILTER_TAIL}', re.I),
}
_SAME_RECORD = re.compile(r'同一(?:条)?(?:测量)?记录|\bsame\s+(?:measurement\s+)?record\b', re.I)
_DEFERRED_CLAUSE_END = re.compile(r'[，、。；？！,;?!\r\n]')
_CLAUSE_END = re.compile(_DEFERRED_CLAUSE_END.pattern + r'|(?:并且|以及|并|且|或)|\b(?:and|or|but)\b', re.I)
_COLUMN_LABEL = re.compile(r'(?:列名|表头|展示列|输出字段|\b(?:column|header)(?:\s+name)?)\s*[:：]?\s*$', re.I)
_WRITE_COLUMN_LABEL = re.compile(r'\s*写在\s*(?:表头|列名)\s*$')
_DISPLAY_SUFFIX = re.compile(r'\s*(?:这一列|这列|的列名|字段名|(?:column|header|values?)\b)', re.I)
_SET_VALUE = re.compile(
    r'\s*(?:(?:栏|字段)?(?:的?\s*值\s*)?(?:再\s*)?(?:改|换|替换|设置|订正|更正)(?:成|为|用)|'
    r'(?:set|change|switch)(?:\s+it)?\s+to)\s*',
    re.I,
)
KEEP_FILTERS = re.compile(
    r'(?:其余|其他|其它)(?:的?条件)?(?:(?:及|和|与)原?(?:输出|展示)?列)?'
    r'(?:都|均)?(?:照(?:旧|刚才|原来|之前|上次)|保留|不变|保持(?:原样|不变)?)(?=\s*(?:$|[，,。.!！；;]))|'
    r'别动\s*(?:原(?:来的?|有的?)?)?宿主(?:标签)?(?:\s*(?:及|和|与)(?:原)?(?:输出|展示)?列)?|'
    r'保留\s*(?:原(?:来的?|有的?)?\s*)?宿主(?:标签)?(?:\s*(?:及|和|与)\s*原(?:有的?)?(?:输出|展示)?列)?|'
    r'宿主(?:标签)?\s*(?:仍然?|还是)?\s*(?:不变|不动|照旧)|'
    r'\b(?:keep|leave)\s+(?:all\s+)?(?:the\s+)?(?:other\s+(?:filters|conditions)|rest|everything\s+else)'
    r'\s+(?:the\s+same|unchanged|as\s+is)\b|'
    r'\b(?:please\s+)?(?:keep|leave)\s+(?:the\s+)?(?:original\s+)?host'
    r'(?:\s+and\s+(?:the\s+)?columns)?\s+(?:as\s+they\s+are|unchanged|the\s+same)\b|'
    r'\bkeeping\s+the\s+rest\s+of\s+(?:that|the\s+same)\s+search\b', re.I,
)
_PRIOR_EMPTY_RESULT = re.compile(
    r'^\s*(?:刚才|上次|上一轮)(?:那次|的(?:查询|结果))?\s*'
    r'(?:为空|是空的|没有(?:匹配)?结果)\s*[。.!！]\s*',
)
_VALUE_EDIT_END = re.compile(r'\s*(?:(?:吧|即可|就行|please\b)\s*)?(?:[，,。.!！]+\s*)?', re.I)
_VALUE_CHOICE = r'\s*(?:(?:use|try|just|make it)\s+|(?:那就|就|那)?\s*(?:换成|改成|用|选)?)?\s*'
_VALUE_FOR_FIELD = re.compile(r'\bfor\s+(?:the\s+)?|作为\s*', re.I)
_REFERENCED_FIELD = re.compile(
    r'\s+(?:instead\s+)?for\s+(?:that|the\s+same)\s+(?:field|filter|condition)(?:\s+now)?\b', re.I)
_REFERENCED_VALUE_EDIT = re.compile(
    r'\s*(?:最后\s*)?(?:请\s*)?(?:把|将)?\s*(?:'
    r'(?:同一(?:个|项)?|这(?:个|项)|该|刚才的)\s*(?:字段|条件|筛选(?:项)?)|(?:这[个项]|那[个项]|该|刚才的)\s*值)'
    + _SET_VALUE.pattern,
    re.I,
)
_VALUE_CLAUSE_END = re.compile(_CLAUSE_END.pattern + r'|\.(?=\s|$)', re.I)
_CONDITION_PATH = re.compile(r'(?:action\.)?conditions\[([0-9]{1,3})\](.*)')
_BARE_VALUE = re.compile(r'\s*((?:[A-Za-z0-9][A-Za-z0-9_.+-]*[A-Za-z0-9_+-]|[A-Za-z0-9])(?:\([A-Za-z0-9_.+-]+\))*)')
_OMITTED_FILTER = re.compile(
    r"(?:(?:不要|别|无需|不(?:用|必|要求|需要))\s*(?:再|继续)?\s*(?:把|将)?\s*"
    r"(?:(?:筛选|过滤|限定|限制|添加|要求)\s*(?:条件\s*)?)?|"
    r"\b(?:(?:do\s+not|don['’]t|never)\s+|no\s+need\s+to\s+)"
    r"(?:require|filter|restrict|add\s+(?:the\s+|a\s+)?filter)(?:\s+(?:by|on|to|for))?)\s*[:：]?\s*$",
    re.I,
)
_NEGATED = re.compile(rf'不(?:{_EQUALITY_COPULA}|等于|含)|排除|除外|\b(?:not|except|exclude)\b|[!≠]=?', re.I)
_VALUE_TO_BE_GIVEN = re.compile(
    r'下一(?:条|轮)|(?:稍后|之后|回头)(?:再)?\s*(?:给|补(?:充|上)?|告诉|提供)|'
    r'等我(?:确认|定好|想好)?(?:再)?(?:补(?:充|上)?|给|提供|告诉|确认|定好)|'
    r'(?:还没|尚未|暂未|未)\s*(?:有)?(?:给|提供|指定|确定|定(?:好)?|决定|想好|敲定)|'
    r'(?:仍|还)(?:要|需要|得).{0,14}(?:给出|提供|说明|告诉)|'
    r'(?:我)?(?:将|会)(?:再|随后)?\s*(?:补(?:充|上)?|给出|提供|指定)|'
    r'待定|待补|缺少|问我|\b(?:later|missing|not\s+(?:yet\s+)?(?:provided|specified|given|set|decided|chosen|settled|finalized|confirmed)|ask\s+me|'
    r"(?:will|(?:i|we)['’]ll)\s+(?:also\s+)?(?:give|provide|specify|supply|send|decide|confirm)|"
    r'wait\s+(?:until\s+(?:I|we)|for\s+(?:me|us)\s+to)\s+(?:supply|provide|give|confirm|decide|add|send)|'
    r"(?:have|has)(?:\s+not|n['’]t)\s+(?:given|provided|specified|supplied|decided|chosen|settled|finalized|confirmed)\b[^.!?;\r\n]{0,90}\byet|"
    r'still\s+(?:have|need)\s+to\s+(?:say|specify|give|provide|tell\s+you|decide|confirm))\b', re.I,
)
_GENERIC_DEFERRED_VALUE = re.compile(
    r'\b(?:the|that|this|its)\s+(?:value|entry)\b|^\s*(?:这个|那个|该)?值|'
    r"^\s*(?:I|we)\s+(?:have\s+not|haven['’]t)\s+(?:given|provided|specified|supplied)\s+it\s+yet\s*$",
    re.I,
)
_VALUE_SOURCE = (
    r'(?:on|in|from)\s+(?:my|our|the|a|another)\s+(?:(?:other|second|separate)\s+)?'
    r'(?:sheet|worksheet|notes|notebook|table|file)'
)
_FUTURE_SUPPLY = r"(?:I|we)(?:\s+will|['’]ll)\s+(?:give|provide|specify|supply|send)"
_DEFERRED_OPERAND = re.compile(
    rf'(?:(?:the|that|this|a)\s+value\s+(?:that\s+)?{_FUTURE_SUPPLY}'
    r'(?:\s+(?:later|(?:in|with)\s+(?:(?:the|my|our)\s+)?next\s+(?:message|reply)))?|'
    rf'(?:an?|the)\s+(?P<placeholder>entry|value)\s+{_VALUE_SOURCE}\s*[.,;]\s*'
    rf'{_FUTURE_SUPPLY}\s+(?:this|that|the)\s+(?P=placeholder)\s+(?:later|next))'
    r'(?=\s*(?:$|[.。；;，,?!？！\r\n]))', re.I,
)
_VALUE_ASSERTION = re.compile(
    rf'\s*(?:(?:the|this|that)\s+value\s+(?:{_VALUE_SOURCE}\s+)?(?:is|was|=)\s*|'
    r'(?P<entry>\b(?:use|take)\s+(?:the\s+)?(?:literal\s+)?(?:entry|value))\s+)', re.I,
)
_VALUE_SOURCE_TAIL = re.compile(
    r'\s+(?:is|was)\s+the\s+(?:entry|value)\s+(?:on|in|from)\s+(?:my|the)\s+(?:sheet|worksheet|notes|table|file)\b', re.I,
)
_UNSUPPLIED_VALUE = re.compile(
    r'不知道|不确定|没决定|还没(?:选|想好|确定)|取消|算了|'
    r"\b(?:i\s+don[’']t\s+know|not\s+sure|undecided|never\s+mind|skip|cancel)\b|"
    r"\b(?:cannot|can\s+not|can[’']t|couldn[’']t|unable\s+to)\s+(?:(?:yet|currently)\s+)?"
    r'(?:give|provide|specify|supply|send|tell)\b', re.I)
_ALTERNATIVE_FILTER = re.compile(r'或者?|\s+or\s+', re.I)
_EITHER_VALUE = re.compile(r'either\s+', re.I)
_VALUE_ALTERNATIVE = re.compile(
    rf'\s*[,，]?\s*(?:或者?|或是|\bor\b)\s*(?:{_EQUALITY_COPULA}|等于|exactly\b|=)?\s*', re.I,
)
_ALTERNATIVE_END = re.compile(r'\s*(?:都要|均可|任一即算)\s*(?=$|[，、。；？！,;?!])')
_OPTION_START = re.compile(
    r'\s*(?:(?:那(?:就)?\s*)?(?:先\s*)?(?:单独|只|仅)?\s*(?:查询|选取|查|选|取|用|看)\s*'
    r'|(?:(?:then|please|just)\s+)*(?:check|search|use|try|select|choose|(?:begin|start)\s+with)\s+(?:only\s+)?)?', re.I,
)
_OPTION_END = re.compile(
    r'\s*(?:这一(?:种|项)|这个|这项|\bonly\b|\bfirst\b)?(?:\s*for\s+(?:this|the\s+current)\s+(?:pass|search|query))?\s*[。.!！]*\s*'
    r'(?:(?:[,，。.]\s*)?(?:(?:仍用|沿用|保留)\s*(?:原(?:来的?)?)?'
    r'(?:宿主(?:标签)?(?:(?:和|及|与)原(?:有)?(?:输出|展示)列)?|原列|输出列)'
    r'|(?:仍|还)?(?:按|依照)\s*(?:上次|上一轮|刚才的?|原(?:来的?)?)\s*宿主(?:标签)?'
    r'|(?:上次|上一轮|之前|先前|原先)的?宿主(?:标签|限制)?\s*(?:继续有效|照旧|保持不变)'
    r'|(?:原)?宿主(?:和|及|与)(?:输出列|展示列|原列)\s*沿用(?:前面|上次|原样)'
    r'|(?:keep|retain)\s+(?:the\s+)?(?:same|original)\s+(?:host(?:\s+and\s+(?:return\s+)?(?:the\s+)?'
    r'(?:requested\s+)?(?:columns|output))?|columns)))?'
    r'(?:\s*[,，。.]?\s*(?P<columns>'
    r'(?:给(?:出)?|列出|展示|返回|和|及|与)\s*(?:实验)?编号\s*(?:和|及|与|、)?\s*(?:来源|出处)|'
    r'(?:and\s+)?(?:give|show|return|list)\s+(?:me\s+)?(?:the\s+)?(?:experiment\s+)?'
    r'IDs?\s+(?:with|and)\s+(?:source\s+)?links?))?'
    r'\s*[。.!！]*\s*', re.I,
)
_OPTION_ORDER = re.compile(r'(?:第\s*(?P<zh>[一二12])\s*(?:个|项|种)|(?:the\s+)?(?P<en>first|second)(?:\s+(?:one|option|value))?)', re.I)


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
    operand_end: int | None = None
    deferred: bool = False


@dataclass(frozen=True)
class ConditionCheck:
    errors: list[str]
    matched: list[ConditionMention | None]
    unsupported_combination: bool = False
    verified_value_change: bool = False


def _filter_operand(prefix: str, tail: str, masked_tail: str) -> bool:
    boundary = _CLAUSE_END.search(masked_tail)
    end = boundary.start() if boundary else len(tail)
    masked_clause = masked_tail[:end]
    if _COLUMN_LABEL.search(prefix) or _OMITTED_FILTER.search(prefix) or display_operand(prefix, masked_clause):
        return False
    if not _WRITE_COLUMN_LABEL.search(masked_clause):
        return True
    clause_tail = tail[:end]
    comparison = _COMPARISON.match(clause_tail)
    if comparison is None:
        return True
    operand = _text_operand(clause_tail, comparison.end())
    return operand is None or _WRITE_COLUMN_LABEL.fullmatch(masked_clause, operand[1]) is None


def defer_search_value(plan: QueryPlan, message: str, mentions: list[ConditionMention]) -> str | None:
    """Validate a deferred equality operand and remove an empty draft slot for that field."""
    action = plan.action
    if not isinstance(action, SearchAction) or len(plan.unresolvedRequirements) != 1:
        return None
    original = without_format_examples(message)
    wording = QUOTED_NAME.sub(lambda quote: ' ' * len(quote[0]), original)
    if _ALTERNATIVE_FILTER.search(wording):
        return None
    labels = {name: name for name in _CONDITION_NAMES}
    labels.update(FIELD_ALIASES)
    labels.update(_FIELD_DESCRIPTIONS)
    unresolved = plan.unresolvedRequirements[0]
    if (not _VALUE_TO_BE_GIVEN.search(unresolved)
            or sum(bool(item.strip()) for item in _VALUE_CLAUSE_END.split(unresolved)) != 1):
        return None
    bound = {item.field.casefold() for item in mentions if not item.deferred}
    fields = set()
    reported: dict[str, list[re.Pattern[str]]] = {}
    for label, field in labels.items():
        if field.casefold() in bound:
            continue
        declared = re.compile(r'(?<![A-Za-z0-9_.-])' + re.escape(label) + r'(?![A-Za-z0-9_-]|\.(?=[A-Za-z0-9_.-]))', re.I)
        for occurrence in declared.finditer(wording):
            prefix = wording[:occurrence.start()]
            if label == 'Condition' and occurrence[0] != label and not _FIELD_LABEL.search(prefix):
                continue
            clause_prefix = _VALUE_CLAUSE_END.split(prefix)[-1]
            if not _filter_operand(clause_prefix, original[occurrence.end():], wording[occurrence.end():]):
                continue
            scopes = {scope for scope, pattern in _FIELD_SCOPES.items() if pattern.search(clause_prefix)}
            if scopes and (scopes != {'record'} or _NEGATED.search(clause_prefix)):
                return None
            clause = (_DEFERRED_CLAUSE_END.split(prefix)[-1]
                      + _DEFERRED_CLAUSE_END.split(wording[occurrence.start():], maxsplit=1)[0])
            if not _VALUE_TO_BE_GIVEN.search(clause):
                continue
            comparison = _COMPARISON.match(wording, occurrence.end())
            if comparison and comparison.lastgroup != 'eq':
                return None
            fields.add(field)
            if declared.search(unresolved) or re.search(r'\b' + re.escape(field) + r'\b', unresolved, re.I):
                reported.setdefault(field, []).append(declared)
    if len(fields) != 1 or fields != reported.keys():
        return None
    field = fields.pop()
    if any(_VALUE_TO_BE_GIVEN.search(clause) and not _GENERIC_DEFERRED_VALUE.search(clause)
           and not any(label.search(clause) for label in reported[field])
           for clause in _VALUE_CLAUSE_END.split(wording)):
        return None
    positions = [index for index, item in enumerate(action.conditions)
                 if FIELD_ALIASES.get(item.field, item.field).casefold() == field.casefold()]
    if len(positions) > 1 or len(action.conditions) - len(positions) >= MAX_SEARCH_CONDITIONS:
        return None
    if positions:
        index = positions[0]
        placeholder = action.conditions[index]
        if (placeholder.value != '' or placeholder.op != 'eq' or placeholder.scope != 'record'
                or placeholder.unit is not None):
            return None
        _omit_conditions(plan, action, {index})
    else:
        # The model can cite the declared field without creating the empty filter.
        # That evidence belongs to the verified pending slot rather than the search.
        path = f'conditions[{len(action.conditions)}]'
        plan.requirements = [item for item in plan.requirements if not (
            item.role == 'filter'
            and item.source in (None, 'current') and item.quote in wording
            and any((occurrence := label.search(item.quote)) and
                    (item.path.removeprefix('action.') == f'{path}.field'
                     or (item.path.removeprefix('action.') == f'{path}.scope'
                         and not _NEGATED.search(item.quote[:occurrence.start()])
                         and _FIELD_SCOPES['record'].search(item.quote[:occurrence.start()])))
                    for label in reported[field])
        )]
    return field


def _omit_conditions(plan: QueryPlan, action: SearchAction, positions: set[int]) -> None:
    indices = [index for index in range(len(action.conditions)) if index not in positions]
    action.conditions = [action.conditions[index] for index in indices]
    remaining = {index: new for new, index in enumerate(indices)}
    requirements = []
    for item in plan.requirements:
        path = _CONDITION_PATH.fullmatch(item.path)
        if path:
            index = int(path[1])
            if index in positions:
                continue
            if index in remaining:
                item.path = f'action.conditions[{remaining[index]}]{path[2]}'
        elif not action.conditions and item.path in ('conditions', 'action.conditions'):
            continue
        requirements.append(item)
    plan.requirements = requirements


def _option_tail_matches(reply: str, end: int, columns: list[str]) -> bool:
    tail = _OPTION_END.fullmatch(reply, end)
    return bool(tail and (not tail['columns'] or columns == ['experimentId', 'source']))


def _chosen_value(condition: Condition, question: str, reply: str, choices: tuple[str, str],
                  columns: list[str]) -> tuple[str, int, int, int] | None:
    """Locate the selected operand, using old literal evidence for a reply by position."""
    if condition.value not in choices:
        return None
    mask = without_format_examples(reply)
    first = _OPTION_START.match(mask)
    # A leading verb can be omitted, including when the selected value is a
    # word that also appears in selection instructions.
    for start in dict.fromkeys((first.end(), len(mask) - len(mask.lstrip()))):
        literal = _text_operand(mask, start)
        if literal and literal[0] == condition.value and _option_tail_matches(mask, literal[1], columns):
            quoted = QUOTED_NAME.match(mask, start) is not None
            return 'current', start, start + int(quoted), literal[1] - int(quoted)
        order = _OPTION_ORDER.match(mask, start)
        if order and _option_tail_matches(mask, order.end(), columns):
            index = 0 if (order['zh'] in ('一', '1') or (order['en'] or '').casefold() == 'first') else 1
            if condition.value != choices[index]:
                continue
            for mention in condition_mentions(question, [condition]):
                alternatives = _alternative_operands(without_format_examples(question), mention)
                if alternatives and mention.field.casefold() == condition.field.casefold():
                    value, start, end = alternatives[index]
                    if value == condition.value:
                        quoted = QUOTED_NAME.match(question, start) is not None
                        return 'context', start, start + int(quoted), end - int(quoted)
    return None


def fill_search_value(saved: QueryPlan, proposal: QueryPlan, field: str,
                      question: str, reply: str, *, choices: tuple[str, str] | None = None
                      ) -> tuple[QueryPlan, ConditionMention] | None:
    """Append the literal reply to a verified non-executed search."""
    if not isinstance(saved.action, SearchAction) or not isinstance(proposal.action, SearchAction):
        return None
    supplied = [item for item in proposal.action.conditions
                if FIELD_ALIASES.get(item.field, item.field).casefold() == field.casefold()]
    if len(supplied) != 1:
        return None
    condition = supplied[0]
    if condition.op != 'eq' or condition.scope != 'record' or condition.unit is not None:
        return None
    if choices is not None:
        selected = _chosen_value(condition.model_copy(update={'field': field}), question, reply, choices,
                                 saved.presentation.columns)
        return _complete_value(saved, condition, field, question, reply, *selected) if selected else None
    labels = {field, *(label for label, key in (FIELD_ALIASES | _FIELD_DESCRIPTIONS).items() if key == field)}
    name = '(?:' + '|'.join(re.escape(label) for label in sorted(labels, key=len, reverse=True)) + ')'
    value = str(condition.value)
    if not value.strip():
        return None
    wording = without_format_examples(reply)
    unquoted = QUOTED_NAME.sub(lambda quote: ' ' * len(quote[0]), wording)
    if (_NEGATED.search(unquoted) or _UNSUPPLIED_VALUE.search(unquoted)
            or _ALTERNATIVE_FILTER.search(unquoted) or _VALUE_TO_BE_GIVEN.search(unquoted)):
        return None
    assertion = _VALUE_ASSERTION.match(wording)
    value_source = _VALUE_SOURCE_TAIL.pattern
    if assertion and assertion['entry']:
        value_source += rf'|\s+{_VALUE_SOURCE}\b'
    source_tail = re.search(value_source, unquoted, re.I)
    field_prefix = r'\s*(?:(?:the\s+)?' + name + r'\s*(?:名称|名字|(?:的)?值|name|value)?\s*(?:是|为|用|就用|is|=)?\s*)?'
    literal = re.fullmatch(
        (_VALUE_ASSERTION.pattern if assertion else field_prefix)
        + r'(?:(?:(?:那)?就\s*)?(?:用|取|选)\s*|(?:那)?就\s*|(?:use|try|just|make it)\s+)?'
        # A leading, unquoted qualifier must not backtrack into the operand.
        r'(?:(?:exactly|precisely)\s+)?+'
        r'["“「『]?(?P<value>' + re.escape(value) + r')["”」』]?(?P<source>' + value_source
        + r')?\s*(?:吧|即可|please)?[。.!！\s]*',
        wording, re.I)
    prefix = re.match(_VALUE_CHOICE, wording, re.I)
    begins_with_field = re.match(r'\s*(?:the\s+)?' + name + r'(?![A-Za-z0-9_.-])', unquoted, re.I)
    named_field = None if assertion or begins_with_field else _VALUE_FOR_FIELD.search(unquoted, prefix.end())
    if (assertion or source_tail) and (literal is None or literal['value'] != value
                                      or (source_tail and not literal['source'])
                                      or _VALUE_CLAUSE_END.search(unquoted, *literal.span('value'))):
        return None
    if named_field:
        tail = wording[named_field.end():]
        if (_VALUE_CLAUSE_END.search(unquoted, prefix.end(), named_field.start()) or
                not re.fullmatch(name + r'\s*(?:[,，]?\s*please|即可|就行)?[。.!！\s]*', tail, re.I)):
            return None
        operand = wording[:named_field.start()].rstrip()
        span = value_span(condition, operand, prefix.end())
        if span is None:
            return None
        boundary = span[1] + int(QUOTED_NAME.match(operand, prefix.end()) is not None)
        if boundary != len(operand):
            return None
        start, end = span
    elif literal is not None and literal['value'] == value:
        start, end = literal.span('value')
    else:
        operands = condition_mentions(wording, [condition])
        if len(operands) == 1:
            operand = operands[0]
            if operand.field.casefold() != field.casefold() or operand.op != 'eq' or operand.scope not in (None, 'record'):
                return None
            value_position = operand.value_start
        elif not operands:
            label = re.match(r'\s*(?:the\s+)?' + name + r'\s+value\b\s*', unquoted, re.I)
            stated = _spoken_operand(wording, unquoted, label.end()) if label else None
            if stated is None or stated[1] != 'eq':
                return None
            value_position = stated[0]
        else:
            return None
        span = value_span(condition, wording, value_position)
        if span is None:
            return None
        start, end = span
    return _complete_value(saved, condition, field, question, reply, 'current', start, start, end)


def _complete_value(saved: QueryPlan, condition: Condition, field: str, question: str, reply: str,
                    source: str, position: int, start: int, end: int) -> tuple[QueryPlan, ConditionMention]:
    offset = len(question) + 1 if source == 'current' else 0
    original = reply if source == 'current' else question
    literal_end = end + int(position != start)
    index = len(saved.action.conditions)
    completed = saved.model_copy(deep=True)
    completed.action.conditions.append(condition.model_copy(update={'field': field}))
    completed.continuation = 'clarification'
    completed.requirements = [item.model_copy(update={'source': 'context'}) for item in completed.requirements]
    completed.requirements.append(Requirement(role='filter', path=f'action.conditions[{index}].value',
                                              quote=original[start:end], source=source, start=start))
    mention = ConditionMention(field, field, 'eq', offset + position, 'record', None,
                               True, False, '', False, offset + literal_end)
    return completed, mention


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
    if token and predicate_ends_at(message, token.end()):
        if token[1].casefold() in ('field', 'filter', 'constraint', 'restriction'):
            return None
        value_start = token.start(1)
    else:
        value = QUOTED_NAME.search(message, field_end, clause_end)
        if not value:
            # A distinctive literal in this clause is evidence even when
            # intervening free text does not use a known comparison phrase.
            literals = [token for token in re.finditer(r'(?<![A-Za-z0-9_.+-])[A-Z0-9][A-Za-z0-9_.+-]*(?![A-Za-z0-9_.+-])',
                                                       message[field_end:clause_end])
                        if predicate_ends_at(message, field_end + token.end())]
            if len(literals) != 1:
                return None
            value_start = field_end + literals[0].start()
        else:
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


def condition_mentions(message: str, planned: list[Condition]) -> list[ConditionMention]:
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
    comparison_end = 0
    for start, end, name in sorted(spans):
        if start < comparison_end:
            continue
        prefix = unquoted[:start]
        clause_prefix = _CLAUSE_END.split(prefix)[-1]
        if not _filter_operand(clause_prefix, message[end:], unquoted[end:]):
            continue
        literal_name = _LITERAL_FIELD.search(prefix) is not None
        labeled = _FIELD_LABEL.search(prefix) is not None
        explicit = literal_name or labeled or name in FIELD_ALIASES or name.casefold() in ('medium', 'condition')
        conventional_name = re.fullmatch(r'[A-Z][A-Za-z0-9_.-]*[A-Z][A-Za-z0-9_.-]*', name)
        comparison = _COMPARISON.match(message, end)
        value_update = name.casefold() in planned_names and _SET_VALUE.match(message, end) is not None
        assignment = comparison is not None and comparison['eq'] in ('=', '==', '＝')
        modal_field = bool(comparison and name[0].isupper() and (
            comparison['modal'] or (comparison['eq'] or '').casefold().startswith(('must ', 'should '))))
        if name.casefold() not in planned_names and not (literal_name or labeled or conventional_name or assignment or modal_field):
            continue
        if name.casefold() in ('host', 'label', 'field') and not literal_name:
            continue
        if comparison is None:
            if not (explicit or value_update):
                continue
            operand = _spoken_operand(message, unquoted, end)
            if operand is None:
                # A literal immediately before a field also carries a value,
                # independent of the plan (so omissions remain detectable).
                preceding = re.search(r'(?<![\w.+-])([A-Za-z0-9][A-Za-z0-9_.+-]*)\s+$', prefix)
                if not preceding or name not in FIELD_ALIASES:
                    continue
                value_start, op, comparison_text = preceding.start(1), 'eq', ''
            else:
                value_start, op, comparison_text = operand
                if (name.casefold() == 'condition' and not literal_name
                        and re.match(r'\s+[A-Za-z][A-Za-z0-9_.-]*\s+', message[end:value_start])
                        and _COMPARISON.search(message[end:value_start])):
                    continue
        else:
            op, value_start = comparison.lastgroup, comparison.end()
            comparison_end = comparison.end()
            comparison_text = ''
        if value_start == len(message):
            continue
        if _NEGATED.search(clause_prefix):
            op = 'unsupported'
        field = name if literal_name else FIELD_ALIASES.get(name, _FIELD_DESCRIPTIONS.get(name, name))
        scope, scope_match = next(((key, match) for key, pattern in _FIELD_SCOPES.items()
                                   if (match := pattern.search(prefix))), (default_scope, None))
        mentions.append(ConditionMention(name, field, op, value_start, scope,
                                         scope_match[0] if scope_match else None, explicit or modal_field,
                                         comparison is None, comparison_text, value_update,
                                         start if value_start < start else None,
                                         op == 'eq' and _DEFERRED_OPERAND.match(message, value_start) is not None))
    return mentions


def condition_change_evidence(condition: Condition, attribute: str, quote: str, message: str) -> bool:
    if quote.strip() == str(condition.value):
        return False
    if attribute == 'scope':
        return any(mention.field.casefold() == condition.field.casefold() and mention.scope == condition.scope
                   and mention.scope_text and quote.strip() in mention.scope_text
                   and value_span(condition, message, mention.value_start) is not None
                   for mention in condition_mentions(message, [condition]))
    if attribute == 'op':
        comparison = _COMPARISON.fullmatch(quote)
        return comparison is not None and comparison.lastgroup == condition.op
    return unit_matches(condition.unit, quote)


def previous_condition(condition: Condition, previous: SearchAction | None) -> Condition | None:
    if previous is None:
        return None
    name = FIELD_ALIASES.get(condition.field, condition.field).casefold()
    matches = [item for item in previous.conditions if item.field.casefold() == name]
    return matches[0] if len(matches) == 1 else None


def _named_value_edit(field: str) -> str:
    labels = [re.escape(field), *(re.escape(label) for label, name in (FIELD_ALIASES | _FIELD_DESCRIPTIONS).items()
                                  if name.casefold() == field.casefold())]
    return r'(?:依旧|还是|仍(?:然|旧)?)?\s*(?:只|仅)\s*(?:改|换|更改|更换)\s*(?:' + '|'.join(labels) + ')'


def _text_operand(message: str, start: int) -> tuple[str, int] | None:
    quoted = QUOTED_NAME.match(message, start)
    if quoted:
        return quoted[0][1:-1], quoted.end()
    bare = _BARE_VALUE.match(message, start)
    return (bare[1], bare.end()) if bare else None


def prepare_misplaced_condition_value(plan: QueryPlan, message: str, previous: SearchAction) -> str | None:
    """Retain the verified host when a named filter's new value was put in the draft host."""
    action = plan.action
    if not isinstance(action, SearchAction) or len(action.hosts) != 1 or action.removeConditions:
        return None
    wording = without_format_examples(message)
    value = action.hosts[0].value
    prefix = re.match(_VALUE_CHOICE, wording, re.I)
    operand = _text_operand(wording, prefix.end())
    candidates = []
    if operand is not None and value == operand[0]:
        tail = wording[operand[1]:]
        candidates = [item for item in previous.conditions if re.fullmatch(
            r'\s*[，,]\s*' + _named_value_edit(item.field) + r'[。.!！\s]*', tail, re.I)]
    if not candidates:
        mentions = condition_mentions(wording, previous.conditions)
        for item in previous.conditions:
            replacement = item.model_copy(update={'value': value})
            if any(mention.value_update and mention.field.casefold() == item.field.casefold()
                   and _only_replaces_value(replacement, mention, wording) for mention in mentions):
                candidates.append(item)
    if len(candidates) != 1:
        return None
    condition = candidates[0]
    if not isinstance(condition.value, str) or (action.conditions and action.conditions != [condition]):
        return None
    action.hosts = []
    action.conditions = [condition.model_copy()]
    action.resultRange = previous.resultRange
    plan.requirements = []
    return condition.field


_BOUND = r'(?:上限|下限|upper\s+(?:bound|limit)|lower\s+(?:bound|limit))'
UNSPECIFIED_REMOVAL = re.compile(r'(?:删(?:掉|除)?|去掉|取消|移除)\s*(?:那|这)(?:个|一?条)(?:条件)?[。！？.!?]?|'
                                 r'(?:remove|drop|delete)\s+(?:this|that)(?:\s+(?:one|filter|condition))?[.!?]?', re.I)


def bound_ops(description: str) -> tuple[str, ...]:
    matches = re.findall(_BOUND, without_format_examples(description), re.I)
    sides = {('lt', 'lte') if bound == '上限' or bound.lower().startswith('upper') else ('gt', 'gte')
             for bound in matches}
    return sides.pop() if len(sides) == 1 else ()


def standalone_bound(message: str) -> bool:
    return re.fullmatch(_BOUND, message.strip(' \t\n。.!?'), re.I) is not None


def ambiguous_condition_value(original: str, reply: str) -> bool:
    if not re.fullmatch(r'(?:就|用|just\s+)?\s*[\w.+-]+\s*[。.!?]?', reply.strip(), re.I):
        return False
    vocabulary = {name: name for name in _CONDITION_NAMES}
    vocabulary.update(FIELD_ALIASES)
    vocabulary.update(_FIELD_DESCRIPTIONS)
    def mentioned(text):
        return {field.casefold() for label, field in vocabulary.items()
                if re.search(r'(?<![A-Za-z0-9_.-])' + re.escape(label) + r'(?![A-Za-z0-9_.-])', text, re.I)}
    return len(mentioned(without_format_examples(original))) > 1 and not mentioned(reply)


def requested_removals(message: str, previous: SearchAction | None) -> set[int]:
    """Identify explicit removals among filters of the verified search."""
    if previous is None:
        return set()
    wording = without_format_examples(message)
    original, separator, answer = wording.rpartition('\n')
    if separator and UNSPECIFIED_REMOVAL.fullmatch(original.strip()) and standalone_bound(answer):
        return {index for index, condition in enumerate(previous.conditions) if condition.op in bound_ops(answer)}
    fields = set()
    for index, condition in enumerate(previous.conditions):
        names = {condition.field, *(name for name, key in (FIELD_ALIASES | _FIELD_DESCRIPTIONS).items()
                                   if key.casefold() == condition.field.casefold())}
        field = '(?:' + '|'.join(re.escape(name) for name in names) + ')'
        removal = re.compile(r'(?:删除|去掉|删掉|取消|移除|不用|不再(?:按)?|\b(?:remove|drop|delete|forget)\s+(?:the\s+)?)'
                             r'\s*(?:按|条件|字段)?\s*(?:["“「]?' + field + r'(?![A-Za-z0-9_.-])["”」]?'
                             r'(?:\s*的?\s*(?P<bound>' + _BOUND + r'))?|(?P<unnamed>' + _BOUND + r'))'
                             r'(?!\s*(?:这(?:个|一)?列|列|(?:display\s+)?column\b))', re.I)
        for match in removal.finditer(wording):
            before = wording[:match.start()]
            if re.search(r"(?:不(?:要|用)?|别|不能|无需|do\s+not|don't|never)\s*$", before, re.I):
                continue
            qualifier = match['bound'] or match['unnamed']
            if not qualifier or condition.op in bound_ops(qualifier):
                fields.add(index)
    return fields


def _referenced_value(previous: SearchAction, message: str) -> tuple[ConditionMention, str] | None:
    if len(previous.conditions) != 1:
        return None
    original = previous.conditions[0]
    if not isinstance(original.value, str):
        return None
    wording = without_format_examples(message)
    edit = _REFERENCED_VALUE_EDIT.match(wording)
    prefix = edit or re.match(_VALUE_CHOICE, wording, re.I)
    operand = _text_operand(wording, prefix.end())
    if operand is None:
        return None
    reference = edit or _REFERENCED_FIELD.match(wording, operand[1])
    if not reference:
        return None
    end = operand[1] if edit else reference.end()
    remainder = wording[end:].strip(' \t\r\n.。，,!！')
    if remainder and not (KEEP_FILTERS.fullmatch(remainder) or _EXPERIMENT_SOURCE_COLUMNS.fullmatch(remainder)):
        return None
    mention = ConditionMention(original.field, original.field, original.op, prefix.end(), original.scope,
                               None, True, False, '', True, operand[1])
    return mention, operand[0]


def referenced_value_mention(condition: Condition, previous: SearchAction, message: str) -> ConditionMention | None:
    """Check the proposed change against the literal replacement of one verified condition."""
    original = previous_condition(condition, previous)
    if original is None or (condition.op, condition.scope, condition.unit) != (original.op, original.scope, original.unit):
        return None
    parsed = _referenced_value(previous, message)
    return parsed[0] if parsed and condition.value == parsed[1] else None


_EXPERIMENT_SOURCE_COLUMNS = re.compile(
    r'(?:还是|仍然|仍|继续)?(?:只|仅)?(?:要|给(?:出|我)?|列出?|返回)\s*'
    r'(?:实验)?编号\s*(?:和|及|与|、)\s*(?:来源|出处)', re.I,
)


def experiment_source_columns(wording: str) -> list[str] | None:
    """Recognize a request for the experiment ID and source columns."""
    tail = _VALUE_CLAUSE_END.split(without_format_examples(wording).rstrip('。.!！ \t\r\n'))[-1]
    return ['experimentId', 'source'] if _EXPERIMENT_SOURCE_COLUMNS.fullmatch(tail.strip()) else None


def _conversation_operand(plan: QueryPlan, message: str, pending_question: str | None,
                          previous: SearchAction | None) -> ConditionMention | None:
    """Bind a short literal reply to a single independently identifiable condition."""
    action = plan.action
    if not isinstance(action, SearchAction) or len(action.conditions) != 1:
        return None
    condition = action.conditions[0]
    field = FIELD_ALIASES.get(condition.field, condition.field)
    requested = field
    named_edit = ''
    if previous and pending_question is None:
        edit = re.fullmatch(r'(?:把|将)?\s*(?:(?P<field>' + re.escape(field) + r')\s*的?\s*)?(?P<bound>' + _BOUND +
                            r')\s*(?:改成|改为|换成|设为|to)\s*(?P<value>' + re.escape(str(condition.value)) +
                            r')\s*[。.!?]?', without_format_examples(message), re.I)
        if edit:
            ops = bound_ops(edit['bound'])
            matches = [item for item in previous.conditions if item.op in ops and
                       (not edit['field'] or item.field.casefold() == field.casefold())]
            if len(matches) == 1 and matches[0].field.casefold() == field.casefold() and matches[0].op == condition.op:
                return ConditionMention(field, field, condition.op, edit.start('value'), matches[0].scope,
                                        None, True, False, '', True, edit.end('value'))
    if pending_question is not None:
        original = without_format_examples(pending_question)
        mappings = {name: name for name in _CONDITION_NAMES | {field}}
        mappings.update(FIELD_ALIASES)
        mappings.update(_FIELD_DESCRIPTIONS)
        labels = [name for name in mappings if re.search(
            r'(?<![A-Za-z0-9_.-])' + re.escape(name) + r'(?![A-Za-z0-9_.-])', original, re.I)]
        if {mappings[label].casefold() for label in labels} != {field.casefold()}:
            return None
        requested = labels[0]
        # A missing value alone does not establish a new comparison, unit or scope.
        if condition.op != 'eq' or condition.unit is not None or condition.scope != 'record':
            return None
        if _NEGATED.search(original) or any(m.lastgroup != 'eq' for m in _COMPARISON.finditer(original)):
            return None
        if any(p.search(original[:m.start()]) for m in re.finditer(re.escape(requested), original, re.I)
               for scope, p in _FIELD_SCOPES.items() if scope != 'record'):
            return None
        reply = message[len(pending_question) + 1:]
    elif previous is not None and previous_condition(condition, previous) is not None:
        reply = message
        tail = r'[，,]\s*' + _named_value_edit(field)
        if re.search(tail + r'[。.!！\s]*$', reply, re.I):
            prefix = re.match(_VALUE_CHOICE, reply, re.I)
            operand = _text_operand(reply, prefix.end())
            if operand is None or operand[0] != condition.value:
                return None
            named_edit = tail
        elif len(previous.conditions) != 1:
            return None
    else:
        return None
    value = str(condition.value)
    clean = without_format_examples(reply)
    literal = re.fullmatch(_VALUE_CHOICE +
                           r'["“「『]?(?P<value>' + re.escape(value) + r')["”」』]?'
                           r'\s*(?:吧|即可|please)?\s*' + named_edit + r'[。.!！\s]*', clean, re.I)
    if not literal or literal['value'] != value or _NEGATED.search(clean):
        return None
    start = len(message) - len(reply) + literal.start('value')
    return ConditionMention(requested, field, None, start, None, None, True, True, '', True, start + len(value))


def _matched_conditions(plan: QueryPlan, message: str, mentions: list[ConditionMention],
                        unit_reply: str | None, previous: SearchAction | None,
                        current_message: str) -> list[ConditionMention | None]:
    if not isinstance(plan.action, SearchAction):
        return []
    available = mentions[:]
    matched = []
    supplemented = []
    for index, condition in enumerate(plan.action.conditions):
        prior = previous_condition(condition, previous)
        path = f'conditions[{index}]'
        occurrences = []
        current_offset = len(message) - len(current_message)
        evidence_text = without_format_examples(message)
        for item in plan.requirements:
            if item.role != 'filter' or not item.quote or item.path.removeprefix('action.') not in ('conditions', path, path + '.value'):
                continue
            for span in re.finditer(re.escape(item.quote), evidence_text):
                in_current = span.start() >= current_offset
                if item.source and item.source != ('current' if in_current else 'context'):
                    continue
                offset = current_offset if in_current else 0
                if item.start is None or span.start() == offset + item.start:
                    occurrences.append(span.span())
        match = None
        field = condition.field.casefold()
        for mention in sorted(available, key=lambda mention: mention.field.casefold() != field):
            if mention.deferred:
                continue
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
            span = value_span(condition, message[:mention.operand_end], mention.value_start)
            from_reply = span is None and unit_reply is not None and unit_matches(condition.unit, unit_reply)
            retained_unit = mention.value_update and prior is not None and condition.unit == prior.unit
            if from_reply or (span is None and retained_unit and condition.unit):
                span = value_span(condition.model_copy(update={'unit': None}), message, mention.value_start)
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


def _alternative_operands(message: str, mention: ConditionMention
                          ) -> tuple[tuple[str, int, int], tuple[str, int, int]] | None:
    if not mention.explicit or mention.op not in ('eq', None):
        return None
    either = _EITHER_VALUE.match(message, mention.value_start)
    first_start = either.end() if either else mention.value_start
    first = _text_operand(message, first_start)
    if first is None:
        return None
    alternative = _VALUE_ALTERNATIVE.match(message, first[1])
    if alternative is None or (mention.operand_end is not None and alternative.end() >= mention.operand_end):
        return None
    second = _text_operand(message, alternative.end())
    if second and (predicate_ends_at(message, second[1]) or _ALTERNATIVE_END.match(message, second[1])):
        return (first[0], first_start, first[1]), (second[0], alternative.end(), second[1])
    return None


def defer_condition_choice(plan: QueryPlan, message: str, mentions: list[ConditionMention]
                           ) -> tuple[ConditionMention, tuple[str, str]] | None:
    """Remove the unchosen operands so the remaining draft can be validated."""
    action = plan.action
    if (not isinstance(action, SearchAction) or plan.unresolvedRequirements
            or action.removeConditions or not action.sameRecord):
        return None
    wording = without_format_examples(message)
    alternatives = [(mention, operands) for mention in mentions if (operands := _alternative_operands(wording, mention))]
    if len(alternatives) != 1:
        return None
    mention, (first, second) = alternatives[0]
    values = (first[0], second[0])
    outside_choice = QUOTED_NAME.sub(' ', wording[:first[1]] + ' ' + wording[second[1]:])
    if (mention.scope not in (None, 'record') or values[0] == values[1] or _ALTERNATIVE_FILTER.search(outside_choice)
            or any(item is not mention and item.field.casefold() == mention.field.casefold() for item in mentions)):
        return None
    positions = {index for index, item in enumerate(action.conditions)
                 if FIELD_ALIASES.get(item.field, item.field).casefold() == mention.field.casefold()}
    if (len(action.conditions) - len(positions) >= MAX_SEARCH_CONDITIONS
            or any((condition := action.conditions[index]).value not in values or condition.op != 'eq'
                   or condition.scope != 'record' or condition.unit is not None for index in positions)):
        return None
    _omit_conditions(plan, action, positions)
    plan.requirements = [item for item in plan.requirements if item.path != 'action.combination']
    action.combination = 'and'
    return mention, values


def _only_replaces_value(condition: Condition, mention: ConditionMention, message: str) -> bool:
    if not isinstance(condition.value, str):
        return False
    operand = _text_operand(message, mention.value_start)
    if operand is None or operand[0] != condition.value:
        return False
    tail = message[_VALUE_EDIT_END.match(message, operand[1]).end():].strip(' \t\r\n。.!！')
    prefix = _PRIOR_EMPTY_RESULT.sub('', message[:mention.value_start], count=1)
    field = re.escape(mention.requested)
    if re.fullmatch(r'\s*(?:(?:只|仅)\s*)?(?:(?:把|将|please\s+)\s*)?(?:(?:刚才|上次|原来)的?\s*)?'
                    + field + _SET_VALUE.pattern, prefix, re.I):
        return not tail or KEEP_FILTERS.fullmatch(tail) is not None
    return bool(re.fullmatch(_VALUE_CHOICE, prefix, re.I)
                and re.fullmatch(_named_value_edit(mention.field), tail, re.I))


def verified_value_change(condition: Condition, mention: ConditionMention, previous: SearchAction, message: str) -> bool:
    original = previous_condition(condition, previous)
    field = FIELD_ALIASES.get(condition.field, condition.field)
    return bool(mention.value_update and original and field.casefold() == mention.field.casefold()
                and (condition.op, condition.scope, condition.unit) == (original.op, original.scope, original.unit)
                and (_only_replaces_value(condition, mention, message)
                     or referenced_value_mention(condition, previous, message)))


def check_conditions(plan: QueryPlan, message: str, mentions: list[ConditionMention], *, repair_fields: set[str], reviewed: bool = False,
                     unit_reply: str | None = None, previous: SearchAction | None = None,
                     pending_question: str | None = None, current_message: str | None = None
                     ) -> ConditionCheck:
    action = plan.action
    if isinstance(action, DialogueAction) and (action.tool == 'unsupported' or (reviewed and action.tool == 'clarification')):
        return ConditionCheck([], [])
    referred_value = None
    if not mentions:
        referred_value = _referenced_value(previous, message) if previous and pending_question is None else None
        operand = referred_value[0] if referred_value else _conversation_operand(plan, message, pending_question, previous)
        if operand is not None:
            mentions.append(operand)
    if not isinstance(action, SearchAction):
        if any(mention.explicit for mention in mentions) and re.search(r'实验|\bexperiments?\b', message, re.I):
            repair_fields.add('action')
            return ConditionCheck(['An explicit experiment condition filter requires experiment_search. Preserve the original condition and any host.'], [])
        return ConditionCheck([], [])
    matched = _matched_conditions(plan, message, mentions, unit_reply, previous,
                                  message if current_message is None else current_message)
    if referred_value and previous:
        original = previous.conditions[0]
        matched = [item if (condition.op, condition.scope, condition.unit) == (original.op, original.scope, original.unit)
                   else None for condition, item in zip(action.conditions, matched, strict=True)]
    errors = [
        f'action.conditions[{i}] requires evidence for its paired field, comparison, exact value and any unit or scope.'
        for i, match in enumerate(matched) if match is None
    ]
    missing = [mention for mention in mentions if mention not in matched]
    repair_fields.update(f'action.conditions[{i}]' for i, match in enumerate(matched) if match is None)
    for i in range(len(action.conditions), min(MAX_SEARCH_CONDITIONS, len(action.conditions) + len(missing))):
        repair_fields.add(f'action.conditions[{i}]')
    errors.extend(f'Retain the original {mention.requested} condition with its value and comparison.' for mention in missing)
    wording = QUOTED_NAME.sub(lambda quote: ' ' * len(quote[0]), without_format_examples(message))
    if any(_alternative_operands(without_format_examples(message), mention) for mention in mentions):
        return ConditionCheck(errors, matched, unsupported_combination=True)
    host_terms = [item for item in re.finditer(r'宿主|\bhosts?\b', wording, re.I)
                  if not re.search(r'(?:表头|列名|显示|展示|输出|\b(?:display|show|output)\s+(?:the\s+)?)\s*$',
                                   wording[:item.start()], re.I)
                  and not _DISPLAY_SUFFIX.match(wording, item.end())]
    if host_terms and not action.hosts and not (previous and previous.hosts):
        repair_fields.add('action.hosts[0]')
        errors.append('The host filter was omitted.')
    # Alternatives between hosts are supported. Alternatives crossing filter
    # fields cannot be represented by the same-record AND endpoint.
    operands = [(item.value_start, item.requested, False) for item in mentions]
    operands.extend((item.end(), item[0], True) for item in host_terms)
    operands.sort()
    for left, right in zip(operands, operands[1:]):
        if left[2] and right[2]:
            continue
        if re.search(r'(?:或(?:者)?|\bor\b)\s*(?:(?:the|a)\s+)?(?:条件\s*|(?:record\s+)?condition\s+)?'
                     + re.escape(right[1]) + r'\s*', wording[left[0]:right[0]], re.I):
            return ConditionCheck(errors, matched, unsupported_combination=True)
    value_only = False
    if previous is not None and len(action.conditions) == 1 and not action.hosts and not action.removeConditions and not errors:
        mention = matched[0]
        value_only = bool(mention and verified_value_change(action.conditions[0], mention, previous, message))
    if not reviewed and not value_only and any(mention is not None and mention.needs_review for mention in matched):
        errors.append('Independently check the comparison and scope of the original condition wording. '
                      'Preserve every condition and host, with exact field/value pairs.')
    return ConditionCheck(errors, matched, verified_value_change=value_only)


def normalize_condition_fields(plan: QueryPlan, matches: list[ConditionMention | None]) -> list[str]:
    """Apply the known alias to the validated, request-owned search plan."""
    if not isinstance(plan.action, SearchAction):
        return []
    requested_fields = []
    for condition, mention in zip(plan.action.conditions, matches, strict=True):
        requested_fields.append(mention.requested if mention is not None else condition.field)
        if mention is not None and mention.requested in FIELD_ALIASES:
            condition.field = mention.field
    return requested_fields


_DEFERRED_FIELD_IDENT = r'[A-Za-z][A-Za-z0-9_.:-]{0,59}(?:\([A-Za-z0-9_./%+-]{1,20}\))?'
_PREFIX_DEFERRED_FIELD = re.compile(
    rf'(?:(?:记录级|实验级|全局|整体)?(?:环境)?条件字段)\s*(?:[:：]\s*)?(?<![A-Za-z0-9_])({_DEFERRED_FIELD_IDENT})(?![A-Za-z0-9_(])|'
    rf'\b(?:(?:record|experiment)[-\s]+level\s+)?condition\s+field\s+(?<![A-Za-z0-9_])({_DEFERRED_FIELD_IDENT})(?![A-Za-z0-9_(])',
    re.I,
)
_POSTPOSED_DEFERRED_FIELD = re.compile(
    rf'(?:按|以|根据)\s*(?<![A-Za-z0-9_])({_DEFERRED_FIELD_IDENT})(?![A-Za-z0-9_(])\s*条件字段|'
    rf'\b(?:by|on|for)\s+(?:the\s+)?(?<![A-Za-z0-9_])({_DEFERRED_FIELD_IDENT})(?![A-Za-z0-9_(])\s+condition\s+field\b|'
    rf'(?<![A-Za-z0-9_])({_DEFERRED_FIELD_IDENT})(?![A-Za-z0-9_(])\s+condition\s+field\b',
    re.I,
)
_DEFERRED_STOPWORDS = frozenset({
    'the', 'a', 'an', 'this', 'that', 'exact', 'literal', 'record', 'condition', 'field',
    'value', 'entry', 'string', 'label', 'filter', 'constraint', 'same', 'missing', 'my', 'our',
    'custom', 'other', 'another', 'host', 'first', 'second', 'third', 'required', 'requested',
    'next', 'new', 'specific', 'certain', 'one', 'any', 'some', 'experiment', 'part', 'method',
    'record-level', 'experiment-level', 'global', 'overall', 'effective', 'environmental',
    'and', 'or', 'by', 'on', 'for', 'with', 'in', 'of', 'using', 'target',
    'experimentid', 'methodid', 'recordid', 'doi', 'pmid',
})
_DEFERRED_CLARIFY_CUE = re.compile(
    _VALUE_TO_BE_GIVEN.pattern
    + r'|(?:\b(?:double[-\s]?check|confirm|decide|figure\s+out|not\s+sure|unsure|check\s+which|before\s+you\s+run)\b|'
    r'(?:再|先)?(?:确认|定好|想想|想一下|核实|查一下))',
    re.I,
)
_DEFERRED_NEGATION = re.compile(
    r"(?:不要|不用|不必|无需|别|不按|不是|不为|不等于|不含|排除|除外|去掉|"
    r"\b(?:not|never|without|except|exclud(?:e|es|ing)|omit(?:s|ting)?|(?:do|does|did)\s+not|(?:don|doesn|didn)['’]t)\b|[!≠]=?)",
    re.I,
)
_KNOWN_FIELD_ALIASES = {**FIELD_ALIASES, **_FIELD_DESCRIPTIONS}
_KNOWN_FIELD_TOKENS = re.compile(
    r'(?<![A-Za-z0-9_])(?:'
    + '|'.join(re.escape(k) for k in sorted({*_KNOWN_FIELD_ALIASES, *_KNOWN_FIELD_ALIASES.values()}, key=len, reverse=True))
    + r')(?![A-Za-z0-9_])',
    re.I,
)
_ZH_CONDITION_CONTEXT = re.compile(r'(?:按|以|根据|筛选|过滤|限定|条件|字段|设为|取值|值)')
_EN_TIME_CONDITION_CONTEXT = re.compile(r'\b(?:filter\w*|condition|field|range|above|below|over|under)\b', re.I)
_CASUAL_TIME_BEFORE = re.compile(r'(?:一点|一些|点|\b(?:next|some|this|last|first|second|more|every|any|a)\s+)$', re.I)
_DEFERRED_FIELD_QUOTES = re.compile(rf'["“「『‘\']({_DEFERRED_FIELD_IDENT})["”」』’\']')
_COORDINATED_DEFERRED_FIELD = re.compile(
    rf'\s*(?:[、和及与]|以及|\band\b)\s*(?<![A-Za-z0-9_])({_DEFERRED_FIELD_IDENT})(?![A-Za-z0-9_(])',
    re.I,
)
_DEFERRED_DISPLAY_PREFIX = re.compile(r'(?:输出|展示|显示|返回|保留|包含|表头|列名)\s*(?:的\s*)?$', re.I)


def deferred_condition_field(wording: str) -> str | None:
    """Return a single positively-mentioned condition field name when its value is deferred."""
    masked_for_cue = QUOTED_NAME.sub(' ', wording)
    if not _DEFERRED_CLARIFY_CUE.search(masked_for_cue):
        return None
    unquoted = _DEFERRED_FIELD_QUOTES.sub(lambda m: m[1], wording)
    plain = QUOTED_NAME.sub(' ', unquoted)

    def _is_negated(pos: int) -> bool:
        clause_start = 0
        for sep in _DEFERRED_CLAUSE_END.finditer(plain[:pos]):
            clause_start = sep.end()
        return bool(_DEFERRED_NEGATION.search(plain[clause_start:pos]))

    def _canon_field(raw: str) -> str:
        low = raw.casefold()
        return next(
            (v for k, v in _KNOWN_FIELD_ALIASES.items() if k.casefold() == low),
            next((v for v in _KNOWN_FIELD_ALIASES.values() if v.casefold() == low), raw),
        )

    found: list[str] = []
    prefix_spans: list[tuple[int, int]] = []
    for match in _PREFIX_DEFERRED_FIELD.finditer(plain):
        cand = next((g for g in match.groups() if g), '')
        if not cand or len(cand) > 60 or cand.casefold() in _DEFERRED_STOPWORDS:
            continue
        if _is_negated(match.start()) or _DEFERRED_DISPLAY_PREFIX.search(plain[:match.start()]):
            prefix_spans.append(match.span())
            continue
        if display_operand(plain[:match.start()], plain[match.end():]):
            prefix_spans.append(match.span())
            continue
        prefix_spans.append(match.span())
        found.append(_canon_field(cand))
        tail_pos = match.end()
        while coord := _COORDINATED_DEFERRED_FIELD.match(plain, tail_pos):
            extra = coord[1]
            tail_pos = coord.end()
            if len(extra) <= 60 and extra.casefold() not in _DEFERRED_STOPWORDS:
                found.append(_canon_field(extra))
    for match in _POSTPOSED_DEFERRED_FIELD.finditer(plain):
        if any(s < match.end() and match.start() < e for s, e in prefix_spans):
            continue
        cand = next((g for g in match.groups() if g), '')
        if not cand or len(cand) > 60 or cand.casefold() in _DEFERRED_STOPWORDS:
            continue
        if _is_negated(match.start()) or _DEFERRED_DISPLAY_PREFIX.search(plain[:match.start()]):
            continue
        if display_operand(plain[:match.start()], plain[match.end():]):
            continue
        found.append(_canon_field(cand))
    for match in _KNOWN_FIELD_TOKENS.finditer(plain):
        token = match[0]
        if token == '时间' or token.casefold() == 'time':
            clause_start = 0
            for sep in _DEFERRED_CLAUSE_END.finditer(plain[:match.start()]):
                clause_start = sep.end()
            tail = _DEFERRED_CLAUSE_END.search(plain, match.end())
            clause = plain[clause_start:tail.start() if tail else len(plain)]
            if _CASUAL_TIME_BEFORE.search(plain[clause_start:match.start()]):
                continue
            if token == '时间' and not _ZH_CONDITION_CONTEXT.search(clause):
                continue
            if token == 'time' and not _EN_TIME_CONDITION_CONTEXT.search(clause):
                continue
        if _is_negated(match.start()):
            continue
        found.append(_canon_field(token))
    unique = list(dict.fromkeys(found))
    return unique[0] if len(unique) == 1 else None
