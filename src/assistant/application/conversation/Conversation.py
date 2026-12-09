"""
Single-process bounded sessions, idempotent in-flight tasks, and v2 SQLite resume.

Re-exports pure session-state models from SessionState for caller compatibility.
"""

import asyncio
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass, field, replace
from uuid import uuid4

from assistant.application.conversation.Reply import ReplyOptions, reply_options
from assistant.application.conversation.SessionState import (
    ActiveTask,
    CandidateDigest,
    PendingChoice,
    PendingClarification,
    PendingQuery,
    QueryState,
    TurnDigest,
    TurnStatus,
    deserialize_query_state,
    rebuild_query_state_from_turns,
    serialize_query_state,
)
from assistant.application.query.QueryPlan import PlanUnverified, SessionObject
from assistant.contracts.Contracts import Answer, Notice, Query
from assistant.contracts.Failure import Failure
from assistant.i18n.Catalog import Language, text
from assistant.infrastructure.History import History, PersistedConversationStatus
from assistant.Settings import Settings

__all__ = [
    'ActiveTask',
    'CandidateDigest',
    'Conversations',
    'PendingChoice',
    'PendingClarification',
    'PendingQuery',
    'QueryState',
    'Session',
    'TurnDigest',
    'TurnStatus',
]


@dataclass
class Session:
    owner: str
    scope: str
    touched: float
    turns: dict[str, tuple[str, asyncio.Task[Answer]]] = field(default_factory=dict)
    expired: set[str] = field(default_factory=set)
    busy: bool = False
    query: QueryState = field(default_factory=QueryState)


