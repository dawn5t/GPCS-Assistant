"""Ground and guard single-experiment measurement record lookups and continuations."""
from dataclasses import dataclass
import re
from typing import Literal

from assistant.application.qa.ActionGuard import (
    AFTER_TABLE as _AFTER_TABLE, ClarifyTask, DialogueReply, ExecutePlan, GuardOutcome, RetryFeedback, SwitchToNew,
    is_readonly_or_external,
)
from assistant.application.qa.QueryIntent import (
    ENTITY, ID_WIDTH, QUOTED_NAME, display_operand, explicit_context_scope,
    numbered_mentions, short_context_scope, typed_reference, without_format_examples,
)
from assistant.application.qa.RecordProjection import keeps_record_presentation, record_projection
from assistant.application.qa.Validation import identifies_successful_task, resolve_reference
from assistant.application.query.QueryPlan import (
    DialogueAction, ObjectAction, PlannedQuery, QueryPlan, SessionObject, Target, V2Proposal,
)


@dataclass(frozen=True)
class PendingRecordState:
    question: str
    missing: Literal['target', 'record']
    plan: QueryPlan | None
    page: SessionObject | None = None
    previous: SessionObject | None = None


_CLAUSE_END = re.compile(r'[，,。；;！？!?\n]|\.(?=\s|$)')
_PAREN_EXAMPLE = re.compile(
    r'[（(]\s*(?:例如|比如|举例(?:说明)?|示例\s*[:：]|\be\.g\.|\bfor\s+example\b)[^）)\n]*[）)]',
    re.I,
)
_CLAUSE_EXAMPLE = re.compile(
    r'(?:^|[，,。；;：:\s])(?:例如|比如|举例(?:说明)?|示例\s*[:：]|\be\.g\.|\bfor\s+example\b)'
    r'\s*[:：，,]?\s*(?:(?!(?:实际|真正|不过|但是|\b(?:actually|but)\b))[^，,。；;！？!?\n])*',
    re.I,
)
_POSITIVE_RESET = re.compile(
    r'(?:而是|但是?|不过|实际(?:上)?(?:是|为)?|正确(?:的)?(?:是|为)?|应该(?:是|为)?|应(?:是|为)|'
    r'改(?:为|成|用)|更正(?:为|成)|纠正(?:为|成)|换成|'
    r'\b(?:but|rather|instead|actually|should\s+be|meant)\b)',
    re.I,
)
_LOCAL_NEGATION = re.compile(
    r'不是|不对|不要|别|不用|无需|排除|并非|非(?=[A-Za-z0-9\s]|实验|记录)|写错|抄错|说错|'
    r"\b(?:not|never|no|exclude\w*|except|skip|ignore|wrong|mistyped|transposed|"
    r"(?:don|doesn|didn|isn|aren|wasn|weren|won)['’]t|do\s+not)\b",
    re.I,
)
_POSTPOSED_NEGATION = re.compile(
    r'^\s*[」』”"》’\'`]?\s*'
    r'(?!不是\s*(?:(?:所属|父)?实验|记录|行号)?\s*[A-Za-z0-9"“「『])'
    r'(?:不是(?:正确|对的|目标|这|那)?|不对|写错了?|抄错了?|说错了?|错了|不要|排除|除外|以外|'
    r"\b(?:is\s+not|isn['’]t|was\s+not|wasn['’]t|is\s+wrong|was\s+wrong|is\s+incorrect|excluded)\b)",
    re.I,
)
_LOCAL_UNCERTAIN = re.compile(
    r'不确定|不知道|不清楚|可能|也许|或许|大概|要么|或者|'
    r"\b(?:maybe|perhaps|probably|either|unsure|uncertain|not\s+sure|(?:don['’]t|do\s+not)\s+know|or)\b",
    re.I,
)
_GLOBAL_UNCERTAIN = re.compile(
    r'不确定|不知道|不清楚|不太确定|说不准|'
    r"\b(?:unsure|uncertain|not\s+sure|(?:don['’]t|do\s+not)\s+know)\b",
    re.I,
)
_EXPLICIT_CONFIRM = re.compile(
    r'(?<![不未没])(?<!不太)(?<!不能)(?<!无法)(?:确认|确定|核实|核对)|'
    r'\b(?<!not\s)(?<!un)(?:confirm(?:ed)?|verif(?:ied|y)|checked)\b',
    re.I,
)
_ALTERNATIVE_HAI_SHI = re.compile(
    r'(?:实验\s*(?:编号|号|ID)?\s*)?\d+\s*还是\s*(?:实验\s*(?:编号|号|ID)?\s*)?\d+',
    re.I,
)
_POLITE_DIRECTIVE = re.compile(
    r'^\s*(?:could|can|would)\s+you\s+(?:please\s+)?(?:use|select|choose|pick|check|read|look\s+up)\b',
    re.I,
)
_POLITE_TAIL = re.compile(r'^\s*please\s*$', re.I)
_IDENTITY_QUESTION = re.compile(
    r'是不是|对不对|对吗|(?:^|[，,\s])(?:是|属于|在)[^，,。；;]{1,32}吗(?=[？?\s]*$)|'
    r'\b(?:is\s+it|could\s+it\s+be|might\s+it\s+be|was\s+it|'
    r'is\s+(?:the\s+)?(?:right|correct)\s+(?:one|experiment)|(?:if|whether)\s+(?:it|experiment))\b',
    re.I,
)
_NON_EXPERIMENT_LABEL = re.compile(
    r'(?:样本|元件|(?:实验)?方法|(?:遗传|生物)背景|校准|\b(?:sample|part|method|context|calibration)\b)'
    r'\s*(?:(?:的\s*)?(?:编号|号|ID|名称|名字|标题|number|no\.?))?\s*(?:为|是|[:：=#])?\s*$',
    re.I,
)
_NON_RECORD_LABEL = re.compile(
    rf'(?:{ENTITY}|样本|\bsample\b)'
    r'\s*(?:(?:的\s*)?(?:编号|号|ID|number|no\.?))?\s*(?:为|是|[:：=#])?\s*$',
    re.I,
)
_RECORD_LABEL_BEFORE = re.compile(
    r'(?:(?:原(?:始)?|测量)?记录|行号|数据行|孔位|\b(?:measurement\s+)?(?:record|row|entry|well)\b)'
    r'\s*(?:(?:的\s*)?(?:编号|号|ID|number|no\.?))?\s*(?:为|是|改为|改成|更正为|纠正为|换成|should\s+be|is|to)?\s*[:：=#]?\s*$',
    re.I,
)
_OPAQUE_RECORD_TOKEN = re.compile(r'[A-Za-z0-9]+(?:[_|.-][A-Za-z0-9_-]+)+')
_RECORD_CONJ = re.compile(
    r'^\s*(?:[、，,]\s*)?(?:以及|还有|和|与|及|或(?:者)?|\b(?:and|or|plus)\b)\s*'
    r'(?:(?:记录|行号|\b(?:record|row)\b)\s*)?'
    r'(?:["“「『‘\'][^"”」』’\']+["”」』’\']|[A-Za-z0-9]+(?:[_|.-][A-Za-z0-9_-]+)+)',
    re.I,
)
_RECORD_CORRECTION_SIGNAL = re.compile(
    r'写错|抄错|说错|更正|纠正|改(?:为|成|用)|换成|正确(?:的)?(?:是|为)|应该(?:是|为)|应(?:是|为)|'
    r'\b(?:should\s+be|meant|typo|mistyped|transposed|wrong\s+(?:record|row|well)|'
    r'correct(?:ed)?\s+(?:record|row)|replace\s+(?:the\s+)?record|switch\s+to|'
    r'change\s+(?:the\s+)?(?:record|row))\b',
    re.I,
)
_UNSUPPORTED_FILTER = re.compile(
    r'仅当|只在|前提|筛选|宿主(?:是|为|等于|标签)|'
    r'(?:温度|时间|培养基|浓度|\b(?:temperature|time|medium|concentration|batch)\b)\s*'
    r'(?:等于|大于|小于|不低于|不超过|包含|为|[=<>])|'
    r'\b(?:only\s+if|provided\s+that|subject\s+to|criterion|filter(?:ed|s)?|host\s+(?:is|must|label))\b',
    re.I,
)
_UNSUPPORTED_EXTRA_LOOKUP = re.compile(
    r'登记(?:的)?方法|方法(?:的)?(?:步骤|名称|编号|详情)|实验详情|记录总数|'
    r'(?:关联|相关)(?:的)?(?:元件|遗传背景)(?:的)?(?:名称|编号|详情)|'
    r'\b(?:registered\s+method|method\s+(?:name|ID|steps)|experiment\s+details?|record\s+count)\b',
    re.I,
)
_HEADER_MENTION = re.compile(
    r'表头|列名|列标题|\b(?:header|heading|caption|column\s+(?:label|name|title))\b',
    re.I,
)
_DEICTIC_EXPERIMENT = re.compile(
    r'当前(?:页(?:面)?)?|本页|这页|该实验|这个实验|那个实验|刚才|上一轮|上次|同一(?:个)?实验|同个实验|所属实验(?:照旧|不变|还是)|'
    r'它|\b(?:this|that|current|previous|same|it|its)\b',
    re.I,
)
_REVISION_CUES = re.compile(
    r'照旧|不变|保持|沿用|保留|同一(?:个)?实验|同个实验|刚才|上一轮|上次|还是|仍然|'
    r'更正|纠正|改(?:为|成|用)|换成|换查|换个实验|'
    r'\b(?:same|previous|keep|retain|unchanged|still|instead|correct(?:ed)?|change|switch|replace)\b',
    re.I,
)
_NEW_TOPIC_SIGNAL = re.compile(
    r'^\s*(?:算了|换(?:个|一个)?(?:问题|话题|题)|先不查(?:这|那)|另查|(?:请)?改查|'
    r'(?:never\s+mind|forget\s+that|new\s+(?:question|task)|different\s+question|switch\s+to|instead\s+(?:check|look))\b)',
    re.I,
)
_OTHER_TASK_CUE = re.compile(
    r'登记(?:的)?方法|方法(?:步骤|原文|详情|标题)|关联(?:的)?实验|用在哪些实验|哪些实验(?:用到|使用|关联)|'
    r'宿主(?:是|为|等于|标签)|培养基|筛(?:选)?实验|符合条件的实验|搜索方法|'
    r'(?:查(?:看|询|找)?|列出?|查看|显示)\s*(?:元件|方法|背景|校准|实验\s*\d+\s*的(?:方法|概览|详情))|'
    r'\b(?:registered\s+method|method\s+(?:steps|title|body)|which\s+experiments?\s+(?:used|use|have)|'
    r'associated\s+experiments?|host\s+(?:is|label)|medium|filter\s+experiments?|'
    r'(?:show|list|find|check|view)\s+(?:the\s+)?(?:part|method|context|calibration)\b)\b',
    re.I,
)
_EXPERIMENT_PAIR = re.compile(
    r'(?:(?:所属|父)?实验\s*(?:编号|号|ID)?\s*[:：]?\s*|experiments?\s+(?:IDs?\s+)?)?'
    r'(?P<first>[0-9０-９]{1,20})\s*(?:或(?:者)?|还是|和|与|\bor\b|\band\b)\s*'
    r'(?:(?:所属|父)?实验\s*(?:编号|号|ID)?\s*[:：]?\s*|experiment\s+)?(?P<second>[0-9０-９]{1,20})',
    re.I,
)
_ORDINAL_FIRST = re.compile(
    r'第\s*[一1１]\s*[个项]|前面?那(?:一)?[个项]|前一个|\b(?:the\s+)?first(?:\s+one)?\b',
    re.I,
)
_ORDINAL_SECOND = re.compile(
    r'第\s*[二2２]\s*[个项]|后面?那(?:一)?[个项]|后一个|\b(?:the\s+)?second(?:\s+one)?\b',
    re.I,
)
_EXP_UNRESOLVED_HINT = re.compile(
    r'action\.target(?:\.(?:id|value))?|实验|\b(?:experiment|parent|owning)\b',
    re.I,
)
_NON_EXP_UNRESOLVED = re.compile(
    r'action\.(?:conditions|hosts|fields|relationshipKinds|resultRange)|'
    r'筛选|条件|宿主|单位|方法|步骤|只读|写入|不支持|'
    r'\b(?:condition|host|unit|method|filter|write|readonly|unsupported)\b',
    re.I,
)
_BARE_INT = re.compile(r'(?<![A-Za-z0-9_.|+/-])([0-9０-９]{1,20})(?![A-Za-z0-9_|+/-]|\.\d)')
_FORMAT_CUE = re.compile(r'表格|列成表|简短|简洁|\b(?:table|brief)\b', re.I)
_KEEPS_SAME_EXPERIMENT = re.compile(
    r'所属实验[^，,。；;]{0,12}(?:照旧|不变|保持|还是)|'
    r'(?:同一(?:个)?|同个|原(?:来|有)?|刚才|上一轮|上次)(?:的)?实验|'
    r'实验(?:号|编号)?(?:照旧|不变|没(?:有)?错)|'
    r'\b(?:(?:same|previous|prior)\s+experiment|keep\s+(?:the\s+)?(?:same|previous)?\s*experiment)\b',
    re.I,
)
_BARE_EXPERIMENT_PRONOUN = re.compile(
    r'它|这个实验|那个实验|\b(?:it|its|this\s+experiment|that\s+experiment)\b',
    re.I,
)


