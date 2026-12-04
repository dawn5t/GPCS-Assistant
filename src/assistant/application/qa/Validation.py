"""Check proposed parameters before performing any GPCS operation."""
import re
from decimal import Decimal, InvalidOperation
from typing import Literal
from assistant.application.query.QueryPlan import ObjectAction, SearchAction, MethodAction, CatalogAction, DialogueAction, QueryPlan
from assistant.application.qa.QueryIntent import (
    ENTITY, QUOTED_NAME, explicit_context_scope, numbered_mentions, has_named_target, record_reference_matches, typed_reference,
    excluded_object_mentions, literal_entity_name, postposed_target_names, requested_object_ids, without_format_examples,
)
from assistant.application.qa.ConditionFields import previous_condition, requested_removals
from assistant.application.qa.AssociationIntent import requests_record_listing, requests_record_rows
from assistant.application.qa.RecordProjection import matched_experiment_rows
from assistant.application.query.QueryPlan import CATALOG_FIELDS
from assistant.domain.Entities import public_fields_for
from assistant.domain.Vocabulary import HOST_GROUP_ALIASES, UNIT_ALIASES

SPECIES_ALIASES: dict[str, tuple[str, ...]] = {
    'Saccharomyces cerevisiae': ('酿酒酵母',),
    'Escherichia coli': ('大肠杆菌',),
}
_HOST_CLAUSE_END = re.compile(r'[，,。？！?!；;\r\n]|\band\b', re.I)
_HOST_CHANGE = re.compile(
    r'(?:宿主(?:标签)?|\b(?:change|replace|switch|set|swap)\s+(?:the\s+)?host(?:\s+label)?\b)'
    r'(?P<prefix>[^，,。？！?!；;\r\n]*?)(?:改为|改成|换成|换为|换到|换作|替换为|设为|设置为|\b(?:to|with)\b)', re.I,
)
_HOST_FROM = re.compile(r'^\s*(?:从|由|\bfrom\b)\s*', re.I)
_EXACT_TITLE = re.compile(
    r'(?:^|[，,。;；:：]\s*|请)(?:按|用|使用|只按)?(?:完整(?:的)?标题|标题(?:完全一致|精确匹配))|'
    r'\b(?:by|with|using|match)\s+(?:the\s+)?(?:exact|full)\s+title\b|'
    r'\b(?:find|look\s+up|search\s+for)\s+(?:the\s+)?(?:exact|full)\s+(?:method\s+)?title\b', re.I,
)
_EXPERIMENT_ROWS = re.compile(
    r'(?:^|[，,。；;？！?!.\n])\s*(?:请)?(?:哪些实验|(?:它们|这些记录)属于哪些实验|'
    r'(?:给|列出|返回|显示)[^，,。；;？！?!\n]*?实验编号|'
    r'(?:please\s+)?(?:which|list|return|show)\s+(?:all\s+)?(?:the\s+)?(?:experiments\b|experiment\s+IDs?\b))', re.I,
)
_EXPERIMENT_REGISTRATION = re.compile(
    r'实验\s*(?:的\s*)?登记\s*(?:的\s*)?方法|'
    r"\bexperiment(?:'s|’s)\s+registered\s+method\b|"
    r'\bmethod\s+registered\s+for\s+(?:(?:that|this|the)\s+)?experiment\b', re.I,
)
_SKIPPED_REGISTRATION = re.compile(r'不(?:要|必|用|查|需要)|无需|忽略|\b(?:do not|don\x27t|ignore|skip)\b', re.I)
_METHOD_STEPS = re.compile(r'步骤|操作流程|操作过程|\b(?:steps?|procedure|operations?)\b', re.I)
_METHOD_SUBJECT = re.compile(r'方法|\b(?:methods?|protocols?)\b', re.I)
_REGISTRATION_STATE = re.compile(
    r'(?:方法登记|登记(?:的)?方法)[^，。；！？]{0,28}(?:有(?:无)?条目|空(?:的|白)?|缺失)|'
    r'\bmethod[-\s]+registration(?:\s+(?:field|entry))?\s+(?:is\s+)?(?:populated|blank|empty|missing|present)\b', re.I,
)
_REGISTRATION_DISPLAY = re.compile(r'列名|表头|标题|用作|当作|\b(?:header|heading|caption|column\s+title)\b', re.I)
_RAW_METHOD_ID = re.compile(
    r'(?:(?:原始|原有|已保存的)\s*方法\s*(?:编号|ID)|\bmethodID\b|\b(?:raw|stored|saved)\s+method\s+ID\b)', re.I,
)
_DISPLAY_CLAUSE = re.compile(
    r'^\s*(?:请\s*)?(?:表头|列名|(?:把|将).{0,30}(?:叫做|标作|作为)(?:表头|列名)|'
    r'(?:(?:please\s+)?(?:name|label|call)\s+)?(?:the\s+)?(?:column|header|heading)\b)', re.I)
