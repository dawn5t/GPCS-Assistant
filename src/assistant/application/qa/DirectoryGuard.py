"""Guard directory searches (method_search, catalog_search), standalone dialogue actions, and remaining clarifications."""
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
import re
from typing import Literal

from assistant.application.qa.ActionGuard import (
    BOTH, ClarifyTask, DialogueReply, ExecutePlan, GuardOutcome, RetryFeedback, SwitchToNew,
    check_scope_and_grain, is_readonly_or_external, requests_complete,
)
from assistant.application.qa.AssociationIntent import association_intent, confirmed_association_intent
from assistant.application.qa.ConditionFields import ambiguous_condition_value, deferred_condition_field
from assistant.application.qa.QueryIntent import (
    QUOTED_NAME, explicit_context_scope, has_named_target, literal_entity_name, numbered_mentions,
    pauses_lookup, requested_object_ids, strip_inline_examples, typed_reference, without_format_examples,
)
from assistant.application.qa.Validation import (
    asks_experiment_registration, name_selection, requires_exact_title,
)
from assistant.application.query.QueryPlan import (
    CATALOG_FIELDS, CatalogAction, DialogueAction, MethodAction, ObjectAction, PlannedQuery,
    QueryPlan, SearchAction, SessionObject, Target, TargetKind, V2Proposal,
)


@dataclass(frozen=True)
class PendingDirectoryState:
    question: str
    missing: Literal['relationship', 'result_kind', 'condition']
    plan: QueryPlan | None = None
    page: SessionObject | None = None
    previous: SessionObject | None = None


_CATALOG_CONTROL_CHARS = re.compile(r'[,=<>@#\x00-\x1f\x7f-\x9f]')
_INTERNAL_REASON_CODE = re.compile(r'^[A-Za-z0-9_.-]+$')
_OUTPUT_INSTR = re.compile(r'请列|附来源|列成表|please\s+list', re.I)
_PAGE_CUE = re.compile(r'第\s*[0-9一二三四五六七八九十]+\s*页|下一页|\b(?:page\s*[0-9]+|next\s+page)\b', re.I)

_METHOD_ALL = re.compile(
    r'(?:全部|所有|完整)(?:的)?(?:匹配(?:的)?)?(?:同名)?(?:实验)?方法(?:标题)?|'
    r'(?:全部|所有)(?:的)?同名|'
    r'\b(?:all|every)\s+(?:(?:the|matching|matched|identical|duplicate)\s+)*(?:methods?|method\s+titles?|titles?)\b',
    re.I,
)
_METHOD_BODY_CUE = re.compile(
    r'步骤|操作(?:流程|过程|细节)?|正文|方法(?:内容|文本)|'
    r'\b(?:steps?|procedures?|operations?|method\s+(?:body|text)|body\s+text|in\s+(?:the\s+)?body)\b',
    re.I,
)
_METHOD_TITLE_ONLY_CUE = re.compile(
    r'(?:按|用|只按|仅按)?(?:完整|精确)?(?:方法)?标题|'
    r'\b(?:by|in|with|match)\s+(?:the\s+)?(?:exact|full)?\s*(?:method\s+)?titles?\b',
    re.I,
)
_EXACT_MATCH_CUE = re.compile(
    r'精确(?:匹配|查找|搜索)?|完全(?:匹配|一致)|严格匹配|字面完全|'
    r'\b(?:exact(?:ly)?\s*(?:match(?:ing)?|phrase|search)?|strict\s+match)\b',
    re.I,
)

_ISO_DATE = re.compile(r'^\d{4}[-/]\d{1,2}[-/]\d{1,2}$')
_GT_WORDING = re.compile(r'>|大于|高于|超过|晚于|之后|\b(?:greater|above|more\s+than|after)\b', re.I)
_LT_WORDING = re.compile(r'<|小于|低于|不超过|早于|之前|\b(?:less|below|under|before)\b', re.I)

