"""Complete the missing experiment on a previously validated record lookup."""
import re
from dataclasses import dataclass, replace
from time import perf_counter
from typing import Literal

from pydantic import Field, model_validator

from assistant.application.conversation.Conversation import PendingClarification
from assistant.application.query.QueryPlan import ObjectAction, PlannedQuery, PlanUnverified, QueryPlan, QueryValue, Requirement, Target
from assistant.application.agent.ConditionFields import condition_mentions
from assistant.application.agent.QueryIntent import (
    ID_WIDTH, QUOTED_NAME, excluded_object_mentions, explicit_context_scope, has_named_target, numbered_mentions,
    record_reference_matches, single_record_reference, standalone_target, without_format_examples,
)
from assistant.application.agent.RecordProjection import (
    RECORD_FIELD_OWNER, keeps_record_presentation, only_record_projection, record_operand, record_reading_request,
)
from assistant.application.agent.Validation import validate_plan
from assistant.contracts.Failure import Failure


class ExperimentReply(QueryValue):
    decision: Literal['supply', 'correct', 'new', 'unclear']
    experimentId: str | None = Field(default=None, pattern=r'^[1-9][0-9]{0,19}$')
    experimentName: str | None = Field(default=None, min_length=1, max_length=200)
    quote: str | None = None
    recordId: str | None = None
    recordQuote: str | None = None

    @model_validator(mode='before')
    @classmethod
    def ignore_unconfirmed_experiment(cls, value):
        if isinstance(value, dict) and value.get('decision') in ('new', 'unclear'):
            # A guessed identity echoed with an abstention cannot become an executable target.
            return {key: item for key, item in value.items() if key not in ('experimentId', 'experimentName', 'quote')}
        return value

    @model_validator(mode='after')
    def check_evidence(self):
        quoted_parent = (self.experimentId is None) != (self.experimentName is None) and bool(self.quote)
        if self.decision == 'supply':
            if not quoted_parent:
                raise ValueError('Supply one experiment ID or name and quote its evidence.')
            if bool(self.recordId) != bool(self.recordQuote):
                raise ValueError('A record correction needs the new record and its quote.')
        elif self.decision == 'correct':
            quoted_record = bool(self.recordId and self.recordQuote)
            if not quoted_record and not (quoted_parent and not self.recordQuote):
                raise ValueError('Quote the new record ID or one experiment identity.')
        return self


_INSTRUCTION = """You asked which experiment owns the saved record. Interpret only the user's latest message.
Use supply for an affirmative experiment ID or exact name, including a standalone number or name.
A standalone title can be an exact name even if you do not recognize it. The server verifies it against the catalog.
Keep punctuation inside the title. Omit punctuation added only to end the reply.
Copy the evidence verbatim in quote. Preserve the saved record by omitting recordId and recordQuote.
If the user explicitly corrects the record, supply its complete new ID and a separate verbatim recordQuote.
Use correct for a record correction. If this message also identifies the experiment include its ID or name and quote.
Use unclear for uncertain, excluded, conflicting or absent experiment identities. A sample ID is not an experiment.
Use new only for an independent question. Return the compact decision, not a query plan."""

_UNCERTAIN = re.compile(
    r"不(?:确定|知道|清楚)|可能|也许|要么|或者|"
    r"\b(?:maybe|perhaps|either|unsure|uncertain|not sure|(?:don['’]t|do not) know|or)\b", re.I)
_EXCLUDED = re.compile(
    r"不是|不对|排除|(?:先)?(?:别|不要|不用|暂缓|暂停)查|"
    r"\b(?:not|never|exclude\w*|(?:don|doesn|didn|isn|aren|won)['’]t)\b",
    re.I,
)
_CLAUSE_END = re.compile(r'[,，;；。!?！？\n]|\.(?=\s|$)')
_CONFIRM_ID = re.compile(
    r"\s*(?:补(?:上|充)\s*(?=(?:所属|父)?实验\s*(?:号|编号|ID)\s*[:：])|"
    r"(?:我)?(?:确认|确定)(?:是|为)|(?:I\s+)?(?:confirmed|verified)\s+(?:that\s+)?it(?:['’]s|\s+is)"
    r"|I\s+(?:checked|confirmed|verified)(?:\s+(?:my|the)\s+(?:notes|notebook|records))?\s*:\s*)\s*",
    re.I,
)
_CONFIRM_CONCLUSION = re.compile(r'\s+is\s+(?:the\s+)?(?:right|correct)\s+(?:one|experiment)\s*$', re.I)
_PARENT_SELECTION = re.compile(r'^\s*(?:use|select|choose)\s+', re.I)
_POLITE_VERB = r'(?:use|select|choose|check|read)'
_POLITE_QUESTION = re.compile(rf'^\s*(?:could|can|would)\s+you\s+(?:please\s+)?{_POLITE_VERB}\s+', re.I)
_POLITE_SELECTION = re.compile(
    rf'^\s*(?:(?:could|can|would)\s+you\s+(?:please\s+)?|please\s+){_POLITE_VERB}\s+', re.I,
)
_POLITE_ASK_TAIL = re.compile(r'^please$', re.I)
_POLITE_ASIDE = re.compile(r'^(?:please|thanks|thank\s+you)$', re.I)
_TRAILING_PLEASE = re.compile(r'\s+please$', re.I)
_COLUMN_REQUIREMENT_PATH = re.compile(r'presentation\.columns(?:\[[0-9]+\])?')
_AFFIRMATION = re.compile(r"\s*(?:(?:它|这个|那个|编号|名称|名字|(?:父|所属)?实验)?(?:就是|是|叫|叫做|名为)|"
                          r"(?:it(?:'s| is)|that(?:'s| is)|(?:the )?(?:name|ID) is|(?:the )?experiment (?:named|called)))", re.I)
_EXPERIMENT_NAME = re.compile(
    r'(?:完整\s*)?(?:父|所属)?实验(?:(?:的)?(?:完整\s*)?(?:名称|标题|名))?(?:是|为|叫)?|'
    r'(?:(?:实验(?:的)?)?完整\s*(?:名称|标题)|(?:实验(?:的)?)?全称)\s*(?:是|为|[:：])|'
    r'(?:(?:its|the|this|that|an?)\s+)?(?:parent\s+)?experiment(?:\s+(?:(?:is\s+)?(?:named|called)|name\s+is))?|'
    r'(?:the\s+)?(?:(?:full|complete|exact)\s+)?(?:parent\s+)?experiment\s+(?:title|name)\s+is|'
    r'(?:(?:I\s+)?(?:found|located)\s+)?(?:the\s+)?(?:full|complete|exact)\s+(?:experiment\s+)?(?:title|name)\s*[:：]',
    re.I)
