"""Bind proposed part association reads to their target, scope and requested rows."""
import re

from assistant.application.agent.AssociationIntent import association_intent, requests_record_listing
from assistant.application.agent.QueryIntent import (
    QUOTED_NAME, display_operand, explicit_context_scope, numbered_mentions, requested_object_ids,
    without_format_examples,
)
from assistant.application.query.QueryPlan import ObjectAction, SessionObject, V2Proposal


BOTH = {'direct-records', 'context-records'}
_EACH_RECORD = re.compile(r'逐条|每(?:一)?条(?:测量|记录)|\b(?:each|every|per)\s+(?:measurement|record|reading)\b', re.I)
_EXPERIMENT_ROWS = re.compile(r'每(?:一)?个实验|按实验(?:去重|分组|归)|\b(?:per experiment|experiment IDs?|IDs? (?:of|for) experiments)\b', re.I)
_ALL = re.compile(r'(?:所有|全部|完整)(?:的)?(?:关联)?(?:实验|记录|清单)|\b(?:all|every)\s+(?:linked\s+|associated\s+)?(?:experiments?|records?)\b|\bcomplete\s+(?:list|set)\b', re.I)
_DIRECT = re.compile(r'直接(?:测|关联|引用)|只算直接|实测|\bdirect(?:ly)?\s+(?:measure\w*|link\w*|associat\w*)|\bmeasur\w* directly\b', re.I)
_BACKGROUND = re.compile(r'(?:经|通过|沿)(?:遗传|生物)?背景|背景关联|\b(?:genetic background|via (?:the )?context|context.only)\b', re.I)
_UNION = re.compile(r'(?:直接|实测)[^，。；;.!?]{0,35}(?:还是|和|与|及|或|、)[^，。；;.!?]{0,12}背景|\b(?:direct\w*|measurement)\b[^,.!?;]{0,48}\b(?:and|or)\b[^,.!?;]{0,25}\b(?:context|background)\b', re.I)
_FILTER = re.compile(r'(?:宿主|培养基|温度|浓度|\b(?:host|medium|temperature|concentration))\s*(?:等于|大于|小于|限定为|为|[=<>]|\b(?:equals?|above|below|greater|less)\b)', re.I)
_WRITE = re.compile(r'(?:请|帮我|现在)\s*(?:删除|上传|写入|修改数据库)|^\s*(?:please\s+)?(?:delete|upload|overwrite|insert)\b', re.I)
_NEGATED = re.compile(r'(?:例如|举例|示例|不是|不要|排除|\b(?:not|ignore|exclude|example))\s*[:：]?\s*$', re.I)
_EXCLUDED_SCOPE = re.compile(r'(?:排除|剔除|不要|不包括|\b(?:exclud(?:e|es|ing)|omit(?:ting)?|except))'
                             r'\s*([^,;.!?，。；！？\n]{1,80})', re.I)
_OMITTED_COLUMN = re.compile(
    r'\b(?:omit|exclude|remove|skip)\s+(?:the\s+)?(?:(?:genetic|biological)\s+)?'
    r'(?:background|context|direct|relationship)(?:\s+(?:association|type))?\s+(?:column|label|header)s?\b|'
    r'(?:排除|删除|去掉|不要)(?:显示)?(?:遗传|生物)?(?:背景|直接|关联)(?:类别|类型)?(?:这(?:一)?列|列名|列|栏|字段)', re.I)
_NAME_FRAGMENT = re.compile(r'(?:名(?:字|称)?[^，。；]{0,12}(?:包含|含有)|\bnames?\s+(?:(?:that|which)\s+)?contain\w*|\bname fragment\b)', re.I)
_DEICTIC = re.compile(r'本页|这页|当前|该元件|这个元件|它|上一|刚才|\b(?:this|current|previous|that|it|its|above)\b', re.I)


def part_read(proposal: V2Proposal) -> bool:
    action = proposal.action
    return isinstance(action, ObjectAction) and action.target.type == 'part' and action.tool in ('measurements', 'part_experiments')


def references_context(message: str) -> bool:
    return bool(_DEICTIC.search(message))


def requests_complete(message: str) -> bool:
    return bool(_ALL.search(message))