_NEW_TOPIC_SIGNAL = re.compile(
    r'^\s*(?:算了|换(?:个|一个)?(?:问题|话题|题)|先不查(?:这|那)|另查|(?:请)?改查|'
    r'(?:never\s+mind|forget\s+that|new\s+(?:question|task)|different\s+question|switch\s+to|instead\s+(?:check|look))\b)',
    re.I,
)
_UNCONFIRMED_CHOICE = re.compile(
    r'不(?:确定|清楚|知道)|(?:还)?没(?:有)?(?:决定|选定|确认|确定|选好)|先别查|先不查|'
    r"\b(?:not\s+sure|unsure|undecided|(?:have\s+not|haven't)\s+decided|don't\s+(?:search|query|look))\b",
    re.I,
)
_NEGATED_GRAIN = re.compile(
    r'(?:不要|不是|别给|不用|无需|并非)\s*(?:实验(?:清单|列表)|逐条(?:测量|记录)|测量记录)|'
    r"\b(?:not|don['’]t\s+(?:want|use|show)|no)\s+(?:the\s+)?(?:experiment\s+list|measurement\s+records?)\b",
    re.I,
)
_DISPLAY_LABEL_ONLY = re.compile(
    r'(?:表头|列名|列标题)\s*(?:叫做|叫|写成|设为|标作|为|是)|\b(?:column|header|heading)\s+(?:called|named|labeled|labelled)\b',
    re.I,
)
_TARGET_AMBIGUITY = re.compile(
    r'不确定|不清楚|不知道|还是|或者|不是|排除|不要|哪[一个]|'
    r'\b(?:not\s+sure|unsure|either|or|except|exclude|which\s+(?:one|experiment|part|method))\b',
    re.I,
)
_GRAIN_UNCERTAIN = re.compile(
    r'按实验还是按|还是按(?:每条)?(?:测量|记录)|(?:还没|尚未|未)(?:选|决定|确定)|先问(?:一下)?我|'
    r'实验(?:清单|列表)还是(?:逐条|测量)|'
    r'\b(?:by\s+experiment\s+or\s+(?:by\s+)?(?:measurement|record)|haven[\'’]t\s+decided|ask\s+me\s+which)\b',
    re.I,
)
_REL_UNCERTAIN = re.compile(
    r'不确定.*(?:直接|背景|关联|范围)|(?:直接|背景|关联范围).*(?:还没|不确定|未定)|'
    r'\b(?:not\s+sure|unsure|undecided)\b[^.?!;\n]{0,40}\b(?:direct|context|relationship|scope)\b',
    re.I,
)
_CROSS_RECORD_OR_NEG = re.compile(
    r'不同记录|跨记录|可以不是同一条记录|不必(?:在)?同一条记录|'
    r'!=|<>|≠|不等于|不包含|不含|'
    r'(?:培养基|温度|时间|条件|字段|浓度|pH|\b(?:medium|temperature|time|condition|field|concentration)\b)'
    r'[^，,。；;！？!?\n]{0,12}(?:不是|不为|\bis\s+not\b|\bisn[\'’]t\b)|'
    r'(?:排除|除外|\bexclud(?:e|ing)\b)\s*(?:培养基|温度|时间|条件|字段|浓度|pH|\b(?:medium|temperature|time|condition|field|concentration)\b)|'
    r'\b(?:not\s+equal|does\s+not\s+contain|different\s+records?|separate\s+records?|across\s+records?)\b',
    re.I,
)
_CLAUSE_SPLIT = re.compile(r'[，,。；;！？!?\n]|(?<![A-Z])\.(?=\s|$)')
_AND_CONJ_SPLIT = re.compile(r'(?:且|并且|并|而且|\band\b)', re.I)
_NON_HOST_OR = re.compile(r'(?:或者?|(?<![A-Za-z])or(?![A-Za-z]))', re.I)
_HOST_ONLY_WORDS = re.compile(
    r'宿主|酵母|大肠杆菌|\b(?:host|yeast|saccharomyces|cerevisiae|escherichia|coli|e\.\s*coli|s\.\s*cerevisiae)\b',
    re.I,
)
_COND_SIGNAL = re.compile(
    r'培养基|温度|时间|条件|字段|浓度|pH|[<>=≥≤]|大于|小于|等于|包含|'
    r'\b(?:medium|temperature|time|condition|field|concentration|above|below|greater|less|equals?|contains?)\b',
    re.I,
)
_RECORD_REF_CUE = re.compile(
    r'(?:测量)?记录\s*(?:ID|编号|号)?\s*(?=[A-Za-z0-9_.:|-]*[\d_|.-])[A-Za-z0-9_.:|-]+|'
    r'\b(?:record|row)\s*(?:ID|no\.?|#)?\s*(?=[A-Za-z0-9_.:|-]*[\d_|.-])[A-Za-z0-9_.:|-]+\b|'
    r'(?<![A-Za-z0-9_.|+/-])[A-Za-z0-9]+[_|][A-Za-z0-9_-]+(?![A-Za-z0-9_|+/-])',
    re.I,
)
_QUERY_CUE_FOR_CONVERSATION = re.compile(
    r'(?:实验|元件|方法|遗传背景|生物背景|校准|样本|记录|测量|宿主|培养基|温度|步骤|序列|目录)'
    r'[^，,。；;！？!?\n]{0,16}(?:查|找|列|看|显示|给出|返回|是|为|有|多少|什么|哪)|'
    r'\b(?:find|search|list|show|get|read|check|lookup|look\s+up|which|what)\s+'
    r'(?:the\s+)?(?:experiments?|parts?|methods?|contexts?|calibrations?|samples?|records?|measurements?|hosts?)\b|'
    r'[A-Za-z0-9]+[_|][A-Za-z0-9_-]+',
    re.I,
)


