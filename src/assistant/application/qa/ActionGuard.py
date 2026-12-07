"""Bind proposed part association reads to their target, scope and requested rows."""
from dataclasses import dataclass
import re
from typing import Literal

from assistant.application.qa.AssociationIntent import (
    DOUBLE_NEGATION_PREFIX, POSTPOSED_EXCLUDE_ZH, SCOPE_PATH, association_intent, association_wording,
    requests_record_listing,
)
from assistant.application.qa.QueryIntent import (
    ENTITY, QUOTED_NAME, display_operand, explicit_context_scope, numbered_mentions, requested_object_ids,
    strip_inline_examples, typed_reference, without_format_examples,
)
from assistant.application.query.QueryPlan import (
    DialogueAction, MissingSlot, ObjectAction, PlannedQuery, QueryPlan, SessionObject, Target, TargetKind, V2Proposal,
)


@dataclass(frozen=True)
class ExecutePlan:
    plan: QueryPlan
    question: str
    requested_fields: tuple[str, ...] = ()
    bound_target: SessionObject | None = None
    page: SessionObject | None = None


@dataclass(frozen=True)
class ClarifyTask:
    question: str
    missing: MissingSlot
    target: TargetKind | None = None
    plan: QueryPlan | None = None
    previous: SessionObject | None = None
    revision_base: PlannedQuery | None = None
    condition_field: str | None = None
    condition_options: tuple[str, str] | None = None
    keep_pending: bool = False
    failed_target: Target | Literal['ambiguous'] | None = None


@dataclass(frozen=True)
class DialogueReply:
    action: DialogueAction
    question: str


@dataclass(frozen=True)
class RetryFeedback:
    issues: dict[str, str]
    unlock: frozenset[str] = frozenset()


@dataclass(frozen=True)
class SwitchToNew:
    pass


@dataclass(frozen=True)
class HandoffLegacy:
    plan: QueryPlan
    clear_pending: bool = False


GuardOutcome = ExecutePlan | ClarifyTask | DialogueReply | RetryFeedback | SwitchToNew | HandoffLegacy


