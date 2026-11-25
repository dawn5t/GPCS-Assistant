"""Check explicit part association limits and the requested result grain."""
from dataclasses import dataclass
import re
from typing import Literal

from assistant.application.Query import DialogueAction, ObjectAction, QueryPlan
from assistant.application.agent.QueryIntent import QUOTED_NAME, numbered_mentions, without_format_examples


_PART = re.compile(r'元件|\bparts?\b', re.I)
_EXPERIMENT = re.compile(r'实验|\bexperiments?\b', re.I)
_ASSOCIATION = re.compile(r'关联|用(?:于|过)|使用|引用|参与|\b(?:associated|related|used|referenced|linked)\b', re.I)
_EXPERIMENT_LIST_FOR_PART = re.compile(
    r'\b(?:(?:list|show|find)\s+(?:me\s+)?(?:all\s+)?(?:the\s+)?|which\s+)'
    r'experiments\s+for\s+(?:(?:this|that|the\s+current)\s+)?part\b', re.I,
)
_DIRECT = re.compile(
    r'直接\s*(?:测量\s*)?(?:关联|引用|使用|出现)|'
    r'\bdirect(?:ly)?[-\s]+(?:associat\w*|relat\w*|referenc\w*|used|link\w*|records?|measurements?)\b|'
    r'\b(?:referenced|used|linked|associated)\s+directly\b', re.I,
)
_CONTEXT = re.compile(
    r'(?:(?:经(?:由|过)?|通过|由)\s*)?(?:遗传|生物)?背景\s*(?:关联|联系)|'
    r'\b(?:via|through)\s+(?:the\s+)?(?:(?:genetic|biological)\s+)?contexts?\b|'
    r'\b(?:context[-\s]+(?:records?|associat\w*|relat\w*|measurements?)|'
    r'contextually\s+(?:associated|related))\b', re.I,
)
_CONTEXT_TERM = r'(?:(?:genetic|biological)[-\s]+)?context(?:ual)?'
_CONTEXT_TERM_ZH = r'(?:(?:经|通过)\s*)?(?:遗传|生物)?背景'
_SHARED_RELATION = re.compile(
    rf'\b(?:direct\s+and\s+{_CONTEXT_TERM}|{_CONTEXT_TERM}\s+and\s+direct)[-\s]+(?:associat\w*|relation\w*|link\w*)\b|'
    rf'(?:直接\s*[和与及、]\s*{_CONTEXT_TERM_ZH}|{_CONTEXT_TERM_ZH}\s*[和与及、]\s*直接)\s*关联',
    re.I,
)
_RELATION_OBJECT = re.compile(r'\s*(?:的\s*)?(?:(?:全部|所有)\s*)?(?:实验|测量|记录|\b(?:experiments?|measurements?|records?)\b)', re.I)
_PART_NAME_INTRO = re.compile(r'(?:元件|\bpart)\s*$', re.I)
_RECORD_GRAIN = re.compile(
    r'逐条(?:测量|记录)?|每(?:一)?条(?:测量)?记录|(?:逐个|每个)测量记录|'
    r'(?:关联(?:的)?|列出(?:所有|全部)?)\s*(?:测量)?记录|'
    r'\b(?:each|every|per)\s+(?:measurement\s+)?record\b|\brecord\s+by\s+record\b|'
    r'\b(?:associated|linked)\s+(?:measurement\s+)?records\b|\b(?:list|show)\s+(?:all\s+)?measurement\s+records\b', re.I,
)
_MEASUREMENT_FACTS = re.compile(
    r'测量名(?:称)?|测量值|原始(?:测量)?(?:数)?值|原值|记录(?:号|编号)|单位|'
    r'\b(?:measurement\s+(?:names?|values?)|measurements?|raw\s+values?|record\s+IDs?|'
    r'saved\s+values?|units?)\b(?!\s+records?\b)|\b(?:include|give|show|list)\s+(?:the\s+)?values?\b', re.I,
)
_RECORD_IN_EXPERIMENT_SET = re.compile(
    r'(?:仅|只)(?:经|由|通过)?(?:遗传|生物)?背景关联(?:的)?实验'
    r'(?:里(?:面)?|中)?(?:的)?\s*(?:全部|所有)?(?:测量|记录)|'
    r'\b(?:records?|measurements?)\s+(?:from|in)\s+(?:the\s+)?'
    r'(?:context[- ]only experiments|experiments\s+(?:only\s+)?(?:associated\s+)?'
    r'(?:solely|only)\s+(?:via|through)\s+(?:the\s+)?(?:genetic\s+)?context)\b', re.I,
)
_ONLY = re.compile(r'(?:只|仅|唯)\s*$|\b(?:only|solely)\s*$', re.I)
_EXCLUDE = re.compile(r'(?:不要|排除|不包括)\s*(?:列出|查找|查询)?\s*$|\b(?:exclude|excluding|without|not)\s*$', re.I)
_DISAVOWED_LOOKUP = re.compile(r'(?:不(?:是|用|需要)查|无需查|不查)[^。？！；\r\n]*')
_SENTENCE = re.compile(r'[^。？！?!；;\r\n]+')
_KINDS = ('direct-records', 'context-records')