def _clean_plan(proposal: V2Proposal) -> QueryPlan:
    plan = proposal.model_copy(deep=True).query_plan()
    plan.unresolvedRequirements = []
    return plan


def _has_non_host_or_or_unsupported_combo(wording: str) -> bool:
    semantic = QUOTED_NAME.sub(' ', wording)
    if _CROSS_RECORD_OR_NEG.search(semantic):
        return True
    if _RECORD_REF_CUE.search(wording) and (_COND_SIGNAL.search(semantic) or _HOST_ONLY_WORDS.search(semantic)):
        return True
    for clause in _CLAUSE_SPLIT.split(semantic):
        for match in _NON_HOST_OR.finditer(clause):
            left_raw = clause[:match.start()].strip()
            right_raw = clause[match.end():].strip()
            if not left_raw or not right_raw:
                continue
            left = _AND_CONJ_SPLIT.split(left_raw)[-1].strip()
            right = _AND_CONJ_SPLIT.split(right_raw, maxsplit=1)[0].strip()
            if re.search(r'(?:编号|名称|名字|来源|链接|表格|列表|ID|name|source|link|table|list)\s*$', left, re.I):
                continue
            if re.match(r'^\s*(?:higher|more|greater|lower|less|fewer)\b', right, re.I):
                continue
            left_host = bool(_HOST_ONLY_WORDS.search(left))
            right_host = bool(_HOST_ONLY_WORDS.search(right))
            left_cond = bool(_COND_SIGNAL.search(left))
            right_cond = bool(_COND_SIGNAL.search(right))
            if left_host and right_host and not left_cond and not right_cond:
                continue
            if left_cond or right_cond:
                return True
    return False


def _is_numeric_or_date(value: str) -> bool:
    raw = value.strip()
    if _ISO_DATE.fullmatch(raw):
        return True
    try:
        Decimal(raw)
        return True
    except InvalidOperation:
        return False


def check_method_search(
    proposal: V2Proposal,
    message: str,
    *,
    last: PlannedQuery | None = None,
    failed_request=None,
) -> GuardOutcome:
    """Validate method_search proposals for title and body lookups."""
    action = proposal.action
    assert isinstance(action, MethodAction)
    wording = strip_inline_examples(message)
    semantic = QUOTED_NAME.sub(' ', wording)

    if is_readonly_or_external(message):
        return DialogueReply(DialogueAction(tool='unsupported', reason='readonly'), message)

    if action.searchIn == 'body' and action.match == 'exact':
        return DialogueReply(DialogueAction(tool='unsupported', reason='method_body_exact'), message)

    has_body_cue = bool(_METHOD_BODY_CUE.search(semantic))
    has_title_cue = bool(_METHOD_TITLE_ONLY_CUE.search(semantic))
    if action.searchIn == 'body' and has_title_cue and not has_body_cue:
        return RetryFeedback(
            {'searchIn': 'The request searches method titles rather than steps/body; set searchIn to title.'},
            unlock=frozenset({'searchIn'}),
        )
    if action.searchIn == 'title' and has_body_cue and not has_title_cue:
        return RetryFeedback(
            {'searchIn': 'The request searches method steps/body text; set searchIn to body.'},
            unlock=frozenset({'searchIn'}),
        )

    last_method = (
        last.plan.action
        if last is not None and failed_request is None and isinstance(last.plan.action, MethodAction)
        else None
    )
    term_in_wording = bool(action.term.strip() and action.term in wording and not _OUTPUT_INSTR.search(action.term))
    inheriting_last = bool(
        last_method is not None
        and not term_in_wording
        and (action.page > 1 or proposal.continuation == 'revision')
        and action.term == last_method.term
    )
    if not term_in_wording and not inheriting_last:
        return RetryFeedback(
            {'term': 'Method search term must appear literally in the user request.'},
            unlock=frozenset({'term'}),
        )

    if action.page > 1 and not _PAGE_CUE.search(semantic):
        if last_method is None or action.page != last_method.page:
            return RetryFeedback(
                {'page': 'Use page=1 unless the user explicitly requested a later page.'},
                unlock=frozenset({'page'}),
            )

    if action.searchIn == 'title':
        exact = requires_exact_title(wording)
        if name_selection(wording):
            redirected = _clean_plan(proposal)
            redirected.action = ObjectAction(
                tool='object_details',
                target=Target(type='method', mode='name', value=action.term, match='exact' if exact else action.match),
            )
            redirected.continuation = 'new'
            redirected.basis = None
            return ExecutePlan(redirected, message)
        if exact and action.match != 'exact':
            return RetryFeedback(
                {'match': 'The user requested the full/exact title; set action.match to exact and preserve the title.'},
                unlock=frozenset({'match'}),
            )
        if _METHOD_ALL.search(semantic) and action.resultRange != 'all':
            return RetryFeedback(
                {'resultRange': 'The request asks for all matching methods; set resultRange to all.'},
                unlock=frozenset({'resultRange'}),
            )

    plan = _clean_plan(proposal)
    if last_method is not None and (action.term, action.searchIn, action.match) != (
        last_method.term, last_method.searchIn, last_method.match,
    ):
        plan.continuation = 'new'
        plan.basis = None
    return ExecutePlan(plan, message)


