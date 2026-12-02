"""Typed research query plans shared by planning, execution and continuation."""
from dataclasses import dataclass, field
import re
from typing import Annotated, Literal, NotRequired, TypedDict
from pydantic import BaseModel, ConfigDict, Field, model_validator, StrictStr, StrictFloat, StrictInt
from assistant.contracts.Failure import Failure

class QueryValue(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)

TargetKind = Literal['part','experiment','method','context','calibration','sample']


class SessionObject(TypedDict):
    type: TargetKind
    id: str
    name: NotRequired[str]
    experimentId: NotRequired[str]
    sampleId: NotRequired[str]

class Target(QueryValue):
    mode: Literal['id', 'name', 'reference']
    type: TargetKind
    id: str | None = None
    value: str | None = None
    reference: Literal['page','previous','demonstrative'] | None = None
    match: Literal['exact','contains'] = 'exact'

    @model_validator(mode='after')
    def validate_identity(self):
        fields={'id':self.id,'name':self.value,'reference':self.reference}
        if fields[self.mode] is None or any(value is not None for mode,value in fields.items() if mode!=self.mode):
            raise ValueError('Exactly the selected target identity must be supplied.')
        if self.mode=='id' and (not self.id.isascii() or not self.id.isdecimal() or int(self.id)<1 or len(self.id)>20):
            raise ValueError('A positive numeric object ID is required; entity names use mode=name with value, not id.')
        if self.mode=='name' and (not self.value.strip() or len(self.value)>200):
            raise ValueError('A nonempty bounded entity name is required.')
        return self

class Host(QueryValue):
    value: str = Field(min_length=1,max_length=128)
    match: Literal['exact','group'] = 'exact'

class Condition(QueryValue):
    field: str = Field(min_length=1,max_length=60)
    op: Literal['eq','contains','gt','gte','lt','lte']
    value: StrictStr | StrictFloat | StrictInt
    unit: str | None = None
    scope: Literal['record','experiment','effective'] = 'record'

class ObjectAction(QueryValue):
    tool: Literal['object_details','measurements','experiment_method','record_measurements','part_experiments']
    target: Target
    fields: list[str] = Field(default_factory=list)
    segment: int = Field(default=1,ge=1)
    recordId: str | None = None
    chooseRelated: Literal['sample','experiment'] | None = None
    content: Literal['registration','steps'] = 'registration'
    relationshipKinds: list[Literal['direct-records','context-records']] = Field(default_factory=lambda:['direct-records','context-records'])
    resultRange: Literal['batch','all'] = 'batch'

MAX_SEARCH_CONDITIONS = 3


class SearchAction(QueryValue):
    tool: Literal['experiment_search']
    hosts: list[Host] = Field(default_factory=list,max_length=20)
    conditions: list[Condition] = Field(default_factory=list, max_length=MAX_SEARCH_CONDITIONS)
    removeConditions: list[str] = Field(default_factory=list, max_length=MAX_SEARCH_CONDITIONS)
    combination: Literal['and','or'] = 'and'
    sameRecord: bool = True
    resultKind: Literal['experiments','records'] = 'experiments'
    resultRange: Literal['batch','all'] = 'batch'
    includeMethods: bool = False

class MethodAction(QueryValue):
    tool: Literal['method_search']
    term: str = Field(min_length=1,max_length=200)
    searchIn: Literal['title','body'] = 'title'
    resultRange: Literal['batch','all'] = 'batch'
    match: Literal['exact','contains'] = 'contains'
    page: int = Field(default=1,ge=1)

class CatalogAction(QueryValue):
    tool: Literal['catalog_search']
    kind: Literal['part','experiment','method','context','calibration']
    field: str
    operator: Literal['=','#','>','<','>=','<=']
    value: str
    page: int = Field(default=1,ge=1)

MissingSlot = Literal['target', 'record', 'result_kind', 'relationship', 'condition', 'unit']