_STEP_EXCLUSION = re.compile(r'\b(?:no|without|omit)\b', re.I)
_CHOICE_SENTENCE_END = re.compile(r'[。；;？！!?\r\n]|\.(?=\s|$)')
_NAME_MATCH_CLAUSE_END = re.compile(
    rf'[，,]|(?:并(?:且)?|然后|再)(?=\s*(?:请\s*)?(?:实际\s*)?(?:查询|查找|检索|搜索))|{_CHOICE_SENTENCE_END.pattern}',
)
_PARTIAL_NAME_MATCH = re.compile(
    r'(?:名称|名字|标题)(?:中)?\s*(?:包含|含有?|包括)|'
    r'(?:包含|模糊|子串|前缀|后缀)\s*(?:匹配|查找|搜索)|'
    r'\b(?:names?|titles?|parts?)\s+(?:(?:that|which)\s+)?(?:contain(?:s|ing)?|include[sd]?|starts?\s+with|ends?\s+with)\b|'
    r'\b(?:partial|substring|prefix|suffix|fuzzy)\s+(?:match(?:ing)?|search)\b', re.I,
)
_EXCLUDED_MATCH_MODE = re.compile(
    r"(?:不要|不用|别|无需|请勿)\s*(?:按|用|采用)?\s*$|"
    r"\b(?:do\s+not|don['’]t|never)\s+(?:use\s+)?$", re.I,
)
_DUPLICATE_CONDITION = re.compile(
    r'(?:如果|若|假如|如有|仅当|只有)[^，,。；;？！!?\n]{0,24}(?:同名|重名|多[个条项]|不止一[个条项])|'
    r'\b(?:if|when|in\s+case)\s+(?:(?:there\s+(?:are|is)|you\s+(?:find|see|get))\s+)?'
    r'(?:duplicates?|more\s+than\s+one|(?:multiple|several)\s+(?:exact\s+)?(?:matches|matching|methods))\b', re.I)