def check_catalog_search(
    proposal: V2Proposal,
    message: str,
    *,
    last: PlannedQuery | None = None,
    failed_request=None,
) -> GuardOutcome:
    """Validate catalog_search proposals against allowed fields, control chars, and literal values."""
    action = proposal.action
    assert isinstance(action, CatalogAction)
    wording = strip_inline_examples(message)
    semantic = QUOTED_NAME.sub(' ', wording)

    if is_readonly_or_external(message):
        return DialogueReply(DialogueAction(tool='unsupported', reason='readonly'), message)

    allowed_fields = CATALOG_FIELDS.get(action.kind, set())
    if action.field not in allowed_fields:
        return RetryFeedback(
            {'field': f'Unsupported catalog field for {action.kind}. Allowed: {", ".join(sorted(allowed_fields))}.'},
            unlock=frozenset({'field'}),
        )

    if not action.value.strip() or _CATALOG_CONTROL_CHARS.search(action.value):
        return DialogueReply(
            DialogueAction(tool='clarification', missingSlot='condition', reason='invalid_search_name_symbols'),
            message,
        )

    if action.operator in ('>', '<', '>=', '<='):
        if not _is_numeric_or_date(action.value):
            return RetryFeedback(
                {'value': 'Range operators require a numeric or ISO date value.'},
                unlock=frozenset({'value', 'operator'}),
            )
        has_gt = bool(_GT_WORDING.search(semantic))
        has_lt = bool(_LT_WORDING.search(semantic))
        if action.operator in ('>', '>=') and has_lt and not has_gt:
            return RetryFeedback(
                {'operator': 'Comparison operator disagrees with the lower-than wording in the request.'},
                unlock=frozenset({'operator'}),
            )
        if action.operator in ('<', '<=') and has_gt and not has_lt:
            return RetryFeedback(
                {'operator': 'Comparison operator disagrees with the greater-than wording in the request.'},
                unlock=frozenset({'operator'}),
            )

    last_cat = (
        last.plan.action
        if last is not None and failed_request is None and isinstance(last.plan.action, CatalogAction)
        else None
    )
    value_in_wording = bool(action.value in wording and not _OUTPUT_INSTR.search(action.value))
    inheriting_last = bool(
        last_cat is not None
        and not value_in_wording
        and (action.page > 1 or proposal.continuation == 'revision')
        and (action.kind, action.field, action.value) == (last_cat.kind, last_cat.field, last_cat.value)
    )
    if not value_in_wording and not inheriting_last:
        return RetryFeedback(
            {'value': 'Catalog filter value must occur literally in the user request.'},
            unlock=frozenset({'value'}),
        )

    if action.page > 1 and not _PAGE_CUE.search(semantic):
        if last_cat is None or action.page != last_cat.page:
            return RetryFeedback(
                {'page': 'Use page=1 unless the user explicitly requested a later page.'},
                unlock=frozenset({'page'}),
            )

    if (action.kind == 'method' and action.field == 'name' and action.operator in ('=', '#')
            and action.page == 1 and name_selection(wording)
            and any(quote[0][1:-1] == action.value for quote in QUOTED_NAME.finditer(wording))):
        exact = requires_exact_title(wording)
        match: Literal['exact', 'contains'] = 'exact' if (exact or action.operator == '=') else 'contains'
        redirected = _clean_plan(proposal)
        redirected.action = ObjectAction(
            tool='object_details',
            target=Target(type='method', mode='name', value=action.value, match=match),
        )
        redirected.continuation = 'new'
        redirected.basis = None
        return ExecutePlan(redirected, message)

    plan = _clean_plan(proposal)
    return ExecutePlan(plan, message)


