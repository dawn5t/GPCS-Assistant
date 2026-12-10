"""Private durable receipts and atomic experiment reservations."""

import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from time import sleep, time

from pydantic import BaseModel, Field

from assistant.contracts.Draft import DraftChange
from assistant.contracts.DraftReferences import LinkedReference, ReferenceIdentity
from assistant.contracts.Upload import (
    ExcludedRecord, ExperimentData, PositiveID, SampleStatisticsAdvisory, TargetObject, UploadIssue, UploadStatus,
)


class Receipt(BaseModel):
    request_id: str
    scope: str
    operator: str
    target_label: str
    filename: str
    source_sha256: str
    experiment_key: str | None = None
    draft_version: int | None = None
    changes: list[DraftChange] = Field(default_factory=list)
    status: UploadStatus = 'processing'
    experiment_id: PositiveID | None = None
    payload_sha256: str | None = None
    prior_request_id: str | None = None
    expires_at: float | None = None
    expected: ExperimentData | None = None
    issues: list[UploadIssue] = Field(default_factory=list)
    exclusions: list[ExcludedRecord] = Field(default_factory=list)
    locations: dict[str, str] = Field(default_factory=dict)
    objects: dict[str, dict[str, TargetObject]] = Field(default_factory=dict)
    linked_references: list[LinkedReference] = Field(default_factory=list)
    sample_statistics_advisories: list[SampleStatisticsAdvisory] = Field(default_factory=list)
    stale_reference: ReferenceIdentity | None = None


class UploadReceipts:
    def __init__(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = directory / 'receipts.sqlite3'
        with self._transaction() as connection:
            connection.execute('''CREATE TABLE IF NOT EXISTS receipt (
                scope TEXT NOT NULL, request_id TEXT NOT NULL, state TEXT NOT NULL,
                source BLOB NOT NULL, formal BLOB, metadata TEXT, PRIMARY KEY(scope, request_id))''')
            connection.execute('''CREATE TABLE IF NOT EXISTS reservation (
                scope TEXT NOT NULL, experiment_key TEXT NOT NULL, request_id TEXT NOT NULL,
                PRIMARY KEY(scope, experiment_key))''')

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path, timeout=0.5)) as connection:
            with connection:
                connection.execute('BEGIN IMMEDIATE')
                yield connection

    def get(self, scope: str, request_id: str) -> Receipt | None:
        with closing(sqlite3.connect(self.path)) as connection:
            return self._get(connection, scope, request_id)

    @staticmethod
    def _get(connection, scope: str, request_id: str) -> Receipt | None:
        row = connection.execute('SELECT state FROM receipt WHERE scope=? AND request_id=?',
                                 (scope, request_id)).fetchone()
        return Receipt.model_validate_json(row[0]) if row else None

    def create(self, state: Receipt, source: bytes, *, formal: bytes | None = None,
               metadata: str | None = None) -> Receipt | None:
        with self._transaction() as connection:
            prior = self._get(connection, state.scope, state.request_id)
            if prior is None:
                connection.execute(
                    'INSERT INTO receipt(scope, request_id, state, source, formal, metadata) VALUES (?, ?, ?, ?, ?, ?)',
                    (state.scope, state.request_id, state.model_dump_json(), source, formal, metadata),
                )
            return prior

    def save(self, state: Receipt, *, previous: Receipt | None = None, release: bool = False) -> Receipt:
        with self._transaction() as connection:
            if previous is not None:
                current = self._get(connection, state.scope, state.request_id)
                if current != previous:
                    return current
            connection.execute('UPDATE receipt SET state=? WHERE scope=? AND request_id=?',
                               (state.model_dump_json(), state.scope, state.request_id))
            if release:
                # Legacy receipts omit the key. The owner row identifies its reservation.
                if state.experiment_key is None:
                    connection.execute('DELETE FROM reservation WHERE scope=? AND request_id=?',
                                       (state.scope, state.request_id))
                else:
                    connection.execute('DELETE FROM reservation WHERE scope=? AND experiment_key=? AND request_id=?',
                                       (state.scope, state.experiment_key, state.request_id))
        return state

    def acknowledge(self, state: Receipt) -> Receipt:
        """Retry a transient lock while persisting the positive upstream ID."""
        for attempt in range(6):
            try:
                return self.save(state)
            except sqlite3.OperationalError as exc:
                code = getattr(exc, 'sqlite_errorcode', 0) & 0xFF
                if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or attempt == 5:
                    raise
                sleep(0.05)

    def reserve(self, state: Receipt, previous: Receipt, key: str, formal: bytes, metadata: str) -> Receipt:
        """Freeze formal data and reserve the experiment together before any POST."""
        with self._transaction() as connection:
            stored = self._get(connection, state.scope, state.request_id)
            if stored != previous:
                return stored
            current = connection.execute('SELECT request_id FROM reservation WHERE scope=? AND experiment_key=?',
                                         (state.scope, key)).fetchone()
            if current:
                prior = self._get(connection, state.scope, current[0])
                if prior.status == 'processing' and prior.expires_at is not None and prior.expires_at <= time():
                    prior.status = 'blocked'
                    prior.issues = [UploadIssue(location='GPCS', code='preflight_interrupted',
                                                 detail='Interrupted before registration. Start a fresh request.')]
                    connection.execute('UPDATE receipt SET state=? WHERE scope=? AND request_id=?',
                                       (prior.model_dump_json(), state.scope, prior.request_id))
                    connection.execute('UPDATE reservation SET request_id=? WHERE scope=? AND experiment_key=?',
                                       (state.request_id, state.scope, key))
                elif state.payload_sha256 != prior.payload_sha256:
                    state.status = 'reservation_conflict'
                    state.issues = [UploadIssue(location='GPCS', code='reservation_conflict',
                                                detail='Different content already occupies this experiment key.')]
                else:
                    state.prior_request_id = prior.request_id
            else:
                connection.execute('INSERT INTO reservation VALUES (?, ?, ?)', (state.scope, key, state.request_id))
            connection.execute('UPDATE receipt SET state=?, formal=?, metadata=? WHERE scope=? AND request_id=?',
                               (state.model_dump_json(), formal, metadata, state.scope, state.request_id))
            return state
