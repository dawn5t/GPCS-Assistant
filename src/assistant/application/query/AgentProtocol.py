"""
Typed action protocol shared by v2 planning, task merging, guarding, and session state.

Contains only pure Pydantic value models and closed enums with zero I/O or qa dependencies.
"""

from typing import Annotated, Literal

from pydantic import Field, StrictFloat, StrictInt, StrictStr, model_validator

from assistant.application.query.QueryPlan import (
    Condition,
    Host,
    MAX_SEARCH_CONDITIONS,
    MissingSlot,
    QueryValue,
)
from assistant.domain.Entities import EntityKind, TargetKind

# Protocol-level collection limits shared across AgentProtocol and TaskMerger.
MAX_DISPLAY_COLUMNS = 20
MAX_HOSTS = 20

# Terminal and incremental targets forbid source='candidate'; selecting a pending
# candidate must go through SelectCandidateAction so live upstream checks always run.
TargetSource = Literal['user_text', 'page', 'session']
ReferenceBasis = Literal['explicit_page', 'explicit_previous', 'demonstrative']
ConditionOp = Literal['eq', 'contains', 'gt', 'gte', 'lt', 'lte']
ConditionScope = Literal['record', 'experiment', 'effective']
RelationshipKind = Literal['direct-records', 'context-records']
ScalarValue = StrictStr | StrictFloat | StrictInt

ClarificationReasonCode = Literal[
    'target',
    'record_experiment',
    'missing_record',
    'missing_record_in_new_experiment',
    'association_grain',
    'association_scope',
    'association_context_measurements',
    'condition_required',
    'condition_unit',
    'conditions_limit',
    'condition_field_ambiguous',
    'condition_options',
    'missing_condition_value',
    'missing_condition_to_remove',
    'page_or_previous',
    'invalid_search_name_symbols',
]
UnsupportedReasonCode = Literal[
    'readonly',
    'condition_combination',
    'method_body_exact',
]
DirectReplyKind = Literal['greeting', 'thanks', 'help', 'query_paused']


class GroundedTarget(QueryValue):
    mode: Literal['id', 'name', 'reference']
    type: TargetKind
    source: TargetSource
    id: str | None = None
    value: str | None = None
    match: Literal['exact', 'contains'] = 'exact'
    referenceBasis: ReferenceBasis | None = None

    @model_validator(mode='after')
    def validate_grounding(self):
        if self.mode == 'id':
            if self.type == 'sample':
                raise ValueError('Sample targets use reference mode, never numeric id mode.')
            if self.id is None or self.value is not None or self.referenceBasis is not None:
                raise ValueError('mode=id requires only id, without value or referenceBasis.')
            if not self.id.isascii() or not self.id.isdecimal() or int(self.id) < 1 or len(self.id) > 20:
                raise ValueError('A positive numeric object ID (1-20 digits) is required.')
            if self.source == 'page':
                raise ValueError('Never copy pageObject.id into mode=id; use mode=reference with source=page.')
            return self
        if self.mode == 'name':
            if self.type == 'sample':
                raise ValueError('Sample targets use reference mode, never name mode.')
            if self.value is None or self.id is not None or self.referenceBasis is not None:
                raise ValueError('mode=name requires only value, without id or referenceBasis.')
            if not self.value.strip() or len(self.value) > 200:
                raise ValueError('A nonempty bounded entity name (<= 200 chars) is required.')
            if self.source == 'page':
                raise ValueError('mode=name must come from user_text or session, never source=page.')
            return self
        if self.referenceBasis is None or self.id is not None or self.value is not None:
            raise ValueError('mode=reference requires only referenceBasis, without id or value.')
        if self.referenceBasis == 'explicit_page' and self.source != 'page':
            raise ValueError('explicit_page reference requires source=page.')
        if self.referenceBasis == 'explicit_previous' and self.source != 'session':
            raise ValueError('explicit_previous reference requires source=session.')
        return self


class DisplaySpec(QueryValue):
    format: Literal['default', 'table', 'brief'] = 'default'
    columns: list[str] = Field(default_factory=list, max_length=MAX_DISPLAY_COLUMNS)
    includeSources: bool = True
    sourcePlacement: Literal['default', 'afterTable'] = 'default'

    @model_validator(mode='after')
    def validate_columns(self):
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in self.columns:
            col = item.strip()
            if not col:
                raise ValueError('Requested column names must be nonempty.')
            key = col.casefold()
            if key in seen:
                raise ValueError('Requested columns must be unique.')
            seen.add(key)
            cleaned.append(col)
        self.columns = cleaned
        return self


