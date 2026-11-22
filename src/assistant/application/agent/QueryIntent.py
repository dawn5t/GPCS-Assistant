"""Validate typed identifier mentions; this module does not route free questions."""
import re
from assistant.application.Reply import QueryError
from assistant.contracts.Contracts import ObjectRef, EntityKind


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

ENGLISH_ID_TAIL = re.compile(
    r'\s*(?:[?!.,:;，。？！：；、）)*`]|$|'
    r'(?:please|overview|information|details?|measurements?|values?|readings?|used|associated|related|'
    r'experiments?|steps?|note|author|date|references|operations|sequence|features|where|which|in\s+which|global|overall|conditions?|and|or|was|is|typically)\b|'
    r'直接(?:测量|关联)|经(?:遗传|生物)?背景关联|主要|具体|通常|能否|怎么|属于|登记|registered\b|[的号在哪有用使参与是测整全条信相和及或序标备属引作日结宿原])', re.I,
)

ID_WIDTH = str.maketrans('０１２３４５６７８９＃：＝', '0123456789#:=')

OVERALL = re.compile(r'整体|全局|\b(?:overall|global)\b', re.I)

NON_ENTITY_NUMBER = re.compile(r'(?:样本|记录|测量|\bsample\b|\brecord\b)\s*(?:的\s*)?$', re.I)


def has_named_target(question: str) -> bool:
    """Recognize explicit typed names without treating quoted examples as targets."""
    masked = QUOTED_NAME.sub(lambda match: ' ' * len(match[0]), question)
    for quoted in QUOTED_NAME.finditer(question):
        if re.search(rf'(?:{ENTITY})\s*$', masked[:quoted.start()], re.I):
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