BOTH = {'direct-records', 'context-records'}
_EACH_RECORD = re.compile(
    r'逐条|每(?:一)?条(?:测量|记录)|'
    r'\b(?:each|every|per)\s+(?:measurement|record|reading)\b|'
    r"(?<!\bnot\s)(?<!n't\s)(?<!n’t\s)\b(?:show|list|return|give)\s+(?:(?:me|all|every|each|the)\s+)*measurements?\b|"
    r'\b(?:record\s+IDs?|raw\s+values?|saved\s+values?|numerical\s+(?:results?|readings?|values?))\b|'
    r'\bwith\s+measurements\s*[.!?]?\s*$', re.I,
)
_EXPERIMENT_ROWS = re.compile(
    r'每(?:一)?个实验|按实验(?:去重|分组|归)|哪些实验|'
    r'\b(?:which\s+(?:experiments?|assays?|studies)|any\s+(?:experiments?|assays?|stud(?:y|ies))|'
    r'(?:each|every|per)\s+(?:experiment|assay|study)|'
    r'(?:experiment|assay|study)\s+IDs?|IDs?\s+(?:of|for)\s+(?:experiments?|assays?|studies))\b', re.I,
)
_ALL = re.compile(
    r'(?:所有|全部|完整)(?:的)?(?:关联)?(?:实验|记录|清单)|'
    r'\b(?:all|every)\s+(?:(?:linked|associated|catalog(?:ed)?)\s+)*(?:experiments?|assays?|stud(?:y|ies)|records?)\b|'
    r'\bcomplete\s+(?:list|set)\b', re.I,
)
_DIRECT_TERM = re.compile(
    r'(?:非|不|未)直接|直接(?:测|定量|检测|表征|评估|关联|联系|引用|涉及|标记|作用|记录|连接|连到|对应|的)|实测|'
    r'\bdirect(?:ly)?(?:\s+(?:on|against|targeting|measur\w*|quantif\w*|assay\w*|test\w*|characteriz\w*|evaluat\w*|assess\w*|profil\w*|'
    r'link\w*|associat\w*|relat\w*|referenc\w*|cit\w*|record\w*|connected|ones?|'
    r'us(?:e[sd]?|ing)\s+(?:(?:this|that|the)\s+)?(?:parts?(?!\s+(?:names?|titles?|ids?|numbers?|labels?|headers?|headings?|columns?)\b)|it)\b)'
    r'|[-\s]+(?:only|records?|measurements?|links?|associations?|relationships?|matches?|experiments?|assays?|stud(?:y|ies))\b)|'
    r'\bdirect(?=\s+(?:and|or)\s+(?:(?:genetic|biological)[-\s]+)?(?:background|context)\b)|'
    r'\b(?:measur\w*|quantif\w*|assay\w*|test\w*|characteriz\w*|evaluat\w*|assess\w*|profil\w*|recorded|linked|associated|referenced|used)\s+directly\b|\bnon-direct\b', re.I,
)
_CONTEXT_ZH = r'(?:(?:表达框|质粒|载体)\s*[/／、]\s*)?(?:(?:遗传|生物)?背景|(?:遗传|生物|基因)?上下文)'
_CONTEXT_TERM = re.compile(
    r'(?:(?:经(?:由|过)?|通过|沿|由)\s*)?(?:遗传|生物)?背景(?:关联|联系|关系|匹配|记录|测量|实验|的|连)|'
    r'(?:(?:经(?:由|过)?|通过|沿|由)\s*)(?:(?:表达框|质粒|载体)\s*[/／、]\s*)?(?:遗传|生物|基因)?上下文(?:关联|联系|关系|匹配|记录|测量|实验|的|连)?|'
    r'(?:(?:表达框|质粒|载体)\s*[/／、]\s*)?(?:遗传|生物|基因)?上下文(?:关联|联系|关系|匹配|记录|测量|实验|连)|'
    r'(?:遗传|生物)(?:背景|上下文)|间接(?:关联|联系|记录|测量|实验|的)|'
    r'\b(?:(?:via|through)\s+(?:(?:a|the|its)\s+)?(?:(?:genetic|biological)\s+)?(?:contexts?|backgrounds?)|'
    r'(?:genetic|biological)[-\s]+(?:contexts?|backgrounds?)|'
    r'context(?:ual)?[-\s]+(?:only|records?|measurements?|links?|associat\w*|relat\w*|matches?|experiments?|assays?|ones?)|'
    r'contextually\s+(?:associated|related|linked)|'
    r'background[-\s]+(?:only|records?|measurements?|links?|associat\w*|relat\w*|matches?|experiments?|assays?)|'
    r'indirect(?:ly)?[-\s]+(?:associated|related|linked|records?|measurements?|ones?)|non-context)\b', re.I,
)
_BACKGROUND = re.compile(rf'(?:经(?:由|过)?|通过|沿|由){_CONTEXT_ZH}|(?:背景|上下文)关联|\b(?:genetic background|via (?:the )?context|context.only)\b', re.I)
_UNION = re.compile(
    rf'(?:直接|实测)[^，。；;.!?]{{0,35}}(?:还是|和|与|及|或|、)[^，。；;.!?]{{0,18}}{_CONTEXT_ZH}|'
    rf'{_CONTEXT_ZH}[^，。；;.!?]{{0,20}}(?:还是|和|与|及|或|、)[^，。；;.!?]{{0,16}}(?:直接|实测)|'
    rf'不仅[^。；;！？!?\n]{{0,30}}(?:直接|实测)[^。；;！？!?\n]{{0,20}}[也还][^。；;！？!?\n]{{0,20}}{_CONTEXT_ZH}|'
    r'\b(?:direct\w*|measurement)\b[^,.!?;]{0,48}\b(?:and|or)\b[^,.!?;]{0,25}\b(?:context|background)\b|'
    r'\b(?:context|background)\b[^,.!?;]{0,35}\b(?:and|or)\b[^,.!?;]{0,35}\bdirect(?:ly)?\b|'
    r'\bnot\s+(?:only|just)\b[^.!?;]{0,40}\bdirect\w*\b[^.!?;]{0,30}\balso\b[^.!?;]{0,30}\b(?:context|background)\b', re.I,
)
_FILTER = re.compile(r'(?:宿主|培养基|温度|浓度|\b(?:host|medium|temperature|concentration))\s*(?:等于|大于|小于|限定为|为|[=<>]|\b(?:equals?|above|below|greater|less)\b)', re.I)
WRITE_INTENT = re.compile(
    r'(?:请|帮我|现在)\s*(?:删除|上传|写入|修改数据库|保存新值)|'
    r'(?:写入|修改|更新|覆盖)\s*数据库|保存新值|'
    r'^\s*(?:please\s+)?(?:delete|upload|overwrite|insert|save\s+(?:a\s+)?new\s+value)\b',
    re.I,
)
_SAFE_READ_PHRASE = re.compile(
    r'保存的值|已保存的值|(?<!修改)(?<!更新)(?<!删除)(?<!覆盖)(?<!改写)原(?:始)?值|登记的值|存储的值|'
    r'\b(?<!modify\s)(?<!update\s)(?<!delete\s)(?:saved|stored|raw|recorded)\s+values?\b',
    re.I,
)
_EXTERNAL_OR_WRITE = re.compile(
    r'(?:写入|上传|覆盖|插入|新增|创建)(?:\s*(?:数据库|数据|记录|实验|元件|方法|新值|到))|'
    r'(?:修改|更新|删除)(?:\s*(?:数据库|原值|测量值|实验|元件|方法|数据记录))|'
    r'(?:测量值|原值|数值|记录|实验|元件|方法)[^，,。；;！？!?\n]{0,8}(?:修改|更新|改写)(?:为|成)|'
    r'(?:请|帮我|现在)\s*(?:写入|保存新值|上传|删除数据库|覆盖|插入)|'
    r'并\s*(?:上传|保存|写入|删除|修改)|'
    r'调用(?:其他|外部)(?:的)?(?:API|接口|服务)|外部(?:API|接口|数据库|来源|网站)|'
    r'https?://|'
    r'\b(?:pubmed|google\s+scholar|external\s+(?:api|database|source|service)|other\s+api)\b|'
    r'\b(?:delete|upload|overwrite|insert|modify|update)\s+(?:the\s+)?(?:experiment|part|method|record|value|data|it)\b|'
    r'\bsave\s+(?:it|the\s+new|a\s+new)\b',
    re.I,
)
_WRITE = WRITE_INTENT


