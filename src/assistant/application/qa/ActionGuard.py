"""
Lean four-layer deterministic verification for v2 AgentAction proposals.

Replaces positive phrase whitelists with:
- Layer 1: Schema, tool capability, and tool-column consistency checks.
- Layer 2: Objective grounding, ignore-current-page, and page/previous conflict guards.
- Layer 3: High-precision asymmetric hard/soft omission and over-scope challenges.
- Layer 4: Upstream GPCS verification and closed-enum exit convergence.
"""

from dataclasses import dataclass
import re
from typing import Literal

from assistant.application.conversation.Conversation import ActiveTask, QueryState
from assistant.application.qa import TaskMerger
from assistant.application.query.AgentProtocol import (
    AskClarificationAction,
    CatalogSearchCall,
    ClarificationReasonCode,
    ConditionOp,
    ConditionScope,
    DirectReplyAction,
    DirectReplyKind,
    ExperimentMethodCall,
    ExperimentSearchCall,
    GroundedTarget,
    MeasurementsCall,
    MethodSearchCall,
    ObjectDetailsCall,
    PartExperimentsCall,
    RecordMeasurementsCall,
    ReportUnsupportedAction,
    TerminalCall,
    UnsupportedReasonCode,
)
from assistant.application.query.QueryPlan import (
    CATALOG_FIELDS,
    Condition,
    Host,
    MAX_SEARCH_CONDITIONS,
    MissingSlot,
    QueryPlan,
    SessionObject,
    TargetKind,
)
from assistant.domain.Entities import public_fields_for
from assistant.domain.Vocabulary import (
    CHINESE_CONDITION_FIELD_ALIASES,
    HOST_GROUP_ALIASES,
    SPECIES_HOST_ALIASES,
)


@dataclass(frozen=True)
class ExecuteTerminal:
    call: TerminalCall
    plan: QueryPlan
    question: str
    requested_fields: tuple[str, ...]
    requested_field_map: tuple[tuple[str, str], ...]
    bound_target: SessionObject | None
    page: SessionObject | None
    from_selection: bool = False


@dataclass(frozen=True)
class OfferConflictChoice:
    call: TerminalCall
    plan: QueryPlan
    question: str
    page: SessionObject
    previous: SessionObject


@dataclass(frozen=True)
class ClarifyAction:
    missing_slot: MissingSlot
    reason_code: ClarificationReasonCode
    question: str
    missing_target: TargetKind | None = None
    condition_field: str | None = None
    condition_options: tuple[str, ...] = ()
    condition_op: ConditionOp | None = None
    condition_scope: ConditionScope | None = None
    draft_call: TerminalCall | None = None
    requested_field_map: tuple[tuple[str, str], ...] = ()
    server_template: Literal['target_failed_or_page', 'target_failed_ambiguous'] | None = None
    failed_page_id: str | None = None
    failed_previous_label: str | None = None


@dataclass(frozen=True)
class UnsupportedAction:
    reason_code: UnsupportedReasonCode
    question: str


@dataclass(frozen=True)
class DirectReplyOutcome:
    reply_kind: DirectReplyKind
    question: str


@dataclass(frozen=True)
class FeedbackRetry:
    issues: dict[str, str]
    soft_codes: frozenset[str] = frozenset()
    suggested_call: TerminalCall | None = None


GuardOutcome = (
    ExecuteTerminal
    | OfferConflictChoice
    | ClarifyAction
    | UnsupportedAction
    | DirectReplyOutcome
    | FeedbackRetry
)

_RECORD_ONLY_COLUMNS = frozenset(('recordId', 'measurementName', 'value', 'unit'))
_MEASUREMENT_PROJECTION_COLUMNS = frozenset(('measurementName', 'value', 'unit'))
# High-precision method-catalog phrasing (e.g. "酵母的实验方法有哪些", "yeast experimental methods")
# versus genuine experiment-discovery queries that mention experiments or registered usage.
_METHOD_CATALOG_INTENT = re.compile(
    r'(?:实验方法|测量方法|检测方法|操作方法|\bexperimental\s+methods?\b|\bprotocols?\b)',
    re.I,
)
_EXPERIMENT_DISCOVERY_CUE = re.compile(
    r'(?:实验(?!方法)|实验清单|实验列表|实验数据集|实验名称|实际用|用了|使用|采用|登记|'
    r'\bexperiments?\b|\bassays?\b|\bused\s+(?:in|by)\b|\bregistered\b|\bexperimentId\b)',
    re.I,
)
_RESERVED_CATALOG_CHARS = re.compile(r'[,=<>@#\x00-\x1f\x7f-\x9f]')
_INTERNAL_CODE_RE = re.compile(r'^[a-z0-9_]+(?:\.[a-zA-Z0-9_\[\]]+)+$|^[a-z]+_[a-z0-9_]+$')

_QUOTED_TEXT = re.compile(r'["“「『`\']([^"”」』`\'\r\n]{1,200})["”」』`\']')
_FORMAT_EXAMPLE = re.compile(
    r'[（(]\s*(?:例如|比如|如|示例|举例|格式如|\be\.g\.|\bfor\s+example)[^）)\r\n]{0,80}[）)]|'
    r'(?:例如|比如|示例|举例|\be\.g\.)\s*[:：]?\s*[^，,。；;！？!?\r\n]{1,60}',
    re.I,
)
_ZH_CONTEXT_TERM = r'(?:(?:遗传|生物)?背景|上下文|上级项|所属对象|间接)'
_EN_CONTEXT_TERM = (
    r'(?:(?:(?:genetic|biological|higher[-\s]+level|owning)\s+){0,2}'
    r'(?:contexts?|backgrounds?|indirect\w*)|'
    r'(?:(?:higher[-\s]+level|owning)\s+){1,2}(?:objects?|entit(?:y|ies)|items?))'
)
_EN_EXCL_VERB = r'(?:exclude|excluding|omit|omitting|without|no|drop|dropping|remove|removing)'

_COLUMN_CONTEXT = re.compile(
    r'(?:表头|列名|列标题)\s*(?:写(?:成|为)?|设(?:成|为)?|用|叫|为|是|[:：])?\s*[^，,。；;！？!?\r\n]{1,40}|'
    r'\b(?:column|header|heading)\s+(?:named|called|labeled|labelled|titled)\s+[^,.;!?\r\n]{1,40}|'
    r'(?:不要|去掉|省略|排除)\s*(?:显示|列出)?\s*(?:直接|背景|上下文|上级项|所属对象|关联)[^，,。；;！？!?\r\n]{0,12}(?:列|表头|字段)|'
    r'(?:直接|背景|上下文|上级项|所属对象|关联)(?:方式|类型|关系|关联)?(?:列|表头)|'
    r"\b(?:omit(?:ting)?|exclud(?:e|es|ing)|hid(?:e|ing)|remov(?:e|es|ing)|drop(?:ping)?|"
    r"(?:do\s+not|don['’]t)\s+(?:show|include|display))\s+(?:the\s+)?"
    r'(?:(?:genetic|biological|higher[-\s]+level|owning)\s+){0,2}'
    r'(?:backgrounds?|contexts?|objects?|entit(?:y|ies)|items?|direct|relationship)[^,.;!?\r\n]{0,24}\b(?:column|header|heading|field)s?\b|'
    r'\b(?:(?:genetic|biological|higher[-\s]+level|owning)\s+){0,2}'
    r'(?:backgrounds?|contexts?|objects?|entit(?:y|ies)|items?|direct|relationship)(?:\s+(?:type|kind|link|association|relation))?\s+'
    r'(?:column|header|heading)s?\b',
    re.I,
)
_ENTITY_WORDS_ZH = r'(?:实验|元件|方法|背景|校准|样品|项目)'
_ENTITY_WORDS_EN = r'(?:part|experiment|method|context|calibration|sample|project)'
_ZH_TYPE_MAP: dict[str, str] = {
    '实验': 'experiment',
    '元件': 'part',
    '方法': 'method',
    '背景': 'context',
    '校准': 'calibration',
    '样品': 'sample',
    '项目': 'project',
}
_EXPLICIT_TYPED_ID_ZH = re.compile(r'(实验|元件|方法|背景|校准|样品|项目)\s*#?\s*(\d{1,20})(?![A-Za-z0-9_|/-])')
_EXPLICIT_TYPED_ID_ZH_REV = re.compile(r'(?<![A-Za-z0-9_|/-])(\d{1,20})\s*号\s*(实验|元件|方法|背景|校准|样品|项目)')
_EXPLICIT_TYPED_ID_EN = re.compile(
    r'\b(part|experiment|method|context|calibration|sample|project)\s*#?\s*(\d{1,20})(?![A-Za-z0-9_|/-])',
    re.I,
)
_DEMONSTRATIVE_PRONOUN = re.compile(
    r'(?:它(?:们)?|其(?=[的关联测量记录方法实验])|'
    r'(?:这个|该)(?!\s*(?:条件|筛选|列|表|表格|格式|单位|字段|结果|查询|范围))|'
    r'\b(?:it|its)\b|'
    r'\b(?:this|that)\b(?!\s+(?:table|column|columns|filter|condition|field|unit|format|list|query|search|range|scope)))',
    re.I,
)

