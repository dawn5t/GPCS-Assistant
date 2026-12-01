"""Typed GenBank Part input, provenance, and draft HTTP values."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints

from assistant.contracts.Draft import DraftStatus, DraftVersion
from assistant.contracts.Upload import MetadataRequirement, PositiveID, UploadIssue, UploadStatus


NAME_RULES_VERSION = '原核非CDS元件俗名命名规范 V1.0'
MAX_PART_NAME_CHARS = 200
MAX_PART_NOTE_CHARS = 2_000
FILE_SUFFIXES = frozenset({'.gb', '.gbk'})
PART_FUNCTIONALITIES = {'promoter': 'Promoter', 'RBS': 'RBS', 'CDS': 'CDS', 'terminator': 'Terminator'}
SHA256 = Annotated[str, Field(strict=True, pattern=r'^[0-9a-f]{64}$')]
ArchiveID = Annotated[str, Field(strict=True, pattern=r'^[0-9a-f]{32}$')]


class PartFields(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')
    name: str
    functionality: str
    note: str


class PartEdit(PartFields):
    version: DraftVersion


class PartNameApproval(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_PART_NAME_CHARS)]
    functionality: Literal['promoter', 'RBS', 'CDS', 'terminator']
    sha256: SHA256
    reference: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class PartSource(BaseModel):
    model_config = ConfigDict(strict=True)
    fileName: str
    size: int = Field(ge=0)
    sha256: SHA256
    matchedLabel: str | None


class PartMetadataEntry(BaseModel):
    ID: PositiveID
    value: bool | int | str | None


class PartInput(BaseModel):
    fileType: Literal['Genbank'] = 'Genbank'
    metadata: list[PartMetadataEntry]


class FrozenPart(BaseModel):
    suffixes: list[str]
    spec: list[MetadataRequirement]
    formal: PartInput
    naming_rules: str | None = None
    naming_approval: str | None = None


class PartSourceLink(BaseModel):
    model_config = ConfigDict(strict=True)
    uploadID: ArchiveID | None
    format: str
    sha256: SHA256


class PartOriginal(BaseModel):
    model_config = ConfigDict(strict=True)
    uploadID: ArchiveID
    filename: str
    format: str
    size: int = Field(ge=0)
    sha256: SHA256


class PartDetail(BaseModel):
    model_config = ConfigDict(strict=True)
    ID: PositiveID
    name: str
    functionality: str
    note: str
    sourceFiles: list[PartSourceLink]
    references: list[JsonValue]


class PartReadback(BaseModel):
    detail: PartDetail
    originals: list[PartOriginal]
    download_sha256: SHA256 | None = None
    download_size: int | None = None
    download_equal: bool | None = None


class PartReceiptResult(BaseModel):
    requestId: str
    status: UploadStatus
    objectId: PositiveID | None
    reportUrl: str


class PartDraftResult(BaseModel):
    draftId: str
    version: DraftVersion
    status: DraftStatus
    targetLabel: str
    fields: PartFields
    source: PartSource
    issues: list[UploadIssue]
    receipt: PartReceiptResult | None
    previousReceipts: list[PartReceiptResult]
