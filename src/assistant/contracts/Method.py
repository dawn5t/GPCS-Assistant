"""Method INPUT, target registration evidence, and draft HTTP values."""

from datetime import date as Date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, JsonValue

from assistant.contracts.Draft import DraftStatus, DraftVersion
from assistant.contracts.Upload import MetadataRequirement, PositiveID, UploadIssue, UploadStatus


MAX_OPERATIONS = 32
MAX_NAME_CHARS = 200
MAX_AUTHOR_CHARS = 100
MAX_DESCRIPTION_CHARS = 8_000


class MethodStep(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    name: str
    description: str


class MethodFields(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    name: str
    author: str
    date: str
    operations: list[MethodStep]


class MethodEdit(MethodFields):
    version: DraftVersion


class MethodMetadataEntry(BaseModel):
    ID: PositiveID
    value: str


class MethodInput(BaseModel):
    fileType: Literal['INPUT'] = 'INPUT'
    metadata: list[MethodMetadataEntry]
    operations: list[MethodStep]


class FrozenMethod(BaseModel):
    spec: list[MetadataRequirement]
    formal: MethodInput


class MethodDetail(MethodFields):
    model_config = ConfigDict(extra='ignore', strict=True)
    ID: PositiveID
    references: list[JsonValue]


class MethodReceiptResult(BaseModel):
    requestId: str
    status: UploadStatus
    objectId: PositiveID | None
    reportUrl: str


class MethodDraftResult(BaseModel):
    draftId: str
    version: DraftVersion
    status: DraftStatus
    targetLabel: str
    fields: MethodFields
    issues: list[UploadIssue]
    receipt: MethodReceiptResult | None
    previousReceipts: list[MethodReceiptResult]


def review_method(source: MethodFields) -> tuple[MethodFields, list[UploadIssue]]:
    """Return the exact text that can be confirmed and the fields that prevent registration."""
    issues: list[UploadIssue] = []

    def text_issue(location: str, value: str, limit: int, *, metadata: bool = False) -> None:
        if not value.strip():
            code, detail = 'missing_value', 'Enter a non-empty value.'
        elif len(value) > limit:
            code, detail = 'text_limit', f'Use at most {limit} characters.'
        elif any(ord(char) < 32 and char not in '\t\n' for char in value):
            code, detail = 'unsupported_text', 'Remove unsupported control characters.'
        elif metadata and (any(char in value for char in '\t\r\n=') or '\\n' in value
                           or (value.strip().startswith('[') and value.strip().endswith(']'))):
            code, detail = 'unsupported_text', 'Use plain single-line text without =, literal \\n or array brackets.'
        else:
            return
        issues.append(UploadIssue(location=location, code=code, detail=detail))

    text_issue('name', source.name, MAX_NAME_CHARS, metadata=True)
    text_issue('author', source.author, MAX_AUTHOR_CHARS, metadata=True)
    try:
        parsed = Date.fromisoformat(source.date)
        if parsed.isoformat() != source.date:
            raise ValueError
    except ValueError:
        issues.append(UploadIssue(location='date', code='invalid_date', detail='Enter a date in YYYY-MM-DD format.'))
    else:
        # The local GPCS target writes dates as local POSIX timestamps.
        local_date = datetime(parsed.year, parsed.month, parsed.day)
        try:
            if datetime.fromtimestamp(local_date.timestamp()).date() != parsed:
                raise ValueError
        except (ValueError, OSError, OverflowError):
            issues.append(UploadIssue(location='date', code='unsupported_date',
                                      detail='This date cannot be stored by the local GPCS platform.'))

    operations = []
    if not 1 <= len(source.operations) <= MAX_OPERATIONS:
        issues.append(UploadIssue(location='operations', code='operation_count',
                                  detail=f'Enter between 1 and {MAX_OPERATIONS} operations.'))
    for index, step in enumerate(source.operations):
        name = step.name.replace('\r\n', '\n').replace('\r', '\n')
        description = step.description.replace('\r\n', '\n').replace('\r', '\n')
        text_issue(f'operations.{index}.name', name, MAX_NAME_CHARS)
        text_issue(f'operations.{index}.description', description, MAX_DESCRIPTION_CHARS)
        operations.append(MethodStep(name=name.strip(), description=description))
    return MethodFields(name=source.name.strip(), author=source.author.strip(),
                        date=source.date, operations=operations), issues