_EXCLUDED_CLAUSE = re.compile(
    r'(?:忽略|不要用|别用|不用|不要管|别管|不用管|不要看|别看|不看|勿用|排除|不是|并非)\s*'
    r'(?:(?:当前页(?:面)?|本页(?:面)?|这(?:一)?页(?:面)?|页面)\s*的?\s*)?'
    r'(?:[（(][^）)\r\n]{0,30}[）)]|'
    + _ENTITY_WORDS_ZH + r'\s*#?\s*\d{1,20}|'
    r'\d{1,20}\s*号\s*' + _ENTITY_WORDS_ZH + r'|'
    + _ENTITY_WORDS_EN + r'\s*#?\s*\d{1,20})|'
    r'\b(?:ignore|disregard|(?:do\s+not|don[\'’]t)\s+use|exclude|not)\s+(?:the\s+)?'
    r'(?:current\s+page\s*(?:\([^)\r\n]{0,30}\))?(?:\s+of\s+)?|'
    + _ENTITY_WORDS_EN + r'\s*#?\s*\d{1,20})\b',
    re.I,
)

_IGNORE_PAGE = re.compile(
    r'(?:忽略|不要用|别用|不用|不要管|别管|不用管|不要看|别看|不看|勿用|勿看|不是|并非)\s*'
    r'(?:当前页(?:面)?|本页(?:面)?|这(?:一)?页(?:面)?|页面)|'
    r'\b(?:ignore|disregard|(?:do\s+not|don[\'’]t)\s+(?:use|look\s+at|refer\s+to)|not)\s+'
    r'(?:the\s+)?(?:current|this)\s+page\b',
    re.I,
)
_EXPLICIT_PAGE_SCOPE = re.compile(
    r'(?:当前页(?:面)?|本页(?:面)?|这(?:一)?页(?:面)?)|\b(?:this|the\s+current|current)\s+page\b',
    re.I,
)
_EXPLICIT_PREV_SCOPE = re.compile(
    r'(?:刚才|上(?:一)?次|上(?:一)?轮|之前(?:那个|查过|那条)|前(?:一个|次))|'
    r'\b(?:previous|earlier|last\s+(?:one|query|object|experiment|part|method|context))\b',
    re.I,
)

_SAFE_READ_PHRASE = re.compile(
    r'保存的值|已保存的值|(?<!修改)(?<!更新)(?<!删除)(?<!覆盖)(?<!改写)原(?:始)?值|登记的值|存储的值|'
    r'\b(?<!modify\s)(?<!update\s)(?<!delete\s)(?:saved|stored|raw|recorded)\s+values?\b',
    re.I,
)
_QUERY_REVISION_VERB = re.compile(
    r'(?:去掉|删除|移除|删掉|修改|更改|改动|替换|改一下)\s*(?:这个|那个|原(?:来|有)?的?|刚才的?)?\s*'
    r'(?:筛选|条件|上限|下限|温度上限|温度下限|时间上限|时间下限|列|输出列|展示列|来源列|宿主|记录号|记录编号|字段)|'
    r'(?:条件|上限|下限|筛选|列|宿主|记录号)\s*(?:去掉|删除|删掉|移除|修改|改(?:成|为))|'
    r'\b(?:remove|delete|drop|update|change|modify)\s+(?:the\s+)?'
    r'(?:filter|condition|upper\s+bound|lower\s+bound|bound|column|host|record\s+id|query)\b',
    re.I,
)
_READONLY_OR_EXTERNAL = re.compile(
    r'(?:写入|上传|覆盖|插入|新增|创建)\s*(?:数据库|数据|记录|实验|元件|方法|新值|到)|'
    r'(?:修改|更新|删除)\s*(?:数据库|原值|测量值|实验|元件|方法|数据记录)|'
    r'(?:测量值|原值|数值)\s*(?:修改|更新|改写)(?:为|成)|'
    r'(?:请|帮我|现在)\s*(?:写入|保存新值|上传|删除数据库|覆盖|插入)|'
    r'(?:保存|写入)\s*新值|'
    r'调用(?:其他|外部)(?:的)?(?:API|接口|服务)|外部(?:API|接口|数据库|来源|网站)|联网搜索|'
    r'https?://|'
    r'\b(?:pubmed|ncbi|uniprot|blast|google\s+scholar|external\s+(?:api|database|source|service)|other\s+api)\b|'
    r'\b(?:delete|upload|overwrite|insert|modify|update)\s+(?:the\s+)?(?:database|experiment|part|method|record|value|data)\b|'
    r'\bsave\s+(?:it|the\s+new|a\s+new)\s+value\b',
    re.I,
)

_INEQUALITY_OP = re.compile(r'!=|<>|≠|不等于|并非等于|\b(?:is\s+)?not\s+equal\s+to\b', re.I)
_CROSS_RECORD = re.compile(
    r'(?:不同|分开|跨)\s*(?:测量)?记录(?:分别)?满足|不要求同一(?:条)?记录|'
    r'\b(?:separate|different|across)\s+(?:measurement\s+)?records?\b',
    re.I,
)
_FILTER_OR_CUE = re.compile(
    r'(?:等于|为|是|[=<>≥≤]|大于|小于|高于|低于|包含|\b(?:equals?|is|above|below|greater|less|contains?)\b)'
    r'[^，,。；;！？!?\r\n]{1,30}(?:或者|或|\bor\b)\s*[^，,。；;！？!?\r\n]{1,30}',
    re.I,
)
_DISPLAY_OR_NOISE = re.compile(
    r'(?:编号|名称|来源|单位|列|表格|实验清单|逐条测量|或者直接|还是|方法|列表|格式|'
    r'\b(?:table|list|format|brief|json|markdown|columns?)\b)',
    re.I,
)