def record_read(proposal: V2Proposal) -> bool:
    action = proposal.action
    return isinstance(action, ObjectAction) and action.tool == 'record_measurements'


def strip_examples(message: str) -> str:
    base = without_format_examples(message)
    base = _PAREN_EXAMPLE.sub(lambda m: ' ' * len(m[0]), base)
    return _CLAUSE_EXAMPLE.sub(lambda m: ' ' * len(m[0]), base)


def _split_clauses(text: str) -> list[tuple[int, int, str, str]]:
    """Return (start, end, clause_text, delimiter) preserving offsets in text."""
    masked = QUOTED_NAME.sub(lambda m: ' ' * len(m[0]), text)
    clauses: list[tuple[int, int, str, str]] = []
    pos = 0
    for match in _CLAUSE_END.finditer(masked):
        clauses.append((pos, match.start(), text[pos:match.start()], match[0]))
        pos = match.end()
    if pos < len(text):
        clauses.append((pos, len(text), text[pos:], ''))
    return clauses


def _mask_spans(text: str, spans: list[tuple[int, int]]) -> str:
    if not spans:
        return text
    chars = list(text)
    for start, end in spans:
        for idx in range(max(0, start), min(len(chars), end)):
            chars[idx] = ' '
    return ''.join(chars)


def has_local_uncertainty(wording: str) -> bool:
    """Return True when wording carries hedging or alternative markers around a target reply."""
    plain = QUOTED_NAME.sub(' ', wording)
    return bool(_LOCAL_UNCERTAIN.search(plain) or re.search(r'还是', plain))


