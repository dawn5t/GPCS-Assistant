"""Ground and guard single-object lookups, method queries, and object-level revisions."""
from dataclasses import dataclass
import re
from typing import Literal

from assistant.application.qa.ActionGuard import (
    AFTER_TABLE, BOTH, ClarifyTask, DialogueReply, ExecutePlan, GuardOutcome, RetryFeedback, SwitchToNew,
    check_scope_and_grain, has_scope_intent, is_readonly_or_external, part_read, references_context_any_kind,
    requests_complete,
)
from assistant.application.qa.AssociationIntent import association_intent
from assistant.application.qa.QueryIntent import (
    ENTITY, ID_WIDTH, QUOTED_NAME, display_operand, entity_kind, excluded_object_mentions,
    explicit_context_scope, failed_request_target, has_named_target, literal_entity_name,
    literal_experiment_title, numbered_mentions, postposed_target_names, record_reference_matches,
    requested_object_ids, short_context_scope, standalone_target, strip_inline_examples,
    typed_reference, without_format_examples,
)
from assistant.application.qa import RecordGuard
from assistant.application.qa.RecordProjection import record_projection
from assistant.application.qa.Validation import (
    has_partial_name_match, identifies_successful_task, is_registration_state_question,
    method_evidence_content, requires_exact_title, resolve_reference,
)
from assistant.application.query.QueryPlan import (
    DialogueAction, ObjectAction, PlannedQuery, QueryPlan, SessionObject, Target, TargetKind, V2Proposal,
)
from assistant.domain.Entities import public_fields_for


@dataclass(frozen=True)
class PendingObjectState:
    question: str
    missing: Literal['target']
    target: TargetKind | None
    plan: QueryPlan | None
    page: SessionObject | None = None
    previous: SessionObject | None = None
    failed_target: Target | Literal['ambiguous'] | None = None


_CLAUSE_END = re.compile(r'[，,。；;！？!?\n]|\.(?=\s|$)')
_OUTPUT_INSTR_IN_NAME = re.compile(r'请列|附来源|列成表|please\s+list', re.I)
_ENTITY_PREFIX = re.compile(
    rf'(?P<kind>{ENTITY})\s*(?:(?:的\s*)?(?:名称|名字|标题|名为|叫|叫做|named|called|titled|with\s+name)\s*[:：]?)?\s*$',
    re.I,
)
_LOCAL_NEG = re.compile(
    r'不是|不对|不要|别|不用|无需|排除|并非|忽略|跳过|'
    r"\b(?:not|never|no|exclude\w*|except|skip|ignore|(?:don|doesn|didn|isn|aren|won)['’]t|do\s+not)\b",
    re.I,
)
_POSTPOSED_NEG = re.compile(
    r'^\s*[」』”"》’\'`]?\s*(?:不是|不对|不要|排除|除外|以外|'
    r"\b(?:is\s+not|isn['’]t|was\s+not|wasn['’]t|excluded)\b)",
    re.I,
)
_BARE_PRONOUN = re.compile(
    r'它|这(?:个|项)|那(?:个|项)|\b(?:its?|this|that)\b',
    re.I,
)
_CHOOSE_SAMPLE_CUE = re.compile(
    r'哪(?:一个|个)?样本|有哪些样本|选择(?:一个)?样本|\b(?:which|what)\s+samples?\b',
    re.I,
)
_CHOOSE_EXPERIMENT_CUE = re.compile(
    r'哪(?:一个|个)?(?:关联)?实验|选择(?:一个)?实验|\b(?:which|what)\s+(?:associated\s+)?experiment\b',
    re.I,
)
_SEGMENT_CUE = re.compile(
    r'第\s*[0-9一二三四五六七八九十]+\s*[段页]|\b(?:segment|part|chunk|page)\s*[0-9]+\b',
    re.I,
)
_ALL_MEASUREMENTS_CUE = re.compile(
    r'(?:全部|所有|完整)(?:的)?(?:测量|记录)|\b(?:all|every)\s+(?:the\s+)?(?:measurements?|records?)\b',
    re.I,
)
_SINGLE_RECORD_VALUE_CUE = re.compile(
    r'(?:原(?:始)?值|保存的值|数值|单位|测量(?:名称|名|项))|'
    r'\b(?:saved\s+value|raw\s+value|exact\s+reading|value\s+and\s+unit|unit)\b',
    re.I,
)
_OPAQUE_RECORD_ID = re.compile(r'(?<![A-Za-z0-9_.|+/-])([A-Za-z0-9]+(?:[_|.-][A-Za-z0-9_-]+)+)(?![A-Za-z0-9_|+/-])')
_NEW_TOPIC_SIGNAL = re.compile(
    r'^\s*(?:算了|换(?:个|一个)?(?:问题|话题|题)|先不查(?:这|那)|另查|(?:请)?改查|'
    r'(?:never\s+mind|forget\s+that|new\s+(?:question|task)|different\s+question|switch\s+to|instead\s+(?:check|look))\b)',
    re.I,
)
_NON_TARGET_UNRESOLVED = re.compile(
    r'action\.(?:conditions|hosts|fields|relationshipKinds|resultRange)|'
    r'筛选|条件|宿主|单位|只读|写入|不支持|'
    r'\b(?:condition|host|unit|filter|write|readonly|unsupported)\b',
    re.I,
)
_AFTER_TABLE = AFTER_TABLE
_ID_NAME_COLUMNS = re.compile(r'(?:给|列出|显示|只列|只要)\s*(?:实验)?(?:编号|ID)\s*(?:和|、|及)\s*(?:实验)?名称(?=[，,。；;]|$)', re.I)
_EXPERIMENT_COLUMNS = {
    '名字': 'name', '名称': 'name', 'name': 'name', 'names': 'name',
    '编号': 'experimentId', 'id': 'experimentId', 'ids': 'experimentId',
    '来源': 'source', '链接': 'source', 'source': 'source', 'sources': 'source', 'links': 'source',
}
_SINGLE_COLUMN = re.compile(
    r'(?:(?:我)?只(?:看|要|列出|显示|给我)|(?:just|only)\s+(?:the\s+)?)?'
    r'(?:实验|experiments?\s+)?(' + '|'.join(_EXPERIMENT_COLUMNS) + r')'
    r'(?:(?:给我)?(?:就行|即可|就好)|\s+only)?',
    re.I,
)
_REPLY_PUNCTUATION = ' \t\r\n.。，、?!？！'
_PRESENTATION_EDIT_CUE = re.compile(
    r'列|表格|表后|来源|出处|链接|简短|简洁|只要|只看|只列|改成表|列表|'
    r'\b(?:columns?|table|brief|sources?|links?|after\s+(?:the\s+)?table|only\s+(?:the\s+)?(?:ids?|names?))\b',
    re.I,
)
_OBJECT_REVISION_CUE = re.compile(
    r'照旧|不变|保持|沿用|保留|刚才|上一轮|上次|改为|改成|换(?:成|看|查|为)|改看|再看|'
    r'步骤|操作流程|原文|字段|只看|只要|表(?:格|后)|'
    r'\b(?:same|previous|keep|retain|instead|switch|change|steps?|procedure|table|columns?|only|just)\b',
    re.I,
)
_ENTITY_KIND_WORDS: dict[TargetKind, re.Pattern[str]] = {
    'part': re.compile(r'元件|\bparts?\b', re.I),
    'experiment': re.compile(r'实验(?:数据集)?|\bexperiments?\b', re.I),
    'method': re.compile(r'(?:实验)?方法|\bmethods?\b', re.I),
    'context': re.compile(r'(?:遗传|生物)背景|\bcontexts?\b', re.I),
    'calibration': re.compile(r'校准|\bcalibrations?\b', re.I),
    'sample': re.compile(r'样本|\bsamples?\b', re.I),
}
_RECORD_REQUEST_HINT = re.compile(
    r'(?:测量)?记录|\b(?:measurement\s+)?(?:record|row)\b',
    re.I,
)
_NON_RECORD_OTHER_TOOL = re.compile(
    r'登记(?:的)?方法|方法(?:步骤|原文|详情|标题)|关联(?:的)?实验|用在哪些实验|哪些实验(?:用到|使用|关联)|'
    r'宿主(?:是|为|等于|标签)|培养基|筛(?:选)?实验|搜索方法|'
    r'\b(?:registered\s+method|method\s+(?:steps|title|body)|which\s+experiments?\s+(?:used|use|have)|'
    r'associated\s+experiments?|host\s+(?:is|label)|medium|filter\s+experiments?)\b',
    re.I,
)