_NAME_CHOICE_VERB_ZH = r'(?:选(?:择)?(?!择)|挑(?:选)?(?!选)|确认)(?!\s*(?:表头|列名|列格式|布局|格式))'
_CHOOSE_NAME = re.compile(
    rf'(?:让我|请我|等我|由我)\s*(?:先)?{_NAME_CHOICE_VERB_ZH}|(?:先问我|问我选)|'
    rf'我(?:有(?:目录)?编号(?:可以|可)|(?:会|再|可以)?(?:按|用)(?:目录)?编号)\s*{_NAME_CHOICE_VERB_ZH}|'
    r'(?:先|只)(?:列出?|展示|显示|给我?)\s*(?:同名)?候选(?:项|方法)?|'
    r"\b(?:(?:let|have)\s+me|(?:ask|wait\s+for)\s+me\s+to|i(?:['’]ll|\s+will))"
    r"\s+(?:choose|pick|select|confirm)\b(?!\s+(?:(?:a|the|my)\s+)?(?:columns?|headers?|format|layout)\b)|"
    r'\bi\s+can\s+(?:choose|pick|select)\s+(?:one\b|by\s+(?:method\s+)?(?:ID|number)\b)|'
    r"\bwait\s+for\s+my\s+(?:choice|selection|confirmation)\b|"
    r'\b(?:show|list|give)\s+(?:(?:me|the)\s+)*(?:candidates|choices|options)\b|'
    r"\bask\s+me\s+(?:which|what)\s+(?:one|id|method|match)\b", re.I,
)
_SKIP_NAME_CHOICE = re.compile(
    r"(?:不(?:要|用|必|需要)|别|无需|\b(?:do\s+not|don['’]t|never|no\s+need\s+to))\s*$", re.I,
)
_DECLINED_NAME_CHOICE = re.compile(
    rf'(?:不(?:要|用|必|需要)|别|无需)\s*(?:(?:由我|让我|等我|我|先)\s*)?{_NAME_CHOICE_VERB_ZH}|'
    r"\b(?:skip\s+(?:the\s+)?(?:selection|confirmation)|"
    r"(?:do\s+not|don['’]t|no\s+need\s+to)\s+(?:(?:ask|wait\s+for)\s+me\s+to\s+(?:choose|pick|select|confirm)|"
    r"wait\s+for\s+my\s+(?:choice|selection|confirmation)))\b",
    re.I,
)
_SINGLE_OPTION = re.compile(
    r'(?:即使|就算)\s*(?:只|仅)\s*有\s*(?:一|1)\s*(?:个|项|条)|'
    r'\beven\s+if\s+(?:there\s+is|there[\x27’]s|you\s+find|it\s+has)\s+'
    r'(?:(?:only|just)\s+one|a\s+single)\s+(?:match|result|option)\b', re.I,
)


def name_selection(question: str) -> Literal['required', 'on_duplicate'] | None:
    """Read a named object choice request and its stated confirmation condition."""
    wording = QUOTED_NAME.sub(' ', without_format_examples(question))
    choices = [choice for choice in _CHOOSE_NAME.finditer(wording)
               if not _SKIP_NAME_CHOICE.search(wording[:choice.start()])]
    if not choices:
        return None
    choice = choices[-1]
    if _DECLINED_NAME_CHOICE.search(wording, choice.end()):
        return None
    before = _CHOICE_SENTENCE_END.split(wording[:choice.start()])[-1]
    after = _CHOICE_SENTENCE_END.split(wording[choice.end():], maxsplit=1)[0]
    if not _SINGLE_OPTION.search(wording) and (_DUPLICATE_CONDITION.search(before) or _DUPLICATE_CONDITION.search(after)):
        return 'on_duplicate'
    return 'required'


def has_partial_name_match(question: str) -> bool:
    """Return True when wording positively requests partial/substring name matching."""
    query = without_format_examples(question)
    for clause in _NAME_MATCH_CLAUSE_END.split(QUOTED_NAME.sub(' ', query)):
        if _DISPLAY_CLAUSE.match(clause):
            continue
        if any(not _EXCLUDED_MATCH_MODE.search(clause[:match.start()])
               for match in _PARTIAL_NAME_MATCH.finditer(clause)):
            return True
    return False


def method_evidence_content(question: str) -> Literal['registration', 'steps'] | None:
    """Classify positive non-header method or steps subject in question."""
    wording = QUOTED_NAME.sub(' ', without_format_examples(question))
    clauses = [clause for clause in re.split(r'[，,。；;？！?!\n]|\.(?=\s|$)', wording)
               if not (_SKIPPED_REGISTRATION.search(clause) or _STEP_EXCLUSION.search(clause)
                       or _DISPLAY_CLAUSE.match(clause))]
    if any(_METHOD_STEPS.search(clause) for clause in clauses):
        return 'steps'
    if any(_METHOD_SUBJECT.search(clause) for clause in clauses):
        return 'registration'
    return None