class Conversations:
    def __init__(self, config: Settings, clock: Callable[[], float], history: History) -> None:
        self.config, self.clock, self.history = config, clock, history
        self.sessions: dict[str, Session] = {}
        self.initial: dict[tuple[str, str, str], str] = {}
        self.authorization_epoch: int = 0
        self._db_revoke_pending: bool = False
        self._post_revoke_cids: set[str] = set()

    def reply_language(self, owner: str | None, body: Query) -> Language:
        session = self.sessions.get(body.conversationId) if body.conversationId else None
        if session and session.owner == owner and session.scope == body.scopeKey:
            query = session.query
            if body.selection and query.pending and body.selection.candidateId in query.pending.candidates:
                return query.pending.reply.language
            if body.pageCursor and query.pending_page and body.pageCursor == query.pending_page.token:
                return query.pending_page.reply.language
        return reply_options(body.message, body.locale).language

    def flush_pending_revoke(self) -> bool:
        if not self._db_revoke_pending:
            return True
        try:
            self.history.revoke_all(self.config.scope_key, exclude_ids=frozenset(self._post_revoke_cids))
        except Failure:
            return False
        self._db_revoke_pending = False
        self._post_revoke_cids.clear()
        return True

    def revoke_all(self) -> None:
        # Every in-flight historical read must observe a concurrent revocation.
        self.authorization_epoch += 1
        self.sessions.clear()
        self.initial.clear()
        self._post_revoke_cids.clear()
        try:
            self.history.revoke_all(self.config.scope_key)
            self._db_revoke_pending = False
        except Failure:
            # Never block in-memory revocation on a transient SQLite lock;
            # keep denying pre-revoke resume until the DB flush commits.
            self._db_revoke_pending = True

    def verify_authorization(self, expected_epoch: int) -> None:
        if self.authorization_epoch != expected_epoch:
            raise Failure(403, 'forbidden', 'Upstream authorization was revoked while reading.')

    def resumable(
        self,
        owner: str,
        cid: str,
        scope: str,
        *,
        persisted: PersistedConversationStatus | None = None,
    ) -> bool:
        session = self.sessions.get(cid)
        if (
            session
            and session.owner == owner
            and session.scope == scope
            and (session.busy or self.clock() - session.touched < self.config.session_ttl)
        ):
            # RAM session is authoritative while live; never fall through to SQLite.
            return len(session.turns) + len(session.expired) < self.config.conversation_turns
        if self.config.query_orchestrator_mode != 'v2':
            return False
        if self._db_revoke_pending:
            was_post_revoke = cid in self._post_revoke_cids
            flushed = self.flush_pending_revoke()
            if not flushed and not was_post_revoke:
                return False
            if flushed and persisted is not None and not was_post_revoke:
                return False
        status = persisted
        if status is None:
            try:
                status = self.history.resumable_info(owner, cid, scope)
            except Failure:
                return False
        return bool(status is not None and not status.revoked and status.turn_count < self.config.conversation_turns)

    def delete(self, owner: str, cid: str, scope: str) -> None:
        session = self.sessions.get(cid)
        if session and session.owner == owner and session.scope == scope and session.busy:
            raise Failure(
                409,
                'turn_in_progress',
                'Cannot delete a conversation while a turn is in progress.',
                message_key='turn_in_progress_delete',
            )
        self.history.delete(owner, cid, scope)
        self.sessions.pop(cid, None)
        self._post_revoke_cids.discard(cid)
        self.initial = {key: value for key, value in self.initial.items() if value != cid}

    def _evict_for_capacity(self, owner: str) -> None:
        owned = [(i, s) for i, s in self.sessions.items() if s.owner == owner]
        if len(owned) >= self.config.owner_sessions:
            idle = [(i, s) for i, s in owned if not s.busy]
            if not idle:
                raise Failure(429, 'session_limit', 'Browser active conversation limit reached.')
            del self.sessions[min(idle, key=lambda pair: pair[1].touched)[0]]
        if len(self.sessions) >= self.config.service_sessions:
            raise Failure(429, 'service_busy', 'Service active conversation limit reached.')

    async def run(
        self,
        owner: str,
        body: Query,
        execute: Callable[[Query, str, QueryState], Awaitable[Answer]],
        verify_cached: Callable[[Answer | None], Awaitable[None]],
    ) -> Answer:
        now = self.clock()
        for cid, s in list(self.sessions.items()):
            if not s.busy and now - s.touched >= self.config.session_ttl:
                del self.sessions[cid]
        self.initial = {k: v for k, v in self.initial.items() if v in self.sessions}
        key = (owner, body.scopeKey, body.requestId)
        cid = body.conversationId or self.initial.get(key)
        is_new_conversation = False
        if cid:
            s = self.sessions.get(cid)
            if s is not None and (s.owner != owner or s.scope != body.scopeKey):
                raise Failure(409, 'conversation_expired', 'Conversation is missing, expired, or does not match owner/scope.')
            if s is None:
                if self.config.query_orchestrator_mode != 'v2':
                    raise Failure(409, 'conversation_expired', 'Conversation is missing, expired, or does not match owner/scope.')
                if self._db_revoke_pending:
                    was_post_revoke = cid in self._post_revoke_cids
                    if not self.flush_pending_revoke() and not was_post_revoke:
                        raise Failure(409, 'conversation_expired', 'Conversation session was revoked.')
                ctx = self.history.load_resume_context(owner, cid, body.scopeKey)
                if ctx is None:
                    raise Failure(409, 'conversation_expired', 'Conversation is missing, expired, or does not match owner/scope.')
                # Validate restored requestId, turn cap, and stale pageCursor before evicting live sessions.
                if body.requestId in ctx.existing_request_ids:
                    raise Failure(409, 'request_expired', 'Cached turn result has been evicted.')
                if ctx.turn_count >= self.config.conversation_turns:
                    raise Failure(409, 'conversation_limit', 'Conversation turn limit reached.')
                if body.pageCursor:
                    raise Failure(409, 'page_expired', 'Pagination cursor does not match active state.')
                restored_query = (
                    deserialize_query_state(ctx.state_json)
                    if ctx.state_json is not None
                    else None
                )
                if restored_query is None:
                    restored_query = rebuild_query_state_from_turns(ctx.recent_turns)
                self._evict_for_capacity(owner)
                s = self.sessions[cid] = Session(
                    owner,
                    body.scopeKey,
                    now,
                    expired=set(ctx.existing_request_ids),
                    query=restored_query,
                )
        else:
            self._evict_for_capacity(owner)
            cid = str(uuid4())
            s = self.sessions[cid] = Session(owner, body.scopeKey, now)
            self.initial[key] = cid
            is_new_conversation = True
        fingerprint = body.model_dump_json(exclude={'conversationId'})
        if body.requestId in s.expired:
            raise Failure(409, 'request_expired', 'Cached turn result has been evicted.')
        if body.requestId in s.turns:
            previous, task = s.turns[body.requestId]
            if previous != fingerprint:
                raise Failure(409, 'request_conflict', 'Request ID was already used with a different payload.')
            try:
                answer = await asyncio.shield(task)
            except Failure as exc:
                if exc.status in (401, 403):
                    raise
                if self.sessions.get(cid) is not s:
                    raise Failure(409, 'conversation_expired', 'Conversation session was revoked.') from None
                await verify_cached(None)
                if self.sessions.get(cid) is not s:
                    raise Failure(409, 'conversation_expired', 'Conversation session was revoked.') from None
                raise
            if self.sessions.get(cid) is not s:
                raise Failure(409, 'conversation_expired', 'Conversation session was revoked.')
            await verify_cached(answer)
            if self.sessions.get(cid) is not s:
                raise Failure(409, 'conversation_expired', 'Conversation session was revoked.')
            return answer
        if s.busy:
            raise Failure(409, 'turn_in_progress', 'Previous turn is still in progress.')
        if len(s.turns) + len(s.expired) >= self.config.conversation_turns:
            raise Failure(409, 'conversation_limit', 'Conversation turn limit reached.')
        s.busy = True
        epoch = self.authorization_epoch

        async def work() -> Answer:
            proposed = deepcopy(s.query)
            try:
                # Copy only query data. The active turn, idempotence state and
                # history stay owned by the live session.
                try:
                    async with asyncio.timeout(self.config.turn_timeout_seconds):
                        answer = await execute(body, cid, proposed)
                except TimeoutError:
                    raise Failure(504, 'query_timeout', 'Turn execution timed out.') from None
                if self.sessions.get(cid) is not s:
                    raise Failure(409, 'conversation_expired', 'Conversation session was revoked.')
                self.verify_authorization(epoch)
                proposed.attempting_plan = None
                proposed.attempting_task = None
                if proposed.failed_request is None:
                    proposed.failed_draft = None
                s.query = proposed
                state_json = (
                    serialize_query_state(proposed, max_bytes=self.config.history_state_bytes)
                    if self.config.query_orchestrator_mode == 'v2'
                    else None
                )
                pending_revoke = self._db_revoke_pending
                exclude_ids = frozenset(self._post_revoke_cids | ({cid} if is_new_conversation else set()))
                try:
                    self.history.append(
                        owner,
                        body,
                        answer,
                        state_json=state_json,
                        revoke_scope=self.config.scope_key if pending_revoke else None,
                        exclude_revoked_ids=exclude_ids if pending_revoke else frozenset(),
                    )
                    if pending_revoke:
                        self._db_revoke_pending = False
                        self._post_revoke_cids.clear()
                except Failure as exc:
                    if is_new_conversation and self._db_revoke_pending:
                        self._post_revoke_cids.add(cid)
                    answer.notices.append(
                        Notice(
                            code='history_not_saved',
                            text=text(answer.answerLanguage, 'history_not_saved')
                            + (text(answer.answerLanguage, 'history_full') if exc.code == 'history_full' else ''),
                        )
                    )
                return answer
            except Failure as exc:
                # The browser waiter can be cancelled while this shielded task continues.
                if exc.status in (401, 403):
                    self.revoke_all()
                elif exc.code in ('query_timeout', 'gpcs_unavailable', 'model_unavailable', 'plan_unverified'):
                    self.verify_authorization(epoch)
                    if self.sessions.get(cid) is s:
                        s.query.failed_request = body
                        s.query.failed_plan = proposed.attempting_plan
                        s.query.failed_draft = exc.draft if isinstance(exc, PlanUnverified) else None
                        if self.config.query_orchestrator_mode == 'v2':
                            if proposed.attempting_task is not None:
                                s.query.active_task = replace(proposed.attempting_task, status='failed')
                            elif (
                                s.query.active_task is None
                                or s.query.active_task.status not in ('awaiting_slot', 'awaiting_candidate')
                            ):
                                origin_page: SessionObject | None = (
                                    {'type': body.pageObject.type, 'id': body.pageObject.id}
                                    if body.pageObject is not None
                                    else None
                                )
                                s.query.active_task = ActiveTask(
                                    status='failed',
                                    base_call=None,
                                    origin_page=origin_page,
                                    origin_question=body.message[:2000],
                                )
                        exc.retry_conversation = cid
                elif (
                    exc.code in ('source_changed', 'search_changed')
                    and body.pageCursor
                    and s.query.pending_page
                    and body.pageCursor == s.query.pending_page.token
                ):
                    s.query.pending_page = None
                raise
            finally:
                s.busy = False
                s.touched = self.clock()

        task = asyncio.create_task(work())
        s.turns[body.requestId] = (fingerprint, task)
        while len(s.turns) > self.config.history_limit:
            old = next(iter(s.turns))
            del s.turns[old]
            s.expired.add(old)
        answer = await asyncio.shield(task)
        if self.sessions.get(cid) is not s:
            raise Failure(409, 'conversation_expired', 'Conversation session was revoked.')
        return answer
