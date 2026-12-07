"""Validate typed identifier mentions; this module does not route free questions."""
import re
from typing import Literal
from assistant.application.query.QueryPlan import Target, TargetKind
from assistant.contracts.Contracts import ObjectRef, EntityKind
from assistant.i18n.Catalog import text


class QueryError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(text('zh', code))


METHOD_ENTITY = r'(?:实验)?方法|\bmethods?\b'

CONTEXT_ENTITY = r'(?:遗传|生物)背景|\bcontext\b'

ENTITY = rf'校准|\bcalibration\b|{METHOD_ENTITY}|{CONTEXT_ENTITY}|元件|实验(?:数据集)?|\bpart\b|\bexperiment\b'

QUOTED_NAME = re.compile(
    r'「([^」]+)」|『([^』]+)』|“([^”]+)”|"([^"\r\n]+)"|‘([^’\r\n]+)’|《([^》\r\n]+)》|'
    r"(?<![A-Za-z0-9])'([^'\r\n]+)'(?![A-Za-z0-9])|" + r'\x60([^\x60\r\n]+)\x60',
)
_FORMAT_EXAMPLE = re.compile(r'(?:格式|表格)示例|\b(?:format(?:ting)?|table)\s+examples?\b', re.I)
_EXAMPLE_END = re.compile(r'[。？！；?!;\r\n]|\.(?=\s|$)|[,，]\s*(?=实际|真正|actually\b)', re.I)
_INLINE_PAREN_EXAMPLE = re.compile(
    r'[（(]\s*(?:例如|比如|举例(?:说明)?|示例\s*[:：]|\be\.g\.|\bfor\s+example\b)[^）)\n]*[）)]',
    re.I,
)
_INLINE_CLAUSE_EXAMPLE = re.compile(
    r'(?:^|[，,。；;：:\s])(?:例如|比如|举例(?:说明)?|示例\s*[:：]|\be\.g\.|\bfor\s+example\b)'
    r'\s*[:：，,]?\s*(?:(?!(?:实际|真正|不过|但是|\b(?:actually|but)\b))[^，,。；;！？!?\n])*',
    re.I,
)
_TITLE_CLAUSE_END = re.compile(r'[,，;；。!?！？\n]|\.(?=\s|$)')
_TITLE_UNCERTAIN = re.compile(
    r"不(?:确定|知道|清楚)|可能|也许|要么|或者|"
    r"\b(?:maybe|perhaps|either|unsure|uncertain|not sure|(?:don['’]t|do not) know|or)\b", re.I,
)
_TITLE_EXCLUDED = re.compile(
    r"不是|不对|排除|(?:先)?(?:别|不要|不用|暂缓|暂停)查|"
    r"\b(?:not|never|exclude\w*|(?:don|doesn|didn|isn|aren|won)['’]t)\b", re.I,
)
_TITLE_OTHER_SLOT = re.compile(r'样本|元件|温度|浓度|\b(?:sample|part|temperature|concentration)\b', re.I)
_TITLE_RECORD_LABEL = re.compile(r'记录|\brecord\b', re.I)
_TITLE_CHANGE_TOPIC = re.compile(
    r'^\s*(?:算了|换(?:个|一个)问题|换个话题|先不查(?:这|那)|(?:请)?改查|'
    r'(?:never mind|forget that|new question|different question)\b)', re.I,
)
_TITLE_QUESTION = re.compile(
    r'(?:^|[,，。;；!?！？]\s*|\.\s+)(?:请(?:帮我)?(?:查|找|列)|(?:列出|查询|查一下)|'
    r'(?:what|which|how|where|who)\b)|\b(?:show|find|list|look up)\s+|'
    r'(?:是什么|有哪些|怎么做|用在哪些)', re.I,
)

_NUMBER_LABEL_SUFFIX = r'\s*(?:为|是|\bis\b|[:=])?\s*'
_CHINESE_DEMONSTRATIVE = r'(?:这(?:个|项)|那(?:个|项)|该)'

_ZH_DIGITS = dict(zip('零〇一二两三四五六七八九', (0, 0, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9), strict=True))
_ZH_SMALL_UNITS = {'十': 10, '百': 100, '千': 1000}
_ZH_GROUP_UNITS = {'万': 10000, '亿': 100000000, '兆': 1000000000000}
_ZH_NUMBER_CHARS = ''.join((*_ZH_DIGITS, *_ZH_SMALL_UNITS, *_ZH_GROUP_UNITS))
_ID_TOKEN = rf'(?:[0-9]+|[{_ZH_NUMBER_CHARS}]+)'
ID_END = rf'(?![0-9A-Za-z_|×+\-/{_ZH_NUMBER_CHARS}]|\.[0-9])'
_NUMBER_JOIN = r'(?:到|至|或者?|点|點|、|[.~～–—−-]|\bor\b|\band\b)'
_QUANTITY_PREFIX = re.compile(rf'(?:[负負+−－-]|[0-9{_ZH_NUMBER_CHARS}]\s*{_NUMBER_JOIN})\s*$', re.I)
_QUANTITY_SUFFIX = re.compile(rf'\s*{_NUMBER_JOIN}\s*{_ID_TOKEN}{ID_END}', re.I)

FORWARD_ID = re.compile(
    rf'(?P<kind>{ENTITY})\s*:?\s*(?:'
    rf'(?P<label>(?:的\s*|with\s+)?(?:编号|号|ID|\bnumber\b|\bno\.){_NUMBER_LABEL_SUFFIX})|(?P<hash>#)\s*)?'
    rf'(?P<id>{_ID_TOKEN}){ID_END}', re.I,
)

REVERSE_ID = re.compile(
    rf'(?:编号|\bID\b|\bno\.){_NUMBER_LABEL_SUFFIX}#?\s*(?P<id>{_ID_TOKEN}){ID_END}'
    rf'\s*(?:号?的|号(?:\s*{_CHINESE_DEMONSTRATIVE})?|{_CHINESE_DEMONSTRATIVE}|of\s+|for\s+)?'
    rf'\s*(?P<kind>{ENTITY})', re.I,
)

