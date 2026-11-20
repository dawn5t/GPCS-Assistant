"""Identify the requested GPCS operation independently of its target."""

from assistant.application.Reply import QueryError
import re
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from assistant.contracts.Contracts import EntityKind, ObjectRef
from assistant.application.agent.Request import query_text


DataIntent = Literal['overview', 'part_experiments', 'measurements', 'experiment_conditions', 'experiment_method', 'method_search', 'find']
QueryIntent = Literal[DataIntent, 'clarification', 'unsupported', 'conversation']


class NameRef(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    type: EntityKind | None = None
    name: str = Field(min_length=1, max_length=200)


class Plan(BaseModel):
    model_config = ConfigDict(extra='forbid')
    intent: QueryIntent
    target: ObjectRef | NameRef | None = None


@dataclass(frozen=True)
class Question:
    intent: DataIntent | None
    target: ObjectRef | NameRef | None = None
    reference: Literal['page', 'previous', 'context', 'demonstrative'] | None = None
    reference_type: EntityKind | None = None
    choice_type: Literal['sample', 'experiment'] | None = None


METHOD_ENTITY = r'(?:实验)?方法|\bmethods?\b'
CONTEXT_ENTITY = r'(?:遗传|生物)背景|\bcontext\b'
ENTITY = rf'校准|\bcalibration\b|{METHOD_ENTITY}|{CONTEXT_ENTITY}|元件|实验(?:数据集)?|\bpart\b|\bexperiment\b'
QUOTED_NAME = re.compile(r'「([^」]+)」|『([^』]+)』|“([^”]+)”|"([^"\r\n]+)"')
NUMBER_LABEL = r'(?:编号|\bID\b|\bno\.)\s*(?:为|\bis\b|[:=])?\s*'
ID_END = r'(?![0-9A-Za-z_×+\-/]|\.[0-9])'
FORWARD_ID = re.compile(
    rf'(?P<kind>{ENTITY})\s*:?\s*(?:(?P<label>(?:的\s*|with\s+)?{NUMBER_LABEL})|(?P<hash>#)\s*)?'
    rf'(?P<id>[0-9]+){ID_END}', re.I,
)
REVERSE_ID = re.compile(
    rf'{NUMBER_LABEL}#?\s*(?P<id>[0-9]+){ID_END}\s*(?:号?的|号|of\s+|for\s+)?\s*(?P<kind>{ENTITY})', re.I,
)
# An unmarked number followed by a name fragment, such as a date followed by a
# strain, belongs to the name. Common query wording can follow a bare ID.
ENGLISH_ID_TAIL = re.compile(
    r'\s*(?:[?!.,:;，。？！：；、）)*`]|$|'
    r'(?:please|overview|information|details?|measurements?|values?|readings?|used|associated|related|'
    r'experiments?|steps?|note|author|date|references|operations|sequence|features|where|which|in\s+which|global|overall|conditions?|and|or|was|is|typically)\b|'
    r'主要|具体|通常|能否|怎么|属于|[的号在哪有用使参与是测整全条信相和及或序标备属引作日结宿原])', re.I,
)
ID_WIDTH = str.maketrans('０１２３４５６７８９＃：＝', '0123456789#:=')
TYPED_NAME = re.compile(rf'(?P<kind>{ENTITY})(?:\s*(?:的?名称为|名为|叫做?))?\s*', re.I)
FIND_NAME = re.compile(r'名称\s*(?:中)?包含|\bnames?\s+(?:contains?|containing|includes?)\b', re.I)
TASK_TAIL = re.compile(
    r'\s*的?\s*(?:(?:主要|通常|具体)?(?:在哪|怎么用)|(?:有)?哪些[^，。？！?]{0,8}实验|在(?:什么|哪些)实验|(?:被\s*)?用(?:在|于|过)|参与|关联|相关(?:信息|实验)|'
    r'步骤|测了什么|测量|数值|读数|(?:整体|全局)?条件|培养基|基本信息|信息|概览|简介|是什么|什么类型|序列长度|序列|标注|区段|备注|属性|引用|作者|日期|结构|宿主|起始位点|原件|默认(?:显示)?强度)'
    r'|\s+(?:steps?|overview|information|details?|measurements?|values?|readings?|conditions?|used|'
    r'participated|associated|related|global|overall)\b', re.I,
)
MIXED_GREETING = re.compile(r'^\s*(?:(?:你好|您好)[，,！!。\s]+|(?:hi|hello|hey)[,!\s]+)', re.I)
LOOKUP_PREFIX = re.compile(
    r'^\s*(?:请\s*)?(?:帮我\s*)?(?:我想\s*)?'
    r'(?:查询|查找|查一下|查看|查|看看|看一下|看|(?:show|find|look up|tell me about)\s+)\s*', re.I,
)
TASK_ONLY = re.compile(
    r'^\s*(?:请|帮我|再|继续|查看|查|看|列出|看看|一下|\s)*'
    r'(?:测量(?:值|数据|与条件)?|(?:整体|全局)?条件|关联(?:的)?实验|概览|简介|基本信息|相关信息)(?:呢|吧)?\s*[?？。!！]*$'
    r'|^\s*(?:show|list|check|continue with)\s+(?:the\s+)?(?:measurements?|conditions?|overview|associated experiments?)\s*[?!.]*$', re.I,
)
PAGE_REFERENCE = re.compile(r'当前(?:这个)?(?:页面|页|元件|实验|方法)|本页|\b(?:current|this)\s+page\b|\bcurrent\s+(?:part|experiment|method)\b', re.I)
PREVIOUS_REFERENCE = re.compile(r'(?:刚才|刚刚)(?:查的)?(?:那个|这个)?|上一个|上次(?:查|提到)|\b(?:the previous|the last one|that same)\b', re.I)
CONTEXT_REFERENCE = re.compile(
    r'这个\s*(?:元件|实验|样本|方法)?|该\s*(?:元件|实验|样本|方法)|它(?=的|在|用|参|有|是|测|呢)|'
    r'\b(?:this|that)\s+(?:part|experiment|sample|method|one)\b|\b(?:it|its)\b', re.I,
)
DEMONSTRATIVE = re.compile(r'这个|\bthis\s+(?:part|experiment|sample|method|one)\b', re.I)
OVERALL = re.compile(r'整体|全局|\b(?:overall|global)\b', re.I)
ONLY_NUMBER = re.compile(r'^(?:编号\s*)?#?\s*[0-9]+\s*(?:号)?$', re.I)
NON_ENTITY_NUMBER = re.compile(r'(?:样本|记录|测量|\bsample\b|\brecord\b)\s*(?:的\s*)?$', re.I)
SAMPLE_NUMBER = re.compile(rf'(?:样本|记录|测量|\bsample\b|\brecord\b)\s*(?:的\s*)?{NUMBER_LABEL}#?\s*[0-9]+', re.I)
MULTIPLE = re.compile(r'比较|对比|\bcompare\b', re.I)
JOINER = r'(?:和|与|以及|及|或|、|\band\b|\bor\b)'
RELATION_SUBJECT = re.compile(
    r'^\s*(?:请\s*)?(?:有)?哪些实验(?:里|中)?\s*(?:使用|用|采用)(?:了|过)?\s*'
    r'|^\s*which experiments?\s+(?:uses?|used|include[ds]?)\s+', re.I,
)
RELATION_LABEL = re.compile(r'(?:哪些|哪个|哪几项|相关的?|关联的?)\s*$')
NAME_END = ' \t\r\n，。？！?！!?：:；;'
NAME_WORD = r'[A-Za-z0-9][A-Za-z0-9_+.×/\-]*'
QUERY_WORDS = frozenset({
    'about', 'called', 'check', 'conditions', 'details', 'experiment', 'find', 'information',
    'measurements', 'named', 'overview', 'part', 'show', 'use', 'used', 'values',
})


METHOD_OF_EXPERIMENT = re.compile(
    r'(?:用(?:了|的)?|采用(?:了|的)?|使用(?:了|的)?|登记(?:了|的)?|关联(?:了|的)?|的)\s*'
    r'(?:什么|哪种|哪个|哪些)?\s*(?:实验)?方法|'
    r'\b(?:which|what)\s+(?:experimental\s+)?method\s+(?:(?:was|is)\s+(?:used|registered)|did)|'
    r'\bmethod\s+(?:of|for|used\s+in)\s+(?:this\s+)?experiment\b', re.I,
)

EXPERIMENT_ENTITY = re.compile(r'实验(?!方法)|\bexperiments?\b', re.I)

METHOD_DISCOVERY = re.compile(
    r'^(?:(?:请|帮我|我想)\s*)*(?:(?:知道|了解|查找|查询|查看|查|找|列出|看看|看)\s*)?'
    r'(?P<term>.+?)\s*(?:的\s*(?:一些|相关的?|常用的?)?|有哪些|\s+)(?:实验)?方法(?:有哪些)?$',
    re.I,
)

ENGLISH_METHOD_DISCOVERY = re.compile(
    r'^(?:(?:show|find|list|search for)\s+)?(?:(?:experimental\s+)?methods?\s+(?:for|about|in)\s+'
    r'(?P<topic>.+)|(?P<keyword>.+?)\s+(?:experimental\s+)?methods)$', re.I,
)

def _method_term(question: str, intent: DataIntent | None) -> str | None:
    if intent == 'experiment_method':
        return None
    if intent == 'find':
        found = FIND_NAME.search(question)
        if found:
            targets = _name_targets(question, QUOTED_NAME.sub(' ', question), intent)
            if len(targets) == 1 and targets[0].type == 'method':
                return targets[0].name
    match = METHOD_DISCOVERY.fullmatch(question) or ENGLISH_METHOD_DISCOVERY.fullmatch(question)
    if not match:
        return None
    term = next(value for value in match.groupdict().values() if value)
    quoted = QUOTED_NAME.fullmatch(term)
    return quoted_value(quoted) if quoted else term.strip(NAME_END)

def entity_kind(text: str) -> EntityKind:
    if text.casefold() in ('校准', 'calibration'):
        return 'calibration'
    if re.fullmatch(CONTEXT_ENTITY, text, re.I):
        return 'context'
    if re.fullmatch(METHOD_ENTITY, text, re.I):
        return 'method'
    return 'part' if text.casefold() in ('元件', 'part') else 'experiment'


def numbered_mentions(question: str) -> list[tuple[ObjectRef, re.Match[str]]]:
    text = QUOTED_NAME.sub(lambda match: ' ' * len(match[0]), question).translate(ID_WIDTH)
    mentions = []
    for pattern in (REVERSE_ID, FORWARD_ID):
        for match in pattern.finditer(text):
            if pattern is REVERSE_ID and NON_ENTITY_NUMBER.search(text[:match.start()]):
                continue
            if pattern is FORWARD_ID and not (match['label'] or match['hash'] or ENGLISH_ID_TAIL.match(text[match.end():])):
                continue
            identity = match['id'].lstrip('0')
            if not identity or len(identity) > 20:
                raise QueryError('number_invalid')
            kind = entity_kind(match['kind'])
            mentions.append((ObjectRef(type=kind, id=identity), match))
    return mentions


def requested_intent(question: str) -> DataIntent | None:
    text = QUOTED_NAME.sub(' ', question)
    if METHOD_OF_EXPERIMENT.search(text) and (EXPERIMENT_ENTITY.search(text) or re.search(r'它|该实验|这个实验', text)):
        return 'experiment_method'
    if FIND_NAME.search(text):
        return 'find'
    if re.search(r'实验条件|(?:整体|全局)条件|\b(?:overall|global)\s+conditions?\b', text, re.I):
        return 'experiment_conditions'
    if re.search(r'(?:哪些|哪几个|哪几项|什么)[^，。？！?]{0,8}实验|在哪(?:个|些)?实验|关联(?:的)?实验|相关(?:的)?实验|'
                 r'\bwhich\s+experiments?\b|\b(?:associated|related)\s+experiments?\b|\bexperiments?\s+(?:associated|related)\b', text, re.I):
        return 'part_experiments'
    if re.search(r'的测量|测量值|测量数据|测了什么|数值|读数|\b(?:measurements?|values?|readings?)\b|\bwhat\s+was\s+measured\b|'
                 r'(?:测量|记录)[^，。？！?]{0,2}(?:条件|环境)|查看测量|看测量|测量(?:呢|吧)?[？?。!！]?$', text, re.I):
        return 'measurements'
    if re.search(r'条件|培养基|培养环境|\b(?:conditions?|growth\s+medium)\b', text, re.I):
        return 'experiment_conditions'
    if re.search(r'概览|简介|基本信息|相关信息|的信息|是什么|什么类型|序列长度|默认(?:显示)?强度|'
                 r'\b(?:overview|details?|information|about|describe)\b', text, re.I):
        return 'overview'
    return None


def quoted_value(match: re.Match[str]) -> str:
    return next(value for value in match.groups() if value is not None).strip()


def _name_prefix(text: str) -> str:
    tail = TASK_TAIL.search(text)
    if tail:
        text = text[:tail.start()]
    return text.strip(NAME_END)


def _name_targets(question: str, masked: str, intent: DataIntent | None) -> list[NameRef]:
    targets: list[NameRef] = []
    find = FIND_NAME.search(masked)
    if find:
        phrase = question[find.end():].strip(NAME_END)
        suffix = re.search(rf'\s*的\s*(?P<kind>{ENTITY})\s*$', phrase, re.I)
        if suffix:
            kind = entity_kind(suffix['kind'])
        else:
            kinds = {entity_kind(word) for word in re.findall(ENTITY, masked[:find.start()], re.I)}
            kind = next(iter(kinds)) if len(kinds) == 1 else None
        if suffix:
            phrase = phrase[:suffix.start()].strip()
        quoted = QUOTED_NAME.fullmatch(phrase)
        name = quoted_value(quoted) if quoted else phrase
        if name:
            return [NameRef(type=kind, name=name)]
        return []

    quotes = list(QUOTED_NAME.finditer(question))
    for quoted in quotes:
        kind_match = re.search(rf'(?P<kind>{ENTITY})(?:\s*(?:的?名称为|名为|叫做?))?\s*$', question[:quoted.start()], re.I)
        kind = entity_kind(kind_match['kind']) if kind_match else None
        if name := quoted_value(quoted):
            targets.append(NameRef(type=kind, name=name))

    for match in TYPED_NAME.finditer(masked):
        if intent == 'experiment_method' and entity_kind(match['kind']) != 'experiment':
            continue
        if any(match.start() < quoted.start() < match.end() for quoted in quotes):
            continue
        if RELATION_LABEL.search(masked[:match.start()]):
            continue
        tail = masked[match.end():]
        if tail.startswith(('的', '编号', '#', '里', '中')) or re.match(r'(?:id|no\.)\s*\d', tail, re.I):
            continue
        name = _name_prefix(tail)
        if name and not ONLY_NUMBER.fullmatch(name) and not re.match(r'^[0-9]+\s*(?:和|及|与|\band\b)', name, re.I):
            targets.append(NameRef(type=entity_kind(match['kind']), name=name))
    if targets:
        return targets

    relation = RELATION_SUBJECT.match(question) if intent == 'part_experiments' else None
    if relation:
        name = _name_prefix(question[relation.end():])
        if name.casefold() in ('the', 'a', 'an'):
            return []
        return [NameRef(type='part', name=name)] if name else []

    prefix = LOOKUP_PREFIX.match(question)
    remainder = question[prefix.end():] if prefix else question
    name = _name_prefix(remainder)
    if re.fullmatch(r'(?:which|what)\s+method\s+(?:(?:was|is)\s+)?(?:used|registered)?\s*(?:in|for)?\s*(?:the)?', remainder.strip(NAME_END), re.I):
        return []
    if re.fullmatch(r'which\s+experiments?\s+(?:are\s+)?(?:associated|related)\s+(?:with|to)\s+(?:the)?', remainder.strip(NAME_END), re.I):
        return []
    if name and (prefix or (intent and name != remainder.strip(NAME_END))):
        return [NameRef(name=name)]
    if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_+×.\-]*', name) and not ONLY_NUMBER.fullmatch(name):
        return [NameRef(name=name)]
    return []