def is_registration_state_question(question: str) -> bool:
    """Return True when wording asks method registration status rather than raw methodID."""
    wording = QUOTED_NAME.sub(' ', without_format_examples(question))
    clauses = [clause for clause in re.split(r'[，,。；;？！?!\n]|\.(?=\s|$)', wording) if not (
        _SKIPPED_REGISTRATION.search(clause) or _REGISTRATION_DISPLAY.search(clause) or _DISPLAY_CLAUSE.match(clause)
    )]
    return not any(_RAW_METHOD_ID.search(clause) for clause in clauses) and any(
        _REGISTRATION_STATE.search(clause) for clause in clauses
    )


def asks_experiment_registration(question: str) -> bool:
    """Return True when wording asks for an experiment's registered method."""
    wording = QUOTED_NAME.sub(' ', without_format_examples(question))
    return any(
        _EXPERIMENT_REGISTRATION.search(clause) and not _SKIPPED_REGISTRATION.search(clause)
        for clause in re.split(r'[。；;？！?!\n]|\.(?=\s|$)', wording)
    )


def requires_exact_title(message: str) -> bool:
    return bool(_EXACT_TITLE.search(QUOTED_NAME.sub(' ', without_format_examples(message))))


def normalize_hosts(plan: QueryPlan, message: str) -> None:
    """Canonicalize verified species names on this request-owned plan only."""
    if not isinstance(plan.action, SearchAction) or re.search(r'标签|label', message, re.I):
        return
    for host in plan.action.hosts:
        if host.match != 'exact':
            continue
        for canonical, aliases in SPECIES_ALIASES.items():
            if host.value in aliases:
                host.value = canonical
                break


def identifies_successful_task(question, previous, proposed) -> bool:
    """Require user evidence before switching a revision away from its failed task."""
    target = (previous.target if isinstance(previous, ObjectAction) and isinstance(proposed, ObjectAction)
              and previous.target == proposed.target else None)
    for clause in re.split(r'[,，。;；!?！？\n]', without_format_examples(question)):
        clause = re.split(r'表头|列名|标题|示例|\b(?:header|column label|caption|example)\b', clause, maxsplit=1, flags=re.I)[0]
        wording = QUOTED_NAME.sub(' ', clause)
        directive = re.match(r'^\s*(?:请(?:你)?|那就|现在|please\b)?\s*(?:回到|返回|换回|改查|重查|再(?:看|查)|'
                             r'继续|沿用|选择|(?:return|go back|switch)\s+to\b|resume\b|use\b|revisit\b|continue\b)', wording, re.I)
        if not directive or re.search(r"不[是要]|别(?:回|用|选|看)|\b(?:not|never|don't)\b", wording, re.I):
            continue
        operand = re.sub(r'^\s*(?:(?:the|my|our)\s+)?', '', clause[directive.end():], flags=re.I)
        if re.match(r'(?:上次|上一个|之前|先前|刚才|前面|最后一[次个])(?:曾经)?(?:查到|查出|成功|有结果)|'
                     r'成功(?:返回|完成|查到)?的(?:那[次个](?:查询|结果)|查询|结果)|'
                     r'\b(?:last|previous|earlier|first)\s+(?:successful|completed)\s+(?:query|search|request|result)|'
                     r'\b(?:query|search|request|one)\s+that\s+(?:worked|succeeded)\b', operand, re.I):
            return True
        if target and target.mode == 'id' and any(match.start() == 0 and ref.type == target.type and ref.id == target.id
                                                 for ref, match in numbered_mentions(operand)):
            return True
        if target and target.mode == 'name' and literal_entity_name(operand, target.value, target.type) and re.match(
            rf'(?:(?:{ENTITY})\s*)?["“‘「『]?{re.escape(target.value)}', operand, re.I
        ):
            return True
    return False


