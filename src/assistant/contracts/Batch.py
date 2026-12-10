"""Public file batch input, plan, and receipt contracts."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from assistant.contracts.Draft import DraftVersion
from assistant.contracts.Part import SHA256
from assistant.contracts.Upload import PositiveID, SampleStatisticsAdvisory, UploadIssue, UploadStatus


BatchStatus = Literal['collecting', 'needs_input', 'ready', 'running', 'complete', 'partial']
BatchItemKind = Literal['method', 'part', 'context', 'experiment', 'file']
BatchItemStatus = UploadStatus | Literal['planned', 'reuse', 'unreferenced']


class BatchLimits(BaseModel):
    maxFiles: int
    maxFileBytes: int
    maxTotalBytes: int


class BatchFile(BaseModel):
    fileId: str
    name: str
    size: int
    sha256: SHA256


class BatchPrepare(BaseModel):
    model_config = ConfigDict(extra='forbid')

    version: DraftVersion
    fileIds: Annotated[list[UUID], Field(min_length=1, max_length=128)]
    note: Annotated[str, Field(max_length=8000)] | None = None

    @model_validator(mode='after')
    def unique_files(self):
        if len(set(self.fileIds)) != len(self.fileIds):
            raise ValueError('Choose each file item only once.')
        return self


class BatchItem(BaseModel):
    itemId: str
    kind: BatchItemKind
    name: str
    status: BatchItemStatus
    fileId: str | None = None
    objectId: PositiveID | None = None
    reportUrl: str | None = None
    locations: list[str] = Field(default_factory=list)
    issues: list[UploadIssue] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)


class BatchPreviewReference(BaseModel):
    itemId: str
    name: str
    objectId: PositiveID | None = None


class BatchPreviewRow(BaseModel):
    recordId: str
    sampleId: str
    name: str
    value: int | float | str
    unit: str
    location: str
    context: BatchPreviewReference
    parts: list[BatchPreviewReference]


class BatchPreview(BaseModel):
    name: str
    author: str
    date: str
    measurementCount: int
    rows: list[BatchPreviewRow]
    sourceId: int | None = None
    sourceIdLocation: str | None = None
    sampleStatisticsAdvisories: list[SampleStatisticsAdvisory] = Field(default_factory=list)


class BatchResult(BaseModel):
    batchId: str
    version: DraftVersion
    targetLabel: str
    status: BatchStatus
    canAmend: bool = False
    appliedNote: str = ''
    files: list[BatchFile] = Field(default_factory=list)
    items: list[BatchItem] = Field(default_factory=list)
    issues: list[UploadIssue] = Field(default_factory=list)
    reportUrl: str | None = None
    reviewUrl: str | None = None
    preview: BatchPreview | None = None