@dataclass(frozen=True)
class AssociationIntent:
    tool: Literal['part_experiments', 'measurements'] | None
    kinds: tuple[str, ...]
    target_ids: frozenset[str]
    explicit_scope: bool
    clarification: str | None = None


def _association_text(message: str) -> str:
    question = without_format_examples(message)

    def keep_quoted_predicate(quote: re.Match[str]) -> str:
        label = quote[0][1:-1]
        if (any(pattern.fullmatch(label.strip()) for pattern in (_DIRECT, _CONTEXT, _SHARED_RELATION))
                and _RELATION_OBJECT.match(question, quote.end())
                and not _PART_NAME_INTRO.search(question, 0, quote.start())):
            return ' ' + label + ' '
        return ' ' * len(quote[0])

    return QUOTED_NAME.sub(keep_quoted_predicate, question)


def association_intent(message: str, *, assumed_part: bool = False) -> AssociationIntent | None:
    question = _association_text(message)
    question = _DISAVOWED_LOOKUP.sub('', question)
    direct = list(_DIRECT.finditer(question))
    context = list(_CONTEXT.finditer(question))
    shared_relation = _SHARED_RELATION.search(question)
    records = _RECORD_GRAIN.search(question) or _MEASUREMENT_FACTS.search(question)
    relation_words = direct or context or shared_relation
    experiment_list = (_EXPERIMENT_LIST_FOR_PART.search(question)
                       or (_EXPERIMENT.search(question) and (_ASSOCIATION.search(question) or relation_words)))
    if not (assumed_part or _PART.search(question)) or not (experiment_list or records or relation_words):
        return None

    positive = set(_KINDS) if shared_relation else set()
    excluded = set()
    exclusive = set()
    for kind, occurrences in zip(_KINDS, (direct, context), strict=True):
        for match in occurrences:
            prefix = question[:match.start()]
            if _EXCLUDE.search(prefix):
                excluded.add(kind)
            else:
                positive.add(kind)
                if _ONLY.search(prefix):
                    exclusive.add(kind)
    selected = (positive or set(_KINDS)) - excluded
    issue = None
    if not selected or positive & excluded or (exclusive and selected != exclusive) or len(exclusive) > 1:
        issue = 'association_scope'
    elif records and _RECORD_IN_EXPERIMENT_SET.search(question):
        issue = 'association_context_measurements'

    explicit_ids = frozenset(
        ref.id for clause in _SENTENCE.finditer(question)
        if _ASSOCIATION.search(clause[0]) or _RECORD_GRAIN.search(clause[0]) or _MEASUREMENT_FACTS.search(clause[0])
        or _EXPERIMENT_LIST_FOR_PART.search(clause[0])
        for ref, _ in numbered_mentions(clause[0]) if ref.type == 'part'
    )
    return AssociationIntent(
        'measurements' if records else 'part_experiments' if experiment_list else None,
        tuple(kind for kind in _KINDS if kind in selected), explicit_ids, bool(relation_words), issue,
    )


def association_errors(plan: QueryPlan, message: str) -> list[str]:
    action = plan.action
    if isinstance(action, DialogueAction):
        return []
    part_action = isinstance(action, ObjectAction) and action.target.type == 'part'
    intent = association_intent(message, assumed_part=part_action)
    if intent is None:
        return []
    if intent.clarification == 'association_scope':
        return ['The original relationship restrictions conflict. Ask which relationship scope to use.']
    if intent.clarification == 'association_context_measurements':
        return ['Ask whether to list only-context experiments, read one specified experiment, or read context-associated records.']
    expected_tool = intent.tool
    if (expected_tool and action.tool != expected_tool) or not part_action:
        return [f'The question requires {expected_tool or "a part association query"}. Keep the original part and output columns.']
    errors = []
    if expected_tool == 'part_experiments' and set(plan.presentation.columns) & {'recordId', 'measurementName', 'value', 'unit'}:
        errors.append('The original request is an experiment list. Keep only the requested list columns.')
    if intent.target_ids and (len(intent.target_ids) != 1 or action.target.id not in intent.target_ids):
        errors.append('Use the explicit part ID from the association request, not a part mentioned outside that request.')
    if len(set(action.relationshipKinds)) == len(action.relationshipKinds) and set(action.relationshipKinds) != set(intent.kinds):
        errors.append('The original association question requires action.relationshipKinds=' + ', '.join(intent.kinds) + '.')
    return errors