NUMBERED_ENTITY = re.compile(
    rf'(?<![0-9A-Za-z_.+\-/{_ZH_NUMBER_CHARS}])(?P<id>{_ID_TOKEN})\s*号\s*(?:的\s*)?(?P<kind>{ENTITY})', re.I,
)
_SENTENCE_END = re.compile(r'[。；;！？!?\n]|\.(?=\s|$)')
_SPAN_MATCH = re.compile(r'[\s\S]+')
_PAREN_LABELLED_ID = re.compile(
    rf'[（(]\s*(?P<label>(?:(?:编号|号|ID|\bnumber\b|\bno\.){_NUMBER_LABEL_SUFFIX})|#\s*)'
    rf'(?P<id>{_ID_TOKEN}){ID_END}\s*[）)]', re.I,
)
_APPOSITIVE_LABELLED_ID = re.compile(
    rf'(?:[，,]\s*|\s+[-–—]\s+)(?P<label>(?:(?:编号|ID|\bnumber\b|\bno\.){_NUMBER_LABEL_SUFFIX})|#\s*)'
    rf'(?P<id>{_ID_TOKEN}){ID_END}', re.I,
)
_ANCHOR_OWNER = re.compile(
    rf'(?P<kind>{ENTITY})|(?P<non_entity>样本|记录|\bsample\b|\brecord\b)', re.I,
)
_FOLLOWING_ENTITY_OWNER = re.compile(
    rf'\s*(?:(?:号?的|号(?:\s*{_CHINESE_DEMONSTRATIVE})?|{_CHINESE_DEMONSTRATIVE})\s*|of\s+|for\s+)?(?:{ENTITY})',
    re.I,
)
_QUALIFIED_GAP_FORBIDDEN = re.compile(
    r'[，,。；;！？!?\n]|(?:关联|相关|测量|登记|忽略|不要|不用|不是|并非|排除|改查|换查|页面|表头|列名|字段|条件|'
    r'宿主|质粒|菌株|载体|文献|论文|用的|对应的|或(?:者)?|和|与|及|以及|把|将|并)|'
    r'\b(?:associated|related|measured|registered|ignore|exclude|skip|drop|instead|from|where|which|that|page|'
    r'not|never|or|and|with|using|for|of|by|as|host|strain|plasmid|vector|paper|literature|citation|column|header|field|condition)\b',
    re.I,
)
_PAGE_OWNER_GAP = re.compile(
    r'^(?:(?:(?:currently|now)\s+)?(?:open|opened|shown|displayed|viewed)\s+)?on\s+(?:this|the\s+current)\s+page$|'
    r'^(?:在)?当前页(?:面)?(?:中|上|里)?(?:(?:正在)?(?:打开|显示|查看|浏览))?的?$',
    re.I,
)
_ENTITY_NAME_GAP = re.compile(
    r'^(?:(?:(?:的\s*)?(?:名称|名字)(?:\s*(?:为|是|叫))?|(?:的\s*)?(?:为|是|叫))\s*'
    r'|(?:named|called|titled|with\s+name|name|title)\s+)?'
    r'(?:(?:[^\s，,。；;！？!?（）()=<>!≠]|\([^\n()]{1,24}\)){1,48})?$',
    re.I,
)
_CONTRAST_RESET = re.compile(
    r'(?:但是?|不过|而是|改为|改查|只查|\b(?:but|however)\b|\binstead\b(?!\s+of\b)|\brather\b(?!\s+than\b))',
    re.I,
)
_EXCLUDED_REF_PREFIX = re.compile(
    r"(?:忽略|不要|不用|不必|无需|别|不按|不是|排除|跳过|"
    r"\b(?:instead\s+of|rather\s+than|ignore|ignoring|skip|skipping|exclude|excluding|not|never|(?:do|does|did)\s+not|(?:don|doesn|didn)['’]t)\b)",
    re.I,
)
_ENGLISH_PAGE_REF = re.compile(
    rf'(?:{ENTITY})\s+(?:(?:(?:currently|now)\s+)?(?:open|opened|shown|displayed|viewed)\s+)?on\s+(?:this|the\s+current)\s+page\b|'
    r'^\s*(?:please\s+)?(?:use|check|read|look\s+up)\s+(?:the\s+)?current\s+page\b',
    re.I,
)

_RECORD_NOUN = r'(?:测量)?记录|\b(?:measurement\s+)?(?:record|row)\b'
_RECORD_PARENT_LINK = (
    r"(?:的|(?:里(?:面)?|中|内)的?|['’]s|"
    r'\b(?:check|inspect|read|show|look\s+up)\s+(?:the\s+)?)'
)
_RECORD_AFTER_EXPERIMENT = rf'{_RECORD_PARENT_LINK}\s*(?:{_RECORD_NOUN})'
MEASUREMENT_LOCATION = r'\b(?:in|within)\s+(?:(?:a|an|the|its)\s+)?measurement(?:\s+records?)?\b'
ENGLISH_ID_TAIL = re.compile(
    r'\s*(?:[?!.,:;，。？！：；、）)*`]|$|'
    r'(?:please|overview|information|details?|measurements?|values?|readings?|used|associated|related|'
    r'experiments?|steps?|note|author|date|references|operations|sequence|features|where|which|in\s+which|with|without|'
    r'global|overall|conditions?|and|or|was|is|typically|even\s+(?:though|if)|although|though|while|despite|because)\b|'
    r'as\s+(?:a|the)\s+(?:citation|source|reference)\b(?!\s+(?:example|format|placeholder)\b)|'
    rf'{_RECORD_AFTER_EXPERIMENT}|(?:只|仅)?(?:直接(?:测量|关联|涉及)|经(?:遗传|生物)?背景关联)|'
    r'主要|具体|通常|能否|怎么|属于|(?:实际\s*)?登记|(?:actually\s+)?registered\b|'
    r'[里中的号在哪有用使参与是测整全条信相和及或序标备属引作日结宿原])', re.I,
)
_ASSOCIATION_KIND = r'(?:direct|(?:(?:genetic|biological)[-\s]+)?context(?:ual)?)'
_ID_TOPIC_PREFIX = re.compile(r'(?:^|[,.!?;:\n])\s*for\s+(?:the\s+)?$', re.I)
_ID_TOPIC_TAIL = re.compile(r'\s+(?:I|we)\b', re.I)
_PART_ASSOCIATION_ID_TAIL = re.compile(
    r'\s*涉及\s*(?=(?:的|了)?\s*(?:哪|多少|什么|实验))|'
    rf'\s+(?:with\s+(?:both\s+)?{_ASSOCIATION_KIND}(?:\s+and\s+{_ASSOCIATION_KIND})?'
    r'[-\s]+(?:associations?|relationships?)|(?:via|through)\s+(?:(?:the|its)\s+)?'
    rf'(?:(?:genetic|biological)\s+)?(?:contexts?|backgrounds?)|{MEASUREMENT_LOCATION}|'
    r'to\s+(?:select|identify|find|filter|locate)\s+(?:the\s+)?experiments?)\b', re.I,
)
_NUMBER_VALUE_TAIL = re.compile(
    r'\s*(?:[0-9%°]|(?:[munμµ]?[lgm]|s|h|min|mmol|rpm|'
    r'milli(?:meters?|liters?|grams?)|seconds?|minutes?|hours?|days?|years?|copies|samples?|replicates?)\b|'
    r'毫[升克米]|秒|分钟|小时|天|年|个样本)', re.I,
)
_TITLE_WORDS_TAIL = re.compile(r'[ \t]+[A-Z][a-z]+\b')