def is_readonly_or_external(message: str) -> bool:
    """Return True when message asks for a write operation or external API/source outside GPCS read-only scope."""
    wording = strip_inline_examples(message)
    semantic = QUOTED_NAME.sub(' ', wording)
    masked = _SAFE_READ_PHRASE.sub(' ', semantic)
    return bool(WRITE_INTENT.search(masked) or _EXTERNAL_OR_WRITE.search(masked))


AFTER_TABLE = re.compile(
    r'(?:来源|出处|链接)[^，,。；;！？!?\n]{0,12}(?:表(?:格)?(?:[的之])?(?:后|下|外)|(?:放|列|附|写|置|挪|移)(?:在|于|到|至)?(?:下面|下方|底部|后面))|'
    r'表(?:格)?(?:[的之])?(?:后|下|外)[^，,。；;！？!?\n]{0,12}(?:来源|出处|链接)|'
    r'(?:sources?|links?|references?|citations?)[^,.!?;:\n]{0,24}\b(?:after|below|beneath|under|outside)\s+(?:the\s+)?table\b|'
    r'\b(?:after|below|beneath|under|outside)\s+(?:the\s+)?table\b[^,.!?;:\n]{0,24}(?:sources?|links?|references?|citations?)\b|'
    r'(?:sources?|links?|references?|citations?)\s+(?:(?:go|placed|listed|attached|separately)\s+)?(?:underneath|at\s+the\s+bottom|below(?=\s*(?:[,.!?;:\n]|$)))|'
    r'\bin\s+(?:the\s+)?table\s*[,;]?\s*(?:then|followed\s+by)\s+(?:the\s+)?(?:source\s+links?|sources?|citations?)\b',
    re.I,
)


def normalize_source_placement(plan: QueryPlan, message: str, *, previous: QueryPlan | None = None) -> None:
    """Keep sourcePlacement='afterTable' only when explicitly requested or inherited from a prior turn."""
    semantic = QUOTED_NAME.sub(' ', without_format_examples(message))
    if AFTER_TABLE.search(semantic):
        plan.presentation.sourcePlacement = 'afterTable'
    elif plan.presentation.sourcePlacement == 'afterTable':
        if not (previous is not None and previous.presentation.sourcePlacement == 'afterTable'):
            plan.presentation.sourcePlacement = 'default'
