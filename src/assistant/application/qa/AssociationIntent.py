"""Check explicit part association limits and the requested result grain."""
from dataclasses import dataclass, replace
import re
from typing import Literal

from assistant.application.query.QueryPlan import DialogueAction, ObjectAction, QueryPlan
from assistant.application.qa.QueryIntent import MEASUREMENT_LOCATION, QUOTED_NAME, numbered_mentions, without_format_examples


_PART = re.compile(r'元件|\bparts?\b', re.I)
_EXPERIMENT = re.compile(r'实验|\b(?:experiments?|assays?|stud(?:y|ies))\b', re.I)
_ASSOCIATION = re.compile(r'关联|用(?:于|过)|使用|引用|参与|\b(?:associated|related|used|referenced|linked)\b', re.I)
_EXPERIMENT_LIST_FOR_PART = re.compile(
    r'\b(?:(?:list|show|find)\s+(?:me\s+)?(?:all\s+)?(?:the\s+)?|which\s+)'
    r'(?:experiments\s+for\s+(?:(?:this|that|the\s+current)\s+)?part|its\s+experiments)\b', re.I,
)
_EXPERIMENT_LIST_CHOICE = re.compile(
    r'^\s*(?:那就|改为|就)?(?:只|仅)?(?:要|给我?|列出?|看)?\s*实验(?:清单|列表)'
    r'(?:\s*(?:就好|就行|即可))?(?:[，。？！、,!?.\s]|$)|'
    r'^\s*(?:just|only)?\s*(?:the\s+)?experiment\s+list\b', re.I,
)
_UNCONFIRMED_CHOICE = re.compile(
    r'不(?:确定|清楚|知道)|(?:还)?没(?:有)?(?:决定|选定|确认|确定)|'
    r"\b(?:not\s+sure|unsure|undecided|(?:have\s+not|haven't)\s+decided)\b", re.I,
)
_MEASURED_PART = r'(?:(?:(?:this|that|the)(?:\s+(?:original|same|chosen))?\s+)?parts?|it)'
_DIRECT_ACTIVITY_VERB = (
    r'(?:measur(?:e[sd]?|ing)|quantif(?:y|ies|ied|ying)|assay(?:s|ed|ing)?|'
    r'test(?:s|ed|ing)?|characteriz(?:e[sd]?|ing)|evaluat(?:e[sd]?|ing)|assess(?:es|ed|ing)?|profil(?:e[sd]?|ing))'
)
_DIRECT_MEASURE = (
    rf'\b(?:directly\s+{_DIRECT_ACTIVITY_VERB}\s+{_MEASURED_PART}|{_DIRECT_ACTIVITY_VERB}\s+{_MEASURED_PART}\s+directly|'
    rf'directly\s+on\s+(?:(?:this|that|the)\s+)?parts?\b)'
)
_DIRECT = re.compile(
    r'直接\s*标(?:记了?|了|有)\s*(?=(?:该|这(?:个|项)|那(?:个|项))?\s*元件'
    r'(?!\s*(?:的\s*)?(?:名(?:称|字)?|编号|ID\b)))|'
    r'直接\s*涉及(?:到|了)?\s*(?=(?:的|(?:哪(?:些|个)|多少|什么)\s*(?:项|个)?)\s*实验|'
    r'(?:该|这(?:个|项)|那(?:个|项))?\s*元件(?!\s*(?:的\s*)?(?:名(?:称|字)?|编号|ID\b)))|'
    r'直接\s*(?:测(?:量|到|得|试|定)(?:了|到|的|过)?|(?:测量\s*)?(?:关联|引用|使用|出现))|直接(?=的(?:[，。！？、,!?\s]|$))|\bdirect\s+ones?\b|'
    r'\bdirect[-\s]+only(?:\s+(?:associat\w*|relat\w*|referenc\w*|link\w*|records?|measurements?|experiments?|assays?|stud(?:y|ies)|matches?|ones?))?\b|'
    r'\bdirect(?:ly)?[-\s]+(?:associat\w*|relat\w*|referenc\w*|used|link\w*|records?|measurements?)\b|'
    r'\b(?:referenced|used|linked|associated)\s+directly\b|'
    r'\brecords?\s+(?:(?:that|which)\s+)?directly\s+(?:cites?|lists?|names?|mentions?)\b|'
    r'\bdirectly\s+(?:cites?|names?|mentions?|uses?)\s+(?:(?:this|that|the)\s+)?(?:parts?|it)\b'
    rf'(?!\s+(?:names?|titles?|IDs?|numbers?|labels?)\b)|{_DIRECT_MEASURE}', re.I,
)
_CONTEXT_LINK_TERM = (
    r'(?:(?:genetic|biological)[-\s]+context[-\s]+matches|'
    r'(?:(?:genetic|biological)[-\s]+)?context[-\s]+only\s+(?:links?|associations?|matches?|relationships?))'
)
_THROUGH_CONTEXT = (
    r'(?:via|through)\s+(?:(?:a|the|its)\s+)?'
    r'(?:(?:(?:genetic|biological)\s+)?contexts?|(?:genetic|biological)\s+backgrounds?)'
)
_CONTEXT_TERM_ZH = r'(?:(?:经(?:由|过)?|通过|由)\s*)?(?:(?:表达框|质粒|载体)\s*[/／、]\s*)?(?:(?:遗传|生物)?背景|(?:遗传|生物|基因)?上下文)'
_CONTEXT_LOOKUP_ZH = (
    r'(?:从\s*(?:(?:遗传|生物)?背景|上下文)\s*(?:能|可以)?(?:查|找)(?:得到|到|出)(?=的\s*关联\s*实验)|'
    rf'以\s*{_CONTEXT_TERM_ZH}\s*关系\s*(?:查询|查找|检索))'
)
_CONTEXT = re.compile(
    rf'{_CONTEXT_TERM_ZH}\s*(?:这(?:一)?[种类]\s*)?(?:关联|联系|关系|匹配)|'
    r'(?:背景|上下文|间接)(?=的(?:[，。！？、,!?\s]|$))|\b(?:contextual|indirect)\s+ones?\b|'
    rf'{_CONTEXT_LOOKUP_ZH}|'
    rf'\b{_THROUGH_CONTEXT}\b|'
    r'\b(?:context[-\s]+(?:records?|associat\w*|relat\w*|measurements?)|'
    rf'{_CONTEXT_LINK_TERM}|'
    r'contextually\s+(?:associated|related))\b', re.I,
)
_CONTEXT_TERM = r'(?:(?:genetic|biological)[-\s]+)?context(?:ual)?'
_CONTEXT_LINK_KIND = rf'{_CONTEXT_TERM}(?:[-\s]+only)?'
_MEASUREMENT_RELATION = r'measurement(?:[-\s]+(?:records?|associations?|links?))?'
_DIRECT_TERM_ZH = r'直接(?:测量|关联)?'
_INCLUSIVE_RELATIONS_ZH = (
    rf'(?:{_DIRECT_TERM_ZH}\s*或(?:者)?\s*{_CONTEXT_TERM_ZH}|'
    rf'{_CONTEXT_TERM_ZH}\s*或(?:者)?\s*{_DIRECT_TERM_ZH})'
    r'\s*任(?:意)?一(?:种)?(?:关联)?\s*(?:都算|均可|即可)'
)
_MEASUREMENT_ROUTE_ZH = r'(?:实测|直接\s*测量)(?:\s*(?:关联|引用))?'
_CONTEXT_ROUTE_ZH = rf'{_CONTEXT_TERM_ZH}\s*(?:关联|联系)'
_RELATION_JOIN_ZH = r'\s*(?:或(?:者)?|与|和|及|、)\s*'
_COORDINATED_ROUTES_ZH = (
    rf'(?:{_MEASUREMENT_ROUTE_ZH}{_RELATION_JOIN_ZH}{_CONTEXT_ROUTE_ZH}|'
    rf'{_CONTEXT_ROUTE_ZH}{_RELATION_JOIN_ZH}{_MEASUREMENT_ROUTE_ZH})'
)
_COUNTED_ROUTES_ZH = (
    rf'(?:{_DIRECT_TERM_ZH}{_RELATION_JOIN_ZH}{_CONTEXT_TERM_ZH}|'
    rf'{_CONTEXT_TERM_ZH}{_RELATION_JOIN_ZH}{_DIRECT_TERM_ZH})\s*(?:都|均)\s*(?:算(?:上)?|计入)'
)
_BOTH_ASSOCIATION_KINDS = (
    rf'\bcount(?:ing)?\s+both\s+(?:{_MEASUREMENT_RELATION}\s+and\s+{_CONTEXT_TERM}|'
    rf'{_CONTEXT_TERM}\s+and\s+{_MEASUREMENT_RELATION})\b'
)
_RELATION_LABEL_TERM = rf'(?:{_CONTEXT_LINK_TERM}|{_DIRECT_MEASURE})'
_LABEL_NOUN = r'(?:caption|column(?:\s+(?:heading|name|label))?|(?:table\s+)?(?:header|heading|title))'
_RELATION_LABELS = re.compile(
    rf'(?:标明|标注|标清|注明|区分|说明)\s*(?:每(?:一)?(?:项|个(?:实验)?)\s*)?(?:'
    rf'是否\s*(?:为|属于)?\s*(?:直接(?:测量(?:关联)?|定量|检测|表征|评估|记录|关联|涉及)|{_CONTEXT_TERM_ZH}(?:关联)?)|'
    rf'(?:是)?(?:直接(?:关联)?\s*(?:还是|或)\s*{_CONTEXT_TERM_ZH}(?:关联)?|'
    rf'{_CONTEXT_TERM_ZH}(?:关联)?\s*(?:还是|或)\s*直接(?:关联)?)|{_COORDINATED_ROUTES_ZH})|'
    r'(?:表头|列名)\s*(?:写(?:成|为)?|设(?:成|为)?|用|叫|为|是|[:：])\s*'
    rf'(?:直接\s*涉及|{_CONTEXT_LOOKUP_ZH}|{_INCLUSIVE_RELATIONS_ZH}|{_COORDINATED_ROUTES_ZH}|{_COUNTED_ROUTES_ZH})|'
    rf'(?:{_COORDINATED_ROUTES_ZH}|{_COUNTED_ROUTES_ZH})\s*(?:作为?|用作)\s*(?:表头|列名)|'
    rf'\b(?:(?:label|mark|flag|highlight)\s+(?:the\s+)?|'
    rf'{_LABEL_NOUN}\s+(?:is|reads?|named|labelled|labeled|called|titled|as|to)\s+){_RELATION_LABEL_TERM}\b|'
    rf'{_RELATION_LABEL_TERM}\s+as\s+(?:(?:a|the)\s+)?{_LABEL_NOUN}\b|'
    rf'\b(?:{_CONTEXT_LINK_TERM}|{_THROUGH_CONTEXT})\s+as\s+(?:a|the)\s+'
    r'(?:(?:column|table)\s+)?(?:column|header|heading)\b|'
    r'\b(?:indicat(?:e|ing)|show(?:ing)?|label(?:ing|ling)?|mark(?:ing)?|not(?:e|ing)|flag(?:ging)?|specify(?:ing)?|tell\s+me)\s+whether\s+'
    r'(?:(?!\b(?:and|but)\s+(?:only|exclude|keep|include|restrict|limit|return|list)\b)[^,.?!;\r\n])+',
    re.I,
)
_DIRECT_DISPLAY = re.compile(
    r'直接\s*(?:列出|给出|展示)|\bdirectly\s+(?:list|show|display|give)'
    r'(?=\s+(?:(?:all|the)\s+)*(?:experiments?|IDs?|sources?|results?|them)\b)', re.I,
)
_SCOPE_TERMS = re.compile(
    r'直接|间接|背景|上下文|本身|自身|\b(?:direct(?:ly)?|indirect(?:ly)?|contextual(?:ly)?|'
    r'(?:genetic|biological)[-\s]+(?:contexts?|backgrounds?)|(?:their|its)\s+own\s+(?:components?|records?))\b', re.I,
)
SCOPE_PATH = re.compile(r'action\.relationshipKinds(?:\[[0-9]+\])?')
_SHARED_RELATION = re.compile(
    rf'\b(?:direct\s+and\s+{_CONTEXT_LINK_KIND}|{_CONTEXT_LINK_KIND}\s+and\s+direct)[-\s]+(?:associat\w*|relation\w*|link\w*)\b|'
    rf'\b(?:either\s+)?direct\s+measurement\s+(?:and|or)\s+(?:(?:genetic|biological)\s+)?(?:context|background)\b|'
    rf'\b(?:either\s+)?(?:(?:genetic|biological)\s+)?(?:context|background)\s+(?:and|or)\s+direct\s+measurement\b|'
    rf'(?:直接\s*[和与及、]\s*{_CONTEXT_TERM_ZH}|{_CONTEXT_TERM_ZH}\s*[和与及、]\s*直接)\s*关联|'
    rf'{_INCLUSIVE_RELATIONS_ZH}|{_COORDINATED_ROUTES_ZH}|{_COUNTED_ROUTES_ZH}|'
    rf'{_BOTH_ASSOCIATION_KINDS}',
    re.I,
)
_RELATION_OBJECT = re.compile(r'\s*(?:的\s*)?(?:(?:全部|所有)\s*)?(?:实验|测量|记录|\b(?:experiments?|measurements?|records?)\b)', re.I)
_PART_NAME_INTRO = re.compile(r'(?:元件|\bpart)\s*$', re.I)
_RECORD_GRAIN = re.compile(
    r'逐条(?:测量|记录)?|每(?:一)?条(?:测量)?记录|(?:逐个|每个)测量记录|'
    r'(?:关联(?:的)?|列出(?:所有|全部)?)\s*(?:测量)?记录|'
    r'\b(?:each|every|per)\s+(?:measurement\s+)?record\b|\brecord\s+by\s+record\b|'
    r'\b(?:associated|linked)\s+(?:measurement\s+)?records\b|'
    r'\b(?:list|show|return)\s+(?:(?:all|the)\s+)?(?:measurement\s+)?records\b', re.I,
)
_RECORD_LIST_REQUEST = re.compile(
    r'(?:^|[，,。；;？！?!\n]|\.(?=\s))\s*(?:请)?'
    r'(?:逐条(?:列出|返回|显示)?|(?:列出|返回|显示|给我)(?:逐条|每(?:一)?条|所有|全部)?)\s*(?:测量)?记录|'
    r'(?:^|[,.!?;\n])\s*(?:please\s+)?(?:list|show|return|give)\s+'
    r'(?:(?:all|the|each|every)\s+)*(?:measurement\s+)?(?:records?|measurement\s+rows?)\b|'
    r'(?:^|[，,。；;？！?!\n])\s*(?:请\s*)?每(?:一)?条(?:(?:命中|匹配)(?:的)?)?(?:测量)?记录\s*'
    r'(?:各|单独|分别)?\s*(?:为|占)?\s*(?:一|1)\s*行|'
    r'(?:^|[，,。；;？！?!\n])\s*(?:请\s*)?(?:按(?:每(?:一)?条)?|逐条)(?:测量)?记录\s*(?:输出|展示|返回|列出|显示)|'
    r'(?:^|[,.!?;\n])\s*(?:please\s+)?(?:use\s+)?(?:one|a)\s+row\s+per\s+(?:measurement\s+)?record\b|'
    r'(?:^|[,.!?;\n])\s*(?:please\s+)?(?:output|return|list)\s+(?:the\s+results\s+)?'
    r'(?:by|per)\s+(?:measurement\s+)?record\b', re.I,
)
_MEASUREMENT_FACTS = re.compile(
    r'测量名(?:称)?|测量值|原始(?:测量)?(?:数)?值|原值|记录(?:号|编号)|单位|'
    r'\b(?:measurement\s+(?:names?|values?)|measurements?|raw\s+values?|record\s+IDs?|'
    r'saved\s+values?|units?|numerical\s+(?:results?|readings?|values?))\b(?!\s+records?\b)|'
    r'\b(?:include|give|show|list)\s+(?:the\s+)?values?\b|'
    r'\bnumbers?\s+(?:(?:was|were)\s+)?recorded\s+(?:per|for\s+each)\s+replicate\b', re.I,
)
_MEASUREMENT_RELATION_LABEL = re.compile(
    r'\b(?:direct|contextual)\s+measurement\s+(?=(?:associations?|links?|relationships?|references?)\b)|'
    rf'\bmeasurement-(?=(?:linked|associated|related)\s+experiments?\b)|'
    rf'{MEASUREMENT_LOCATION}|{_BOTH_ASSOCIATION_KINDS}', re.I,
)
_DIRECT_MEASUREMENT_LINK = re.compile(
    r'\b(?:as|via|through)\s+(?:(?:a|the|either)\s+)?direct\s+measurement\b|'
    r'\b(?:with(?:\s+no)?|having(?:\s+no)?|only\s+(?:counting|including))\s+(?:(?:all|the|any)\s+)?'
    r'(?:direct\s+measurements?\b|measurements?\s+(?:made|recorded|taken)\s+directly\b)|'
    r'\b(?:excluding|omitting|except)\s+(?:(?:all|the|any)\s+)?(?:direct\s+)?'
    r'measurements?(?:\s+(?:made|recorded|taken))?(?=\s+directly\b|\s+on\b|\s*[,.;!?]|$)', re.I,
)
_EXPERIMENT_LIST_OUTPUT = re.compile(
    r'\b(?:which\s+(?:experiments?|assays?|studies)|(?:one|a)\s+row\s+per\s+(?:experiment|assay|study)|'
    r'(?:each|every)\s+(?:experiment|assay|study))\b|'
    r'\b(?:list|show|give|return|provide|need|want|report|include|compile)\s+'
    r'(?:(?:me|only|the|their|each|every|all|an?|matching|overview\s+table\s+of)\s+)*'
    r'(?:(?:experiments?|assays?|stud(?:y|ies))\b|(?:experiment|assay)\s+(?:IDs?|identifiers?|names?|titles?)\b)', re.I,
)
_RECORD_IN_EXPERIMENT_SET = re.compile(
    r'(?:仅|只)(?:经|由|通过)?(?:(?:遗传|生物)?背景|上下文)关联(?:的)?实验'
    r'(?:里(?:面)?|中)?(?:的)?\s*(?:全部|所有)?(?:测量|记录)|'
    r'\b(?:records?|measurements?)\s+(?:from|in)\s+(?:the\s+)?'
    r'(?:context[- ]only experiments|experiments\s+(?:only\s+)?(?:associated\s+)?'
    r'(?:solely|only)\s+(?:via|through)\s+(?:the\s+)?(?:genetic\s+)?context)\b', re.I,
)
_EXPERIMENT_GROUP = (
    r'(?:(?:for\s+)?(?:each|every)\s+(?:(?:of\s+)?(?:these|those|the)\s+)?'
    r'(?:(?:selected|matching|matched|associated)\s+)?|(?:these|those)\s+|'
    r'the\s+(?:selected|matching|matched|associated)\s+)(?:experiments?|assays?|studies)\b'
)
_EVERY_MEASUREMENT = (
    r'(?:all|every)\s+(?:of\s+the\s+)?'
    r'(?:(?:internal|saved|recorded|raw|individual|underlying|other|unrelated|measurement)\s+)*'
    r'(?:measurements?|records?|rows?)\b'
)
_ALL_EXPERIMENT_RECORDS = re.compile(
    r'(?:这些|上述|选中的|筛出的|匹配的|找到的|关联的)实验(?:里(?:面)?|中|内)?(?:的)?'
    r'(?:每(?:一)?条|全部|所有)\s*(?:测量|记录|数据行)|'
    rf'\b{_EVERY_MEASUREMENT}\s+(?:from|in|of|for)\s+{_EXPERIMENT_GROUP}|'
    rf'\b{_EXPERIMENT_GROUP}\s*,?\s*(?:(?:return|list|show|give|include)\s+)?{_EVERY_MEASUREMENT}', re.I,
)
_OTHER_PART_ROWS = re.compile(
    r'(?:其他|不同|无关)元件(?:上)?(?:的|记录的)?(?:全部|所有)?(?:测量|记录|数据行|行)|'
    r'\b(?:measurements?|records?|rows?)\s+(?:(?:recorded|measured|taken)\s+)?(?:on|for)\s+'
    r'(?:(?:completely|entirely)\s+)?(?:other|different|unrelated)\s+parts?\b', re.I,
)
_OTHER_PART_NEG = re.compile(
    r'(?:排除|剔除|不要|不含|不包含|不包括|不计入|除去|勿含|'
    r"\b(?:exclud(?:e|es|ing)|omit(?:s|ting)?|without|except|not|no|(?:do|does|did)\s+not|(?:don|doesn|didn)['’]t)\b)",
    re.I,
)
_RECORDS_INSIDE_SELECTION = re.compile(
    rf'\b{_EVERY_MEASUREMENT}\s+(?:inside|within)\s+{_EXPERIMENT_GROUP}', re.I,
)
_DIRECT_RECORD_VERB = r'(?:reference|mention|cite|use)s?'
_DIRECT_EXPERIMENT_SELECTION = re.compile(
    r'\s*(?:please\s+)?(?:use|using)\s+part\s*#?\s*(?P<id>[0-9]{1,20})'
    r'\s+to\s+(?:select|identify|find|filter|locate)\s+(?:the\s+)?experiments?\s+'
    rf'(?:it\s+directly\s+{_DIRECT_RECORD_VERB}|(?:that|which)\s+directly\s+{_DIRECT_RECORD_VERB}\s+it)'
    r'\s*[,.;]\s*(?:then\s+)?(?:show|return|list)\s+', re.I,
)
_DIRECT_RECORD_RESTRICTION = re.compile(
    rf'\s+(?:that|which)\s+directly\s+{_DIRECT_RECORD_VERB}\s+part\s*#?\s*(?P<id>[0-9]{{1,20}})'
    r'\s*[,.;]\s*(?:exclude|omit)\s+unrelated\s+(?:measurements?|records?|rows?)\s*[.!?]?\s*', re.I,
)
_ONLY = re.compile(r'(?:只|仅|唯)\s*(?:要|保留|查(?:询)?|看|列出?|算)?\s*$|\b(?:only|solely)\s+(?:(?:the|those)\s+)?$', re.I)
_EXCLUDE = re.compile(
    r'(?:不要|排除|剔除|不包括|不看|(?<!有)没有|未曾|未)\s*(?:看|列出|查找|查询|'
    r'(?:(?:该|这(?:个)?|那(?:个)?)?元件\s*#?\s*[0-9０-９]*\s*的))?\s*$|'
    r'(?:不|勿|非)\s*$|'
    r'\b(?:exclude|excluding|omit|omitting|except|leave\s+out|leaving\s+out|filter\s+out|filtering\s+out|drop|dropping|skip|skipping)\s+(?:(?:all|the|any)\s+)?'
    r'(?:experiments?|measurements?|records?|rows?)'
    r'(?:[，,][^,，.!?。；！？\n]{1,25}[，,])?\s+'
    r'(?:(?:with|having)\s+(?:(?:a|the)\s+)?|(?:made|recorded|taken|associated|related|linked|that|which)\s+)$|'
    r'\b(?:exclude|excluding|omit|omitting|except|without|leave\s+out|leaving\s+out|filter\s+out|filtering\s+out|drop|dropping|skip|skipping)(?:\s+(?:all|the|any|those|such))*\s*$|'
    r"\b(?:not|(?:don|doesn|didn)['’]t)\s*$|\bnon-$", re.I,
)
_ONLY_COMPOUND = re.compile(r'[-\s]only\b', re.I)
_NEGATED_ONLY_PREFIX = re.compile(
    r"(?:不要|并非|不是|不)\s*(?:只|仅|限(?:于|定为))\s*$|"
    r"\b(?:(?:do\s+not|don['’]t|never)\s+(?:limit|restrict)(?:\s+(?:the\s+|this\s+|these\s+|our\s+|my\s+)?\w+){0,3}\s+to|"
    r"(?:not|never)\s+(?:limited|restricted)\s+to)\s*$",
    re.I,
)
_ADDITIVE_INCLUDE = re.compile(
    r'(?:^|\b)(?:include|including|add|adding|count|counting|also)\b|\btoo\b|\bas\s+well\b|也|以及|都算|计入',
    re.I,
)
_LOCAL_CLAUSE_SEP = re.compile(r'[，,。；;！？!?\n]|\.(?=\s|$)')
DOUBLE_NEGATION_PREFIX = re.compile(
    r"(?:不要|别|不用|不必|无需|不能|不可|不得|非|不|"
    r"\b(?:do\s+not|don['’]t|cannot|can['’]t|never|not|without))\s*(?:把|将)?\s*$", re.I,
)
POSTPOSED_EXCLUDE_ZH = re.compile(r'^(?:的\s*)?(?:(?:先|都|均|全|全部|一律|统一|暂且|暂时)\s*)?(?:排除(?:掉)?|剔除(?:掉)?|不要|不算|不计入|除去)')
_POSTPOSED_EXCLUDE_ZH_TAIL = re.compile(r'^[^,，;.!?。；！？\n]{0,12}?' + POSTPOSED_EXCLUDE_ZH.pattern[1:])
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