ID_WIDTH = str.maketrans('０１２３４５６７８９＃：＝', '0123456789#:=')

OVERALL = re.compile(r'整体|全局|\b(?:overall|global)\b', re.I)

NON_ENTITY_NUMBER = re.compile(r'(?:样本|记录|测量|\bsample\b|\brecord\b)\s*(?:的\s*)?$', re.I)

_RECORD_LABEL = re.compile(
    rf'(?:{_RECORD_NOUN})\s*(?:(?:编号|号|(?:ID|number)\b|no\.)\s*(?:为|是|(?:is|should\s+be)\b)?\s*)?'
    r'(?:[:：=#＃＝]\s*)?',
    re.I,
)
_NON_RECORD_LABEL = re.compile(
    rf'(?:{ENTITY}|样本|\bsample\b)\s*'
    rf'(?:(?:编号|号|\b(?:ID|number)\b|\bno\.){_NUMBER_LABEL_SUFFIX})?\s*[:=：]?\s*$', re.I,
)
_RECORD_END = re.compile(r'(?=$|\s|[\u3400-\u9fff，、。？！；：）】)]|[,.?!;:](?=\s|$))')
_RECORD_TOKEN = re.compile(r'[A-Za-z0-9]+(?:[_.|-][A-Za-z0-9_-]+)*')
_OPAQUE_RECORD_ID = r'[A-Za-z0-9]+(?:[_|.-][A-Za-z0-9_-]+)+'
_RECORD_ALTERNATIVE = re.compile(r'\s*(?:[,，]\s*)?(?:或(?:者)?|\bor\b)', re.I)
_RECORD_CONJUNCTION = re.compile(r'\s*(?:[、，,]\s*)?(?:以及|还有|和|与|及|\b(?:and|plus)\b)\s*|\s*[、，,]\s*', re.I)
_PARENT_BEFORE_RECORD = re.compile(rf'\s*(?:{_RECORD_PARENT_LINK}|[,，:：])?\s*', re.I)
_PARENT_AFTER_RECORD = re.compile(r'\s+(?:of|from|in|within)\s+(?:the\s+)?', re.I)
_TYPED_REFERENCES = (
    ('previous', re.compile(
        rf'(?:刚才|上一轮|上次)(?:查(?:询)?(?:过)?)?(?:问(?:过)?)?(?:的)?(?:[这那][个项])?\s*(?P<kind>{ENTITY})|'
        rf'\b(?:the\s+)?(?:previous|previously\s+queried|prior|earlier)\s+(?P<english>{ENTITY})', re.I)),
    ('page', re.compile(
        rf'(?:当前(?:页(?:面)?)?|本页)(?:中|上|里)?(?:(?:正在)?(?:打开|显示|查看|浏览))?(?:的)?(?:[这那][个项])?\s*(?P<kind>{ENTITY})|'
        rf'\b(?:the\s+)?current\s+(?P<english>{ENTITY})', re.I)),
    ('demonstrative', re.compile(
        rf'(?:这(?:个|项)|那(?:个|项)|该)\s*(?P<kind>{ENTITY})|'
        rf'\b(?:this|that)\s+(?P<english>{ENTITY})', re.I)),
)


def without_format_examples(message: str) -> str:
    if not _FORMAT_EXAMPLE.search(message):
        return message
    unquoted = QUOTED_NAME.sub(lambda quote: ' ' * len(quote[0]), message)
    editable = list(message)
    for marker in _FORMAT_EXAMPLE.finditer(unquoted):
        remaining = message[marker.end():].lstrip(' \t')
        if not (remaining.startswith((':', '：', '里', '中')) or QUOTED_NAME.match(remaining)):
            continue
        boundary = _EXAMPLE_END.search(unquoted, marker.end())
        end = boundary.start() if boundary else len(message)
        # Keep evidence offsets aligned with the original question.
        editable[marker.start():end] = ' ' * (end - marker.start())
    return ''.join(editable)


def strip_inline_examples(message: str) -> str:
    """Mask format examples and inline example clauses while preserving offsets."""
    base = without_format_examples(message)
    base = _INLINE_PAREN_EXAMPLE.sub(lambda match: ' ' * len(match[0]), base)
    return _INLINE_CLAUSE_EXAMPLE.sub(lambda match: ' ' * len(match[0]), base)


def literal_experiment_title(message: str) -> str | None:
    """Recognize a standalone title supplied right after an experiment prompt."""
    wording = without_format_examples(message)
    plain = QUOTED_NAME.sub(' ', wording)
    name = wording.strip().rstrip('。.!！').rstrip()
    if (wording != message or not 0 < len(name) <= 200 or _TITLE_RECORD_LABEL.search(plain)
            or _TITLE_CLAUSE_END.search(name) or _TITLE_UNCERTAIN.search(plain) or _TITLE_EXCLUDED.search(plain)
            or _TITLE_OTHER_SLOT.search(plain) or name.translate(ID_WIDTH).isdecimal() or numbered_mentions(message)
            or _TITLE_CHANGE_TOPIC.match(plain) or _TITLE_QUESTION.search(plain)):
        return None
    return name


def has_named_target(question: str) -> bool:
    """Recognize explicit typed names without treating quoted examples as targets."""
    question = without_format_examples(question)
    masked = QUOTED_NAME.sub(lambda match: ' ' * len(match[0]), question)
    for quoted in QUOTED_NAME.finditer(question):
        if re.search(rf'(?:{ENTITY})\s*$', masked[:quoted.start()], re.I):
            return True
    if postposed_target_names(question):
        return True
    labels = {'id','ids','no','name','names'}
    for match in re.finditer(rf'(?:{ENTITY})\s+([A-Za-z][A-Za-z0-9_+./-]*)|(?:元件|实验|方法|背景)([A-Za-z][A-Za-z0-9_+./-]*)', masked, re.I):
        candidate = match[1] or match[2]
        # Plain prose after an entity type is not sufficient name evidence.
        # Quoted names above remain available for ordinary words and Chinese names.
        if candidate.casefold() not in labels and re.search(r'[0-9_+/-]|[A-Z].*[A-Z]', candidate):
            return True
    return False