_NEGATED = re.compile(r'(?:例如|举例|示例|不是|不要|排除|\b(?:not|ignore|exclude|example))\s*[:：]?\s*$', re.I)
_PAREN_INTERJECTION = re.compile(
    r'[，,]\s*(?:in\s+fact|actually|specifically|that\s+is|i\.e\.|namely|indeed|事实上|实际上|也就是说|即)\s*[，,]', re.I,
)
_INTERNAL_NEG_TERM = re.compile(r'(?:非|不|未)直接|\bnon-(?:direct|context)\b', re.I)
_DOUBLE_NEGATION_PHRASE = re.compile(
    r"(?:不要|别|不用|不必|无需|不能|不可|不得|非|不|"
    r"\b(?:do\s+not|don['’]t|cannot|can['’]t|never|not|without))\s*"
    r"(?:把|将)?\s*(?:排除|剔除|忽略|省略|去掉|除去|"
    r"\b(?:exclud\w*|omit\w*|leav(?:e|ing)\s+out|filter(?:ing)?\s+out|drop(?:ping)?|skip(?:ping)?)\b)", re.I,
)
_NEGATED_ONLY_CLAUSE = re.compile(
    r"(?:不要|并非|不是|不)\s*(?:只|仅|限(?:于|定为))|\bnot\s+(?:only|just)\b|"
    r"\b(?:(?:do\s+not|don['’]t|never)\s+(?:limit|restrict)(?:\s+(?:the\s+|this\s+|these\s+|our\s+|my\s+)?\w+){0,3}\s+to|"
    r"(?:not|never)\s+(?:limited|restricted)\s+to)\s+(?:direct|context|background)[-\s]+only\b",
    re.I,
)
_POSTPOSED_EXCLUDE_ZH_TAIL = re.compile(
    r'^[^,，;.!?。；！？\n]{0,12}?' + POSTPOSED_EXCLUDE_ZH.pattern[1:],
)
_POSTPOSED_EXCLUDE_EN_TAIL = re.compile(
    r'^[^,，;.!?。；！？\n]{0,40}\b(?:is|are|were|should\s+be|must\s+be|be)\s+'
    r'(?:excluded|omitted|dropped|left\s+out|filtered\s+out|skipped)\b', re.I,
)
_POSTPOSED_DOUBLE_NEG = re.compile(
    r'^[^,，;.!?。；！？\n]{0,40}\b(?:is|are|were|should\s+be|must\s+be|be)\s+'
    r'(?:not|never)\s+(?:excluded|omitted|dropped|left\s+out|filtered\s+out|skipped)\b', re.I,
)
_NO_SCOPE_NEG = (
    r'\bno\b(?=\s*(?:$|'
    r'(?:(?:non-)?(?:direct\w*|indirect\w*|context\w*|background\w*|genetic|biological|'
    r'other|such|further|more|associated|linked|related)\b|'
    r'(?:records?|measurements?|experiments?|associations?|links?|matches?|rows?|ones?)\b)))'
)
_QUOTE_DROP_SKIP = (
    r'\b(?:drop(?:s|ped|ping)?|skip(?:s|ped|ping)?)'
    r'(?=\s+(?:(?:all|the|any|those|such|only)\s+)*'
    r'(?:(?:non-)?(?:direct\w*|indirect\w*|context\w*|background\w*|genetic|biological)\b(?!(?:\s+\w+)?\s+(?:page|tab|view|pane)\b)|'
    r'(?:experiments?|assays?|stud(?:y|ies)|associations?|links?|relationships?|records?|measurements?)\b(?!\s+(?:page|tab|view|pane)\b)))'
)
_LOCAL_DROP_SKIP = (
    r'\b(?:drop(?:s|ped|ping)?|skip(?:s|ped|ping)?)(?:\s+(?:all|the|any|those|such|only))*'
    r'(?:\s+(?:experiments?|assays?|stud(?:y|ies)|records?|measurements?|rows?)(?!\s+(?:page|tab|view|pane)\b)'
    r'\s+(?:(?:with|having)\s+(?:(?:a|the)\s+)?|(?:made|recorded|taken|associated|related|linked|that|which)\s+)?)?\s*$'
)
_SCOPE_NEGATION_TOKEN = re.compile(
    r'排除|剔除|不要|不包括|不包含|不能|不可|不得|非|不是|不算|不含|不计入|除去|没有|未曾|'
    r'(?:不|未)\s*(?=直接|实测|经|通过|背景|上下文|间接)|'
    r"\b(?:exclud\w*|omit\w*|leav(?:e[sd]?|ing)\s+out|left\s+out|filter(?:s|ed|ing)?\s+out|"
    r"except|without|not|never|cannot|can['’]t|"
    rf"(?:don|doesn|didn|isn|aren|wasn|weren|won)['’]t)\b|{_QUOTE_DROP_SKIP}|{_NO_SCOPE_NEG}|\bnon-",
    re.I,
)
_DIRECT_PREFIX_NEG = re.compile(r'(?:\bnon-|(?:非|不|未)\s*)$', re.I)
_LOCAL_SCOPE_NEGATION = re.compile(
    r'排除|剔除|不要|不包括|不包含|不能|不可|不得|不是|不算|不含|不计入|除去|没有|未曾|'
    r"\b(?:exclud(?:e|es|ing)|omit(?:ting)?|leav(?:e[sd]?|ing)\s+out|left\s+out|filter(?:s|ed|ing)?\s+out|"
    r"except|without|not|never|cannot|can['’]t|"
    rf"(?:don|doesn|didn|isn|aren|wasn|weren|won)['’]t)\b|{_LOCAL_DROP_SKIP}|{_NO_SCOPE_NEG}", re.I,
)
_ONLY_COMPOUND = re.compile(r'[-\s]only\b', re.I)
_ADDITIVE_INCLUDE = re.compile(
    r'(?:^|\b)(?:include|including|add|adding|count|counting|also)\b|\btoo\b|\bas\s+well\b|也|以及|都算|计入',
    re.I,
)
_SCOPE_CLAUSE_END = re.compile(r'[，,。；;！？!?\n]|\.(?=\s|$)')
_REQUEST_VERBS = frozenset({
    'show', 'give', 'list', 'return', 'want', 'need', 'include', 'display', 'report', 'provide', 'keep',
})
_CONTRAST_SPLIT = re.compile(
    r'\b(?:but|rather|instead)\b|而是|但是?|不过|'
    r'(?:(?P<prev>\b[A-Za-z]+)\s+)?\band\s+(?=(?:show|give|list|return|want|need|include|display|report|provide|keep|only)\b)',
    re.I,
)
_DISPLAY_CONTEXT = re.compile(
    r'表头|列名|列标题|'
    r'\b(?:column\s+(?:label|header|heading|name|title|named|called|labeled|labelled)|'
    r'table\s+(?:header|heading|title)|as\s+(?:a|the)\s+(?:column|header|heading|label))\b', re.I,
)
_V2_DISPLAY_VERBS = re.compile(
    r'(?P<drop>直接)\s*(?=把[^，,。；;！？!?\n]{0,24}(?:列(?:出来?|给(?:我)?)|给(?:出|我)|展示|显示|输出|返回))|'
    r'(?P<drop2>直接\s*标(?:出|记))\s*(?=(?:(?:该|这(?:个|项)|那(?:个|项))?\s*(?:元件|实验|记录|方法)'
    r'(?:[和与及、]\s*(?:元件|实验|记录|方法))*)\s*(?:的\s*)?(?:名(?:称|字)?|编号|ID\b))|'
    r'直接\s*(?:列(?:出来?|给(?:我)?)|给(?:出|我)|展示|显示|输出|返回)|'
    r'\bdirectly\s+(?:list|show|display|give|return)\b'
    r'(?=\s+(?:(?:all|every|each|the|associated|linked|related)\s+)*(?:experiments?|measurements?|records?|IDs?|sources?|results?|them)\b)|'
    r'\b(?:list|show|display|give|return)\b'
    r'(?:(?!\b(?:measur\w*|referenc\w*|cit\w*|us(?:e[sd]?|ing)|made)\b)[^,.!?;]){0,60}'
    r'\b(?P<drop3>directly)\b(?=\s*(?:[,.;!?]|$))', re.I,
)
_V2_LABEL_PHRASE = (
    r'(?:(?:genetic|biological)[-\s]+)?(?:direct|background|context)'
    r'(?:[-\s]+(?:only|associations?|links?|relations?|records?|measurements?))?'
)
_V2_BARE_LABELS = re.compile(
    r'(?:表头|列名)\s*(?:写(?:成|为)?|设(?:成|为)?|用|叫|为|是|标注|标明|标清|[:：])\s*(?:直接|背景|上下文|间接)(?:关联|联系|测量|记录)?|'
    rf'\b(?:{_V2_LABEL_PHRASE}\s+as\s+(?:(?:a|the)\s+)?(?:caption|column(?:\s+(?:heading|name|label))?|(?:table\s+)?(?:header|heading|title))|'
    rf'(?:label|mark|name|title)\s+(?:the\s+)?(?:(?:column|table)\s+)?(?:column|header|heading|label|title)\s+(?:as\s+)?{_V2_LABEL_PHRASE}|'
    rf'(?:column|header|heading|field)\s+(?:named|called|labeled|labelled|titled)\s+{_V2_LABEL_PHRASE})\b',
    re.I,
)
_OMITTED_COLUMN = re.compile(
    r"\b(?:omit(?:ting)?|exclud(?:e|es|ing)|remov(?:e|es|ing)|skip(?:ping)?|drop(?:ping)?|hid(?:e|ing)|"
    r"(?:do\s+not|don['’]t)\s+(?:show|include|display)|without(?:\s+showing)?)\s+(?:the\s+)?"
    r'(?:(?:genetic|biological)\s+)?(?:background|context|direct|relationship)'
    r'(?:\s+(?:associations?|links?|records?|measurements?|type|info|information|status|kind))?\s+(?:column|label|header|heading|field)s?\b|'
    r'(?:排除|删除|去掉|去除|省略|忽略|不(?:要|用|必)?(?:显示|展示|列出|包含)?)(?:显示)?'
    r'(?:遗传|生物)?(?:背景|上下文|直接|关联)(?:类别|类型|信息|关系)?(?:这(?:一)?列|列名|表头|列|栏|字段)', re.I,
)
_ONLY_SCOPE = re.compile(
    rf'(?:仅|只)(?:要|看|收|算|查|列出?|保留)?\s*(?:直接|实测|(?:经(?:由|过)?|通过|由)?{_CONTEXT_ZH})|'
    r'\b(?:only|solely)\s+(?:(?:the|those)\s+)?(?:direct\w*|context\w*|background\w*|(?:via|through)\s+(?:the\s+)?(?:genetic\s+)?(?:context|background))\b|'
    r'\b(?:direct|context|background)[-\s]+only\b',
    re.I,
)
_ONLY_PREFIX = re.compile(
    r'(?:仅|只)(?:要|看|收|算|查|列出?|保留|包[括含]|含)?\s*$|'
    r'\b(?:only|solely)\s+(?:including\s+)?(?:(?:the|those|experiments?|records?|measurements?)\s+){0,2}$', re.I,
)
_QUOTE_PAIRS = (('「', '」'), ('『', '』'), ('“', '”'), ('"', '"'), ('‘', '’'), ("'", "'"), ('《', '》'), ('`', '`'))
_NAME_FRAGMENT = re.compile(r'(?:名(?:字|称)?[^，。；]{0,12}(?:包含|含有)|\bnames?\s+(?:(?:that|which)\s+)?contain\w*|\bname fragment\b)', re.I)
_DEICTIC = re.compile(r'本页|这页|当前|该元件|这个元件|它|上一|刚才|\b(?:this|current|previous|that|it|its|above)\b', re.I)
_ANY_ENTITY_DEICTIC = re.compile(
    rf'本页|这页|当前|上一|刚才|它|(?:该|这(?:个|项)|那(?:个|项))\s*(?:{ENTITY}|样本)|'
    r'\b(?:this|current|previous|that|it|its|above)\b',
    re.I,
)
_CHOOSE_RELATED_CUE = re.compile(
    r'哪(?:一个|个)?样本|有哪些样本|哪(?:一个|个)?关联实验|\bwhich\s+(?:sample|experiment)\b',
    re.I,
)
_BOTH_WIDENING = re.compile(
    r'两类(?:关联|关系)?(?:都|均|全部|一起|全(?:要|看|列|查|收))|'
    rf'(?:直接|实测)和{_CONTEXT_ZH}(?:都|均|全部)|'
    r'\bboth\s+(?:(?:relationship|association)\s+)?(?:kinds?|types?|scopes?)\b|'
    r'\b(?:include|show|use|restore|all)\s+both\b',
    re.I,
)