def message_is_uncertain(wording: str) -> bool:
    uncertain = False
    for _, _, clause, _ in _split_clauses(wording):
        plain = QUOTED_NAME.sub(' ', clause)
        has_uncertain = bool(_GLOBAL_UNCERTAIN.search(plain))
        stripped = _GLOBAL_UNCERTAIN.sub(' ', plain)
        has_confirm = bool(_EXPLICIT_CONFIRM.search(stripped))
        if has_uncertain and not has_confirm:
            uncertain = True
        elif has_confirm and not has_uncertain:
            uncertain = False
    return uncertain


def _record_clause_is_question(wording: str, record_id: str) -> bool:
    for _, _, clause, ending in _split_clauses(wording):
        if record_id not in clause:
            continue
        plain = QUOTED_NAME.sub(' ', clause).strip()
        if ending in ('?', '？') and not _POLITE_DIRECTIVE.match(plain):
            return True
        if _IDENTITY_QUESTION.search(plain):
            return True
    return False


def is_unconfirmed_question(wording: str) -> bool:
    polite_open = False
    for _, _, clause, ending in _split_clauses(wording):
        plain = QUOTED_NAME.sub(' ', clause).strip()
        is_polite = bool(_POLITE_DIRECTIVE.match(plain))
        allows_q = (
            is_polite
            or (polite_open and (bool(_POLITE_TAIL.fullmatch(plain)) or keeps_record_presentation(clause)))
        )
        if ending in ('?', '？') and not allows_q:
            return True
        if _IDENTITY_QUESTION.search(plain):
            return True
        polite_open = (is_polite or polite_open) and ending in (',', '，')
    return False


_OWNERSHIP_TAIL = re.compile(
    r'^\s*[」』”"》’\'`]?\s*(?:属于|在哪个实验|属于哪|来自哪|'
    r'\b(?:belongs?\s+to|is\s+(?:in|from)\s+(?:which\s+)?experiment|comes?\s+from)\b)',
    re.I,
)


def _local_polarity(clause: str, start: int, end: int, *, for_record: bool = False) -> Literal['positive', 'negated', 'uncertain', 'display']:
    before = clause[:start]
    after = clause[end:]
    if display_operand(before, after):
        return 'display'
    plain_before = QUOTED_NAME.sub(' ', before)
    plain_after = QUOTED_NAME.sub(' ', after)
    local_before = plain_before
    for reset in _POSITIVE_RESET.finditer(plain_before):
        local_before = plain_before[reset.end():]
    # Handle unpunctuated negation followed by affirmative reset: "不是实验 12 是实验 386".
    affirm = list(re.finditer(r'(?<!不)(?<!非)(?:是|为)\s*(?:(?:所属|父)?实验|记录|行号)?\s*', local_before))
    if len(affirm) >= 1 and re.search(r'[A-Za-z0-9]', local_before[:affirm[-1].start()]):
        local_before = local_before[affirm[-1].start():]
    if _LOCAL_NEGATION.search(local_before) or _POSTPOSED_NEGATION.match(plain_after):
        return 'negated'
    if _LOCAL_UNCERTAIN.search(local_before):
        if not (for_record and _OWNERSHIP_TAIL.match(plain_after)):
            return 'uncertain'
    if not for_record and _ALTERNATIVE_HAI_SHI.search(QUOTED_NAME.sub(' ', clause)):
        return 'uncertain'
    # Check immediate trailing "or ..." alternative.
    if re.match(r'^\s*[」』”"》’\'`]?\s*(?:或(?:者)?|还是|\bor\b)\s*(?:(?:实验|记录)\s*)?[A-Za-z0-9"“「『]', plain_after, re.I):
        return 'uncertain'
    return 'positive'


def _find_record_occurrences(wording: str, record_id: str) -> list[tuple[int, int, str]]:
    """Return (start, end, polarity) for exact literal record_id occurrences."""
    if not record_id or len(record_id) > 128 or any(ord(ch) < 32 for ch in record_id):
        return []
    hits: list[tuple[int, int, str]] = []
    quotes = list(QUOTED_NAME.finditer(wording))
    quoted_spans = [(m.start(), m.end()) for m in quotes]
    clauses = _split_clauses(wording)

    def clause_for(pos: int) -> tuple[int, str] | None:
        for c_start, c_end, c_text, _ in clauses:
            if c_start <= pos <= c_end:
                return c_start, c_text
        return None

    for match in quotes:
        inner = match[0][1:-1]
        if inner != record_id:
            continue
        loc = clause_for(match.start())
        if not loc:
            continue
        c_start, c_text = loc
        rel_start, rel_end = match.start() - c_start, match.end() - c_start
        if _NON_RECORD_LABEL.search(c_text[:rel_start]):
            continue
        if record_id.isdecimal() and not _RECORD_LABEL_BEFORE.search(c_text[:rel_start]):
            continue
        hits.append((match.start(), match.end(), _local_polarity(c_text, rel_start, rel_end, for_record=True)))

    boundary = re.compile(
        r'(?<![A-Za-z0-9_.|+/-])' + re.escape(record_id) + r'(?![A-Za-z0-9_|+/-]|\.(?!\s|$))'
    )
    for match in boundary.finditer(wording):
        if any(qs <= match.start() and match.end() <= qe for qs, qe in quoted_spans):
            continue
        loc = clause_for(match.start())
        if not loc:
            continue
        c_start, c_text = loc
        rel_start, rel_end = match.start() - c_start, match.end() - c_start
        if _NON_RECORD_LABEL.search(c_text[:rel_start]):
            continue
        if record_id.isdecimal() and not _RECORD_LABEL_BEFORE.search(c_text[:rel_start]):
            continue
        hits.append((match.start(), match.end(), _local_polarity(c_text, rel_start, rel_end, for_record=True)))
    return hits


def _verify_record_id(wording: str, record_id: str | None) -> bool:
    if not record_id:
        return False
    hits = _find_record_occurrences(wording, record_id)
    if not hits:
        return False
    return any(pol == 'positive' for _, _, pol in hits) and not any(pol == 'uncertain' for _, _, pol in hits)