def entity_kind(text: str) -> EntityKind:
    if text.casefold() in ('校准', 'calibration'):
        return 'calibration'
    if re.fullmatch(CONTEXT_ENTITY, text, re.I):
        return 'context'
    if re.fullmatch(METHOD_ENTITY, text, re.I):
        return 'method'
    return 'part' if text.casefold() in ('元件', 'part') else 'experiment'


def _identifier_digits(token: str, *, labelled: bool) -> str | None:
    if token.isascii():
        return token.lstrip('0')
    if all(character in _ZH_DIGITS for character in token):
        if len(token) > 1 and not labelled:
            # "七八号" can name alternatives. A labelled ID can be read digit by digit.
            return None
        return ''.join(str(_ZH_DIGITS[character]) for character in token).lstrip('0')

    total = section = 0
    digit = None
    previous_unit = previous_group = float('inf')
    zero_gap = False
    for character in token:
        if character in _ZH_DIGITS:
            if digit not in (None, 0):
                return None
            digit = _ZH_DIGITS[character]
            zero_gap = zero_gap or digit == 0
        elif character in _ZH_SMALL_UNITS:
            unit = _ZH_SMALL_UNITS[character]
            if unit >= previous_unit or digit == 0 or (digit is None and (unit != 10 or section)):
                return None
            section += (1 if digit is None else digit) * unit
            digit = None
            previous_unit = unit
            zero_gap = False
        else:
            unit = _ZH_GROUP_UNITS[character]
            group = section + (digit or 0)
            if not group or unit >= previous_group or (digit and section and previous_unit > 10 and not zero_gap):
                return None
            total += group * unit
            section = 0
            digit = None
            previous_unit, previous_group = float('inf'), unit
            zero_gap = False
    last_place = previous_unit if section else previous_group
    if digit and last_place > 10 and not zero_gap:
        # A shortened expression such as 一百二 does not uniquely name an integer.
        return None
    return str(total + section + (digit or 0)).lstrip('0')


def _request_operand(text: str, match: re.Match[str], prefix: str, *, has_target_quote: bool) -> bool:
    end = _TARGET_CLAUSE_END.search(text, match.end())
    boundary = end.start() if end else len(text)
    clause = text[match.start() - len(prefix):boundary]
    if (end and end[0] in ('?', '？')) or _REQUEST_CLAUSE.match(clause):
        return True
    if not has_target_quote:
        return False
    return bool(_TAKE_OPERAND.fullmatch(prefix) or (_REQUEST_TOPIC.fullmatch(prefix)
                and (_REQUEST_CLAUSE.match(text[match.end():boundary])
                     or _COLLECTION_REQUEST.match(text[match.end():boundary]))))


def display_operand(prefix: str, tail: str) -> bool:
    """Check whether the operand between these fragments is a display label."""
    if _DISPLAY_ID_PREFIX.search(prefix):
        return True
    clause_tail = _TARGET_CLAUSE_END.split(tail, maxsplit=1)[0]
    display = _DISPLAY_ID_TAIL.search(clause_tail)
    if display is None:
        return False
    between = clause_tail[:display.start()].strip()
    return not between or bool(_DISPLAY_VALUE_PREFIX.search(prefix) and not _NEW_DISPLAY_ACTION.search(between))


def _cited_spans(text: str, evidence: tuple[str, ...]) -> list[tuple[int, int]]:
    return [span.span() for quote in evidence if quote for span in re.finditer(re.escape(quote), text)]


def _qualified_labelled_mentions(text: str, claimed_spans: list[tuple[int, int]]) -> list[tuple[ObjectRef, re.Match[str]]]:
    """Attach parenthetical or appositive labelled IDs to their rightmost owning entity noun."""
    results: list[tuple[ObjectRef, re.Match[str]]] = []
    used_spans = list(claimed_spans)

    def _overlaps(start: int, end: int) -> bool:
        return any(s < end and start < e for s, e in used_spans)

    for is_appositive, anchor_pattern in ((False, _PAREN_LABELLED_ID), (True, _APPOSITIVE_LABELLED_ID)):
        clause_break = _SENTENCE_END if is_appositive else _TARGET_CLAUSE_END
        for anchor in anchor_pattern.finditer(text):
            id_start, id_end = anchor.span('id')
            if _overlaps(id_start, id_end):
                continue
            if (_QUANTITY_PREFIX.search(text[:id_start])
                    or _QUANTITY_SUFFIX.match(text, id_end)):
                continue
            if is_appositive and _FOLLOWING_ENTITY_OWNER.match(text, anchor.end()):
                continue
            clause_start = 0
            for sep in clause_break.finditer(text, 0, anchor.start()):
                clause_start = sep.end()
            owners = list(_ANCHOR_OWNER.finditer(text, clause_start, anchor.start()))
            if not owners:
                continue
            owner = owners[-1]
            if owner['non_entity'] is not None or _overlaps(owner.start(), owner.end()):
                continue
            gap = text[owner.end():anchor.start()]
            if len(gap) > 64:
                continue
            stripped = gap.strip()
            if is_appositive:
                if not _ENTITY_NAME_GAP.fullmatch(stripped) or _QUALIFIED_GAP_FORBIDDEN.search(stripped) or _DISPLAY_TARGET.search(stripped):
                    continue
            else:
                if not _PAGE_OWNER_GAP.fullmatch(stripped):
                    if not _ENTITY_NAME_GAP.fullmatch(stripped) or _QUALIFIED_GAP_FORBIDDEN.search(stripped) or _DISPLAY_TARGET.search(stripped):
                        continue
            prefix = _TARGET_CLAUSE_END.split(text[:owner.start()])[-1]
            tail = text[anchor.end():]
            if display_operand(prefix, tail) or _NAME_OPERAND.search(prefix):
                continue
            identity = _identifier_digits(anchor['id'], labelled=True)
            if identity is None:
                continue
            if not identity or len(identity) > 20:
                raise QueryError('number_invalid')
            span_match = _SPAN_MATCH.match(text, owner.start(), anchor.end())
            assert span_match is not None
            kind = entity_kind(owner['kind'])
            used_spans.append((owner.start(), anchor.end()))
            results.append((ObjectRef(type=kind, id=identity), span_match))
    return results