class DisplayPatch(QueryValue):
    format: Literal['default', 'table', 'brief'] | None = None
    setColumns: list[str] | None = Field(default=None, max_length=MAX_DISPLAY_COLUMNS)
    addColumns: list[str] = Field(default_factory=list, max_length=10)
    removeColumns: list[str] = Field(default_factory=list, max_length=10)
    includeSources: bool | None = None
    sourcePlacement: Literal['default', 'afterTable'] | None = None


class HostReplacement(QueryValue):
    old: str = Field(min_length=1, max_length=128)
    new: Host


class ConditionPatch(QueryValue):
    field: str = Field(min_length=1, max_length=60)
    op: ConditionOp | None = None
    value: ScalarValue | None = None
    unit: str | None = Field(default=None, max_length=32)
    scope: ConditionScope | None = None


class ConditionSelector(QueryValue):
    field: str = Field(min_length=1, max_length=60)
    op: ConditionOp | None = None


class PartExperimentsCall(QueryValue):
    kind: Literal['part_experiments'] = 'part_experiments'
    target: GroundedTarget
    relationshipKinds: list[RelationshipKind] = Field(default_factory=lambda: ['direct-records', 'context-records'])
    resultRange: Literal['batch', 'all'] = 'all'
    display: DisplaySpec = Field(default_factory=DisplaySpec)
    confirmationNote: str | None = Field(default=None, max_length=200)


class MeasurementsCall(QueryValue):
    kind: Literal['measurements'] = 'measurements'
    target: GroundedTarget
    relationshipKinds: list[RelationshipKind] = Field(default_factory=lambda: ['direct-records', 'context-records'])
    chooseRelated: Literal['sample', 'experiment'] | None = None
    display: DisplaySpec = Field(default_factory=DisplaySpec)
    confirmationNote: str | None = Field(default=None, max_length=200)


class RecordMeasurementsCall(QueryValue):
    kind: Literal['record_measurements'] = 'record_measurements'
    target: GroundedTarget
    recordId: str | None = Field(default=None, max_length=128)
    display: DisplaySpec = Field(default_factory=DisplaySpec)
    confirmationNote: str | None = Field(default=None, max_length=200)


class ExperimentMethodCall(QueryValue):
    kind: Literal['experiment_method'] = 'experiment_method'
    target: GroundedTarget
    content: Literal['registration', 'steps'] = 'registration'
    display: DisplaySpec = Field(default_factory=DisplaySpec)
    confirmationNote: str | None = Field(default=None, max_length=200)


class ObjectDetailsCall(QueryValue):
    kind: Literal['object_details'] = 'object_details'
    target: GroundedTarget
    fields: list[str] = Field(default_factory=list, max_length=20)
    segment: int = Field(default=1, ge=1)
    recordId: str | None = Field(default=None, max_length=128)
    chooseRelated: Literal['sample', 'experiment'] | None = None
    display: DisplaySpec = Field(default_factory=DisplaySpec)
    confirmationNote: str | None = Field(default=None, max_length=200)


class ExperimentSearchCall(QueryValue):
    kind: Literal['experiment_search'] = 'experiment_search'
    hosts: list[Host] = Field(default_factory=list, max_length=MAX_HOSTS)
    conditions: list[Condition] = Field(default_factory=list, max_length=MAX_SEARCH_CONDITIONS)
    combination: Literal['and', 'or'] = 'and'
    sameRecord: bool = True
    resultKind: Literal['experiments', 'records'] = 'experiments'
    resultRange: Literal['batch', 'all'] = 'all'
    includeMethods: bool = False
    display: DisplaySpec = Field(default_factory=DisplaySpec)
    confirmationNote: str | None = Field(default=None, max_length=200)


class MethodSearchCall(QueryValue):
    kind: Literal['method_search'] = 'method_search'
    term: str = Field(min_length=1, max_length=200)
    searchIn: Literal['title', 'body'] = 'title'
    match: Literal['exact', 'contains'] = 'contains'
    resultRange: Literal['batch', 'all'] = 'all'
    page: int = Field(default=1, ge=1)
    display: DisplaySpec = Field(default_factory=DisplaySpec)
    confirmationNote: str | None = Field(default=None, max_length=200)


class CatalogSearchCall(QueryValue):
    kind: Literal['catalog_search'] = 'catalog_search'
    entityKind: EntityKind
    field: str = Field(min_length=1, max_length=40)
    operator: Literal['=', '#', '>', '<', '>=', '<=']
    value: str = Field(min_length=1, max_length=200)
    page: int = Field(default=1, ge=1)
    display: DisplaySpec = Field(default_factory=DisplaySpec)
    confirmationNote: str | None = Field(default=None, max_length=200)