def _has_unique_grounded_target(wording: str, kind: TargetKind | None,
                                page: SessionObject | None, previous: SessionObject | None) -> bool:
    """Return True only when the message itself uniquely grounds a target (never solely from pageObject != None)."""
    semantic = QUOTED_NAME.sub(' ', wording)
    if _TARGET_AMBIGUITY.search(semantic):
        return False
    if len(QUOTED_NAME.findall(wording)) > 1 and re.search(r'或者?|\bor\b', semantic, re.I):
        return False
    if has_named_target(wording):
        return True
    mentions = numbered_mentions(wording, request_kind=kind)
    if kind is not None:
        ids = requested_object_ids(mentions, kind)
        if len(ids) == 1:
            return True
    else:
        by_type: dict[str, set[str]] = {}
        for ref, _ in mentions:
            by_type.setdefault(ref.type, set()).add(ref.id)
        all_ids = [
            (etype, requested_object_ids(mentions, etype))
            for etype in by_type
        ]
        nonempty = [(etype, ids) for etype, ids in all_ids if ids]
        if len(nonempty) == 1 and len(nonempty[0][1]) == 1:
            return True
    scope = explicit_context_scope(wording)
    if scope == 'page' and page is not None and (kind is None or page['type'] == kind):
        return True
    if scope == 'previous' and previous is not None and (kind is None or previous['type'] == kind):
        return True
    return False