def object_read(proposal: V2Proposal) -> bool:
    """Return True for non-part, non-record ObjectAction reads."""
    action = proposal.action
    if not isinstance(action, ObjectAction):
        return False
    if action.tool == 'record_measurements':
        return False
    if action.tool in ('part_experiments', 'measurements') and action.target.type == 'part':
        return False
    return action.tool in ('experiment_method', 'object_details', 'measurements')


def any_object_read(proposal: V2Proposal) -> bool:
    return isinstance(proposal.action, ObjectAction) and proposal.action.tool != 'record_measurements'


def _mentions_entity_kind(message: str, kind: TargetKind) -> bool:
    wording = QUOTED_NAME.sub(' ', without_format_examples(message))
    pattern = _ENTITY_KIND_WORDS.get(kind)
    return bool(pattern and pattern.search(wording))


def _clause_bounds(text: str, pos: int) -> tuple[int, int]:
    masked = QUOTED_NAME.sub(lambda m: ' ' * len(m[0]), text)
    start = 0
    for sep in _CLAUSE_END.finditer(masked):
        if sep.end() <= pos:
            start = sep.end()
        else:
            return start, sep.start()
    return start, len(text)


_CONTRAST_RESET = re.compile(r'而是|但是?|不过|\b(?:rather|instead|but)\b', re.I)
_OVERVIEW_RESET_CUE = re.compile(r'概览|全部信息|基本信息|\b(?:overview|all\s+details|summary)\b', re.I)
OBJECT_DETAILS_EXPLICIT = re.compile(
    r'详情|基本信息|概览|简介|全部信息|字段|'
    r'\b(?:details?|overview|summary|info(?:rmation)?|fields?)\b',
    re.I,
)


def _after_contrast(prefix: str) -> str:
    matches = list(_CONTRAST_RESET.finditer(prefix))
    return prefix[matches[-1].end():] if matches else prefix


def _positive_named_occurrence(wording: str, name: str, kind: TargetKind) -> bool:
    """Verify literal name occurs positively, non-header, and with compatible entity type."""
    if not name or not name.strip() or _OUTPUT_INSTR_IN_NAME.search(name):
        return False
    masked = QUOTED_NAME.sub(lambda m: ' ' * len(m[0]), wording)

    # First check quoted exact occurrences.
    quoted_hits = [m for m in QUOTED_NAME.finditer(wording) if m[0][1:-1] == name]
    if quoted_hits:
        for hit in quoted_hits:
            c_start, c_end = _clause_bounds(wording, hit.start())
            prefix = _after_contrast(masked[c_start:hit.start()])
            suffix = masked[hit.end():c_end]
            if display_operand(prefix, suffix):
                continue
            if _LOCAL_NEG.search(prefix) or _POSTPOSED_NEG.match(suffix):
                continue
            typed = _ENTITY_PREFIX.search(prefix)
            if typed and entity_kind(typed['kind']) != kind:
                continue
            return True
        return False

    # Otherwise verify unquoted occurrence via literal_entity_name + local polarity & display checks.
    if not literal_entity_name(wording, name, kind):
        return False
    for hit in re.finditer(re.escape(name), wording):
        c_start, c_end = _clause_bounds(wording, hit.start())
        prefix = _after_contrast(wording[c_start:hit.start()])
        suffix = wording[hit.end():c_end]
        if display_operand(prefix, suffix):
            continue
        if _LOCAL_NEG.search(prefix) or _POSTPOSED_NEG.match(suffix):
            continue
        typed = _ENTITY_PREFIX.search(prefix)
        if typed and entity_kind(typed['kind']) != kind:
            continue
        return True
    return False


def _only_missing_target_unresolved(unresolved: list[str], kind: TargetKind) -> bool:
    if not unresolved:
        return True
    for item in unresolved:
        if _NON_TARGET_UNRESOLVED.search(item):
            return False
    return True


def _clean_plan(proposal: V2Proposal) -> QueryPlan:
    cleaned = proposal.model_copy(deep=True).query_plan()
    cleaned.unresolvedRequirements = []
    return cleaned


def _target_quotes(proposal: V2Proposal) -> tuple[str, ...]:
    quotes = [
        item.quote for item in proposal.requirements
        if item.role == 'target' and item.path.removeprefix('action.') in ('target', 'target.id')
    ]
    if proposal.targetQuote:
        quotes.insert(0, proposal.targetQuote)
    return tuple(quotes)