TerminalCall = Annotated[
    PartExperimentsCall
    | MeasurementsCall
    | RecordMeasurementsCall
    | ExperimentMethodCall
    | ObjectDetailsCall
    | ExperimentSearchCall
    | MethodSearchCall
    | CatalogSearchCall,
    Field(discriminator='kind'),
]


class FillPendingSlotAction(QueryValue):
    kind: Literal['fill_pending_slot'] = 'fill_pending_slot'
    target: GroundedTarget | None = None
    recordId: str | None = Field(default=None, max_length=128)
    hosts: list[Host] | None = Field(default=None, max_length=MAX_HOSTS)
    conditionField: str | None = Field(default=None, max_length=60)
    conditionOp: ConditionOp | None = None
    conditionValue: ScalarValue | None = None
    conditionUnit: str | None = Field(default=None, max_length=32)
    conditionScope: ConditionScope | None = None
    removeConditions: list[ConditionSelector] = Field(default_factory=list, max_length=MAX_SEARCH_CONDITIONS)
    relationshipKinds: list[RelationshipKind] | None = None
    resultTool: Literal['part_experiments', 'measurements'] | None = None
    resultRange: Literal['batch', 'all'] | None = None
    displayPatch: DisplayPatch | None = None
    confirmationNote: str | None = Field(default=None, max_length=200)


class ReviseActiveQueryAction(QueryValue):
    kind: Literal['revise_active_query'] = 'revise_active_query'
    basis: Literal['active', 'last_executed'] = 'active'
    target: GroundedTarget | None = None
    recordId: str | None = Field(default=None, max_length=128)
    setHosts: list[Host] | None = Field(default=None, max_length=MAX_HOSTS)
    addHosts: list[Host] = Field(default_factory=list, max_length=MAX_HOSTS)
    removeHosts: list[str] = Field(default_factory=list, max_length=MAX_HOSTS)
    replaceHost: HostReplacement | None = None
    upsertConditions: list[ConditionPatch] = Field(default_factory=list, max_length=MAX_SEARCH_CONDITIONS)
    removeConditions: list[ConditionSelector] = Field(default_factory=list, max_length=MAX_SEARCH_CONDITIONS)
    relationshipKinds: list[RelationshipKind] | None = None
    resultTool: Literal['part_experiments', 'measurements'] | None = None
    resultRange: Literal['batch', 'all'] | None = None
    includeMethods: bool | None = None
    content: Literal['registration', 'steps'] | None = None
    fields: list[str] | None = None
    segment: int | None = Field(default=None, ge=1)
    term: str | None = Field(default=None, min_length=1, max_length=200)
    match: Literal['exact', 'contains'] | None = None
    searchIn: Literal['title', 'body'] | None = None
    page: int | None = Field(default=None, ge=1)
    displayPatch: DisplayPatch | None = None
    confirmationNote: str | None = Field(default=None, max_length=200)


class SelectCandidateAction(QueryValue):
    kind: Literal['select_candidate'] = 'select_candidate'
    candidateId: str = Field(min_length=1, max_length=64)
    content: Literal['registration', 'steps'] | None = None
    relationshipKinds: list[RelationshipKind] | None = None
    resultRange: Literal['batch', 'all'] | None = None
    displayPatch: DisplayPatch | None = None
    confirmationNote: str | None = Field(default=None, max_length=200)


class AskClarificationAction(QueryValue):
    kind: Literal['ask_clarification'] = 'ask_clarification'
    missingSlot: MissingSlot
    missingTarget: TargetKind | None = None
    reasonCode: ClarificationReasonCode
    conditionField: str | None = Field(default=None, max_length=60)
    conditionOptions: list[str] = Field(default_factory=list, max_length=2)
    draftCall: TerminalCall | None = None


class ReportUnsupportedAction(QueryValue):
    kind: Literal['report_unsupported'] = 'report_unsupported'
    reasonCode: UnsupportedReasonCode


class DirectReplyAction(QueryValue):
    kind: Literal['direct_reply'] = 'direct_reply'
    replyKind: DirectReplyKind


AgentAction = Annotated[
    PartExperimentsCall
    | MeasurementsCall
    | RecordMeasurementsCall
    | ExperimentMethodCall
    | ObjectDetailsCall
    | ExperimentSearchCall
    | MethodSearchCall
    | CatalogSearchCall
    | FillPendingSlotAction
    | ReviseActiveQueryAction
    | SelectCandidateAction
    | AskClarificationAction
    | ReportUnsupportedAction
    | DirectReplyAction,
    Field(discriminator='kind'),
]


class AgentEnvelope(QueryValue):
    action: AgentAction
