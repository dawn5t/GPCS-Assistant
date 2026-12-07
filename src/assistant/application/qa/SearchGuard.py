"""Ground and guard experiment_search proposals, chained bounds, and multi-turn revisions."""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re
from typing import Literal

from assistant.application.qa.ActionGuard import (
    AFTER_TABLE, ClarifyTask, DialogueReply, ExecutePlan, GuardOutcome, RetryFeedback, SwitchToNew,
    is_readonly_or_external, requests_complete,
)
from assistant.application.qa.AssociationIntent import requests_record_listing
from assistant.application.qa.QueryIntent import (
    QUOTED_NAME, display_operand, numbered_mentions, without_format_examples,
)
from assistant.application.qa.RecordProjection import matched_experiment_rows, record_projection
from assistant.application.qa.Validation import (
    SPECIES_ALIASES, host_change_operands, host_label_in, identifies_successful_task,
)
from assistant.application.query.QueryPlan import (
    Condition, DialogueAction, Host, MAX_SEARCH_CONDITIONS, PlannedQuery, QueryPlan, SearchAction, V2Proposal,
)
from assistant.domain.Vocabulary import CONDITION_FIELD_ALIASES, HOST_GROUP_ALIASES, HOST_GROUP_TERMS, UNIT_ALIASES


@dataclass(frozen=True)
class PendingSearchState:
    question: str
    missing: Literal['condition', 'unit']
    plan: QueryPlan | None = None
    revision_base: PlannedQuery | None = None
    condition_field: str | None = None
    condition_options: tuple[str, str] | None = None


_EXTRA_FIELD_ALIASES: dict[str, str] = {
    **CONDITION_FIELD_ALIASES,
    '温度': 'Temperature',
    '时间': 'Time',
}
_SEARCH_SPECIES_ALIASES: dict[str, tuple[str, ...]] = {
    canonical: (
        *aliases,
        *(('S. cerevisiae',) if canonical == 'Saccharomyces cerevisiae' else ()),
        *(('E. coli',) if canonical == 'Escherichia coli' else ()),
    )
    for canonical, aliases in SPECIES_ALIASES.items()
}
_CANONICAL_KNOWN_FIELDS: dict[str, str] = {
    'medium': 'Medium',
    'temperature': 'Temperature',
    'time': 'Time',
}
_FIELD_TO_ALIASES: dict[str, tuple[str, ...]] = {}
for _alias, _canon in _EXTRA_FIELD_ALIASES.items():
    _FIELD_TO_ALIASES.setdefault(_canon.casefold(), ())
    _FIELD_TO_ALIASES[_canon.casefold()] = (*_FIELD_TO_ALIASES[_canon.casefold()], _alias)

_ALL_UNIT_MAP: dict[str, str] = {}
for _canon_unit, _u_aliases in UNIT_ALIASES.items():
    _ALL_UNIT_MAP[_canon_unit.casefold()] = _canon_unit
    for _ua in _u_aliases:
        _ALL_UNIT_MAP[_ua.casefold()] = _canon_unit
for _extra_u, _extra_canon in (
    ('°c', 'C'), ('℃', 'C'), ('celsius', 'C'),
    ('f', 'F'), ('°f', 'F'), ('℉', 'F'), ('k', 'K'),
    ('hr', 'h'), ('hrs', 'h'), ('hour', 'h'), ('hours', 'h'),
    ('mins', 'min'), ('minute', 'min'), ('minutes', 'min'),
    ('s', 's'), ('sec', 's'), ('secs', 's'), ('second', 's'), ('seconds', 's'), ('秒', 's'),
    ('d', 'd'), ('day', 'd'), ('days', 'd'), ('天', 'd'),
):
    _ALL_UNIT_MAP.setdefault(_extra_u, _extra_canon)

_TEMP_UNITS = frozenset(('C', 'F', 'K'))
_TIME_UNITS = frozenset(('s', 'min', 'h', 'd'))

_CLAUSE_END = re.compile(r'[，,。；;！？!?\n]|(?<![A-Z])\.(?=\s|$)|(?<=[A-Z]{2})\.(?=\s|$)|\.(?=\s+(?![a-z])|$)')
_PAREN_EXAMPLE = re.compile(
    r'[（(]\s*(?:例如|比如|举例(?:说明)?|示例\s*[:：]|\be\.g\.|\bfor\s+example\b)[^）)\n]*[）)]',
    re.I,
)
_CLAUSE_EXAMPLE = re.compile(
    r'(?:^|[，,。；;：:\s])(?:例如|比如|举例(?:说明)?|示例\s*[:：]|\be\.g\.|\bfor\s+example\b)'
    r'\s*[:：，,]?\s*(?:(?!(?:实际|真正|不过|但是|\b(?:actually|but)\b))[^，,。；;！？!?\n])*',
    re.I,
)
_HEADER_MENTION = re.compile(
    r'表头|列名|列标题|\b(?:header|heading|caption|column\s+(?:label|name|title))\b',
    re.I,
)
_LITERAL_FIELD_HINT = re.compile(r'字面字段|原样字段|\bliteral\s+field\b', re.I)
_COMPLETE_SEARCH = re.compile(
    r'(?:所有|全部|完整)(?:的)?(?:命中|匹配|符合条件)?(?:的)?实验|'
    r'\b(?:all|every)\s+(?:(?:the|matching|matched|qualifying)\s+)*experiments?\b',
    re.I,
)
_METHOD_REQUEST = re.compile(
    r'登记(?:的)?方法|方法(?:编号|名称|名|信息|详情|ID)|附上方法|带(?:上)?方法|'
    r'\b(?:registered\s+methods?|method\s*(?:IDs?|names?|details?)|include\s+methods?|with\s+(?:their\s+)?methods?)\b',
    re.I,
)
_METHOD_NEGATION = re.compile(
    r'(?:不要|不用|无需|不含|去掉|移除|不查|不列|排除)\s*(?:登记(?:的)?)?方法|'
    r"\b(?:without|no|omit|exclude|drop|don['’]t\s+(?:include|show))\s+(?:(?:the|registered)\s+)?methods?\b",
    re.I,
)
_CROSS_RECORD = re.compile(
    r'不同记录|跨记录|可以不是同一条记录|不必(?:在)?同一条记录|无需同一条记录|'
    r'\b(?:different|separate|across)\s+records?\b',
    re.I,
)
_HOST_FILTER_CUE = re.compile(
    r'宿主(?:标签|全称|全名|名称)?\s*(?:为|是|等于|限定为|[=＝])|'
    r'\bhost(?:\s+label)?\s*(?:is|equals?|=)\b',
    re.I,
)
_HOST_REMOVE_CUE = re.compile(
    r'(?:去掉|去除|删掉|删除|移除|取消|解除|放开|撤销|不限|不要)\s*宿主|'
    r'\b(?:remove|drop|delete|clear|lift|relax|waive)\s+(?:the\s+)?host(?:\s+(?:filter|restriction|constraint))?\b|\bany\s+host\b',
    re.I,
)
_NEGATED_CONDITION_OP = re.compile(
    r'!=|≠|不等于|不为|不叫|不是\s*(?:["“「『]|$)|'
    r'\b(?:not\s+equal(?:\s+to)?|does\s+not\s+(?:equal|contain)|doesn[\'’]t\s+(?:equal|contain)|is\s+not|isn[\'’]t)\b',
    re.I,
)
_NEGATED_CONTAINS = re.compile(r'不(?:含|包含)', re.I)
_BOUND_CONTEXT = re.compile(
    r'下界|下限|上界|上限|大于|小于|边界|\b(?:lower|upper|bound|exclusive|strictly)\b',
    re.I,
)
_LOWER_SIDE = re.compile(r'下界|下限|最低(?:值|限)?|\blower(?:\s+bound|\s+limit)?\b', re.I)
_UPPER_SIDE = re.compile(r'上界|上限|最高(?:值|限)?|\bupper(?:\s+bound|\s+limit)?\b', re.I)
_REMOVE_VERB = re.compile(
    r'去掉|去除|删掉|删除|移除|取消|放开|解除|撤销|撤掉|撤除|免除|不要|不用|不限|不按|'
    r'\b(?:remove|drop|delete|clear|without|lift|relax|loosen|waive|omit|exclude|unset|strip)\b',
    re.I,
)
_UNSPECIFIED_REMOVAL = re.compile(
    r'^(?:请\s*)?(?:帮我\s*)?(?:只\s*)?(?:删掉?|去掉|移除|取消)\s*(?:那|这|刚才那)(?:一)?(?:条|个)(?:条件|筛选)?\s*[。.!！]?$|'
    r'^(?:please\s+)?(?:remove|drop|delete)\s+(?:that|this|the|one)(?:\s+(?:one|filter|condition))?\s*[.!]?$',
    re.I,
)
_REMOVE_BOTH = re.compile(r'全部|所有|两[条个]|都(?:去掉|删)|both|all', re.I)
_NEW_TOPIC_SIGNAL = re.compile(
    r'^\s*(?:算了|换(?:个|一个)?(?:问题|话题|题)|先不查(?:这|那)|另查|(?:请)?改查|'
    r'(?:never\s+mind|forget\s+that|new\s+(?:question|task)|different\s+question|switch\s+to)\b)',
    re.I,
)
_CANNOT_SUPPLY = re.compile(
    r'(?:暂时|还)?(?:没有|没法|无法|不能|不知|不确定)(?:提供|给出|知道)|'
    r'\b(?:cannot|can[\'’]t|unable\s+to|don[\'’]t\s+have|not\s+yet|unsure)\b',
    re.I,
)
_DEFERRED_VALUE = re.compile(
    r'(?:下一轮|稍后|之后|待会|等下|回头)(?:再)?(?:告诉|提供|给出|发|补(?:充|上)?|输入|填写)|'
    r'等我(?:确认|定好|想好)?(?:再)?(?:补(?:充|上)?|提供|给出|告诉|发|确认|定好)|'
    r'(?:还没|尚未|暂未)(?:有)?(?:提供|给出|输入|填写|填|写|定(?:好)?|确定|决定|想好|敲定|指定)|'
    r'\b(?:will\s+(?:send|tell|supply|provide|enter|give|add|confirm|decide)|'
    r'still\s+need\s+to\s+(?:tell|supply|provide|enter|decide|confirm)|'
    r'(?:have\s+not|haven[\'’]t)\s+(?:supplied|provided|entered|typed|given|added|filled\s+in|specified|decided|chosen|settled|finalized|confirmed)|'
    r'not\s+(?:yet\s+)?(?:supplied|provided|entered|given|specified|decided|chosen|settled|finalized|confirmed)|'
    r'not\s+(?:supplied|provided|entered|given|specified|decided|chosen|settled|finalized|confirmed)\s+yet|'
    r'wait\s+(?:until\s+(?:I|we)|for\s+(?:me|us)\s+to)\s+(?:supply|provide|give|confirm|decide|add|send)|'
    r'supply\s+that\s+entry\s+next)\b',
    re.I,
)
_REVISION_CUES = re.compile(
    r'照旧|不变|保持|沿用|保留|还是|仍然|改成|改为|换成|换为|去掉|去除|删掉|删除|移除|放开|解除|撤销|'
    r'下界|下限|上界|上限|另外|再加|新增|加上|'
    r'\b(?:keep|retain|unchanged|same|still|change|replace|switch|update|remove|drop|delete|'
    r'lift|relax|loosen|waive|omit|lower|upper|add|also)\b',
    re.I,
)
_AFTER_TABLE = AFTER_TABLE
_DISPLAY_EDIT_CUE = re.compile(
    r'列|表格|表后|来源|格式|字段|\b(?:columns?|table|brief|sources?|after\s+table)\b',
    re.I,
)
_SCOPE_EXPERIMENT = re.compile(r'整体|全局|实验级|实验整体|\b(?:overall|global|experiment[-\s]+level)\b', re.I)
_SCOPE_RECORD = re.compile(
    r'同一(?:条)?记录|记录(?:级|内|中|条件)|\b(?:same\s+record|record[-\s]+level|in\s+(?:the\s+)?(?:same\s+)?record)\b',
    re.I,
)
_SCOPE_EFFECTIVE = re.compile(r'有效(?:条件|值)?|\beffective\b', re.I)

# Comparison operators ordered longest-first.
_OP_GTE = re.compile(
    r'>=|≥|大于(?:或)?等于|不小于|不低于|至少|不少于|最低(?:为|是)?|\b(?:at\s+least|greater\s+than\s+or\s+equal(?:\s+to)?)\b',
    re.I,
)
_OP_GT = re.compile(
    r'>(?!\s*=)|大于(?!或?等于)|高于|超过|多于|'
    r'\b(?:greater\s+than(?!\s+or\s+equal)|above|more\s+than|over(?=\s*(?:$|[+-]?(?:\d|\.\d))))\b',
    re.I,
)
_OP_LTE = re.compile(
    r'<=|≤|小于(?:或)?等于|不大于|不超过|至多|最多|最高(?:为|是)?|\b(?:at\s+most|less\s+than\s+or\s+equal(?:\s+to)?)\b',
    re.I,
)
_OP_LT = re.compile(
    r'<(?!\s*=)|小于(?!或?等于)|低于|少于|'
    r'\b(?:less\s+than(?!\s+or\s+equal)|below|under(?=\s*(?:$|[+-]?(?:\d|\.\d))))\b',
    re.I,
)
_OP_CONTAINS = re.compile(r'(?<!不)(?:包含|含有)|带有|\b(?:contains?|containing|includes?|substring)\b', re.I)
_BOUND_INCLUSIVE_HINT = re.compile(r'(?:^|[\s，,（(])含(?!有)|包含边界|含边界|\binclusive\b', re.I)
_BOUND_EXCLUSIVE_HINT = re.compile(r'不含(?!有)|不包含边界|不含边界|严格|\b(?:exclusive|strictly)\b', re.I)