def _verify_target(
    proposal: V2Proposal,
    message: str,
    wording: str,
    page: SessionObject | None,
    previous: SessionObject | None,
    *,
    failed_request=None,
    failed_plan: PlannedQuery | None = None,
    allow_implicit_previous: bool = False,
) -> tuple[Target | None, SessionObject | None, GuardOutcome | None]:
    """Bind and validate ObjectAction.target without mutating proposal; returns (normalized_target, bound_target, early_outcome)."""
    action = proposal.action
    assert isinstance(action, ObjectAction)
    target = action.target.model_copy(deep=True)
    quotes = _target_quotes(proposal)
    if proposal.targetQuote and proposal.targetQuote not in without_format_examples(message):
        return None, None, RetryFeedback(
            {'target': 'The proposed target anchor does not occur in the current request.'},
            unlock=frozenset({'target'}),
        )

    if target.mode == 'id':
        if target.type == 'sample':
            return None, None, RetryFeedback(
                {'target': 'Sample targets cannot use numeric mode=id; use a reference or candidate.'},
                unlock=frozenset({'target'}),
            )
        mentions = numbered_mentions(wording, target_evidence=quotes, request_kind=target.type)
        ids = requested_object_ids(mentions, target.type)
        if len(ids) > 1:
            return None, None, RetryFeedback(
                {'target': 'This operation reads one object. Resolve the conflicting IDs of the same type.'},
                unlock=frozenset({'target'}),
            )
        if target.id not in ids:
            all_mentions = numbered_mentions(wording, target_evidence=quotes)
            other_entity_mentions = [
                (r, m) for r, m in all_mentions
                if r.type != target.type and not excluded_object_mentions([(r, m)])
            ]
            if (not ids and not other_entity_mentions and not has_named_target(wording)
                    and previous is not None and previous['type'] == target.type
                    and previous['id'] == target.id
                    and not any(item.type == previous['type'] and item.id == previous['id']
                                for item in excluded_object_mentions(mentions))):
                ctx_scope = explicit_context_scope(wording)
                ref = typed_reference(wording)
                page_conflicts = bool(page and page['type'] == previous['type'] and page['id'] != previous['id'])
                plain = QUOTED_NAME.sub(' ', wording)
                if (ctx_scope == 'previous' and (ref is None or ref.type == target.type)) or (
                    ctx_scope is None
                    and not page_conflicts
                    and (
                        (ref is not None and ref.type == target.type and ref.reference != 'page')
                        or (ref is None and bool(_BARE_PRONOUN.search(plain)))
                    )
                ):
                    return Target(mode='reference', type=target.type, reference='previous'), previous, None
            return None, None, RetryFeedback(
                {'target': 'Bind the explicit typed object ID from the request; ignore narrative mentions, examples, labels and excluded IDs.'},
                unlock=frozenset({'target'}),
            )
        return target, {'type': target.type, 'id': target.id}, None

    if target.mode == 'name':
        if target.type == 'sample':
            return None, None, RetryFeedback(
                {'target': 'Sample targets cannot use directory mode=name; use reference or candidate.'},
                unlock=frozenset({'target'}),
            )
        mentions = numbered_mentions(wording, target_evidence=quotes, request_kind=target.type)
        ids = requested_object_ids(mentions, target.type)
        if ids:
            return None, None, RetryFeedback(
                {'target': 'An explicit typed ID is present in the request; use mode=id instead of mode=name.'},
                unlock=frozenset({'target'}),
            )
        named_targets = postposed_target_names(wording)
        if named_targets and named_targets != {(target.type, target.value)}:
            return None, None, RetryFeedback(
                {'target': 'Bind the explicitly named target entity rather than another label.'},
                unlock=frozenset({'target'}),
            )
        if not _positive_named_occurrence(wording, target.value or '', target.type):
            return None, None, RetryFeedback(
                {'target': 'Target name must be a positive literal entity name from the request, not output instructions or headers.'},
                unlock=frozenset({'target'}),
            )
        exact_title = requires_exact_title(wording)
        if target.type == 'method' and exact_title:
            target.match = 'exact'
        partial_requested = has_partial_name_match(wording)
        if target.match == 'contains' and not partial_requested:
            return None, None, RetryFeedback(
                {'target': 'Use match=exact unless the request positively asks for a partial/contains name search.'},
                unlock=frozenset({'target'}),
            )
        if target.match == 'exact' and partial_requested and not exact_title:
            return None, None, RetryFeedback(
                {'target': 'The request asks for partial/contains name matching; set target.match to contains.'},
                unlock=frozenset({'target'}),
            )
        return target, None, None

    # mode == 'reference'
    scope = explicit_context_scope(wording)
    request_kind = target.type if scope is None else None
    mentions = numbered_mentions(wording, target_evidence=quotes, request_kind=request_kind)
    if scope and len(mentions) == len(excluded_object_mentions(mentions)):
        mentions = []
    ids = requested_object_ids(mentions, target.type)
    confirms_ref = False
    if ids:
        bound = resolve_reference(target, page, previous) if target.reference in ('page', 'previous') else None
        confirms_ref = bool(bound is not None and scope == target.reference and ids == {bound['id']})
        if not confirms_ref:
            return None, None, RetryFeedback(
                {'target': 'Use the explicit typed object ID in the request rather than a page or previous reference.'},
                unlock=frozenset({'target'}),
            )
    if has_named_target(wording) and not confirms_ref:
        return None, None, RetryFeedback(
            {'target': 'The request explicitly names an object; use mode=name with its literal name.'},
            unlock=frozenset({'target'}),
        )
    ref = typed_reference(wording)
    if ref and ref.type != target.type:
        return None, None, RetryFeedback(
            {'target': 'Use the referenced object type explicitly stated by the user.'},
            unlock=frozenset({'target'}),
        )
    if scope and target.reference not in ('demonstrative', scope):
        return None, None, RetryFeedback(
            {'target': 'Bind the reference to the page or previous scope explicitly stated by the user.'},
            unlock=frozenset({'target'}),
        )
    if ref and ref.type == target.type and scope is None:
        target.reference = ref.reference

    cleaned = _clean_plan(proposal)
    cleaned.action.target = target.model_copy(deep=True)
    plain = QUOTED_NAME.sub(' ', wording)
    has_pronoun = bool(_BARE_PRONOUN.search(plain))

    # Disambiguate against a conflicting failed request target when on a matching page.
    if (page and target.type == page['type'] and failed_request is not None
            and scope is None and (target.reference == 'demonstrative' or has_pronoun)):
        prior_target = (
            failed_plan.plan.action.target
            if failed_plan and isinstance(failed_plan.plan.action, ObjectAction)
            else None
        )
        explicit_draft = bool(
            (prior_target and prior_target.type == target.type and prior_target.mode in ('id', 'name'))
            or (explicit_context_scope(failed_request.message) is None
                and _mentions_entity_kind(failed_request.message, target.type))
        )
        alternative = failed_request_target(failed_request.message, target.type, explicit_draft=explicit_draft)
        if alternative and (alternative == 'ambiguous' or alternative.id != page['id']):
            return None, None, ClarifyTask(
                message, 'target', target.type, plan=cleaned, failed_target=alternative,
            )

    # Disambiguate when page and previous have the same type with distinct IDs.
    if (page and previous and page['type'] == previous['type'] == target.type
            and page['id'] != previous['id'] and scope is None
            and not (allow_implicit_previous and target.reference == 'previous' and not has_pronoun)
            and (target.reference == 'demonstrative' or has_pronoun)):
        return None, None, ClarifyTask(message, 'target', target.type, plan=cleaned, previous=previous)

    obj = resolve_reference(target, page, previous)
    if obj and any(item.type == obj['type'] and item.id == obj['id'] for item in excluded_object_mentions(mentions)):
        return None, None, ClarifyTask(message, 'target', target.type)
    if obj is None:
        if not _only_missing_target_unresolved(proposal.unresolvedRequirements, target.type):
            return None, None, RetryFeedback(
                {'unresolvedRequirements': 'Resolve non-target unresolved requirements before asking for the target.'},
                unlock=frozenset({'unresolvedRequirements'}),
            )
        return None, None, ClarifyTask(message, 'target', target.type, plan=cleaned)
    return target, obj, None


def _apply_part_presentation_edit(merged: QueryPlan, proposal: V2Proposal, message: str, base: QueryPlan) -> None:
    """Inherit base presentation on part_experiments revisions unless explicitly edited."""
    wording = QUOTED_NAME.sub(' ', without_format_examples(message))
    single = _SINGLE_COLUMN.fullmatch(wording.strip(_REPLY_PUNCTUATION))
    if single:
        merged.presentation = base.presentation.model_copy(deep=True)
        merged.presentation.columns = [_EXPERIMENT_COLUMNS[single[1].casefold()]]
        return
    if _ID_NAME_COLUMNS.search(wording):
        merged.presentation = base.presentation.model_copy(deep=True)
        merged.presentation.columns = ['experimentId', 'name']
        if _AFTER_TABLE.search(wording):
            merged.presentation.sourcePlacement = 'afterTable'
        return
    if _PRESENTATION_EDIT_CUE.search(wording):
        display = base.presentation.model_copy(deep=True)
        if proposal.presentation.columns:
            display.columns = list(proposal.presentation.columns)
        if proposal.presentation.format != 'default':
            display.format = proposal.presentation.format
        if _AFTER_TABLE.search(wording) or proposal.presentation.sourcePlacement == 'afterTable':
            display.sourcePlacement = 'afterTable'
        merged.presentation = display
    else:
        merged.presentation = base.presentation.model_copy(deep=True)