_RECORD_ORIGIN = re.compile(
    r'^(?:it|(?:this|that|the)\s+(?:measurement\s+)?record)\s+'
    r'(?:belongs?\s+to|(?:comes?|came|is)\s+from|(?:was|is)\s+(?:recorded|measured)\s+in)\s+', re.I,
)
_OTHER_SLOT = re.compile(r'样本|元件|温度|浓度|\b(?:sample|part|temperature|concentration)\b', re.I)
_RECORD_LABEL = re.compile(r'记录|\brecord\b', re.I)
_CORRECTION_ASIDE = re.compile(
    r'(?:刚才(?:的)?)?(?:我)?(?:记录(?:号|编号)?)?(?:我)?(?:说|写)错了'
    r'|(?:我)?(?:要)?(?:更正|纠正)(?:一下)?(?:孔位|行号|记录(?:号|编号)?)?|按(?:更正|纠正)后(?:的)?查'
    r'|(?:I\s+)?(?:copied|wrote|entered)\s+the\s+wrong\s+(?:(?:record|row)\s+(?:ID|number)|well)', re.I)
_VERIFICATION_ASIDE = re.compile(
    r"(?:I(?:\s+(?:have|just|already))?\s+(?:checked|confirmed|verified)(?:\s+(?:my|the)\s+(?:notes|records))?"
    r"|(?:我)?(?:刚(?:刚|才)?|已经)?(?:查|核对|确认|翻)(?:过|了)?(?:笔记|记录)?了?"
    r"|(?:我)?(?:还)?不知道(?:它的)?(?:名字|名称))", re.I)
_CONTINUE_LOOKUP = re.compile(
    r'(?:请\s*)?(?:继续|接着)\s*(?:查(?:看|询)?|读(?:取)?)\s*'
    r'(?:上一(?:行|条(?:记录)?)|刚才(?:的)?那(?:一)?(?:行|条(?:记录)?)|即可|就行|就好)|'
    r'(?:请\s*)?按(?:照)?\s*(?:上面|上文|先前|上一轮|刚才)(?:的)?\s*(?:测量)?记录(?:号|编号)?'
    r'\s*(?:继续|接着)\s*(?:查(?:看|询)?|读(?:取)?|核(?:实|对))|'
    r'(?:please\s+)?(?:continue\s+(?:with|reading)|keep\s+reading)\s+'
    r'(?:the\s+)?(?:same|last|previous)\s+(?:record|row)', re.I)
_CHANGE_TOPIC = re.compile(r'^\s*(?:算了|换(?:个|一个)问题|换个话题|先不查(?:这|那)|(?:请)?改查|'
                           r'(?:never mind|forget that|new question|different question)\b)', re.I)
_QUESTION = re.compile(r'(?:^|[,，。;；!?！？]\s*|\.\s+)(?:请(?:帮我)?(?:查|找|列)|(?:列出|查询|查一下)|'
                       r'(?:what|which|how|where|who)\b)|\b(?:show|find|list|look up)\s+|'
                       r'(?:是什么|有哪些|怎么做|用在哪些)', re.I)