# Explicit condition/bound scanner for anti-omission & >3 detection.
_EXPLICIT_CLAUSE_CMP = re.compile(
    r'(?:(?:(?<![A-Za-z0-9_])[A-Za-z][A-Za-z0-9_.-]{0,59}|培养基|温度|时间|"Q")\s*'
    r'(?:>=|<=|!=|≠|==|[=＝><≥≤]|大于等于|小于等于|大于|小于|不低于|不超过|不小于|不大于|'
    r'完整等于|精确等于|完全等于|等于|(?<!不)(?:包含|含有)|叫|名为|为|是|'
    r'\b(?:equals?|equal\s+to|contains?|above|below|greater\s+than(?:\s+or\s+equal(?:\s+to)?)?|'
    r'less\s+than(?:\s+or\s+equal(?:\s+to)?)?|at\s+least|at\s+most)\b|'
    r'[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?\s*(?:以上|及以上|以下|及以下|\bor\s+(?:higher|more|greater|lower|less|fewer)\b)))|'
    r'(?:(?:且|并且|并|而且|,|，|\band\b)\s*'
    r'(?:>=|<=|!=|≠|[><≥≤]|大于等于|小于等于|大于|小于|不低于|不超过|不小于|不大于|'
    r'\b(?:above|below|at\s+least|at\s+most|greater\s+than(?:\s+or\s+equal(?:\s+to)?)?|'
    r'less\s+than(?:\s+or\s+equal(?:\s+to)?)?)\b)\s*[+-]?\d)',
    re.I,
)
_LEADING_CHAIN_CMP = re.compile(
    r'^\s*(?:且|并且|并|而且|以及|再|并且)?\s*'
    r'(?:>=|<=|!=|≠|[><≥≤]|大于等于|小于等于|大于|小于|不低于|不超过|不小于|不大于|'
    r'\b(?:above|below|at\s+least|at\s+most|greater\s+than(?:\s+or\s+equal(?:\s+to)?)?|'
    r'less\s+than(?:\s+or\s+equal(?:\s+to)?)?)\b)\s*[+-]?\d',
    re.I,
)
_REV_ASSIGN_CMP = re.compile(
    r'(?:(?<![A-Za-z0-9_])[A-Za-z][A-Za-z0-9_.-]{0,59}|培养基|温度|时间|"Q")\s*'
    r'(?:(?:上|下)[界限])?\s*'
    r'(?:(?:从|由)\s*[^，,。；;]{1,30}?\s*)?'
    r'(?:改[成为]|换[成为]|调(?:整)?[成为]|设(?:置)?[成为]|'
    r'\b(?:change(?:d)?|update(?:d)?|set|switch(?:ed)?)\s+(?:from\s+\S+\s+)?to\b)',
    re.I,
)
_NON_CONDITION_HEADS = frozenset((
    'experiment', 'experiments', 'host', 'hosts', 'record', 'records', 'part', 'parts', 'method', 'methods',
    'which', 'what', 'there', 'it', 'that', 'this', 'result', 'results', 'value', 'values',
    'source', 'sources', 'link', 'links', 'reference', 'references', 'column', 'columns',
    'field', 'fields', 'table', 'row', 'rows', 'id', 'ids', 'name', 'names', 'where', 'with',
))
_OPTION_NEGATION = re.compile(
    r'(?:不是|不要|别选|不选|别|排除|除去|\b(?:not|no|never|except|exclude\w*|don[\'’]t|do\s+not)\b)'
    r'(?:选|用|查|看|选择|查询|\s+(?:use|pick|select|choose|check))?\s*$',
    re.I,
)
_OPTION_UNDECIDED = re.compile(
    r'还没(?:有)?(?:决定|选定|确定)|不确定|不知道|\b(?:undecided|not\s+sure|unsure|haven[\'’]t\s+decided)\b',
    re.I,
)
_ORDINAL_ONE = re.compile(r'^(?:选\s*)?(?:1|第\s*[一1１]\s*[个项]|前面?那(?:一)?[个项]|(?:the\s+)?first(?:\s+one)?)\s*[。.!！]?$', re.I)
_ORDINAL_TWO = re.compile(r'^(?:选\s*)?(?:2|第\s*[二2２]\s*[个项]|后面?那(?:一)?[个项]|(?:the\s+)?second(?:\s+one)?)\s*[。.!！]?$', re.I)


def search_read(proposal: V2Proposal) -> bool:
    return isinstance(proposal.action, SearchAction)


def is_unspecified_removal(message: str) -> bool:
    plain = QUOTED_NAME.sub(' ', strip_examples(message)).strip()
    return bool(_UNSPECIFIED_REMOVAL.fullmatch(plain))


def strip_examples(message: str) -> str:
    base = without_format_examples(message)
    base = _PAREN_EXAMPLE.sub(lambda m: ' ' * len(m[0]), base)
    return _CLAUSE_EXAMPLE.sub(lambda m: ' ' * len(m[0]), base)


def _split_clauses(text: str) -> list[tuple[int, int, str]]:
    masked = QUOTED_NAME.sub(lambda m: ' ' * len(m[0]), text)
    clauses: list[tuple[int, int, str]] = []
    pos = 0
    for match in _CLAUSE_END.finditer(masked):
        clauses.append((pos, match.start(), text[pos:match.start()]))
        pos = match.end()
    if pos < len(text):
        clauses.append((pos, len(text), text[pos:]))
    return clauses


def _requests_methods(wording: str) -> bool:
    plain = QUOTED_NAME.sub(' ', wording)
    for _, _, clause in _split_clauses(plain):
        if _HEADER_MENTION.search(clause) or _METHOD_NEGATION.search(clause):
            continue
        if _METHOD_REQUEST.search(clause):
            return True
    return False


def _canonical_field(field: str, wording: str) -> tuple[str, str]:
    """Return (canonical_field, requested_field) respecting literal field declarations."""
    stripped = field.strip()
    if _LITERAL_FIELD_HINT.search(wording):
        return stripped, stripped
    if stripped in _EXTRA_FIELD_ALIASES:
        return _EXTRA_FIELD_ALIASES[stripped], stripped
    lowered = stripped.casefold()
    if lowered in _CANONICAL_KNOWN_FIELDS:
        canon = _CANONICAL_KNOWN_FIELDS[lowered]
        # Prefer Chinese alias as requested_field if user wrote only the alias (e.g. 培养基).
        if not re.search(r'(?<![A-Za-z0-9_])' + re.escape(canon) + r'(?![A-Za-z0-9_])', wording, re.I):
            for alias in _FIELD_TO_ALIASES.get(lowered, ()):
                if alias in wording:
                    return canon, alias
        return canon, canon
    return stripped, stripped


_LOCAL_FIELD_NEGATION = re.compile(
    r"(?:(?:不要|不用|不必|无需|别|不按|忽略|去掉|排除)(?:\s*(?:再)?(?:按|以|根据|用|筛选|过滤))?|"
    r"\b(?:not|never|without|exclud(?:e|es|ing)|(?:do|does|did)\s+not|(?:don|doesn|didn)['’]t)"
    r"(?:\s+(?:filter(?:ing)?|restrict(?:ing)?|search(?:ing)?))?(?:\s+(?:by|on|for|with))?(?:\s+the)?)"
    r"(?:\s*(?:(?:记录级|实验级|全局|整体)?(?:环境)?条件(?:字段)?(?:\s*[:：])?|"
    r"(?:(?:record|experiment)[-\s]+level\s+)?condition(?:\s+field)?))?$",
    re.I,
)
_DEFERRED_DISPLAY_PREFIX = re.compile(r'(?:输出|展示|显示|返回|保留|包含|表头|列名)\s*(?:的\s*)?$', re.I)


def _field_clause_negated(before: str) -> bool:
    return bool(_LOCAL_FIELD_NEGATION.search(before.rstrip()))


def _field_appears_positively(canon_field: str, wording: str) -> bool:
    """Verify the condition field or its alias occurs as a filter (quoted or unquoted, not header/negated)."""
    names = [canon_field, *_FIELD_TO_ALIASES.get(canon_field.casefold(), ())]
    name_set = {name.casefold() for name in names}
    # Check exact quoted custom field names first (e.g. 条件字段 "UnregisteredFieldForRetest" 等于 "abc").
    for _, _, clause in _split_clauses(wording):
        if _HEADER_MENTION.search(clause):
            continue
        for quote in QUOTED_NAME.finditer(clause):
            if quote[0][1:-1].strip().casefold() not in name_set:
                continue
            before = clause[:quote.start()]
            if display_operand(before, clause[quote.end():]):
                continue
            if _field_clause_negated(before):
                continue
            return True
    plain = QUOTED_NAME.sub(' ', wording)
    for _, _, clause in _split_clauses(plain):
        if _HEADER_MENTION.search(clause):
            continue
        for name in names:
            if name.isascii():
                right = r'(?![A-Za-z0-9_])' if canon_field.casefold() in _CANONICAL_KNOWN_FIELDS else r'(?![A-Za-z0-9_(])'
                pat = re.compile(r'(?<![A-Za-z0-9_])' + re.escape(name) + right, re.I)
            else:
                pat = re.compile(re.escape(name))
            for match in pat.finditer(clause):
                before = clause[:match.start()]
                if display_operand(before, clause[match.end():]):
                    continue
                if _field_clause_negated(before):
                    continue
                return True
    return False


_LITERAL_HOST_CUE = re.compile(
    r'宿主(?:标签|全称|全名|名称)?(?:必须)?\s*(?:精确(?:写作|匹配|为|是)?|字面|标签)|'
    r'(?:精确(?:写作|匹配)?|字面)\s*宿主|宿主标签|'
    r'\b(?:host\s+label|exact\s+host(?:\s+label)?|literal\s+host(?:\s+label)?)\b',
    re.I,
)
_DEFERRED_FIELD_STOPWORDS = frozenset({
    'the', 'a', 'an', 'this', 'that', 'same', 'exact', 'literal', 'missing', 'required',
    'custom', 'pending', 'condition', 'record', 'level', 'string', 'entry', 'input', 'one',
    'target', 'field', 'value', 'host', 'other', 'another',
    'record-level', 'experiment-level', 'global', 'overall', 'effective', 'environmental',
    'and', 'or', 'by', 'on', 'for', 'with', 'in', 'of', 'using',
    'experimentid', 'methodid', 'recordid', 'doi', 'pmid',
})
_DEFERRED_FIELD_IDENT = r'[A-Za-z][A-Za-z0-9_.:-]{0,59}(?:\([A-Za-z0-9_./%+-]{1,20}\))?'
_DEFERRED_FIELD_QUOTES = re.compile(rf'["“「『‘\']({_DEFERRED_FIELD_IDENT})["”」』’\']')
_COORDINATED_DEFERRED_FIELD = re.compile(
    rf'\s*(?:[、和及与]|以及|\band\b)\s*(?<![A-Za-z0-9_])({_DEFERRED_FIELD_IDENT})(?![A-Za-z0-9_(])',
    re.I,
)
_LEADING_COORDINATED_FIELD = re.compile(
    rf'(?<![A-Za-z0-9_])({_DEFERRED_FIELD_IDENT})(?![A-Za-z0-9_(])\s*(?:[、和及与]|以及|\band\b)\s*$',
    re.I,
)
_PREFIX_DEFERRED_FIELD_IN_WORDING = re.compile(
    rf'(?:(?:记录级|实验级|全局|整体)?(?:环境)?条件字段)\s*(?:[:：]\s*)?(?<![A-Za-z0-9_])({_DEFERRED_FIELD_IDENT})(?![A-Za-z0-9_(])|'
    rf'\b(?:(?:record|experiment)[-\s]+level\s+)?condition\s+field\s+(?<![A-Za-z0-9_])({_DEFERRED_FIELD_IDENT})(?![A-Za-z0-9_(])',
    re.I,
)
_POSTPOSED_DEFERRED_FIELD_IN_WORDING = re.compile(
    rf'(?:按|以|根据)\s*(?<![A-Za-z0-9_])({_DEFERRED_FIELD_IDENT})(?![A-Za-z0-9_(])\s*条件字段|'
    rf'\b(?:by|on|for)\s+(?:the\s+)?(?<![A-Za-z0-9_])({_DEFERRED_FIELD_IDENT})(?![A-Za-z0-9_(])\s+condition\s+field\b|'
    rf'(?<![A-Za-z0-9_])({_DEFERRED_FIELD_IDENT})(?![A-Za-z0-9_(])\s+condition\s+field\b',
    re.I,
)
_DEFERRED_ITEM_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        rf'(?<![A-Za-z0-9_])({_DEFERRED_FIELD_IDENT})(?![A-Za-z0-9_(])\s*(?:的\s*(?:目标)?(?:取)?值|(?:目标)?(?:取)?值|条件|筛选|未|还没|尚未)',
        re.I,
    ),
    re.compile(
        rf'(?<![A-Za-z0-9_])({_DEFERRED_FIELD_IDENT})(?![A-Za-z0-9_(])\s+(?:(?:target\s+)?(?:value|entry|constraint|filter)|not\s+(?:yet\s+)?(?:provided|decided|specified|given|supplied|chosen|confirmed|set))',
        re.I,
    ),
    re.compile(
        rf'(?:\bfor\s+(?:the\s+)?|(?:条件字段|条件)\s*)(?<![A-Za-z0-9_])({_DEFERRED_FIELD_IDENT})(?![A-Za-z0-9_(])',
        re.I,
    ),
    re.compile(rf'^\s*({_DEFERRED_FIELD_IDENT})\s*$', re.I),
)