def check_object_new(
    proposal: V2Proposal,
    message: str,
    page: SessionObject | None,
    previous: SessionObject | None,
    *,
    failed_request=None,
    failed_plan: PlannedQuery | None = None,
) -> GuardOutcome:
    """Validate a new experiment_method, object_details, or non-part measurements proposal."""
    action = proposal.action
    assert isinstance(action, ObjectAction)
    wording = strip_inline_examples(message)
    semantic = QUOTED_NAME.sub(' ', wording)

    if is_readonly_or_external(message):
        return DialogueReply(DialogueAction(tool='unsupported', reason='readonly'), message)

    # Auto-promote raw methodID field status queries to verified experiment_method(registration).
    promoted = False
    if (action.tool == 'object_details' and action.target.type == 'experiment'
            and action.fields == ['methodID'] and is_registration_state_question(wording)):
        promoted_action = action.model_copy(update={'tool': 'experiment_method', 'fields': [], 'content': 'registration'})
        proposal = proposal.model_copy(update={'action': promoted_action})
        action = proposal.action
        promoted = True

    def _maybe_promote_unlock(outcome: GuardOutcome) -> GuardOutcome:
        if promoted and isinstance(outcome, RetryFeedback):
            return RetryFeedback(outcome.issues, unlock=outcome.unlock | frozenset({'tool', 'fields', 'content'}))
        return outcome

    # Part object_details must not hijack part association reads or capability boundaries.
    if action.tool == 'object_details' and action.target.type == 'part' and action.fields != ['relationships']:
        assoc = association_intent(wording, assumed_part=True)
        if assoc and assoc.clarification:
            return DialogueReply(
                DialogueAction(tool='clarification', missingSlot='relationship', reason=assoc.clarification),
                message,
            )
        if assoc and assoc.tool in ('part_experiments', 'measurements'):
            return RetryFeedback(
                {
                    'tool': (
                        f'Use {assoc.tool} for part association queries rather than object_details; '
                        'omit fields and keep the literal part target (duplicate-name candidates are listed automatically).'
                    ),
                },
                unlock=frozenset({'tool', 'fields', 'relationshipKinds', 'resultRange', 'presentation'}),
            )

    if action.tool == 'experiment_method':
        if action.target.type != 'experiment':
            return _maybe_promote_unlock(RetryFeedback(
                {'target': 'experiment_method requires an experiment target.'},
                unlock=frozenset({'target'}),
            ))
        if action.fields or action.recordId or action.chooseRelated:
            return _maybe_promote_unlock(RetryFeedback(
                {'fields': 'experiment_method does not accept fields, recordId or chooseRelated.'},
                unlock=frozenset({'fields', 'recordId', 'chooseRelated'}),
            ))
        expected_content = method_evidence_content(wording)
        if expected_content is None:
            return _maybe_promote_unlock(RetryFeedback(
                {'tool': 'The request does not ask for a registered method or procedure; use object_details for an overview.'},
                unlock=frozenset({'tool', 'presentation'}),
            ))
        if expected_content == 'steps' and action.content != 'steps':
            return _maybe_promote_unlock(RetryFeedback(
                {'content': 'The request asks for method steps/procedure; set content to steps.'},
                unlock=frozenset({'content'}),
            ))
        if expected_content == 'registration' and action.content == 'steps':
            return _maybe_promote_unlock(RetryFeedback(
                {'content': 'The request does not ask for method steps; set content to registration.'},
                unlock=frozenset({'content'}),
            ))

    elif action.tool == 'object_details':
        if action.fields:
            if action.target.type == 'sample':
                return RetryFeedback(
                    {'fields': 'Sample objects do not support public field projection via object_details; use measurements.'},
                    unlock=frozenset({'tool', 'fields'}),
                )
            allowed_fields = public_fields_for(action.target.type)
            invalid = [name for name in action.fields if name not in allowed_fields]
            if invalid:
                return RetryFeedback(
                    {'fields': f'Unsupported object field for {action.target.type}. Valid fields: {", ".join(allowed_fields)}.'},
                    unlock=frozenset({'fields'}),
                )
        if action.recordId is not None:
            if action.target.type != 'experiment' or 'records' not in action.fields:
                return RetryFeedback(
                    {'recordId': 'recordId on object_details requires an experiment target with fields including records.'},
                    unlock=frozenset({'recordId', 'fields'}),
                )
            exp_id = action.target.id if action.target.mode == 'id' else None
            if not record_reference_matches(wording, action.recordId, exp_id, (action.recordId,)):
                return RetryFeedback(
                    {'recordId': 'Copy the complete literal record ID attached to the requested experiment.'},
                    unlock=frozenset({'recordId'}),
                )
        if action.segment > 1 and not _SEGMENT_CUE.search(semantic):
            return RetryFeedback(
                {'segment': 'Use segment=1 unless the user explicitly requested a later segment.'},
                unlock=frozenset({'segment'}),
            )
        if action.chooseRelated is not None:
            valid_sample = action.chooseRelated == 'sample' and action.target.type == 'experiment' and bool(_CHOOSE_SAMPLE_CUE.search(semantic))
            valid_exp = action.chooseRelated == 'experiment' and action.target.type == 'part' and bool(_CHOOSE_EXPERIMENT_CUE.search(semantic))
            if not (valid_sample or valid_exp):
                return RetryFeedback(
                    {'chooseRelated': 'chooseRelated must match an explicit request to pick a sample of an experiment or an experiment of a part.'},
                    unlock=frozenset({'chooseRelated'}),
                )

    elif action.tool == 'measurements':
        if action.target.type not in ('experiment', 'sample'):
            return RetryFeedback(
                {'target': 'Non-part measurements require an experiment or sample target.'},
                unlock=frozenset({'target', 'tool'}),
            )
        if action.fields or action.recordId is not None:
            return RetryFeedback(
                {'fields': 'measurements does not accept fields or recordId; use record_measurements for a single saved record.'},
                unlock=frozenset({'tool', 'fields', 'recordId', 'presentation'}),
            )
        if action.chooseRelated is not None:
            if not (action.chooseRelated == 'sample' and action.target.type == 'experiment'
                    and _CHOOSE_SAMPLE_CUE.search(semantic)):
                return RetryFeedback(
                    {'chooseRelated': 'chooseRelated=sample on measurements requires an experiment target and a sample selection prompt.'},
                    unlock=frozenset({'chooseRelated'}),
                )
        else:
            opaque_hits = _OPAQUE_RECORD_ID.findall(semantic)
            if (opaque_hits and _SINGLE_RECORD_VALUE_CUE.search(semantic)
                    and not _ALL_MEASUREMENTS_CUE.search(semantic)
                    and not _CHOOSE_SAMPLE_CUE.search(semantic)):
                return RetryFeedback(
                    {'tool': 'Use record_measurements to read one specific saved record value/unit.'},
                    unlock=frozenset({'tool', 'recordId', 'presentation'}),
                )

    if proposal.unresolvedRequirements and action.target.mode != 'reference':
        return RetryFeedback(
            {'unresolvedRequirements': 'Resolve missing inputs before executing.'},
            unlock=frozenset({'unresolvedRequirements'}),
        )

    allow_implicit_prev = bool(
        action.chooseRelated == 'sample' and action.target.type == 'experiment'
        and previous is not None and previous['type'] == 'experiment'
    )
    norm_target, bound, early = _verify_target(
        proposal, message, wording, page, previous,
        failed_request=failed_request, failed_plan=failed_plan,
        allow_implicit_previous=allow_implicit_prev,
    )
    if early is not None:
        if promoted and isinstance(early, RetryFeedback):
            return RetryFeedback(early.issues, unlock=early.unlock | frozenset({'tool', 'fields', 'content'}))
        return early

    plan = _clean_plan(proposal)
    if norm_target is not None:
        plan.action.target = norm_target
    return ExecutePlan(plan, message, bound_target=bound, page=page)


