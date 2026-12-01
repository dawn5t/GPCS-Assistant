"""Store the original and coordinate draft and receipt transitions for file intake."""

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Generic, Literal, TypeVar

from pydantic import BaseModel

from assistant.contracts.Draft import DraftVersion
from assistant.contracts.Upload import UploadIssue


class GenbankDraftRecord(BaseModel):
    draft_id: str
    version: DraftVersion = 1
    request_id: str | None = None


class GenbankReceiptRecord(BaseModel):
    request_id: str


Draft = TypeVar('Draft', bound=GenbankDraftRecord)
Receipt = TypeVar('Receipt', bound=GenbankReceiptRecord)


class GenbankDraftStore(Generic[Draft, Receipt]):
    def __init__(self, directory: Path, scope: str, operator: str, *,
                 kind: Literal['part', 'context'], draft_model: type[Draft], receipt_model: type[Receipt],
                 reserved_name: Callable[[Receipt], str]):
        # Only this fixed set may be used as an SQL identifier prefix.
        if kind not in ('part', 'context'):
            raise ValueError('Unsupported GenBank intake kind.')
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = directory / f'{kind}s.sqlite3'
        self.scope = scope
        self.operator = operator
        self._draft_table = f'{kind}_draft'
        self._receipt_table = f'{kind}_receipt'
        self._reservation_table = f'{kind}_reservation'
        self._draft_model = draft_model
        self._receipt_model = receipt_model
        self._reserved_name = reserved_name
        self._conflict = UploadIssue(location='name', code='reservation_conflict',
                                     detail=f'Another request has reserved this exact {kind} name.')
        with self._transaction() as connection:
            connection.execute(f'''
                CREATE TABLE IF NOT EXISTS {self._draft_table} (
                    scope TEXT NOT NULL, operator TEXT NOT NULL, draft_id TEXT NOT NULL,
                    version INTEGER NOT NULL, request_id TEXT, state TEXT NOT NULL, original BLOB NOT NULL,
                    PRIMARY KEY(scope, operator, draft_id)
                )
            ''')
            connection.execute(f'''
                CREATE TABLE IF NOT EXISTS {self._receipt_table} (
                    scope TEXT NOT NULL, operator TEXT NOT NULL, request_id TEXT NOT NULL, state TEXT NOT NULL,
                    PRIMARY KEY(scope, request_id)
                )
            ''')
            connection.execute(f'''
                CREATE TABLE IF NOT EXISTS {self._reservation_table} (
                    scope TEXT NOT NULL, name TEXT NOT NULL, request_id TEXT NOT NULL, PRIMARY KEY(scope, name)
                )
            ''')

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=0.5)) as connection, connection:
            connection.execute('BEGIN IMMEDIATE')
            yield connection

    def get(self, draft_id: str) -> Draft | None:
        with closing(sqlite3.connect(self.path)) as connection:
            row = connection.execute(f'SELECT state FROM {self._draft_table} WHERE scope=? AND operator=? AND draft_id=?',
                                     (self.scope, self.operator, draft_id)).fetchone()
        return self._draft_model.model_validate_json(row[0]) if row else None

    def content(self, draft_id: str) -> bytes:
        with closing(sqlite3.connect(self.path)) as connection:
            row = connection.execute(f'''
                SELECT original FROM {self._draft_table} WHERE scope=? AND operator=? AND draft_id=?
            ''', (self.scope, self.operator, draft_id)).fetchone()
        return row[0]

    def _read_receipt(self, connection: sqlite3.Connection, request_id: str) -> Receipt | None:
        row = connection.execute(f'''
            SELECT state FROM {self._receipt_table} WHERE scope=? AND operator=? AND request_id=?
        ''', (self.scope, self.operator, request_id)).fetchone()
        return self._receipt_model.model_validate_json(row[0]) if row else None

    def receipt(self, request_id: str) -> Receipt | None:
        with closing(sqlite3.connect(self.path)) as connection:
            return self._read_receipt(connection, request_id)

    def create(self, draft: Draft, content: bytes) -> bool:
        with self._transaction() as connection:
            inserted = connection.execute(f'''
                INSERT INTO {self._draft_table}(scope, operator, draft_id, version, state, original)
                VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(scope, operator, draft_id) DO NOTHING
            ''', (self.scope, self.operator, draft.draft_id, draft.version, draft.model_dump_json(), content))
            return inserted.rowcount == 1

    def _save_draft(self, connection: sqlite3.Connection, draft: Draft, previous: Draft) -> bool:
        updated = connection.execute(f'''
            UPDATE {self._draft_table} SET version=?, request_id=?, state=?
            WHERE scope=? AND operator=? AND draft_id=? AND version=? AND request_id IS ?
        ''', (draft.version, draft.request_id, draft.model_dump_json(), self.scope, self.operator,
              draft.draft_id, previous.version, previous.request_id))
        return updated.rowcount == 1

    def save(self, draft: Draft, previous: Draft) -> bool:
        with self._transaction() as connection:
            return self._save_draft(connection, draft, previous)

    def bind(self, draft: Draft, receipt: Receipt) -> bool:
        bound = draft.model_copy(update={'request_id': receipt.request_id, 'issues': []})
        with self._transaction() as connection:
            if not self._save_draft(connection, bound, draft):
                return False
            reservation = connection.execute(f'''
                INSERT INTO {self._reservation_table} VALUES (?, ?, ?) ON CONFLICT(scope, name) DO NOTHING
            ''', (self.scope, self._reserved_name(receipt), receipt.request_id))
            if reservation.rowcount != 1:
                receipt = receipt.model_copy(update={'status': 'reservation_conflict', 'issues': [self._conflict]})
            connection.execute(f'INSERT INTO {self._receipt_table} VALUES (?, ?, ?, ?)',
                               (self.scope, self.operator, receipt.request_id, receipt.model_dump_json()))
            return True

    def save_receipt(self, receipt: Receipt, previous: Receipt, *, release: bool = False,
                     new_version: tuple[Draft, Draft] | None = None) -> bool:
        with self._transaction() as connection:
            # Compare under the write lock. Older receipts may omit fields
            # whose defaults now appear when the model is serialized.
            if self._read_receipt(connection, receipt.request_id) != previous:
                return False
            connection.execute(f'''
                UPDATE {self._receipt_table} SET state=?
                WHERE scope=? AND operator=? AND request_id=?
            ''', (receipt.model_dump_json(), self.scope, self.operator, receipt.request_id))
            if new_version and not self._save_draft(connection, *new_version):
                connection.rollback()
                return False
            if release:
                connection.execute(f'DELETE FROM {self._reservation_table} WHERE scope=? AND name=? AND request_id=?',
                                   (self.scope, self._reserved_name(receipt), receipt.request_id))
            return True