_ORIGINAL_RECORD_RESTRICTION = re.compile(
    r'仅当|只在|前提|筛选|宿主(?:是|为)|'
    r'\b(?:only\s+if|provided\s+that|subject\s+to|criterion|filter(?:s|ed)?|host\s+(?:is|must|label))\b', re.I,
)
_DECLARED_SLOT = re.compile(r'(?<![A-Za-z0-9_.])(?:action|presentation)(?:\.[A-Za-z_]\w*|\[\d+\])+', re.I)
_PARENT_SLOTS = frozenset(('action.target', 'action.target.id', 'action.target.value'))
_RECORD_EDIT_INTRO = re.compile(
    r'\s*(?:(?:I\s+)?(?:transposed|mistyped|misread|mixed\s+up)\s+(?:the\s+)?|'
    r'(?:correction|typo)\s+(?:to|in)\s+(?:the\s+)?)(?:row|record)\s+(?:number|ID)\s*:\s*', re.I,
)
_RECORD_CORRECTION_NOTE = re.compile(
    r'(?:(?:I\s+have\s+)?(?:a|one)\s+)?(?:quick\s+)?correction'
    r'(?:\s+to\s+(?:(?:my|the)\s+)?notes?)?\s*:\s*', re.I,
)
_RECORD_ID_ASSERTION = re.compile(
    r'(?:it|that|this|(?:the\s+)?(?:row|record|entry)(?:\s+(?:ID|number))?'
    r'(?:\s+(?:I|we)\s+(?:need|want|meant))?)\s+(?:is|was|should\s+be)\s*|'
    r'(?:这|那|该)(?:一)?(?:条|行)\s*(?:记录)?(?:的)?(?:编号|号)?\s*(?:是|为)\s*', re.I,
)
_RECORD_EDIT = re.compile(
    r'\s*(?:(?:please|now|instead)\s+)*(?:use|read|switch\s+to|change\s+to|i\s+meant|'
    r'replace\s+(?:the\s+)?record\s+with)\s+(?:(?:the\s+)?record\s*(?:ID\s*)?)?|'
    r'\s*(?:but\s+)?(?:the\s+)?(?:measurement\s+)?record\s+(?:number|ID)\s+should\s+be(?P<assignment>\s*)|'
    r'\s*(?:please\s+)?(?:correct|change|update)\s+(?:the\s+)?(?:record|row)\s+(?:number|ID)\s+to\s+|'
    r'\s*(?:该|应当|应该)\s*(?:抄(?:录)?|填(?:写)?)(?:的)?(?:是|为)?\s*|'
    r'\s*(?:(?:但是|不过|但)\s*)?(?:请\s*)?(?:(?:把|将)?(?:测量)?记录(?:号|编号)?\s*'
    r'(?:改为|改成|更正为|纠正为|换成|(?:应(?:该)?|该)(?:使用|用)|是)|'
    r'(?:改用|换成|更正为|纠正为|用|查阅|读取)\s*(?:记录(?:号|编号)?)?)\s*', re.I,
)
_SAME_RECORD_PARENT = re.compile(
    r'\s*(?:在(?:同一(?:个)?|同个|刚才的)实验(?:里|中)?|'
    r'\b(?:in|from|of)\s+(?:(?:the|that|this)\s+)?same\s+experiment\b(?:\s+instead)?)\s*', re.I,
)
_CONFIRMED_RECORD_PARENT = re.compile(
    r'实验(?:号|编号)?(?:没|没有)抄错|(?:it|that|this)\s+(?:was|is)\s+the\s+(?:correct|right)\s+experiment|'
    r'the\s+experiment\s+(?:was|is)\s+(?:correct|right)', re.I,
)
_PREVIOUS_RECORD_PARENT = re.compile(
    r'(?:(?:还是|仍(?:然)?是|沿用|保留|继续(?:使用|用))\s*)?'
    r'(?:刚才|上次|上一轮)(?:查(?:询)?(?:过)?)?(?:的)?\s*实验(?:照旧|不变)?|'
    r'(?:(?:please\s+)?(?:keep|retain|use)\s+)?(?:the\s+)?(?:previous|previously\s+queried)\s+experiment'
    r'(?:\s+(?:stays?\s+the\s+same|is\s+unchanged))?', re.I,
)
_ADDITIONAL_RECORD = re.compile(
    r'(?:(?:and|plus|along\s+with)\s+|(?:及|以及|还有|和)\s*)?'
    r'(?:[A-Za-z0-9]+(?:[_|.-][A-Za-z0-9_-]+)+\b|(?:记录|records?\s+)\s*\S+)', re.I,
)
_RECORD_ADDITIONAL_LOOKUP = re.compile(
    r'登记(?:的)?方法|方法(?:的)?(?:步骤|名称|编号|详情)|实验详情|记录总数|'
    r'(?:关联|相关)(?:的)?(?:元件|遗传背景)(?:的)?(?:名称|编号|详情)|'
    r'\b(?:registered\s+method|method\s+(?:name|ID|steps)|experiment\s+details?|record\s+count)\b', re.I,
)
_CANCEL_RECORD_EDIT = re.compile(
    r'(?:(?:actually|please)\s+)?(?:never\s+mind|cancel\b|(?:do\s+not|don[’\x27]t)\s+(?:use|read)\b)|'
    r'(?:其实|那就)?(?:算了|取消|不要查|别查|不用查)', re.I,
)
_CHANGED_RECORD_SCOPE = re.compile(r'(?:当前|本)页(?:面)?|\b(?:this|current)\s+page\b', re.I)
_RETURN_CORRECTED_RECORD = re.compile(
    r'(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?'
    r'(?:show(?:\s+me)?|give\s+me|return|display)\s+'
    r'(?:(?:that|this|the\s+corrected)\s+(?:row|entry|record)|it)'
    r'(?:\s+with\s+(?:the\s+)?(?:same|original)\s+(?:columns|fields))?', re.I,
)
_PARENT_NOTE = re.compile(
    r'(?:我(?:们)?\s*)?(?:手[上头]\s*)?(?:(?:有|知道|记得)\s*)?'
    r'(?:父|所属)?实验(?:的)?(?:完整\s*)?(?:编号|ID|全称|标题|名称)\s*'
    r'(?:[,，]\s*)?(?:但(?:是)?\s*)?(?:我(?:们)?\s*)?'
    r'(?:(?:还没|尚未|未)\s*(?:抄过来|找到|给出?|提供)|(?:稍后|之后|下一轮)\s*(?:再)?(?:给出?|发给你|提供|补充))|'
    r'(?:我(?:的)?\s*)?(?:手[上头]|(?:笔记|手记)(?:里|上|中)?)\s*(?:只|仅)(?:有|写|记|抄)(?:有|了)?'
    r'\s*(?:记录(?:号|编号)|行号)|'
    r'(?:I|we)\s+(?:(?:still\s+)?need\s+to|will)\s+(?:supply|provide|find|look\s+up)\s+'
    r'(?:the|its)\s+(?:(?:parent|owning)\s+)?experiment\s+(?:ID|name|title)(?:\s+later)?|'
    r'(?:I|we)\s+(?:can|will)\s+(?:supply|provide|specify)\s+(?:the|its)\s+'
    r'(?:(?:parent|owning)\s+)?experiment(?:\s+(?:ID|name|title))?\s+(?:later|next|afterwards)|'
    r'(?:I|we)\s+know\s+which\s+experiment\s+to\s+(?:fill\s+in|specify|provide)'
    r'(?:\s+if\s+(?:the\s+)?record\s+(?:ID|number)\s+alone\s+is\s+(?:not\s+enough|insufficient))?|'
    r'(?:(?:the|its)\s+)?(?:(?:parent|owning)\s+)?experiment(?:[’\x27]s)?\s+(?:name|title)\s+is\s+'
    r'(?:(?:written|listed|recorded)\s+)?on\s+(?:another|a\s+different)\s+page\s+'
    r'(?:of|in)\s+(?:(?:my|our|the)\s+)?(?:notes|notebook|workbook)',
    re.I,
)
_RECORD_TASK_SENTENCE = re.compile(r'[。；;！？!?\n]|\.(?=\s|$)')
_RECORD_TASK_CLAUSE = re.compile(r'[,，]|\band\s+(?=(?:also\s+)?(?:give|list|check|look\s+up|read)\b)', re.I)
_RECORD_LOOKUP_HEAD = re.compile(
    r'(?:(?:请|帮我|请帮我|我想|我要|想|要|能否|我?需要)\s*)?'
    r'(?:查(?:看|询|找)?|找|检查|核对|核实|看|读(?:取|出)?|给我|引用)?\s*'
    r'(?:(?:在)?(?:数据)?库里(?:的)?\s*)?(?:(?:该|这(?:一)?|那(?:一)?)(?:条|行)?\s*)?'
    r'(?:原(?:始)?|测量)?(?:记录(?:号|编号)?|行号|数据行)?\s*[:：#]?\s*|'
    r'(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?'
    r'(?:read|cite|check|find|show(?:\s+me)?|look\s+up|verify|retrieve|what\s+(?:does|did))\s+'
    r'(?:(?:the|this|that)\s+)?(?:(?:original|measurement)\s+)?(?:record|row)'
    r'(?:\s+(?:ID|number))?\s*[:#]?\s*',
    re.I,
)
_RECORD_NOTE_PREFIX = re.compile(
    r'(?:我(?:的)?\s*)?(?:(?:手上|手头|手边|手里)(?:的)?\s*)?'
    r'(?:抄录|笔记|手记|工作表|表上)(?:中|里|上)?\s*(?:只有|只(?:记|写|抄)(?:了|有)?)'
    r'\s*(?:行号|记录(?:号|编号)?)\s*[:：]?\s*|'
    r'(?:the|my|our)\s+(?:notes?|worksheet|log|copy)\s+'
    r'(?:only\s+(?:lists?|gives?|shows?|has|contains))\s+(?:the\s+)?(?:record|row)(?:\s+(?:ID|number))?\s*[:#]?\s*',
    re.I,
)
_RECORD_NOTE_SUFFIX = re.compile(
    r'\s+is\s+all\s+(?:the|my|our)\s+(?:worksheet|notes?|log|copy)\s+'
    r'(?:gives?|shows?|lists?)\s+(?:me|us)(?:\s+so\s+far)?', re.I,
)
_RECORD_NOTE_LABEL = re.compile(r'(?:the\s+)?(?:row|record|entry)(?:\s+(?:ID|number))?\s*', re.I)
_DEFERRED_PARENT_SUFFIX = re.compile(
    r'\s+(?:once|when|after)\s+(?:I|we)\s+(?:identify|find|specify|provide)\s+'
    r'(?:its|the)\s+(?:parent(?:\s+experiment)?|owning\s+experiment)$', re.I,
)
_RECORD_TAIL_LINK = re.compile(r"^(?:[,，]\s*)?(?:的|['’]s\s+|(?:with|including)\s+(?:the\s+|its\s+)?)", re.I)
_ASK_MEASUREMENT_NAME = re.compile(
    r'(?:记(?:载)?|测(?:量)?)(?:了|的)?(?:是)?(?:什么|哪(?:个|项)(?:测量|指标))|(?:measure|record|report)', re.I,
)
_PARENT_CHOICE_LABEL = r'(?:所属|父)?实验(?:\s*(?:编号|号|ID))?|(?:(?:parent|owning)\s+)?experiments?(?:\s+(?:IDs?|numbers?))?'
_PARENT_PAIR_HEADER = re.compile(
    r'(?:(?:我(?:的)?)?(?:笔记|手记)(?:上|里|中)\s*)?(?:有\s*)?(?:两|二|[2２])\s*个\s*(?:可能的|候选的?)\s*'
    rf'(?:{_PARENT_CHOICE_LABEL})', re.I,
)
_PARENT_CHOICE_PAIR = re.compile(
    rf'(?:(?:(?:可能的|候选的?)\s*|(?:the\s+)?possible\s+)?(?:{_PARENT_CHOICE_LABEL})'
    rf'\s*(?:可能是|可以是|(?:are|could\s+be)\s+)?|{_PARENT_PAIR_HEADER.pattern}\s*[,，]?\s*分别(?:是|为))'
    r'\s*[:：]?\s*(?P<first>[0-9０-９]{1,20})'
    rf'\s*(?:与|和|或(?:者)?|\b(?:and|or)\b)\s*(?:(?:{_PARENT_CHOICE_LABEL})\s*)?'
    r'(?P<second>[0-9０-９]{1,20})(?:\s*的(?:笔记|手记)(?:夹|混|放)(?:在)?一起|\s+have\s+mixed\s+notes)?',
    re.I,
)
_PAIR_RECORD_ORIGIN = re.compile(
    r'(?:两边|两者|二者|这两个(?:实验)?|它们)(?:都)?(?:像是|可能是|有可能是)\s*(?P<zh>记录.+?)\s*的(?:出处|来源)|'
    r'(?:either|(?:each\s+of\s+)?(?:the\s+)?two)\s+(?:might|could|may)\s+(?:own|contain)\s+(?P<en>record\s+.+)',
    re.I,
)
_PARENT_CHOICE_FIRST = re.compile(
    r'(?:能(?:否|不能)?|可(?:否|以))?(?:请)?(?:先)?让我(?:先)?(?:确认|选择)(?:哪(?:一)?个)?(?:所属|父)?实验|'
    r'(?:请\s*)?等(?:待)?我(?:先)?(?:确认|核定|选择)哪(?:一)?个(?:(?:所属|父)?实验)?(?:再|才)查(?:看|询)?|'
    r'(?:please\s+)?(?:first\s+)?let\s+me\s+(?:first\s+)?(?:confirm|choose)\s+'
    r'(?:(?:which|the)\s+)?(?:(?:parent|owning)\s+)?experiment(?:\s+first)?', re.I,
)
_PARENT_CHOICE_ASSERTION = re.compile(
    r'(?:我)?(?:确认|确定)?(?:选择?|取|用|是|为)\s*|'
    r"(?:(?:I\s+(?:will\s+)?|I['’]ll\s+)?(?:choose|pick|select|use))\s+", re.I,
)
_PARENT_CHOICE_ORDER = re.compile(
    r'(?P<select>(?:我)?(?:选(?:择)?|取|用)\s*)?'
    r'(?:(?P<first>前面?那(?:一)?个|第\s*[一1１]\s*[个项])|后面?那(?:一)?个|第\s*[二2２]\s*[个项])'
    r'\s*(?:实验)?(?:编号|号|ID)?(?P<assignment>\s*(?:是|为))?', re.I,
)
_PARENT_CHOICE_SELECTED = re.compile(r'(?:我)?(?:选(?:择)?|取|用)\s*(?:这|那)(?:一)?[个项]')
_PARENT_CHOICE_RESTATEMENT = re.compile(r'(?:也就是|即(?:为)?)\s*')
_PARENT_CHOICE_NOTE = re.compile(
    r'(?:我)?(?:刚(?:刚|才)?|已经)?(?:核对|核查|对|查|确认)(?:过|了)?'
    r'(?:纸上|笔记上|手记上)(?:的)?(?:实验)?(?:编号|号)|'
    r'(?:我)?(?:刚(?:刚|才)?|已经)?核定(?:好)?了|'
    r'(?:I\s+(?:just\s+)?)(?:checked|verified)\s+(?:the|my)\s+(?:(?:paper|written)\s+)?notes',
    re.I,
)