def looks_like_object_revision(proposal: V2Proposal, message: str, base: PlannedQuery) -> bool:
    """Detect whether an ObjectAction turn revises a verified ObjectAction base."""
    base_action = base.plan.action
    action = proposal.action
    if not (isinstance(base_action, ObjectAction) and isinstance(action, ObjectAction)):
        return False
    if base_action.tool == 'record_measurements' or action.tool == 'record_measurements':
        return False
    wording = strip_inline_examples(message)
    if _NEW_TOPIC_SIGNAL.match(wording):
        return False
    if proposal.continuation == 'revision':
        return True
    if action.tool != base_action.tool:
        return False
    if action.target.type != base_action.target.type:
        return False
    # A fresh self-contained query naming an explicit ID/title with continuation='new' is NOT a revision.
    if numbered_mentions(wording, literal_operands=True) or has_named_target(wording):
        return False
    if action.target.mode == 'reference' and action.target.reference == 'previous':
        return True
    if (action.tool == 'part_experiments' and _SINGLE_COLUMN.fullmatch(QUOTED_NAME.sub(' ', wording).strip(_REPLY_PUNCTUATION))):
        return True
    if (action.tool in ('part_experiments', 'measurements') and action.target.type == 'part'
            and action.target == base_action.target
            and (has_scope_intent(message)[0] or _PRESENTATION_EDIT_CUE.search(wording))):
        return True
    if (action.target == base_action.target
            and (_OBJECT_REVISION_CUE.search(wording) or _PRESENTATION_EDIT_CUE.search(wording))):
        return True
    return False