def part_read(proposal: V2Proposal) -> bool:
    action = proposal.action
    return isinstance(action, ObjectAction) and action.target.type == 'part' and action.tool in ('measurements', 'part_experiments')


def references_context(message: str) -> bool:
    return bool(_DEICTIC.search(message))


def references_context_any_kind(message: str) -> bool:
    return bool(_ANY_ENTITY_DEICTIC.search(message) or typed_reference(message) is not None)


def choose_related_cue(message: str) -> bool:
    return bool(_CHOOSE_RELATED_CUE.search(message))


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
        if ids:
            return 'An explicit numeric part ID is present in the request; use target.mode="id" instead of mode="name".'
        name = target.value
        occurrences = list(re.finditer(r'(?<![A-Za-z0-9_])' + re.escape(name) + r'(?![A-Za-z0-9_])', wording, re.I))
        usable = [hit for hit in occurrences if not display_operand(wording[:hit.start()], wording[hit.end():])
                  and not _NEGATED.search(wording[:hit.start()])]
        if len(usable) != 1 or target.match == 'contains' and not _NAME_FRAGMENT.search(wording):
            return 'Use the complete literal part name for an exact directory lookup or ask which part.'
    else:
        source = explicit_context_scope(wording)
        bound = page if target.reference == 'page' else previous if target.reference == 'previous' else None
        confirms_ref = bool(
            ids and bound is not None and bound['type'] == 'part'
            and source == target.reference and ids == {bound['id']}
        )
        if (ids and not confirms_ref) or not _DEICTIC.search(wording):
            return 'A page or previous reference requires an explicit reference in the request.'
        if page and previous and page['type'] == previous['type'] and page['id'] != previous['id'] and not source:
            return 'The page and previous objects differ. Ask which part to use.'
        if source and target.reference not in ('demonstrative', source):
            return 'Bind the reference to the requested page or previous object.'
    return None