_DISPLAY_VERBS = re.compile(
    r'直接\s*(?:把[^，,。；;！？!?\r\n]{0,20}(?:列|给|展示|显示|输出|返回)|(?:列出?|列给我|告诉|给出?|给我|展示|显示|输出|返回|标出|标记))|'
    r'\bdirectly\s+(?:list|show|display|give|return|tell)\b|'
    r'\b(?:list|show|display|give|return)\b[^,.!?;]{0,40}\bdirectly\b(?=\s*(?:[,.;!?]|$))',
    re.I,
)
_DOUBLE_NEGATION = re.compile(
    r'(?:不要|别|不用|无需|不能|不可|勿)\s*(?:把|将)[^，,。；;！？!?\r\n]{1,18}(?:排除(?:掉)?|剔除(?:掉)?|忽略|省略|去掉|漏掉)|'
    r'(?:不要|别|不用|无需|不能|不可|勿|不)\s*(?:把|将)?\s*(?:排除|剔除|忽略|省略|去掉|漏掉)[^，,。；;！？!?\r\n]{0,24}|'
    r'(?:不要|别|不用|无需|不能|不可|勿|并非|不是)\s*(?:只|仅)[^，,。；;！？!?\r\n]{0,20}|'
    r"\b(?:do\s+not|don['’]t|never|avoid)\s+(?:exclud(?:e|ing)|omit(?:ting)?|drop(?:ping)?|remov(?:e|ing)|skip(?:ping)?|ignor(?:e|ing)|limit(?:ing)?\s+to)"
    r'[^,.;!?\r\n]{0,48}|'
    r'\bnot\s+(?:only|just|solely|exclusively)\b[^,.;!?\r\n]{0,36}',
    re.I,
)
_UNION_SCOPE = re.compile(
    r'(?:两类|两种|双方|二者)(?:关联|关系)?(?:都|均|全部|一起|全要|包括|包含|算)|'
    r'(?:不仅|不止|(?:不要|并非|不是)\s*(?:只|仅))[^。；;！？!?\r\n]{0,24}(?:也|还|都)|'
    r'\bnot\s+(?:only|just|solely|exclusively)\b[^.!?\r\n]{0,48}\b(?:also|too|as\s+well|but)\b|'
    r'\bboth\s+(?:(?:relationship|association)\s+)?(?:kinds?|types?|scopes?)\b|'
    r'\b(?<!not\s)includ(?:e|es|ing)\s+both(?:\s+(?:(?:relationship|association)\s+)?'
    r'(?:kinds?|types?|scopes?|associations?|relationships?|links?|direct\w*|' + _EN_CONTEXT_TERM + r'|of\s+them)\b|(?=\s*(?:[,.;!?)]|$)))|'
    r'\b(?:direct\w*)\b[^,.!?;]{0,36}\b(?:and|or|plus|as\s+well\s+as)\b[^,.!?;]{0,36}' + _EN_CONTEXT_TERM + r'\b|'
    r'\b' + _EN_CONTEXT_TERM + r'\b[^,.!?;]{0,36}\b(?:and|or|plus|as\s+well\s+as)\b[^,.!?;]{0,36}direct\w*\b|'
    r'直接[^，,。；;！？!?\r\n]{0,20}(?:和|与|及|还是|以及|或者?|跟|、)[^，,。；;！？!?\r\n]{0,20}' + _ZH_CONTEXT_TERM + r'|'
    + _ZH_CONTEXT_TERM + r'[^，,。；;！？!?\r\n]{0,20}(?:和|与|及|还是|以及|或者?|跟|、)[^，,。；;！？!?\r\n]{0,20}直接|'
    r'直接(?:关联|关系|记录|测量)[^，,。；;！？!?\r\n]{0,6}(?:和|与|及|以及|或者?|跟|、)[^，,。；;！？!?\r\n]{1,18}(?:关联|关系)[^，,。；;！？!?\r\n]{0,8}'
    r'(?:都算|都包括|都包含|都要|均算|均包括|均包含|一并)|'
    r'(?<!不)(?:包括|包含|含)\s*直接[^，,。；;！？!?\r\n]{0,12}在内',
    re.I,
)
_EXCL_CONTEXT = re.compile(
    r'(?:排除|剔除|不要|不包括|不包含|不含|去掉|除去|不计入|不算)\s*(?:仅|只)?\s*(?:经(?:由|过)?|通过)?\s*' + _ZH_CONTEXT_TERM + r'|'
    r'(?:(?:把|将)\s*)?(?:(?:经(?:由|过)?|通过)?\s*' + _ZH_CONTEXT_TERM + r'(?:关联|关系|记录|测量)?(?:的)?(?:实验|记录|测量)?)\s*'
    r'(?:排除(?:掉)?|剔除(?:掉)?|去掉|删掉|移除|不要|不算|不计入)|'
    r'(?:\b' + _EN_EXCL_VERB + r'\b|(?:\band|\bbut|,)\s+not\b(?!\s+(?:only|just|solely|exclusively)\b))'
    r'\s+(?:(?:the|any|all|those|experiments?|records?|measurements?|rows?|links?|associations?|ones?)\s+){0,3}'
    r'(?:(?:associated|linked|related|made|recorded)\s+)?(?:(?:only|solely|exclusively)\s+)?(?:(?:via|through)\s+)?(?:(?:a|an|the|its|their)\s+)?'
    + _EN_CONTEXT_TERM + r'\b',
    re.I,
)
_EXCL_DIRECT = re.compile(
    r'(?:排除|剔除|不要|不包括|不包含|不含|去掉|除去|不计入|不算|非)\s*(?:仅|只)?\s*(?:直接|直接关联|直接测量)|'
    r'(?:(?:把|将)\s*)?(?:直接(?:关联|记录|测量|引用|挂(?:载|在))?(?:的)?(?:实验|记录|测量)?|直连(?:的)?(?:实验|记录)?)\s*'
    r'(?:排除(?:掉)?|剔除(?:掉)?|去掉|删掉|移除|不要|不算|不计入)|'
    r'(?:(?:\b' + _EN_EXCL_VERB + r'\b|(?:\band|\bbut|,)\s+not\b(?!\s+(?:only|just|solely|exclusively)\b))\s+|\bnon-\s*)'
    r'(?:(?:the|any|all|those|experiments?|records?|measurements?|rows?|links?|associations?|ones?)\s+){0,3}'
    r'(?:(?:associated|linked|related|made|recorded)\s+)?(?:(?:only|solely|exclusively)\s+)?direct(?:ly)?\b',
    re.I,
)
_ONLY_DIRECT = re.compile(
    r'(?<!不)(?:仅|只)(?:要|看|查|列出?|保留|含|算|限(?:于|定为))?\s*直接|'
    r'\b(?<!not\s)(?:only|solely|exclusively)\s+(?:the\s+)?direct(?:ly)?\b|\bdirect(?:ly)?[-\s]+(?:only|exclusively)\b',
    re.I,
)
_ONLY_CONTEXT = re.compile(
    r'(?<!不)(?:仅|只)(?:要|看|查|列出?|保留|含|算|限(?:于|定为))?\s*(?:经(?:由|过)?|通过)?\s*' + _ZH_CONTEXT_TERM + r'|'
    r'\b(?<!not\s)(?:only|solely|exclusively)\s+(?:the\s+)?(?:(?:associated|linked|related)\s+)?(?:(?:via|through)\s+(?:(?:a|an|the|its|their)\s+)?)?'
    + _EN_CONTEXT_TERM + r'\b|'
    r'\b' + _EN_CONTEXT_TERM + r'[-\s]+(?:only|exclusively)\b',
    re.I,
)
_POS_DIRECT = re.compile(
    r'直接(?:关联|引用|测量|定量|测得|记录)|'
    r'\bdirectly\s+(?:associated|linked|related|referencing|measuring|measured|quantified)\b|'
    r'\bdirect\s+(?:associations?|links?|records?|measurements?)\b',
    re.I,
)
_POS_CONTEXT = re.compile(
    r'(?:经(?:由|过)?|通过)\s*' + _ZH_CONTEXT_TERM + r'|'
    + _ZH_CONTEXT_TERM + r'(?:关联|关系|记录|测量)|'
    r'\b(?:via|through)\s+(?:(?:a|an|the|its|their)\s+)?' + _EN_CONTEXT_TERM + r'\b|'
    r'\b' + _EN_CONTEXT_TERM + r'[-\s]+(?:associated|linked|related|records?|measurements?|associations?)\b',
    re.I,
)
_ASSOC_ALL_EXPERIMENT_ROWS = re.compile(
    r'(?:这些|相关|关联)实验(?:里|中|内)的?\s*(?:全部|所有)(?:测量)?(?:行|记录)|'
    r'(?:包括|含)\s*(?:未提及|无关|不涉及)(?:该|这个)?元件的?(?:测量)?(?:行|记录)|'
    r'\ball\s+measurements?\s+(?:in|inside|within|from)\s+those\s+experiments?\b|'
    r'\bincluding\s+(?:rows|records|measurements?)\s+unrelated\s+to\b',
    re.I,
)
_RANGE_UNIT = r'(?:°C|℃|mM|uM|μM|nM|mg|ug|μg|kg|mL|uL|μL|min|hrs?|days?|rpm|OD|bps?|kb|%|°?[CFK]|h|s|d|M|g|L)'
_DUAL_BOUND_RANGE = re.compile(
    r'(?<![A-Za-z0-9_/-])\d+(?:\.\d+)?(?:\s*' + _RANGE_UNIT + r')?\s*(?:~|～|到|至|-|–|\bto\b)\s*\d+(?:\.\d+)?'
    r'(?!\s*[-/]\s*\d)'
    r'(?:(?:\s*' + _RANGE_UNIT + r'(?![A-Za-z0-9_/-]))|(?![A-Za-z0-9_/-]))'
    r'(?:\s*(?:之间|以内))?|'
    r'\bbetween\s+\d+(?:\.\d+)?(?:\s*' + _RANGE_UNIT + r')?\s+and\s+\d+(?:\.\d+)?(?:\s*' + _RANGE_UNIT + r')?\b|'
    r'(?<![A-Za-z0-9_/-])\d+(?:\.\d+)?\s*(?:<=?|≤)\s*[A-Za-z\u4e00-\u9fff_ ]{1,24}\s*(?:<=?|≤)\s*\d+(?:\.\d+)?(?![A-Za-z0-9_/-])',
    re.I,
)
_DUAL_BOUND_WITH_PREFIX = re.compile(
    r'(?:==?|＝|等于|\bequals?\b)?\s*(?:' + _DUAL_BOUND_RANGE.pattern + r')',
    re.I,
)
_COMPARISON_CLAUSE = re.compile(
    r'(?:>=|<=|≥|≤|>|<|==?|＝|大于(?:或)?等于|小于(?:或)?等于|不低于|不超过|大于|小于|高于|低于|等于|'
    r'\b(?:greater\s+than(?:\s+or\s+equal\s+to)?|less\s+than(?:\s+or\s+equal\s+to)?|at\s+least|at\s+most|above|below|equals?)\b)',
    re.I,
)
_HOST_COMP_PREFIX = re.compile(
    r'(?:宿主(?:标签|名)?|菌株|物种|\b(?:host(?:\s+label)?|strain|organism|species)\b)\s*$',
    re.I,
)
_ALL_RANGE_CUE = re.compile(
    r'(?:全部|所有|完整)[^，,。；;！？!?\r\n]{0,36}(?:实验|方法|清单|列表|结果|条目|匹配项)|'
    r'\b(?:all|every)\s+(?:(?:linked|associated|matching|matched)\s+)?(?:experiments?|methods?|titles?|results?|matches?|items?)\b|'
    r'\bcomplete\s+(?:list|set|results?)\b',
    re.I,
)
_NO_PAGINATION = re.compile(
    r'(?:不要|不需要|别|不用|无需|不能|不可|勿|不)\s*(?:只|仅|先){0,2}\s*'
    r'(?:看|给|列|列出|返回|展示|显示|按|分|停在)?\s*'
    r'(?:(?:分页|分批|按页)(?:看|浏览|返回|显示|展示|列出)?'
    r'(?:\s*(?:或|或者|、|和|以及|而|并(?:且)?|且)?\s*(?:只|仅|先){1,2}\s*(?:看|给|列|列出|返回|展示|显示)?\s*(?:第一|第\s*1\s*|首|一)(?:批|页))?|'
    r'(?:第一|第\s*1\s*|首|一)(?:批|页))|'
    r"\b(?:do\s+not|don['’]t|never|avoid|without|no)\s+(?:(?:only|just)\s+)?"
    r'(?:(?:use|apply|browse|show|list|return|display|stop\s+at|limit(?:\s+it)?\s+to)\s+)?'
    r'(?:(?:only|just)\s+)?(?:the\s+)?'
    r'(?:(?:paginat(?:e|ed|ing|ion)|by\s+page|page\s+by\s+page|one\s+(?:page|batch)\s+at\s+a\s+time)'
    r'(?:\s+(?:and|or)\s+(?:(?:only|just)\s+)?(?:(?:show|list|return|display|fetch|get|give|view|load|limit(?:\s+it)?\s+to)\s+)?'
    r'(?:(?:only|just)\s+)?(?:the\s+)?(?:first|initial|one|single)\s+(?:page|batch))?|'
    r'(?:first|initial|one|single)\s+(?:page|batch))\b|'
    r'\bnot\s+(?:paginated|(?:only|just)\s+(?:the\s+)?(?:first|initial|one|single)\s+(?:page|batch))\b|'
    r'\bbeyond\s+(?:the\s+)?(?:first|initial)\s+(?:page|batch)\b',
    re.I,
)
_REMOVED_CONDITION_CLAUSE = re.compile(
    r'(?:去掉|删除|删掉|移除|撤掉|取消|(?:不再|不用(?:再)?|不要(?:再)?)(?:限制|按|筛选))\s*'
    r'(?:(?:(?!(?:且|并(?:且)?|同时|但是?|不过|而是|只(?:看|查|要|留)|仅(?:看|查|要|留)|'
    r'保留|改|换|新?增|加|添|设|要求|限制为|，|,|。|；|;|！|!|？|\?|\r|\n)).){1,48})|'
    r'(?:把|将)\s*(?:(?:(?!(?:且|并(?:且)?|同时|但是?|不过|而是|只(?:看|查|要|留)|仅(?:看|查|要|留)|'
    r'保留|改|换|新?增|加|添|设|要求|限制为|，|,|。|；|;|！|!|？|\?|\r|\n)).){1,48})'
    r'(?:去掉|删除|删掉|移除|撤掉|取消)|'
    r'\b(?:drop(?:ping)?|remov(?:e|ing)|delet(?:e|ing)|clear(?:ing)?|'
    r'no\s+longer\s+(?:filter(?:ing)?\s+(?:on|by)|requir(?:e|ing)|restrict(?:ing)?\s+(?:on|by)))\s+'
    r'(?:(?:(?!(?:\band\b(?!\s+\d+(?:\.\d+)?\b)|'
    r'\b(?:while|but|instead|then|with|only|just|keep(?:ing)?|retain(?:ing)?|'
    r'us(?:e|ing)|apply(?:ing)?|add(?:ing)?|set(?:ting)?|switch(?:ing)?|'
    r'chang(?:e|ing)|updat(?:e|ing)|replac(?:e|ing)|requir(?:e|ing)|restrict(?:ing)?|filter(?:ing)?)\b|'
    r'[,.;!?\r\n])).){1,60})',
    re.I,
)
_BATCH_RANGE_CUE = re.compile(
    r'(?:先|只|仅)(?:看|给|列|列出|返回|展示|显示)?\s*(?:第一|第\s*1\s*|首|一)(?:批|页)|'
    r'(?:第一|第\s*1\s*|首)(?:批|页)(?:就行|即可|就好|足矣)|'
    r'(?<!不)(?:按页|分页|分批)(?:看|浏览|显示|返回|展示|查看|列出)|'
    r'\b(?:only\s+(?:the\s+)?|just\s+(?:the\s+)?)?(?:first|initial)\s+page\b|'
    r'\b(?:(?:only|just)\s+(?:the\s+)?|'
    r'(?:show|list|return|display|fetch|get|give|view|load|limit(?:\s+it)?\s+to)\s+(?:only\s+|just\s+)?(?:the\s+)?)'
    r'(?:first|initial)\s+batch\b|'
    r'\b(?:first|initial|one|single)\s+(?:page|batch)\s+only\b|'
    r'\b(?:paginat(?:e|ed)|by\s+page|page\s+by\s+page|one\s+(?:page|batch)\s+at\s+a\s+time)\b',
    re.I,
)
_FULLWIDTH_TRANS = str.maketrans('０１２３４５６７８９', '0123456789')
_CHINESE_NUMS = {'零': 0, '一': 1, '二': 2, '两': 2, '三': 3, '四': 4, '五': 5, '六': 6, '七': 7, '八': 8, '九': 9}


