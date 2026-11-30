"""Declared upload profile, readback, and report values."""

from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


PositiveID = Annotated[int, Field(strict=True, gt=0)]
UploadStatus = Literal[
    'processing', 'blocked', 'reservation_conflict', 'rejected', 'uncertain',
    'awaiting_readback', 'mismatch', 'verified', 'existing',
]


class TargetObject(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: PositiveID
    name: str = Field(min_length=1)


class UploadProfile(BaseModel):
    model_config = ConfigDict(extra='forbid')
    key: str = Field(pattern=r'^[A-Za-z0-9_-]{1,80}$')
    targetLabel: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=200)
    date: date
    author: str = Field(min_length=1, max_length=100)
    templateFile: str = Field(default='experiment-registration.csv', pattern=r'^[A-Za-z0-9_.-]+\.csv$')
    method: TargetObject
    contexts: dict[str, TargetObject] = Field(min_length=1)
    parts: dict[str, TargetObject] = Field(default_factory=dict)
    partColumns: list[str] = Field(default_factory=list)
    measures: dict[str, str] = Field(min_length=1)
    recordConditions: dict[str, str | None] = Field(default_factory=dict)
    globalConditions: dict[str, str | None] = Field(default_factory=dict)

    @property
    def columns(self) -> list[str]:
        return ['ID', 'Sample', 'Context', *self.partColumns, *self.measures,
                *self.recordConditions, *self.globalConditions, 'SourceQC']

    @model_validator(mode='after')
    def check_columns(self):
        if len(set(self.columns)) != len(self.columns) or any(not name.strip() for name in self.columns):
            raise ValueError('Upload profile has empty or repeated column names.')
        if len(self.columns) > 64:
            raise ValueError('Upload profile supports at most 64 columns.')
        return self


class UploadIssue(BaseModel):
    location: str
    code: str
    detail: str


class ExcludedRecord(BaseModel):
    location: str
    recordId: str
    reason: str


class Distribution(BaseModel):
    model_config = ConfigDict(strict=True)
    values: list[int | float | str]
    densities: list[int]


class Quantity(BaseModel):
    model_config = ConfigDict(strict=True)
    name: str
    value: int | float | str | None
    unit: str
    distribution: Distribution | None = None


class Measurement(BaseModel):
    model_config = ConfigDict(strict=True)
    ID: str
    sampleID: str
    contextID: PositiveID | None
    partIDs: list[PositiveID]
    name: str
    value: int | float | str
    unit: str
    measure: Quantity
    environment: list[Quantity]


class ExperimentData(BaseModel):
    model_config = ConfigDict(strict=True)
    name: str
    date: str
    author: str
    methodID: PositiveID | None
    globalEnvironment: list[Quantity]
    records: list[Measurement]
    references: list[dict]


class UploadResult(BaseModel):
    requestId: str
    status: UploadStatus
    experimentId: PositiveID | None
    reportUrl: str
