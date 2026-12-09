"""
Local SQLite archive; each completed answer is one atomic, owner-scoped write.

Stores durable turns alongside opaque v2 session-state snapshots and scoped revocation flags.
"""

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re
import sqlite3

from pydantic import ValidationError

from assistant.contracts.Failure import Failure
from assistant.contracts.Contracts import (
    Answer, ConversationDetail, ConversationList, ConversationSummary, HistoryTurn, Query,
)
from assistant.Settings import Settings


HISTORY_PAGE_SIZE = 20
_CONVERSATION_NEW_COLUMNS: tuple[tuple[str, str], ...] = (
    ('state_json', 'TEXT'),
    ('state_bytes', 'INTEGER NOT NULL DEFAULT 0'),
    ('revoked', 'INTEGER NOT NULL DEFAULT 0'),
)


@dataclass(frozen=True)
class PersistedConversationStatus:
    revoked: bool
    turn_count: int


@dataclass(frozen=True)
class ResumeContext:
    state_json: str | None
    turn_count: int
    existing_request_ids: frozenset[str]
    recent_turns: list[HistoryTurn]


def question_title(message: str) -> str:
    text = re.sub(r'<[^>]*>', '', message)
    text = re.sub(r'!?\[([^\]]*)\]\([^)]*\)', r'\1', text)
    text = re.sub(r'[`*_#>|~]', '', text)
    return ' '.join(text.split())[:80] or '新会话'