def clean_semantic_text(text: str) -> str:
    """Strip quoted names, inline format examples, and column-header contexts."""
    cleaned = _FORMAT_EXAMPLE.sub(' ', text)
    cleaned = _QUOTED_TEXT.sub(' ', cleaned)
    cleaned = _COLUMN_CONTEXT.sub(' ', cleaned)
    return cleaned


def strip_excluded_and_examples(text: str) -> str:
    cleaned = _FORMAT_EXAMPLE.sub(' ', text)
    cleaned = _EXCLUDED_CLAUSE.sub(' ', cleaned)
    return cleaned


def _parse_chinese_int(token: str) -> str | None:
    if len(token) == 1 and token in _CHINESE_NUMS:
        return str(_CHINESE_NUMS[token])
    if '十' in token and len(token) <= 3:
        parts = token.split('十')
        if len(parts) == 2:
            tens = 1 if parts[0] == '' else _CHINESE_NUMS.get(parts[0])
            ones = 0 if parts[1] == '' else _CHINESE_NUMS.get(parts[1])
            if tens is not None and ones is not None:
                return str(tens * 10 + ones)
    return None


def extract_numbers(text: str) -> set[str]:
    """Extract normalized positive integers (Arabic, fullwidth, simple Chinese numerals)."""
    normalized = text.translate(_FULLWIDTH_TRANS)
    found = {
        m.group(0).lstrip('0') or '0'
        for m in re.finditer(r'(?<![A-Za-z0-9_|/-])\d{1,20}(?![A-Za-z0-9_|/-])', normalized)
    }
    for m in re.finditer(r'(?:第\s*)?([一二两三四五六七八九十]{1,3})(?=\s*(?:号|个|项)?\s*(?:元件|实验|方法|背景|校准))', normalized):
        parsed = _parse_chinese_int(m.group(1))
        if parsed is not None:
            found.add(parsed)
    return found


def _explicit_typed_ids(text: str) -> set[tuple[str, str]]:
    normalized = text.translate(_FULLWIDTH_TRANS)
    refs: set[tuple[str, str]] = set()
    for match in _EXPLICIT_TYPED_ID_ZH.finditer(normalized):
        refs.add((_ZH_TYPE_MAP[match.group(1)], match.group(2).lstrip('0') or '0'))
    for match in _EXPLICIT_TYPED_ID_ZH_REV.finditer(normalized):
        refs.add((_ZH_TYPE_MAP[match.group(2)], match.group(1).lstrip('0') or '0'))
    for match in _EXPLICIT_TYPED_ID_EN.finditer(normalized):
        refs.add((match.group(1).casefold(), match.group(2).lstrip('0') or '0'))
    return refs


def _numeric_appears(value: int | float, text: str) -> bool:
    normalized = text.translate(_FULLWIDTH_TRANS)
    for m in re.finditer(r'(?<![A-Za-z0-9_.])-?\d+(?:\.\d+)?(?![A-Za-z0-9_.])', normalized):
        try:
            if float(m.group(0)) == float(value):
                return True
        except ValueError:
            continue
    return False


def _session_verified_entities(session: QueryState) -> set[tuple[str, str]]:
    entities: set[tuple[str, str]] = set()
    if session.current is not None:
        entities.add((session.current['type'], session.current['id']))
    for task in (session.active_task, session.last_executed_task):
        if task is None:
            continue
        if task.bound_target is not None:
            entities.add((task.bound_target['type'], task.bound_target['id']))
    for turn in session.recent_turns:
        for obj in turn.verified_entities:
            entities.add((obj['type'], obj['id']))
    return entities


def _explicit_scope_marker(message: str) -> Literal['page', 'previous'] | None:
    cleaned = clean_semantic_text(message)
    has_page = bool(_EXPLICIT_PAGE_SCOPE.search(cleaned))
    has_prev = bool(_EXPLICIT_PREV_SCOPE.search(cleaned))
    if has_page and not has_prev:
        return 'page'
    if has_prev and not has_page:
        return 'previous'
    return None


def is_readonly_or_external(message: str) -> bool:
    cleaned = clean_semantic_text(message)
    masked = _SAFE_READ_PHRASE.sub(' ', cleaned)
    masked = _QUERY_REVISION_VERB.sub(' ', masked)
    return bool(_READONLY_OR_EXTERNAL.search(masked))


def _is_union_scope_override(message: str) -> bool:
    """Return True only when the message unambiguously asks for both association scopes without unilateral restriction."""
    after_display = _DISPLAY_VERBS.sub(' ', clean_semantic_text(message))
    cleaned = _DOUBLE_NEGATION.sub(' ', after_display)
    if _EXCL_CONTEXT.search(cleaned) or _EXCL_DIRECT.search(cleaned):
        return False
    if _ONLY_DIRECT.search(cleaned) or _ONLY_CONTEXT.search(cleaned):
        return False
    return bool(_UNION_SCOPE.search(after_display))


def _expected_association_scope(message: str) -> set[str] | Literal['conflict'] | None:
    after_display = _DISPLAY_VERBS.sub(' ', clean_semantic_text(message))
    cleaned = _DOUBLE_NEGATION.sub(' ', after_display)
    excl_ctx = bool(_EXCL_CONTEXT.search(cleaned))
    excl_dir = bool(_EXCL_DIRECT.search(cleaned))
    # Strip matched exclusion phrases before checking only/positive restrictions so
    # "exclude experiments associated only through context" or "把直接关联的排除掉"
    # is never misread as selecting the excluded side.
    after_excl = _EXCL_CONTEXT.sub(' ', _EXCL_DIRECT.sub(' ', cleaned))
    only_dir = bool(_ONLY_DIRECT.search(after_excl))
    only_ctx = bool(_ONLY_CONTEXT.search(after_excl))
    if (excl_ctx and excl_dir) or (only_dir and only_ctx) or (excl_ctx and only_ctx) or (excl_dir and only_dir):
        return 'conflict'
    if re.search(r'(?:排除|剔除|不要|去掉|移除|\b' + _EN_EXCL_VERB + r'\b)[^，,。；;.!?\r\n]{0,16}(?:两类|\bboth\b)', cleaned, re.I):
        return 'conflict'
    if excl_ctx:
        return {'direct-records'}
    if excl_dir:
        return {'context-records'}
    if only_dir:
        return {'direct-records'}
    if only_ctx:
        return {'context-records'}
    if _UNION_SCOPE.search(after_display):
        return None
    pos_dir = bool(_POS_DIRECT.search(after_excl))
    pos_ctx = bool(_POS_CONTEXT.search(after_excl))
    if pos_dir and not pos_ctx:
        return {'direct-records'}
    if pos_ctx and not pos_dir:
        return {'context-records'}
    return None


