"""Strict projections returned by the GPCS association and access APIs."""
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator

class Projection(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')

class AssociationCounts(Projection):
    directExperiments: int = Field(ge=0)
    contextExperiments: int = Field(ge=0)
    allExperiments: int = Field(ge=0)

class Representative(Projection):
    recordId: str | None
    recordIndex: int = Field(ge=0)
    contextId: int | None = Field(ge=1)

class AssociationItem(Projection):
    experimentId: int = Field(ge=1)
    name: str
    relation: Literal['direct','context']
    methodId: int | None = Field(ge=0)
    methodName: str | None
    methodState: Literal['registered','unregistered','missing','unknown']
    methodSourceState: Literal['absent','null','empty','zero','id','unknown']
    evidence: Representative
    missing: list[Literal['method','context','part']]

    @model_validator(mode='after')
    def method_consistency(self):
        if self.methodSourceState == 'id':
            if self.methodId is None or self.methodId < 1 or self.methodState not in ('registered','missing'):
                raise ValueError('Positive method reference required.')
            if self.methodState == 'registered' and self.methodName is None:
                raise ValueError('Registered method requires its name.')
            if self.methodState == 'missing' and ('method' not in self.missing or self.methodName is not None):
                raise ValueError('Missing method requires explicit missing status.')
        elif self.methodSourceState == 'zero':
            if self.methodId != 0 or self.methodState != 'unknown' or self.methodName is not None:
                raise ValueError('Legacy zero must retain its source state.')
        elif self.methodId is not None or self.methodName is not None or self.methodState != ('unregistered' if self.methodSourceState in ('null','empty') else 'unknown'):
            raise ValueError('Method source state and registration disagree.')
        return self

class AssociationPage(Projection):
    partId: int = Field(ge=1)
    generation: str = Field(min_length=1)
    items: list[AssociationItem]
    total: int = Field(ge=0)
    counts: AssociationCounts
    hasMore: bool
    nextCursor: str | None = Field(max_length=8192)
    partial: bool

class ExperimentSummary(Projection):
    ID: int = Field(ge=1)
    name: str
    recordCount: int = Field(ge=0)

class ExperimentSummaries(Projection):
    generation: str = Field(min_length=1)
    items: list[ExperimentSummary]