def _positive_record_tokens(wording: str) -> set[str]:
    """Collect distinct positively-mentioned record-like tokens in wording."""
    tokens: set[str] = set()
    quotes = list(QUOTED_NAME.finditer(wording))
    quoted_spans = [(m.start(), m.end()) for m in quotes]
    for c_start, _, c_text, _ in _split_clauses(wording):
        for match in _OPAQUE_RECORD_TOKEN.finditer(c_text):
            abs_start, abs_end = c_start + match.start(), c_start + match.end()
            if any(qs <= abs_start and abs_end <= qe for qs, qe in quoted_spans):
                continue
            if _NON_RECORD_LABEL.search(c_text[:match.start()]):
                continue
            # Ignore pure decimals like 30.5 or dates like 2026-06-16.
            tok = match[0]
            if re.fullmatch(r'\d+\.\d+', tok) or re.fullmatch(r'\d{4}-\d{2}-\d{2}', tok):
                continue
            if _local_polarity(c_text, match.start(), match.end()) == 'positive':
                tokens.add(tok)
        for label in re.finditer(
            r'(?:(?:原(?:始)?|测量)?记录|行号|数据行|\b(?:record|row)\b)\s*(?:编号|号|ID|number)?\s*(?:为|是|[:：=#])?\s*',
            c_text, re.I,
        ):
            tail = c_text[label.end():]
            quoted = QUOTED_NAME.match(tail)
            if quoted:
                val = quoted[0][1:-1]
                s, e = label.end(), label.end() + quoted.end()
            else:
                tok_m = re.match(r'[A-Za-z0-9]+(?:[_.|-][A-Za-z0-9_-]+)*', tail)
                if not tok_m or not any(ch.isdigit() or ch in '_.|-' for ch in tok_m[0]):
                    continue
                val = tok_m[0]
                s, e = label.end(), label.end() + tok_m.end()
            if _local_polarity(c_text, s, e) == 'positive':
                tokens.add(val)
    return tokens


def _has_multiple_records(wording: str, record_id: str) -> bool:
    for _, end, pol in _find_record_occurrences(wording, record_id):
        if pol == 'positive' and _RECORD_CONJ.match(wording[end:]):
            return True
    positives = _positive_record_tokens(wording)
    return len(positives) > 1 and record_id in positives


def _detect_unapplied_record_correction(wording: str, old_record_id: str) -> bool:
    plain = QUOTED_NAME.sub(' ', wording)
    if not _RECORD_CORRECTION_SIGNAL.search(plain) and not re.search(
        r'(?:不是|非|\bnot\b)\s*' + re.escape(old_record_id), wording, re.I
    ):
        return False
    positives = _positive_record_tokens(wording)
    return any(tok != old_record_id for tok in positives)


def _unsupported_record_extras(wording: str) -> str | None:
    plain = QUOTED_NAME.sub(' ', wording)
    for _, _, clause, _ in _split_clauses(plain):
        if _HEADER_MENTION.search(clause):
            continue
        if _UNSUPPORTED_FILTER.search(clause):
            return 'Record lookup cannot apply host or condition filters.'
        if _UNSUPPORTED_EXTRA_LOOKUP.search(clause):
            return 'Record lookup retrieves one record only and cannot bundle method or experiment details.'
    return None


def _name_spans(wording: str, name: str) -> list[tuple[int, int, str]]:
    """Locate exact occurrences of experiment name and their local polarity."""
    if not name or not name.strip() or len(name) > 200:
        return []
    if name.strip().translate(ID_WIDTH).isdecimal():
        return []
    if re.search(r'请列|附来源|列成表|please\s+list', name, re.I):
        return []
    quotes = list(QUOTED_NAME.finditer(wording))
    quoted_spans = [(m.start(), m.end()) for m in quotes]
    clauses = _split_clauses(wording)

    def clause_for(pos: int) -> tuple[int, str] | None:
        for c_start, c_end, c_text, _ in clauses:
            if c_start <= pos <= c_end:
                return c_start, c_text
        return None

    hits: list[tuple[int, int, str]] = []
    for match in quotes:
        if match[0][1:-1] != name:
            continue
        loc = clause_for(match.start())
        if not loc:
            continue
        c_start, c_text = loc
        rel_start, rel_end = match.start() - c_start, match.end() - c_start
        if _NON_EXPERIMENT_LABEL.search(c_text[:rel_start]):
            continue
        hits.append((match.start(), match.end(), _local_polarity(c_text, rel_start, rel_end)))

    # Prevent matching a strict substring inside a longer quoted title.
    if not hits and any(name in match[0][1:-1] for match in quotes):
        return []

    pattern = re.compile(r'(?<![A-Za-z0-9_])' + re.escape(name) + r'(?![A-Za-z0-9_])')
    for match in pattern.finditer(wording):
        if any(qs <= match.start() and match.end() <= qe for qs, qe in quoted_spans):
            continue
        loc = clause_for(match.start())
        if not loc:
            continue
        c_start, c_text = loc
        rel_start, rel_end = match.start() - c_start, match.end() - c_start
        if _NON_EXPERIMENT_LABEL.search(c_text[:rel_start]):
            continue
        hits.append((match.start(), match.end(), _local_polarity(c_text, rel_start, rel_end)))
    return hits


def experiment_id_mentions(wording: str, *, allow_bare: bool = False,
                            exclude_record: str | None = None) -> tuple[set[str], set[str], bool]:
    """Return (positive_exp_ids, other_entity_types, has_uncertain_exp)."""
    positives: set[str] = set()
    other_types: set[str] = set()
    has_uncertain = False
    clauses = _split_clauses(wording)

    def clause_for(pos: int) -> tuple[int, str] | None:
        for c_start, c_end, c_text, _ in clauses:
            if c_start <= pos <= c_end:
                return c_start, c_text
        return None

    mentions = numbered_mentions(wording, literal_operands=True)
    for ref, match in mentions:
        loc = clause_for(match.start())
        if not loc:
            continue
        c_start, c_text = loc
        rel_start, rel_end = match.start() - c_start, match.end() - c_start
        if rel_end <= len(c_text):
            pol = _local_polarity(c_text, rel_start, rel_end)
        else:
            # Appositive spans may cross a comma; evaluate prefix in start clause and suffix in end clause.
            end_loc = clause_for(match.end())
            suffix = end_loc[1][match.end() - end_loc[0]:] if end_loc else ''
            combined = c_text[:rel_start] + 'X' + suffix
            pol = _local_polarity(combined, rel_start, rel_start + 1)
        if pol == 'display':
            continue
        if ref.type != 'experiment':
            if pol == 'positive':
                other_types.add(ref.type)
            continue
        if pol == 'uncertain':
            has_uncertain = True
        elif pol == 'positive':
            positives.add(ref.id)

    # Also detect sample mentions explicitly ("样本 386" / "sample 386") which QueryIntent excludes from EntityKind.
    for match in re.finditer(r'(?:样本|\bsample\b)\s*(?:编号|号|ID|number|no\.?)?\s*[:：=#]?\s*[0-9０-９]+', wording, re.I):
        loc = clause_for(match.start())
        if not loc:
            continue
        c_start, c_text = loc
        if _local_polarity(c_text, match.start() - c_start, match.end() - c_start) == 'positive':
            other_types.add('sample')

    if allow_bare:
        masked = wording
        if exclude_record:
            rec_spans = [(s, e) for s, e, _ in _find_record_occurrences(wording, exclude_record)]
            masked = _mask_spans(masked, rec_spans)
        # Also mask any opaque record tokens (like 9_1) so digits inside them aren't read as bare experiment IDs.
        opaque_spans = [m.span() for m in _OPAQUE_RECORD_TOKEN.finditer(masked)]
        masked = _mask_spans(masked, opaque_spans)
        for c_start, _, c_text, _ in _split_clauses(masked):
            for match in _BARE_INT.finditer(c_text):
                raw = match[1].translate(ID_WIDTH).lstrip('0')
                if not raw or len(raw) > 20:
                    continue
                before = c_text[:match.start()]
                after = c_text[match.end():]
                if _NON_EXPERIMENT_LABEL.search(before) or _RECORD_LABEL_BEFORE.search(before):
                    continue
                # Skip ordinals like "第 1 个" or quantities like "30 C".
                if re.search(r'第\s*$', before) and re.match(r'\s*[个项条行]', after):
                    continue
                if re.match(r'\s*(?:%|°|C\b|h\b|min\b|秒|分钟|小时|天|列|个|条|项)', after, re.I):
                    continue
                pol = _local_polarity(c_text, match.start(), match.end())
                if pol == 'uncertain':
                    has_uncertain = True
                elif pol == 'positive':
                    positives.add(raw)
    return positives, other_types, has_uncertain


