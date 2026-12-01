"""Public response models for the assistant."""

from typing import Annotated, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, JsonValue, model_validator

EntityKind = Literal['part', 'experiment', 'method', 'context', 'calibration']


class Capabilities(BaseModel):
    source: Literal["GPCS"] = "GPCS"
    scopeKey: str | None = None
    scopeLabel: str = "访问范围待核实"
    accessMode: Literal["shared", "authenticated"] | None = None
    readOnly: Literal[True] = True
    recordTypes: list[Literal["part", "experiment", "measurement", "method", "context", "calibration"]] = Field(
        default_factory=list
    )
    available: bool = False
    reasonCode: Literal["scope_unresolved", "gpcs_unavailable"] | None = "scope_unresolved"

class ObjectRef(BaseModel):
    model_config = {'extra': 'forbid'}
    type: Literal['part', 'experiment', 'method', 'context', 'calibration']
    id: str = Field(pattern=r'^[1-9][0-9]*$', max_length=20)

class Selection(BaseModel):
    model_config = {'extra': 'forbid'}
    candidateId: str = Field(min_length=1, max_length=100)

class Query(BaseModel):
    model_config = {'extra': 'forbid'}
    requestId: str = Field(min_length=1, max_length=100, pattern=r'^[A-Za-z0-9_-]+$')
    scopeKey: str = Field(min_length=1, max_length=100)
    conversationId: str | None = Field(default=None, max_length=100)
    message: str = Field(min_length=1, max_length=2000)
    locale: Literal['zh', 'en'] | None = None
    pageObject: ObjectRef | None = None
    selection: Selection | None = None
    pageCursor: str | None = Field(default=None, min_length=1, max_length=100)

    @model_validator(mode='after')
    def verify_page_request(self):
        if self.pageCursor is not None and (self.selection is not None or not self.conversationId):
            raise ValueError('Paging requires an active conversation and excludes selection.')
        return self

class Source(BaseModel):
    sourceId: str
    entityType: Literal['part','experiment','method','context','calibration']
    entityId: str
    label: str

class Candidate(BaseModel):
    referenceScope: Literal['page', 'previous'] | None = None
    verification: Literal['method-directory'] | None = None
    candidateId: str
    type: Literal['part','experiment','method','context','calibration','sample']
    id: str
    name: str
    experimentId: str | None = None
    recordId: str | None = None
    sampleId: str | None = None

    @model_validator(mode='after')
    def verify_method_directory(self):
        if self.verification == 'method-directory' and (
                self.type != 'method' or self.referenceScope is not None or not self.id.isascii()
                or not self.id.isdecimal() or self.id.startswith('0') or len(self.id) > 20):
            raise ValueError('Method directory evidence requires a named method candidate with a positive ID.')
        return self

class Fact(BaseModel):
    sourceIds: list[str]
    experimentId: str
    recordId: str
    sampleId: str | None
    contextId: int | str | None
    partIds: list[int | str]
    relationshipKinds: list[Literal['direct-records','context-records']]
    measureName: str | None
    value: JsonValue
    unit: str | None
    recordEnvironment: JsonValue

class ExperimentDetail(BaseModel):
    experimentId: str
    name: str
    globalEnvironment: JsonValue
    sourceIds: list[str]

class RecordCoverage(BaseModel):
    loaded: int
    total: int | None
    hasMore: bool

class RelationshipCoverage(RecordCoverage):
    indexPartial: bool

class Coverage(BaseModel):
    direct: RelationshipCoverage | None
    context: RelationshipCoverage | None
    records: RecordCoverage | None

class Notice(BaseModel):
    code: str
    text: str

class ExperimentAssociation(BaseModel):
    experimentId: str = Field(pattern=r'^[1-9][0-9]*$', max_length=20)
    relationshipKinds: list[Literal['direct-records', 'context-records']] = Field(min_length=1, max_length=2)
    methodId: str | None = None

class PartExperimentsAnswer(BaseModel):
    generation: str | None = None
    partId: str = Field(pattern=r'^[1-9][0-9]*$', max_length=20)
    experiments: list[ExperimentAssociation]
    queryId: str | None = None
    coverage: 'ExperimentSearchCoverage | None' = None

StrengthSelectionOutcome = Literal['display-default', 'first-valid-default', 'no-valid-measurements',
                                   'default-unavailable', 'default-ambiguous']
StrengthValue = int | Annotated[float, Field(allow_inf_nan=False)]


class PartOverviewStrength(BaseModel):
    model_config = ConfigDict(strict=True)
    # The legacy spelling is accepted on input for answers already stored in SQLite.
    selectionOutcome: StrengthSelectionOutcome = Field(validation_alias=AliasChoices('selectionOutcome', 'reason'))
    value: StrengthValue | None = None
    unit: str | None = None

    @model_validator(mode='after')
    def check_selection(self):
        selected = self.selectionOutcome in ('display-default', 'first-valid-default')
        if selected != (self.value is not None):
            raise ValueError('Strength value must agree with the selection outcome.')
        return self