def _expected_result_range(semantic_text: str) -> Literal['batch', 'all'] | None:
    """Return an explicit requested range when the text unambiguously asks for batch-only or full results."""
    has_no_pagination = bool(_NO_PAGINATION.search(semantic_text))
    without_neg_page = _NO_PAGINATION.sub(' ', semantic_text)
    if _BATCH_RANGE_CUE.search(without_neg_page):
        return 'batch'
    if has_no_pagination or _ALL_RANGE_CUE.search(semantic_text):
        return 'all'
    return None


def _host_grounded(host: Host, grounding_text: str, exact_only: bool) -> bool:
    raw = host.value.strip()
    if raw.casefold() in grounding_text.casefold():
        return True
    if exact_only:
        return False
    for alias, target in SPECIES_HOST_ALIASES.items():
        if target.casefold() == raw.casefold() and alias.casefold() in grounding_text.casefold():
            return True
    for alias, group in HOST_GROUP_ALIASES.items():
        if group.casefold() == raw.casefold() and alias.casefold() in grounding_text.casefold():
            return True
    return False


def _value_grounded(value: str | int | float, grounding_text: str, options: tuple[str, ...] = ()) -> bool:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _numeric_appears(value, grounding_text)
    s = str(value).strip()
    if not s:
        return False
    if s.casefold() in grounding_text.casefold():
        return True
    return any(opt.casefold() == s.casefold() for opt in options)


def _normalize_fresh_search(
    call: ExperimentSearchCall,
    origin_text: str,
) -> tuple[ExperimentSearchCall, tuple[tuple[str, str], ...], dict[str, str]]:
    """Normalize a fresh ExperimentSearchCall's hosts, fields, units, and display."""
    issues: dict[str, str] = {}
    norm_hosts = TaskMerger.normalize_hosts(call.hosts, origin_text)
    norm_conditions: list[Condition] = []
    req_map: dict[str, str] = {}
    for cond in call.conditions:
        canonical, requested, truncated = TaskMerger.resolve_condition_field(cond.field, origin_text, {})
        if truncated is not None:
            issues['field_truncated'] = TaskMerger.field_truncated_feedback(cond.field, truncated)
            continue
        norm_conditions.append(Condition(
            field=canonical,
            op=cond.op,
            value=cond.value,
            unit=TaskMerger.normalize_unit(cond.unit),
            scope=cond.scope,
        ))
        req_map[canonical.casefold()] = requested
    updated = call.model_copy(update={
        'hosts': norm_hosts,
        'conditions': norm_conditions,
        'display': TaskMerger.normalize_display_spec(call.display),
    })
    return updated, tuple(req_map.items()), issues


def check_dialogue(
    action: AskClarificationAction | ReportUnsupportedAction | DirectReplyAction,
    message: str,
    page: SessionObject | None,
    session: QueryState,
) -> GuardOutcome:
    """Validate controlled dialogue exits (Layer 2 anchoring + Layer 3 write check)."""
    if is_readonly_or_external(message) and not (
        isinstance(action, ReportUnsupportedAction) and action.reasonCode == 'readonly'
    ):
        return FeedbackRetry({
            'readonly_or_external': 'The request asks for a write or external operation. Use report_unsupported with reasonCode="readonly".',
        })

    if isinstance(action, ReportUnsupportedAction):
        return UnsupportedAction(action.reasonCode, message)

    if isinstance(action, DirectReplyAction):
        return DirectReplyOutcome(action.replyKind, message)

    grounding_text = message
    if session.active_task is not None and session.active_task.origin_question:
        grounding_text = session.active_task.origin_question + '\n' + message

    # Anchor conditionField and conditionOptions to block internal code leakage.
    anchored_field = action.conditionField
    if anchored_field is not None:
        cleaned = anchored_field.strip()
        if _INTERNAL_CODE_RE.fullmatch(cleaned):
            return FeedbackRetry({'conditionField': 'Do not emit internal identifier paths in conditionField.'})
        if (cleaned.casefold() not in grounding_text.casefold()
                and cleaned not in CHINESE_CONDITION_FIELD_ALIASES.values()
                and cleaned not in CHINESE_CONDITION_FIELD_ALIASES):
            return FeedbackRetry({'conditionField': f'conditionField "{cleaned}" must come from the user request.'})
        anchored_field = cleaned

    anchored_options: list[str] = []
    for opt in action.conditionOptions:
        val = opt.strip()
        if not val or _INTERNAL_CODE_RE.fullmatch(val) or val.casefold() not in grounding_text.casefold():
            return FeedbackRetry({'conditionOptions': 'Each condition option must come verbatim from the user request.'})
        anchored_options.append(val)

    if action.reasonCode == 'condition_options' and len(anchored_options) < 2:
        return UnsupportedAction('condition_combination', message)

    has_page_prev_conflict = bool(
        page is not None
        and session.current is not None
        and page['type'] == session.current['type']
        and page['id'] != session.current['id']
        and not _IGNORE_PAGE.search(message)
    )

    # Ensure page-vs-previous conflict never produces a planless PendingChoice in v2.
    if action.missingSlot == 'target' and action.draftCall is None and has_page_prev_conflict:
        return FeedbackRetry({
            'draft_call_required': 'Supply draftCall with the requested query operation so page-vs-previous choice can execute without replanning.',
        })

    draft = action.draftCall
    req_map: tuple[tuple[str, str], ...] = ()
    if draft is not None:
        if isinstance(draft, ExperimentSearchCall):
            draft, req_map, _ = _normalize_fresh_search(draft, grounding_text)
        else:
            draft = draft.model_copy(update={'display': TaskMerger.normalize_display_spec(draft.display)})

    if (action.missingSlot == 'target' and has_page_prev_conflict
            and draft is not None and action.reasonCode in ('page_or_previous', 'target')
            and hasattr(draft, 'target') and page is not None and session.current is not None
            and draft.target.type == page['type']):
        plan, _ = TaskMerger.terminal_to_query_plan(draft)
        return OfferConflictChoice(draft, plan, message, page, session.current)

    reason_code: ClarificationReasonCode = 'target' if action.reasonCode == 'page_or_previous' else action.reasonCode

    return ClarifyAction(
        missing_slot=action.missingSlot,
        reason_code=reason_code,
        question=message,
        missing_target=action.missingTarget,
        condition_field=anchored_field,
        condition_options=tuple(anchored_options),
        draft_call=draft,
        requested_field_map=req_map,
    )


def _count_effective_comparisons(semantic_text: str) -> tuple[int, int]:
    """Return (dual_range_count, effective_comparison_count) without double-counting range prefixes."""
    dual_count = sum(1 for _ in _DUAL_BOUND_RANGE.finditer(semantic_text))
    without_ranges = _DUAL_BOUND_WITH_PREFIX.sub(' ', semantic_text)
    comp_hits = [
        m for m in _COMPARISON_CLAUSE.finditer(without_ranges)
        if not _HOST_COMP_PREFIX.search(without_ranges[:m.start()])
    ]
    return dual_count, len(comp_hits) + 2 * dual_count