def check_object_revision(
    proposal: V2Proposal,
    message: str,
    base: PlannedQuery,
    page: SessionObject | None,
    previous: SessionObject | None,
    *,
    last: PlannedQuery | None = None,
    failed_request=None,
    failed_plan: PlannedQuery | None = None,
    selected_success: bool = False,
) -> GuardOutcome:
    """Validate and merge a revision against a verified ObjectAction base."""
    base_action = base.plan.action
    action = proposal.action
    assert isinstance(base_action, ObjectAction) and isinstance(action, ObjectAction)
    wording = strip_inline_examples(message)
    semantic = QUOTED_NAME.sub(' ', wording)

    if is_readonly_or_external(message):
        return DialogueReply(DialogueAction(tool='unsupported', reason='readonly'), message)

    if _NEW_TOPIC_SIGNAL.match(wording) or action.target.type != base_action.target.type or action.tool != base_action.tool:
        return SwitchToNew()

    merged = base.plan.model_copy(deep=True)
    merged_action = merged.action
    assert isinstance(merged_action, ObjectAction)
    merged.continuation = 'revision'
    merged.basis = 'last' if selected_success else ('failed' if failed_request is not None else None)
    merged.unresolvedRequirements = []

    # Determine whether this turn switches to a different object of the same type or stays on base.
    scope = explicit_context_scope(wording)
    quotes = _target_quotes(proposal)
    mentions = numbered_mentions(wording, target_evidence=quotes, request_kind=action.target.type)
    if scope and len(mentions) == len(excluded_object_mentions(mentions)):
        mentions = []
    explicit_ids = requested_object_ids(mentions, action.target.type)
    named_change = has_named_target(wording) or (action.target.mode == 'name' and action.target != base_action.target)
    page_switch = scope == 'page'

    base_bound: SessionObject | None = base.bound_target
    if base_bound is None:
        base_bound = resolve_reference(base_action.target, base.page or page, previous)
        if base_bound is None and base_action.target.mode == 'id':
            base_bound = {'type': base_action.target.type, 'id': base_action.target.id}

    same_page_carry = bool(
        scope is None
        and action.target.mode == 'reference' and action.target.reference == 'page'
        and (
            action.target == base_action.target
            or (page is not None and base_bound is not None and page == base_bound)
            or (page is None and base_bound is not None and explicit_context_scope(base.question) == 'page')
        )
    )

    # Reject ungrounded target.reference='page' when switching away from a non-page base target without page wording.
    if (scope is None and action.target.mode == 'reference' and action.target.reference == 'page'
            and not same_page_carry):
        if (page and previous and page['type'] == previous['type'] == merged_action.target.type
                and page['id'] != previous['id'] and _BARE_PRONOUN.search(semantic)):
            clarify_plan = merged.model_copy(deep=True)
            clarify_plan.action.target = Target(mode='reference', type=merged_action.target.type, reference='demonstrative')
            if part_read(proposal):
                _apply_part_presentation_edit(clarify_plan, proposal, message, base.plan)
            return ClarifyTask(message, 'target', merged_action.target.type, plan=clarify_plan, previous=previous)
        return RetryFeedback(
            {'target': 'Use reference=page only when the user explicitly refers to the current page.'},
            unlock=frozenset({'target'}),
        )

    target_changed = bool(
        explicit_ids
        or named_change
        or page_switch
        or (action.target != base_action.target and action.target.reference != 'previous' and not same_page_carry)
    )

    bound_target: SessionObject | None
    resolved_page = base.page if (failed_request is not None and not selected_success) else page
    if target_changed and not (action.target == base_action.target and not page_switch):
        norm_target, bound_target, early = _verify_target(
            proposal, message, wording, page, previous,
            failed_request=None, failed_plan=None,
        )
        if early is not None:
            return early
        merged_action.target = norm_target if norm_target is not None else action.target.model_copy(deep=True)
        merged_action.segment = 1
        merged_action.chooseRelated = None
        merged_action.recordId = None
        resolved_page = page
    else:
        # Disambiguate bare pronouns when page and previous have the same type with distinct IDs.
        if (page and previous and page['type'] == previous['type'] == merged_action.target.type
                and page['id'] != previous['id'] and scope is None
                and _BARE_PRONOUN.search(semantic)):
            clarify_plan = merged.model_copy(deep=True)
            clarify_plan.action.target = Target(mode='reference', type=merged_action.target.type, reference='demonstrative')
            if part_read(proposal):
                _apply_part_presentation_edit(clarify_plan, proposal, message, base.plan)
            return ClarifyTask(message, 'target', merged_action.target.type, plan=clarify_plan, previous=previous)
        # Keep the verified base target identity.
        bound_target = base_bound
        if base_action.target.mode == 'reference' and base_action.target.reference == 'page':
            resolved_page = base.page or page
            if bound_target is not None and bound_target['type'] != 'sample' and (page is None or page != bound_target):
                merged_action.target = Target(mode='id', type=bound_target['type'], id=bound_target['id'])

    # Tool-specific revision semantics.
    if part_read(proposal):
        has_scope, is_both_widening = has_scope_intent(message)
        if has_scope:
            scope_issues = check_scope_and_grain(
                proposal, message,
                require_scope_grounding=True,
                check_grain=False,
                check_range=False,
                allow_both_widening=is_both_widening,
            )
            if 'capacity' in scope_issues:
                if scope_issues['capacity'].startswith('Clarify'):
                    reason = 'association_scope' if 'association_scope' in scope_issues['capacity'] else 'association_context_measurements'
                    return DialogueReply(
                        DialogueAction(tool='clarification', missingSlot='relationship', reason=reason),
                        message,
                    )
                return DialogueReply(DialogueAction(tool='unsupported', reason='readonly'), message)
            if scope_issues:
                return RetryFeedback(scope_issues, unlock=frozenset(scope_issues))
            merged_action.relationshipKinds = list(action.relationshipKinds)
        else:
            # Unconditionally preserve verified scope when current turn has no scope wording.
            merged_action.relationshipKinds = list(base_action.relationshipKinds)

        if requests_complete(semantic):
            if action.resultRange != 'all':
                return RetryFeedback(
                    {'resultRange': 'The request asks for the complete set. Set resultRange to all.'},
                    unlock=frozenset({'resultRange'}),
                )
            merged_action.resultRange = 'all'
        elif action.resultRange == 'all' and base_action.resultRange == 'all':
            merged_action.resultRange = 'all'
        _apply_part_presentation_edit(merged, proposal, message, base.plan)
        return ExecutePlan(merged, message, bound_target=bound_target, page=resolved_page)

    if merged_action.tool == 'experiment_method':
        expected_content = method_evidence_content(wording)
        if expected_content == 'steps':
            if action.content != 'steps':
                return RetryFeedback(
                    {'content': 'The request asks for method steps/procedure; set content to steps.'},
                    unlock=frozenset({'content'}),
                )
            merged_action.content = 'steps'
        elif expected_content == 'registration' and action.content == 'registration':
            merged_action.content = 'registration'
        elif action.content != base_action.content:
            return RetryFeedback(
                {'content': 'Keep the previous method content unless explicitly changed in this turn.'},
                unlock=frozenset({'content'}),
            )
        # Keep base.content when only switching target experiment.
        if _PRESENTATION_EDIT_CUE.search(wording):
            merged.presentation = proposal.presentation.model_copy(deep=True)
        return ExecutePlan(merged, message, bound_target=bound_target, page=resolved_page)

    if merged_action.tool == 'object_details':
        if action.fields:
            if merged_action.target.type == 'sample':
                return RetryFeedback(
                    {'fields': 'Sample objects do not support public field projection.'},
                    unlock=frozenset({'fields'}),
                )
            allowed_fields = public_fields_for(merged_action.target.type)
            if any(name not in allowed_fields for name in action.fields):
                return RetryFeedback(
                    {'fields': f'Unsupported object field for {merged_action.target.type}.'},
                    unlock=frozenset({'fields'}),
                )
            if list(action.fields) != list(base_action.fields):
                merged_action.fields = list(action.fields)
                if not _SEGMENT_CUE.search(semantic):
                    merged_action.segment = 1
                if 'records' not in merged_action.fields:
                    merged_action.recordId = None
        elif base_action.fields and _OVERVIEW_RESET_CUE.search(semantic):
            merged_action.fields = []
            merged_action.recordId = None
            merged_action.segment = 1
        if action.recordId is not None and action.recordId != base_action.recordId:
            if merged_action.target.type != 'experiment' or 'records' not in merged_action.fields:
                return RetryFeedback(
                    {'recordId': 'recordId on object_details requires an experiment target with fields including records.'},
                    unlock=frozenset({'recordId', 'fields'}),
                )
            exp_id = merged_action.target.id if merged_action.target.mode == 'id' else None
            if not record_reference_matches(wording, action.recordId, exp_id, (action.recordId,)):
                return RetryFeedback(
                    {'recordId': 'Copy the complete literal record ID attached to the requested experiment.'},
                    unlock=frozenset({'recordId'}),
                )
            merged_action.recordId = action.recordId
        if action.segment != base_action.segment and _SEGMENT_CUE.search(semantic):
            merged_action.segment = action.segment
        if action.chooseRelated is not None:
            valid_sample = action.chooseRelated == 'sample' and merged_action.target.type == 'experiment' and bool(_CHOOSE_SAMPLE_CUE.search(semantic))
            valid_exp = action.chooseRelated == 'experiment' and merged_action.target.type == 'part' and bool(_CHOOSE_EXPERIMENT_CUE.search(semantic))
            if not (valid_sample or valid_exp):
                return RetryFeedback(
                    {'chooseRelated': 'Ground chooseRelated in this turn.'},
                    unlock=frozenset({'chooseRelated'}),
                )
            merged_action.chooseRelated = action.chooseRelated
        if _PRESENTATION_EDIT_CUE.search(wording):
            merged.presentation = proposal.presentation.model_copy(deep=True)
        return ExecutePlan(merged, message, bound_target=bound_target, page=resolved_page)

    # Non-part measurements revision (e.g. experiment measurements -> "which sample?" or switch experiment).
    if action.chooseRelated is not None:
        if not (action.chooseRelated == 'sample' and merged_action.target.type == 'experiment'
                and _CHOOSE_SAMPLE_CUE.search(semantic)):
            return RetryFeedback(
                {'chooseRelated': 'chooseRelated=sample requires an experiment target and a sample selection prompt.'},
                unlock=frozenset({'chooseRelated'}),
            )
        merged_action.chooseRelated = 'sample'
    if _PRESENTATION_EDIT_CUE.search(wording):
        merged.presentation = proposal.presentation.model_copy(deep=True)
    return ExecutePlan(merged, message, bound_target=bound_target, page=resolved_page)