def _without_relation_labels(message: str) -> str:
    question = without_format_examples(message)
    for pattern in (_RELATION_LABELS, _DIRECT_DISPLAY):
        question = pattern.sub(lambda match: ' ' * len(match[0]), question)
    return question


def association_wording(message: str) -> str:
    """Return query text with format examples, relation column labels and display verbs masked."""
    question = _without_relation_labels(message)

    def keep_quoted_predicate(quote: re.Match[str]) -> str:
        label = quote[0][1:-1]
        if (any(pattern.fullmatch(label.strip()) for pattern in (_DIRECT, _CONTEXT, _SHARED_RELATION))
                and _RELATION_OBJECT.match(question, quote.end())
                and not _PART_NAME_INTRO.search(question, 0, quote.start())):
            return ' ' + label + ' '
        return ' ' * len(quote[0])

    return QUOTED_NAME.sub(keep_quoted_predicate, question)


def requests_record_rows(wording: str) -> bool:
    facts = _MEASUREMENT_RELATION_LABEL.sub(' ', wording)
    if _EXPERIMENT_LIST_OUTPUT.search(wording):
        facts = _DIRECT_MEASUREMENT_LINK.sub(' ', facts)
    return bool(requests_record_listing(wording) or _RECORD_GRAIN.search(wording) or _MEASUREMENT_FACTS.search(facts))


