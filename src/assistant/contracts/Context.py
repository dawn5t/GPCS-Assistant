"""Context GenBank inputs, source identity and the public verification evidence."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from assistant.contracts.Draft import DraftStatus, DraftVersion
from assistant.contracts.Upload import MetadataRequirement, PositiveID, UploadIssue, UploadStatus


GENBANK_SUFFIXES = frozenset({'.gb', '.gbk'})


class ContextFields(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')
    name: str
    host: str
    contextType: str


class ContextEdit(ContextFields):
    version: DraftVersion


class ContextSource(BaseModel):
    model_config = ConfigDict(strict=True)
    fileName: str
    size: int = Field(ge=0)
    sha256: Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]


class ContextMetadataEntry(BaseModel):
    ID: PositiveID
    value: str


class ContextInput(BaseModel):
    fileType: Literal['Genbank'] = 'Genbank'
    metadata: list[ContextMetadataEntry]


class FrozenContext(BaseModel):
    suffixes: list[str]
    default_suffix: str
    spec: list[MetadataRequirement]
    formal: ContextInput


class ContextUnit(BaseModel):
    model_config = ConfigDict(strict=True)
    name: str
    type: str
    subunits: list['ContextUnit']
    references: list[JsonValue]


class ContextDetail(BaseModel):
    model_config = ConfigDict(strict=True)
    ID: PositiveID
    name: str
    host: str
    type: str
    unit: ContextUnit | None
    references: list[JsonValue]


class ContextUnitSummary(BaseModel):
    name: str
    type: str
    subunit_count: int
    reference_count: int


class ContextReadback(BaseModel):
    identity: PositiveID
    name: str
    host: str
    context_type: str
    unit: ContextUnitSummary | None
    references: list[JsonValue]


class ContextReceiptResult(BaseModel):
    requestId: str
    status: UploadStatus
    objectId: PositiveID | None
    reportUrl: str


class ContextDraftResult(BaseModel):
    draftId: str
    version: DraftVersion
    status: DraftStatus
    targetLabel: str
    fields: ContextFields
    source: ContextSource
    issues: list[UploadIssue]
    receipt: ContextReceiptResult | None
    previousReceipts: list[ContextReceiptResult]