def check_dialogue(
    proposal: V2Proposal,
    message: str,
    page: SessionObject | None,
    previous: SessionObject | None,
    *,
    pending: PendingDirectoryState | None = None,
    last: PlannedQuery | None = None,
) -> GuardOutcome:
    """Audit every DialogueAction (unsupported, clarification, conversation) with no bypass."""
    action = proposal.action
    assert isinstance(action, DialogueAction)
    wording = strip_inline_examples(message)
    semantic = QUOTED_NAME.sub(' ', wording)

    if action.tool == 'unsupported':
        if action.reason == 'association_context_measurements':
            assoc = association_intent(wording, assumed_part=bool(page and page['type'] == 'part'))
            if assoc and assoc.clarification == 'association_context_measurements':
                return DialogueReply(
                    DialogueAction(tool='clarification', missingSlot='relationship', reason='association_context_measurements'),
                    message,
                )
            return RetryFeedback(
                {'tool': 'Ordinary part association queries are supported; choose part_experiments or measurements.'},
                unlock=frozenset({'tool', 'presentation', 'continuation', 'basis'}),
            )

        if action.reason == 'method_body_exact':
            if _METHOD_BODY_CUE.search(semantic) and _EXACT_MATCH_CUE.search(semantic):
                return DialogueReply(DialogueAction(tool='unsupported', reason='method_body_exact'), message)
            return RetryFeedback(
                {'tool': 'Method title search or body contains search is supported; choose method_search.'},
                unlock=frozenset({'tool', 'presentation', 'continuation', 'basis'}),
            )

        if action.reason == 'condition_combination':
            if _has_non_host_or_or_unsupported_combo(wording):
                return DialogueReply(DialogueAction(tool='unsupported', reason='condition_combination'), message)
            return RetryFeedback(
                {'tool': 'Host-union OR and AND conditions on the same record are supported via experiment_search.'},
                unlock=frozenset({'tool', 'presentation', 'continuation', 'basis'}),
            )

        # reason == 'readonly' or generic unsupported
        if is_readonly_or_external(message):
            return DialogueReply(DialogueAction(tool='unsupported', reason='readonly'), message)
        if _METHOD_BODY_CUE.search(semantic) and _EXACT_MATCH_CUE.search(semantic):
            return DialogueReply(DialogueAction(tool='unsupported', reason='method_body_exact'), message)
        if _has_non_host_or_or_unsupported_combo(wording):
            return DialogueReply(DialogueAction(tool='unsupported', reason='condition_combination'), message)
        return RetryFeedback(
            {'tool': 'This read-only GPCS query is supported; select the matching read-only tool instead of unsupported.'},
            unlock=frozenset({'tool', 'presentation', 'continuation', 'basis'}),
        )

    if action.tool == 'clarification':
        if is_readonly_or_external(message):
            return DialogueReply(DialogueAction(tool='unsupported', reason='readonly'), message)

        slot = action.missingSlot
        if slot == 'relationship':
            assoc = association_intent(wording, assumed_part=bool(page and page['type'] == 'part'))
            if assoc and assoc.clarification == 'association_context_measurements':
                return DialogueReply(
                    DialogueAction(tool='clarification', missingSlot='relationship', reason='association_context_measurements'),
                    message,
                )
            if assoc and assoc.clarification == 'association_scope':
                return DialogueReply(
                    DialogueAction(tool='clarification', missingSlot='relationship', reason='association_scope'),
                    message,
                )
            if _GRAIN_UNCERTAIN.search(semantic):
                return DialogueReply(
                    DialogueAction(tool='clarification', missingSlot='result_kind', reason='association_grain'),
                    message,
                )
            if _REL_UNCERTAIN.search(semantic):
                return DialogueReply(
                    DialogueAction(tool='clarification', missingSlot='relationship', reason='association_scope'),
                    message,
                )
            return RetryFeedback(
                {'tool': 'For an unrestricted part association query, run part_experiments with both relationshipKinds instead of asking for clarification.'},
                unlock=frozenset({'tool', 'presentation', 'continuation', 'basis'}),
            )

        if slot == 'result_kind':
            assoc = association_intent(wording, assumed_part=bool(page and page['type'] == 'part'))
            if assoc and assoc.clarification == 'association_context_measurements':
                return DialogueReply(
                    DialogueAction(tool='clarification', missingSlot='relationship', reason='association_context_measurements'),
                    message,
                )
            if _GRAIN_UNCERTAIN.search(semantic) or (assoc is None and re.search(r'关联数据|associated\s+data', semantic, re.I)):
                return DialogueReply(
                    DialogueAction(tool='clarification', missingSlot='result_kind', reason=action.reason or 'association_grain'),
                    message,
                )
            if assoc and assoc.tool in ('part_experiments', 'measurements'):
                return RetryFeedback(
                    {'tool': f'The request already specifies {assoc.tool}; run it directly instead of asking for result_kind.'},
                    unlock=frozenset({'tool', 'presentation', 'continuation', 'basis'}),
                )
            return DialogueReply(
                DialogueAction(tool='clarification', missingSlot='result_kind', reason=action.reason or 'association_grain'),
                message,
            )

        if slot == 'target' or (slot is None and action.missingTarget is not None):
            ref = typed_reference(wording)
            kind: TargetKind | None = action.missingTarget or (ref.type if ref else None)
            if (page and previous and page['type'] == previous['type'] and page['id'] != previous['id']
                    and (kind is None or kind == page['type'])
                    and explicit_context_scope(wording) is None
                    and not numbered_mentions(wording, request_kind=kind)
                    and not has_named_target(wording)):
                return ClarifyTask(message, 'target', page['type'], previous=previous)

            if asks_experiment_registration(wording) and not association_intent(wording):
                if _has_unique_grounded_target(wording, 'experiment', page, previous):
                    return RetryFeedback(
                        {'tool': 'The experiment target is uniquely grounded; call experiment_method directly.'},
                        unlock=frozenset({'tool', 'presentation', 'continuation', 'basis'}),
                    )
                promoted_plan = QueryPlan(
                    action=ObjectAction(
                        tool='experiment_method',
                        target=Target(mode='reference', type='experiment', reference='demonstrative'),
                        content='registration',
                    ),
                    presentation=proposal.presentation,
                )
                return ClarifyTask(message, 'target', 'experiment', plan=promoted_plan)

            if _has_unique_grounded_target(wording, kind, page, previous):
                return RetryFeedback(
                    {'tool': 'The target is uniquely grounded in the request; choose the read-only query tool instead of target clarification.'},
                    unlock=frozenset({'tool', 'presentation', 'continuation', 'basis'}),
                )
            return ClarifyTask(message, 'target', kind)

        if slot in ('record', 'condition', 'unit'):
            reason = (action.reason or '').strip()
            if (slot == 'condition'
                    and (not reason or _INTERNAL_REASON_CODE.fullmatch(reason))
                    and reason not in ('conditions_limit', 'condition_field_ambiguous', 'invalid_search_name_symbols')):
                field = deferred_condition_field(wording)
                if field:
                    return ClarifyTask(message, 'condition', condition_field=field)
            return DialogueReply(action, message)

        # Generic clarification (missingSlot is None and missingTarget is None).
        ref = typed_reference(wording)
        inferred_kind = ref.type if ref else None
        if (page and previous and page['type'] == previous['type'] and page['id'] != previous['id']
                and (inferred_kind is None or inferred_kind == page['type'])
                and explicit_context_scope(wording) is None
                and not numbered_mentions(wording, request_kind=inferred_kind)
                and not has_named_target(wording)):
            return ClarifyTask(message, 'target', page['type'], previous=previous)
        assoc = association_intent(wording, assumed_part=bool(page and page['type'] == 'part'))
        if assoc and assoc.clarification:
            return DialogueReply(
                DialogueAction(tool='clarification', missingSlot='relationship', reason=assoc.clarification),
                message,
            )
        if _has_unique_grounded_target(wording, inferred_kind, page, previous) and not _GRAIN_UNCERTAIN.search(semantic) and not _REL_UNCERTAIN.search(semantic):
            return RetryFeedback(
                {'tool': 'The request identifies a concrete target; choose the matching read-only query tool instead of generic clarification.'},
                unlock=frozenset({'tool', 'presentation', 'continuation', 'basis'}),
            )
        return DialogueReply(action, message)

    # action.tool == 'conversation'
    if pauses_lookup(message):
        return DialogueReply(DialogueAction(tool='conversation', reason='query_paused'), message)
    if is_readonly_or_external(message):
        return DialogueReply(DialogueAction(tool='unsupported', reason='readonly'), message)
    if (numbered_mentions(wording, literal_operands=True)
            or has_named_target(wording)
            or explicit_context_scope(wording) is not None
            or typed_reference(wording) is not None
            or _QUERY_CUE_FOR_CONVERSATION.search(semantic)):
        return RetryFeedback(
            {'tool': 'This message asks about GPCS data rather than small talk; choose the matching read-only tool.'},
            unlock=frozenset({'tool', 'presentation', 'continuation', 'basis'}),
        )
    reason = action.reason if action.reason in ('greeting', 'thanks', 'help', 'query_paused') else 'help'
    return DialogueReply(DialogueAction(tool='conversation', reason=reason), message)


