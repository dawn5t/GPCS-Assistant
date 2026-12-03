"""Local SQLite archive; each completed answer is one atomic, owner-scoped write."""
from contextlib import closing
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


def question_title(message: str) -> str:
    text = re.sub(r'<[^>]*>', '', message)
    text = re.sub(r'!?\[([^\]]*)\]\([^)]*\)', r'\1', text)
    text = re.sub(r'[`*_#>|~]', '', text)
    return ' '.join(text.split())[:80] or '新会话'


class History:
    def __init__(self, config: Settings) -> None:
        self.config = config

    def _open(self) -> sqlite3.Connection:
        # Only administrator configuration chooses the path; cookies are SQL values.
        self.config.history_path.parent.mkdir(parents=True, exist_ok=True)
        # Single-worker HTTP must remain schedulable when another process holds the file lock.
        db = sqlite3.connect(self.config.history_path, timeout=0)
        try:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA foreign_keys = ON')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, scope TEXT NOT NULL,
                    title TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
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
            return db
        except BaseException:
            db.close()
            raise

    def append(self, owner: str, body: Query, answer: Answer) -> None:
        query_json = body.model_dump_json()
        # Older archive readers accept answer extensions but strictly validate display.
        stored = answer.model_dump(mode='json', exclude={'display': {'sourcePlacement'}})
        if answer.display and answer.display.sourcePlacement != 'default':
            stored['sourcePlacement'] = answer.display.sourcePlacement
        answer_json = json.dumps(stored, ensure_ascii=False, separators=(',', ':'))
        size = len(query_json.encode('utf-8')) + len(answer_json.encode('utf-8'))
        timestamp = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
        try:
            with closing(self._open()) as db, db:
                db.execute('BEGIN IMMEDIATE')
                existing = db.execute('SELECT owner, scope FROM conversations WHERE id = ?',
                                      (answer.conversationId,)).fetchone()
                if existing and (existing['owner'] != owner or existing['scope'] != body.scopeKey):
                    raise Failure(503, 'history_unavailable', 'History conversation ownership mismatch.')
                if db.execute('SELECT 1 FROM turns WHERE conversation_id = ? AND request_id = ?',
                              (answer.conversationId, body.requestId)).fetchone():
                    return
                used_bytes = db.execute('SELECT COALESCE(SUM(body_bytes), 0) FROM turns').fetchone()[0]
                if used_bytes + size > self.config.history_body_bytes:
                    raise Failure(503, 'history_full', 'History body byte capacity exceeded.')
                if not existing:
                    owned = db.execute('SELECT COUNT(*) FROM conversations WHERE owner = ?', (owner,)).fetchone()[0]
                    total = db.execute('SELECT COUNT(*) FROM conversations').fetchone()[0]
                    if owned >= self.config.history_owner_conversations or total >= self.config.history_service_conversations:
                        raise Failure(503, 'history_full', 'History conversation count limit exceeded.')
                    db.execute('INSERT INTO conversations VALUES (?, ?, ?, ?, ?, ?)', (
                        answer.conversationId, owner, body.scopeKey, question_title(body.message),
                        timestamp, timestamp,
                    ))
                sequence = db.execute('SELECT COALESCE(MAX(sequence), 0) + 1 FROM turns WHERE conversation_id = ?',
                                      (answer.conversationId,)).fetchone()[0]
                db.execute('INSERT INTO turns VALUES (?, ?, ?, ?, ?, ?, ?)', (
                    answer.conversationId, sequence, body.requestId, query_json, answer_json, timestamp, size,
                ))
                db.execute('UPDATE conversations SET updated_at = ? WHERE id = ?',
                           (timestamp, answer.conversationId))
        except (sqlite3.Error, OSError):
            raise Failure(503, 'history_unavailable', 'Failed to persist conversation history.') from None

    @staticmethod
    def _turn(row: sqlite3.Row) -> HistoryTurn:
        query = Query.model_validate_json(row['query_json'])
        stored = json.loads(row['answer_json'])
        if isinstance(stored, dict) and 'sourcePlacement' in stored and isinstance(stored.get('display'), dict):
            stored['display']['sourcePlacement'] = stored.pop('sourcePlacement')
        answer = Answer.model_validate(stored)
        return HistoryTurn(sequence=row['sequence'], message=query.message, pageObject=query.pageObject,
                           answer=answer)

    def list(self, owner: str, scope: str, offset: int) -> tuple[ConversationList, list[HistoryTurn]]:
        """Return page metadata and the first turns whose entities protect its titles."""
        try:
            with closing(self._open()) as db, db:
                db.execute('BEGIN')
                total = db.execute('SELECT COUNT(*) FROM conversations WHERE owner = ? AND scope = ?',
                                   (owner, scope)).fetchone()[0]
                rows = db.execute('''
                    SELECT c.*, t.sequence, t.query_json, t.answer_json,
                           (SELECT COUNT(*) FROM turns WHERE conversation_id = c.id) AS turn_count
                    FROM conversations c JOIN turns t ON t.conversation_id = c.id AND t.sequence = 1
                    WHERE c.owner = ? AND c.scope = ?
                    ORDER BY c.updated_at DESC, c.id DESC LIMIT ? OFFSET ?
                ''', (owner, scope, HISTORY_PAGE_SIZE, offset)).fetchall()
                items = [ConversationSummary(conversationId=row['id'], title=row['title'],
                            updatedAt=row['updated_at'], turnCount=row['turn_count'], resumable=False)
                         for row in rows]
                return (ConversationList(scopeKey=scope, items=items, total=total,
                                         hasMore=offset + len(items) < total),
                        [self._turn(row) for row in rows])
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

    def detail(self, owner: str, cid: str, scope: str, before: int | None) -> tuple[ConversationDetail, HistoryTurn]:
        try:
            with closing(self._open()) as db, db:
                db.execute('BEGIN')
                row = self._owned(db, owner, cid, scope)
                turns = db.execute('''
                    SELECT sequence, query_json, answer_json FROM turns
                    WHERE conversation_id = ? AND (? IS NULL OR sequence < ?)
                    ORDER BY sequence DESC LIMIT ?
                ''', (cid, before, before, HISTORY_PAGE_SIZE + 1)).fetchall()
                has_more = len(turns) > HISTORY_PAGE_SIZE
                selected = list(reversed(turns[:HISTORY_PAGE_SIZE]))
                detail = ConversationDetail(conversationId=cid, scopeKey=scope, title=row['title'],
                    resumable=False, turns=[self._turn(turn) for turn in selected], hasMore=has_more,
                    nextBefore=selected[0]['sequence'] if has_more else None)
                first = db.execute('SELECT sequence, query_json, answer_json FROM turns WHERE conversation_id = ? AND sequence = 1', (cid,)).fetchone()
                return detail, self._turn(first)
        except (sqlite3.Error, OSError, ValidationError, json.JSONDecodeError):
            raise Failure(503, 'history_unavailable', 'Failed to read conversation history detail.') from None

    def delete(self, owner: str, cid: str, scope: str) -> None:
        try:
            with closing(self._open()) as db, db:
                db.execute('BEGIN IMMEDIATE')
                self._owned(db, owner, cid, scope)
                db.execute('DELETE FROM conversations WHERE id = ? AND owner = ?', (cid, owner))
        except (sqlite3.Error, OSError):
            raise Failure(503, 'history_unavailable', 'Failed to delete conversation history.') from None
