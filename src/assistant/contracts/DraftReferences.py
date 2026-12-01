"""Experiment draft source gaps and evidence for deliberate object links."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from assistant.contracts.Upload import PositiveID


ReferenceKind = Literal['method', 'part', 'context']
ReferenceIdentity = tuple[str, int, str]


class MissingReference(BaseModel):
    kind: ReferenceKind
    alias: str | None
    locations: list[str]


class LinkedReference(BaseModel):
    kind: ReferenceKind
    alias: str | None
    objectId: PositiveID
    objectName: str
    requestId: str
    reportUrl: str

    @property
    def identity(self) -> ReferenceIdentity:
        return self.kind, self.objectId, self.objectName


class DraftLinkRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: Annotated[int, Field(strict=True, ge=1)]
    kind: ReferenceKind
    alias: str | None = None
    objectDraftId: UUID

    @model_validator(mode='after')
    def check_alias(self):
        if self.kind == 'method':
            if self.alias is not None:
                raise ValueError('The method field has no source alias.')
        elif not self.alias:
            raise ValueError('Select the exact source alias that needs a link.')
        return self