def requests_record_listing(wording: str) -> bool:
    return bool(_RECORD_LIST_REQUEST.search(wording))


def _requests_whole_experiment_records(question: str) -> bool:
    if _ALL_EXPERIMENT_RECORDS.search(question):
        return True
    for match in _OTHER_PART_ROWS.finditer(question):
        clause_start = 0
        for sep in re.finditer(r'[，,。；;！？!?\n]|\.(?=\s|$)', question[:match.start()]):
            clause_start = sep.end()
        if not _OTHER_PART_NEG.search(question[clause_start:match.start()]):
            return True
    for request in _RECORDS_INSIDE_SELECTION.finditer(question):
        selection = _DIRECT_EXPERIMENT_SELECTION.fullmatch(question, 0, request.start())
        restriction = _DIRECT_RECORD_RESTRICTION.fullmatch(question, request.end())
        if not (selection and restriction and selection['id'].lstrip('0') == restriction['id'].lstrip('0')):
            return True
    return False


def association_intent(message: str, *, assumed_part: bool = False) -> AssociationIntent | None:
    question = association_wording(message)
    question = _DISAVOWED_LOOKUP.sub('', question)
    included: list[re.Match[str]] = []
    excluded_union = False
    for match in _SHARED_RELATION.finditer(question):
        if _EXCLUDE.search(question[:match.start()]):
            excluded_union = True
        else:
            included.append(match)
    scope_text = _SHARED_RELATION.sub(lambda match: ' ' * len(match[0]), question)
    direct = list(_DIRECT.finditer(scope_text))
    context = list(_CONTEXT.finditer(scope_text))
    all_experiment_records = _requests_whole_experiment_records(question)
    records = all_experiment_records or requests_record_rows(question)
    relation_words = direct or context or included or excluded_union
    experiment_list = (_EXPERIMENT_LIST_FOR_PART.search(question)
                       or (_EXPERIMENT.search(question) and (_ASSOCIATION.search(question) or relation_words)))
    if not (assumed_part or _PART.search(question)) or not (experiment_list or records or relation_words):
        return None

    positive = set()
    excluded = set()
    exclusive: dict[str, int] = {}
    for kind, occurrences in zip(_KINDS, (direct, context), strict=True):
        for match in occurrences:
            prefix = question[:match.start()]
            exclude = _EXCLUDE.search(prefix)
            is_only_compound = bool(_ONLY_COMPOUND.search(match[0]))
            negated_only_compound = is_only_compound and bool(_NEGATED_ONLY_PREFIX.search(prefix))
            if negated_only_compound:
                positive.update(_KINDS)
            elif exclude:
                if DOUBLE_NEGATION_PREFIX.search(prefix[:exclude.start()]):
                    positive.add(kind)
                else:
                    excluded.add(kind)
            elif _POSTPOSED_EXCLUDE_ZH_TAIL.match(question[match.end():]):
                if DOUBLE_NEGATION_PREFIX.search(prefix):
                    positive.add(kind)
                else:
                    excluded.add(kind)
            else:
                only = _ONLY.search(prefix)
                if only and _EXCLUDE.search(prefix, 0, only.start()):
                    continue
                positive.add(kind)
                clause_start = 0
                for sep in _LOCAL_CLAUSE_SEP.finditer(prefix):
                    clause_start = sep.end()
                tail_sep = _LOCAL_CLAUSE_SEP.search(question, match.end())
                local_clause = question[clause_start:tail_sep.start() if tail_sep else len(question)]
                if only or (is_only_compound and not _ADDITIVE_INCLUDE.search(local_clause)):
                    exclusive[kind] = match.start()
    # A later explicit restriction may refine a list that started with both routes.
    narrows_union = (len(exclusive) == 1 and positive == exclusive.keys() and bool(included)
                     and next(iter(exclusive.values())) > included[-1].end())
    if included and not narrows_union:
        positive.update(_KINDS)
    selected = (positive or set(_KINDS)) - excluded
    issue = None
    if (not selected or positive & excluded or (exclusive and selected != exclusive.keys()) or len(exclusive) > 1
            or (excluded_union and len(selected) != 1)):
        issue = 'association_scope'
    elif all_experiment_records or (records and _RECORD_IN_EXPERIMENT_SET.search(question)):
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