def _bare_name(question: str, target: NameRef) -> bool:
    remainder = LOOKUP_PREFIX.sub('', question).strip(NAME_END)
    if typed := TYPED_NAME.match(remainder):
        remainder = remainder[typed.end():]
    quoted = QUOTED_NAME.fullmatch(remainder)
    name = quoted_value(quoted) if quoted else remainder
    return name.casefold() == target.name.casefold()


def analyze_question(question: str) -> Question:
    question = query_text(MIXED_GREETING.sub('', question))
    without_quotes = QUOTED_NAME.sub(lambda match: ' ' * len(match[0]), question)
    masked = without_quotes.strip(NAME_END)
    intent = requested_intent(question)
    mentions = numbered_mentions(question)
    ids = {(obj.type, obj.id): obj for obj, _ in mentions}
    if MULTIPLE.search(masked) or len(ids) > 1:
        raise QueryError('one_target')
    remainder = LOOKUP_PREFIX.sub('', masked).translate(ID_WIDTH).strip(NAME_END)
    if ONLY_NUMBER.fullmatch(_name_prefix(remainder)):
        raise QueryError('number_type')
    if ids:
        for _, mention in mentions:
            if re.match(rf'\s*{JOINER}\s*\S', question[mention.end():], re.I) or re.search(rf'{JOINER}\s*$', question[:mention.start()], re.I):
                raise QueryError('one_target')
        mention = max((match for _, match in mentions), key=lambda match: match.end() - match.start())
        outside = question[:mention.start()] + question[mention.end():]
        bare = not LOOKUP_PREFIX.sub('', outside.strip('*`_')).strip(NAME_END)
        target = next(iter(ids.values()))
        if (intent is None and target.type in ('method', 'experiment')
                and re.search(METHOD_ENTITY, masked, re.I) and re.search(r'步骤|\bsteps?\b', masked, re.I)):
            intent = 'experiment_method' if target.type == 'experiment' else 'overview'
        return Question(intent or ('overview' if bare else None), target)
    if SAMPLE_NUMBER.search(masked.translate(ID_WIDTH)):
        raise QueryError('sample_parent')

    if term := _method_term(question.strip(NAME_END), intent):
        return Question('method_search', NameRef(type='method', name=term))

    # Explicit names can override conversational references in the same message.
    reference = ('page' if PAGE_REFERENCE.search(masked) else
                 'previous' if PREVIOUS_REFERENCE.search(masked) else
                 'demonstrative' if DEMONSTRATIVE.search(masked) else
                 'context' if CONTEXT_REFERENCE.search(masked) or TASK_ONLY.fullmatch(masked) else None)
    kind_hint = re.search(rf'(?:这个|该|当前\s*(?:页面的?)?|\bthis\b|\bthat\b|\bcurrent\b)\s*(?P<kind>{ENTITY})', masked, re.I)
    reference_type = entity_kind(kind_hint['kind']) if kind_hint else None
    # Strip reference phrases before extracting explicitly named objects.
    name_text = question
    if reference:
        for pattern in (PAGE_REFERENCE, PREVIOUS_REFERENCE, CONTEXT_REFERENCE):
            for match in pattern.finditer(without_quotes):
                name_text = name_text[:match.start()] + ' ' * len(match[0]) + name_text[match.end():]
    name_masked = QUOTED_NAME.sub(lambda match: ' ' * len(match[0]), name_text)
    choice_text = name_masked.strip(NAME_END)
    # With the referenced object removed, these phrases contain only the task.
    # Explicit typed names and quoted names still take the normal extraction path.
    if reference and not QUOTED_NAME.search(name_text):
        task = re.sub(r'^(?:please\s+)?(?:(?:tell me|show|list)\s+)?', '', choice_text, flags=re.I)
        if re.fullmatch(
            r'(?:which\s+)?experiments?\s+(?:(?:are|were)\s+)?(?:used|use|associated with|related to)\s*(?:the)?'
            r'|(?:which|what)\s+(?:experimental\s+)?method\s+(?:was|is)\s+(?:used|registered)\s*(?:in|for)?\s*(?:the)?',
            task, re.I,
        ):
            return Question(intent, reference=reference, reference_type=reference_type)
    if re.fullmatch(r'(?:的?有?(?:哪(?:个|些)|什么)样本|which samples?)', choice_text, re.I):
        return Question(intent, reference=reference or 'context', reference_type=reference_type, choice_type='sample')
    if re.fullmatch(r'(?:的?有?哪(?:个|些)实验|which experiments?)', choice_text, re.I):
        return Question(intent, reference=reference or 'context', reference_type=reference_type, choice_type='experiment')
    names = []
    if not TASK_ONLY.fullmatch(masked) and not (reference and name_masked.lstrip().startswith('的')):
        names = _name_targets(name_text, name_masked, intent)
    names = list({(name.type, name.name.casefold()): name for name in names}.values())
    if len(names) > 1 or (names and re.search(rf'\s{JOINER}\s|、|[A-Za-z0-9](?:和|与|及|或)[A-Za-z0-9]', names[0].name, re.I)
                         and intent != 'find' and not QUOTED_NAME.search(question)):
        raise QueryError('one_target')
    if names:
        return Question(intent or ('overview' if _bare_name(name_text, names[0]) else None), names[0])
    return Question(intent, reference=reference, reference_type=reference_type)


def literal_name_in(question: str, name: str) -> bool:
    if any(quoted_value(match).casefold() == name.casefold() for match in QUOTED_NAME.finditer(question)):
        return True
    # Keep literal token boundaries, including punctuation used inside names.
    boundary = r'\w.+×/\-'
    for mention in re.finditer(rf'(?<![{boundary}]){re.escape(name)}(?![{boundary}])', question, re.I):
        before = re.search(rf'({NAME_WORD})[ \t]+$', question[:mention.start()])
        after = re.match(rf'[ \t]+({NAME_WORD})', question[mention.end():])
        if all(not token or token[1].casefold() in QUERY_WORDS for token in (before, after)):
            return True
    return False