def requirement_error(requirement, plan):
    path=requirement.path
    if path.startswith(('target','hosts','conditions','resultRange')):
        path='action.'+path
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*|\[[0-9]+\])*',path):
        return f'Requirement path {path} must identify exactly one parameter.'
    allowed={'target':('action.target','action.tool','action.resultKind','action.term','action.searchIn','action.match','action.fields','action.content','action.recordId'),'filter':('action.relationshipKinds','action.hosts','action.conditions','action.removeConditions','action.recordId','action.sameRecord','action.combination','action.term','action.searchIn','action.match','action.field','action.value','action.operator','action.fields','action.content'),
             'range':('action.resultRange','action.resultKind','action.page'),'presentation':('presentation','action.fields')}
    if not any(path==prefix or path.startswith(prefix+'.') or path.startswith(prefix+'[') for prefix in allowed[requirement.role]):
        return f'Requirement role {requirement.role} disagrees with single parameter path {path}.'
    node=plan.model_dump()
    try:
        for part in re.findall(r'[A-Za-z_][A-Za-z0-9_]*|[0-9]+',path):
            node=node[int(part)] if isinstance(node,list) else node[part]
    except (KeyError,IndexError,TypeError,ValueError):
        return f'Requirement path {path} does not identify a planned parameter.'
    if node is None or node==[]:
        return f'Requirement path {path} maps to an empty parameter. Populate this parameter with the requested value; preserve the valid tool and target.'
    if requirement.role=='filter':
        values=[node] if not isinstance(node,(dict,list)) and path.endswith('.value') else [node.get('value')] if isinstance(node,dict) and 'value' in node else []
        for value in values:
            if value is not None and not supports_value(value,requirement.quote) and not (path.startswith('action.hosts') and any(alias in requirement.quote for alias in SPECIES_ALIASES.get(value,()))):
                return 'Filter requirement quote does not support its planned value.'
    return None


def supports_value(value, quote):
    if isinstance(value,(int,float)):
        for token in re.findall(r'(?<![\d.])[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?(?![\d.])',quote):
            try:
                if Decimal(token)==Decimal(str(value)): return True
            except InvalidOperation:
                continue
        return False
    return str(value).casefold() in quote.casefold()


def host_label_in(label: str, text: str) -> bool:
    if any(match[0][1:-1] == label for match in QUOTED_NAME.finditer(text)):
        return True
    unquoted = QUOTED_NAME.sub(' ', text)
    return re.search(r'(?<![A-Za-z0-9_.+/\-])' + re.escape(label) +
                     r'(?![A-Za-z0-9_+/\-]|\.(?=[A-Za-z0-9]))', unquoted) is not None


def host_change_operands(message: str) -> tuple[str | None, str | None]:
    wording = QUOTED_NAME.sub(lambda quote: ' ' * len(quote[0]), without_format_examples(message))
    change = _HOST_CHANGE.search(wording)
    if not change:
        return None, None
    boundary = _HOST_CLAUSE_END.search(wording, change.end())
    destination = message[change.end():boundary.start() if boundary else len(message)]
    prefix = message[change.start('prefix'):change.end('prefix')]
    marker = _HOST_FROM.match(prefix)
    return prefix[marker.end():] if marker else None, destination


def filter_evidence(plan, path, value, unit=None, aliases=(), *, within=None):
    requirements=[]
    for item in plan.requirements:
        mapped=item.path if item.path.startswith('action.') else 'action.'+item.path
        if item.role=='filter' and (mapped==path or mapped.startswith(path+'.') or mapped==path.rsplit('[',1)[0]):
            requirements.append(item)
    for item in requirements:
        if within is not None and not (
            item.quote in within and any(host_label_in(option, within) and host_label_in(option, item.quote)
                                         for option in (str(value), *aliases))
        ):
            continue
        if not supports_value(value,item.quote) and not any(alias in item.quote for alias in aliases): continue
        if unit is not None and not supports_value(unit,item.quote):
            if not any(word in item.quote for word in UNIT_ALIASES.get(unit, ())): continue
        return True
    return False


