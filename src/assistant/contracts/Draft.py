"""Experiment draft HTTP values and revision history."""

from datetime import date as Date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from assistant.contracts.DraftReferences import LinkedReference, MissingReference
from assistant.contracts.Upload import PositiveID, SampleStatisticsAdvisory, UploadIssue, UploadResult


DraftVersion = Annotated[int, Field(strict=True, ge=1)]
DraftStatus = Literal['needs_review', 'ready', 'confirmed']
ChangeSource = Literal['manual', 'model']
DraftAuthor = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100, strict=True)]


class DraftFields(BaseModel):
    author: str
    date: Date
    methodId: PositiveID
    methodName: str


class DraftChange(BaseModel):
    field: Literal['author', 'date', 'methodId']
    before: str | int
    after: str | int
    source: ChangeSource


class DraftVersionRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: DraftVersion


class DraftPatch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    author: DraftAuthor | None = None
    date: Date | None = None
    methodId: PositiveID | None = None

    @field_validator('date', mode='before')
    @classmethod
    def absolute_date(cls, value):
        if value is None:
            return value
        if not isinstance(value, str):
            raise ValueError('Use an absolute date in YYYY-MM-DD format.')
        try:
            parsed = Date.fromisoformat(value)
        except ValueError:
            raise ValueError('Use an absolute date in YYYY-MM-DD format.') from None
        if parsed.isoformat() != value:
            raise ValueError('Use an absolute date in YYYY-MM-DD format.')
        return parsed


class DraftEdit(DraftPatch, DraftVersionRequest):
    pass


class DraftAdvice(DraftPatch):
    action: Literal['edit', 'clarify']
    clarification: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)] | None = None


class DraftSuggest(DraftVersionRequest):
    instruction: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, strict=True)]


class DraftResult(BaseModel):
    draftId: str
    version: DraftVersion
    status: DraftStatus
    targetLabel: str
    experimentName: str
    sourceName: str
    fields: DraftFields
    issues: list[UploadIssue]
    changes: list[DraftChange]
    requestId: str | None
    receipt: UploadResult | None
    previousReceipts: list[UploadResult] = Field(default_factory=list)
    missingReferences: list[MissingReference] = Field(default_factory=list)
    linkedReferences: list[LinkedReference] = Field(default_factory=list)
    sampleStatisticsAdvisories: list[SampleStatisticsAdvisory] = Field(default_factory=list)
    clarification: str | None