def _bind_original_part(
    proposal: V2Proposal,
    pending: PendingDirectoryState,
    message: str,
) -> tuple[Target | None, SessionObject | None]:
    """Three-tier original part binding: pending.question ID -> pending.question name -> pending.page."""
    orig_wording = strip_inline_examples(pending.question)
    prior_ids = requested_object_ids(numbered_mentions(orig_wording, request_kind='part'), 'part')
    if not prior_ids:
        prior_assoc = association_intent(orig_wording, assumed_part=False)
        if prior_assoc and prior_assoc.target_ids:
            prior_ids = set(prior_assoc.target_ids)
    if len(prior_ids) == 1:
        pid = next(iter(prior_ids))
        return Target(mode='id', type='part', id=pid), {'type': 'part', 'id': pid}

    action = proposal.action
    if isinstance(action, ObjectAction) and action.target.type == 'part' and action.target.mode == 'name':
        if literal_entity_name(orig_wording, action.target.value or '', 'part'):
            return action.target.model_copy(deep=True), None

    if pending.page and pending.page['type'] == 'part':
        ref = typed_reference(orig_wording)
        if explicit_context_scope(orig_wording) == 'page' or (ref is not None and ref.type == 'part'):
            return Target(mode='reference', type='part', reference='page'), pending.page

    cur_ids = requested_object_ids(numbered_mentions(strip_inline_examples(message), request_kind='part'), 'part')
    if len(cur_ids) == 1:
        pid = next(iter(cur_ids))
        return Target(mode='id', type='part', id=pid), {'type': 'part', 'id': pid}
    return None, None