def _validate_requirements(
    plan: QueryPlan,
    message: str,
    repair_fields: set[str],
    waiting_for: Literal['target', 'condition'] | None,
    errors: list[str],
) -> None:
    if plan.unresolvedRequirements and not isinstance(plan.action, DialogueAction) and waiting_for is None:
        errors.append('Unresolved requirements: ' + '; '.join(plan.unresolvedRequirements))
    for requirement in plan.requirements:
        if not requirement.quote or requirement.quote not in message:
            errors.append('Requirement quote must occur verbatim in the question.')
        if not isinstance(plan.action, DialogueAction):
            if error := requirement_error(requirement, plan):
                if requirement.role == 'presentation' and requirement.path in ('presentation.columns', 'presentation.sourcePlacement'):
                    repair_fields.add(requirement.path)
                if (isinstance(plan.action, MethodAction) and plan.action.searchIn == 'title'
                        and requirement.path == 'action.match' and requirement.role == 'presentation'):
                    repair_fields.add('action.match')
                    errors.append('Keep the method title and match mode. Bind the matching instruction to action.match as filter evidence.')
                errors.append(error)


def _validate_object_action(
    plan: QueryPlan,
    action: ObjectAction,
    message: str,
    previous_action: ObjectAction | SearchAction | MethodAction | CatalogAction | DialogueAction | None,
    supplied_target: bool,
    repair_fields: set[str],
    errors: list[str],
) -> None:
    target = action.target
    scope = explicit_context_scope(message)
    target_evidence = tuple(
        item.quote for item in plan.requirements
        if item.role == 'target' and item.path.removeprefix('action.') in ('target', 'target.id')
    )
    reference_kind = target.type if target.mode == 'reference' and scope is None else None
    mentions = numbered_mentions(message, target_evidence=target_evidence, reference_kind=reference_kind)
    if scope and len(mentions) == len(excluded_object_mentions(mentions)):
        mentions = []
    previous_object = previous_action if isinstance(previous_action, ObjectAction) else None
    retained_target = bool(
        previous_object and target == previous_object.target and not mentions
        and not has_named_target(message) and not explicit_context_scope(message)
    )
    if target.mode == 'id':
        if not target.id or not target.id.isdigit() or int(target.id) < 1:
            errors.append('Target ID must be positive.')
        identities = requested_object_ids(mentions, target.type)
        if len(identities) > 1 and not supplied_target:
            repair_fields.add('action.target')
            errors.append('This operation reads one object. Resolve the conflicting IDs of the same type.')
        elif not (supplied_target or retained_target) and target.id not in identities:
            repair_fields.add('action.target')
            errors.append('Explicit typed ID must be present in question; page references use reference mode.')
    elif target.mode == 'name':
        named_targets = postposed_target_names(message)
        if (not target.value or (not supplied_target and not literal_entity_name(message, target.value, target.type))
                or (named_targets and named_targets != {(target.type, target.value)})
                or re.search(r'请列|附来源|列成表|please list', target.value, re.I)):
            repair_fields.add('action.target')
            errors.append('Target name must be a literal entity name, not output instructions.')
    elif target.reference is None:
        errors.append('Reference mode requires a reference.')
    if action.tool == 'part_experiments' and target.type != 'part':
        errors.append('Part required.')
    if action.tool == 'measurements' and target.type == 'part' and (
        not action.relationshipKinds or len(action.relationshipKinds) != len(set(action.relationshipKinds))
    ):
        errors.append('Part measurements require nonempty, distinct relationshipKinds; retain the requested relationship filter.')
    if action.tool in ('record_measurements', 'experiment_method') and target.type != 'experiment':
        errors.append('Experiment required.')
    if action.tool == 'record_measurements' or action.recordId is not None:
        retained = (
            previous_object and previous_object.recordId is not None
            and (target == previous_object.target or target.reference == 'previous')
            and action.recordId in (None, previous_object.recordId)
        )
        record_evidence = tuple(
            item.quote for item in plan.requirements
            if item.path == 'action.recordId' and item.role in ('target', 'filter')
        )
        if not retained and (not action.recordId or not record_reference_matches(message, action.recordId, target.id, record_evidence)):
            repair_fields.add('action.recordId')
            errors.append('Copy the full record ID verbatim and use the experiment to which the original question attaches that record.')
    allowed_fields = (
        ('recordId', 'measurementName', 'value', 'unit', 'source')
        if action.tool == 'record_measurements'
        else public_fields_for(target.type)
    )
    if action.fields and any(name not in allowed_fields for name in action.fields):
        repair_fields.add('action.fields')
        errors.append('Unsupported object field. Valid fields for ' + target.type + ': ' + ', '.join(allowed_fields) + '.')
    if mentions and target.mode == 'reference':
        repair_fields.add('action.target')
        errors.append('Use the explicit typed object identifier rather than a page reference.')
    if target.mode == 'reference' and has_named_target(message):
        repair_fields.add('action.target')
        errors.append('The question explicitly names an object. Use that literal name with target mode=name, not the page or previous object.')
    reference = typed_reference(message)
    if (reference or scope) and not mentions and not has_named_target(message) and (
        target.mode != 'reference' or (reference and target.type != reference.type)
        or (scope and target.reference != scope)
    ):
        repair_fields.add('action.target')
        errors.append('Use the referenced object type and scope explicitly stated by the user.')
    if action.tool == 'record_measurements' and target.mode == 'name' and target.match != 'exact':
        repair_fields.add('action.target')
        errors.append('Record lookup requires an exact experiment name, ID or reference.')