def _check_layer1_capabilities(
    call: TerminalCall,
    question: str,
    requested_field_map: tuple[tuple[str, str], ...],
) -> GuardOutcome | None:
    """Layer 1: Schema, tool capability, and tool-column consistency checks."""
    if isinstance(call, PartExperimentsCall):
        if call.target.type != 'part':
            return FeedbackRetry({'target': 'part_experiments requires target.type="part".'})
        if not call.relationshipKinds or len(set(call.relationshipKinds)) != len(call.relationshipKinds):
            return FeedbackRetry({'relationshipKinds': 'relationshipKinds must be nonempty without duplicates.'})
        if any(col in _RECORD_ONLY_COLUMNS for col in call.display.columns):
            return FeedbackRetry({
                'tool_column_mismatch': 'part_experiments returns experiment rows and cannot project measurement-level columns (recordId/measurementName/value/unit). Switch to measurements while preserving the part target, relationshipKinds, and columns.',
            })

    elif isinstance(call, MeasurementsCall):
        if call.target.type not in ('part', 'experiment', 'sample'):
            return FeedbackRetry({'target': 'measurements supports target.type in (part, experiment, sample).'})
        if call.target.type == 'part' and (not call.relationshipKinds or len(set(call.relationshipKinds)) != len(call.relationshipKinds)):
            return FeedbackRetry({'relationshipKinds': 'relationshipKinds must be nonempty without duplicates.'})

    elif isinstance(call, RecordMeasurementsCall):
        if call.target.type != 'experiment':
            return FeedbackRetry({'target': 'record_measurements requires target.type="experiment".'})
        if not (call.recordId and call.recordId.strip()):
            return ClarifyAction(
                missing_slot='record',
                reason_code='missing_record',
                question=question,
                draft_call=call,
            )

    elif isinstance(call, ExperimentMethodCall):
        if call.target.type not in ('experiment', 'sample'):
            return FeedbackRetry({'target': 'experiment_method supports target.type in (experiment, sample).'})

    elif isinstance(call, ObjectDetailsCall):
        if call.target.type == 'sample' and call.fields:
            return FeedbackRetry({'fields': 'object_details does not support fields on sample targets; use measurements or experiment target.'})
        allowed_fields = set(public_fields_for(call.target.type)) if call.target.type != 'sample' else set()
        bad_fields = [f for f in call.fields if f not in allowed_fields]
        if bad_fields:
            return FeedbackRetry({'fields': f'Unsupported object_details fields for {call.target.type}: {", ".join(bad_fields)}.'})
        if (call.target.type == 'experiment'
                and bool(call.recordId and call.recordId.strip())
                and (not call.fields or set(call.fields) == {'records'})
                and call.segment == 1
                and any(col in _MEASUREMENT_PROJECTION_COLUMNS for col in call.display.columns)):
            return FeedbackRetry({
                'tool_column_mismatch': (
                    'object_details returns raw field dumps without structured measurement facts or unit column issues. '
                    'Switch to record_measurements while preserving the experiment target (including mode="name" and match), '
                    'recordId, and display columns.'
                ),
            })

    elif isinstance(call, CatalogSearchCall):
        if call.field not in CATALOG_FIELDS[call.entityKind]:
            return FeedbackRetry({'field': f'Unsupported catalog_search field "{call.field}" for {call.entityKind}.'})
        if _RESERVED_CATALOG_CHARS.search(call.value):
            return ClarifyAction(
                missing_slot='condition',
                reason_code='invalid_search_name_symbols',
                question=question,
            )

    elif isinstance(call, MethodSearchCall):
        if call.searchIn == 'body' and call.match == 'exact':
            return UnsupportedAction('method_body_exact', question)

    elif isinstance(call, ExperimentSearchCall):
        if not call.sameRecord:
            return UnsupportedAction('condition_combination', question)
        if call.resultKind == 'records':
            return FeedbackRetry({
                'search_result_kind_unsupported': 'experiment_search returns matching experiments (resultKind="experiments"), not individual measurement rows.',
            })
        if not call.conditions and len(call.hosts) == 1:
            semantic_q = clean_semantic_text(question)
            if _METHOD_CATALOG_INTENT.search(semantic_q) and not _EXPERIMENT_DISCOVERY_CUE.search(semantic_q):
                return FeedbackRetry({
                    'tool_mismatch': (
                        'The user is asking which experimental methods/protocols exist in the GPCS method catalog '
                        '("实验方法" is a compound noun meaning method/protocol), not asking to search experiments by host. '
                        'Switch to method_search(searchIn="title", match="contains", term=...) using the literal topic/organism word from the user request.'
                    ),
                })
        valid_groups = set(HOST_GROUP_ALIASES.values())
        for host in call.hosts:
            if host.match == 'group' and host.value not in valid_groups:
                return FeedbackRetry({'hosts': f'Unsupported host group "{host.value}". Use match="exact" for specific hosts.'})
        for cond in call.conditions:
            if cond.op in ('gt', 'gte', 'lt', 'lte') and not (isinstance(cond.value, (int, float)) and not isinstance(cond.value, bool)):
                return FeedbackRetry({'conditions': f'Numeric comparison "{cond.op}" on "{cond.field}" requires a numeric value.'})
        if call.combination == 'or':
            by_field: dict[str, list[Condition]] = {}
            for cond in call.conditions:
                by_field.setdefault(cond.field.casefold(), []).append(cond)
            multi_groups = [grp for grp in by_field.values() if len(grp) >= 2]
            if len(multi_groups) == 1 and len(multi_groups[0]) == 2:
                pair = multi_groups[0]
                if (all(c.op in ('eq', 'contains') and isinstance(c.value, str) for c in pair)
                        and pair[0].value.strip().casefold() != pair[1].value.strip().casefold()):
                    pair_key = pair[0].field.casefold()
                    common = [c for c in call.conditions if c.field.casefold() != pair_key]
                    if len(common) < MAX_SEARCH_CONDITIONS:
                        draft = call.model_copy(update={'conditions': common, 'combination': 'and'})
                        return ClarifyAction(
                            missing_slot='condition',
                            reason_code='condition_options',
                            question=question,
                            condition_field=pair[0].field,
                            condition_options=(pair[0].value.strip(), pair[1].value.strip()),
                            condition_op=pair[0].op,
                            condition_scope=pair[0].scope,
                            draft_call=draft,
                            requested_field_map=requested_field_map,
                        )
            return UnsupportedAction('condition_combination', question)
        # Missing unit on numeric Temperature / Time -> deterministic clarification saving draft
        for cond in call.conditions:
            if (cond.field.casefold() in ('temperature', 'time')
                    and isinstance(cond.value, (int, float)) and not isinstance(cond.value, bool)
                    and not cond.unit):
                return ClarifyAction(
                    missing_slot='unit',
                    reason_code='condition_unit',
                    question=question,
                    condition_field=cond.field,
                    draft_call=call,
                    requested_field_map=requested_field_map,
                )
        if not call.hosts and not call.conditions:
            return ClarifyAction(
                missing_slot='condition',
                reason_code='condition_required',
                question=question,
            )
    return None