def confirmed_association_intent(original: str, reply: str) -> AssociationIntent | None:
    """Validate a supported replacement for a pending experiment-wide measurement request."""
    wording = association_wording(reply)
    if _UNCONFIRMED_CHOICE.search(wording):
        return None
    choice = association_intent(reply, assumed_part=True)
    if choice is None and _EXPERIMENT_LIST_CHOICE.match(wording):
        choice = AssociationIntent('part_experiments', _KINDS, frozenset(), False)
    if choice is None or choice.tool is None or choice.clarification is not None:
        return None
    prior = association_intent(original, assumed_part=True)
    if prior is None:
        return choice
    if choice.explicit_scope or not prior.explicit_scope:
        return choice
    if prior.clarification not in (None, 'association_context_measurements'):
        return None
    return replace(choice, kinds=prior.kinds, explicit_scope=True)


def quoted_relationship_kinds(plan: QueryPlan, message: str) -> tuple[str, ...] | None:
    """Return a model restriction with a literal quote in the query, independent of display."""
    action = plan.action
    if not (isinstance(action, ObjectAction) and action.target.type == 'part'
            and action.tool in ('part_experiments', 'measurements')):
        return None
    question = association_wording(message)
    if any(item.role == 'filter' and SCOPE_PATH.fullmatch(item.path)
           and _SCOPE_TERMS.search(item.quote) and item.quote in question for item in plan.requirements):
        return tuple(action.relationshipKinds)
    return None