def _normalize_host_list(hosts: list[Host], wording: str) -> tuple[list[Host], str | None]:
    normalized: list[Host] = []
    keep_literal = bool(_LITERAL_HOST_CUE.search(wording))
    for host in hosts:
        val = host.value.strip()
        if host.match == 'group':
            mapped = HOST_GROUP_ALIASES.get(val.casefold())
            if mapped is None:
                return [], f'Unknown host group "{val}". Use an exact host label or a supported group.'
            normalized.append(Host(value=mapped, match='group'))
        else:
            if not keep_literal:
                # Only canonicalize vernacular names or case-normalize the binomial; preserve literal abbreviations like E. coli.
                for canonical, aliases in SPECIES_ALIASES.items():
                    if val in aliases or val.casefold() in {a.casefold() for a in aliases} or val.casefold() == canonical.casefold():
                        val = canonical
                        break
            normalized.append(Host(value=val, match='exact'))
    return normalized, None


def _host_grounded(host: Host, wording: str, *, keep_literal: bool | None = None) -> bool:
    if host.match == 'group':
        terms = [k for k, v in HOST_GROUP_ALIASES.items() if v == host.value]
        return any(re.search(re.escape(t), wording, re.I) for t in terms)
    literal_mode = bool(_LITERAL_HOST_CUE.search(wording)) if keep_literal is None else keep_literal
    candidates = (host.value,) if literal_mode else (host.value, *_SEARCH_SPECIES_ALIASES.get(host.value, ()))
    for label in candidates:
        if not host_label_in(label, wording):
            continue
        # Ensure not only negated or inside a column header.
        for _, _, clause in _split_clauses(wording):
            if _HEADER_MENTION.search(clause) or not host_label_in(label, clause):
                continue
            plain = QUOTED_NAME.sub(' ', clause)
            if re.search(r'(?:不要|排除|不是|非|\b(?:not|exclude)\b)\s*(?:宿主\s*(?:为|是)?)?\s*' + re.escape(label), plain, re.I):
                continue
            return True
    return False


def _wording_hosts_count(wording: str) -> int:
    plain = QUOTED_NAME.sub(' ', wording)
    mentioned_species: set[str] = set()
    for canonical, aliases in _SEARCH_SPECIES_ALIASES.items():
        for name in (canonical, *aliases):
            if host_label_in(name, wording):
                mentioned_species.add(canonical)
                break
    mentioned_groups: set[str] = set()
    for alias, group in HOST_GROUP_ALIASES.items():
        # Do not double-count a host group word when a concrete member species is already named.
        group_terms = HOST_GROUP_TERMS.get(group, ())
        if any(term.casefold() in sp.casefold() for sp in mentioned_species for term in group_terms):
            continue
        if alias == '酵母' and '酿酒酵母' in plain and not re.search(r'(?<!酿酒)酵母', plain):
            continue
        if re.search((r'(?<![A-Za-z])' + re.escape(alias) + r'(?![A-Za-z])') if alias.isascii() else re.escape(alias), plain, re.I):
            mentioned_groups.add('group:' + group)
    total = len(mentioned_species) + len(mentioned_groups)
    if total:
        return total
    if _HOST_FILTER_CUE.search(plain):
        return 1
    return 0


def _find_value_matches(value: str | int | float, wording: str, *, op: str) -> list[tuple[int, int, str]]:
    """Return list of (start, end, clause_text) for strictly bounded positive value hits."""
    hits: list[tuple[int, int, str]] = []
    clauses = _split_clauses(wording)
    quotes = list(QUOTED_NAME.finditer(wording))
    quoted_spans = [(m.start(), m.end()) for m in quotes]
    entity_spans = [m.span() for _, m in numbered_mentions(wording, literal_operands=True)]

    def clause_for(pos: int) -> tuple[int, str] | None:
        for cs, ce, ct in clauses:
            if cs <= pos <= ce:
                return cs, ct
        return None

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        target_dec = Decimal(str(value))
        num_pat = re.compile(
            r'(?<![A-Za-z0-9_.+/-])([+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?)'
            r'(?=(?:\s*(?:°?[CFK]|℃|℉|hrs?|hours?|mins?|minutes?|secs?|seconds?|days?|[hdsm])\b|[^A-Za-z0-9_./\-]|$))',
            re.I,
        )
        for match in num_pat.finditer(wording):
            if any(qs <= match.start() and match.end() <= qe for qs, qe in quoted_spans):
                continue
            if any(es <= match.start() and match.end() <= ee for es, ee in entity_spans):
                continue
            # Reject slicing out of tokens like 0.2%_16h where %_ follows immediately.
            tail = wording[match.end():]
            if re.match(r'%[A-Za-z0-9_]', tail):
                continue
            try:
                if Decimal(match[1]) != target_dec:
                    continue
            except InvalidOperation:
                continue
            loc = clause_for(match.start())
            if not loc:
                continue
            cs, ct = loc
            rel_s, rel_e = match.start() - cs, match.end() - cs
            if _HEADER_MENTION.search(ct) or display_operand(ct[:rel_s], ct[rel_e:]):
                continue
            hits.append((match.start(), match.end(), ct))
        return hits

    # String value: exact case-sensitive quoted or strictly bounded unquoted.
    if not isinstance(value, str) or not value.strip():
        return []
    for match in quotes:
        inner = match[0][1:-1]
        if inner != value:
            continue
        loc = clause_for(match.start())
        if not loc:
            continue
        cs, ct = loc
        rel_s, rel_e = match.start() - cs, match.end() - cs
        if _HEADER_MENTION.search(ct) or display_operand(ct[:rel_s], ct[rel_e:]):
            continue
        hits.append((match.start(), match.end(), ct))
    if hits:
        return hits

    right_boundary = r'(?![A-Za-z0-9_/-]|\.(?!\s|$))' if value.endswith('%') else r'(?![A-Za-z0-9_%/-]|\.(?!\s|$))'
    pat = re.compile(r'(?<![A-Za-z0-9_.+/\-])' + re.escape(value) + right_boundary)
    for match in pat.finditer(wording):
        if any(qs <= match.start() and match.end() <= qe for qs, qe in quoted_spans):
            continue
        loc = clause_for(match.start())
        if not loc:
            continue
        cs, ct = loc
        rel_s, rel_e = match.start() - cs, match.end() - cs
        if _HEADER_MENTION.search(ct) or display_operand(ct[:rel_s], ct[rel_e:]):
            continue
        hits.append((match.start(), match.end(), ct))
    return hits


def _local_op_window(wording: str, start: int, end: int) -> tuple[str, str]:
    """Extract the immediate comparison prefix and short suffix around one value occurrence."""
    # Look back up to the nearest conjunction/delimiter inside the same clause.
    clause_start = 0
    for sep in _CLAUSE_END.finditer(wording[:start]):
        clause_start = sep.end()
    before = wording[clause_start:start]
    # Split on chained conjunctions ("且", "并", "、", "and", "到", "至") so chained bounds see only their own op.
    chain_split = list(re.finditer(r'(?:[、；;]|且|并且|并|而且|到|至|\band\b)', before, re.I))
    if chain_split:
        before = before[chain_split[-1].end():]
    after_end = len(wording)
    tail_sep = _CLAUSE_END.search(wording, end)
    if tail_sep:
        after_end = tail_sep.start()
    after = wording[end:min(after_end, end + 32)]
    return before, after


def _check_op_alignment(op: str, before: str, after: str, clause: str) -> str | None:
    """Verify proposed op direction and inclusivity match local wording."""
    if _NEGATED_CONDITION_OP.search(before):
        return 'UNSUPPORTED_NEGATION'
    if _NEGATED_CONTAINS.search(before) and not _BOUND_CONTEXT.search(clause):
        return 'UNSUPPORTED_NEGATION'

    has_gte = bool(_OP_GTE.search(before) or re.match(r'\s*(?:以上|及以上|\bor\s+(?:higher|more|greater)\b)', after, re.I))
    has_gt = bool(_OP_GT.search(before)) and not has_gte
    has_lte = bool(_OP_LTE.search(before) or re.match(r'\s*(?:以下|及以下|\bor\s+(?:lower|less|fewer)\b)', after, re.I))
    has_lt = bool(_OP_LT.search(before)) and not has_lte
    has_contains = bool(_OP_CONTAINS.search(before))
    has_exact_eq = bool(re.search(r'完整等于|精确等于|完全等于|==|(?<![<>!])=(?!=)|＝|\bexact(?:ly)?\b', before, re.I))
    direct_eq_tail = bool(re.search(
        r'(?:完整等于|精确等于|完全等于|等于|为|是|==|(?<![<>!])=(?!=)|＝|\b(?:equals?|equal\s+to)\b)\s*(?:["“「『‘\']\s*)?$',
        before, re.I,
    ))
    if op == 'eq' and direct_eq_tail and not (has_gte or has_lte):
        has_gt = False
        has_lt = False

    # Bound-side wording like "下界改成含 42" or "上限改成 65".
    if _BOUND_INCLUSIVE_HINT.search(before) and not _BOUND_EXCLUSIVE_HINT.search(before):
        if _LOWER_SIDE.search(clause) and op == 'gt':
            return 'The wording requests an inclusive lower bound (gte).'
        if _UPPER_SIDE.search(clause) and op == 'lt':
            return 'The wording requests an inclusive upper bound (lte).'
    if _BOUND_EXCLUSIVE_HINT.search(before):
        if _LOWER_SIDE.search(clause) and op == 'gte':
            return 'The wording requests a strict lower bound (gt).'
        if _UPPER_SIDE.search(clause) and op == 'lte':
            return 'The wording requests a strict upper bound (lt).'

    if has_gte and op != 'gte':
        return 'Comparison operator disagrees with the requested ">=" / inclusive lower bound.'
    if has_gt and op != 'gt':
        return 'Comparison operator disagrees with the requested ">" strict lower bound.'
    if has_lte and op != 'lte':
        return 'Comparison operator disagrees with the requested "<=" / inclusive upper bound.'
    if has_lt and op != 'lt':
        return 'Comparison operator disagrees with the requested "<" strict upper bound.'
    if has_contains and op != 'contains':
        return 'Comparison operator disagrees with the requested substring match (contains).'
    if has_exact_eq and op == 'contains':
        return 'Comparison operator disagrees with the requested exact equality (eq).'
    if op in ('gt', 'gte', 'lt', 'lte') and not (has_gte or has_gt or has_lte or has_lt):
        # Allow range phrasing ("在 40 到 45 之间") or bound-side revision ("下界改成 42", "上限改成 65").
        is_range = bool(re.search(r'之间|到|至|\bbetween\b', clause, re.I))
        is_bound = bool((_LOWER_SIDE.search(clause) and op in ('gt', 'gte'))
                        or (_UPPER_SIDE.search(clause) and op in ('lt', 'lte')))
        if not (is_range or is_bound):
            return f'Operator "{op}" is not supported by the wording around the value.'
    return None


def _unit_grounded(unit: str, after: str, clause: str) -> bool:
    aliases = (unit, *UNIT_ALIASES.get(unit, ()))
    # Also allow reverse alias lookup for case variations like °C / ℃.
    extra = [k for k, v in _ALL_UNIT_MAP.items() if v == unit]
    candidates = tuple(dict.fromkeys((*aliases, *extra)))
    for tok in candidates:
        if tok.isascii():
            pat = re.compile(r'(?<![A-Za-z])' + re.escape(tok) + r'(?![A-Za-z])', re.I)
        else:
            pat = re.compile(re.escape(tok), re.I)
        if pat.search(after) or pat.search(clause):
            return True
    if unit == 'C' and (re.search(r'(?<=\d)\s*度', after) or re.search(r'(?<=\d)\s*度', clause)):
        return True
    return False


def _scope_mismatch(scope: str, clause: str, wording: str) -> str | None:
    if _SCOPE_EXPERIMENT.search(clause) and scope != 'experiment':
        return 'The condition explicitly requests experiment-level (global/overall) scope.'
    if _SCOPE_RECORD.search(clause) and scope != 'record':
        return 'The condition explicitly requests record-level scope.'
    if _SCOPE_EFFECTIVE.search(clause) and scope != 'effective':
        return 'The condition explicitly requests effective scope.'
    if scope == 'experiment' and not _SCOPE_EXPERIMENT.search(wording):
        return 'Do not set experiment scope unless global/overall/experiment-level scope is requested.'
    return None