def _check_layer2_grounding(
    call: TerminalCall,
    message: str,
    question: str,
    grounding_text: str,
    non_excluded_text: str,
    current_non_excluded: str,
    effective_page: SessionObject | None,
    session: QueryState,
    *,
    bound_target: SessionObject | None,
    inherited_target: bool,
    inherited_record_id: bool,
    from_selection: bool,
    from_incremental: bool,
    base_conditions: tuple[Condition, ...],
    base_hosts: tuple[Host, ...],
) -> tuple[SessionObject | None, GuardOutcome | None]:
    """Layer 2: Objective grounding, ignore-current-page, and page-vs-previous conflict guards."""
    ignore_page = bool(_IGNORE_PAGE.search(message))
    explicit_scope = _explicit_scope_marker(message)
    resolved_bound = bound_target

    if hasattr(call, 'target') and not from_selection:
        target = call.target
        if ignore_page:
            if target.source == 'page' or target.referenceBasis == 'explicit_page':
                return None, FeedbackRetry({
                    'ignore_page_violated': 'The user explicitly asked to ignore the current page. Never bind source="page" or explicit_page.',
                })
            if (target.mode == 'id' and effective_page is not None and target.id == effective_page['id']
                    and target.id not in extract_numbers(current_non_excluded)):
                return None, FeedbackRetry({
                    'ignore_page_violated': 'The user excluded the current page. Do not bind the current page ID; use another stated target or ask_clarification.',
                })

        if inherited_target:
            # Incremental revision omitting target must still honor explicit page request or pronoun conflict.
            if (not ignore_page and effective_page is not None and session.current is not None
                    and effective_page['type'] == target.type
                    and session.current['type'] == effective_page['type']
                    and session.current['id'] != effective_page['id']):
                if explicit_scope == 'page' and (
                        resolved_bound is None
                        or (resolved_bound['type'], resolved_bound['id']) != (effective_page['type'], effective_page['id'])
                ):
                    return None, FeedbackRetry({
                        'scope_reference_mismatch': 'The user specified the current page; include target with source="page", referenceBasis="explicit_page".',
                    })
                if explicit_scope is None and _DEMONSTRATIVE_PRONOUN.search(clean_semantic_text(message)):
                    neutral_call = call.model_copy(update={
                        'target': GroundedTarget(
                            mode='reference',
                            type=target.type,
                            source='user_text',
                            referenceBasis='demonstrative',
                        ),
                    })
                    plan, _ = TaskMerger.terminal_to_query_plan(neutral_call)
                    return None, OfferConflictChoice(neutral_call, plan, question, effective_page, session.current)
        else:
            if target.mode == 'id':
                if target.source == 'user_text':
                    nums = extract_numbers(non_excluded_text)
                    if target.id not in nums:
                        if effective_page is not None and target.id == effective_page['id']:
                            return None, FeedbackRetry({
                                'page_id_copied': 'pageObject.id did not appear in the user message. Never copy pageObject.id into mode="id"; use mode="reference", source="page", referenceBasis="explicit_page" if referring to the current page, or ask_clarification.',
                            })
                        return None, FeedbackRetry({
                            'id_ungrounded': f'Numeric ID "{target.id}" does not appear in the user message.',
                        })
                elif target.source == 'session':
                    if (target.type, target.id) not in _session_verified_entities(session):
                        if effective_page is not None and target.id == effective_page['id']:
                            return None, FeedbackRetry({
                                'page_id_copied': 'Do not copy pageObject.id into mode="id" with source="session".',
                            })
                        return None, FeedbackRetry({
                            'id_ungrounded': f'Session entity {target.type}:{target.id} was not verified in this session.',
                        })
            elif target.mode == 'name':
                assert target.value is not None
                if target.value.strip().casefold() not in grounding_text.casefold():
                    return None, FeedbackRetry({
                        'ungrounded_literal': f'Entity name "{target.value}" does not appear in the user request.',
                    })
            elif target.mode == 'reference' and effective_page is not None:
                # Prevent hijacking an explicitly named different entity+ID onto the open pageObject.
                if (target.source == 'page' or target.referenceBasis == 'explicit_page'
                        or (target.referenceBasis == 'demonstrative'
                            and (session.current is None or session.current['type'] != target.type))):
                    explicit_refs = _explicit_typed_ids(current_non_excluded)
                    page_key = (effective_page['type'], effective_page['id'])
                    other_refs = {ref for ref in explicit_refs if ref != page_key}
                    if other_refs and explicit_scope != 'page':
                        return None, FeedbackRetry({
                            'target_mismatch': f'The user explicitly named another entity ({sorted(other_refs)}) without requesting the current page. Use that explicit target instead of binding pageObject.',
                        })

            # Page vs session.current / failed-task conflict guard (independent of model guess!)
            has_explicit_current_id = bool(target.mode == 'id' and target.source == 'user_text' and target.id in extract_numbers(current_non_excluded))
            has_explicit_current_name = bool(target.mode == 'name' and target.value and target.value.strip().casefold() in message.casefold())
            if (not ignore_page and not has_explicit_current_id and not has_explicit_current_name
                    and effective_page is not None and target.type == effective_page['type']):
                has_prev_conflict = (
                    session.current is not None
                    and session.current['type'] == effective_page['type']
                    and session.current['id'] != effective_page['id']
                )
                failed_task = session.active_task if (session.active_task and session.active_task.status == 'failed') else None
                failed_alt_label: str | None = None
                has_failed_conflict = False
                if not has_prev_conflict and failed_task is not None:
                    f_call = failed_task.base_call
                    if f_call is not None and hasattr(f_call, 'target') and f_call.target.type == effective_page['type']:
                        if f_call.target.mode == 'id' and f_call.target.id != effective_page['id']:
                            has_failed_conflict = True
                            failed_alt_label = f_call.target.id
                        elif f_call.target.mode == 'name' and f_call.target.value:
                            has_failed_conflict = True
                            failed_alt_label = f_call.target.value
                    elif f_call is None and failed_task.origin_question:
                        f_nums = extract_numbers(strip_excluded_and_examples(failed_task.origin_question)) - {effective_page['id']}
                        if len(f_nums) == 1:
                            has_failed_conflict = True
                            failed_alt_label = next(iter(f_nums))
                        elif len(f_nums) > 1 or (failed_task.origin_page is not None and failed_task.origin_page != effective_page):
                            has_failed_conflict = True
                            failed_alt_label = None

                if has_prev_conflict:
                    if explicit_scope is None:
                        plan, _ = TaskMerger.terminal_to_query_plan(call)
                        return None, OfferConflictChoice(call, plan, question, effective_page, session.current)
                    if explicit_scope == 'page' and target.source == 'session':
                        return None, FeedbackRetry({'scope_reference_mismatch': 'The user specified the current page; bind source="page", referenceBasis="explicit_page".'})
                    if explicit_scope == 'previous' and target.source == 'page':
                        return None, FeedbackRetry({'scope_reference_mismatch': 'The user specified the previous object; bind source="session", referenceBasis="explicit_previous".'})
                elif has_failed_conflict and explicit_scope is None:
                    return None, ClarifyAction(
                        missing_slot='target',
                        reason_code='target',
                        question=message,
                        missing_target=effective_page['type'],
                        draft_call=call,
                        server_template='target_failed_or_page' if failed_alt_label else 'target_failed_ambiguous',
                        failed_page_id=effective_page['id'],
                        failed_previous_label=failed_alt_label,
                    )

        # Reference target resolution
        if target.mode == 'reference' and resolved_bound is None:
            if target.referenceBasis == 'explicit_page':
                if effective_page is not None and effective_page['type'] == target.type:
                    resolved_bound = effective_page
                else:
                    return None, FeedbackRetry({'page_target_missing': f'No {target.type} pageObject is open to satisfy explicit_page.'})
            elif target.referenceBasis == 'explicit_previous':
                if session.current is not None and session.current['type'] == target.type:
                    resolved_bound = session.current
                else:
                    return None, FeedbackRetry({'previous_target_missing': f'No previous {target.type} exists in this session.'})
            else:
                page_ok = effective_page if (not ignore_page and effective_page is not None and effective_page['type'] == target.type) else None
                prev_ok = session.current if (session.current is not None and session.current['type'] == target.type) else None
                if page_ok is not None and prev_ok is not None and page_ok['id'] != prev_ok['id']:
                    plan, _ = TaskMerger.terminal_to_query_plan(call)
                    return None, OfferConflictChoice(call, plan, question, page_ok, prev_ok)
                resolved_bound = page_ok or prev_ok
                if resolved_bound is None:
                    reason: ClarificationReasonCode = 'record_experiment' if isinstance(call, RecordMeasurementsCall) else 'target'
                    return None, ClarifyAction(
                        missing_slot='target',
                        reason_code=reason,
                        question=question,
                        missing_target=target.type,
                        draft_call=call,
                    )
        elif target.mode == 'id' and resolved_bound is None:
            resolved_bound = {'type': target.type, 'id': target.id}

    # Literal grounding for non-inherited operands
    if isinstance(call, RecordMeasurementsCall) and not inherited_record_id and call.recordId:
        if call.recordId.strip().casefold() not in grounding_text.casefold():
            return None, FeedbackRetry({'ungrounded_literal': f'recordId "{call.recordId}" does not appear in the user request.'})
    if isinstance(call, ObjectDetailsCall) and call.recordId and not inherited_record_id:
        if call.recordId.strip().casefold() not in grounding_text.casefold():
            return None, FeedbackRetry({'ungrounded_literal': f'recordId "{call.recordId}" does not appear in the user request.'})
    if isinstance(call, MethodSearchCall) and not from_incremental:
        if call.term.strip().casefold() not in grounding_text.casefold():
            return None, FeedbackRetry({'ungrounded_literal': f'Method search term "{call.term}" does not appear in the user request.'})
    if isinstance(call, CatalogSearchCall) and not from_incremental:
        if call.value.strip().casefold() not in grounding_text.casefold():
            return None, FeedbackRetry({'ungrounded_literal': f'Catalog search value "{call.value}" does not appear in the user request.'})
    if isinstance(call, ExperimentSearchCall):
        base_host_keys = {(h.value.casefold(), h.match) for h in base_hosts}
        exact_host = TaskMerger.requests_exact_host(message)
        for host in call.hosts:
            if (host.value.casefold(), host.match) in base_host_keys:
                continue
            if exact_host and host.match != 'exact':
                return None, FeedbackRetry({'hosts': 'Exact host label matching was requested; keep host.match="exact" and copy the host literal verbatim.'})
            if not _host_grounded(host, grounding_text, exact_host):
                return None, FeedbackRetry({'ungrounded_literal': f'Host "{host.value}" is not grounded in the user request.'})
        base_cond_keys = {(c.field.casefold(), c.op, str(c.value).casefold()) for c in base_conditions}
        options = session.active_task.condition_options if session.active_task is not None else ()
        for cond in call.conditions:
            if (cond.field.casefold(), cond.op, str(cond.value).casefold()) in base_cond_keys:
                continue
            if not _value_grounded(cond.value, grounding_text, options):
                return None, FeedbackRetry({'ungrounded_literal': f'Condition value "{cond.value}" for "{cond.field}" is not grounded in the user request.'})

    return resolved_bound, None