def _record_clauses(wording: str, masked: str) -> list[tuple[str, str]]:
    clauses = []
    start = 0
    for boundary in _CLAUSE_END.finditer(masked):
        clauses.append((wording[start:boundary.start()].strip(), boundary[0]))
        start = boundary.end()
    clauses.append((wording[start:].strip(), ''))
    return clauses


@dataclass(frozen=True)
class RecordReplacement:
    record_id: str
    keeps_experiment: bool


def verified_record_replacement(question: str, identity: str, experiment_id: str | None,
                                evidence: tuple[str, ...]) -> RecordReplacement | None:
    """Verify the replacement record and, when explicit, its retained experiment."""
    question = without_format_examples(question)
    masked = QUOTED_NAME.sub(lambda match: ' ' * len(match[0]), question)
    if (not evidence or re.search(r'或者?|可能|也许|\b(?:or|maybe|perhaps)\b', masked, re.I)
            or _CANCEL_RECORD_EDIT.search(masked) or _has_other_record_requirements(question)):
        return None
    clauses = _record_clauses(question, masked)
    scope = explicit_context_scope(question)
    if scope == 'page' or _CHANGED_RECORD_SCOPE.search(masked):
        return None
    parent_notes = {index for index, (clause, _) in enumerate(clauses)
                    if (_PREVIOUS_RECORD_PARENT.fullmatch(clause) or _CONFIRMED_RECORD_PARENT.fullmatch(clause)
                        or _SAME_RECORD_PARENT.fullmatch(clause))}
    if parent_notes or scope == 'previous' or _SAME_RECORD_PARENT.search(masked):
        if (_UNCERTAIN.search(masked) or _EXCLUDED.search(masked) or has_named_target(question)
                or any(ref.type != 'experiment' or ref.id != experiment_id for ref, _ in numbered_mentions(question))
                or not single_record_reference(question, identity, experiment_id, evidence)):
            return None
        records = [(index, match) for index, (clause, _) in enumerate(clauses)
                   if (match := record_operand(clause, identity))]
        if len(records) != 1:
            return None
        record_index, record = records[0]
        clause, ending = clauses[record_index]
        lead = _SAME_RECORD_PARENT.sub(' ', clause[:record.start()].rstrip('「『“"《‘'), count=1).lstrip()
        intro = _RECORD_EDIT_INTRO.match(lead) or _RECORD_CORRECTION_NOTE.match(lead)
        if intro:
            lead = lead[intro.end():]
        tail = clause[record.end():].lstrip(' \t」』”"》’')
        if (ending in ('?', '？')
                or not (_RECORD_EDIT.fullmatch(lead) or _RECORD_LOOKUP_HEAD.fullmatch(lead)
                        or _RECORD_ID_ASSERTION.fullmatch(lead))
                or not (_SAME_RECORD_PARENT.fullmatch(tail) or only_record_projection(tail))):
            return None
        for index, (other, end) in enumerate(clauses):
            if index == record_index:
                continue
            if index in parent_notes:
                if end in ('?', '？'):
                    return None
            elif not (keeps_record_presentation(other) or _CORRECTION_ASIDE.fullmatch(other)
                      or _RETURN_CORRECTED_RECORD.fullmatch(other) or only_record_projection(other)):
                return None
        return RecordReplacement(identity, True)

    # Without an explicit parent assertion, keep the same record-edit
    # syntax but let the caller resolve the experiment scope independently.
    edits = []
    for index, (clause, _) in enumerate(clauses):
        intro = _RECORD_EDIT_INTRO.match(clause)
        if edit := _RECORD_EDIT.match(clause, intro.end() if intro else 0):
            edits.append((index, edit, intro is not None))
    if len(edits) != 1:
        return None
    index, edit, introduced = edits[0]
    clause, ending = clauses[index]
    if ending in ('?', '？'):
        return None
    if (introduced or edit['assignment'] is not None) and (
        any(previous for previous, _ in clauses[:index])
        or any(not (keeps_record_presentation(following) or only_record_projection(following))
               for following, _ in clauses[index + 1:])
    ):
        return None
    quoted = QUOTED_NAME.match(clause, edit.end())
    if quoted:
        matches = quoted[0][1:-1] == identity
        tail = clause[quoted.end():]
    else:
        matches = clause.startswith(identity, edit.end())
        tail = clause[edit.end() + len(identity):]
    if (not matches or tail.strip() or any(_ADDITIONAL_RECORD.match(other) for other, _ in clauses[index + 1:])
            or not record_reference_matches(question, identity, experiment_id, evidence)):
        return None
    return RecordReplacement(identity, False)