def _extract_or_choice(conditions: list[Condition]) -> tuple[Condition, Condition, list[Condition]] | None:
    """Split a 2- or 3-condition OR plan into (alt1, alt2, common_conditions) when exactly one field has 2 text eq values."""
    if len(conditions) not in (2, 3):
        return None
    by_field: dict[str, list[Condition]] = {}
    for cond in conditions:
        by_field.setdefault(cond.field.casefold(), []).append(cond)
    pairs = [group for group in by_field.values() if len(group) == 2]
    if len(pairs) != 1:
        return None
    c0, c1 = pairs[0]
    if not (c0.op == c1.op == 'eq' and isinstance(c0.value, str) and isinstance(c1.value, str) and c0.value != c1.value):
        return None
    common = [c for c in conditions if c is not c0 and c is not c1]
    return c0, c1, common


def _scan_clause_ors(plain: str) -> list[tuple[bool, bool, bool, bool, str]]:
    """Return (left_has_host, right_has_host, left_has_cmp, right_has_cmp, right_text) for every non-display OR."""
    found: list[tuple[bool, bool, bool, bool, str]] = []
    for _, _, clause in _split_clauses(plain):
        if _HEADER_MENTION.search(clause):
            continue
        for match in re.finditer(r'(?:或者?|(?<![A-Za-z])or(?![A-Za-z]))', clause, re.I):
            left = clause[:match.start()].strip()
            right_full = clause[match.end():].strip()
            if not left or not right_full:
                continue
            # Ignore display/column/target wording ("编号或名称", "ID or name", "表或列表") and "or higher/lower".
            if re.search(r'(?:编号|名称|名字|来源|链接|表格|列表|ID|name|source|link|table|list)\s*$', left, re.I):
                continue
            if re.match(r'^(?:higher|more|greater|lower|less|fewer)\b', right_full, re.I):
                continue
            # Truncate right operand at the next AND conjunction so host-union OR followed by "且/and Condition" stays host-only.
            right = re.split(r'(?:且|并且|并|而且|\band\b)', right_full, maxsplit=1, flags=re.I)[0].strip()
            left_has_host = bool(_HOST_FILTER_CUE.search(left) or any(
                host_label_in(lbl, left) for can, als in _SEARCH_SPECIES_ALIASES.items() for lbl in (can, *als)
            ))
            right_has_host = bool(_HOST_FILTER_CUE.search(right) or any(
                host_label_in(lbl, right) for can, als in _SEARCH_SPECIES_ALIASES.items() for lbl in (can, *als)
            ))
            left_has_cmp = bool(_EXPLICIT_CLAUSE_CMP.search(left) or re.search(r'[<>=≥≤]|大于|小于|等于|(?<!不)包含', left))
            right_has_cmp = bool(_EXPLICIT_CLAUSE_CMP.search(right) or re.search(r'[<>=≥≤]|大于|小于|等于|(?<!不)包含', right))
            found.append((left_has_host, right_has_host, left_has_cmp, right_has_cmp, right))
    return found


def _detect_explicit_or_kind(proposal: V2Proposal, wording: str) -> Literal['none', 'host_only', 'same_field_choice', 'unsupported']:
    action = proposal.action
    assert isinstance(action, SearchAction)
    plain = QUOTED_NAME.sub(' ', wording)

    if action.combination == 'or':
        # Check host-only OR exemption.
        if len(action.hosts) >= 2 and not action.conditions:
            return 'host_only'
        # Check same-field two-value text choice (with optional common AND filter).
        choice = _extract_or_choice(action.conditions)
        if choice is not None:
            _, _, common = choice
            if common:
                # Reject cross-condition OR (e.g. "Temperature > 30 C 或培养基为 LB 或 M9").
                cond_or_count = 0
                for left_has_host, right_has_host, left_has_cmp, right_has_cmp, _ in _scan_clause_ors(plain):
                    if left_has_host and right_has_host and not right_has_cmp:
                        continue
                    if (left_has_cmp and right_has_cmp) or (left_has_host and right_has_cmp) or (left_has_cmp and right_has_host):
                        return 'unsupported'
                    cond_or_count += 1
                if cond_or_count > 1:
                    return 'unsupported'
            return 'same_field_choice'
        return 'unsupported'

    # Even when model proposed combination='and', independently detect unmodeled OR in wording!
    for left_has_host, right_has_host, left_has_cmp, right_has_cmp, right in _scan_clause_ors(plain):
        # Host-union OR (both sides are hosts, neither side is a condition): ALLOWED!
        if left_has_host and right_has_host and not right_has_cmp:
            continue
        # Cross-condition OR or host-vs-condition OR: UNSUPPORTED!
        if (left_has_cmp and right_has_cmp) or (left_has_host and right_has_cmp) or (left_has_cmp and right_has_host):
            return 'unsupported'
        # Same-field alternative value OR (e.g. "培养基为 LB 或 M9" / "Medium = LB or M9") where model dropped OR!
        if left_has_cmp and re.match(r'^(?:["“「『‘\']|[A-Za-z0-9\u4e00-\u9fff])', right):
            if not re.match(r'^(?:其他|别|怎么|如何|什么|哪|all|other|not)\b', right, re.I):
                return 'unsupported'
    return 'none'


def _count_explicit_conditions(wording: str, *, for_revision: bool = False) -> tuple[int, bool]:
    """Return (explicit_condition_count, has_unsupported_negation)."""
    plain = QUOTED_NAME.sub(' "Q" ', wording)
    count = 0
    has_neg = False
    for idx, (_, _, clause) in enumerate(_split_clauses(plain)):
        if _HEADER_MENTION.search(clause):
            continue
        if for_revision and (_REMOVE_VERB.search(clause) or re.search(r'照旧|不变|保留|\b(?:unchanged|stays?\s+the\s+same)\b', clause, re.I)):
            continue
        # Strip after-table source placement prose so "sources below the table" is never counted as a filter.
        cleaned = _AFTER_TABLE.sub(' ', clause)
        # Strip host replacement phrases (including Latin/quoted species) before scanning condition assignments.
        cleaned = re.sub(
            r'宿主(?:标签|全称|全名|名称)?[^，,。；;且并]*?'
            r'(?:改为|改成|换成|换为|换到|换作|替换为|设为|设置为)\s*[^，,。；;且并]+',
            ' ', cleaned,
        )
        cleaned = re.sub(
            r'\b(?:change|replace|switch|set|swap)\s+(?:the\s+)?host(?:\s+label)?\b'
            r'(?:(?!\band\b)[^,.;])*?\b(?:to|with)\b\s*(?:(?!\band\b)[^,.;])+',
            ' ', cleaned, flags=re.I,
        )
        # Remove host filter prefix without swallowing Chinese conjunctions like 且/并.
        cleaned = re.sub(
            r'宿主(?:标签|全称|全名|名称)?\s*(?:为|是|等于|限定为|[=＝])\s*[^，,。；;、且并\s]+(?:\s+[a-z]+)?',
            ' ', cleaned,
        )
        cleaned = re.sub(
            r'\bhost(?:\s+label)?\s*(?:is|equals?|=)\s*[^,.;\s]+(?:\s+[a-z]+)?',
            ' ', cleaned, flags=re.I,
        )
        if _NEGATED_CONDITION_OP.search(cleaned):
            has_neg = True
        if _NEGATED_CONTAINS.search(cleaned) and not _BOUND_CONTEXT.search(cleaned):
            has_neg = True
        # Detect "between X and Y" / "在 X 到 Y 之间" as 2 bounds.
        if re.search(r'(?:在\s*[+-]?\d+(?:\.\d+)?\s*(?:到|至)\s*[+-]?\d+(?:\.\d+)?\s*之间|\bbetween\s+[+-]?\d+(?:\.\d+)?\s+and\s+[+-]?\d+(?:\.\d+)?)', cleaned, re.I):
            count += 2
            continue
        hits = list(_EXPLICIT_CLAUSE_CMP.finditer(cleaned))
        real_hits = []
        for hit in hits:
            tok = hit[0].strip()
            head = re.split(r'\s+|>=|<=|!=|≠|==|[=＝><≥≤]|大于|小于|不低于|不超过|等于|包含|含有|叫|名为|为|是', tok, maxsplit=1)[0]
            if head.casefold() in _NON_CONDITION_HEADS:
                continue
            real_hits.append(hit)
        # Catch comma-separated chained bound ("BackgroundMedian >= 40，小于等于 45").
        if idx > 0 and _LEADING_CHAIN_CMP.match(cleaned) and not any(h.start() == 0 for h in real_hits):
            count += 1
        if for_revision:
            for rhit in _REV_ASSIGN_CMP.finditer(cleaned):
                rhead = re.split(r'\s+|上[界限]|下[界限]|从|由|改|换|调|设', rhit[0].strip(), maxsplit=1)[0]
                if rhead.casefold() in _NON_CONDITION_HEADS:
                    continue
                if any(not (rhit.end() <= h.start() or rhit.start() >= h.end()) for h in real_hits):
                    continue
                real_hits.append(rhit)
        count += len(real_hits)
    return count, has_neg


def _ground_condition(cond: Condition, wording: str, *, require_field: bool = True,
                      allow_missing_unit: bool = False,
                      extra_unit_wording: str | None = None) -> tuple[Condition | None, str | None, str | None]:
    """
    Validate one condition against wording.
    Returns (normalized_condition, requested_field, error_code_or_message).
    error_code_or_message can be 'MISSING_UNIT', 'UNSUPPORTED_NEGATION', or a feedback string.
    """
    if cond.op in ('gt', 'gte', 'lt', 'lte') and (isinstance(cond.value, bool) or not isinstance(cond.value, (int, float))):
        return None, None, 'Numeric comparison requires a numeric value.'

    canon_field, requested_field = _canonical_field(cond.field, wording)
    if require_field and not _field_appears_positively(canon_field, wording):
        return None, None, f'Condition field "{cond.field}" must appear as a filter in the request.'

    hits = _find_value_matches(cond.value, wording, op=cond.op)
    if not hits:
        return None, None, f'Condition value "{cond.value}" must occur verbatim with complete boundaries in the request.'

    last_err: str | None = None
    matched_hit = False
    stripped_ungrounded_unit = False
    for start, end, clause in hits:
        before, after = _local_op_window(wording, start, end)
        op_err = _check_op_alignment(cond.op, before, after, clause)
        if op_err == 'UNSUPPORTED_NEGATION':
            return None, None, 'UNSUPPORTED_NEGATION'
        if op_err is not None:
            last_err = op_err
            continue
        unit_missing_in_clause = False
        if cond.unit is not None and not (
            _unit_grounded(cond.unit, after, clause)
            or (extra_unit_wording is not None and _unit_grounded(cond.unit, extra_unit_wording, extra_unit_wording))
        ):
            if (canon_field.casefold() in ('temperature', 'time')
                    and isinstance(cond.value, (int, float)) and not isinstance(cond.value, bool)
                    and _extract_standalone_unit(clause, canon_field) is None
                    and (extra_unit_wording is None or _extract_standalone_unit(extra_unit_wording, canon_field) is None)):
                unit_missing_in_clause = True
            else:
                last_err = f'Condition unit "{cond.unit}" must occur alongside its value in the request.'
                continue
        scope_err = _scope_mismatch(cond.scope, clause, wording)
        if scope_err is not None:
            last_err = scope_err
            continue
        matched_hit = True
        stripped_ungrounded_unit = unit_missing_in_clause
        break

    if not matched_hit:
        return None, None, last_err or f'Condition on "{cond.field}" does not match the wording in the request.'

    norm_unit = None if stripped_ungrounded_unit else cond.unit
    if norm_unit is not None:
        norm_unit = _ALL_UNIT_MAP.get(norm_unit.strip().casefold(), norm_unit.strip())

    if (canon_field.casefold() in ('temperature', 'time')
            and isinstance(cond.value, (int, float)) and not isinstance(cond.value, bool)
            and not norm_unit and not allow_missing_unit):
        return cond.model_copy(update={'field': canon_field, 'unit': None}), requested_field, 'MISSING_UNIT'

    return cond.model_copy(update={'field': canon_field, 'unit': norm_unit}), requested_field, None


def _apply_search_presentation(merged: QueryPlan, proposal: V2Proposal, message: str,
                               previous: QueryPlan | None = None) -> None:
    if previous is not None:
        if _DISPLAY_EDIT_CUE.search(message) and proposal.presentation.columns:
            merged.presentation = proposal.presentation.model_copy(deep=True)
            if merged.presentation.sourcePlacement == 'afterTable' and not _AFTER_TABLE.search(message):
                merged.presentation.sourcePlacement = previous.presentation.sourcePlacement
        else:
            merged.presentation = previous.presentation.model_copy(deep=True)
            if _AFTER_TABLE.search(message):
                merged.presentation.sourcePlacement = 'afterTable'
            if re.search(r'表格|列成表|\btable\b', message, re.I):
                merged.presentation.format = 'table'
            elif re.search(r'简短|简洁|\bbrief\b', message, re.I):
                merged.presentation.format = 'brief'
    else:
        if _AFTER_TABLE.search(message):
            merged.presentation.sourcePlacement = 'afterTable'
        elif merged.presentation.sourcePlacement == 'afterTable':
            merged.presentation.sourcePlacement = 'default'
    record_projection(merged, message, previous=previous.presentation if previous is not None else None)