def _experiment_pair(question: str) -> tuple[str, str] | None:
    wording = strip_examples(question)
    plain = QUOTED_NAME.sub(' ', wording)
    matches = list(_EXPERIMENT_PAIR.finditer(plain))
    if len(matches) != 1:
        return None
    first = matches[0]['first'].translate(ID_WIDTH).lstrip('0')
    second = matches[0]['second'].translate(ID_WIDTH).lstrip('0')
    if not first or not second or first == second:
        return None
    return first, second


def _pair_ordinal_choice(wording: str, pair: tuple[str, str]) -> str | None:
    plain = QUOTED_NAME.sub(' ', wording)
    has_first = bool(_ORDINAL_FIRST.search(plain))
    has_second = bool(_ORDINAL_SECOND.search(plain))
    if has_first and not has_second:
        return pair[0]
    if has_second and not has_first:
        return pair[1]
    return None


def _only_missing_experiment_unresolved(unresolved: list[str]) -> bool:
    if not unresolved:
        return True
    for item in unresolved:
        text = item.strip()
        if not text or _NON_EXP_UNRESOLVED.search(text) or not _EXP_UNRESOLVED_HINT.search(text):
            return False
    return True


_ZH_POSSESSIVE_PROJECTION = re.compile(
    r'(?<=(?:列出|给出|给我|显示|提供|输出|核对|查看|查询|返回))\s*(?:它的|其|该记录的|这条记录的|这行的)',
)


def _apply_presentation(merged: QueryPlan, proposal: V2Proposal, message: str,
                        previous: QueryPlan | None = None) -> None:
    prev_pres = previous.presentation if previous is not None else None
    if prev_pres is None and merged.presentation.columns:
        probe = merged.model_copy(deep=True)
        probe.presentation.columns = []
        probe_message = _ZH_POSSESSIVE_PROJECTION.sub('', message)
        record_projection(probe, probe_message, previous=None)
        if probe.presentation.columns:
            explicit_cols = set(probe.presentation.columns)
            merged.presentation.columns = [
                col for col in merged.presentation.columns
                if col not in ('recordId', 'experimentId') or col in explicit_cols
            ]
    record_projection(merged, message, previous=prev_pres)
    if _AFTER_TABLE.search(message):
        merged.presentation.sourcePlacement = 'afterTable'
    elif prev_pres is None and proposal.presentation.sourcePlacement == 'afterTable':
        merged.presentation.sourcePlacement = 'afterTable'
    if _FORMAT_CUE.search(message) and proposal.presentation.format != 'default':
        merged.presentation.format = proposal.presentation.format


def _is_explicit_topic_switch(proposal: V2Proposal, message: str, wording: str,
                              pending: PendingRecordState) -> bool:
    plain = QUOTED_NAME.sub(' ', wording)
    if _NEW_TOPIC_SIGNAL.search(plain):
        return True
    if not record_read(proposal):
        if isinstance(proposal.action, DialogueAction):
            return False
        if _OTHER_TASK_CUE.search(plain):
            return True
        return False
    # Same tool: only a topic switch if continuation == 'new' AND supplies both a new experiment and a new record
    # in an independent question (not answering pending).
    if proposal.continuation == 'new' and pending.plan is not None:
        saved = pending.plan.action
        if (isinstance(saved, ObjectAction) and proposal.action.recordId
                and proposal.action.recordId != saved.recordId
                and proposal.action.target.mode == 'id'
                and _OTHER_TASK_CUE.search(plain)):
            return True
    return False