class PartOverview(BaseModel):
    model_config = ConfigDict(strict=True)
    partId: str = Field(pattern=r'^[1-9][0-9]*$', max_length=20)
    functionality: str | None = None
    sequenceLength: int | None = Field(default=None, ge=0)
    noteExcerpt: str | None = None
    strength: PartOverviewStrength | None = None

class ExperimentMatchCondition(BaseModel):
    name: str
    value: StrengthValue | str | None
    unit: str | None = None
    scope: Literal['experiment', 'record', 'effective', 'context']
    recordId: str | None = None


class ExperimentSearchItem(BaseModel):
    experimentId: str
    name: str
    methodId: str | None = None
    contextIds: list[str] = Field(default_factory=list)
    recordIds: list[str] = Field(default_factory=list)
    conditions: list[ExperimentMatchCondition] = Field(default_factory=list)


class ExperimentSearchCoverage(BaseModel):
    complete: bool
    total: int | None = Field(default=None, ge=0)
    verified: int = Field(ge=0)
    seenCount: int | None = Field(default=None, ge=0)
    hasMore: bool
    nextCursor: str | None = None


class ExperimentSearchResult(BaseModel):
    queryId: str | None = None
    methodsRequested: bool = False
    items: list[ExperimentSearchItem]
    coverage: ExperimentSearchCoverage
    methodsCoverage: 'MethodCoverage | None' = None


class MethodCoverage(BaseModel):
    requested: int = Field(ge=0)
    verified: int = Field(ge=0)
    complete: bool


class MethodSearchCoverage(BaseModel):
    page: int
    pageSize: int
    total: int
    hasMore: bool
    generation: str
    queryId: str | None = None
    nextCursor: str | None = None


class VisibleField(BaseModel):
    name: str
    value: JsonValue = None
    state: Literal['present', 'missing', 'null']
    representation: Literal['value', 'text-fragment', 'json-fragment'] = 'value'
    offset: int | None = None
    totalCharacters: int | None = None


class VisibleFields(BaseModel):
    entityType: EntityKind
    entityId: str
    fields: list[VisibleField]
    page: int
    pageCount: int
    queryId: str | None = None
    nextCursor: str | None = None


class ExperimentMethod(BaseModel):
    experimentId: str = Field(pattern=r'^[1-9][0-9]*$', max_length=20)
    methodId: str | None = Field(default=None, pattern=r'^[1-9][0-9]*$', max_length=20)
    methodName: str | None = None
    registrationState: Literal['verified', 'unregistered', 'unavailable']

    @model_validator(mode='after')
    def verify_registration(self):
        if self.registrationState == 'verified' and (self.methodId is None or self.methodName is None):
            raise ValueError('Verified registration requires a method ID and name.')
        if self.registrationState == 'unregistered' and (self.methodId is not None or self.methodName is not None):
            raise ValueError('Unregistered methods cannot contain a method ID or name.')
        if self.registrationState == 'unavailable' and (self.methodId is None or self.methodName is not None):
            raise ValueError('Unavailable registration requires an ID and no unverified name.')
        return self


class ColumnIssue(BaseModel):
    model_config = ConfigDict(extra='forbid')
    entityType: EntityKind
    entityId: str
    recordId: str | None = None
    column: str
    state: Literal['missing', 'null', 'empty', 'unread', 'unavailable', 'unknown']


class AnswerDisplay(BaseModel):
    model_config = ConfigDict(extra='forbid')
    format: Literal['default', 'table', 'brief'] = 'default'
    columns: list[str] = Field(default_factory=list)
    sourcePlacement: Literal['default', 'afterTable'] = 'default'
    unavailableColumns: list[str] = Field(default_factory=list)
    columnIssues: list[ColumnIssue] = Field(default_factory=list)

    @model_validator(mode='after')
    def verify_cells(self):
        if len(self.columns) != len(set(self.columns)):
            raise ValueError('Display columns must be unique.')
        seen = set()
        for issue in self.columnIssues:
            key = (issue.entityType, issue.entityId, issue.recordId, issue.column)
            if issue.column not in self.columns or key in seen:
                raise ValueError('Cell issues require a requested column and a unique cell.')
            seen.add(key)
        return self


class AppliedHost(BaseModel):
    value: str
    match: Literal['exact', 'group'] = 'exact'


class AppliedCondition(BaseModel):
    field: str
    op: Literal['eq', 'contains', 'gt', 'gte', 'lt', 'lte']
    value: StrengthValue | str
    unit: str | None = None
    scope: Literal['record', 'experiment', 'effective']


class AppliedQuery(BaseModel):
    hosts: list[AppliedHost] = Field(default_factory=list)
    conditions: list[AppliedCondition] = Field(default_factory=list)
    combination: Literal['and'] = 'and'
    sameRecord: bool = True
    resultKind: Literal['experiments', 'records'] = 'experiments'
    relationshipKinds: list[Literal['direct-records', 'context-records']] = Field(default_factory=list)