def _has_other_record_requirements(question: str) -> bool:
    original = QUOTED_NAME.sub(' ', without_format_examples(question))
    return bool(_ORIGINAL_RECORD_RESTRICTION.search(original) or _RECORD_ADDITIONAL_LOOKUP.search(original)
                or condition_mentions(question, []))


def _covered_record_lookup(clause: str, record_id: str, columns: list[str], *, current_evidence: bool = False) -> bool:
    operand = record_operand(clause, record_id)
    if operand is None:
        return False
    lead = clause[:operand.start()].rstrip(' \t「『“"《‘\'`')
    tail = clause[operand.end():].lstrip(' \t」』”"》’\'`')
    if not _RECORD_LOOKUP_HEAD.fullmatch(lead):
        owner = RECORD_FIELD_OWNER.search(lead)
        if not owner:
            return False
        head = lead[:owner.start()]
        if (not only_record_projection(head, columns=columns)
                and not (current_evidence and record_reading_request(head, columns=columns))):
            return False
    if _ASK_MEASUREMENT_NAME.fullmatch(tail):
        return only_record_projection('measurement name', columns=columns)
    return only_record_projection(_RECORD_TAIL_LINK.sub('', tail).strip(), columns=columns)


def _record_identity_note(clause: str, record_id: str) -> bool:
    operand = record_operand(clause, record_id)
    if operand is None:
        return False
    prefix = clause[:operand.start()].rstrip(' \t「『“"')
    suffix = clause[operand.end():].lstrip('」』”"')
    return bool((not suffix and _RECORD_NOTE_PREFIX.fullmatch(prefix))
                or (_RECORD_NOTE_LABEL.fullmatch(prefix) and _RECORD_NOTE_SUFFIX.fullmatch(suffix)))


def _complete_record_task(plan: QueryPlan, question: str, experiment_id: str | None, *,
                          current_evidence: bool = False) -> bool:
    """Check the original lookup and each attached requirement before retaining it."""
    wording = without_format_examples(question)
    plain = QUOTED_NAME.sub(lambda match: ' ' * len(match[0]), wording)
    evidence = tuple(item.quote for item in plan.requirements
                     if item.path == 'action.recordId' and item.role in ('target', 'filter'))
    record_id = plan.action.recordId
    columns = plan.presentation.columns
    if (_has_other_record_requirements(wording) or _CANCEL_RECORD_EDIT.search(plain)
            or not single_record_reference(wording, record_id, experiment_id, evidence)):
        return False
    def role(start: int, end: int) -> Literal['lookup', 'context'] | None:
        clause = wording[start:end].strip()
        masked = plain[start:end].strip()
        has_record = record_reference_matches(clause, record_id, experiment_id, evidence)
        if has_record and _covered_record_lookup(clause, record_id, columns, current_evidence=current_evidence):
            return 'lookup'
        if current_evidence:
            if has_record and _record_identity_note(clause, record_id):
                return 'context'
            if not has_record and record_reading_request(_DEFERRED_PARENT_SUFFIX.sub('', clause), columns=columns):
                return 'lookup'
        if not masked or _PARENT_NOTE.fullmatch(masked) or only_record_projection(clause, columns=columns):
            return 'context'
        return None

    lookup = False
    start = 0
    for sentence_end in [match.start() for match in _RECORD_TASK_SENTENCE.finditer(plain)] + [len(plain)]:
        sentence_role = role(start, sentence_end)
        if sentence_role is None:
            clauses = [(match.start(), match.end()) for match in _RECORD_TASK_CLAUSE.finditer(plain, start, sentence_end)]
            for end, next_start in clauses + [(sentence_end, sentence_end)]:
                clause_role = role(start, end)
                if clause_role is None:
                    return False
                lookup = lookup or clause_role == 'lookup'
                start = next_start
        else:
            lookup = lookup or sentence_role == 'lookup'
        start = sentence_end + 1
    return lookup


def awaits_record_parent(plan: QueryPlan, question: str) -> bool:
    """Verify that the record request can wait for only its experiment identity."""
    action = plan.action
    if not (plan.continuation == 'new' and isinstance(action, ObjectAction)
            and action.tool == 'record_measurements' and action.recordId
            and action.target.type == 'experiment' and action.target.reference == 'demonstrative'
            and len(plan.unresolvedRequirements) == 1):
        return False
    marker = plan.unresolvedRequirements[0].strip()
    if len(marker.splitlines()) != 1:
        return False
    # The record and its requested output come from the user's question.
    # The model's explanation can flag another missing parameter, but does not establish this one.
    declared = {path.casefold() for path in _DECLARED_SLOT.findall(marker)}
    current_requirements = [
        requirement for requirement in plan.requirements
        if requirement.source == 'current' and requirement.start is not None
        and question[requirement.start:requirement.start + len(requirement.quote)] == requirement.quote
    ]
    current_evidence = (
        any(requirement.path == 'action.recordId' and requirement.role in ('target', 'filter')
            and record_reference_matches(requirement.quote, action.recordId, None, (requirement.quote,))
            for requirement in current_requirements)
        and any(_COLUMN_REQUIREMENT_PATH.fullmatch(requirement.path)
                and requirement.role == 'presentation'
                and only_record_projection(requirement.quote, columns=plan.presentation.columns, require_field=True)
                for requirement in current_requirements)
    )
    return (declared <= _PARENT_SLOTS and not numbered_mentions(question) and not has_named_target(question)
            and explicit_context_scope(question) is None
            and _complete_record_task(plan, question, None, current_evidence=current_evidence))