def check_record_new(proposal: V2Proposal, message: str, page: SessionObject | None,
                     previous: SessionObject | None) -> GuardOutcome:
    """Validate a new record_measurements proposal."""
    action = proposal.action
    assert isinstance(action, ObjectAction) and action.tool == 'record_measurements'
    wording = strip_examples(message)
    semantic = QUOTED_NAME.sub(' ', wording)

    if is_readonly_or_external(message):
        return DialogueReply(DialogueAction(tool='unsupported', reason='readonly'), message)
    if action.target.type != 'experiment':
        return RetryFeedback({'target': 'record_measurements requires an experiment target.'},
                             unlock=frozenset({'target'}))
    for field in ('chooseRelated', 'fields'):
        if getattr(action, field):
            return RetryFeedback({field: f'{field} is incompatible with record_measurements.'},
                                 unlock=frozenset({field}))

    # Mask verified experiment name before checking extra filters / multi-record tokens.
    title_spans: list[tuple[int, int]] = []
    if action.target.mode == 'name' and action.target.value:
        title_spans = [(s, e) for s, e, pol in _name_spans(wording, action.target.value) if pol == 'positive']
    wording_no_title = _mask_spans(wording, title_spans)

    if extra := _unsupported_record_extras(wording_no_title):
        return RetryFeedback({'capacity': extra}, unlock=frozenset({'tool'}))

    if not action.recordId or not _verify_record_id(wording_no_title, action.recordId):
        return RetryFeedback(
            {'recordId': 'Copy the complete literal recordId from the current request, ignoring examples and excluded IDs.'},
            unlock=frozenset({'recordId'}),
        )
    if _has_multiple_records(wording_no_title, action.recordId):
        return RetryFeedback(
            {'recordId': 'record_measurements reads one record at a time. Clarify which single record to read.'},
            unlock=frozenset({'tool', 'recordId'}),
        )

    positives, other_types, has_uncertain = experiment_id_mentions(wording_no_title, allow_bare=False)
    target = action.target

    cleaned = proposal.query_plan()
    cleaned.continuation = 'new'

    if target.mode == 'id':
        if proposal.unresolvedRequirements:
            return RetryFeedback({'unresolvedRequirements': 'Resolve missing inputs before executing.'})
        if has_uncertain or positives != {target.id}:
            return RetryFeedback(
                {'target': 'Bind the unique positive experiment ID stated in the request, or use demonstrative if missing.'},
                unlock=frozenset({'target'}),
            )
        _apply_presentation(cleaned, proposal, wording)
        return ExecutePlan(cleaned, message, bound_target={'type': 'experiment', 'id': target.id})

    if target.mode == 'name':
        if proposal.unresolvedRequirements:
            return RetryFeedback({'unresolvedRequirements': 'Resolve missing inputs before executing.'})
        if target.match != 'exact':
            return RetryFeedback(
                {'target': 'record_measurements requires exact experiment name matching (match="exact").'},
                unlock=frozenset({'target'}),
            )
        if positives and not has_uncertain:
            return RetryFeedback(
                {'target': 'An explicit numeric experiment ID is present in the request; use target.mode="id" instead of mode="name".'},
                unlock=frozenset({'target'}),
            )
        if not title_spans or has_uncertain:
            return RetryFeedback(
                {'target': 'Use the complete literal experiment title from the request with match="exact".'},
                unlock=frozenset({'target'}),
            )
        _apply_presentation(cleaned, proposal, wording)
        return ExecutePlan(cleaned, message)

    # target.mode == 'reference'
    scope = explicit_context_scope(wording_no_title)
    ref_hint = typed_reference(wording_no_title)

    if positives and not has_uncertain:
        bound = resolve_reference(target, page, previous) if target.reference in ('page', 'previous') else None
        if not (bound is not None and scope == target.reference and positives == {bound['id']}):
            return RetryFeedback(
                {'target': 'The request specifies an explicit experiment ID. Bind target mode="id" instead of a reference.'},
                unlock=frozenset({'target'}),
            )

    if target.reference == 'demonstrative':
        if not _only_missing_experiment_unresolved(proposal.unresolvedRequirements):
            return RetryFeedback({'unresolvedRequirements': 'Resolve all non-experiment requirements before reading.'})
        if scope in ('page', 'previous') and not has_uncertain:
            bound = resolve_reference(Target(mode='reference', type='experiment', reference=scope), page, previous)
            if bound is not None:
                cleaned.action.target = Target(mode='reference', type='experiment', reference=scope)
                cleaned.unresolvedRequirements = []
                _apply_presentation(cleaned, proposal, wording)
                return ExecutePlan(cleaned, message, bound_target=bound)
        # Ambiguous page vs previous when user uses a demonstrative reference.
        if (page and previous and page['type'] == 'experiment' and previous['type'] == 'experiment'
                and page['id'] != previous['id'] and not scope and _DEICTIC_EXPERIMENT.search(wording_no_title)
                and not has_uncertain and not positives):
            cleaned.unresolvedRequirements = []
            _apply_presentation(cleaned, proposal, wording)
            return ClarifyTask(message, 'target', 'experiment', plan=cleaned, previous=previous)
        # If user explicitly says "这个实验"/"当前实验" and exactly one experiment context exists, resolve it.
        if (not proposal.unresolvedRequirements and not has_uncertain and not positives and not other_types
                and ref_hint is not None and ref_hint.type == 'experiment' and not message_is_uncertain(wording_no_title)):
            bound = resolve_reference(ref_hint, page, previous)
            if bound is not None:
                cleaned.action.target = ref_hint
                _apply_presentation(cleaned, proposal, wording)
                return ExecutePlan(cleaned, message, bound_target=bound)
        # Missing owning experiment -> save pending clarification with projected columns (zero GET).
        cleaned.unresolvedRequirements = []
        _apply_presentation(cleaned, proposal, wording)
        return ClarifyTask(message, 'target', 'experiment', plan=cleaned)

    # target.reference in ('page', 'previous')
    if proposal.unresolvedRequirements:
        return RetryFeedback({'unresolvedRequirements': 'Resolve missing inputs before executing.'})
    if has_uncertain or other_types or not _DEICTIC_EXPERIMENT.search(wording_no_title):
        return RetryFeedback(
            {'target': 'A page or previous experiment reference requires explicit wording in the request.'},
            unlock=frozenset({'target'}),
        )
    if (page and previous and page['type'] == 'experiment' and previous['type'] == 'experiment'
            and page['id'] != previous['id'] and not scope):
        _apply_presentation(cleaned, proposal, wording)
        return ClarifyTask(message, 'target', 'experiment', plan=cleaned, previous=previous)
    if scope and target.reference != scope:
        return RetryFeedback(
            {'target': f'Bind target.reference to "{scope}" as stated in the request.'},
            unlock=frozenset({'target'}),
        )
    bound = resolve_reference(target, page, previous)
    if bound is None:
        cleaned.action.target = Target(mode='reference', type='experiment', reference='demonstrative')
        _apply_presentation(cleaned, proposal, wording)
        return ClarifyTask(message, 'target', 'experiment', plan=cleaned)
    _apply_presentation(cleaned, proposal, wording)
    return ExecutePlan(cleaned, message, bound_target=bound)


