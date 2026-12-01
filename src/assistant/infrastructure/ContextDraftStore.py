"""Context originals, scoped draft versions, and durable receipt transitions."""

from pathlib import Path

from pydantic import Field

from assistant.contracts.Context import ContextFields, ContextReadback, ContextSource, FrozenContext
from assistant.contracts.Draft import DraftVersion
from assistant.contracts.Upload import PositiveID, UploadIssue, UploadStatus
from assistant.infrastructure.GenbankDraftStore import GenbankDraftRecord, GenbankDraftStore, GenbankReceiptRecord


class ContextDraft(GenbankDraftRecord):
    previous_request_ids: list[str] = Field(default_factory=list)
    initial_fields: ContextFields
    entered_fields: ContextFields
    fields: ContextFields
    source: ContextSource
    issues: list[UploadIssue]
    frozen: FrozenContext | None = None


class ContextReceipt(GenbankReceiptRecord):
    draft_id: str
    version: DraftVersion
    target_label: str
    entered_fields: ContextFields
    fields: ContextFields
    source: ContextSource
    frozen: FrozenContext
    status: UploadStatus | None = None
    object_id: PositiveID | None = None
    readback: ContextReadback | None = None
    issues: list[UploadIssue] = Field(default_factory=list)


class ContextDraftStore(GenbankDraftStore[ContextDraft, ContextReceipt]):
    def __init__(self, directory: Path, scope: str, operator: str):
        super().__init__(directory, scope, operator, kind='context',
                         draft_model=ContextDraft, receipt_model=ContextReceipt,
                         reserved_name=lambda receipt: receipt.fields.name)
