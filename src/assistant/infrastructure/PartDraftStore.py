"""Private immutable originals and compare-and-swap Part confirmation records."""

from pathlib import Path
from typing import Literal

from pydantic import Field

from assistant.contracts.Draft import DraftVersion
from assistant.contracts.Part import FrozenPart, PartFields, PartReadback, PartSource
from assistant.contracts.Upload import PositiveID, UploadIssue, UploadStatus
from assistant.infrastructure.GenbankDraftStore import GenbankDraftRecord, GenbankDraftStore, GenbankReceiptRecord


class PartDraft(GenbankDraftRecord):
    previous_request_ids: list[str] = Field(default_factory=list)
    initial_fields: PartFields
    entered_fields: PartFields
    fields: PartFields
    source: PartSource
    issues: list[UploadIssue]
    frozen: FrozenPart | None = None


class PartReceipt(GenbankReceiptRecord):
    draft_id: str
    version: DraftVersion
    target_label: str
    entered_fields: PartFields
    fields: PartFields
    source: PartSource
    frozen: FrozenPart
    status: UploadStatus | None = None
    object_id: PositiveID | None = None
    origin: Literal['acknowledged', 'catalog'] | None = None
    attempt_until: float | None = None
    readback: PartReadback | None = None
    issues: list[UploadIssue] = Field(default_factory=list)


class PartDraftStore(GenbankDraftStore[PartDraft, PartReceipt]):
    def __init__(self, directory: Path, scope: str, operator: str):
        super().__init__(directory, scope, operator, kind='part',
                         draft_model=PartDraft, receipt_model=PartReceipt,
                         reserved_name=lambda receipt: receipt.fields.name)
