"""Validate typed identifier mentions; this module does not route free questions."""
import re
from typing import Literal
from assistant.application.Query import Target, TargetKind
from assistant.application.Reply import QueryError
from assistant.contracts.Contracts import ObjectRef, EntityKind


METHOD_ENTITY = r'(?:实验)?方法|\bmethods?\b'

CONTEXT_ENTITY = r'(?:遗传|生物)背景|\bcontext\b'

ENTITY = rf'校准|\bcalibration\b|{METHOD_ENTITY}|{CONTEXT_ENTITY}|元件|实验(?:数据集)?|\bpart\b|\bexperiment\b'

QUOTED_NAME = re.compile(
    r'「([^」]+)」|『([^』]+)』|“([^”]+)”|"([^"\r\n]+)"|‘([^’\r\n]+)’|'
    r"(?<![A-Za-z0-9])'([^'\r\n]+)'(?![A-Za-z0-9])|" + r'\x60([^\x60\r\n]+)\x60',
)
_FORMAT_EXAMPLE = re.compile(r'(?:格式|表格)示例|\b(?:format(?:ting)?|table)\s+examples?\b', re.I)
_EXAMPLE_END = re.compile(r'[。？！；?!;\r\n]|\.(?=\s|$)|[,，]\s*(?=实际|真正|actually\b)', re.I)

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

_RECORD_NOUN = r'(?:测量)?记录|\b(?:measurement\s+)?record\b'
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

ID_WIDTH = str.maketrans('０１２３４５６７８９＃：＝', '0123456789#:=')

OVERALL = re.compile(r'整体|全局|\b(?:overall|global)\b', re.I)

NON_ENTITY_NUMBER = re.compile(r'(?:样本|记录|测量|\bsample\b|\brecord\b)\s*(?:的\s*)?$', re.I)

