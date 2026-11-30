"""Private Method INPUT drafts, frozen receipts, and exact-name reservations."""

import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from assistant.contracts.Draft import DraftVersion
from assistant.contracts.Method import FrozenMethod, MethodDetail, MethodFields
from assistant.contracts.Upload import PositiveID, UploadIssue, UploadStatus


class MethodDraft(BaseModel):
    draft_id: str
    created_from: str
    version: DraftVersion = 1
    request_id: str | None = None
    previous_request_ids: list[str] = Field(default_factory=list)
    source: MethodFields
    fields: MethodFields
    issues: list[UploadIssue]
    frozen: FrozenMethod | None


class MethodReceipt(BaseModel):
    request_id: str
    draft_id: str
    version: DraftVersion
    target_label: str
    source: MethodFields
    fields: MethodFields
    frozen: FrozenMethod
    status: UploadStatus | None = None
    object_id: PositiveID | None = None
    origin: Literal['acknowledged', 'catalog'] | None = None
    attempt_until: float | None = None
    readback: MethodDetail | None = None
    issues: list[UploadIssue] = Field(default_factory=list)


class MethodDraftStore:
    def __init__(self, directory: Path, scope: str, operator: str):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = directory / 'methods.sqlite3'
        self.scope = scope
        self.operator = operator
        with self._transaction() as connection:
            connection.execute('''
                CREATE TABLE IF NOT EXISTS method_draft (
                    scope TEXT NOT NULL, operator TEXT NOT NULL, draft_id TEXT NOT NULL,
                    version INTEGER NOT NULL, request_id TEXT, state TEXT NOT NULL,
                    PRIMARY KEY(scope, operator, draft_id)
                )
            ''')
            connection.execute('''
                CREATE TABLE IF NOT EXISTS method_receipt (
                    scope TEXT NOT NULL, operator TEXT NOT NULL, request_id TEXT NOT NULL, state TEXT NOT NULL,
                    PRIMARY KEY(scope, request_id)
                )
            ''')
            connection.execute('''
                CREATE TABLE IF NOT EXISTS method_reservation (
                    scope TEXT NOT NULL, name TEXT NOT NULL, request_id TEXT NOT NULL, PRIMARY KEY(scope, name)
                )
            ''')

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path, timeout=0.5)) as connection, connection:
            connection.execute('BEGIN IMMEDIATE')
            yield connection

    def get(self, draft_id: str) -> MethodDraft | None:
        with closing(sqlite3.connect(self.path)) as connection:
            row = connection.execute('SELECT state FROM method_draft WHERE scope=? AND operator=? AND draft_id=?',
                                     (self.scope, self.operator, draft_id)).fetchone()
        return MethodDraft.model_validate_json(row[0]) if row else None

    def receipt(self, request_id: str) -> MethodReceipt | None:
        with closing(sqlite3.connect(self.path)) as connection:
            row = connection.execute('SELECT state FROM method_receipt WHERE scope=? AND operator=? AND request_id=?',
                                     (self.scope, self.operator, request_id)).fetchone()
        return MethodReceipt.model_validate_json(row[0]) if row else None

    def create(self, draft: MethodDraft) -> bool:
        with self._transaction() as connection:
            result = connection.execute('''
                INSERT INTO method_draft(scope, operator, draft_id, version, state)
                VALUES (?, ?, ?, ?, ?) ON CONFLICT(scope, operator, draft_id) DO NOTHING
            ''', (self.scope, self.operator, draft.draft_id, draft.version, draft.model_dump_json()))
            return result.rowcount == 1

    def _save_draft(self, connection: sqlite3.Connection, draft: MethodDraft, previous: MethodDraft) -> bool:
        result = connection.execute('''
            UPDATE method_draft SET version=?, request_id=?, state=?
            WHERE scope=? AND operator=? AND draft_id=? AND version=? AND request_id IS ?
        ''', (draft.version, draft.request_id, draft.model_dump_json(), self.scope, self.operator,
              draft.draft_id, previous.version, previous.request_id))
        return result.rowcount == 1

    def save(self, draft: MethodDraft, previous: MethodDraft) -> bool:
        with self._transaction() as connection:
            return self._save_draft(connection, draft, previous)

    def bind(self, draft: MethodDraft, receipt: MethodReceipt) -> bool:
        bound = draft.model_copy(update={'request_id': receipt.request_id, 'issues': []})
        with self._transaction() as connection:
            if not self._save_draft(connection, bound, draft):
                return False
            if not self._reserve_name(connection, receipt):
                receipt = receipt.model_copy(update={
                    'status': 'reservation_conflict',
                    'issues': [UploadIssue(location='name', code='reservation_conflict',
                                           detail='Another request has reserved this exact method name.')],
                })
            connection.execute('INSERT INTO method_receipt VALUES (?, ?, ?, ?)',
                               (self.scope, self.operator, receipt.request_id, receipt.model_dump_json()))
            return True

    def _reserve_name(self, connection: sqlite3.Connection, receipt: MethodReceipt) -> bool:
        reservation = connection.execute('''
            INSERT INTO method_reservation VALUES (?, ?, ?) ON CONFLICT(scope, name) DO NOTHING
        ''', (self.scope, receipt.fields.name, receipt.request_id))
        if reservation.rowcount == 1:
            return True
        row = connection.execute('''
            SELECT method_receipt.state FROM method_reservation
            JOIN method_receipt USING (scope, request_id) WHERE scope=? AND name=?
        ''', (self.scope, receipt.fields.name)).fetchone()
        prior = MethodReceipt.model_validate_json(row[0]) if row else None
        # Earlier previews retained reservations even after authoritative readback.
        if prior is None or prior.status != 'verified' or prior.origin != 'acknowledged':
            return False
        connection.execute('UPDATE method_reservation SET request_id=? WHERE scope=? AND name=?',
                           (receipt.request_id, self.scope, receipt.fields.name))
        return True

    def save_receipt(self, receipt: MethodReceipt, previous: MethodReceipt, *, release: bool = False,
                     new_version: tuple[MethodDraft, MethodDraft] | None = None) -> bool:
        with self._transaction() as connection:
            # Compare the previous state as well as the request UUID. Only the
            # caller that durably wins the transition into attempt may POST.
            updated = connection.execute('''
                UPDATE method_receipt SET state=?
                WHERE scope=? AND operator=? AND request_id=? AND state=?
            ''', (receipt.model_dump_json(), self.scope, self.operator, receipt.request_id, previous.model_dump_json()))
            if updated.rowcount != 1:
                return False
            if new_version and not self._save_draft(connection, *new_version):
                connection.rollback()
                return False
            if release:
                connection.execute('DELETE FROM method_reservation WHERE scope=? AND name=? AND request_id=?',
                                   (self.scope, receipt.fields.name, receipt.request_id))
            return True