def numbered_mentions(question: str, *, target_evidence: tuple[str, ...] = (),
                      reference_kind: TargetKind | None = None,
                      literal_operands: bool = False,
                      request_kind: TargetKind | None = None) -> list[tuple[ObjectRef, re.Match[str]]]:
    question = without_format_examples(question)
    text = QUOTED_NAME.sub(lambda match: ' ' * len(match[0]), question).translate(ID_WIDTH)
    cited_spans = _cited_spans(question, target_evidence)
    cited_kinds: set[EntityKind] = set()
    mentions: list[tuple[ObjectRef, re.Match[str]]] = []
    without_known_tail: list[tuple[ObjectRef, re.Match[str]]] = []
    claimed_spans: list[tuple[int, int]] = []
    for pattern in (REVERSE_ID, NUMBERED_ENTITY, FORWARD_ID):
        for match in pattern.finditer(text):
            if pattern is not FORWARD_ID and NON_ENTITY_NUMBER.search(text[:match.start()]):
                continue
            prefix = _TARGET_CLAUSE_END.split(text[:match.start()])[-1]
            if (_QUANTITY_PREFIX.search(text[:match.start('id')])
                    or _QUANTITY_SUFFIX.match(text, match.end('id'))):
                continue
            kind = entity_kind(match['kind'])
            tail = text[match.end():]
            if display_operand(prefix, tail) or _NAME_OPERAND.search(prefix):
                continue
            known_mention = pattern is not FORWARD_ID or (
                match['label'] or match['hash'] or ENGLISH_ID_TAIL.match(tail)
                or (kind == 'part' and _PART_ASSOCIATION_ID_TAIL.match(tail))
                or (_ID_TOPIC_TAIL.match(tail) and _ID_TOPIC_PREFIX.search(text, 0, match.start()))
            )
            if literal_operands and not known_mention:
                # In a typed proposal the noun and complete number anchor the operand.
                # Quantities, title fragments and display examples still cannot bind it.
                known_mention = not (_NUMBER_VALUE_TAIL.match(tail) or _TITLE_WORDS_TAIL.match(tail)
                                     or NON_ENTITY_NUMBER.search(prefix))
            selected_operand = known_mention
            if not known_mention:
                if (not (cited_spans or kind == reference_kind or kind == request_kind)
                        or _NUMBER_VALUE_TAIL.match(tail)
                        or _TITLE_WORDS_TAIL.match(tail) or NON_ENTITY_NUMBER.search(prefix)):
                    continue
                has_quote_or_request = bool(cited_spans) or kind == request_kind
                selected_operand = _request_operand(text, match, prefix, has_target_quote=has_quote_or_request)
                if not selected_operand and not (has_quote_or_request and _ALTERNATIVE_OPERAND.search(prefix)):
                    continue
            labelled = pattern is REVERSE_ID or (pattern is FORWARD_ID and bool(match['label'] or match['hash']))
            identity = _identifier_digits(match['id'], labelled=labelled)
            if identity is None:
                continue
            if not identity or len(identity) > 20:
                if known_mention:
                    raise QueryError('number_invalid')
                continue
            if selected_operand and (kind == request_kind or any(start <= match.start() and match.end() <= end for start, end in cited_spans)):
                cited_kinds.add(kind)
            claimed_spans.append(match.span())
            target_mentions = mentions if known_mention else without_known_tail
            target_mentions.append((ObjectRef(type=kind, id=identity), match))
    # A quote can establish a typed operand without classifying its next verb.
    # Keep unquoted alternatives of that type visible to conflict detection.
    mentions.extend((ref, span) for ref, span in without_known_tail
                    if ref.type in cited_kinds or ref.type == reference_kind or ref.type == request_kind)
    mentions.extend(_qualified_labelled_mentions(text, claimed_spans))
    return mentions