def _mask_display_span(match: re.Match[str]) -> str:
    for group in ('drop', 'drop2', 'drop3'):
        if match.group(group) is not None:
            start = match.start(group) - match.start()
            end = match.end(group) - match.start()
            text = match[0]
            return text[:start] + ' ' * (end - start) + text[end:]
    return ' ' * len(match[0])


def _scope_wording(message: str) -> str:
    return _V2_DISPLAY_VERBS.sub(_mask_display_span, association_wording(message))


def _scope_quotes(proposal: V2Proposal) -> tuple[str | None, list[str]]:
    req_quotes = [
        item.quote for item in proposal.requirements
        if item.role == 'filter' and SCOPE_PATH.fullmatch(item.path)
    ]
    if proposal.scopeQuote is not None:
        return proposal.scopeQuote, req_quotes
    return (req_quotes[0] if req_quotes else None), req_quotes


def _unwrap_quote(text: str) -> str:
    value = text.strip()
    for left, right in _QUOTE_PAIRS:
        if len(value) >= 2 and value.startswith(left) and value.endswith(right):
            return value[1:-1].strip()
    return value


def _local_before(prefix: str) -> str:
    start = 0
    for match in _CONTRAST_SPLIT.finditer(prefix):
        prev = match.group('prev')
        if prev and prev.casefold() in _REQUEST_VERBS:
            continue
        start = match.end()
    return prefix[start:]


_INCLUSIVE_EXAMPLE_PREFIX = re.compile(
    r'(?:包括|包含|含|\bincluding\b)\s*(?:(?:the|those|any)\s+)?$',
    re.I,
)
_INCLUSIVE_DISALLOWED_BEFORE = re.compile(
    r'(?:不|勿|非|没(?:有)?|未|只|仅|唯|\b(?:only|solely|not|never|no|without)\b)\s*$',
    re.I,
)


def _scope_polarity(clause: str, local_before: str, clause_after: str) -> str:
    if _DISPLAY_CONTEXT.search(clause):
        return 'display'
    if (_NEGATED_ONLY_CLAUSE.search(clause) or _DOUBLE_NEGATION_PHRASE.search(local_before)
            or _POSTPOSED_DOUBLE_NEG.match(clause_after)):
        return 'inclusive'
    negated_after = bool(_POSTPOSED_EXCLUDE_ZH_TAIL.match(clause_after) or _POSTPOSED_EXCLUDE_EN_TAIL.match(clause_after))
    if negated_after and DOUBLE_NEGATION_PREFIX.search(local_before):
        return 'inclusive'
    negated_before = bool(_DIRECT_PREFIX_NEG.search(local_before) or _LOCAL_SCOPE_NEGATION.search(local_before))
    if negated_before or negated_after:
        return 'negated'
    inc = _INCLUSIVE_EXAMPLE_PREFIX.search(local_before)
    if inc and not _INCLUSIVE_DISALLOWED_BEFORE.search(local_before[:inc.start()]):
        return 'inclusive'
    return 'positive'