def _check_common_capability(proposal: V2Proposal, message: str, wording: str, *,
                             is_revision: bool) -> GuardOutcome | None:
    action = proposal.action
    assert isinstance(action, SearchAction)
    semantic = QUOTED_NAME.sub(' ', wording)

    if is_readonly_or_external(message):
        return DialogueReply(DialogueAction(tool='unsupported', reason='readonly'), message)
    if not action.sameRecord or _CROSS_RECORD.search(semantic):
        return DialogueReply(DialogueAction(tool='unsupported', reason='condition_combination'), message)
    if action.resultKind != 'experiments':
        if requests_record_listing(semantic) and not matched_experiment_rows(wording):
            return RetryFeedback(
                {'resultKind': 'A request for individual measurement rows cannot be satisfied with experiment_search.'},
                unlock=frozenset({'tool'}),
            )
        return RetryFeedback(
            {'resultKind': 'experiment_search returns experiments. Set action.resultKind to "experiments".'},
            unlock=frozenset({'resultKind'}),
        )
    if requests_record_listing(semantic) and not matched_experiment_rows(wording):
        return RetryFeedback(
            {'resultKind': 'A request for individual measurement rows cannot be satisfied with experiment_search.'},
            unlock=frozenset({'tool'}),
        )

    if not is_revision:
        wants_methods = _requests_methods(wording)
        if action.includeMethods and not wants_methods:
            return RetryFeedback(
                {'includeMethods': 'Set includeMethods=false unless the user explicitly asks for registered methods.'},
                unlock=frozenset({'includeMethods'}),
            )
        if not action.includeMethods and wants_methods:
            return RetryFeedback(
                {'includeMethods': 'The user requested registered methods. Set includeMethods=true.'},
                unlock=frozenset({'includeMethods'}),
            )
    if (requests_complete(semantic) or _COMPLETE_SEARCH.search(semantic)) and action.resultRange != 'all':
        return RetryFeedback(
            {'resultRange': 'The request asks for the complete set. Set resultRange="all".'},
            unlock=frozenset({'resultRange'}),
        )
    return None


def _extract_deferred_field(proposal: V2Proposal, wording: str) -> str | None:
    plain = QUOTED_NAME.sub(' ', wording)
    if not _DEFERRED_VALUE.search(plain) and not proposal.unresolvedRequirements:
        return None
    action = proposal.action
    assert isinstance(action, SearchAction)
    # Placeholder empty-value condition.
    for cond in action.conditions:
        if isinstance(cond.value, str) and not cond.value.strip():
            canon, _ = _canonical_field(cond.field, wording)
            if _field_appears_positively(canon, wording):
                return canon
    if _DEFERRED_VALUE.search(plain):
        found: list[str] = []
        for item in proposal.unresolvedRequirements:
            item_unquoted = _DEFERRED_FIELD_QUOTES.sub(lambda m: m[1], item)
            for alias, canon in _EXTRA_FIELD_ALIASES.items():
                if (alias in item or re.search(r'(?<![A-Za-z0-9_])' + re.escape(canon) + r'(?![A-Za-z0-9_(])', item_unquoted, re.I)) and _field_appears_positively(canon, wording):
                    found.append(canon)
            for pat in _DEFERRED_ITEM_PATTERNS:
                for m in pat.finditer(item_unquoted):
                    cand = m[1]
                    if len(cand) > 60 or cand.casefold() in _DEFERRED_FIELD_STOPWORDS:
                        continue
                    canon, _ = _canonical_field(cand, wording)
                    if _field_appears_positively(canon, wording):
                        found.append(canon)
                    lead_pos = m.start(1)
                    while lead := _LEADING_COORDINATED_FIELD.search(item_unquoted[:lead_pos]):
                        extra = lead[1]
                        lead_pos = lead.start(1)
                        if len(extra) <= 60 and extra.casefold() not in _DEFERRED_FIELD_STOPWORDS:
                            extra_canon, _ = _canonical_field(extra, wording)
                            if _field_appears_positively(extra_canon, wording):
                                found.append(extra_canon)
        unique_from_items = list(dict.fromkeys(found))
        if len(unique_from_items) == 1:
            return unique_from_items[0]
        if len(unique_from_items) > 1:
            return None
        if proposal.unresolvedRequirements:
            bound = {c.field.casefold() for c in action.conditions}
            unquoted_wording = _DEFERRED_FIELD_QUOTES.sub(lambda m: m[1], wording)
            scan_text = QUOTED_NAME.sub(' ', unquoted_wording)
            candidates: list[str] = []
            prefix_spans: list[tuple[int, int]] = []
            for m in _PREFIX_DEFERRED_FIELD_IN_WORDING.finditer(scan_text):
                cand = next((g for g in m.groups() if g), '')
                prefix_spans.append(m.span())
                if not cand or len(cand) > 60 or cand.casefold() in _DEFERRED_FIELD_STOPWORDS:
                    continue
                if _DEFERRED_DISPLAY_PREFIX.search(scan_text[:m.start()]) or display_operand(scan_text[:m.start()], scan_text[m.end():]):
                    continue
                canon, _ = _canonical_field(cand, wording)
                if canon.casefold() not in bound and _field_appears_positively(canon, wording):
                    candidates.append(canon)
                tail_pos = m.end()
                while coord := _COORDINATED_DEFERRED_FIELD.match(scan_text, tail_pos):
                    extra = coord[1]
                    tail_pos = coord.end()
                    if len(extra) <= 60 and extra.casefold() not in _DEFERRED_FIELD_STOPWORDS:
                        extra_canon, _ = _canonical_field(extra, wording)
                        if extra_canon.casefold() not in bound and _field_appears_positively(extra_canon, wording):
                            candidates.append(extra_canon)
            for m in _POSTPOSED_DEFERRED_FIELD_IN_WORDING.finditer(scan_text):
                if any(s < m.end() and m.start() < e for s, e in prefix_spans):
                    continue
                cand = next((g for g in m.groups() if g), '')
                if not cand or len(cand) > 60 or cand.casefold() in _DEFERRED_FIELD_STOPWORDS:
                    continue
                if _DEFERRED_DISPLAY_PREFIX.search(scan_text[:m.start()]) or display_operand(scan_text[:m.start()], scan_text[m.end():]):
                    continue
                canon, _ = _canonical_field(cand, wording)
                if canon.casefold() not in bound and _field_appears_positively(canon, wording):
                    candidates.append(canon)
                tail_pos = m.end()
                while coord := _COORDINATED_DEFERRED_FIELD.match(scan_text, tail_pos):
                    extra = coord[1]
                    tail_pos = coord.end()
                    if len(extra) <= 60 and extra.casefold() not in _DEFERRED_FIELD_STOPWORDS:
                        extra_canon, _ = _canonical_field(extra, wording)
                        if extra_canon.casefold() not in bound and _field_appears_positively(extra_canon, wording):
                            candidates.append(extra_canon)
            unique = list(dict.fromkeys(candidates))
            if len(unique) == 1:
                return unique[0]
    return None


def check_search_new(proposal: V2Proposal, message: str, *,
                     extra_unit_wording: str | None = None,
                     question_text: str | None = None) -> GuardOutcome:
    """Validate a new experiment_search proposal."""
    action = proposal.action
    assert isinstance(action, SearchAction)
    wording = strip_examples(message)

    if cap := _check_common_capability(proposal, message, wording, is_revision=False):
        return cap

    explicit_count, has_neg = _count_explicit_conditions(wording)
    if has_neg:
        return DialogueReply(DialogueAction(tool='unsupported', reason='condition_combination'), message)
    if explicit_count > MAX_SEARCH_CONDITIONS:
        return DialogueReply(DialogueAction(tool='clarification', missingSlot='condition', reason='conditions_limit'), message)

    or_kind = _detect_explicit_or_kind(proposal, wording)
    if or_kind == 'unsupported':
        return DialogueReply(DialogueAction(tool='unsupported', reason='condition_combination'), message)
    if or_kind == 'same_field_choice':
        choice = _extract_or_choice(action.conditions)
        assert choice is not None
        c0, c1, common_conds = choice
        canon_field, _ = _canonical_field(c0.field, wording)
        if not _field_appears_positively(canon_field, wording):
            return RetryFeedback({'conditions': f'Field "{c0.field}" must appear in the request.'},
                                 unlock=frozenset({'conditions'}))
        if not (_find_value_matches(c0.value, wording, op='eq') and _find_value_matches(c1.value, wording, op='eq')):
            return RetryFeedback({'conditions': 'Both alternative values must occur verbatim in the request.'},
                                 unlock=frozenset({'conditions'}))
        norm_hosts, host_err = _normalize_host_list(action.hosts, wording)
        if host_err:
            return RetryFeedback({'hosts': host_err}, unlock=frozenset({'hosts'}))
        if any(not _host_grounded(h, wording) for h in norm_hosts):
            return RetryFeedback({'hosts': 'Every host must be grounded in the request.'}, unlock=frozenset({'hosts'}))
        grounded_common: list[Condition] = []
        for extra_c in common_conds:
            norm_c, _, err = _ground_condition(extra_c, wording, require_field=True, allow_missing_unit=True)
            if err == 'UNSUPPORTED_NEGATION':
                return DialogueReply(DialogueAction(tool='unsupported', reason='condition_combination'), message)
            if err is not None or norm_c is None:
                return RetryFeedback({'conditions': err or 'Common condition lacks grounding in the request.'},
                                     unlock=frozenset({'conditions'}))
            grounded_common.append(norm_c)
        base_plan = proposal.query_plan()
        base_plan.action.hosts = norm_hosts
        base_plan.action.conditions = grounded_common
        base_plan.action.combination = 'and'
        base_plan.unresolvedRequirements = []
        _apply_search_presentation(base_plan, proposal, wording)
        return ClarifyTask(
            message, 'condition', plan=base_plan, condition_field=canon_field,
            condition_options=(str(c0.value), str(c1.value)),
        )

    # Deferred single condition value.
    deferred_field = _extract_deferred_field(proposal, wording)
    remaining_conditions = [
        c for c in action.conditions
        if not (deferred_field and isinstance(c.value, str) and not c.value.strip())
    ]

    if proposal.unresolvedRequirements and deferred_field is None:
        return RetryFeedback(
            {'unresolvedRequirements': 'Resolve missing inputs before executing, or use clarification if the user withheld a required value.'},
            unlock=frozenset({'tool', 'unresolvedRequirements', 'conditions', 'presentation'}),
        )

    norm_hosts, host_err = _normalize_host_list(action.hosts, wording)
    if host_err:
        return RetryFeedback({'hosts': host_err}, unlock=frozenset({'hosts'}))
    for host in norm_hosts:
        if not _host_grounded(host, wording):
            return RetryFeedback(
                {'hosts': f'Host "{host.value}" must appear positively in the request.'},
                unlock=frozenset({'hosts'}),
            )
    expected_hosts = _wording_hosts_count(wording)
    if expected_hosts > len(norm_hosts):
        return RetryFeedback(
            {'hosts': 'Include every host filter stated in the request in action.hosts.'},
            unlock=frozenset({'hosts'}),
        )

    if not norm_hosts and not remaining_conditions and deferred_field is None:
        return DialogueReply(DialogueAction(tool='clarification', missingSlot='condition', reason='condition_required'), message)

    # Anti-omission check: never silently drop explicit conditions or chained second bounds.
    if deferred_field is None and explicit_count > len(remaining_conditions):
        return RetryFeedback(
            {'conditions': 'Include every condition and bound stated in the request; do not drop any constraint.'},
            unlock=frozenset({'conditions'}),
        )

    norm_conditions: list[Condition] = []
    req_fields: list[str] = []
    missing_unit_conds: list[Condition] = []
    for cond in remaining_conditions:
        norm_c, req_f, err = _ground_condition(cond, wording, require_field=True, extra_unit_wording=extra_unit_wording)
        if err == 'UNSUPPORTED_NEGATION':
            return DialogueReply(DialogueAction(tool='unsupported', reason='condition_combination'), message)
        if err == 'MISSING_UNIT' and norm_c is not None:
            missing_unit_conds.append(norm_c)
            norm_conditions.append(norm_c)
            req_fields.append(req_f or norm_c.field)
            continue
        if err is not None or norm_c is None:
            return RetryFeedback({'conditions': err or 'Condition lacks grounding in the request.'},
                                 unlock=frozenset({'conditions'}))
        norm_conditions.append(norm_c)
        req_fields.append(req_f or norm_c.field)

    cleaned = proposal.query_plan()
    cleaned.continuation = 'clarification' if question_text is not None else 'new'
    cleaned.basis = None
    cleaned.unresolvedRequirements = []
    cleaned.action.hosts = norm_hosts
    cleaned.action.conditions = norm_conditions
    cleaned.action.removeConditions = []
    cleaned.action.combination = 'and'
    _apply_search_presentation(cleaned, proposal, wording)

    out_question = question_text or message
    if deferred_field is not None:
        return ClarifyTask(out_question, 'condition', plan=cleaned, condition_field=deferred_field)
    if missing_unit_conds:
        return ClarifyTask(out_question, 'unit', plan=cleaned)
    return ExecutePlan(cleaned, out_question, requested_fields=tuple(req_fields))