_QUERY_VERB = r'(?:查(?:看|询)?|看|(?:look\s+(?:up|at)|check|query|read|show|find|use|take)\s+(?:the\s+)?)'
_EXCLUDE_OBJECT = re.compile(
    r'(?:(?:不要|别|不用|无需|\bdo\s+not\s+|\bdon[’\x27]t\s+)\s*' + _QUERY_VERB
    + r'|(?:而)?不是|\b(?:not|skip|exclude))\s*$', re.I,
)
_REJECT_OBJECT = re.compile(r"\s*(?:is\s+not|isn['’]t)\s+(?:the\s+)?(?:right|correct)\s+(?:one|experiment|part)\b", re.I)
_SELECT_OBJECT = re.compile(r'\s*(?:请|please\s+)?(?:改(?:为)?|只|instead\s+)?' + _QUERY_VERB + r'\s*$', re.I)
_TARGET_CLAUSE_END = re.compile(r'[，,。；;！？!?\n]|\.(?=\s|$)')
_REQUEST_CLAUSE = re.compile(
    r'^\s*(?:(?:请|帮我|给(?:我|出)?|列出?|查|找|核实|确认|告诉我)|'
    r'(?:(?:please|now|(?:can|could|would)\s+you)\s+)*(?:which|what|how|where|list|give|show|read|'
    r'find|check|retrieve|report|verify|look\s+(?:up|at))\b)', re.I,
)
_REQUEST_TOPIC = re.compile(r'\s*(?:for|regarding|about)\s+(?:the\s+)?', re.I)
_TAKE_OPERAND = re.compile(r'\s*(?:(?:please|then|now|(?:can|could|would)\s+you)\s+)*take\s+(?:the\s+)?', re.I)
_COLLECTION_REQUEST = re.compile(
    r'\s*(?:make|build|create)\s+(?:me\s+)?(?:a|the)\s+(?:same\s+)?(?:list|index)\b', re.I,
)
_ALTERNATIVE_OPERAND = re.compile(r'\b(?:or|and|alternatively)\s*$', re.I)
_NAME_OPERAND = re.compile(r'(?:名称为|名为|叫做|\b(?:named|called|titled))\s*[:：]?\s*$', re.I)
_TARGET_NAME_PREFIX = re.compile(
    rf'(?P<kind>{ENTITY})\s*(?:(?:名称|名字|名为|叫|named|called|with\s+name)\s*[:：]?)?\s*$', re.I,
)
_COORDINATED_TARGET = re.compile(r'\s*(?:[、和及,，]|或(?:者)?|and|or)\s*', re.I)
_UNQUOTED_ALTERNATIVE = re.compile(r'\s*(?:[、和及]|或(?:者)?|\b(?:and|or)\b)\s*[^\s，,。；;！？!?]', re.I)
_DISPLAY_TARGET = re.compile(
    r'表头|列名|\b(?:header|caption|column\s+(?:name|label|heading|header|title)|table\s+(?:heading|title))\b', re.I,
)
_DISPLAY_ID_PREFIX = re.compile(
    rf'{_DISPLAY_TARGET.pattern}\s*(?:(?:为|是|写(?:成|作|为)?|叫|[:=])|'
    r'\b(?:(?:should|must)\s+be|is|reads?|called|named)\b)?\s*$', re.I,
)
_DISPLAY_ID_TAIL = re.compile(
    rf'(?:(?:作为?|用作)\s*|\b(?:as|for|in)\s+(?:(?:a|the)\s+)?)(?:{_DISPLAY_TARGET.pattern})', re.I,
)
_DISPLAY_VALUE_PREFIX = re.compile(r'(?:把|用|以|\b(?:use|put|write|set)\s+(?:the\s+)?)\s*$', re.I)
_NEW_DISPLAY_ACTION = re.compile(
    r'\b(?:and|then|but)\s+(?:also\s+)?(?:use|put|write|set|show)\b|(?:然后|并且|再)\s*(?:用|把|显示|写)', re.I,
)
_NON_LOOKUP_CLAUSE = re.compile(
    r'不(?:要|用|必|能)?查|别查|无需|忽略|表头\s*(?:写|叫|用)|列名\s*(?:写|叫|用)|'
    r"\b(?:do\s+not|don[’']t|skip|ignore|label\s+the\s+column)\b", re.I,
)
_POSTPOSED_KIND = re.compile(rf'\s*{_CHINESE_DEMONSTRATIVE}\s*(?P<kind>{ENTITY})', re.I)
_NAME_LOOKUP_INTRO = re.compile(
    r'(?:(?:(?:please|now)\s+)*(?:find|check|show|read|view|open|look\s+up)\s+)?'
    r'(?:(?:the|an?)\s+)?|(?:(?:请|帮我)\s*)?(?:(?:查(?:找|询|看)?|核对|核实)\s*)?', re.I,
)
_CATALOGUE_TITLE_INTRO = re.compile(
    rf'(?P<typed>{ENTITY})\s+(?:name|title)\s*(?:is\s*)?[:：]|'
    rf'(?:in|from)\s+(?:the\s+)?(?P<catalogue_type>{ENTITY})\s+(?:catalogue|catalog)\s+'
    r'(?:(?:I|we)\s+(?:have|found|copied)\s+)?(?:(?:a|the|this)\s+)?(?:(?:full|exact)\s+)?title'
    r'(?:\s+but\s+it\s+belongs\s+to\s+(?:two|several|multiple|[0-9]+)\s+entries|\s+is)?\s*[:：]',
    re.I,
)
_NAMED_RESULT_REQUEST = re.compile(
    r'(?:(?:please|now|then)\s+)*(?:list|show|give|return|provide|offer)\s+'
    r'(?:(?:me|the|its|these|those|both|all|matching)\s+)+'
    r'(?:entries|candidates|choices|options|matches|results|details|IDs?|names?|sources?|links?|records?)'
    r'(?:\s+(?:to\s+(?:choose|pick|select)\s+(?:between|from)|for\s+me\s+to\s+(?:choose|pick|select)))?', re.I,
)
_NAMED_RESULT_CHOICE = re.compile(
    r"(?:(?:I|we)\s+(?:will|can)|(?:I|we)['’]ll)\s+(?:choose|pick|select)\s+(?:the\s+)?one"
    r'(?:\s+whose\s+(?:(?:catalogue|catalog|method)\s+)?(?:ID|number)\s+matches?\s+'
    r'(?:my|our)\s+(?:notes|list|records?))?', re.I,
)


def _name_ends_at_period(question: str, kind: TargetKind, start: int, end: int) -> bool:
    # The complete introduction identifies one lookup target, including across line breaks.
    leading = question[:start].strip()
    declaration = _CATALOGUE_TITLE_INTRO.fullmatch(leading)
    if declaration:
        mentioned_kind = declaration['typed'] or declaration['catalogue_type']
    else:
        typed = _TARGET_NAME_PREFIX.search(leading)
        if typed is None or not _NAME_LOOKUP_INTRO.fullmatch(leading[:typed.start()]):
            return False
        mentioned_kind = typed['kind']
    if entity_kind(mentioned_kind) != kind:
        return False
    tail = question[end + 1:].strip()
    if not tail:
        return True
    clauses = [clause.strip() for clause in _TARGET_CLAUSE_END.split(tail) if clause.strip()]
    return (bool(clauses) and _NAMED_RESULT_REQUEST.fullmatch(clauses[0]) is not None
            and all(_NAMED_RESULT_CHOICE.fullmatch(clause) for clause in clauses[1:]))


def literal_entity_name(message: str, name: str, kind: TargetKind) -> bool:
    """Verify the complete original name at a quoted or unquoted boundary."""
    quoted = [match[0][1:-1] for match in QUOTED_NAME.finditer(message)]
    if name in quoted:
        return True
    if any(name in value for value in quoted):
        return False
    query_words = {'about', 'called', 'check', 'conditions', 'details', 'experiment', 'find', 'information',
                   'measurements', 'named', 'overview', 'part', 'show', 'use', 'used', 'values', 'method', 'please'}
    for match in re.finditer(re.escape(name), message):
        tail = message[match.end():]
        if (match.start() and re.match(r'[A-Za-z0-9_+./-]', message[match.start() - 1])) or re.match(
                r'[A-Za-z0-9_+/-]|\.(?!\s|$)', tail):
            continue
        if tail.startswith('.') and not _name_ends_at_period(message, kind, match.start(), match.end()):
            continue
        before = re.search(r'([A-Za-z0-9_+./-]+)[ \t]+$', message[:match.start()])
        after = re.match(r'[ \t]+([A-Za-z0-9_+./-]+)', tail)
        if all(not word or word[1].casefold() in query_words for word in (before, after)):
            return True
    return False


def postposed_target_names(question: str) -> set[tuple[EntityKind, str]]:
    """Bind a quoted name to its following demonstrative and entity type."""
    question = without_format_examples(question)
    masked = QUOTED_NAME.sub(lambda quote: ' ' * len(quote[0]), question)
    names = set()
    for quote in QUOTED_NAME.finditer(question):
        suffix = _POSTPOSED_KIND.match(masked, quote.end())
        if suffix is None:
            continue
        prefix = _TARGET_CLAUSE_END.split(masked[:quote.start()])[-1]
        if not (_NON_LOOKUP_CLAUSE.search(prefix) or _DISPLAY_TARGET.search(prefix)):
            names.add((entity_kind(suffix['kind']), quote[0][1:-1]))
    return names