class DialogueAction(QueryValue):
    tool: Literal['clarification','conversation','unsupported']
    reason: str = ''
    missingTarget: TargetKind | None = None
    missingSlot: MissingSlot | None = None

class Presentation(QueryValue):
    language: Literal['zh','en'] | None = None
    format: Literal['default','table','brief'] = 'default'
    columns: list[str] = Field(default_factory=list)
    includeSources: bool = True
    sourcePlacement: Literal['default', 'afterTable'] = 'default'

    @model_validator(mode='after')
    def unique_columns(self):
        if len(self.columns)!=len(set(self.columns)):
            raise ValueError('Requested columns must be unique.')
        return self

class Requirement(QueryValue):
    quote: str
    role: Literal['target','filter','range','presentation']
    path: str
    source: Literal['current', 'context'] | None = None
    start: int | None = Field(default=None, ge=0)

    @model_validator(mode='after')
    def normalize_query_scope(self):
        if self.role == 'range' and re.fullmatch(r'action\.relationshipKinds(?:\[\d+\])?', self.path):
            # The relationship kind limits which data rows are read.
            self.role = 'filter'
        elif self.role == 'presentation' and self.path == 'action.resultKind':
            # The result kind specifies the records or experiments to return.
            self.role = 'range'
        return self

Action = Annotated[ObjectAction | SearchAction | MethodAction | CatalogAction | DialogueAction, Field(discriminator='tool')]


class QueryPlan(QueryValue):
    action: Action
    presentation: Presentation = Field(default_factory=Presentation)
    requirements: list[Requirement] = Field(default_factory=list)
    unresolvedRequirements: list[str] = Field(default_factory=list)
    continuation: Literal['new', 'clarification', 'revision'] = 'new'
    basis: Literal['last', 'failed'] | None = None


class V2Proposal(QueryPlan):
    targetQuote: str | None = Field(default=None, max_length=256)
    scopeQuote: str | None = Field(default=None, max_length=256)
    candidateId: str | None = Field(default=None, max_length=64)

    def query_plan(self) -> QueryPlan:
        return QueryPlan(action=self.action, presentation=self.presentation, requirements=self.requirements,
                         unresolvedRequirements=self.unresolvedRequirements, continuation=self.continuation,
                         basis=self.basis)


@dataclass(frozen=True)
class PlannedQuery:
    plan: QueryPlan
    question: str
    requested_fields: tuple[str, ...] = ()
    bound_target: SessionObject | None = None
    page: SessionObject | None = None
    display_limited: bool = False


@dataclass(frozen=True)
class UnverifiedDraft:
    proposal: QueryPlan
    question: str
    allowed: tuple[str, ...]
    issues: tuple[str, ...]
    evidence_paths: tuple[str, ...] = ()


class PlanUnverified(Failure):
    def __init__(self, draft: UnverifiedDraft | None = None):
        super().__init__(500, 'plan_unverified', '未能核实本次查询的要求，尚未执行。')
        self.draft = draft

@dataclass(frozen=True)
class SearchCondition:
    field: str
    operator: Literal['=', '#', '>=', '<=', '>', '<']
    value: str | float | int
    scope: Literal['experiment', 'record', 'effective'] = 'effective'
    unit: str | None = None
    requested_field: str | None = None


@dataclass(frozen=True)
class ExperimentSearch:
    hosts: list[str] = field(default_factory=list)
    conditions: list[SearchCondition] = field(default_factory=list)
    methods: bool = False
    host_groups: bool = False




DataIntent = Literal['overview','part_experiments','measurements','record_measurements','experiment_conditions','experiment_method','method_search','find']

class NameRef(QueryValue):
    type: Literal['part','experiment','method','context','calibration'] | None = None
    name: str = Field(min_length=1,max_length=200)

CATALOG_FIELDS = {'part': {'ID','name','functionality','sequence'}, 'context': {'ID','name','type','host'},
                  'experiment': {'ID','name','date','author'}, 'method': {'ID','name','date','author'},
                  'calibration': {'ID','name','date','author'}}