def check_record_continuation(proposal: V2Proposal, message: str, pending: PendingRecordState,
                              page: SessionObject | None, previous: SessionObject | None) -> GuardOutcome:
    """Validate a reply to a pending record_measurements clarification (missing target or record)."""
    wording = strip_examples(message)
    semantic = QUOTED_NAME.sub(' ', wording)

    if is_readonly_or_external(message):
        return DialogueReply(DialogueAction(tool='unsupported', reason='readonly'), message)

    if _is_explicit_topic_switch(proposal, message, wording, pending):
        return SwitchToNew()

    # Model abstention: keep pending intact so verified recordId & presentation are never wiped.
    if isinstance(proposal.action, DialogueAction):
        if proposal.action.tool == 'unsupported':
            return DialogueReply(proposal.action, message)
        if proposal.action.tool == 'clarification':
            if pending.missing == 'target':
                if is_unconfirmed_question(wording) or message_is_uncertain(wording):
                    return ClarifyTask(pending.question, pending.missing, 'experiment', keep_pending=True)
                # If the user supplied an unambiguous standalone title or experiment ID, prompt the model to bind it.
                positives, other_types, has_uncertain = experiment_id_mentions(
                    wording, allow_bare=True,
                    exclude_record=pending.plan.action.recordId if pending.plan and isinstance(pending.plan.action, ObjectAction) else None,
                )
                if len(positives) == 1 and not other_types and not has_uncertain:
                    return RetryFeedback(
                        {'target': f'The user confirmed experiment {next(iter(positives))}. Return record_measurements with target mode="id" and preserve the saved recordId.'},
                        unlock=frozenset({'tool', 'continuation', 'target', 'recordId', 'presentation'}),
                    )
            return ClarifyTask(pending.question, pending.missing, 'experiment', keep_pending=True)
        return SwitchToNew()

    if not record_read(proposal):
        # Bare non-experiment entity replies (e.g. "元件 874", "样本 386") keep pending without business GETs.
        positives, other_types, _ = experiment_id_mentions(wording, allow_bare=False)
        if other_types and not positives:
            return ClarifyTask(pending.question, pending.missing, 'experiment', keep_pending=True)
        # User did not switch topic; prompt model to complete the pending record lookup.
        return RetryFeedback(
            {'tool': 'Complete the pending record_measurements lookup with the supplied experiment and retained recordId.'},
            unlock=frozenset({'tool', 'continuation', 'target', 'recordId', 'presentation'}),
        )

    action = proposal.action
    assert isinstance(action, ObjectAction)
    if pending.plan is None or not isinstance(pending.plan.action, ObjectAction):
        return ClarifyTask(pending.question, pending.missing, 'experiment', keep_pending=True)

    saved_plan = pending.plan
    saved_action = saved_plan.action
    combined_question = pending.question + '\n' + message

    if pending.missing == 'record':
        if is_unconfirmed_question(wording) or message_is_uncertain(wording):
            return ClarifyTask(pending.question, 'record', 'experiment', keep_pending=True)
        if not action.recordId or not _verify_record_id(wording, action.recordId):
            return ClarifyTask(pending.question, 'record', 'experiment', keep_pending=True)
        if _has_multiple_records(wording, action.recordId):
            return RetryFeedback({'recordId': 'Specify one single recordId.'}, unlock=frozenset({'recordId'}))
        merged = saved_plan.model_copy(deep=True)
        merged.action.recordId = action.recordId
        merged.continuation = 'clarification'
        merged.unresolvedRequirements = []
        _apply_presentation(merged, proposal, message, previous=saved_plan)
        bound = resolve_reference(merged.action.target, pending.page or page, previous)
        return ExecutePlan(merged, combined_question, bound_target=bound)

    # pending.missing == 'target'
    saved_record = saved_action.recordId
    target = action.target
    if target.type != 'experiment':
        return ClarifyTask(pending.question, 'target', 'experiment', keep_pending=True)

    # Determine if the user corrected the recordId in this turn.
    title_spans: list[tuple[int, int]] = []
    if target.mode == 'name' and target.value:
        title_spans = [(s, e) for s, e, pol in _name_spans(wording, target.value) if pol == 'positive']
    wording_no_title = _mask_spans(wording, title_spans)

    if extra := _unsupported_record_extras(wording_no_title):
        return RetryFeedback({'capacity': extra}, unlock=frozenset({'tool'}))

    record_changed = bool(action.recordId and saved_record and action.recordId != saved_record)
    final_record = saved_record
    if record_changed:
        if _record_clause_is_question(wording_no_title, action.recordId):
            return ClarifyTask(pending.question, 'target', 'experiment', keep_pending=True)
        if not _verify_record_id(wording_no_title, action.recordId):
            return RetryFeedback(
                {'recordId': 'Ground the replacement recordId verbatim in the current message, ignoring examples and wrong IDs.'},
                unlock=frozenset({'recordId'}),
            )
        if _has_multiple_records(wording_no_title, action.recordId):
            return RetryFeedback({'recordId': 'Specify one single replacement recordId.'},
                                 unlock=frozenset({'tool', 'recordId'}))
        final_record = action.recordId
    elif saved_record and _detect_unapplied_record_correction(wording_no_title, saved_record):
        return RetryFeedback(
            {'recordId': 'The user corrected the recordId in this turn. Update action.recordId to the new positive record ID.'},
            unlock=frozenset({'recordId'}),
        )

    # If model kept demonstrative target: either record-only correction or abstention.
    if target.mode == 'reference' and target.reference == 'demonstrative':
        if record_changed:
            updated = saved_plan.model_copy(deep=True)
            updated.action.recordId = final_record
            updated.unresolvedRequirements = []
            _apply_presentation(updated, proposal, message, previous=saved_plan)
            return ClarifyTask(combined_question, 'target', 'experiment', plan=updated)
        return ClarifyTask(pending.question, 'target', 'experiment', keep_pending=True)

    # Now verify the supplied experiment identity strictly.
    if is_unconfirmed_question(wording) or message_is_uncertain(wording):
        return ClarifyTask(pending.question, 'target', 'experiment', keep_pending=True)

    positives, other_types, has_uncertain = experiment_id_mentions(
        wording_no_title, allow_bare=True, exclude_record=final_record,
    )
    if has_uncertain or (other_types and not positives and not title_spans):
        return ClarifyTask(pending.question, 'target', 'experiment', keep_pending=True)

    resolved_target: Target | None = None
    bound_target: SessionObject | None = None

    if target.mode == 'id':
        pair = _experiment_pair(pending.question)
        ordinal_id = _pair_ordinal_choice(wording_no_title, pair) if pair else None
        if positives == {target.id}:
            resolved_target = target
            bound_target = {'type': 'experiment', 'id': target.id}
        elif ordinal_id == target.id and not positives and not other_types:
            resolved_target = target
            bound_target = {'type': 'experiment', 'id': target.id}
        elif len(positives) == 1 and not other_types:
            return RetryFeedback(
                {'target': f'Bind the unique positive experiment ID {next(iter(positives))} supplied in this turn.'},
                unlock=frozenset({'target'}),
            )
        else:
            return ClarifyTask(pending.question, 'target', 'experiment', keep_pending=True)
    elif target.mode == 'name':
        if target.match != 'exact':
            return RetryFeedback(
                {'target': 'record_measurements requires exact experiment name matching (match="exact").'},
                unlock=frozenset({'target'}),
            )
        if len(positives) == 1 and not other_types and not title_spans:
            return RetryFeedback(
                {'target': 'An explicit numeric experiment ID is present in this turn; use target.mode="id" instead of mode="name".'},
                unlock=frozenset({'target'}),
            )
        if not title_spans or positives or other_types:
            return ClarifyTask(pending.question, 'target', 'experiment', keep_pending=True)
        resolved_target = target
        bound_target = None
    else:
        # reference: 'page' or 'previous'
        scope = explicit_context_scope(wording_no_title) or short_context_scope(wording_no_title)
        if scope and target.reference != scope:
            return RetryFeedback(
                {'target': f'Bind target.reference to "{scope}" as requested.'},
                unlock=frozenset({'target'}),
            )
        if not scope and not _DEICTIC_EXPERIMENT.search(wording_no_title):
            return ClarifyTask(pending.question, 'target', 'experiment', keep_pending=True)
        bound_target = resolve_reference(target, page or pending.page, previous)
        if bound_target is None:
            return ClarifyTask(pending.question, 'target', 'experiment', keep_pending=True)
        resolved_target = target

    merged = saved_plan.model_copy(deep=True)
    merged.action.target = resolved_target
    merged.action.recordId = final_record
    merged.continuation = 'clarification'
    merged.unresolvedRequirements = []
    _apply_presentation(merged, proposal, message, previous=saved_plan)
    return ExecutePlan(merged, combined_question, bound_target=bound_target)


def looks_like_record_revision(proposal: V2Proposal, message: str, base: PlannedQuery) -> bool:
    """Decide whether a follow-up after an executed record lookup is revising it."""
    if not record_read(proposal):
        return False
    if proposal.continuation == 'revision':
        return True
    action = proposal.action
    assert isinstance(action, ObjectAction)
    if action.target.mode == 'reference' and action.target.reference == 'previous':
        return True
    if proposal.unresolvedRequirements:
        return False
    wording = strip_examples(message)
    plain = QUOTED_NAME.sub(' ', wording)
    if _REVISION_CUES.search(plain) or keeps_record_presentation(wording) or _KEEPS_SAME_EXPERIMENT.search(plain):
        return True
    # Supplies only a new recordId or display change while targeting the same explicit experiment without stating a new one.
    base_action = base.plan.action
    if isinstance(base_action, ObjectAction) and action.target == base_action.target:
        positives, _, _ = experiment_id_mentions(wording, allow_bare=False)
        if not positives:
            return True
    return False


