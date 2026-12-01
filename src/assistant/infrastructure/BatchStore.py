"""Private file batches scoped to one target and operator."""

import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from assistant.contracts.Batch import BatchFile, BatchLimits, BatchResult


class BatchNotFound(Exception):
    pass


class BatchConflict(Exception):
    pass


class BatchLimit(Exception):
    pass


class BatchInputRejected(ValueError):
    pass


@dataclass(frozen=True)
class BatchState:
    result: BatchResult
    revision: int
    plan: str | None


@dataclass(frozen=True)
class StoredBatchFile:
    info: BatchFile
    content: bytes


class BatchStore:
    def __init__(self, directory: Path, scope: str, operator: str, target_label: str, limits: BatchLimits):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = directory / 'batches.sqlite3'
        self.identity = (scope, operator)
        self.target_label = target_label
        self.limits = limits
        with self._write() as connection:
            connection.execute('''
                CREATE TABLE IF NOT EXISTS batch (
                    scope TEXT NOT NULL, operator TEXT NOT NULL, batch_id TEXT NOT NULL,
                    revision INTEGER NOT NULL, status TEXT NOT NULL, result TEXT NOT NULL, plan TEXT,
                    confirmed INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(scope, operator, batch_id)
                )
            ''')
            connection.execute('''
                CREATE TABLE IF NOT EXISTS batch_file (
                    scope TEXT NOT NULL, operator TEXT NOT NULL, batch_id TEXT NOT NULL, file_id TEXT NOT NULL,
                    content BLOB, PRIMARY KEY(scope, operator, batch_id, file_id)
                )
            ''')
            connection.execute('''
                CREATE INDEX IF NOT EXISTS batch_by_status ON batch(scope, operator, status)
            ''')

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute('BEGIN IMMEDIATE')
            yield connection

    def _find(self, connection: sqlite3.Connection, batch_id: str) -> BatchState | None:
        row = connection.execute(
            'SELECT result, revision, plan FROM batch WHERE scope=? AND operator=? AND batch_id=?',
            (*self.identity, batch_id),
        ).fetchone()
        return BatchState(BatchResult.model_validate_json(row[0]), row[1], row[2]) if row else None

    def _get(self, connection: sqlite3.Connection, batch_id: str) -> BatchState:
        state = self._find(connection, batch_id)
        if state is None:
            raise BatchNotFound('Batch not found')
        return state

    def _confirmed(self, connection: sqlite3.Connection, batch_id: str) -> bool:
        row = connection.execute(
            'SELECT confirmed FROM batch WHERE scope=? AND operator=? AND batch_id=?',
            (*self.identity, batch_id),
        ).fetchone()
        return bool(row[0])

    def _has_file_id(self, connection: sqlite3.Connection, batch_id: str, file_id: str) -> bool:
        return connection.execute(
            'SELECT 1 FROM batch_file WHERE scope=? AND operator=? AND batch_id=? AND file_id=?',
            (*self.identity, batch_id, file_id),
        ).fetchone() is not None

    def get(self, batch_id: str) -> BatchState:
        with closing(sqlite3.connect(self.path)) as connection:
            return self._get(connection, batch_id)

    def create(self, batch_id: str) -> BatchState:
        with self._write() as connection:
            prior = self._find(connection, batch_id)
            if prior is not None:
                return prior
            result = BatchResult(batchId=batch_id, version=1, targetLabel=self.target_label, status='collecting')
            connection.execute(
                'INSERT INTO batch(scope, operator, batch_id, revision, status, result) VALUES (?, ?, ?, ?, ?, ?)',
                (*self.identity, batch_id, 1, result.status, result.model_dump_json()),
            )
            return BatchState(result, 1, None)

    def attach(self, batch_id: str, file_id: str, name: str, content: bytes) -> BatchState:
        # Hash the received bytes once for retransmission identity and the source receipt.
        file = BatchFile(fileId=file_id, name=name, size=len(content), sha256=sha256(content).hexdigest())
        with self._write() as connection:
            current = self._get(connection, batch_id)
            result = current.result
            prior = next((entry for entry in result.files if entry.fileId == file_id), None)
            if prior is not None:
                if prior != file:
                    raise BatchConflict('This file ID already belongs to a different original')
                return current
            if self._has_file_id(connection, batch_id, file_id):
                raise BatchConflict('This file item was removed. Choose a new file ID to attach it again.')
            if result.status in ('running', 'complete') or (result.status == 'partial' and not result.canAmend):
                raise BatchConflict('This batch version is already confirmed')
            if file.size > self.limits.maxFileBytes:
                raise BatchLimit('File exceeds the configured size limit')
            if len(result.files) >= self.limits.maxFiles:
                raise BatchLimit('Batch exceeds the configured file count')
            if sum(entry.size for entry in result.files) + file.size > self.limits.maxTotalBytes:
                raise BatchLimit('Batch exceeds the configured total size')
            connection.execute(
                'INSERT INTO batch_file(scope, operator, batch_id, file_id, content) VALUES (?, ?, ?, ?, ?)',
                (*self.identity, batch_id, file_id, content),
            )
            confirmed = self._confirmed(connection, batch_id)
            updated = result.model_copy(update={
                'version': result.version + 1,
                'status': 'collecting',
                'files': [*result.files, file],
                'items': result.items if confirmed else [],
                'issues': [],
                'reviewUrl': None,
                'preview': None,
            })
            # A prior confirmation remains available to the next prepare after supplementing a partial batch.
            plan = current.plan if confirmed else None
            return self._save(connection, current, updated, plan)

    def remove(self, batch_id: str, file_id: str, version: int) -> BatchState:
        with self._write() as connection:
            current = self._get(connection, batch_id)
            result = current.result
            files = [entry for entry in result.files if entry.fileId != file_id]
            received = len(files) < len(result.files)
            if not received and self._has_file_id(connection, batch_id, file_id):
                return current
            if version != result.version:
                raise BatchConflict('The batch has changed. Read its current state before retrying.')
            if self._confirmed(connection, batch_id):
                raise BatchConflict('Files in a confirmed batch cannot be removed')
            # A tombstone retires the ID so an interrupted transfer cannot restore excluded content.
            connection.execute(
                'INSERT INTO batch_file(scope, operator, batch_id, file_id) VALUES (?, ?, ?, ?) '
                'ON CONFLICT(scope, operator, batch_id, file_id) DO UPDATE SET content=NULL',
                (*self.identity, batch_id, file_id),
            )
            if not received:
                return current
            updated = result.model_copy(update={
                'version': result.version + 1,
                'status': 'collecting',
                'files': files,
                'items': [],
                'issues': [],
                'reportUrl': None,
                'reviewUrl': None,
                'preview': None,
            })
            return self._save(connection, current, updated, None)

    def sources(self, batch_id: str, file_ids: Sequence[str | UUID]) -> list[StoredBatchFile]:
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute('BEGIN')
            files = {entry.fileId: entry for entry in self._get(connection, batch_id).result.files}
            sources: list[StoredBatchFile] = []
            for requested in file_ids:
                file_id = str(requested)
                if file_id not in files:
                    raise BatchInputRejected('A selected file does not belong to this batch')
                row = connection.execute(
                    'SELECT content FROM batch_file WHERE scope=? AND operator=? AND batch_id=? AND file_id=?',
                    (*self.identity, batch_id, file_id),
                ).fetchone()
                sources.append(StoredBatchFile(files[file_id], row[0]))
            return sources

    def replace(self, previous: BatchState, result: BatchResult, plan: str | None) -> BatchState:
        """Persist workflow progress against the revision the caller read."""
        with self._write() as connection:
            current = self._get(connection, previous.result.batchId)
            if current != previous:
                raise BatchConflict('The batch has changed. Read its current state before retrying.')
            if (result.batchId != current.result.batchId or result.targetLabel != current.result.targetLabel
                    or result.version not in (current.result.version, current.result.version + 1)):
                raise BatchConflict('Invalid batch identity or version')
            # A prepare can select a subset while the complete attachment inventory remains readable.
            updated = result.model_copy(update={'files': current.result.files})
            return self._save(connection, current, updated, plan)

    def _save(self, connection: sqlite3.Connection, previous: BatchState,
              result: BatchResult, plan: str | None) -> BatchState:
        revision = previous.revision + 1
        connection.execute(
            'UPDATE batch SET revision=?, status=?, result=?, plan=?, confirmed=MAX(confirmed, ?) '
            'WHERE scope=? AND operator=? AND batch_id=?',
            (revision, result.status, result.model_dump_json(), plan,
             result.status in ('running', 'complete', 'partial'), *self.identity, result.batchId),
        )
        return BatchState(result, revision, plan)

    def pending(self) -> list[BatchState]:
        with closing(sqlite3.connect(self.path)) as connection:
            rows = connection.execute(
                'SELECT result, revision, plan FROM batch WHERE scope=? AND operator=? AND status=?',
                (*self.identity, 'running'),
            )
            return [BatchState(BatchResult.model_validate_json(result), revision, plan)
                    for result, revision, plan in rows]