def _record_parent_choices(question: str) -> tuple[tuple[str, ...], str] | None:
    """Extract a declared pair in the user's order and retain the original lookup."""
    wording = without_format_examples(question)
    masked = QUOTED_NAME.sub(lambda match: ' ' * len(match[0]), wording)
    choices: tuple[str, ...] | None = None
    remaining = []
    origins = []
    confirm_first = False
    clauses = iter(_record_clauses(wording, masked))
    for clause, ending in clauses:
        header = _PARENT_PAIR_HEADER.fullmatch(clause)
        if header:
            if ending in ('?', '？'):
                return (), ''
            enumeration, ending = next(clauses, ('', ''))
            clause = clause + '，' + enumeration
        pair = _PARENT_CHOICE_PAIR.fullmatch(clause)
        if pair:
            if choices is not None or ending in ('?', '？'):
                return (), ''
            choices = tuple(number.translate(ID_WIDTH).lstrip('0') for number in pair.groups())
        elif header:
            return (), ''
        elif _PARENT_CHOICE_FIRST.fullmatch(clause):
            confirm_first = True
        elif origin := _PAIR_RECORD_ORIGIN.fullmatch(clause):
            origins.append(origin['zh'] or origin['en'])
        elif clause:
            remaining.append(clause)
    if choices is None:
        return None
    if len(set(choices)) != 2 or '' in choices:
        return choices, ''
    if origins and (len(origins) != 1 or not confirm_first
                    or not any(only_record_projection(clause) for clause in remaining)):
        return choices, ''
    return choices, '\n'.join(origins + remaining)


def _confirm_parent_choice(plan: QueryPlan, choices: tuple[str, ...], original: str, message: str) -> bool:
    target = plan.action.target
    if target.id not in choices or not original:
        return False
    quotes = [item.quote for item in plan.requirements if item.role == 'target' and item.source in (None, 'current')
              and item.path.removeprefix('action.') in ('target', 'target.id')]
    if standalone_target(message, target):
        quotes = [message.strip()]
    return (any(_confirmed_target(ExperimentReply(decision='supply', experimentId=target.id, quote=quote),
                                  message, choices=choices) == target for quote in quotes if quote)
            and _complete_record_task(plan, original, target.id))


@dataclass(frozen=True)
class RecordParentConfirmation:
    accepted: bool
    original_lookup: str


def confirmed_record_parent(
        plan: QueryPlan, pending: PendingClarification, message: str) -> RecordParentConfirmation | None:
    """An affirmative identity resolves the pending parent without changing its record."""
    action = plan.action
    if not (pending.missing == 'target' and pending.target == 'experiment'
            and isinstance(action, ObjectAction) and action.tool == 'record_measurements' and action.recordId
            and action.target.type == 'experiment' and action.target.mode in ('id', 'name')):
        return None
    wording = without_format_examples(message).strip()
    if action.target.mode == 'name':
        if pending.plan is not None:
            return None
        name = action.target.value
        if not name or len(name) > 200:
            return RecordParentConfirmation(False, pending.question)
        reply = ExperimentReply(decision='supply', experimentName=name, quote=name)
        accepted = _confirmed_target(reply, message) == action.target and _complete_record_task(plan, pending.question, None)
        return RecordParentConfirmation(accepted, pending.question)
    if pending.plan is None and (plan.continuation == 'clarification' or standalone_target(wording, action.target)
                                 or not numbered_mentions(message)):
        pair = _record_parent_choices(pending.question)
        if pair is not None:
            choices, original = pair
            return RecordParentConfirmation(_confirm_parent_choice(plan, choices, original, message), original)
    affirmation = _CONFIRM_ID.match(wording)
    if affirmation is None:
        identity = action.target.id or ''
        if standalone_target(wording, action.target) or not message.strip() or not re.fullmatch(r'[1-9][0-9]{0,19}', identity):
            return None
        reply = ExperimentReply(decision='supply', experimentId=identity, quote=message.strip())
        if _confirmed_target(reply, message) is None:
            return None
    else:
        reply = wording[affirmation.end():]
        boundary = _CLAUSE_END.search(reply)
        target_phrase = reply[:boundary.start()] if boundary else reply
        target_phrase = _PARENT_SELECTION.sub('', _CONFIRM_CONCLUSION.sub('', target_phrase))
        if not standalone_target(target_phrase, action.target):
            return RecordParentConfirmation(False, pending.question)
        if boundary and (boundary[0] in '？?' or not only_record_projection(reply[boundary.end():])):
            return RecordParentConfirmation(False, pending.question)
    if pending.plan is None and _has_other_record_requirements(pending.question):
        return RecordParentConfirmation(False, pending.question)
    # Only the saved question can establish the original record. A new model
    # citation could otherwise turn a quoted column label into a record ID.
    return RecordParentConfirmation(
        single_record_reference(pending.question, action.recordId, action.target.id), pending.question)


def literal_experiment_title(message: str) -> str | None:
    """Recognize a standalone title supplied right after an experiment prompt."""
    wording = without_format_examples(message)
    plain = QUOTED_NAME.sub(' ', wording)
    name = wording.strip().rstrip('。.!！').rstrip()
    if (wording != message or not 0 < len(name) <= 200 or _RECORD_LABEL.search(plain)
            or _CLAUSE_END.search(name) or _UNCERTAIN.search(plain) or _EXCLUDED.search(plain)
            or _OTHER_SLOT.search(plain) or name.translate(ID_WIDTH).isdecimal() or numbered_mentions(message)
            or _CHANGE_TOPIC.match(plain) or _QUESTION.search(plain)):
        return None
    return name