def check_association_clarification(
    proposal: V2Proposal,
    message: str,
    pending: PendingDirectoryState,
    page: SessionObject | None,
    previous: SessionObject | None,
) -> GuardOutcome:
    """Handle continuations after missing='relationship' or missing='result_kind' clarifications."""
    wording = strip_inline_examples(message)
    semantic = QUOTED_NAME.sub(' ', wording)

    if is_readonly_or_external(message):
        return DialogueReply(DialogueAction(tool='unsupported', reason='readonly'), message)
    if pauses_lookup(message):
        return DialogueReply(DialogueAction(tool='conversation', reason='query_paused'), message)
    if _NEW_TOPIC_SIGNAL.match(wording):
        return SwitchToNew()

    action = proposal.action
    if isinstance(action, (SearchAction, MethodAction, CatalogAction)):
        return SwitchToNew()

    if isinstance(action, DialogueAction):
        if action.tool == 'clarification':
            return ClarifyTask(pending.question, pending.missing, plan=pending.plan, keep_pending=True)
        return SwitchToNew()

    assert isinstance(action, ObjectAction)

    # Choosing all measurements of one specific experiment (option 2 of association_context_measurements).
    if action.tool == 'measurements' and action.target.type == 'experiment':
        exp_ids = requested_object_ids(numbered_mentions(wording, request_kind='experiment'), 'experiment')
        if exp_ids or has_named_target(wording) or explicit_context_scope(wording) is not None:
            return SwitchToNew()
        return ClarifyTask(pending.question, pending.missing, plan=pending.plan, keep_pending=True)

    if action.tool not in ('part_experiments', 'measurements') or action.target.type != 'part':
        return SwitchToNew()

    # Block unconfirmed, negated, or header-only replies from executing any read.
    if (_UNCONFIRMED_CHOICE.search(semantic)
            or _NEGATED_GRAIN.search(semantic)
            or (_DISPLAY_LABEL_ONLY.search(semantic) and not re.search(r'(?:列|给|查|show|list|use)', semantic, re.I))):
        return ClarifyTask(pending.question, pending.missing, plan=pending.plan, keep_pending=True)

    choice = confirmed_association_intent(pending.question, message)
    if choice is None:
        is_context_meas_pending = bool(
            pending.plan is not None and isinstance(pending.plan.action, DialogueAction)
            and pending.plan.action.reason == 'association_context_measurements'
        )
        if pending.missing == 'relationship' and not is_context_meas_pending:
            reply_assoc = association_intent(message, assumed_part=True)
            prior_assoc = association_intent(pending.question, assumed_part=True)
            if (reply_assoc and reply_assoc.explicit_scope and reply_assoc.clarification is None
                    and prior_assoc and prior_assoc.tool in ('part_experiments', 'measurements')):
                choice = replace(reply_assoc, tool=prior_assoc.tool)
    if choice is None or choice.tool not in ('part_experiments', 'measurements'):
        return ClarifyTask(pending.question, pending.missing, plan=pending.plan, keep_pending=True)

    if action.tool != choice.tool:
        return RetryFeedback(
            {'tool': f'Use {choice.tool} to fulfill the confirmed association choice.'},
            unlock=frozenset({'tool', 'target', 'relationshipKinds', 'presentation'}),
        )

    new_target, bound_target = _bind_original_part(proposal, pending, message)
    if new_target is None:
        return ClarifyTask(pending.question, 'target', 'part')

    selected_kinds = set(action.relationshipKinds)
    if len(selected_kinds) != len(action.relationshipKinds) or not selected_kinds:
        return RetryFeedback(
            {'relationshipKinds': 'relationshipKinds must be nonempty and distinct.'},
            unlock=frozenset({'relationshipKinds'}),
        )
    if choice.explicit_scope:
        if selected_kinds != set(choice.kinds):
            return RetryFeedback(
                {'relationshipKinds': f'Keep action.relationshipKinds={list(choice.kinds)} as confirmed.'},
                unlock=frozenset({'relationshipKinds'}),
            )
    else:
        if selected_kinds != BOTH:
            return RetryFeedback(
                {'relationshipKinds': 'Use both direct-records and context-records when no single relationship scope was restricted.'},
                unlock=frozenset({'relationshipKinds'}),
            )

    scope_issues = check_scope_and_grain(proposal, message, require_scope_grounding=False)
    if 'capacity' in scope_issues:
        return ClarifyTask(pending.question, pending.missing, plan=pending.plan, keep_pending=True)
    if 'relationshipKinds' in scope_issues and choice.explicit_scope:
        # Already verified against confirmed_association_intent (which inherits prior.kinds when appropriate).
        scope_issues.pop('relationshipKinds', None)
    if scope_issues:
        return RetryFeedback(scope_issues, unlock=frozenset(scope_issues))

    merged = _clean_plan(proposal)
    merged.action.target = new_target
    merged.continuation = 'clarification'
    merged.basis = None
    if (requests_complete(strip_inline_examples(pending.question)) or requests_complete(wording)) and merged.action.resultRange != 'all':
        merged.action.resultRange = 'all'
    resolved_page = pending.page if (new_target.mode == 'reference' and new_target.reference == 'page' and pending.page) else (page or pending.page)
    return ExecutePlan(
        merged, pending.question + '\n' + message,
        bound_target=bound_target, page=resolved_page,
    )


def check_unplanned_condition_clarification(
    proposal: V2Proposal,
    message: str,
    pending: PendingDirectoryState,
) -> GuardOutcome:
    """Handle non-search continuations after a planless missing='condition' clarification."""
    wording = strip_inline_examples(message)
    semantic = QUOTED_NAME.sub(' ', wording)

    if is_readonly_or_external(message):
        return DialogueReply(DialogueAction(tool='unsupported', reason='readonly'), message)
    if pauses_lookup(message):
        return DialogueReply(DialogueAction(tool='conversation', reason='query_paused'), message)
    if _NEW_TOPIC_SIGNAL.match(wording):
        return SwitchToNew()
    if _UNCONFIRMED_CHOICE.search(semantic):
        return ClarifyTask(pending.question, 'condition', keep_pending=True)
    if ambiguous_condition_value(pending.question, message):
        return DialogueReply(
            DialogueAction(tool='clarification', missingSlot='condition', reason='condition_field_ambiguous'),
            pending.question + '\n' + message,
        )

    action = proposal.action
    if isinstance(action, DialogueAction):
        if action.tool == 'clarification':
            return ClarifyTask(pending.question, 'condition', keep_pending=True)
        return SwitchToNew()

    if isinstance(action, MethodAction):
        outcome = check_method_search(proposal, pending.question + '\n' + message)
        if isinstance(outcome, ExecutePlan):
            return ExecutePlan(outcome.plan, pending.question + '\n' + message)
        return outcome

    if isinstance(action, CatalogAction):
        outcome = check_catalog_search(proposal, pending.question + '\n' + message)
        if isinstance(outcome, ExecutePlan):
            return ExecutePlan(outcome.plan, pending.question + '\n' + message)
        return outcome

    return SwitchToNew()