class SourceEvidence(BaseModel):
    model_config = ConfigDict(extra='forbid')
    entityType: EntityKind
    entityId: str = Field(pattern=r'^[1-9][0-9]*$')
    mode: Literal['association-summary','record-facts']
    scopeKey: str
    generation: str = Field(min_length=1)


class Answer(BaseModel):
    sourceEvidence: list[SourceEvidence] | None = None
    answerLanguage: Literal['zh', 'en'] = 'zh'
    responseStyle: Literal['default', 'brief', 'ids_names'] = 'default'
    display: AnswerDisplay | None = None
    appliedQuery: AppliedQuery | None = None
    requestId: str
    conversationId: str
    scopeKey: str
    status: Literal['answer','clarification','empty','partial','unsupported','sources_only']
    summary: str | None
    candidates: list[Candidate]
    sources: list[Source]
    facts: list[Fact]
    experimentDetails: list[ExperimentDetail]
    coverage: Coverage
    notices: list[Notice]
    partExperiments: PartExperimentsAnswer | None = None
    partOverview: PartOverview | None = None
    experimentSearch: ExperimentSearchResult | None = None
    visibleFields: VisibleFields | None = None
    methodSearch: MethodSearchCoverage | None = None
    experimentMethod: ExperimentMethod | None = None
    presentation: Literal['text', 'measurements'] = 'text'

    @model_validator(mode='after')
    def verify_part_sources(self):
        if self.sourceEvidence is not None:
            identities = {(source.entityType, source.entityId) for source in self.sources}
            seen_evidence = set()
            for evidence in self.sourceEvidence:
                identity = (evidence.entityType, evidence.entityId)
                if identity not in identities or identity in seen_evidence or evidence.scopeKey != self.scopeKey:
                    raise ValueError('Source evidence must uniquely identify an authorized response source.')
                if evidence.mode == 'association-summary' and evidence.entityType != 'experiment':
                    raise ValueError('Association summaries describe experiment sources only.')
                seen_evidence.add(identity)
        if self.experimentMethod is not None:
            registration = self.experimentMethod
            sources = {(source.entityType, source.entityId, source.sourceId): source for source in self.sources}
            if ('experiment', registration.experimentId, 'experiment:' + registration.experimentId) not in sources:
                raise ValueError('Method registration requires a verified experiment source.')
            if registration.registrationState == 'verified':
                source = sources.get(('method', registration.methodId, 'method:' + registration.methodId))
                if source is None or source.label != registration.methodName:
                    raise ValueError('Verified method requires its matching source and original name.')
        if self.experimentSearch is not None:
            identities = {(s.entityType, s.entityId) for s in self.sources}
            seen = set()
            for item in self.experimentSearch.items:
                if item.experimentId in seen or ('experiment', item.experimentId) not in identities:
                    raise ValueError('Experiment search requires unique verified experiment sources.')
                if any(('context', identity) not in identities for identity in item.contextIds):
                    raise ValueError('Matched contexts require verified sources.')
                seen.add(item.experimentId)
            if self.experimentSearch.coverage.verified != len(seen):
                raise ValueError('Verified experiment count must match listed experiments.')
        if self.partExperiments is None and self.partOverview is None:
            return self
        sources = {(source.entityType, source.entityId, source.sourceId) for source in self.sources}
        if self.partOverview is not None:
            part_id = self.partOverview.partId
            if ('part', part_id, 'part:' + part_id) not in sources:
                raise ValueError('Part overview requires its verified source.')
            if self.partExperiments is not None:
                raise ValueError('Overview and experiment list are separate answer formats.')
            return self
        part_id = self.partExperiments.partId
        if ('part', part_id, 'part:' + part_id) not in sources:
            raise ValueError('Part association requires its verified source.')
        seen: set[str] = set()
        for association in self.partExperiments.experiments:
            identity = association.experimentId
            if identity in seen or ('experiment', identity, 'experiment:' + identity) not in sources:
                raise ValueError('Experiment association requires one verified source per identity.')
            if len(set(association.relationshipKinds)) != len(association.relationshipKinds):
                raise ValueError('Relationship kinds must be unique.')
            seen.add(identity)
        return self


class HistoryTurn(BaseModel):
    sequence: int = Field(ge=1)
    message: str
    pageObject: ObjectRef | None
    answer: Answer


class ConversationSummary(BaseModel):
    conversationId: str
    title: str
    updatedAt: str
    turnCount: int
    resumable: bool


class ConversationList(BaseModel):
    scopeKey: str
    items: list[ConversationSummary]
    total: int
    hasMore: bool


class ConversationDetail(BaseModel):
    conversationId: str
    scopeKey: str
    title: str
    resumable: bool
    turns: list[HistoryTurn]
    hasMore: bool
    nextBefore: int | None


class DeletedConversation(BaseModel):
    conversationId: str
    deleted: Literal[True] = True