def _confirmed_target(reply: ExperimentReply, message: str, *, choices: tuple[str, ...] = ()) -> Target | None:
    wording = without_format_examples(message).strip()
    quote = reply.quote
    if quote not in wording:
        return None
    literal = reply.experimentId or reply.experimentName
    if reply.experimentId:
        pattern = r'(?<![\w./+|-])0*' + literal + r'(?![\w|/+\-]|\.\d)'
    else:
        if literal.isdecimal() or _OTHER_SLOT.search(literal):
            return None
        pattern = r'(?<![\w./+|-])' + re.escape(literal) + r'(?![\w/+|-])'
    operand = re.compile(pattern, re.ASCII)
    if not operand.search(quote.translate(ID_WIDTH) if reply.experimentId else quote):
        return None
    target = (Target(type='experiment', mode='id', id=literal) if reply.experimentId else
              Target(type='experiment', mode='name', value=literal))
    confirmed = False
    stated_by_order = False
    selected_by_order = False
    boundaries = QUOTED_NAME.sub(lambda m: ' ' * len(m[0]), wording)
    polite_question_open = False
    for clause, ending in _record_clauses(wording, boundaries):
        plain = QUOTED_NAME.sub(' ', clause)
        is_polite_question = bool(_POLITE_QUESTION.match(plain))
        allows_question = (
            is_polite_question
            or (polite_question_open and (bool(_POLITE_ASK_TAIL.fullmatch(plain)) or keeps_record_presentation(clause)))
        )
        if ending in ('?', '？') and not allows_question:
            return None
        polite_question_open = (is_polite_question or polite_question_open) and ending in (',', '，')
        references = [(ref, span) for ref, span in numbered_mentions(clause) if ref.type == 'experiment']
        mentions = {ref.id for ref, _ in references}
        value = operand.search(clause.translate(ID_WIDTH) if reply.experimentId else clause)
        if _UNCERTAIN.search(plain) and (mentions or value or re.search(r'\d|实验|\bexperiment\b', plain, re.I)
                                         or re.fullmatch(r'(?:我|还|我还)?不确定|(?:I(?: am|\x27m) )?(?:unsure|not sure)', plain, re.I)):
            return None
        if _EXCLUDED.search(plain):
            # Only an explicitly different experiment can be rejected without
            # withdrawing the pending selection or cancelling the lookup.
            excluded = {ref.id for ref in excluded_object_mentions(references)}
            if value or not excluded or mentions != excluded:
                return None
            continue
        prefix = clause[:value.start()].strip(' 「『“"《‘\'`') if value else clause
        suffix = clause[value.end():].strip(' 」』”"》’\'`') if value else ''
        suffixes = ('', '那个', '这个', '号') if reply.experimentId else ('', '那个', '这个')
        if choices and (position := _PARENT_CHOICE_ORDER.fullmatch(prefix)):
            if (choices[0 if position['first'] else 1] != reply.experimentId
                    or (mentions and mentions != {reply.experimentId})
                    or (value and (suffix not in suffixes or not (position['select'] or position['assignment'])))
                    or (not value and (not position['select'] or position['assignment']))):
                return None
            stated_by_order |= value is not None
            selected_by_order |= position['select'] is not None
            continue
        if choices and _PARENT_CHOICE_SELECTED.fullmatch(clause):
            if not stated_by_order:
                return None
            selected_by_order = True
            continue
        if choices and selected_by_order and (restatement := _PARENT_CHOICE_RESTATEMENT.match(clause)):
            if not standalone_target(clause[restatement.end():], target):
                return None
            stated_by_order = True
            continue
        if mentions:
            if mentions != {reply.experimentId}:
                return None
            # Check whether this phrase actually supplies the slot. An experiment
            # appearing as the object of a request for something else is insufficient.
            assertion = re.sub(r'^(?:但是|但|不过|but\b)\s*', '', clause, flags=re.I)
            polite = _POLITE_SELECTION.match(assertion)
            if polite:
                assertion = _TRAILING_PLEASE.sub('', assertion[polite.end():]).strip()
            else:
                if ending not in ('?', '？'):
                    assertion = _CONFIRM_CONCLUSION.sub('', assertion)
                prefix = _CONFIRM_ID.match(assertion) or _AFFIRMATION.match(assertion)
                if prefix is None and choices:
                    prefix = _PARENT_CHOICE_ASSERTION.match(assertion)
                if prefix:
                    assertion = assertion[prefix.end():]
                selected_prefix = _PARENT_SELECTION.match(assertion)
                if selected_prefix:
                    assertion = _TRAILING_PLEASE.sub('', assertion[selected_prefix.end():]).strip()
            if standalone_target(assertion, target):
                confirmed = True
            else:
                return None
        elif value:
            standalone = wording.strip(' 。.!！?？「」『』“”"《》') == clause.strip(' 「」『』“”"《》') and not prefix
            raw_prefix = clause[:value.start()].rstrip('「『“"《‘\'`')
            polite_or_select = bool(_POLITE_SELECTION.match(raw_prefix) or _PARENT_SELECTION.match(raw_prefix))
            cleaned_prefix = _PARENT_SELECTION.sub(
                '', _POLITE_SELECTION.sub('', _RECORD_ORIGIN.sub('', raw_prefix, count=1), count=1), count=1,
            ).strip()
            cleaned_suffix = _TRAILING_PLEASE.sub('', ' ' + suffix).strip() if polite_or_select else suffix
            typed_name = not reply.experimentId and (
                _EXPERIMENT_NAME.fullmatch(cleaned_prefix)
                or (polite_or_select and not cleaned_prefix and bool(QUOTED_NAME.search(clause)))
            )
            choice = choices and reply.experimentId and _PARENT_CHOICE_ASSERTION.fullmatch(prefix)
            if (standalone or typed_name or choice or (_AFFIRMATION.fullmatch(prefix) and not _OTHER_SLOT.search(wording)
                                            and not _RECORD_LABEL.search(clause))) and cleaned_suffix in suffixes:
                confirmed = True
            else:
                return None
        elif clause and not (_VERIFICATION_ASIDE.fullmatch(clause) or _CONTINUE_LOOKUP.fullmatch(clause)
                             or keeps_record_presentation(clause) or _POLITE_ASIDE.fullmatch(clause)
                             or (choices and (_PARENT_CHOICE_NOTE.fullmatch(clause) or only_record_projection(clause)))):
            # A second substantive clause must be accounted for as a record
            # correction. Its new value and evidence are validated before execution.
            correction = reply.recordId and (
                _CORRECTION_ASIDE.fullmatch(clause)
                or (reply.recordId in clause and reply.recordQuote
                    and (clause in reply.recordQuote or reply.recordQuote in clause)))
            if not correction:
                return None
    return target if confirmed or (stated_by_order and selected_by_order) else None


def retain_record_correction(pending: PendingClarification, proposal: QueryPlan, question: str) -> PendingClarification:
    saved = pending.plan
    if not (saved and isinstance(saved.action, ObjectAction) and isinstance(proposal.action, ObjectAction)):
        return pending
    if proposal.action.recordId == saved.action.recordId:
        return pending
    evidence = next((item for item in proposal.requirements
                     if item.path == 'action.recordId' and item.source == 'current'), None)
    if evidence is None or evidence.start is None:
        return pending
    plan = saved.model_copy(deep=True)
    plan.action.recordId = proposal.action.recordId
    plan.requirements = [item for item in plan.requirements if item.path != 'action.recordId']
    plan.requirements.append(evidence.model_copy(update={
        'source': 'context', 'start': len(pending.question) + 1 + evidence.start,
    }))
    return replace(pending, question=question, plan=plan)