_RECORD_LABEL = re.compile(
    rf'(?:{_RECORD_NOUN})\s*(?:(?:编号|号|(?:ID|number)\b|no\.)\s*(?:为|是|is)?\s*)?(?:[:：=#＃＝]\s*)?',
    re.I,
)
_RECORD_END = re.compile(r'(?=$|\s|[\u3400-\u9fff，、。？！；：）】)]|[,.?!;:](?=\s|$))')
_RECORD_TOKEN = re.compile(r'[A-Za-z0-9]+(?:[_.|-][A-Za-z0-9_-]+)*')
_RECORD_ALTERNATIVE = re.compile(r'\s*(?:[,，]\s*)?(?:或(?:者)?|\bor\b)', re.I)
_RECORD_CONJUNCTION = re.compile(r'\s*(?:[、，,]\s*)?(?:以及|还有|和|与|及|\b(?:and|plus)\b)\s*|\s*[、，,]\s*', re.I)
_PARENT_BEFORE_RECORD = re.compile(rf'\s*{_RECORD_PARENT_LINK}?\s*', re.I)
_PARENT_AFTER_RECORD = re.compile(r'\s+(?:of|from|in|within)\s+(?:the\s+)?', re.I)
_TYPED_REFERENCES = (
    ('previous', re.compile(
        rf'(?:刚才|上一轮|上次)(?:查(?:询)?(?:过)?)?(?:问(?:过)?)?(?:的)?(?:那个|那项)?\s*(?P<kind>{ENTITY})|'
        rf'\b(?:the\s+)?(?:previous|previously\s+queried)\s+(?P<english>{ENTITY})', re.I)),
    ('page', re.compile(
        rf'(?:当前(?:页(?:面)?)?|本页)(?:的)?(?:这(?:个|项))?\s*(?P<kind>{ENTITY})|'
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


def numbered_mentions(question: str) -> list[tuple[ObjectRef, re.Match[str]]]:
    question = without_format_examples(question)
    text = QUOTED_NAME.sub(lambda match: ' ' * len(match[0]), question).translate(ID_WIDTH)
    mentions = []
    for pattern in (REVERSE_ID, NUMBERED_ENTITY, FORWARD_ID):
        for match in pattern.finditer(text):
            if pattern is not FORWARD_ID and NON_ENTITY_NUMBER.search(text[:match.start()]):
                continue
            if pattern is REVERSE_ID and _DISPLAY_TARGET.search(_TARGET_CLAUSE_END.split(text[:match.start()])[-1]):
                continue
            if (_QUANTITY_PREFIX.search(text[:match.start('id')])
                    or _QUANTITY_SUFFIX.match(text, match.end('id'))):
                continue
            kind = entity_kind(match['kind'])
            tail = text[match.end():]
            if _DISPLAY_ID_TAIL.match(tail) and _DISPLAY_TARGET.search(_TARGET_CLAUSE_END.split(tail, maxsplit=1)[0]):
                continue
            if pattern is FORWARD_ID and not (
                match['label'] or match['hash'] or ENGLISH_ID_TAIL.match(tail)
                or (kind == 'part' and _PART_ASSOCIATION_ID_TAIL.match(tail))
                or (_ID_TOPIC_TAIL.match(tail) and _ID_TOPIC_PREFIX.search(text, 0, match.start()))
            ):
                continue
            labelled = pattern is REVERSE_ID or (pattern is FORWARD_ID and bool(match['label'] or match['hash']))
            identity = _identifier_digits(match['id'], labelled=labelled)
            if identity is None:
                continue
            if not identity or len(identity) > 20:
                raise QueryError('number_invalid')
            mentions.append((ObjectRef(type=kind, id=identity), match))
    return mentions


_QUERY_VERB = r'(?:查(?:看|询)?|看|(?:look\s+up|check|query)\s+)'
_EXCLUDE_OBJECT = re.compile(
    r'(?:(?:不要|别|不用|无需|\bdo\s+not\s+|\bdon[’\x27]t\s+)\s*' + _QUERY_VERB
    + r'|(?:而)?不是|\b(?:not|skip|exclude))\s*$', re.I,
)
_REJECT_OBJECT = re.compile(r"\s*(?:is\s+not|isn['’]t)\s+(?:the\s+)?(?:right|correct)\s+(?:one|experiment|part)\b", re.I)
_SELECT_OBJECT = re.compile(r'\s*(?:请|please\s+)?(?:改(?:为)?|只|instead\s+)?' + _QUERY_VERB + r'\s*$', re.I)
_TARGET_CLAUSE_END = re.compile(r'[，,。；;！？!?\n]|\.(?=\s|$)')
_TARGET_NAME_PREFIX = re.compile(
    rf'(?P<kind>{ENTITY})\s*(?:(?:名称|名字|名为|叫|named|called|with\s+name)\s*[:：]?)?\s*$', re.I,
)
_COORDINATED_TARGET = re.compile(r'\s*(?:[、和及,，]|或(?:者)?|and|or)\s*', re.I)
_UNQUOTED_ALTERNATIVE = re.compile(r'\s*(?:[、和及]|或(?:者)?|\b(?:and|or)\b)\s*[^\s，,。；;！？!?]', re.I)
_DISPLAY_TARGET = re.compile(
    r'表头|列名|\b(?:header|column\s+(?:name|label|heading|title)|table\s+(?:heading|title|caption))\b', re.I,
)
_DISPLAY_ID_TAIL = re.compile(r'\s*(?:作为|用作|\b(?:as|for|in)\b)', re.I)
_NON_LOOKUP_CLAUSE = re.compile(
    r'不(?:要|用|必|能)?查|别查|无需|忽略|表头\s*(?:写|叫|用)|列名\s*(?:写|叫|用)|'
    r"\b(?:do\s+not|don[’']t|skip|ignore|label\s+the\s+column)\b", re.I,
)
_POSTPOSED_KIND = re.compile(rf'\s*{_CHINESE_DEMONSTRATIVE}\s*(?P<kind>{ENTITY})', re.I)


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
                          *, named_draft: bool = False) -> Target | Literal['ambiguous'] | None:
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
    # A model-supplied name in an unverified draft signals a possible prior
    # referent. It does not prove which name the earlier user meant.
    if mentions or selected or named_draft or has_named_target(wording):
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
        return any(item.type == target.type and item.id == target.id
                   and re.fullmatch(r'(?:在|属于|所属|父(?:级)?|in(?:\s+the)?)?', reply[:match.start()].strip(), re.I)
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


def _record_mentions(question: str, identity: str) -> list[tuple[int, int, str]]:
    quotes = list(QUOTED_NAME.finditer(question))
    spans = []
    for label in _RECORD_LABEL.finditer(question):
        if any(quote.start() <= label.start() < quote.end() for quote in quotes):
            continue
        start = label.end()
        quoted = QUOTED_NAME.match(question, start)
        if quoted is not None:
            if quoted[0][1:-1] == identity:
                spans.append((label.start(), quoted.end(), ''))
            continue
        end = start + len(identity)
        if identity and question.startswith(identity, start) and _RECORD_END.match(question, end):
            spans.append((label.start(), end, question[start:]))
    return spans


def record_operand_texts(question: str, identity: str) -> tuple[str, ...]:
    """Supply unquoted operands for checking competing visible record IDs."""
    return tuple(operand for _, _, operand in _record_mentions(without_format_examples(question), identity)
                 if operand)


def single_record_reference(question: str, identity: str, experiment_id: str | None) -> bool:
    """A parent confirmation can proceed only for an original, selected record."""
    question = without_format_examples(question)
    masked = QUOTED_NAME.sub(lambda quote: ' ' * len(quote[0]), question)
    selected = set()
    spans = {start for start, _, _ in _record_mentions(question, identity)}
    for label in _RECORD_LABEL.finditer(question):
        start = label.start()
        if not masked[start:label.end()].strip():
            continue
        prefix = _TARGET_CLAUSE_END.split(masked[:start])[-1]
        if _EXCLUDE_OBJECT.search(prefix) or _DISPLAY_TARGET.search(prefix):
            continue
        operand = QUOTED_NAME.match(question, label.end()) or _RECORD_TOKEN.match(question, label.end())
        if operand is None or not _RECORD_END.match(question, operand.end()):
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
    return selected == {identity} and record_reference_matches(question, identity, experiment_id)


def record_reference_matches(question: str, identity: str, experiment_id: str | None,
                             evidence: tuple[str, ...] = ()) -> bool:
    """Match a complete record mention and any experiment explicitly attached to it."""
    question = without_format_examples(question)
    spans = _record_mentions(question, identity)
    if not spans and evidence:
        for quote in QUOTED_NAME.finditer(question):
            if quote[0][1:-1] == identity and any(identity in item and item in question for item in evidence):
                spans.append((quote.start(), quote.end(), ''))
        # An unquoted opaque ID must be complete and independently bound to
        # the record slot, not just a substring of a quoted label or example.
        if re.fullmatch(r'[A-Za-z0-9]+(?:[_|.-][A-Za-z0-9_-]+)+', identity):
            unquoted = QUOTED_NAME.sub(lambda quote: ' ' * len(quote[0]), question)
            for match in re.finditer(r'(?<![A-Za-z0-9_.|+/-])' + re.escape(identity)
                                     + r'(?![A-Za-z0-9_.|+/-])', unquoted):
                if any(identity in item and item in question for item in evidence):
                    spans.append((match.start(), match.end(), ''))
    if not spans:
        return False
    parents = set()
    for ref, mention in numbered_mentions(question):
        if ref.type != 'experiment':
            continue
        for start, end, _ in spans:
            if ((mention.end() <= start and _PARENT_BEFORE_RECORD.fullmatch(question, mention.end(), start))
                    or (end <= mention.start() and _PARENT_AFTER_RECORD.fullmatch(question, end, mention.start()))):
                parents.add(ref.id)
    return not parents or parents == {experiment_id}


_RECORD_EDIT = re.compile(
    r'\s*(?:(?:please|now|instead)\s+)*(?:use|read|switch\s+to|change\s+to|i\s+meant|'
    r'replace\s+(?:the\s+)?record\s+with)\s+(?:(?:the\s+)?record\s*(?:ID\s*)?)?|'
    r'\s*(?:(?:但是|不过|但)\s*)?(?:请\s*)?(?:(?:把|将)?(?:测量)?记录(?:号|编号)?\s*'
    r'(?:改为|改成|更正为|纠正为|换成|(?:应(?:该)?|该)(?:使用|用)|是)|'
    r'(?:改用|换成|更正为|纠正为|用|查阅|读取)\s*(?:记录(?:号|编号)?)?)\s*', re.I,
)
_SAME_RECORD_PARENT = re.compile(
    r'\s*(?:在(?:同一|同个|刚才的)实验(?:里|中)?|'
    r'(?:in|from|of)\s+(?:(?:the|that|this)\s+)?same\s+experiment(?:\s+instead)?)\s*', re.I,
)
_ADDITIONAL_RECORD = re.compile(
    r'(?:(?:and|plus|along\s+with)\s+|(?:及|以及|还有|和)\s*)?'
    r'(?:[A-Za-z0-9]+(?:[_|.-][A-Za-z0-9_-]+)+\b|(?:记录|records?\s+)\s*\S+)', re.I,
)
_RECORD_ADDITIONAL_LOOKUP = re.compile(
    r'登记(?:的)?方法|方法(?:的)?(?:步骤|名称|编号|详情)|实验详情|记录总数|'
    r'\b(?:registered\s+method|method\s+(?:name|ID|steps)|experiment\s+details?|record\s+count)\b', re.I,
)
_CANCEL_RECORD_EDIT = re.compile(
    r'(?:(?:actually|please)\s+)?(?:never\s+mind|cancel\b|(?:do\s+not|don[’\x27]t)\s+(?:use|read)\b)|'
    r'(?:其实|那就)?(?:算了|取消|不要查|别查|不用查)', re.I,
)


def record_replacement_matches(question: str, identity: str, experiment_id: str | None,
                               evidence: tuple[str, ...], *, require_same_parent: bool = False) -> bool:
    """Verify an affirmative replacement of the record in a successful lookup."""
    question = without_format_examples(question)
    masked = QUOTED_NAME.sub(lambda match: ' ' * len(match[0]), question)
    if re.search(r'或者?|可能|也许|\b(?:or|maybe|perhaps)\b', masked, re.I):
        return False
    bounds = [0, *(match.end() for match in _TARGET_CLAUSE_END.finditer(masked)), len(question)]
    clauses = [question[start:end].strip(' ，,。；;！？!?\n.') for start, end in zip(bounds, bounds[1:])]
    edits = [(index, match) for index, clause in enumerate(clauses) if (match := _RECORD_EDIT.match(clause))]
    if len(edits) != 1:
        return False
    index, edit = edits[0]
    if any(_ADDITIONAL_RECORD.match(clause) or _CANCEL_RECORD_EDIT.match(clause)
           or _RECORD_ADDITIONAL_LOOKUP.search(QUOTED_NAME.sub(' ', clause)) for clause in clauses[index + 1:]):
        return False
    clause = clauses[index]
    quoted = QUOTED_NAME.match(clause, edit.end())
    if quoted:
        matches = quoted[0][1:-1] == identity
        tail = clause[quoted.end():]
    else:
        matches = clause.startswith(identity, edit.end())
        tail = clause[edit.end() + len(identity):]
    valid_parent = _SAME_RECORD_PARENT.fullmatch(tail) or (not require_same_parent and not tail.strip())
    return bool(matches and valid_parent
                and record_reference_matches(question, identity, experiment_id, evidence))


def typed_reference(question: str) -> Target | None:
    """Recognize the explicit scope of common typed demonstratives."""
    question = without_format_examples(question)
    text = QUOTED_NAME.sub(lambda quote: ' ' * len(quote[0]), question)
    for reference, pattern in _TYPED_REFERENCES:
        match = pattern.search(text)
        if match:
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
    question = QUOTED_NAME.sub(lambda match: ' ' * len(match[0]), without_format_examples(question))
    target = typed_reference(question)
    if target and target.reference in ('page', 'previous'):
        return target.reference
    last_line = question.split('\n')[-1]
    first_clause = re.split(r'[,，。；;]', last_line, maxsplit=1)[0]
    short = short_context_scope(first_clause)
    if short:
        return short
    if re.search(rf'(?:当前页(?:面)?|本页)(?:中|上)?的\s*(?:{ENTITY})|'
                 rf'(?:{ENTITY})\s+on\s+(?:this|the\s+current)\s+page\b|'
                 r'^\s*(?:please\s+)?(?:use|check|read|look\s+up)\s+(?:the\s+)?current\s+page\b', first_clause, re.I):
        return 'page'
    return None