def _target_issue(proposal: V2Proposal, wording: str, page: SessionObject | None,
                  previous: SessionObject | None) -> str | None:
    target = proposal.action.target
    quotes = (proposal.targetQuote,) if proposal.targetQuote else ()
    mentions = numbered_mentions(wording, target_evidence=quotes, literal_operands=True)
    ids = requested_object_ids(mentions, 'part')
    if any(ref.type != 'part' for ref, _ in mentions) and not ids:
        return 'The request names a different entity type. Do not substitute the page or previous part.'
    if proposal.targetQuote and proposal.targetQuote not in wording:
        return 'The proposed target anchor does not occur in the current request.'
    if target.mode == 'id':
        if ids != {target.id}:
            return 'Bind the unique complete part identifier in the request. Ignore examples, labels and excluded IDs.'
    elif target.mode == 'name':
        name = target.value
        occurrences = list(re.finditer(r'(?<![A-Za-z0-9_])' + re.escape(name) + r'(?![A-Za-z0-9_])', wording, re.I))
        usable = [hit for hit in occurrences if not display_operand(wording[:hit.start()], wording[hit.end():])
                  and not _NEGATED.search(wording[:hit.start()])]
        if ids or len(usable) != 1 or target.match == 'contains' and not _NAME_FRAGMENT.search(wording):
            return 'Use the complete literal part name for an exact directory lookup or ask which part.'
    else:
        if ids or not _DEICTIC.search(wording):
            return 'A page or previous reference requires an explicit reference in the request.'
        source = explicit_context_scope(wording)
        if page and previous and page['type'] == previous['type'] and page['id'] != previous['id'] and not source:
            return 'The page and previous objects differ. Ask which part to use.'
        if source and target.reference not in ('demonstrative', source):
            return 'Bind the reference to the requested page or previous object.'
    return None


def check(proposal: V2Proposal, message: str, page: SessionObject | None,
          previous: SessionObject | None, *, selected: bool = False) -> dict[str, str]:
    action = proposal.action
    wording = without_format_examples(message)
    semantic = QUOTED_NAME.sub(' ', wording)
    issues = {}
    target_error = None if selected else _target_issue(proposal, wording, page, previous)
    if target_error:
        issues['target'] = target_error
    if proposal.unresolvedRequirements:
        issues['unresolvedRequirements'] = 'Resolve missing inputs before executing.'
    for field in ('recordId', 'chooseRelated', 'fields'):
        if getattr(action, field):
            issues[field] = f'{field} is incompatible with this association read. Preserve the other verified fields.'
    if _WRITE.search(semantic) or _FILTER.search(semantic):
        issues['capacity'] = 'This operation cannot perform writes or apply the requested data filter.'
    semantic = _OMITTED_COLUMN.sub(' ', semantic)
    intent = association_intent(semantic, assumed_part=True)
    if intent and intent.clarification:
        issues['capacity'] = 'Clarify the executable relationship or experiment-wide measurement scope.'
    kinds = set(action.relationshipKinds)
    if not kinds or len(kinds) != len(action.relationshipKinds):
        issues['relationshipKinds'] = 'Use a nonempty set of distinct relationship kinds.'
    else:
        expected = None
        if intent and intent.explicit_scope:
            expected = set(intent.kinds)
        for clause in _EXCLUDED_SCOPE.findall(semantic):
            direct = bool(_DIRECT.search(clause))
            context = bool(_BACKGROUND.search(clause) or re.search(r'背景|\bcontext\b', clause, re.I))
            if direct != context:
                expected = {'direct-records'} if context else {'context-records'}
                break
        if _UNION.search(semantic) and not re.search(r'仅|排除|只(?:要|看|收|算)|\b(?:only|except|exclude)\b', semantic, re.I):
            expected = BOTH
        if expected is None and _BACKGROUND.search(semantic) and not _DIRECT.search(semantic):
            expected = {'context-records'}
        if expected is not None and kinds != expected:
            issues['relationshipKinds'] = 'Retain the relationship limit or exclusion in the original request.'
        elif len(kinds) == 1 and expected is None and not selected:
            quote = proposal.scopeQuote
            marker = _DIRECT if 'direct-records' in kinds else _BACKGROUND
            if not quote or quote not in semantic or not marker.search(quote):
                issues['relationshipKinds'] = 'Ground the narrower scope in the request. Display instructions do not narrow the rows.'
    records = requests_record_listing(semantic) or bool(_EACH_RECORD.search(semantic))
    if records and action.tool != 'measurements':
        issues['tool'] = 'Return the requested individual measurements, not a deduplicated experiment list.'
    elif action.tool == 'measurements' and not records and _EXPERIMENT_ROWS.search(semantic):
        issues['tool'] = 'Use experiment rows. A measurement can describe the relationship instead of the requested output.'
    if _ALL.search(semantic) and action.resultRange != 'all':
        issues['resultRange'] = 'The request asks for the complete set. Preserve coverage and continuation.'
    return issues