class History:
    def __init__(self, config: Settings) -> None:
        self.config = config

    def _ensure_schema(self, db: sqlite3.Connection) -> None:
        tables = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('conversations', 'turns')"
            ).fetchall()
        }
        if len(tables) < 2:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, scope TEXT NOT NULL,
                    title TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    state_json TEXT, state_bytes INTEGER NOT NULL DEFAULT 0,
                    revoked INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS history_owner_scope
                    ON conversations(owner, scope, updated_at DESC);
                CREATE TABLE IF NOT EXISTS turns (
                    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                    sequence INTEGER NOT NULL, request_id TEXT NOT NULL,
                    query_json TEXT NOT NULL, answer_json TEXT NOT NULL,
                    created_at TEXT NOT NULL, body_bytes INTEGER NOT NULL,
                    PRIMARY KEY (conversation_id, sequence),
                    UNIQUE (conversation_id, request_id)
                );
            ''')
            return

        existing_cols = {row[1] for row in db.execute('PRAGMA table_info(conversations)').fetchall()}
        missing = [col for col in _CONVERSATION_NEW_COLUMNS if col[0] not in existing_cols]
        if not missing:
            return

        # Atomically migrate pre-upgrade schemas once, leaving db.in_transaction == False.
        db.execute('BEGIN IMMEDIATE')
        try:
            existing_cols = {row[1] for row in db.execute('PRAGMA table_info(conversations)').fetchall()}
            for name, col_def in _CONVERSATION_NEW_COLUMNS:
                if name not in existing_cols:
                    db.execute(f'ALTER TABLE conversations ADD COLUMN {name} {col_def}')
            db.commit()
        except BaseException:
            if db.in_transaction:
                db.rollback()
            raise

    def _open(self) -> sqlite3.Connection:
        # Only administrator configuration chooses the path; cookies are SQL values.
        self.config.history_path.parent.mkdir(parents=True, exist_ok=True)
        # Single-worker HTTP must remain schedulable when another process holds the file lock.
        db = sqlite3.connect(self.config.history_path, timeout=0)
        try:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA foreign_keys = ON')
            self._ensure_schema(db)
            return db
        except BaseException:
            db.close()
            raise

    @staticmethod
    def _apply_revoke_in_tx(
        db: sqlite3.Connection,
        scope: str | None,
        exclude_ids: frozenset[str],
    ) -> None:
        clauses = ['revoked = 0']
        params: list[object] = []
        if scope is not None:
            clauses.append('scope = ?')
            params.append(scope)
        if exclude_ids:
            placeholders = ','.join('?' for _ in exclude_ids)
            clauses.append(f'id NOT IN ({placeholders})')
            params.extend(sorted(exclude_ids))
        sql = 'UPDATE conversations SET revoked = 1, state_json = NULL, state_bytes = 0 WHERE ' + ' AND '.join(clauses)
        db.execute(sql, params)

    def revoke_all(self, scope: str | None = None, *, exclude_ids: frozenset[str] = frozenset()) -> None:
        """Atomically mark active conversations in scope as revoked and clear persisted snapshots."""
        try:
            with closing(self._open()) as db, db:
                db.execute('BEGIN IMMEDIATE')
                self._apply_revoke_in_tx(db, scope, exclude_ids)
        except (sqlite3.Error, OSError):
            raise Failure(503, 'history_unavailable', 'Failed to persist conversation revocation.') from None

    def append(
        self,
        owner: str,
        body: Query,
        answer: Answer,
        *,
        state_json: str | None = None,
        revoke_scope: str | None = None,
        exclude_revoked_ids: frozenset[str] = frozenset(),
    ) -> None:
        query_json = body.model_dump_json()
        # Older archive readers accept answer extensions but strictly validate display.
        stored = answer.model_dump(mode='json', exclude={'display': {'sourcePlacement'}})
        if answer.display and answer.display.sourcePlacement != 'default':
            stored['sourcePlacement'] = answer.display.sourcePlacement
        answer_json = json.dumps(stored, ensure_ascii=False, separators=(',', ':'))
        size = len(query_json.encode('utf-8')) + len(answer_json.encode('utf-8'))
        new_state_bytes = len(state_json.encode('utf-8')) if state_json is not None else 0
        timestamp = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
        try:
            with closing(self._open()) as db, db:
                db.execute('BEGIN IMMEDIATE')
                if revoke_scope is not None:
                    self._apply_revoke_in_tx(db, revoke_scope, exclude_revoked_ids)
                existing = db.execute(
                    'SELECT owner, scope, state_bytes, revoked FROM conversations WHERE id = ?',
                    (answer.conversationId,),
                ).fetchone()
                if existing and (existing['owner'] != owner or existing['scope'] != body.scopeKey or existing['revoked']):
                    raise Failure(503, 'history_unavailable', 'History conversation ownership or revocation mismatch.')
                if db.execute(
                    'SELECT 1 FROM turns WHERE conversation_id = ? AND request_id = ?',
                    (answer.conversationId, body.requestId),
                ).fetchone():
                    return
                used_turn_bytes = db.execute('SELECT COALESCE(SUM(body_bytes), 0) FROM turns').fetchone()[0]
                used_state_bytes = db.execute('SELECT COALESCE(SUM(state_bytes), 0) FROM conversations').fetchone()[0]
                old_state_bytes = existing['state_bytes'] if existing else 0
                if used_turn_bytes + used_state_bytes + size + (new_state_bytes - old_state_bytes) > self.config.history_body_bytes:
                    raise Failure(503, 'history_full', 'History body byte capacity exceeded.')
                if not existing:
                    owned = db.execute('SELECT COUNT(*) FROM conversations WHERE owner = ?', (owner,)).fetchone()[0]
                    total = db.execute('SELECT COUNT(*) FROM conversations').fetchone()[0]
                    if owned >= self.config.history_owner_conversations or total >= self.config.history_service_conversations:
                        raise Failure(503, 'history_full', 'History conversation count limit exceeded.')
                    db.execute(
                        'INSERT INTO conversations '
                        '(id, owner, scope, title, created_at, updated_at, state_json, state_bytes, revoked) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)',
                        (
                            answer.conversationId,
                            owner,
                            body.scopeKey,
                            question_title(body.message),
                            timestamp,
                            timestamp,
                            state_json,
                            new_state_bytes,
                        ),
                    )
                sequence = db.execute(
                    'SELECT COALESCE(MAX(sequence), 0) + 1 FROM turns WHERE conversation_id = ?',
                    (answer.conversationId,),
                ).fetchone()[0]
                db.execute(
                    'INSERT INTO turns (conversation_id, sequence, request_id, query_json, answer_json, created_at, body_bytes) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?)',
                    (answer.conversationId, sequence, body.requestId, query_json, answer_json, timestamp, size),
                )
                if existing:
                    db.execute(
                        'UPDATE conversations SET updated_at = ?, state_json = ?, state_bytes = ? WHERE id = ?',
                        (timestamp, state_json, new_state_bytes, answer.conversationId),
                    )
        except (sqlite3.Error, OSError):
            raise Failure(503, 'history_unavailable', 'Failed to persist conversation history.') from None

    @staticmethod
    def _turn(row: sqlite3.Row) -> HistoryTurn:
        query = Query.model_validate_json(row['query_json'])
        stored = json.loads(row['answer_json'])
        if isinstance(stored, dict) and 'sourcePlacement' in stored and isinstance(stored.get('display'), dict):
            stored['display']['sourcePlacement'] = stored.pop('sourcePlacement')
        answer = Answer.model_validate(stored)
        return HistoryTurn(
            sequence=row['sequence'],
            message=query.message,
            pageObject=query.pageObject,
            answer=answer,
        )

    def list(
        self,
        owner: str,
        scope: str,
        offset: int,
    ) -> tuple[ConversationList, list[HistoryTurn], dict[str, PersistedConversationStatus]]:
        """Return page metadata, first turns for auth checks, and per-item persisted status in one snapshot."""
        try:
            with closing(self._open()) as db, db:
                db.execute('BEGIN')
                total = db.execute(
                    'SELECT COUNT(*) FROM conversations WHERE owner = ? AND scope = ?',
                    (owner, scope),
                ).fetchone()[0]
                rows = db.execute(
                    '''
                    SELECT c.*, t.sequence, t.query_json, t.answer_json,
                           (SELECT COUNT(*) FROM turns WHERE conversation_id = c.id) AS turn_count
                    FROM conversations c JOIN turns t ON t.conversation_id = c.id AND t.sequence = 1
                    WHERE c.owner = ? AND c.scope = ?
                    ORDER BY c.updated_at DESC, c.id DESC LIMIT ? OFFSET ?
                    ''',
                    (owner, scope, HISTORY_PAGE_SIZE, offset),
                ).fetchall()
                items = [
                    ConversationSummary(
                        conversationId=row['id'],
                        title=row['title'],
                        updatedAt=row['updated_at'],
                        turnCount=row['turn_count'],
                        resumable=False,
                    )
                    for row in rows
                ]
                statuses = {
                    row['id']: PersistedConversationStatus(
                        revoked=bool(row['revoked']),
                        turn_count=int(row['turn_count']),
                    )
                    for row in rows
                }
                return (
                    ConversationList(
                        scopeKey=scope,
                        items=items,
                        total=total,
                        hasMore=offset + len(items) < total,
                    ),
                    [self._turn(row) for row in rows],
                    statuses,
                )
        except (sqlite3.Error, OSError, ValidationError, json.JSONDecodeError):
            raise Failure(503, 'history_unavailable', 'Failed to read conversation history list.') from None

    @staticmethod
    def _owned(db: sqlite3.Connection, owner: str, cid: str, scope: str) -> sqlite3.Row:
        row = db.execute('SELECT * FROM conversations WHERE id = ? AND owner = ?', (cid, owner)).fetchone()
        if row is None:
            raise Failure(404, 'conversation_not_found', 'Conversation not found for this browser owner.')
        if row['scope'] != scope:
            raise Failure(409, 'scope_changed', 'Conversation belongs to a different scope.')
        return row

    def detail(
        self,
        owner: str,
        cid: str,
        scope: str,
        before: int | None,
    ) -> tuple[ConversationDetail, HistoryTurn, PersistedConversationStatus]:
        try:
            with closing(self._open()) as db, db:
                db.execute('BEGIN')
                row = self._owned(db, owner, cid, scope)
                turn_count = db.execute(
                    'SELECT COUNT(*) FROM turns WHERE conversation_id = ?',
                    (cid,),
                ).fetchone()[0]
                turns = db.execute(
                    '''
                    SELECT sequence, query_json, answer_json FROM turns
                    WHERE conversation_id = ? AND (? IS NULL OR sequence < ?)
                    ORDER BY sequence DESC LIMIT ?
                    ''',
                    (cid, before, before, HISTORY_PAGE_SIZE + 1),
                ).fetchall()
                has_more = len(turns) > HISTORY_PAGE_SIZE
                selected = list(reversed(turns[:HISTORY_PAGE_SIZE]))
                detail = ConversationDetail(
                    conversationId=cid,
                    scopeKey=scope,
                    title=row['title'],
                    resumable=False,
                    turns=[self._turn(turn) for turn in selected],
                    hasMore=has_more,
                    nextBefore=selected[0]['sequence'] if has_more else None,
                )
                first = db.execute(
                    'SELECT sequence, query_json, answer_json FROM turns WHERE conversation_id = ? AND sequence = 1',
                    (cid,),
                ).fetchone()
                status = PersistedConversationStatus(revoked=bool(row['revoked']), turn_count=int(turn_count))
                return detail, self._turn(first), status
        except (sqlite3.Error, OSError, ValidationError, json.JSONDecodeError):
            raise Failure(503, 'history_unavailable', 'Failed to read conversation history detail.') from None

    def resumable_info(self, owner: str, cid: str, scope: str) -> PersistedConversationStatus | None:
        try:
            with closing(self._open()) as db, db:
                db.execute('BEGIN')
                row = db.execute(
                    'SELECT revoked FROM conversations WHERE id = ? AND owner = ? AND scope = ?',
                    (cid, owner, scope),
                ).fetchone()
                if row is None:
                    return None
                turn_count = db.execute(
                    'SELECT COUNT(*) FROM turns WHERE conversation_id = ?',
                    (cid,),
                ).fetchone()[0]
                return PersistedConversationStatus(revoked=bool(row['revoked']), turn_count=int(turn_count))
        except (sqlite3.Error, OSError):
            raise Failure(503, 'history_unavailable', 'Failed to read conversation status.') from None

    def load_resume_context(
        self,
        owner: str,
        cid: str,
        scope: str,
        *,
        recent_limit: int = 6,
    ) -> ResumeContext | None:
        """Load persisted snapshot, exact request IDs, and recent turns for resuming an owner-scoped conversation."""
        try:
            with closing(self._open()) as db, db:
                db.execute('BEGIN')
                row = db.execute(
                    'SELECT state_json, revoked FROM conversations WHERE id = ? AND owner = ? AND scope = ?',
                    (cid, owner, scope),
                ).fetchone()
                if row is None or row['revoked']:
                    return None
                req_rows = db.execute(
                    'SELECT request_id FROM turns WHERE conversation_id = ?',
                    (cid,),
                ).fetchall()
                existing_request_ids = frozenset(r['request_id'] for r in req_rows)
                recent_rows = db.execute(
                    '''
                    SELECT sequence, query_json, answer_json FROM turns
                    WHERE conversation_id = ?
                    ORDER BY sequence DESC LIMIT ?
                    ''',
                    (cid, recent_limit),
                ).fetchall()
                recent_turns = [self._turn(r) for r in reversed(recent_rows)]
                return ResumeContext(
                    state_json=row['state_json'],
                    turn_count=len(existing_request_ids),
                    existing_request_ids=existing_request_ids,
                    recent_turns=recent_turns,
                )
        except (sqlite3.Error, OSError, ValidationError, json.JSONDecodeError):
            raise Failure(503, 'history_unavailable', 'Failed to load conversation state for resume.') from None

    def delete(self, owner: str, cid: str, scope: str) -> None:
        try:
            with closing(self._open()) as db, db:
                db.execute('BEGIN IMMEDIATE')
                self._owned(db, owner, cid, scope)
                db.execute('DELETE FROM conversations WHERE id = ? AND owner = ?', (cid, owner))
        except (sqlite3.Error, OSError):
            raise Failure(503, 'history_unavailable', 'Failed to delete conversation history.') from None