async def resume_record(model, message: str, pending: PendingClarification) -> PlannedQuery | PendingClarification | None:
    saved = pending.plan
    visible = without_format_examples(message)
    request = QUOTED_NAME.sub(' ', visible)
    if _CHANGE_TOPIC.match(request) or _QUESTION.search(request):
        return None
    payload = {'message':message, 'missingExperiment':{'question':pending.question, 'tool':saved.action.tool,
               'recordId':saved.action.recordId, 'presentation':saved.presentation.model_dump(exclude_defaults=True)}}
    question = pending.question + '\n' + message
    while model.calls < model.config.model_calls:
        remaining = model.deadline - perf_counter() - model.config.gpcs_timeout - model.config.response_reserve_seconds
        if remaining <= 0:
            raise Failure(504, 'query_timeout', 'Record resume planning deadline expired.')
        reply = await model.structured(_INSTRUCTION, payload, ExperimentReply, timeout_seconds=remaining,
                        max_output_tokens=model.config.local_model_plan_tokens if model.config.model_provider=='local' else None)
        if reply is None:
            if model.last_failure not in ('ValidationError','JSONDecodeError'):
                raise Failure(503, 'model_unavailable', 'Model record resume request failed.')
            payload['validationErrors'] = model.validation_errors
            continue
        if reply.decision in ('new', 'unclear'):
            # The last question explicitly asked for this slot. A standalone ID
            # cannot reassign the stored record task to a generic overview.
            bare = message.strip(' 。.!！?？').translate(ID_WIDTH)
            mentions = numbered_mentions(message)
            identity = bare.lstrip('0') if re.fullmatch(r'[0-9]{1,20}', bare) else None
            if len(mentions) == 1 and mentions[0][0].type == 'experiment':
                identity = mentions[0][0].id
            explicit = ExperimentReply(decision='supply', experimentId=identity, quote=message) if identity else None
            if explicit and _confirmed_target(explicit, message):
                reply = explicit
            elif reply.decision == 'new':
                if _UNCERTAIN.search(request) or _EXCLUDED.search(request):
                    return pending
                return None
        if reply.decision == 'correct':
            # The change decision describes the record. The same sentence can
            # independently and explicitly identify the experiment as well.
            if not (reply.experimentId or reply.experimentName):
                parents = [(ref, match) for ref, match in numbered_mentions(message) if ref.type == 'experiment']
                if len(parents) == 1:
                    ref, match = parents[0]
                    reply = reply.model_copy(update={'experimentId':ref.id, 'quote':message[match.start():match.end()]})
            elif (not reply.quote or reply.quote not in visible) and reply.recordId == saved.action.recordId:
                # A repeated record leaves only the experiment to confirm.
                # Use current text even when the model quotes the original question.
                quote = reply.recordQuote
                if not quote or quote not in visible:
                    bare_id = visible.strip(' 。.!！')
                    if bare_id.translate(ID_WIDTH).lstrip('0') != reply.experimentId:
                        bare_id = reply.experimentId
                    quote = reply.experimentName or next(
                        (message[span.start():span.end()] for ref, span in numbered_mentions(visible)
                         if ref.type == 'experiment' and ref.id == reply.experimentId), bare_id)
                reply = reply.model_copy(update={'quote': quote})
            if bool(reply.experimentId) != bool(reply.experimentName) and reply.quote and _confirmed_target(reply, message):
                reply = reply.model_copy(update={'decision':'supply'})
        updated_record = False
        plan = saved.model_copy(deep=True)
        if reply.recordId and reply.recordId != saved.action.recordId:
            clauses = _CLAUSE_END.split(visible)
            record_clause = ''
            for index, clause in enumerate(clauses):
                if reply.recordId not in clause or _EXCLUDED.search(clause) or _UNCERTAIN.search(clause):
                    continue
                record_clause = clause
                if index and _RECORD_LABEL.search(clauses[index-1]) and re.match(
                        r'\s*(?:应(?:当|该)?是|(?:应该)?为|是|(?:it )?should be|(?:it is|use)\b)', clause, re.I):
                    record_clause = clauses[index-1] + '，' + clause
                break
            if (not record_clause or not reply.recordQuote or reply.recordQuote not in visible
                    or reply.recordId not in reply.recordQuote
                    or not _RECORD_LABEL.search(record_clause + ' ' + reply.recordQuote)
                    or _OTHER_SLOT.search(record_clause)
                    or not record_reference_matches(record_clause, reply.recordId, None, (reply.recordId,))):
                if reply.decision == 'unclear':
                    return pending
                payload['validationErrors'] = ['Quote only the positively identified replacement record.']
                continue
            updated_record = True
            plan.action.recordId = reply.recordId
            plan.requirements = [item for item in plan.requirements if item.path != 'action.recordId']
            plan.requirements.append(Requirement(role='target', path='action.recordId', quote=reply.recordQuote,
                                                 source='current', start=message.index(reply.recordQuote)))
        if reply.decision in ('unclear','correct'):
            if updated_record:
                return retain_record_correction(pending, plan, question)
            if reply.decision == 'correct':
                return pending
            explicit = numbered_mentions(message)
            bare = message.strip(' 。.!！').translate(ID_WIDTH)
            if bare.isascii() and bare.isdecimal() or (
                    len(explicit) == 1 and explicit[0][0].type == 'experiment'
                    and not _UNCERTAIN.search(message) and not _EXCLUDED.search(message)):
                payload['validationErrors'] = ['Check the explicit experiment in the current reply.']
                continue
            # An abstention cannot supply a guessed identity. A complete literal
            # reply can still be checked against the visible catalog by exact name.
            name = literal_experiment_title(message)
            if name:
                reply = ExperimentReply(decision='supply', experimentName=name, quote=name)
            else:
                return pending
        target = _confirmed_target(reply, message)
        if target is None:
            return pending
        if not updated_record:
            # An identified experiment cannot authorize dropping a change to the record in another clause.
            record_wording = without_format_examples(message)
            if target.mode == 'name':
                # The verified title can contain text that looks like a record ID.
                record_wording = QUOTED_NAME.sub(
                    lambda item: ' ' * len(item[0]) if item[0][1:-1] == target.value else item[0], record_wording,
                )
            record_clauses = [clause for clause in _CLAUSE_END.split(record_wording) if _RECORD_LABEL.search(clause)]
            if any(re.search(r'改|换|错|纠正|\b(?:change|switch|correct|instead|wrong)\b', clause, re.I)
                   or (re.search(r'[A-Za-z0-9]+[_.|-][A-Za-z0-9_|-]+', clause)
                       and not record_reference_matches(clause, saved.action.recordId, target.id, (saved.action.recordId,)))
                   for clause in record_clauses):
                payload['validationErrors'] = ['Bind the record change in the current reply before reading the experiment.']
                continue
        plan.continuation = 'clarification'
        plan.action.target = target
        plan.requirements = [item if updated_record and item.path == 'action.recordId'
                             else item.model_copy(update={'source':'context'}) for item in plan.requirements
                             if not item.path.startswith('action.target')]
        path = 'action.target.id' if target.mode == 'id' else 'action.target.value'
        plan.requirements.append(Requirement(role='target', path=path, quote=reply.quote, source='current',
                                             start=visible.index(reply.quote)))
        errors = validate_plan(plan, question, repair_fields=set(), supplied_target=True)
        if not errors:
            return PlannedQuery(plan, question)
        payload['validationErrors'] = errors
    raise PlanUnverified()