def _extract_removed_indices(wording: str, prev_conditions: list[Condition]) -> tuple[set[int], bool]:
    """Identify condition indices explicitly requested for removal and whether removal is ambiguous."""
    if not prev_conditions:
        return set(), False
    plain = QUOTED_NAME.sub(' ', wording)
    if _UNSPECIFIED_REMOVAL.fullmatch(plain.strip()):
        if len(prev_conditions) > 1:
            return set(), True
        return {0}, False

    removed: set[int] = set()
    ambiguous = False
    for _, _, clause in _split_clauses(plain):
        if _HEADER_MENTION.search(clause) or _HOST_REMOVE_CUE.search(clause):
            continue
        if not _REMOVE_VERB.search(clause):
            continue
        # Only examine the removal segment (before any contrast "保留/仍含/照旧/re-run with the same").
        segment = re.split(
            r'(?:保留|仍(?:然)?含|照旧|不变|保持|沿用|\b(?:keep|retain|preserving|with\s+the\s+same|re-?run\s+with)\b)',
            clause, maxsplit=1, flags=re.I,
        )[0]
        if not _REMOVE_VERB.search(segment):
            continue

        has_lower = bool(_LOWER_SIDE.search(segment))
        has_upper = bool(_UPPER_SIDE.search(segment))

        # Check which fields from prev_conditions are named in this removal segment.
        named_fields: set[str] = set()
        for cond in prev_conditions:
            names = (cond.field, *_FIELD_TO_ALIASES.get(cond.field.casefold(), ()))
            for name in names:
                if name.isascii():
                    if re.search(r'(?<![A-Za-z0-9_])' + re.escape(name) + r'(?![A-Za-z0-9_])', segment, re.I):
                        named_fields.add(cond.field.casefold())
                        break
                elif name in segment:
                    named_fields.add(cond.field.casefold())
                    break

        if has_lower and not has_upper:
            matches = [
                i for i, c in enumerate(prev_conditions)
                if c.op in ('gt', 'gte') and (not named_fields or c.field.casefold() in named_fields)
            ]
            if len(matches) == 1:
                removed.add(matches[0])
            elif len(matches) > 1:
                ambiguous = True
            continue
        if has_upper and not has_lower:
            matches = [
                i for i, c in enumerate(prev_conditions)
                if c.op in ('lt', 'lte') and (not named_fields or c.field.casefold() in named_fields)
            ]
            if len(matches) == 1:
                removed.add(matches[0])
            elif len(matches) > 1:
                ambiguous = True
            continue
        if named_fields:
            for nf in named_fields:
                matches = [i for i, c in enumerate(prev_conditions) if c.field.casefold() == nf]
                if len(matches) == 1:
                    removed.add(matches[0])
                elif len(matches) > 1:
                    if _REMOVE_BOTH.search(segment):
                        removed.update(matches)
                    else:
                        ambiguous = True
            continue
        # Removal verb with no side and no named field: ambiguous if >1 condition exists.
        if re.search(r'条件|筛选|那条|这条|那个|这个|一条|\b(?:condition|filter|that|this|one)\b', segment, re.I):
            if len(prev_conditions) > 1:
                ambiguous = True
            else:
                removed.add(0)
    return removed, ambiguous


def _extract_standalone_unit(message: str, field: str) -> str | None:
    cleaned = message.strip(' \t\r\n.。，,?!？！')
    allowed = _TEMP_UNITS if field.casefold() == 'temperature' else _TIME_UNITS if field.casefold() == 'time' else None
    # Try exact match first, then token search.
    direct = _ALL_UNIT_MAP.get(cleaned.casefold())
    if direct and (allowed is None or direct in allowed):
        return direct
    for alias, canon in sorted(_ALL_UNIT_MAP.items(), key=lambda kv: len(kv[0]), reverse=True):
        if allowed is not None and canon not in allowed:
            continue
        if alias.isascii():
            if re.search(r'(?<![A-Za-z])' + re.escape(alias) + r'(?![A-Za-z])', cleaned, re.I):
                return canon
        elif alias in cleaned:
            return canon
    if field.casefold() == 'temperature' and re.search(r'(?<=\d)\s*度', cleaned):
        return 'C'
    return None


def _is_explicit_search_topic_switch(proposal: V2Proposal, wording: str) -> bool:
    plain = QUOTED_NAME.sub(' ', wording)
    if _NEW_TOPIC_SIGNAL.search(plain):
        return True
    if not search_read(proposal) and not isinstance(proposal.action, DialogueAction):
        if numbered_mentions(wording, literal_operands=True):
            return True
    return False


def check_search_clarification(proposal: V2Proposal, message: str, pending: PendingSearchState) -> GuardOutcome:
    """Validate a reply to a pending experiment_search clarification."""
    wording = strip_examples(message)
    semantic = QUOTED_NAME.sub(' ', wording)

    if is_readonly_or_external(message):
        return DialogueReply(DialogueAction(tool='unsupported', reason='readonly'), message)
    if _is_explicit_search_topic_switch(proposal, wording):
        return SwitchToNew()

    combined_question = pending.question + '\n' + message

    # 1. Pending ambiguous removal (revision_base).
    if pending.revision_base is not None and isinstance(pending.revision_base.plan.action, SearchAction):
        base = pending.revision_base
        prev_action = base.plan.action
        prev_fields = list(base.requested_fields) or [c.field for c in prev_action.conditions]
        # Treat reply as specifying which bound/field to drop (prepend "去掉 " if bare like "上限"/"Speed 的下限").
        probe = wording if _REMOVE_VERB.search(wording) else ('去掉 ' + wording)
        removed, ambiguous = _extract_removed_indices(probe, prev_action.conditions)
        if ambiguous or len(removed) != 1:
            return ClarifyTask(pending.question, 'condition', revision_base=base, keep_pending=True)
        drop_idx = next(iter(removed))
        final_conds = [c for i, c in enumerate(prev_action.conditions) if i != drop_idx]
        final_fields = [f for i, f in enumerate(prev_fields) if i != drop_idx]
        if not prev_action.hosts and not final_conds:
            return DialogueReply(DialogueAction(tool='clarification', missingSlot='condition', reason='condition_required'), combined_question)
        merged = base.plan.model_copy(deep=True)
        merged.action.conditions = final_conds
        merged.action.removeConditions = []
        merged.continuation = 'revision'
        merged.unresolvedRequirements = []
        _apply_search_presentation(merged, proposal, message, previous=base.plan)
        return ExecutePlan(merged, combined_question, requested_fields=tuple(final_fields))

    # 2. Pending missing unit for numeric Temperature / Time.
    if pending.missing == 'unit' and pending.plan is not None and isinstance(pending.plan.action, SearchAction):
        saved = pending.plan
        if _CANNOT_SUPPLY.search(semantic) or _OPTION_UNDECIDED.search(semantic):
            return ClarifyTask(pending.question, 'unit', plan=saved, keep_pending=True)
        missing_idxs = [
            i for i, c in enumerate(saved.action.conditions)
            if c.field.casefold() in ('temperature', 'time')
            and isinstance(c.value, (int, float)) and not isinstance(c.value, bool) and not c.unit
        ]
        if not missing_idxs:
            return ClarifyTask(pending.question, 'unit', plan=saved, keep_pending=True)
        merged = saved.model_copy(deep=True)
        filled_any = False
        for field_key in dict.fromkeys(saved.action.conditions[i].field.casefold() for i in missing_idxs):
            unit = _extract_standalone_unit(wording, field_key)
            if unit is None:
                continue
            for idx in missing_idxs:
                if merged.action.conditions[idx].field.casefold() == field_key:
                    merged.action.conditions[idx].unit = unit
                    filled_any = True
        if not filled_any:
            return ClarifyTask(pending.question, 'unit', plan=saved, keep_pending=True)
        still_missing = [
            i for i, c in enumerate(merged.action.conditions)
            if c.field.casefold() in ('temperature', 'time')
            and isinstance(c.value, (int, float)) and not isinstance(c.value, bool) and not c.unit
        ]
        merged.continuation = 'clarification'
        merged.unresolvedRequirements = []
        _apply_search_presentation(merged, proposal, message, previous=saved)
        if still_missing:
            return ClarifyTask(combined_question, 'unit', plan=merged)
        req_fields = tuple(_canonical_field(c.field, pending.question)[1] for c in merged.action.conditions)
        return ExecutePlan(merged, combined_question, requested_fields=req_fields)

    if pending.missing == 'unit' and pending.plan is None:
        if _CANNOT_SUPPLY.search(semantic) or _OPTION_UNDECIDED.search(semantic):
            return ClarifyTask(pending.question, 'unit', keep_pending=True)
        if not search_read(proposal):
            return ClarifyTask(pending.question, 'unit', keep_pending=True)
        return check_search_new(proposal, pending.question, extra_unit_wording=wording, question_text=combined_question)

    # 3. Pending alternative text value choice (condition_options).
    if pending.condition_options and pending.condition_field and pending.plan is not None:
        if _CANNOT_SUPPLY.search(semantic) or _OPTION_UNDECIDED.search(semantic):
            return ClarifyTask(
                pending.question, 'condition', plan=pending.plan,
                condition_field=pending.condition_field, condition_options=pending.condition_options,
                keep_pending=True,
            )
        v1, v2 = pending.condition_options
        chosen: str | None = None
        stripped = wording.strip()
        if _ORDINAL_ONE.fullmatch(stripped):
            chosen = v1
        elif _ORDINAL_TWO.fullmatch(stripped):
            chosen = v2
        else:
            def positive_option(val: str) -> bool:
                for start, _, clause in _find_value_matches(val, wording, op='eq'):
                    before = wording[:start]
                    c_start = 0
                    for sep in _CLAUSE_END.finditer(before):
                        c_start = sep.end()
                    if not _OPTION_NEGATION.search(before[c_start:]):
                        return True
                return False

            has_v1 = positive_option(v1)
            has_v2 = positive_option(v2)
            if has_v1 and not has_v2:
                chosen = v1
            elif has_v2 and not has_v1:
                chosen = v2
        if chosen is None:
            return ClarifyTask(
                pending.question, 'condition', plan=pending.plan,
                condition_field=pending.condition_field, condition_options=pending.condition_options,
                keep_pending=True,
            )
        merged = pending.plan.model_copy(deep=True)
        merged.action.conditions.append(Condition(field=pending.condition_field, op='eq', value=chosen, scope='record'))
        merged.action.combination = 'and'
        merged.continuation = 'clarification'
        merged.unresolvedRequirements = []
        _apply_search_presentation(merged, proposal, message, previous=pending.plan)
        if any(
            c.field.casefold() in ('temperature', 'time')
            and isinstance(c.value, (int, float)) and not isinstance(c.value, bool) and not c.unit
            for c in merged.action.conditions
        ):
            return ClarifyTask(combined_question, 'unit', plan=merged)
        req_fields = tuple(_canonical_field(c.field, combined_question)[1] for c in merged.action.conditions)
        return ExecutePlan(merged, combined_question, requested_fields=req_fields)

    # 4. Pending deferred condition value (condition_field).
    if pending.condition_field and pending.plan is not None and isinstance(pending.plan.action, SearchAction):
        if _CANNOT_SUPPLY.search(semantic):
            return ClarifyTask(pending.question, 'condition', plan=pending.plan,
                               condition_field=pending.condition_field, keep_pending=True)
        if not search_read(proposal):
            return ClarifyTask(pending.question, 'condition', plan=pending.plan,
                               condition_field=pending.condition_field, keep_pending=True)
        # Find the condition matching pending.condition_field in proposal.
        target_cf = pending.condition_field.casefold()
        supplied = [c for c in proposal.action.conditions if _canonical_field(c.field, combined_question)[0].casefold() == target_cf]
        if len(supplied) != 1:
            return ClarifyTask(pending.question, 'condition', plan=pending.plan,
                               condition_field=pending.condition_field, keep_pending=True)
        cond = supplied[0]
        if isinstance(cond.value, str) and (not cond.value.strip() or _CANNOT_SUPPLY.search(cond.value)):
            return ClarifyTask(pending.question, 'condition', plan=pending.plan,
                               condition_field=pending.condition_field, keep_pending=True)
        norm_c, req_f, err = _ground_condition(cond, wording, require_field=False, allow_missing_unit=True)
        if err == 'UNSUPPORTED_NEGATION':
            return DialogueReply(DialogueAction(tool='unsupported', reason='condition_combination'), message)
        if err is not None or norm_c is None:
            return RetryFeedback(
                {'conditions': err or 'Copy only the literal supplied condition value from this reply.'},
                unlock=frozenset({'conditions'}),
            )
        # If user also changed host in this turn, apply host revision too.
        merged = pending.plan.model_copy(deep=True)
        _, new_host_frag = host_change_operands(wording)
        if new_host_frag is not None:
            norm_hosts, host_err = _normalize_host_list(proposal.action.hosts, wording)
            literal_mode = bool(_LITERAL_HOST_CUE.search(wording))
            if host_err or not norm_hosts or any(not _host_grounded(h, new_host_frag, keep_literal=literal_mode) for h in norm_hosts):
                return RetryFeedback({'hosts': 'Supply the grounded new host requested in this turn.'},
                                     unlock=frozenset({'hosts'}))
            merged.action.hosts = norm_hosts
        merged.action.conditions.append(norm_c)
        merged.continuation = 'clarification'
        merged.unresolvedRequirements = []
        _apply_search_presentation(merged, proposal, message, previous=pending.plan)
        if (norm_c.field.casefold() in ('temperature', 'time')
                and isinstance(norm_c.value, (int, float)) and not isinstance(norm_c.value, bool) and not norm_c.unit):
            return ClarifyTask(combined_question, 'unit', plan=merged)
        req_fields = (
            *(_canonical_field(c.field, pending.question)[1] for c in pending.plan.action.conditions),
            req_f or norm_c.field,
        )
        return ExecutePlan(merged, combined_question, requested_fields=req_fields)

    return ClarifyTask(pending.question, pending.missing, plan=pending.plan, keep_pending=True)


