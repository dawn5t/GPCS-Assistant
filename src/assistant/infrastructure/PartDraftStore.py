"""Private immutable originals and compare-and-swap Part confirmation records."""

import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from assistant.contracts.Draft import DraftVersion
from assistant.contracts.Part import FrozenPart, PartFields, PartReadback, PartSource
from assistant.contracts.Upload import PositiveID, UploadIssue, UploadStatus


class PartDraft(BaseModel):
    draft_id: str
    version: DraftVersion = 1
    request_id: str | None = None
    previous_request_ids: list[str] = Field(default_factory=list)
    initial_fields: PartFields
    entered_fields: PartFields
    fields: PartFields
    source: PartSource
    issues: list[UploadIssue]
    frozen: FrozenPart | None = None


class PartReceipt(BaseModel):
    request_id: str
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


class PartDraftStore:
    def __init__(self, directory: Path, scope: str, operator: str):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = directory / 'parts.sqlite3'
        self.scope = scope
        self.operator = operator
        with self._transaction() as connection:
            connection.execute('''
                CREATE TABLE IF NOT EXISTS part_draft (
                    scope TEXT NOT NULL, operator TEXT NOT NULL, draft_id TEXT NOT NULL,
                    version INTEGER NOT NULL, request_id TEXT, state TEXT NOT NULL, original BLOB NOT NULL,
                    PRIMARY KEY(scope, operator, draft_id)
                )
            ''')
            connection.execute('''
                CREATE TABLE IF NOT EXISTS part_receipt (
                    scope TEXT NOT NULL, operator TEXT NOT NULL, request_id TEXT NOT NULL, state TEXT NOT NULL,
                    PRIMARY KEY(scope, request_id)
                )
            ''')
            connection.execute('''
                CREATE TABLE IF NOT EXISTS part_reservation (
                    scope TEXT NOT NULL, name TEXT NOT NULL, request_id TEXT NOT NULL, PRIMARY KEY(scope, name)
                )
            ''')

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path, timeout=0.5)) as connection, connection:
            connection.execute('BEGIN IMMEDIATE')
            yield connection

    def get(self, draft_id: str) -> PartDraft | None:
        with closing(sqlite3.connect(self.path)) as connection:
            row = connection.execute('SELECT state FROM part_draft WHERE scope=? AND operator=? AND draft_id=?',
                                     (self.scope, self.operator, draft_id)).fetchone()
        return PartDraft.model_validate_json(row[0]) if row else None

    def content(self, draft_id: str) -> bytes:
        with closing(sqlite3.connect(self.path)) as connection:
            row = connection.execute('SELECT original FROM part_draft WHERE scope=? AND operator=? AND draft_id=?',
                                     (self.scope, self.operator, draft_id)).fetchone()
        return row[0]

    def receipt(self, request_id: str) -> PartReceipt | None:
        with closing(sqlite3.connect(self.path)) as connection:
            row = connection.execute('SELECT state FROM part_receipt WHERE scope=? AND operator=? AND request_id=?',
                                     (self.scope, self.operator, request_id)).fetchone()
        return PartReceipt.model_validate_json(row[0]) if row else None

    def create(self, draft: PartDraft, content: bytes) -> bool:
        with self._transaction() as connection:
            inserted = connection.execute('''
                INSERT INTO part_draft(scope, operator, draft_id, version, state, original)
                VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(scope, operator, draft_id) DO NOTHING
            ''', (self.scope, self.operator, draft.draft_id, draft.version, draft.model_dump_json(), content))
            return inserted.rowcount == 1

    def _save_draft(self, connection: sqlite3.Connection, draft: PartDraft, previous: PartDraft) -> bool:
        updated = connection.execute('''
            UPDATE part_draft SET version=?, request_id=?, state=?
            WHERE scope=? AND operator=? AND draft_id=? AND version=? AND request_id IS ?
        ''', (draft.version, draft.request_id, draft.model_dump_json(), self.scope, self.operator,
              draft.draft_id, previous.version, previous.request_id))
        return updated.rowcount == 1

    def save(self, draft: PartDraft, previous: PartDraft) -> bool:
        with self._transaction() as connection:
            return self._save_draft(connection, draft, previous)

    def bind(self, draft: PartDraft, receipt: PartReceipt) -> bool:
        bound = draft.model_copy(update={'request_id': receipt.request_id, 'issues': []})
        with self._transaction() as connection:
            if not self._save_draft(connection, bound, draft):
                return False
            reservation = connection.execute('''
                INSERT INTO part_reservation VALUES (?, ?, ?) ON CONFLICT(scope, name) DO NOTHING
            ''', (self.scope, receipt.fields.name, receipt.request_id))
            if reservation.rowcount != 1:
                receipt = receipt.model_copy(update={
                    'status': 'reservation_conflict',
                    'issues': [UploadIssue(location='name', code='reservation_conflict',
                                           detail='Another request has reserved this exact part name.')],
                })
            connection.execute('INSERT INTO part_receipt VALUES (?, ?, ?, ?)',
                               (self.scope, self.operator, receipt.request_id, receipt.model_dump_json()))
            return True

    def save_receipt(self, receipt: PartReceipt, previous: PartReceipt, *, release: bool = False,
                     new_version: tuple[PartDraft, PartDraft] | None = None) -> bool:
        with self._transaction() as connection:
            updated = connection.execute('''
                UPDATE part_receipt SET state=?
                WHERE scope=? AND operator=? AND request_id=? AND state=?
            ''', (receipt.model_dump_json(), self.scope, self.operator, receipt.request_id, previous.model_dump_json()))
            if updated.rowcount != 1:
                return False
            if new_version and not self._save_draft(connection, *new_version):
                connection.rollback()
                return False
            if release:
                connection.execute('DELETE FROM part_reservation WHERE scope=? AND name=? AND request_id=?',
                                   (self.scope, receipt.fields.name, receipt.request_id))
            return True