def _analyze_scope(scope_semantic: str) -> tuple[set[str], set[str], set[str], set[str], set[str]]:
    positive: set[str] = set()
    negated: set[str] = set()
    exclusive: set[str] = set()
    inclusive: set[str] = set()
    display: set[str] = set()
    normalized = _PAREN_INTERJECTION.sub(lambda m: ' ' * len(m[0]), scope_semantic)
    for clause in _SCOPE_CLAUSE_END.split(normalized):
        if not clause.strip():
            continue
        for kind, term in (('direct-records', _DIRECT_TERM), ('context-records', _CONTEXT_TERM)):
            for match in term.finditer(clause):
                local_before = _local_before(clause[:match.start()])
                clause_after = clause[match.end():]
                polarity = _scope_polarity(clause, local_before, clause_after)
                internal_neg = bool(_INTERNAL_NEG_TERM.search(match[0]))
                other = 'context-records' if kind == 'direct-records' else 'direct-records'
                if polarity == 'display':
                    display.add(other if internal_neg else kind)
                    continue
                if polarity == 'inclusive':
                    inclusive.add(other if internal_neg else kind)
                    continue
                external_neg = polarity == 'negated'
                if internal_neg and external_neg:
                    negated.add(other)
                    positive.add(kind)
                elif internal_neg or external_neg:
                    negated.add(kind)
                else:
                    positive.add(kind)
                    if _ONLY_PREFIX.search(local_before) or (_ONLY_COMPOUND.search(match[0]) and not _ADDITIVE_INCLUDE.search(clause)):
                        exclusive.add(kind)
    return positive, negated, exclusive, inclusive, display


def _resolves_combined_scope(text: str, kind: str) -> bool:
    pos, neg, excl, incl, disp = _analyze_scope(text)
    if neg == BOTH or (pos & neg) or len(excl) > 1 or incl or disp:
        return False
    return neg == BOTH - {kind} or excl == {kind}


def _grounded_scope(quote: str | None, scope_semantic: str, kind: str) -> bool:
    if not quote or not quote.strip():
        return False
    probe = _unwrap_quote(quote)
    if not probe or _DISPLAY_CONTEXT.search(probe) or _NEGATED_ONLY_CLAUSE.search(probe) or _DOUBLE_NEGATION_PHRASE.search(probe):
        return False
    has_direct = bool(_DIRECT_TERM.search(probe))
    has_context = bool(_CONTEXT_TERM.search(probe))
    if not has_direct and not has_context:
        return False
    combined = has_direct and has_context
    if combined and not _resolves_combined_scope(probe, kind):
        return False
    internal_neg_in_quote = bool(_INTERNAL_NEG_TERM.search(probe))
    external_neg_in_quote = bool(_SCOPE_NEGATION_TOKEN.search(_INTERNAL_NEG_TERM.sub(' ', probe)))
    normalized = _PAREN_INTERJECTION.sub(lambda m: ' ' * len(m[0]), scope_semantic)
    left = r'(?<![A-Za-z0-9_])' if probe[0].isascii() and (probe[0].isalnum() or probe[0] == '_') else ''
    right = r'(?![A-Za-z0-9_])' if probe[-1].isascii() and (probe[-1].isalnum() or probe[-1] == '_') else ''
    pattern = re.compile(left + re.escape(probe) + right)
    for match in pattern.finditer(scope_semantic):
        before = scope_semantic[:match.start()]
        after = scope_semantic[match.end():]
        if display_operand(before, after):
            continue
        norm_before = normalized[:match.start()]
        norm_after = normalized[match.end():]
        clause_start = 0
        for sep in _SCOPE_CLAUSE_END.finditer(norm_before):
            clause_start = sep.end()
        tail_end = _SCOPE_CLAUSE_END.search(norm_after)
        clause_after = norm_after[:tail_end.start()] if tail_end else norm_after
        clause = normalized[clause_start:match.end() + len(clause_after)]
        if combined:
            if _resolves_combined_scope(clause, kind):
                return True
            continue
        local_before = _local_before(normalized[clause_start:match.start()])
        polarity = _scope_polarity(clause, local_before, clause_after)
        if polarity in ('display', 'inclusive'):
            continue
        negated_before = polarity == 'negated'
        if external_neg_in_quote and (negated_before or DOUBLE_NEGATION_PREFIX.search(local_before)):
            continue
        negated = internal_neg_in_quote ^ external_neg_in_quote ^ negated_before
        if kind == 'direct-records' and ((has_direct and not negated) or (has_context and negated)):
            return True
        if kind == 'context-records' and ((has_context and not negated) or (has_direct and negated)):
            return True
    return False


def has_scope_intent(message: str) -> tuple[bool, bool]:
    """Return (has_any_scope_intent, is_both_widening) for an association turn."""
    cleaned_message = _V2_BARE_LABELS.sub(
        lambda m: ' ' * len(m[0]), _OMITTED_COLUMN.sub(lambda m: ' ' * len(m[0]), message),
    )
    scope_semantic = _scope_wording(cleaned_message)
    if _BOTH_WIDENING.search(scope_semantic):
        return True, True
    positive, negated, exclusive, inclusive, _ = _analyze_scope(scope_semantic)
    if positive or negated or exclusive or inclusive:
        return True, False
    if _UNION.search(scope_semantic) and not _ONLY_SCOPE.search(scope_semantic):
        return True, True
    intent = association_intent(cleaned_message, assumed_part=True)
    if intent and (intent.explicit_scope or intent.clarification):
        return True, False
    return False, False


