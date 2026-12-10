"""Private draft originals, current revisions, and confirmation bindings."""

import sqlite3
from contextlib import closing
from pathlib import Path

from pydantic import BaseModel, Field

from assistant.contracts.Draft import DraftChange, DraftFields, DraftVersion
from assistant.contracts.DraftReferences import LinkedReference, MissingReference
from assistant.contracts.Upload import (
    FrozenExperiment, SampleStatisticsAdvisory, TargetObject, UploadIssue, UploadProfile,
)


class Draft(BaseModel):
    draft_id: str
    version: DraftVersion = 1
    request_id: str | None = None
    previous_request_ids: list[str] = Field(default_factory=list)
    filename: str
    source_sha256: str
    profile: UploadProfile
    fields: DraftFields
    issues: list[UploadIssue]
    changes: list[DraftChange]
    frozen: FrozenExperiment | None
    missing_references: list[MissingReference] = Field(default_factory=list)
    linked_references: list[LinkedReference] = Field(default_factory=list)
    sample_statistics_advisories: list[SampleStatisticsAdvisory] = Field(default_factory=list)
    method_before_link: TargetObject | None = None
    method_selection_required: bool = False


class DraftStore:
    def __init__(self, directory: Path, scope: str, operator: str):
        self.path = directory / 'drafts.sqlite3'
        self.scope = scope
        self.operator = operator
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute('''
                CREATE TABLE IF NOT EXISTS draft (
                    scope TEXT NOT NULL, operator TEXT NOT NULL, draft_id TEXT NOT NULL,
                    state TEXT NOT NULL, source BLOB NOT NULL, version INTEGER NOT NULL, request_id TEXT,
                    PRIMARY KEY(scope, operator, draft_id)
                )
            ''')
            connection.execute('''
                CREATE UNIQUE INDEX IF NOT EXISTS draft_request ON draft(scope, request_id) WHERE request_id IS NOT NULL
            ''')

    def get(self, draft_id: str) -> Draft | None:
        with closing(sqlite3.connect(self.path)) as connection:
            row = connection.execute('SELECT state FROM draft WHERE scope=? AND operator=? AND draft_id=?',
                                     (self.scope, self.operator, draft_id)).fetchone()
        return Draft.model_validate_json(row[0]) if row else None

    def source(self, draft_id: str) -> bytes:
        with closing(sqlite3.connect(self.path)) as connection:
            row = connection.execute('SELECT source FROM draft WHERE scope=? AND operator=? AND draft_id=?',
                                     (self.scope, self.operator, draft_id)).fetchone()
        return row[0]

    def has_request(self, request_id: str) -> bool:
        with closing(sqlite3.connect(self.path)) as connection:
            return connection.execute('SELECT 1 FROM draft WHERE scope=? AND request_id=?',
                                      (self.scope, request_id)).fetchone() is not None

    def create(self, draft: Draft, source: bytes) -> bool:
        with closing(sqlite3.connect(self.path)) as connection, connection:
            result = connection.execute('''
                INSERT INTO draft(scope, operator, draft_id, state, source, version)
                VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(scope, operator, draft_id) DO NOTHING
            ''', (self.scope, self.operator, draft.draft_id, draft.model_dump_json(), source, draft.version))
            return result.rowcount == 1

    def save(self, draft: Draft, previous: Draft) -> bool:
        # Binding a request leaves its confirmed version unchanged, so both fields are compared.
        with closing(sqlite3.connect(self.path)) as connection, connection:
            result = connection.execute('''
                UPDATE draft SET state=?, version=?, request_id=?
                WHERE scope=? AND operator=? AND draft_id=? AND version=? AND request_id IS ?
            ''', (draft.model_dump_json(), draft.version, draft.request_id, self.scope, self.operator,
                  draft.draft_id, previous.version, previous.request_id))
            return result.rowcount == 1