def _extract_supplied_target(
    proposal: V2Proposal,
    message: str,
    wording: str,
    expected_kind: TargetKind,
    pending: PendingObjectState,
    page: SessionObject | None,
    previous: SessionObject | None,
) -> tuple[Target | None, SessionObject | None, GuardOutcome | None]:
    """Verify a target supplied in reply to a missing='target' clarification."""
    action = proposal.action
    assert isinstance(action, ObjectAction)
    target = action.target

    if RecordGuard.message_is_uncertain(wording) or RecordGuard.is_unconfirmed_question(wording):
        return None, None, ClarifyTask(
            pending.question, 'target', expected_kind, plan=pending.plan,
            previous=pending.previous, failed_target=pending.failed_target, keep_pending=True,
        )

    # Handle explicit page/previous scope (including pending.failed_target).
    scope = explicit_context_scope(wording) or short_context_scope(wording)
    if scope == 'page':
        resolved_page = page or pending.page
        if resolved_page and resolved_page['type'] == expected_kind:
            return Target(mode='reference', type=expected_kind, reference='page'), resolved_page, None
        return None, None, ClarifyTask(
            pending.question, 'target', expected_kind, plan=pending.plan,
            previous=pending.previous, failed_target=pending.failed_target, keep_pending=True,
        )
    if scope == 'previous':
        if pending.failed_target is not None:
            if pending.failed_target == 'ambiguous':
                return None, None, ClarifyTask(
                    pending.question, 'target', expected_kind, plan=pending.plan,
                    previous=pending.previous, failed_target=pending.failed_target, keep_pending=True,
                )
            failed_t = pending.failed_target
            bound = {'type': failed_t.type, 'id': failed_t.id} if failed_t.mode == 'id' else None
            return failed_t.model_copy(deep=True), bound, None
        resolved_prev = pending.previous or previous
        if resolved_prev and resolved_prev['type'] == expected_kind:
            return Target(mode='reference', type=expected_kind, reference='previous'), resolved_prev, None
        return None, None, ClarifyTask(
            pending.question, 'target', expected_kind, plan=pending.plan,
            previous=pending.previous, failed_target=pending.failed_target, keep_pending=True,
        )

    if target.type != expected_kind:
        return None, None, ClarifyTask(
            pending.question, 'target', expected_kind, plan=pending.plan,
            previous=pending.previous, failed_target=pending.failed_target, keep_pending=True,
        )

    if target.mode == 'id':
        if expected_kind == 'experiment':
            pos_ids, other_ids, has_uncertain = RecordGuard.experiment_id_mentions(
                wording, allow_bare=True,
            )
            if (other_ids and not pos_ids) or has_uncertain or len(pos_ids) != 1 or target.id not in pos_ids:
                return None, None, ClarifyTask(
                    pending.question, 'target', expected_kind, plan=pending.plan,
                    previous=pending.previous, failed_target=pending.failed_target, keep_pending=True,
                )
            return target.model_copy(deep=True), {'type': 'experiment', 'id': target.id}, None
        if standalone_target(wording, target):
            return target.model_copy(deep=True), {'type': expected_kind, 'id': target.id}, None
        mentions = numbered_mentions(wording, target_evidence=_target_quotes(proposal), request_kind=expected_kind)
        ids = requested_object_ids(mentions, expected_kind)
        if len(ids) != 1 or target.id not in ids:
            return None, None, ClarifyTask(
                pending.question, 'target', expected_kind, plan=pending.plan,
                previous=pending.previous, failed_target=pending.failed_target, keep_pending=True,
            )
        return target.model_copy(deep=True), {'type': expected_kind, 'id': target.id}, None

    if target.mode == 'name':
        if expected_kind == 'experiment':
            spans = RecordGuard._name_spans(wording, target.value or '')
            if any(pol == 'positive' for _, _, pol in spans) and not any(pol == 'uncertain' for _, _, pol in spans):
                return target.model_copy(deep=True), None, None
            return None, None, ClarifyTask(
                pending.question, 'target', expected_kind, plan=pending.plan,
                previous=pending.previous, failed_target=pending.failed_target, keep_pending=True,
            )
        if standalone_target(wording, target) or _positive_named_occurrence(wording, target.value or '', expected_kind):
            return target.model_copy(deep=True), None, None
        return None, None, ClarifyTask(
            pending.question, 'target', expected_kind, plan=pending.plan,
            previous=pending.previous, failed_target=pending.failed_target, keep_pending=True,
        )

    # Still demonstrative or unresolved reference.
    if target.reference == 'demonstrative':
        return None, None, ClarifyTask(
            pending.question, 'target', expected_kind, plan=pending.plan,
            previous=pending.previous, failed_target=pending.failed_target, keep_pending=True,
        )
    obj = resolve_reference(target, page or pending.page, pending.previous or previous)
    if obj is None:
        return None, None, ClarifyTask(
            pending.question, 'target', expected_kind, plan=pending.plan,
            previous=pending.previous, failed_target=pending.failed_target, keep_pending=True,
        )
    return target.model_copy(deep=True), obj, None


def _is_object_topic_switch(proposal: V2Proposal, wording: str, pending: PendingObjectState) -> bool:
    if _NEW_TOPIC_SIGNAL.match(wording):
        return True
    action = proposal.action
    if isinstance(action, DialogueAction):
        return False
    semantic = QUOTED_NAME.sub(' ', wording)
    if pending.plan is not None and isinstance(pending.plan.action, ObjectAction):
        if not isinstance(action, ObjectAction):
            return True
        if action.target.type != pending.plan.action.target.type:
            return not standalone_target(wording, action.target)
        if action.tool != pending.plan.action.tool:
            # Do not let a bare target/scope reply or implicit detail downgrade override the pending tool.
            if standalone_target(wording, action.target) or short_context_scope(wording) is not None:
                return False
            if (action.tool == 'object_details' and not action.fields and action.recordId is None
                    and not OBJECT_DETAILS_EXPLICIT.search(semantic)):
                return False
            return True
    if proposal.continuation == 'new' and not isinstance(action, ObjectAction):
        return True
    return False


def _reply_supplies_unique_target(
    wording: str,
    expected_kind: TargetKind | None,
    pending: PendingObjectState,
    page: SessionObject | None,
    previous: SessionObject | None,
) -> bool:
    """Return True only when a clarification reply unambiguously and positively specifies the pending target."""
    if (RecordGuard.message_is_uncertain(wording)
            or RecordGuard.is_unconfirmed_question(wording)
            or RecordGuard.has_local_uncertainty(wording)):
        return False
    scope = explicit_context_scope(wording) or short_context_scope(wording)
    if scope == 'page':
        resolved_page = page or pending.page
        return bool(resolved_page is not None and (expected_kind is None or resolved_page['type'] == expected_kind))
    if scope == 'previous':
        if pending.failed_target == 'ambiguous':
            return False
        if pending.failed_target is not None:
            return expected_kind is None or pending.failed_target.type == expected_kind
        resolved_prev = pending.previous or previous
        return bool(resolved_prev is not None and (expected_kind is None or resolved_prev['type'] == expected_kind))
    if expected_kind == 'experiment':
        pos_ids, other_ids, has_uncertain = RecordGuard.experiment_id_mentions(wording, allow_bare=True)
        if has_uncertain or other_ids:
            return False
        if len(pos_ids) == 1:
            return True
    elif expected_kind is not None:
        mentions = numbered_mentions(wording, request_kind=expected_kind)
        if len(requested_object_ids(mentions, expected_kind)) == 1:
            return True
    named = postposed_target_names(wording)
    if len(named) == 1:
        kind, name = next(iter(named))
        if (expected_kind is None or kind == expected_kind) and _positive_named_occurrence(wording, name, kind):
            return True
    return False