def association_errors(plan: QueryPlan, intent: AssociationIntent | None, quoted: tuple[str, ...] | None, *, reviewed: bool = False,
                       prior: ObjectAction | None = None, before_repair: tuple[str, ...] | None = None) -> list[str]:
    action = plan.action
    if isinstance(action, DialogueAction):
        return []
    part_action = isinstance(action, ObjectAction) and action.target.type == 'part'
    errors = []
    if intent:
        if intent.clarification == 'association_scope':
            return ['The original relationship restrictions conflict. Ask which relationship scope to use.']
        if intent.clarification == 'association_context_measurements':
            return ['Ask whether to list only-context experiments, read one specified experiment, or read context-associated records.']
        if (intent.tool and action.tool != intent.tool) or not part_action:
            return [f'The question requires {intent.tool or "a part association query"}. Keep the original part and output columns.']
        if intent.tool == 'part_experiments' and set(plan.presentation.columns) & {'recordId', 'measurementName', 'value', 'unit'}:
            errors.append('The original request is an experiment list. Keep only the requested list columns.')
        if intent.target_ids and (len(intent.target_ids) != 1 or action.target.id not in intent.target_ids):
            errors.append('Use the explicit part ID from the association request, not a part mentioned outside that request.')
        if intent.explicit_scope:
            selected = set(action.relationshipKinds)
            if len(selected) == len(action.relationshipKinds) and selected != set(intent.kinds):
                errors.append('Keep action.relationshipKinds=' + ', '.join(intent.kinds) + ' as stated in the question.')
            return errors
    if part_action and action.tool in ('part_experiments', 'measurements'):
        selected = set(action.relationshipKinds)
        if len(selected) != len(action.relationshipKinds):
            return errors
        if before_repair and selected != set(before_repair):
            errors.append('The quoted relationship restriction changed during repair. Keep the confirmed scope or ask one question.')
        if quoted and not reviewed:
            errors.append('Independently verify the quoted relationship scope against the question and retain it if confirmed.')
        elif len(selected) == 1 and not quoted and not (prior and selected == set(prior.relationshipKinds)):
            errors.append('Quote the requested relationship restriction as a filter. Use both kinds only for an unrestricted query.')
    return errors