def check_scope_and_grain(proposal: V2Proposal, message: str, *,
                          require_scope_grounding: bool = True,
                          check_grain: bool = True,
                          check_range: bool = True,
                          allow_both_widening: bool = False) -> dict[str, str]:
    """Validate association relationship scope, grain and range independently of target binding."""
    action = proposal.action
    wording = without_format_examples(message)
    semantic = QUOTED_NAME.sub(' ', wording)
    issues: dict[str, str] = {}
    if is_readonly_or_external(message) or _FILTER.search(semantic):
        issues['capacity'] = 'This operation cannot perform writes or apply the requested data filter.'
    cleaned_message = _V2_BARE_LABELS.sub(
        lambda m: ' ' * len(m[0]), _OMITTED_COLUMN.sub(lambda m: ' ' * len(m[0]), message),
    )
    semantic = _OMITTED_COLUMN.sub(lambda m: ' ' * len(m[0]), semantic)
    scope_semantic = _scope_wording(cleaned_message)
    intent = association_intent(cleaned_message, assumed_part=True)
    if intent and intent.clarification:
        issues['capacity'] = f'Clarify {intent.clarification}: executable relationship or measurement scope.'
    kinds = set(action.relationshipKinds)
    if not kinds or len(kinds) != len(action.relationshipKinds):
        issues['relationshipKinds'] = 'Use a nonempty set of distinct relationship kinds.'
    else:
        positive, negated, exclusive, inclusive, display = _analyze_scope(scope_semantic)
        skipped = inclusive | display
        expected = None
        if negated == BOTH or (positive & negated) or len(exclusive) > 1:
            issues['capacity'] = 'Clarify association_scope: executable relationship scope is contradictory.'
        elif allow_both_widening and _BOTH_WIDENING.search(scope_semantic) and not negated and not exclusive:
            expected = BOTH
        elif len(negated) == 1:
            expected = BOTH - negated
        elif len(exclusive) == 1:
            expected = set(exclusive)
        elif (positive | inclusive) == BOTH or (_UNION.search(scope_semantic) and not _ONLY_SCOPE.search(scope_semantic)):
            expected = BOTH
        elif intent and intent.explicit_scope:
            intent_kinds = set(intent.kinds)
            if not (skipped and len(intent_kinds) == 1 and intent_kinds <= skipped and not positive) and not (inclusive - intent_kinds):
                expected = intent_kinds
        elif positive == {'context-records'} and not skipped and _BACKGROUND.search(scope_semantic):
            expected = {'context-records'}
        if expected is not None and kinds != expected:
            issues['relationshipKinds'] = 'Retain the relationship limit or exclusion in the original request.'
        elif (expected is None and positive == {'direct-records'} and not skipped
              and not _UNION.search(scope_semantic) and kinds != {'direct-records'}):
            issues['relationshipKinds'] = 'Retain the relationship limit or exclusion in the original request.'
        elif len(kinds) == 1 and require_scope_grounding:
            kind = next(iter(kinds))
            primary, req_quotes = _scope_quotes(proposal)
            invalid_quotes = any(not _grounded_scope(extra, scope_semantic, kind) for extra in req_quotes)
            if expected is None:
                if not _grounded_scope(primary, scope_semantic, kind) or invalid_quotes:
                    issues['relationshipKinds'] = 'Ground the narrower scope in the request. Display instructions do not narrow the rows.'
            elif invalid_quotes or (proposal.scopeQuote is not None and not _grounded_scope(proposal.scopeQuote, scope_semantic, kind)):
                issues['relationshipKinds'] = 'Ground the narrower scope in the request. Display instructions do not narrow the rows.'
    if check_grain:
        records = requests_record_listing(scope_semantic) or bool(_EACH_RECORD.search(scope_semantic))
        experiment_rows = not records and (
            bool(_EXPERIMENT_ROWS.search(scope_semantic))
            or (intent is not None and intent.tool == 'part_experiments')
        )
        if records and action.tool != 'measurements':
            issues['tool'] = 'Use action.tool="measurements" to return the requested individual measurements, not a deduplicated experiment list.'
        elif action.tool == 'measurements' and experiment_rows:
            issues['tool'] = 'Use action.tool="part_experiments" for experiment rows. A measurement can describe the relationship instead of the requested output.'
    if check_range and _ALL.search(semantic) and action.resultRange != 'all':
        issues['resultRange'] = 'The request asks for the complete set. Preserve coverage and continuation.'
    return issues


def check(proposal: V2Proposal, message: str, page: SessionObject | None,
          previous: SessionObject | None, *, selected: bool = False) -> dict[str, str]:
    action = proposal.action
    wording = strip_inline_examples(message)
    issues = {}
    target_error = None if selected else _target_issue(proposal, wording, page, previous)
    if target_error:
        issues['target'] = target_error
    if proposal.unresolvedRequirements:
        issues['unresolvedRequirements'] = 'Resolve missing inputs before executing.'
    for field in ('recordId', 'chooseRelated', 'fields'):
        if getattr(action, field):
            issues[field] = f'{field} is incompatible with this association read. Preserve the other verified fields.'
    issues.update(check_scope_and_grain(proposal, message, require_scope_grounding=not selected))
    return issues