def _check_layer3_asymmetric(
    call: TerminalCall,
    message: str,
    question: str,
    session: QueryState,
    *,
    from_selection: bool,
    from_incremental: bool,
    base_conditions: tuple[Condition, ...],
    step: int,
    prior_soft_codes: frozenset[str],
) -> GuardOutcome | None:
    """Layer 3: High-precision asymmetric hard/soft omission and over-scope challenges."""
    l3_text = message
    origin_l3: str | None = None
    if (not from_incremental and not from_selection
            and session.active_task is not None and session.active_task.status == 'awaiting_slot'
            and session.active_task.origin_question
            and not _is_union_scope_override(message)):
        origin_l3 = session.active_task.origin_question
        l3_text = origin_l3 + '\n' + message

    semantic_l3 = clean_semantic_text(l3_text)
    semantic_msg = clean_semantic_text(message)
    comp_source = _REMOVED_CONDITION_CLAUSE.sub(' ', semantic_msg) if from_incremental else semantic_msg
    msg_dual, msg_comp = _count_effective_comparisons(comp_source)
    if origin_l3 is not None:
        orig_dual, orig_comp = _count_effective_comparisons(clean_semantic_text(origin_l3))
        dual_count = max(msg_dual, orig_dual)
        effective_comp_count = max(msg_comp, orig_comp)
    else:
        dual_count, effective_comp_count = msg_dual, msg_comp

    # Layer 3 Hard Tier 2: unsupported filter operators (!=, cross-record, silent OR -> AND, >3 conditions)
    if isinstance(call, ExperimentSearchCall):
        if _INEQUALITY_OP.search(semantic_l3):
            return FeedbackRetry({
                'unsupported_filter_operator': 'Inequality (!= / not equal to) filters are unsupported. Return report_unsupported with reasonCode="condition_combination".',
            })
        if _CROSS_RECORD.search(semantic_l3):
            return FeedbackRetry({
                'unsupported_filter_operator': 'Cross-record condition combinations are unsupported. Return report_unsupported with reasonCode="condition_combination".',
            })
        or_match = _FILTER_OR_CUE.search(semantic_l3)
        if or_match and not _DISPLAY_OR_NOISE.search(or_match.group(0)) and call.combination == 'and':
            return FeedbackRetry({
                'unsupported_filter_operator': 'An OR filter was detected in the user request. Do not silently convert OR into AND or drop alternatives: for two alternative text values of the SAME field pass both with combination="or"; for cross-field OR return report_unsupported with reasonCode="condition_combination".',
            })
        if effective_comp_count > MAX_SEARCH_CONDITIONS:
            return FeedbackRetry({
                'conditions_limit': f'The request specifies {effective_comp_count} condition constraints, exceeding the limit of {MAX_SEARCH_CONDITIONS}. Never silently drop conditions; return ask_clarification with missingSlot="condition", reasonCode="conditions_limit".',
            })
        # Hard Tier 5: explicit dual-bound range dropped one bound
        if dual_count > 0:
            by_field_ops: dict[str, set[str]] = {}
            for cond in call.conditions:
                by_field_ops.setdefault(cond.field.casefold(), set()).add(cond.op)
            has_pair = any(
                bool(ops & {'gt', 'gte'}) and bool(ops & {'lt', 'lte'})
                for ops in by_field_ops.values()
            )
            if not has_pair:
                return FeedbackRetry({
                    'range_bound_dropped': 'An explicit numeric range with both lower and upper bounds was stated; include BOTH the lower bound (gt/gte) and upper bound (lt/lte) conditions.',
                })

    # Layer 3 Hard Tier 3: unilateral association scope contradiction or conflicting double exclusion
    if isinstance(call, (PartExperimentsCall, MeasurementsCall)) and call.target.type == 'part':
        expected_scope = _expected_association_scope(l3_text)
        if expected_scope == 'conflict':
            return ClarifyAction('relationship', 'association_scope', question)
        if expected_scope is not None and set(call.relationshipKinds) != expected_scope:
            return FeedbackRetry({
                'scope_contradiction': f'The request specifies a narrower association scope ({sorted(expected_scope)}), contradicting relationshipKinds={call.relationshipKinds}. Match the requested scope or ask_clarification.',
            })

    # Layer 3 Hard Tier 4: part-association experiments + all unrelated measurements inside them
    if isinstance(call, MeasurementsCall) and call.target.type == 'part' and _ASSOC_ALL_EXPERIMENT_ROWS.search(semantic_l3):
        part_draft = PartExperimentsCall(
            target=call.target,
            relationshipKinds=list(call.relationshipKinds),
            display=call.display,
        )
        return FeedbackRetry(
            {
                'association_context_measurements': 'Requesting ALL measurements inside associated experiments (including rows unrelated to the part) cannot run via measurements(part). Use ask_clarification with missingSlot="relationship", reasonCode="association_context_measurements", and draftCall=part_experiments.',
            },
            suggested_call=part_draft,
        )

    # Layer 3 Soft Tier 1 & 2 (confirmationNote allowed ONLY on step >= 2 matching prior_soft_codes)
    soft_issues: dict[str, str] = {}
    soft_codes: set[str] = set()
    has_confirm = bool(step >= 1 and call.confirmationNote and call.confirmationNote.strip())

    if isinstance(call, ExperimentSearchCall):
        if from_incremental and base_conditions:
            base_keys = {(c.field.casefold(), c.op, str(c.value).casefold()) for c in base_conditions}
            accounted = sum(
                1 for c in call.conditions
                if (c.field.casefold(), c.op, str(c.value).casefold()) not in base_keys
                or _value_grounded(c.value, comp_source)
            )
        else:
            accounted = len(call.conditions)
        if effective_comp_count > accounted and not (has_confirm and 'potential_dropped_condition' in prior_soft_codes):
            soft_issues['potential_dropped_condition'] = (
                f'The request appears to contain {effective_comp_count} comparison constraints, but only {accounted} '
                'matching condition(s) were emitted. Include every stated filter, or confirm via confirmationNote if extra comparisons were non-filter prose.'
            )
            soft_codes.add('potential_dropped_condition')

    if isinstance(call, (PartExperimentsCall, ExperimentSearchCall, MethodSearchCall)):
        msg_range = _expected_result_range(semantic_msg)
        if msg_range is not None:
            expected_range: Literal['batch', 'all'] | None = msg_range
        elif (from_incremental and session.active_task is not None
              and session.active_task.status == 'awaiting_slot'
              and session.active_task.origin_question):
            expected_range = _expected_result_range(clean_semantic_text(session.active_task.origin_question))
        else:
            expected_range = _expected_result_range(semantic_l3)
        if (expected_range is not None and call.resultRange != expected_range
                and not (has_confirm and 'range_mismatch' in prior_soft_codes)):
            if expected_range == 'all':
                soft_issues['range_mismatch'] = (
                    'The request asks for the complete/all list, but resultRange="batch". '
                    'Set resultRange="all" or confirm via confirmationNote.'
                )
            else:
                soft_issues['range_mismatch'] = (
                    'The request explicitly asks for only the first page/batch, but resultRange="all". '
                    'Set resultRange="batch" or confirm via confirmationNote.'
                )
            soft_codes.add('range_mismatch')

    if soft_issues:
        return FeedbackRetry(soft_issues, soft_codes=frozenset(soft_codes))
    return None


def check_terminal(
    call: TerminalCall,
    message: str,
    page: SessionObject | None,
    session: QueryState,
    *,
    origin_question: str | None = None,
    origin_page: SessionObject | None = None,
    requested_field_map: tuple[tuple[str, str], ...] = (),
    bound_target: SessionObject | None = None,
    inherited_target: bool = False,
    inherited_record_id: bool = False,
    from_selection: bool = False,
    from_incremental: bool = False,
    base_conditions: tuple[Condition, ...] = (),
    base_hosts: tuple[Host, ...] = (),
    step: int = 0,
    prior_soft_codes: frozenset[str] = frozenset(),
) -> GuardOutcome:
    """Run Layers 1-3 deterministic verification on a TerminalCall."""
    question = origin_question or message
    grounding_text = question if message in question else (question + '\n' + message)
    non_excluded_text = strip_excluded_and_examples(grounding_text)
    current_non_excluded = strip_excluded_and_examples(message)

    # Normalize display & fresh experiment_search before Layer 1-3 checks
    call = call.model_copy(update={'display': TaskMerger.normalize_display_spec(call.display)})
    if isinstance(call, ExperimentSearchCall) and not from_incremental:
        call, requested_field_map, norm_issues = _normalize_fresh_search(call, grounding_text)
        if norm_issues:
            return FeedbackRetry(norm_issues)

    # Layer 3 Hard Tier 1: write / external API check (runs early)
    if is_readonly_or_external(message):
        return FeedbackRetry({
            'readonly_or_external': 'Write operations and external APIs are unsupported. Return report_unsupported with reasonCode="readonly".',
        })

    l1_outcome = _check_layer1_capabilities(call, question, requested_field_map)
    if l1_outcome is not None:
        return l1_outcome

    effective_page = page if page is not None else (origin_page if from_incremental else None)
    resolved_bound, l2_outcome = _check_layer2_grounding(
        call,
        message,
        question,
        grounding_text,
        non_excluded_text,
        current_non_excluded,
        effective_page,
        session,
        bound_target=bound_target,
        inherited_target=inherited_target,
        inherited_record_id=inherited_record_id,
        from_selection=from_selection,
        from_incremental=from_incremental,
        base_conditions=base_conditions,
        base_hosts=base_hosts,
    )
    if l2_outcome is not None:
        return l2_outcome

    l3_outcome = _check_layer3_asymmetric(
        call,
        message,
        question,
        session,
        from_selection=from_selection,
        from_incremental=from_incremental,
        base_conditions=base_conditions,
        step=step,
        prior_soft_codes=prior_soft_codes,
    )
    if l3_outcome is not None:
        return l3_outcome

    plan, req_fields = TaskMerger.terminal_to_query_plan(
        call,
        bound_target=resolved_bound,
        requested_field_map=requested_field_map,
    )
    return ExecuteTerminal(
        call=call,
        plan=plan,
        question=question,
        requested_fields=req_fields,
        requested_field_map=requested_field_map,
        bound_target=resolved_bound,
        page=effective_page,
        from_selection=from_selection,
    )


def converge_issues(
    issues: dict[str, str],
    message: str,
    last_call: TerminalCall | None = None,
    suggested_call: TerminalCall | None = None,
) -> GuardOutcome:
    """Deterministically converge unresolved Guard errors to controlled clarification/unsupported (never HTTP 500)."""
    codes = set(issues)
    if 'readonly_or_external' in codes:
        return UnsupportedAction('readonly', message)
    if 'unsupported_filter_operator' in codes:
        return UnsupportedAction('condition_combination', message)
    if 'conditions_limit' in codes:
        return ClarifyAction('condition', 'conditions_limit', message)
    if 'association_context_measurements' in codes:
        return ClarifyAction(
            'relationship',
            'association_context_measurements',
            message,
            draft_call=suggested_call or last_call,
        )
    if 'scope_contradiction' in codes:
        return ClarifyAction('relationship', 'association_scope', message)
    if 'tool_mismatch' in codes:
        return ClarifyAction('target', 'target', message, missing_target='method')
    if codes & {'tool_column_mismatch', 'search_result_kind_unsupported'}:
        if isinstance(last_call, ObjectDetailsCall):
            return ClarifyAction('target', 'record_experiment', message, missing_target='experiment')
        return ClarifyAction('result_kind', 'association_grain', message)
    if codes & {
        'page_id_copied',
        'id_ungrounded',
        'ignore_page_violated',
        'page_target_missing',
        'previous_target_missing',
        'scope_reference_mismatch',
        'target_mismatch',
        'draft_call_required',
    }:
        fixed_target: TargetKind | None = 'experiment' if isinstance(last_call, RecordMeasurementsCall) else None
        reason: ClarificationReasonCode = 'record_experiment' if isinstance(last_call, RecordMeasurementsCall) else 'target'
        return ClarifyAction('target', reason, message, missing_target=fixed_target)
    if codes & {'field_truncated', 'range_bound_dropped', 'potential_dropped_condition', 'ungrounded_literal', 'hosts', 'conditions'}:
        return ClarifyAction('condition', 'condition_required', message)
    return ClarifyAction('target', 'target', message)