def _validate_search_action(
    plan: QueryPlan,
    action: SearchAction,
    message: str,
    previous_search: SearchAction | None,
    waiting_for: Literal['target', 'condition'] | None,
    repair_fields: set[str],
    errors: list[str],
) -> None:
    removed_fields = requested_removals(message, previous_search)
    identified: set[int] = set()
    for index, field in enumerate(action.removeConditions):
        indexes = {
            idx for item in plan.requirements
            if item.role == 'filter' and item.path == f'action.removeConditions[{index}]'
            for idx in requested_removals(item.quote, previous_search) & removed_fields
            if previous_search.conditions[idx].field.casefold() == field.casefold()
        }
        if len(indexes) != 1 or identified.intersection(indexes):
            errors.append('Remove a condition only when the user explicitly removes this verified filter.')
        identified.update(indexes)
    if identified != removed_fields:
        errors.append('Apply each requested removal to the verified query or ask which condition to remove.')
    _, destination = host_change_operands(message) if previous_search else (None, None)
    if destination is not None and not action.hosts:
        errors.append('The user asked to change the host. Supply the new host or ask for it.')
    if not (action.hosts or action.conditions or previous_search or waiting_for == 'condition'):
        errors.append('At least one filter is required.')
    if action.combination != 'and' or not action.sameRecord:
        errors.append('Only AND on the same record is supported.')
    wording = QUOTED_NAME.sub(' ', message)
    if action.resultKind != 'experiments':
        if (not requests_record_listing(wording)
                and (matched_experiment_rows(wording) or (_EXPERIMENT_ROWS.search(wording) and not requests_record_rows(wording)))):
            repair_fields.add('action.resultKind')
        errors.append('experiment_search returns experiments. If records only constrain the search, cite the requested experiments and set action.resultKind to experiments.')
    elif requests_record_listing(wording):
        errors.append('A request for individual records cannot be satisfied with experiment rows. Requested columns do not change the result kind.')
    for index, host in enumerate(action.hosts):
        aliases = () if re.search(r'标签|label', message, re.I) else SPECIES_ALIASES.get(host.value, ())
        if not filter_evidence(plan, f'action.hosts[{index}]', host.value, aliases=aliases, within=destination):
            errors.append(f'action.hosts[{index}] requires a filter requirement quoting its exact requested value.')
        if host.match == 'exact' and not any(host_label_in(label, message) for label in (host.value, *aliases)):
            errors.append('The full host label lacks question evidence.')
    if any(host.match == 'group' and host.value.casefold() not in HOST_GROUP_ALIASES for host in action.hosts):
        errors.append('Unknown host group.')
    for condition in action.conditions:
        if condition.op not in ('eq', 'contains') and not isinstance(condition.value, (float, int)):
            errors.append('Numeric comparison requires a numeric value.')
        if condition.field.casefold() in ('temperature', 'time') and isinstance(condition.value, (float, int)) and not condition.unit:
            prior = previous_condition(condition, previous_search)
            if prior is None or not prior.unit:
                errors.append('Specify the unit of a numeric time or temperature filter.')


