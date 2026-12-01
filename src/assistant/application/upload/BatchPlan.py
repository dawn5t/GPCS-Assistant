"""Frozen values used to resume one confirmed file batch."""

from typing import Annotated, Literal

from pydantic import BaseModel, Field

from assistant.contracts.Batch import BatchItem, BatchPreview
from assistant.contracts.Context import ContextFields, FrozenContext
from assistant.contracts.Method import FrozenMethod, MethodFields
from assistant.contracts.Part import FrozenPart, PartFields
from assistant.contracts.Upload import RegistrationSpec, TargetObject, UploadProfile


class MethodPayload(BaseModel):
    kind: Literal['method'] = 'method'
    fields: MethodFields
    contract: FrozenMethod | None = None


class PartPayload(BaseModel):
    kind: Literal['part'] = 'part'
    fields: PartFields
    contract: FrozenPart | None = None


class ContextPayload(BaseModel):
    kind: Literal['context'] = 'context'
    fields: ContextFields
    contract: FrozenContext | None = None


ObjectPayload = Annotated[MethodPayload | PartPayload | ContextPayload, Field(discriminator='kind')]


class BatchReference(BaseModel):
    item: BatchItem
    aliases: list[str]
    target: TargetObject | None = None
    draft_id: str | None = None
    payload: ObjectPayload | None = None


class BatchPlan(BaseModel):
    files: list[str]
    table_file: str
    experiment: BatchItem
    request_id: str
    references: list[BatchReference]
    normalized_csv: str
    locations: dict[str, str]
    profile: UploadProfile
    registration: RegistrationSpec
    preview: BatchPreview | None = None