def check_object_continuation(
    proposal: V2Proposal,
    message: str,
    pending: PendingObjectState,
    page: SessionObject | None,
    previous: SessionObject | None,
) -> GuardOutcome:
    """Complete a planned missing='target' clarification for non-record ObjectAction."""
    assert pending.plan is not None and isinstance(pending.plan.action, ObjectAction)
    wording = strip_inline_examples(message)
    if is_readonly_or_external(message):
        return DialogueReply(DialogueAction(tool='unsupported', reason='readonly'), message)

    if _is_object_topic_switch(proposal, wording, pending):
        return SwitchToNew()

    expected_kind = pending.target or pending.plan.action.target.type
    action = proposal.action
    if isinstance(action, DialogueAction):
        if action.tool == 'clarification' and action.missingSlot in (None, 'target'):
            if _reply_supplies_unique_target(wording, expected_kind, pending, page, previous):
                return RetryFeedback(
                    {'tool': 'The user already supplied the target in this reply; execute the pending operation with that target instead of asking again.'},
                    unlock=frozenset({'tool', 'target', 'recordId', 'fields', 'content', 'relationshipKinds', 'presentation', 'continuation', 'basis'}),
                )
            return ClarifyTask(
                pending.question, 'target', expected_kind, plan=pending.plan,
                previous=pending.previous, failed_target=pending.failed_target, keep_pending=True,
            )
        return SwitchToNew()

    assert isinstance(action, ObjectAction)
    new_target, bound, early = _extract_supplied_target(
        proposal, message, wording, expected_kind, pending, page, previous,
    )
    if early is not None:
        return early
    assert new_target is not None

    merged = pending.plan.model_copy(deep=True)
    merged.action.target = new_target
    merged.continuation = 'clarification'
    merged.basis = None
    merged.unresolvedRequirements = []
    if _PRESENTATION_EDIT_CUE.search(wording):
        if proposal.presentation.columns:
            merged.presentation.columns = list(proposal.presentation.columns)
        if proposal.presentation.sourcePlacement == 'afterTable' or _AFTER_TABLE.search(wording):
            merged.presentation.sourcePlacement = 'afterTable'
    resolved_page = page or pending.page
    return ExecutePlan(merged, pending.question + '\n' + message, bound_target=bound, page=resolved_page)


def check_planless_target_continuation(
    proposal: V2Proposal,
    message: str,
    pending: PendingObjectState,
    page: SessionObject | None,
    previous: SessionObject | None,
) -> GuardOutcome:
    """Complete a planless missing='target' clarification by checking original question and reply separately."""
    wording = strip_inline_examples(message)
    if is_readonly_or_external(message):
        return DialogueReply(DialogueAction(tool='unsupported', reason='readonly'), message)
    if _NEW_TOPIC_SIGNAL.match(wording):
        return SwitchToNew()

    expected_kind = pending.target
    action = proposal.action

    # Protect a bare experiment catalog title misread as a condition clarification.
    if (expected_kind == 'experiment' and isinstance(action, DialogueAction)
            and action.tool == 'clarification' and action.missingSlot == 'condition'
            and literal_experiment_title(message)):
        return RetryFeedback(
            {'tool': 'The prior prompt asks for the experiment. Interpret this literal as an exact experiment title and reconstruct the original operation.'},
            unlock=frozenset({'tool', 'target', 'recordId', 'presentation', 'continuation'}),
        )

    if isinstance(action, DialogueAction):
        if action.tool == 'clarification' and action.missingSlot in (None, 'target'):
            if _reply_supplies_unique_target(wording, expected_kind, pending, page, previous):
                return RetryFeedback(
                    {'tool': 'The user already supplied the target in this reply; reconstruct and execute the original pending operation with that target instead of asking again.'},
                    unlock=frozenset({'tool', 'target', 'recordId', 'fields', 'content', 'relationshipKinds', 'presentation', 'continuation', 'basis'}),
                )
            return ClarifyTask(
                pending.question, 'target', expected_kind, previous=pending.previous,
                failed_target=pending.failed_target, keep_pending=True,
            )
        return SwitchToNew()

    if not isinstance(action, ObjectAction):
        return SwitchToNew()

    orig_wording = strip_inline_examples(pending.question)
    orig_plain = QUOTED_NAME.sub(' ', orig_wording)
    orig_record_tokens = [
        tok for tok in _OPAQUE_RECORD_ID.findall(orig_plain)
        if not RecordGuard._has_multiple_records(orig_wording, tok)
    ]
    orig_is_record = bool(
        expected_kind in (None, 'experiment')
        and orig_record_tokens
        and (_RECORD_REQUEST_HINT.search(orig_plain) or _SINGLE_RECORD_VALUE_CUE.search(orig_plain))
        and not _NON_RECORD_OTHER_TOOL.search(orig_plain)
    )

    # Guard against model downgrading a pending record lookup to object_details.
    if orig_is_record and action.tool != 'record_measurements':
        return RetryFeedback(
            {'tool': 'Reconstruct the original record_measurements lookup from pendingTask.question using the supplied experiment target.'},
            unlock=frozenset({'tool', 'target', 'recordId', 'presentation', 'continuation'}),
        )

    if action.tool == 'record_measurements':
        if RecordGuard._unsupported_record_extras(orig_wording):
            return RetryFeedback(
                {'tool': 'The original record request includes unsupported extra filters or lookups.'},
                unlock=frozenset({'tool'}),
            )
        if not RecordGuard._verify_record_id(orig_wording, action.recordId) or RecordGuard._has_multiple_records(orig_wording, action.recordId or ''):
            return RetryFeedback(
                {'recordId': 'Copy the complete unique record ID from the original pending question.'},
                unlock=frozenset({'recordId'}),
            )
        new_target, bound, early = _extract_supplied_target(
            proposal, message, wording, 'experiment', pending, page, previous,
        )
        if early is not None:
            return early
        assert new_target is not None
        merged = _clean_plan(proposal)
        merged.action.target = new_target
        merged.continuation = 'clarification'
        merged.basis = None
        # Project columns from current reply first, falling back to original question.
        merged.presentation.columns = []
        record_projection(merged, message)
        if not merged.presentation.columns:
            record_projection(merged, pending.question)
        if _AFTER_TABLE.search(message) or _AFTER_TABLE.search(pending.question):
            merged.presentation.sourcePlacement = 'afterTable'
        return ExecutePlan(merged, pending.question + '\n' + message, bound_target=bound, page=page or pending.page)

    # Non-record planless target continuation: validate reply target separately, then tool on original question.
    kind = expected_kind or action.target.type
    new_target, bound, early = _extract_supplied_target(
        proposal, message, wording, kind, pending, page, previous,
    )
    if early is not None:
        return early
    assert new_target is not None

    if part_read(proposal):
        scope_issues = check_scope_and_grain(proposal, pending.question, require_scope_grounding=False)
        if 'capacity' in scope_issues:
            reason = 'association_scope' if 'association_scope' in scope_issues['capacity'] else 'association_context_measurements'
            return DialogueReply(
                DialogueAction(tool='clarification', missingSlot='relationship', reason=reason),
                pending.question,
            )
        if scope_issues:
            return RetryFeedback(scope_issues, unlock=frozenset(scope_issues))
    elif action.tool == 'experiment_method':
        expected_content = method_evidence_content(orig_wording)
        if expected_content is None:
            return RetryFeedback(
                {'tool': 'Reconstruct the actual operation requested in pendingTask.question.'},
                unlock=frozenset({'tool', 'presentation'}),
            )
        if expected_content == 'steps' and action.content != 'steps':
            return RetryFeedback(
                {'content': 'The original question asked for method steps; set content to steps.'},
                unlock=frozenset({'content'}),
            )
    elif action.tool == 'object_details' and action.fields:
        if kind == 'sample':
            return RetryFeedback({'fields': 'Sample objects do not support fields.'}, unlock=frozenset({'tool', 'fields'}))
        allowed_fields = public_fields_for(kind)
        if any(name not in allowed_fields for name in action.fields):
            return RetryFeedback({'fields': f'Unsupported object field for {kind}.'}, unlock=frozenset({'fields'}))

    merged = _clean_plan(proposal)
    merged.action.target = new_target
    merged.continuation = 'clarification'
    merged.basis = None
    return ExecutePlan(merged, pending.question + '\n' + message, bound_target=bound, page=page or pending.page)