def _validate_method_action(
    action: MethodAction,
    message: str,
    previous_action: ObjectAction | SearchAction | MethodAction | CatalogAction | DialogueAction | None,
    repair_fields: set[str],
    errors: list[str],
) -> None:
    if action.term not in message and action != previous_action:
        errors.append('Search term must occur in question.')
    if action.searchIn == 'title' and action.match != 'exact' and requires_exact_title(message):
        repair_fields.add('action.match')
        errors.append('The user requested the full title. Set action.match to exact and preserve the title.')
    if action.searchIn == 'body' and action.match == 'exact':
        errors.append('Exact method-body matching is not supported; ask for clarification rather than changing it to contains.')


def _validate_catalog_action(
    action: CatalogAction,
    message: str,
    previous_action: ObjectAction | SearchAction | MethodAction | CatalogAction | DialogueAction | None,
    errors: list[str],
) -> None:
    if action.value not in message and action != previous_action:
        errors.append('Catalog value lacks question evidence.')
    if action.field not in CATALOG_FIELDS[action.kind] or re.search(r'[,=<>@#\x00-\x1f]', action.value):
        errors.append('Unsupported catalog filter.')


def validate_plan(plan: QueryPlan, message: str, *, repair_fields: set[str],
                  previous_action: ObjectAction | SearchAction | MethodAction | CatalogAction | DialogueAction | None = None,
                  supplied_target: bool = False, waiting_for: Literal['target', 'condition'] | None = None) -> list[str]:
    previous_search = previous_action if isinstance(previous_action, SearchAction) else None
    errors: list[str] = []
    # Check verbatim requirement quotes against the raw question before stripping format examples.
    _validate_requirements(plan, message, repair_fields, waiting_for, errors)
    cleaned = without_format_examples(message)
    action = plan.action
    if isinstance(action, ObjectAction):
        _validate_object_action(plan, action, cleaned, previous_action, supplied_target, repair_fields, errors)
    if isinstance(action, SearchAction):
        _validate_search_action(plan, action, cleaned, previous_search, waiting_for, repair_fields, errors)
    if isinstance(action, MethodAction):
        _validate_method_action(action, cleaned, previous_action, repair_fields, errors)
    if isinstance(action, CatalogAction):
        _validate_catalog_action(action, cleaned, previous_action, errors)
    return errors


def resolve_reference(target,page,current):
    if target.mode=='id': return {'type':target.type,'id':target.id}
    if target.mode!='reference': return None
    obj=page if target.reference=='page' else current if target.reference=='previous' else (page or current)
    identity_fields=('type','id','experimentId','sampleId')
    if target.reference=='demonstrative' and page and current and any(page.get(field)!=current.get(field) for field in identity_fields): return None
    return obj if obj and obj['type']==target.type else None