def check_record_revision(proposal: V2Proposal, message: str, base: PlannedQuery,
                          page: SessionObject | None, previous: SessionObject | None, *,
                          last: PlannedQuery | None = None,
                          failed_request_message: str | None = None) -> GuardOutcome:
    """Validate a revision after an executed (or empty/failed) record_measurements lookup."""
    action = proposal.action
    assert isinstance(action, ObjectAction) and action.tool == 'record_measurements'
    assert isinstance(base.plan.action, ObjectAction) and base.plan.action.tool == 'record_measurements'

    wording = strip_examples(message)
    semantic = QUOTED_NAME.sub(' ', wording)

    if is_readonly_or_external(message):
        return DialogueReply(DialogueAction(tool='unsupported', reason='readonly'), message)
    if action.target.type != 'experiment':
        return RetryFeedback({'target': 'record_measurements requires an experiment target.'},
                             unlock=frozenset({'target'}))
    for field in ('chooseRelated', 'fields'):
        if getattr(action, field):
            return RetryFeedback({field: f'{field} is incompatible with record_measurements.'},
                                 unlock=frozenset({field}))

    basis = proposal.basis
    if failed_request_message is not None:
        selected_success = last is not None and identifies_successful_task(message, last.plan.action, proposal.action)
        if proposal.basis == 'last' and not selected_success:
            return RetryFeedback(
                {'basis': 'An unqualified revision refers to the failed task. Use basis="failed" or explicitly return to the last successful task.'},
                unlock=frozenset({'basis', 'target', 'recordId'}),
            )
        if selected_success:
            basis = 'last'
            base = last
        else:
            basis = 'failed'

    base_action = base.plan.action
    assert isinstance(base_action, ObjectAction)

    title_spans: list[tuple[int, int]] = []
    if action.target.mode == 'name' and action.target.value:
        title_spans = [(s, e) for s, e, pol in _name_spans(wording, action.target.value) if pol == 'positive']
    wording_no_title = _mask_spans(wording, title_spans)

    if extra := _unsupported_record_extras(wording_no_title):
        return RetryFeedback({'capacity': extra}, unlock=frozenset({'tool'}))

    positives, other_types, has_uncertain = experiment_id_mentions(wording_no_title, allow_bare=False)
    scope = explicit_context_scope(wording_no_title)

    # Detect whether the user explicitly changed the owning experiment.
    base_exp_id = base_action.target.id if base_action.target.mode == 'id' else None
    base_exp_name = base_action.target.value if base_action.target.mode == 'name' else None

    target = action.target
    experiment_changed = False
    new_target: Target = base_action.target.model_copy(deep=True)
    bound_target: SessionObject | None = None

    if target.mode == 'id' and target.id != base_exp_id:
        if has_uncertain or positives != {target.id}:
            return RetryFeedback(
                {'target': 'Bind the positive experiment ID stated in this revision, or keep the previous experiment.'},
                unlock=frozenset({'target'}),
            )
        experiment_changed = True
        new_target = target
        bound_target = {'type': 'experiment', 'id': target.id}
    elif target.mode == 'name' and target.value != base_exp_name:
        if target.match != 'exact':
            return RetryFeedback(
                {'target': 'record_measurements requires exact experiment name matching (match="exact").'},
                unlock=frozenset({'target'}),
            )
        if positives and not has_uncertain:
            return RetryFeedback(
                {'target': 'An explicit numeric experiment ID is present in this turn; use target.mode="id" instead of mode="name".'},
                unlock=frozenset({'target'}),
            )
        if not title_spans or has_uncertain:
            return RetryFeedback(
                {'target': 'Use the complete literal experiment title stated in this turn with match="exact".'},
                unlock=frozenset({'target'}),
            )
        experiment_changed = True
        new_target = target
        bound_target = None
    elif scope == 'page' and page and page['type'] == 'experiment' and page['id'] != base_exp_id:
        experiment_changed = True
        new_target = Target(mode='reference', type='experiment', reference='page')
        bound_target = page
    else:
        # Check if user explicitly named a different positive experiment ID that the model missed.
        if len(positives) == 1 and next(iter(positives)) != base_exp_id and not has_uncertain:
            return RetryFeedback(
                {'target': f'The user switched to experiment {next(iter(positives))}. Update action.target.'},
                unlock=frozenset({'target'}),
            )
        if other_types and not positives:
            return RetryFeedback(
                {'target': 'record_measurements requires an experiment target, not another entity type.'},
                unlock=frozenset({'target', 'tool'}),
            )
        # Genuine bare-pronoun ambiguity when page and previous are different experiments.
        if (page and previous and page['type'] == 'experiment' and previous['type'] == 'experiment'
                and page['id'] != previous['id'] and scope is None and not positives
                and _BARE_EXPERIMENT_PRONOUN.search(semantic)
                and not _KEEPS_SAME_EXPERIMENT.search(semantic)
                and not _RECORD_CORRECTION_SIGNAL.search(semantic)):
            ambig_plan = base.plan.model_copy(deep=True)
            ambig_plan.action.target = Target(mode='reference', type='experiment', reference='demonstrative')
            if action.recordId and _verify_record_id(wording_no_title, action.recordId):
                ambig_plan.action.recordId = action.recordId
            ambig_plan.unresolvedRequirements = []
            _apply_presentation(ambig_plan, proposal, message, previous=base.plan)
            return ClarifyTask(message, 'target', 'experiment', plan=ambig_plan, previous=previous)
        # Kept same experiment: bind explicitly so Planning.py never raises false page-vs-previous ambiguity.
        bound_target = resolve_reference(new_target, page, previous)
        if bound_target is None and new_target.mode == 'id':
            bound_target = {'type': 'experiment', 'id': new_target.id}

    if experiment_changed:
        # Switching experiment ALWAYS requires a recordId stated in the current turn.
        # Even if the model echoed the old recordId, clear it unless literally positive in this turn.
        has_new_record = bool(action.recordId and _verify_record_id(wording_no_title, action.recordId))
        if not has_new_record:
            retained = base.plan.model_copy(deep=True)
            retained.action.target = new_target
            retained.action.recordId = None
            retained.continuation = 'new'
            retained.basis = None
            retained.unresolvedRequirements = []
            _apply_presentation(retained, proposal, message, previous=base.plan)
            return ClarifyTask(message, 'record', 'experiment', plan=retained)
        if _has_multiple_records(wording_no_title, action.recordId):
            return RetryFeedback({'recordId': 'Specify one single recordId for the new experiment.'},
                                 unlock=frozenset({'recordId'}))
        merged = base.plan.model_copy(deep=True)
        merged.action.target = new_target
        merged.action.recordId = action.recordId
        merged.continuation = 'revision'
        merged.basis = basis
        merged.unresolvedRequirements = []
        _apply_presentation(merged, proposal, message, previous=base.plan)
        return ExecutePlan(merged, base.question + '\n' + message, bound_target=bound_target)

    # Same experiment revision (e.g. changing recordId after empty/success result, or editing display columns).
    if action.recordId and action.recordId != base_action.recordId:
        if is_unconfirmed_question(wording_no_title) or message_is_uncertain(wording_no_title):
            return RetryFeedback(
                {'recordId': 'Do not execute an uncertain or questioning record replacement.'},
                unlock=frozenset({'tool', 'recordId'}),
            )
        if not _verify_record_id(wording_no_title, action.recordId):
            return RetryFeedback(
                {'recordId': 'Ground the replacement recordId verbatim in the current turn, ignoring examples and wrong IDs.'},
                unlock=frozenset({'recordId'}),
            )
        if _has_multiple_records(wording_no_title, action.recordId):
            return RetryFeedback({'recordId': 'Specify one single replacement recordId.'},
                                 unlock=frozenset({'recordId'}))
        final_record = action.recordId
    else:
        if base_action.recordId and _detect_unapplied_record_correction(wording_no_title, base_action.recordId):
            return RetryFeedback(
                {'recordId': 'The user corrected the recordId in this turn. Update action.recordId to the new positive record ID.'},
                unlock=frozenset({'recordId'}),
            )
        final_record = base_action.recordId

    merged = base.plan.model_copy(deep=True)
    merged.action.target = new_target
    merged.action.recordId = final_record
    merged.continuation = 'revision'
    merged.basis = basis
    merged.unresolvedRequirements = []
    _apply_presentation(merged, proposal, message, previous=base.plan)
    return ExecutePlan(merged, base.question + '\n' + message, bound_target=bound_target)