def failed_request_target(message: str, kind: TargetKind,
                          *, explicit_draft: bool = False) -> Target | Literal['ambiguous'] | None:
    """Recover a unique lookup identity from a failed request without consulting the catalog."""
    wording = without_format_examples(message)
    mentions = [(ref, match) for ref, match in numbered_mentions(wording) if ref.type == kind]
    identities = requested_object_ids([
        (ref, match) for ref, match in mentions
        if not _DISPLAY_TARGET.search(_TARGET_CLAUSE_END.split(match.string[:match.start()])[-1])
    ], kind)
    masked = QUOTED_NAME.sub(lambda quote: ' ' * len(quote[0]), wording)
    selected = set()
    last_target_end = None
    open_alternative = False
    for item in QUOTED_NAME.finditer(wording):
        start, end = item.span()
        name = item[0][1:-1]
        prefix = _TARGET_CLAUSE_END.split(masked[:start])[-1]
        suffix = _TARGET_CLAUSE_END.split(masked[start:], maxsplit=1)[0]
        typed = _TARGET_NAME_PREFIX.search(prefix)
        same_kind = (entity_kind(typed['kind']) == kind if typed else
                     last_target_end is not None and _COORDINATED_TARGET.fullmatch(masked[last_target_end:start]))
        if (same_kind and name.strip() and len(name) <= 200
                and not (_NON_LOOKUP_CLAUSE.search(prefix + suffix) or _DISPLAY_TARGET.search(prefix))):
            selected.add(name)
            last_target_end = end
            open_alternative |= bool(_UNQUOTED_ALTERNATIVE.match(masked, end))
    if len(identities) == 1 and not selected:
        return Target(type=kind, mode='id', id=identities.pop())
    if len(selected) == 1 and not identities and not open_alternative:
        return Target(type=kind, mode='name', value=selected.pop())
    # An unverified explicit draft can signal an unresolved earlier target.
    if mentions or selected or has_named_target(wording) or (explicit_draft and explicit_context_scope(wording) is None):
        return 'ambiguous'
    return None


def requested_object_ids(mentions: list[tuple[ObjectRef, re.Match[str]]], kind: str) -> set[str]:
    """Resolve explicitly excluded and selected objects without guessing between declarations."""
    ids = set()
    selected = set()
    excluded = set()
    clause_start = None
    role = None
    for ref, match in sorted(mentions, key=lambda item: item[1].start()):
        if ref.type != kind:
            continue
        ids.add(ref.id)
        # Use the same masked source as the identifier matcher. A quoted example
        # cannot change which verb governs the IDs in this clause.
        prefix = _TARGET_CLAUSE_END.split(match.string[:match.start()])[-1]
        start = match.start() - len(prefix)
        if start != clause_start:
            clause_start = start
            role = None
            if _EXCLUDE_OBJECT.search(prefix):
                role = 'exclude'
            elif _SELECT_OBJECT.fullmatch(prefix):
                role = 'select'
        if role == 'exclude' or _REJECT_OBJECT.match(match.string, match.end()):
            excluded.add(ref.id)
        elif role == 'select':
            selected.add(ref.id)
    if not excluded:
        return ids
    return selected - excluded if ids <= selected | excluded else set()


def excluded_object_mentions(mentions: list[tuple[ObjectRef, re.Match[str]]]) -> list[ObjectRef]:
    return [ref for ref, match in mentions
            if (_EXCLUDE_OBJECT.search(_TARGET_CLAUSE_END.split(match.string[:match.start()])[-1])
                or _REJECT_OBJECT.match(match.string, match.end()))]


def standalone_target(message: str, target: Target) -> bool:
    reply = message.strip(' \t\r\n.。，、?!？！')
    if target.mode == 'id':
        digits = reply.translate(ID_WIDTH)
        if digits.isascii() and digits.isdecimal() and digits.lstrip('0') == target.id:
            return True
        prefix = r'(?:在|属于|所属|父(?:级)?|in(?:\s+the)?)?'
        if target.type == 'experiment':
            prefix += r'|(?:the\s+)?(?:parent|owning)'
        return any(item.type == target.type and item.id == target.id
                   and re.fullmatch(prefix, reply[:match.start()].strip(), re.I)
                   and reply[match.end():].strip() in ('', '里', '中', '里面')
                   for item, match in numbered_mentions(reply))
    if target.mode == 'name':
        if reply == target.value:
            return True
        for quote in QUOTED_NAME.finditer(reply):
            prefix = reply[:quote.start()].strip()
            if (quote.end() == len(reply) and quote[0][1:-1] == target.value
                    and (not prefix or (re.fullmatch(ENTITY, prefix, re.I) and entity_kind(prefix) == target.type))):
                return True
    return False


def _requested_record_operand(masked: str, start: int, end: int, *, unlabelled: bool = False) -> bool:
    prefix = _TARGET_CLAUSE_END.split(masked[:start])[-1]
    return not (_EXCLUDE_OBJECT.search(prefix) or display_operand(prefix, masked[end:])
                or (unlabelled and _NON_RECORD_LABEL.search(prefix)))


def _record_mentions(question: str, identity: str) -> list[tuple[int, int, str]]:
    quotes = list(QUOTED_NAME.finditer(question))
    masked = QUOTED_NAME.sub(lambda quote: ' ' * len(quote[0]), question)
    spans = []
    for label in _RECORD_LABEL.finditer(question):
        if any(quote.start() <= label.start() < quote.end() for quote in quotes):
            continue
        start = label.end()
        quoted = QUOTED_NAME.match(question, start)
        if quoted is not None:
            if quoted[0][1:-1] == identity and _requested_record_operand(masked, label.start(), quoted.end()):
                spans.append((label.start(), quoted.end(), ''))
            continue
        end = start + len(identity)
        if (identity and question.startswith(identity, start) and _RECORD_END.match(question, end)
                and _requested_record_operand(masked, label.start(), end)):
            spans.append((label.start(), end, question[start:]))
    return spans


def record_operand_texts(question: str, identity: str) -> tuple[str, ...]:
    """Supply unquoted operands for checking competing visible record IDs."""
    return tuple(operand for _, _, operand in _record_mentions(without_format_examples(question), identity)
                 if operand)