_SUBSET_SELECT_CUE = re.compile(
    r'前\s*[一二两三123]|第\s*[一二三123]|保留|只(?:查|保留|用)|先(?:查|用)|去掉|删掉|'
    r'\b(?:first|second|third|keep|only|drop|remove|start\s+with)\b',
    re.I,
)


def _ambiguous_condition_value(original: str, reply: str) -> bool:
    if not re.fullmatch(r'(?:就|用|just\s+)?\s*[\w.+-]+\s*[。.!?]?', reply.strip(), re.I):
        return False
    vocabulary = {name: name for name in ('Condition', *_CANONICAL_KNOWN_FIELDS.values(), *_EXTRA_FIELD_ALIASES.values())}
    vocabulary.update(_EXTRA_FIELD_ALIASES)

    def mentioned(text: str) -> set[str]:
        return {
            field.casefold() for label, field in vocabulary.items()
            if re.search(r'(?<![A-Za-z0-9_.-])' + re.escape(label) + r'(?![A-Za-z0-9_.-])', text, re.I)
        }

    return len(mentioned(without_format_examples(original))) > 1 and not mentioned(reply)


def check_unplanned_condition_reply(
    proposal: V2Proposal,
    message: str,
    pending: PendingSearchState,
) -> GuardOutcome:
    """Validate a SearchAction continuation after a planless missing='condition' prompt (e.g. OR / >3 / required)."""
    cur_wording = strip_examples(message)
    orig_wording = strip_examples(pending.question)
    combined_question = pending.question + '\n' + message
    semantic = QUOTED_NAME.sub(' ', cur_wording)

    if is_readonly_or_external(message):
        return DialogueReply(DialogueAction(tool='unsupported', reason='readonly'), message)
    if _NEW_TOPIC_SIGNAL.search(semantic):
        return SwitchToNew()
    if _CANNOT_SUPPLY.search(semantic) or _OPTION_UNDECIDED.search(semantic):
        return ClarifyTask(pending.question, 'condition', keep_pending=True)
    if _ambiguous_condition_value(pending.question, message):
        return DialogueReply(
            DialogueAction(tool='clarification', missingSlot='condition', reason='condition_field_ambiguous'),
            combined_question,
        )
    if not search_read(proposal):
        return SwitchToNew()

    action = proposal.action
    assert isinstance(action, SearchAction)
    if not action.sameRecord or _CROSS_RECORD.search(semantic):
        return DialogueReply(DialogueAction(tool='unsupported', reason='condition_combination'), message)
    if action.resultKind != 'experiments':
        return RetryFeedback(
            {'resultKind': 'experiment_search returns experiments; set resultKind to experiments.'},
            unlock=frozenset({'resultKind'}),
        )

    or_kind = _detect_explicit_or_kind(proposal, cur_wording)
    if or_kind == 'unsupported':
        return DialogueReply(DialogueAction(tool='unsupported', reason='condition_combination'), message)
    if or_kind == 'same_field_choice':
        return DialogueReply(DialogueAction(tool='unsupported', reason='condition_combination'), message)

    if len(action.conditions) > MAX_SEARCH_CONDITIONS:
        return DialogueReply(DialogueAction(tool='clarification', missingSlot='condition', reason='conditions_limit'), message)

    # Ground each host against current reply first, falling back to original pending question.
    final_hosts: list[Host] = []
    used_current = False
    for host in action.hosts:
        h_cur, err_cur = _normalize_host_list([host], cur_wording)
        if not err_cur and h_cur:
            final_hosts.extend(h_cur)
            used_current = True
            continue
        h_orig, err_orig = _normalize_host_list([host], orig_wording)
        if not err_orig and h_orig:
            final_hosts.extend(h_orig)
            continue
        return RetryFeedback(
            {'hosts': err_cur or 'Each host filter must be grounded in this reply or the pending question.'},
            unlock=frozenset({'hosts'}),
        )

    final_conds: list[Condition] = []
    final_fields: list[str] = []
    missing_unit_any = False
    short_used = False
    for cond in action.conditions:
        norm_c, req_f, err = _ground_condition(cond, cur_wording, require_field=True, allow_missing_unit=True)
        if err == 'UNSUPPORTED_NEGATION':
            return DialogueReply(DialogueAction(tool='unsupported', reason='condition_combination'), message)
        if norm_c is not None and err in (None, 'MISSING_UNIT'):
            used_current = True
            if err == 'MISSING_UNIT':
                missing_unit_any = True
            final_conds.append(norm_c)
            final_fields.append(req_f or norm_c.field)
            continue

        norm_orig, req_orig, err_orig = _ground_condition(
            cond, orig_wording, require_field=True, allow_missing_unit=True,
        )
        if norm_orig is not None and err_orig in (None, 'MISSING_UNIT'):
            norm_cur_val, _, err_cur_val = _ground_condition(
                cond, cur_wording, require_field=False, allow_missing_unit=True,
            )
            if err_cur_val == 'UNSUPPORTED_NEGATION':
                return DialogueReply(DialogueAction(tool='unsupported', reason='condition_combination'), message)
            if norm_cur_val is not None and err_cur_val in (None, 'MISSING_UNIT'):
                used_current = True
            if err_orig == 'MISSING_UNIT':
                missing_unit_any = True
            final_conds.append(norm_orig)
            final_fields.append(req_orig or norm_orig.field)
            continue

        if not short_used and _field_appears_positively(cond.field, orig_wording):
            norm_short, req_short, err_short = _ground_condition(
                cond, cur_wording, require_field=False, allow_missing_unit=True,
            )
            if err_short == 'UNSUPPORTED_NEGATION':
                return DialogueReply(DialogueAction(tool='unsupported', reason='condition_combination'), message)
            if norm_short is not None and err_short in (None, 'MISSING_UNIT'):
                used_current = True
                short_used = True
                if err_short == 'MISSING_UNIT':
                    missing_unit_any = True
                final_conds.append(norm_short)
                final_fields.append(req_short or norm_short.field)
                continue

        return RetryFeedback(
            {'conditions': err or 'Each condition must be grounded in the reply or retained from the pending question.'},
            unlock=frozenset({'conditions'}),
        )

    if not final_hosts and not final_conds:
        return DialogueReply(DialogueAction(tool='clarification', missingSlot='condition', reason='condition_required'), message)
    if not used_current and not _SUBSET_SELECT_CUE.search(semantic):
        return ClarifyTask(pending.question, 'condition', keep_pending=True)

    merged = proposal.model_copy(deep=True).query_plan()
    merged.continuation = 'clarification'
    merged.basis = None
    merged.unresolvedRequirements = []
    merged.action.hosts = final_hosts
    merged.action.conditions = final_conds
    merged.action.removeConditions = []
    merged.action.combination = 'and'
    merged.action.sameRecord = True
    merged.action.resultKind = 'experiments'
    if (requests_complete(orig_wording) or _COMPLETE_SEARCH.search(orig_wording)
            or requests_complete(cur_wording) or _COMPLETE_SEARCH.search(cur_wording)):
        merged.action.resultRange = 'all'
    if (_requests_methods(orig_wording) or _requests_methods(cur_wording)) and not _METHOD_NEGATION.search(semantic):
        merged.action.includeMethods = True
    _apply_search_presentation(merged, proposal, combined_question)

    if missing_unit_any or any(
        c.field.casefold() in ('temperature', 'time')
        and isinstance(c.value, (int, float)) and not isinstance(c.value, bool) and not c.unit
        for c in final_conds
    ):
        return ClarifyTask(combined_question, 'unit', plan=merged)
    return ExecutePlan(merged, combined_question, requested_fields=tuple(final_fields))


def looks_like_search_revision(proposal: V2Proposal, message: str, base: PlannedQuery) -> bool:
    if not search_read(proposal):
        return False
    if proposal.continuation == 'revision':
        return True
    action = proposal.action
    assert isinstance(action, SearchAction)
    if action.removeConditions:
        return True
    wording = strip_examples(message)
    plain = QUOTED_NAME.sub(' ', wording)
    if _REVISION_CUES.search(plain) or _UNSPECIFIED_REMOVAL.fullmatch(plain.strip()):
        return True
    return False


def _match_updated_index(p_cond: Condition, canon_field: str, prev_conds: list[Condition],
                         used: set[int], removed: set[int], wording: str) -> int | None:
    candidates = [
        i for i, prev in enumerate(prev_conds)
        if i not in used and i not in removed and prev.field.casefold() == canon_field.casefold()
    ]
    if not candidates:
        return None
    if len(candidates) == 1:
        # Don't merge a second bound on the same field as an "update" if user is adding a new opposite bound!
        idx = candidates[0]
        prev = prev_conds[idx]
        if prev.op in ('gt', 'gte') and p_cond.op in ('lt', 'lte') and not _LOWER_SIDE.search(wording):
            return None
        if prev.op in ('lt', 'lte') and p_cond.op in ('gt', 'gte') and not _UPPER_SIDE.search(wording):
            return None
        return idx
    # Multiple previous conditions on same field (range bounds): disambiguate by bound side!
    if p_cond.op in ('gt', 'gte'):
        lowers = [i for i in candidates if prev_conds[i].op in ('gt', 'gte')]
        return lowers[0] if len(lowers) == 1 else None
    if p_cond.op in ('lt', 'lte'):
        uppers = [i for i in candidates if prev_conds[i].op in ('lt', 'lte')]
        return uppers[0] if len(uppers) == 1 else None
    return None


