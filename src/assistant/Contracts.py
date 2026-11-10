"""Public response models for the assistant."""

from typing import Literal

from pydantic import BaseModel, Field, JsonValue, model_validator


class Capabilities(BaseModel):
    source: Literal["GPCS"] = "GPCS"
    scopeKey: str | None = None
    scopeLabel: str = "访问范围待核实"
    accessMode: Literal["shared", "authenticated"] | None = None
    readOnly: Literal[True] = True
    recordTypes: list[Literal["part", "experiment", "measurement"]] = Field(
        default_factory=list
    )
    available: bool = False
    reasonCode: Literal["scope_unresolved", "gpcs_unavailable"] | None = "scope_unresolved"

class ObjectRef(BaseModel):
    model_config = {'extra': 'forbid'}
    type: Literal['part', 'experiment']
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
    pageObject: ObjectRef | None = None
    selection: Selection | None = None

class Source(BaseModel):
    sourceId: str
    entityType: Literal['part','experiment']
    entityId: str
    label: str

class Candidate(BaseModel):
    candidateId: str
    type: Literal['part','experiment','sample']
    id: str
    name: str
    experimentId: str | None = None
    recordId: str | None = None
    sampleId: str | None = None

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

class PartExperimentsAnswer(BaseModel):
    partId: str = Field(pattern=r'^[1-9][0-9]*$', max_length=20)
    experiments: list[ExperimentAssociation]

class Answer(BaseModel):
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
    presentation: Literal['text', 'measurements'] = 'text'

    @model_validator(mode='after')
    def verify_association_sources(self):
        if self.partExperiments is None:
            return self
        sources = {(source.entityType, source.entityId, source.sourceId) for source in self.sources}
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