def single_record_reference(question: str, identity: str, experiment_id: str | None,
                            evidence: tuple[str, ...] = ()) -> bool:
    """A parent confirmation can proceed only for an original, selected record."""
    question = without_format_examples(question)
    masked = QUOTED_NAME.sub(lambda quote: ' ' * len(quote[0]), question)
    selected = set()
    spans = {start for start, _, _ in _record_mentions(question, identity)}
    for label in _RECORD_LABEL.finditer(question):
        start = label.start()
        if not masked[start:label.end()].strip():
            continue
        operand = QUOTED_NAME.match(question, label.end()) or _RECORD_TOKEN.match(question, label.end())
        if (operand is None or not _RECORD_END.match(question, operand.end())
                or not _requested_record_operand(masked, start, operand.end())):
            continue
        if _RECORD_ALTERNATIVE.match(masked, operand.end()):
            return False
        joined = _RECORD_CONJUNCTION.match(question, operand.end())
        if joined:
            next_token = _RECORD_TOKEN.match(question, joined.end())
            if QUOTED_NAME.match(question, joined.end()) or (
                    next_token and _RECORD_END.match(question, next_token.end())
                    and any(ch.isdigit() or ch in '_.|-' for ch in next_token[0])):
                return False
        value = operand[0] if operand.re is _RECORD_TOKEN else operand[0][1:-1]
        if start in spans or operand.re is QUOTED_NAME or any(ch.isdigit() or ch in '_.|-' for ch in value):
            selected.add(value)
    if evidence:
        # A second opaque literal can name another record even when only the
        # first literal had a record label or a model citation.
        for token in _RECORD_TOKEN.finditer(masked):
            if (not re.fullmatch(_OPAQUE_RECORD_ID, token[0]) or not _RECORD_END.match(question, token.end())
                    or not _requested_record_operand(masked, token.start(), token.end(), unlabelled=True)):
                continue
            if _RECORD_ALTERNATIVE.match(masked, token.end()):
                return False
            selected.add(token[0])
    return selected == {identity} and record_reference_matches(question, identity, experiment_id, evidence)


def record_reference_matches(question: str, identity: str, experiment_id: str | None,
                             evidence: tuple[str, ...] = ()) -> bool:
    """Match a complete record mention and any experiment explicitly attached to it."""
    question = without_format_examples(question)
    spans = _record_mentions(question, identity)
    if not spans and evidence:
        cited = _cited_spans(question, evidence)
        unquoted = QUOTED_NAME.sub(lambda quote: ' ' * len(quote[0]), question)
        labelled = {label.end() for label in _RECORD_LABEL.finditer(question)
                    if unquoted[label.start():label.end()].strip()}
        for quote in QUOTED_NAME.finditer(question):
            if (quote[0][1:-1] == identity and quote.start() not in labelled
                    and any(start <= quote.start() + 1 and quote.end() - 1 <= end for start, end in cited)
                    and _requested_record_operand(unquoted, quote.start(), quote.end(), unlabelled=True)):
                spans.append((quote.start(), quote.end(), ''))
        # An unquoted opaque ID must be complete and independently bound to
        # the record slot, not just a substring of a quoted label or example.
        if re.fullmatch(_OPAQUE_RECORD_ID, identity):
            for match in re.finditer(r'(?<![A-Za-z0-9_.|+/-])' + re.escape(identity)
                                     + r'(?![A-Za-z0-9_|+/-]|\.(?!\s|$))', unquoted):
                if (match.start() not in labelled and any(start <= match.start() and match.end() <= end for start, end in cited)
                        and _requested_record_operand(unquoted, match.start(), match.end(), unlabelled=True)):
                    spans.append((match.start(), match.end(), ''))
    if not spans:
        return False
    parents = set()
    for ref, mention in numbered_mentions(question):
        if ref.type != 'experiment':
            continue
        if excluded_object_mentions([(ref, mention)]):
            continue
        for start, end, _ in spans:
            if ((mention.end() <= start and _PARENT_BEFORE_RECORD.fullmatch(question, mention.end(), start))
                    or (end <= mention.start() and _PARENT_AFTER_RECORD.fullmatch(question, end, mention.start()))):
                parents.add(ref.id)
    return not parents or parents == {experiment_id}


def _is_negated_reference(text: str, pos: int) -> bool:
    """Return True when the local clause prefix before pos explicitly excludes/ignores the reference."""
    prefix = _TARGET_CLAUSE_END.split(text[:pos])[-1]
    segment = prefix
    for reset in _CONTRAST_RESET.finditer(prefix):
        segment = prefix[reset.end():]
    return bool(_EXCLUDED_REF_PREFIX.search(segment))


def typed_reference(question: str) -> Target | None:
    """Recognize the explicit scope of common typed demonstratives."""
    question = without_format_examples(question)
    text = QUOTED_NAME.sub(lambda quote: ' ' * len(quote[0]), question)
    for reference, pattern in _TYPED_REFERENCES:
        for match in pattern.finditer(text):
            if _is_negated_reference(text, match.start()):
                continue
            return Target(mode='reference', type=entity_kind(match['kind'] or match['english']), reference=reference)
    return None


def short_context_scope(fragment: str) -> str | None:
    reply = fragment.strip(' \t.。!！?？').casefold()
    if reply in ('当前页', '当前页面', '本页', 'current page', 'this page'):
        return 'page'
    if reply in ('刚才那个', '刚才查的', '上一轮', 'previous one', 'the previous one'):
        return 'previous'
    return None


_PAUSE_LOOKUP = re.compile(
    r'(?:^|[,，。；;!?？！\n]|\.\s+)\s*'
    r"(?:(?:先|暂时)?\s*(?:别|不要)(?:继续)?查(?:询)?|暂停(?:查询|检索)?|"
    r"(?:please\s+)?(?:(?:do\s+not|don['’]t)\s+(?:search|query|look\s+it\s+up)|hold\s+off|pause(?:\s+the\s+search)?)"
    r"(?:\s+for\s+now)?)\s*[。.!！？?]*\s*$", re.I,
)


def pauses_lookup(question: str) -> bool:
    # A quoted object still occupies the operand slot of a negated lookup.
    wording = QUOTED_NAME.sub('…', without_format_examples(question))
    return _PAUSE_LOOKUP.search(wording) is not None


def explicit_context_scope(question: str) -> str | None:
    question = without_format_examples(question)
    question = QUOTED_NAME.sub(lambda match: ' ' * len(match[0]), question)
    target = typed_reference(question)
    if target and target.reference in ('page', 'previous'):
        return target.reference
    last_line = question.split('\n')[-1]
    first_clause = re.split(r'[,，。；;]', last_line, maxsplit=1)[0]
    short = short_context_scope(first_clause)
    if short:
        return short
    for match in _ENGLISH_PAGE_REF.finditer(question):
        if not _is_negated_reference(question, match.start()):
            return 'page'
    return None