def check_search_revision(proposal: V2Proposal, message: str, base: PlannedQuery, *,
                          last: PlannedQuery | None = None,
                          failed_request_message: str | None = None) -> GuardOutcome:
    """Unified deterministic merge engine supporting both full-state and delta-state search revisions."""
    action = proposal.action
    assert isinstance(action, SearchAction)
    assert isinstance(base.plan.action, SearchAction)

    wording = strip_examples(message)
    semantic = QUOTED_NAME.sub(' ', wording)

    if cap := _check_common_capability(proposal, message, wording, is_revision=True):
        return cap

    basis = proposal.basis
    if failed_request_message is not None:
        selected_success = last is not None and identifies_successful_task(message, last.plan.action, proposal.action)
        if proposal.basis == 'last' and not selected_success:
            return RetryFeedback(
                {'basis': 'An unqualified revision refers to the failed task. Set basis="failed" or explicitly return to the last successful task.'},
                unlock=frozenset({'basis', 'hosts', 'conditions'}),
            )
        if selected_success:
            basis = 'last'
            base = last
        else:
            basis = 'failed'

    prev_action = base.plan.action
    assert isinstance(prev_action, SearchAction)
    prev_conds = list(prev_action.conditions)
    prev_fields = list(base.requested_fields) if len(base.requested_fields) == len(prev_conds) else [c.field for c in prev_conds]

    # Check OR & negated comparison on current turn.
    rev_explicit_count, has_neg = _count_explicit_conditions(wording, for_revision=True)
    if has_neg:
        return DialogueReply(DialogueAction(tool='unsupported', reason='condition_combination'), message)
    or_kind = _detect_explicit_or_kind(proposal, wording)
    if or_kind in ('unsupported', 'same_field_choice'):
        return DialogueReply(DialogueAction(tool='unsupported', reason='condition_combination'), message)

    # Step 1: Identify explicitly requested removals (or ambiguous removal clarification).
    removed_indices, removal_ambiguous = _extract_removed_indices(wording, prev_conds)
    if removal_ambiguous:
        return ClarifyTask(message, 'condition', revision_base=base)

    # Step 2: Merge hosts deterministically.
    norm_proposed_hosts, host_err = _normalize_host_list(action.hosts, wording)
    if host_err:
        return RetryFeedback({'hosts': host_err}, unlock=frozenset({'hosts'}))

    old_host_label, host_dest = host_change_operands(wording)
    removing_host = bool(_HOST_REMOVE_CUE.search(semantic))
    prev_hosts = list(prev_action.hosts)

    if host_dest is not None:
        # User explicitly replaced host.
        literal_mode = bool(_LITERAL_HOST_CUE.search(wording))
        new_hosts = [h for h in norm_proposed_hosts if _host_grounded(h, host_dest, keep_literal=literal_mode)]
        if not new_hosts:
            return RetryFeedback(
                {'hosts': 'The user changed the host. Supply the grounded replacement host in action.hosts.'},
                unlock=frozenset({'hosts'}),
            )
        if old_host_label and len(prev_hosts) > 1:
            kept_hosts = [h for h in prev_hosts if not _host_grounded(h, old_host_label)]
            final_hosts = list(kept_hosts)
            seen = {(h.value.casefold(), h.match) for h in final_hosts}
            for h in new_hosts:
                if (h.value.casefold(), h.match) not in seen:
                    final_hosts.append(h)
                    seen.add((h.value.casefold(), h.match))
        elif len(prev_hosts) > 1:
            prop_keys = {(h.value.casefold(), h.match) for h in norm_proposed_hosts}
            kept_hosts = [h for h in prev_hosts if (h.value.casefold(), h.match) in prop_keys]
            final_hosts = list(kept_hosts)
            seen = {(h.value.casefold(), h.match) for h in final_hosts}
            for h in new_hosts:
                if (h.value.casefold(), h.match) not in seen:
                    final_hosts.append(h)
                    seen.add((h.value.casefold(), h.match))
        else:
            final_hosts = new_hosts
    elif removing_host:
        for h in norm_proposed_hosts:
            if h not in prev_hosts and not _host_grounded(h, wording):
                return RetryFeedback({'hosts': f'Host "{h.value}" lacks grounding in this turn.'},
                                     unlock=frozenset({'hosts'}))
        final_hosts = norm_proposed_hosts
    else:
        if not norm_proposed_hosts:
            final_hosts = prev_hosts
        else:
            # Must retain every previous host (no silent drops on multi-host searches).
            prev_keys = {(h.value.casefold(), h.match) for h in prev_hosts}
            prop_keys = {(h.value.casefold(), h.match) for h in norm_proposed_hosts}
            if not prev_keys <= prop_keys:
                # Could be Delta adding one additional host when user didn't repeat old hosts.
                all_new_grounded = all(_host_grounded(h, wording) for h in norm_proposed_hosts)
                if not all_new_grounded:
                    return RetryFeedback(
                        {'hosts': 'Preserve all unchanged hosts from the previous search.'},
                        unlock=frozenset({'hosts'}),
                    )
                final_hosts = list(prev_hosts)
                for h in norm_proposed_hosts:
                    if (h.value.casefold(), h.match) not in prev_keys:
                        final_hosts.append(h)
            else:
                final_hosts = list(prev_hosts)
                for h in norm_proposed_hosts:
                    if (h.value.casefold(), h.match) not in prev_keys:
                        if not _host_grounded(h, wording):
                            return RetryFeedback({'hosts': f'Added host "{h.value}" must appear in this turn.'},
                                                 unlock=frozenset({'hosts'}))
                        final_hosts.append(h)

    # Step 3: Unified full-state & delta-state condition + requested_fields merge.
    echoed_unchanged: dict[int, tuple[Condition, str]] = {}
    updated: dict[int, tuple[Condition, str]] = {}
    added: list[tuple[Condition, str]] = []
    missing_unit_any = False

    for p_cond in action.conditions:
        canon_field, _ = _canonical_field(p_cond.field, wording)
        # 3a: Exact match to an unchanged previous condition.
        exact_idx = next(
            (i for i, prev in enumerate(prev_conds)
             if i not in echoed_unchanged and i not in updated
             and prev.field.casefold() == canon_field.casefold()
             and prev.op == p_cond.op and prev.value == p_cond.value
             and prev.unit == p_cond.unit and prev.scope == p_cond.scope),
            None,
        )
        if exact_idx is not None:
            if exact_idx in removed_indices:
                return RetryFeedback(
                    {'conditions': 'Remove the condition explicitly dropped by the user.'},
                    unlock=frozenset({'conditions', 'removeConditions'}),
                )
            echoed_unchanged[exact_idx] = (prev_conds[exact_idx], prev_fields[exact_idx])
            continue

        # 3b: Update to an existing condition on the same field (or bound side).
        upd_idx = _match_updated_index(
            p_cond, canon_field, prev_conds,
            set(echoed_unchanged) | set(updated), removed_indices, wording,
        )
        if upd_idx is not None:
            prev = prev_conds[upd_idx]
            # Validate new value (and op/unit if changed), inheriting unchanged unit/scope.
            if p_cond.op in ('gt', 'gte', 'lt', 'lte') and (isinstance(p_cond.value, bool) or not isinstance(p_cond.value, (int, float))):
                return RetryFeedback({'conditions': 'Numeric comparison requires a numeric value.'},
                                     unlock=frozenset({'conditions'}))
            # Check bound-side alignment and value/unit/op grounding.
            same_field_count = sum(1 for c in prev_conds if c.field.casefold() == canon_field.casefold())
            hits = _find_value_matches(p_cond.value, wording, op=p_cond.op)
            value_unchanged = p_cond.value == prev.value
            if not hits and not value_unchanged:
                return RetryFeedback(
                    {'conditions': f'Updated value "{p_cond.value}" must appear verbatim in this turn.'},
                    unlock=frozenset({'conditions'}),
                )
            if hits:
                op_ok = False
                last_op_err: str | None = None
                for start, end, clause in hits:
                    # Validate bound side strictly against the local clause containing the updated value.
                    if same_field_count > 1:
                        clause_lower = bool(_LOWER_SIDE.search(clause))
                        clause_upper = bool(_UPPER_SIDE.search(clause))
                        if clause_lower and not clause_upper and prev.op not in ('gt', 'gte'):
                            last_op_err = 'Revise the lower bound as requested, not the upper bound.'
                            continue
                        if clause_upper and not clause_lower and prev.op not in ('lt', 'lte'):
                            last_op_err = 'Revise the upper bound as requested, not the lower bound.'
                            continue
                    before, after = _local_op_window(wording, start, end)
                    op_err = _check_op_alignment(p_cond.op, before, after, clause)
                    if op_err == 'UNSUPPORTED_NEGATION':
                        return DialogueReply(DialogueAction(tool='unsupported', reason='condition_combination'), message)
                    if op_err is not None and p_cond.op == prev.op and 'is not supported by the wording' in op_err:
                        if not (same_field_count > 1 and (
                            (_LOWER_SIDE.search(clause) and prev.op not in ('gt', 'gte'))
                            or (_UPPER_SIDE.search(clause) and prev.op not in ('lt', 'lte'))
                        )):
                            op_err = None
                    if op_err is None:
                        op_ok = True
                        break
                    last_op_err = op_err
                if not op_ok:
                    return RetryFeedback({'conditions': last_op_err or 'Updated comparison disagrees with current wording.'},
                                         unlock=frozenset({'conditions'}))
            else:
                # Value stayed equal (e.g. unit-only "单位改成 F" or inclusivity-only "改成含边界" edit).
                norm_candidate_unit = (
                    _ALL_UNIT_MAP.get(p_cond.unit.strip().casefold(), p_cond.unit.strip())
                    if p_cond.unit is not None else prev.unit
                )
                unit_changed = norm_candidate_unit != prev.unit and norm_candidate_unit is not None and _unit_grounded(norm_candidate_unit, wording, wording)
                op_changed = p_cond.op != prev.op and (
                    (_BOUND_INCLUSIVE_HINT.search(wording) and p_cond.op in ('gte', 'lte'))
                    or (_BOUND_EXCLUSIVE_HINT.search(wording) and p_cond.op in ('gt', 'lt'))
                    or (_OP_GTE.search(wording) and p_cond.op == 'gte')
                    or (_OP_GT.search(wording) and p_cond.op == 'gt')
                    or (_OP_LTE.search(wording) and p_cond.op == 'lte')
                    or (_OP_LT.search(wording) and p_cond.op == 'lt')
                )
                scope_changed = p_cond.scope != prev.scope and (
                    (p_cond.scope == 'experiment' and _SCOPE_EXPERIMENT.search(semantic))
                    or (p_cond.scope == 'record' and _SCOPE_RECORD.search(semantic))
                    or (p_cond.scope == 'effective' and _SCOPE_EFFECTIVE.search(semantic))
                )
                if not (unit_changed or op_changed or scope_changed):
                    return RetryFeedback(
                        {'conditions': f'Updated attribute on "{prev.field}" must be grounded in this turn.'},
                        unlock=frozenset({'conditions'}),
                    )
            # Inherit unit if omitted and previous had one; verify if changed.
            new_unit = p_cond.unit
            if new_unit is None:
                new_unit = prev.unit
            else:
                new_unit = _ALL_UNIT_MAP.get(new_unit.strip().casefold(), new_unit.strip())
                unit_ok = (
                    new_unit == prev.unit
                    or (any(_unit_grounded(new_unit, _local_op_window(wording, s, e)[1], c) for s, e, c in hits)
                        if hits else _unit_grounded(new_unit, wording, wording))
                )
                if not unit_ok:
                    return RetryFeedback({'conditions': f'Updated unit "{new_unit}" must appear in this turn.'},
                                         unlock=frozenset({'conditions'}))
            if (canon_field.casefold() in ('temperature', 'time')
                    and isinstance(p_cond.value, (int, float)) and not isinstance(p_cond.value, bool)
                    and not new_unit):
                missing_unit_any = True
            # Inherit scope unless wording explicitly changed scope.
            new_scope = p_cond.scope
            if not (_SCOPE_EXPERIMENT.search(semantic) or _SCOPE_RECORD.search(semantic) or _SCOPE_EFFECTIVE.search(semantic)):
                new_scope = prev.scope
            updated_cond = Condition(
                field=prev.field, op=p_cond.op, value=p_cond.value, unit=new_unit, scope=new_scope,
            )
            updated[upd_idx] = (updated_cond, prev_fields[upd_idx])
            continue

        # 3c: Newly added condition in this revision.
        norm_c, req_f, err = _ground_condition(p_cond, wording, require_field=True)
        if err == 'UNSUPPORTED_NEGATION':
            return DialogueReply(DialogueAction(tool='unsupported', reason='condition_combination'), message)
        if err == 'MISSING_UNIT' and norm_c is not None:
            missing_unit_any = True
            added.append((norm_c, req_f or norm_c.field))
            continue
        if err is not None or norm_c is None:
            return RetryFeedback({'conditions': err or 'Added condition lacks grounding in this turn.'},
                                 unlock=frozenset({'conditions'}))
        added.append((norm_c, req_f or norm_c.field))

    # Anti-omission check on revision: ensure every newly added/updated condition in this turn was captured.
    echoed_in_turn = sum(
        1 for c, _ in echoed_unchanged.values()
        if _field_appears_positively(c.field, wording) and _find_value_matches(c.value, wording, op=c.op)
    )
    if rev_explicit_count > len(updated) + len(added) + echoed_in_turn:
        return RetryFeedback(
            {'conditions': 'Include every added or updated condition stated in this revision; do not omit any filter.'},
            unlock=frozenset({'conditions'}),
        )

    # Reject unrequested removeConditions.
    if action.removeConditions and not removed_indices:
        return RetryFeedback(
            {'removeConditions': 'Remove a condition only when explicitly requested by the user.'},
            unlock=frozenset({'conditions', 'removeConditions'}),
        )

    # Check untouched previous conditions: inherit in Delta mode, reject silent drops in Full-state mode.
    is_pure_delta = not echoed_unchanged
    final_conds: list[Condition] = []
    final_fields: list[str] = []
    for i, prev in enumerate(prev_conds):
        if i in echoed_unchanged:
            c, f = echoed_unchanged[i]
            final_conds.append(c)
            final_fields.append(f)
        elif i in updated:
            c, f = updated[i]
            final_conds.append(c)
            final_fields.append(f)
        elif i in removed_indices:
            continue
        elif is_pure_delta or (not action.conditions and removed_indices):
            final_conds.append(prev)
            final_fields.append(prev_fields[i])
        else:
            return RetryFeedback(
                {'conditions': 'Preserve all unchanged conditions from the previous search unless explicitly removed.'},
                unlock=frozenset({'conditions'}),
            )

    for c, f in added:
        final_conds.append(c)
        final_fields.append(f)

    if len(final_conds) > MAX_SEARCH_CONDITIONS:
        return DialogueReply(DialogueAction(tool='clarification', missingSlot='condition', reason='conditions_limit'), message)
    if not final_hosts and not final_conds:
        return DialogueReply(DialogueAction(tool='clarification', missingSlot='condition', reason='condition_required'), message)

    # Inherit includeMethods and resultRange unless explicitly changed.
    final_methods = prev_action.includeMethods
    if _METHOD_NEGATION.search(semantic):
        final_methods = False
    elif _requests_methods(wording):
        final_methods = True

    final_range = prev_action.resultRange
    if requests_complete(semantic) or _COMPLETE_SEARCH.search(semantic):
        final_range = 'all'

    merged = base.plan.model_copy(deep=True)
    merged.continuation = 'revision'
    merged.basis = basis
    merged.unresolvedRequirements = []
    merged.action.hosts = final_hosts
    merged.action.conditions = final_conds
    merged.action.removeConditions = []
    merged.action.combination = 'and'
    merged.action.sameRecord = True
    merged.action.resultKind = 'experiments'
    merged.action.resultRange = final_range
    merged.action.includeMethods = final_methods
    _apply_search_presentation(merged, proposal, message, previous=base.plan)

    if missing_unit_any:
        return ClarifyTask(base.question + '\n' + message, 'unit', plan=merged)
    return ExecutePlan(merged, base.question + '\n' + message, requested_fields=tuple(final_fields))
