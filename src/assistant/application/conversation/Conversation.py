"""Single-process bounded sessions and idempotent in-flight tasks."""
import asyncio
from copy import deepcopy
from dataclasses import dataclass, field, replace
from collections.abc import Awaitable, Callable
from typing import Literal
from assistant.contracts.Contracts import Answer, Notice, Query
from assistant.infrastructure.History import History
from assistant.application.query.AgentProtocol import TerminalCall
from assistant.application.query.QueryPlan import DataIntent
from assistant.Settings import Settings
from assistant.application.query.QueryPlan import MissingSlot, PlannedQuery, PlanUnverified, QueryPlan, SessionObject, Target, TargetKind, UnverifiedDraft
from assistant.application.query.Associations import AssociationState
from assistant.application.query.AssociationSummary import SummaryState
from assistant.application.query.Pagination import SearchPageState
from assistant.application.conversation.Reply import ReplyOptions, reply_options
from assistant.i18n.Catalog import Language, text
from uuid import uuid4
from assistant.contracts.Failure import Failure

@dataclass
class PendingChoice:
    question: str
    intent: DataIntent
    candidates: dict[str, SessionObject]
    reply: ReplyOptions = field(default_factory=ReplyOptions)
    plan: QueryPlan | None = None
    scopes: dict[str, Literal['page', 'previous']] = field(default_factory=dict)
    method_directory: bool = False
    terminal_call: TerminalCall | None = None

@dataclass
class PendingQuery:
    token: str
    plan: QueryPlan
    reply: ReplyOptions
    kind: Literal['experiment_search', 'part_experiments', 'fields', 'method_search']
    state: SearchPageState | AssociationState | SummaryState | None = None
    query_id: str = ''
    generation: str | None = None



@dataclass(frozen=True)
class PendingClarification:
    question: str
    missing: MissingSlot
    target: TargetKind | None = None
    page: SessionObject | None = None
    plan: QueryPlan | None = None
    previous: SessionObject | None = None
    revision_base: PlannedQuery | None = None
    condition_field: str | None = None
    failed_target: Target | Literal['ambiguous'] | None = None
    condition_options: tuple[str, str] | None = None


@dataclass
class AssociationTurn:
    part_id: str
    tool: Literal['part_experiments', 'measurements']


TurnStatus = Literal['answer', 'empty', 'partial', 'sources_only', 'clarification', 'unsupported', 'failed']


@dataclass(frozen=True)
class CandidateDigest:
    candidate_id: str
    entity_type: TargetKind
    entity_id: str
    name: str
    experiment_id: str | None = None
    sample_id: str | None = None
    reference_scope: Literal['page', 'previous'] | None = None


@dataclass(frozen=True)
class ActiveTask:
    status: Literal['awaiting_slot', 'awaiting_candidate', 'executed', 'failed']
    base_call: TerminalCall | None
    bound_target: SessionObject | None = None
    missing_slots: tuple[MissingSlot, ...] = ()
    missing_target: TargetKind | None = None
    condition_field: str | None = None
    condition_options: tuple[str, ...] = ()
    origin_page: SessionObject | None = None
    origin_question: str = ''
    requested_field_map: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class TurnDigest:
    turn: int
    user_message: str
    page_object: SessionObject | None
    status: TurnStatus
    tool: str | None
    summary_hint: str
    verified_entities: tuple[SessionObject, ...] = ()
    offered_candidates: tuple[CandidateDigest, ...] = ()


@dataclass
class QueryState:
    pending: PendingChoice | None = None
    related: list[SessionObject] = field(default_factory=list)
    current: SessionObject | None = None
    page: SessionObject | None = None
    pending_page: PendingQuery | None = None
    clarification: PendingClarification | None = None
    last_query: PlannedQuery | None = None
    failed_request: Query | None = None
    failed_plan: PlannedQuery | None = None
    failed_draft: UnverifiedDraft | None = None
    attempting_plan: PlannedQuery | None = None
    association_turns: list[AssociationTurn] = field(default_factory=list)
    active_task: ActiveTask | None = None
    last_executed_task: ActiveTask | None = None
    recent_turns: list[TurnDigest] = field(default_factory=list)
    attempting_task: ActiveTask | None = None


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
        self.initial: dict[tuple[str,str,str],str] = {}
        self.authorization_epoch: int = 0

    def reply_language(self, owner: str | None, body: Query) -> Language:
        session = self.sessions.get(body.conversationId) if body.conversationId else None
        if session and session.owner == owner and session.scope == body.scopeKey:
            query = session.query
            if body.selection and query.pending and body.selection.candidateId in query.pending.candidates:
                return query.pending.reply.language
            if body.pageCursor and query.pending_page and body.pageCursor == query.pending_page.token:
                return query.pending_page.reply.language
        return reply_options(body.message, body.locale).language

    def revoke_all(self) -> None:
        # Every in-flight historical read must observe a concurrent revocation.
        self.authorization_epoch += 1
        self.sessions.clear()
        self.initial.clear()

    def verify_authorization(self, expected_epoch: int) -> None:
        if self.authorization_epoch != expected_epoch:
            raise Failure(403, 'forbidden', 'Upstream authorization was revoked while reading.')

    def resumable(self, owner: str, cid: str, scope: str) -> bool:
        session = self.sessions.get(cid)
        return bool(session and session.owner == owner and session.scope == scope
                    and (session.busy or self.clock() - session.touched < self.config.session_ttl))

    def delete(self, owner: str, cid: str, scope: str) -> None:
        session = self.sessions.get(cid)
        if session and session.owner == owner and session.scope == scope and session.busy:
            raise Failure(409, 'turn_in_progress', 'Cannot delete a conversation while a turn is in progress.',
                          message_key='turn_in_progress_delete')
        self.history.delete(owner, cid, scope)
        self.sessions.pop(cid, None)
        self.initial = {key: value for key, value in self.initial.items() if value != cid}

    async def run(self, owner: str, body: Query, execute: Callable[[Query,str,QueryState],Awaitable[Answer]], verify_cached: Callable[[Answer | None],Awaitable[None]]) -> Answer:
        now = self.clock()
        for cid,s in list(self.sessions.items()):
            if not s.busy and now-s.touched >= self.config.session_ttl:
                del self.sessions[cid]
        self.initial = {k:v for k,v in self.initial.items() if v in self.sessions}
        key = (owner,body.scopeKey,body.requestId)
        cid = body.conversationId or self.initial.get(key)
        if cid:
            s = self.sessions.get(cid)
            if not s or s.owner!=owner or s.scope!=body.scopeKey:
                raise Failure(409, 'conversation_expired', 'Conversation is missing, expired, or does not match owner/scope.')
        else:
            owned = [(i,s) for i,s in self.sessions.items() if s.owner==owner]
            if len(owned)>=self.config.owner_sessions:
                idle = [(i,s) for i,s in owned if not s.busy]
                if not idle:
                    raise Failure(429, 'session_limit', 'Browser active conversation limit reached.')
                del self.sessions[min(idle,key=lambda pair:pair[1].touched)[0]]
            if len(self.sessions)>=self.config.service_sessions:
                raise Failure(429, 'service_busy', 'Service active conversation limit reached.')
            cid = str(uuid4())
            s = self.sessions[cid] = Session(owner,body.scopeKey,now)
            self.initial[key] = cid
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
        if len(s.turns)+len(s.expired)>=self.config.conversation_turns:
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
                        answer = await execute(body,cid,proposed)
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
                try:
                    self.history.append(owner, body, answer)
                except Failure as exc:
                    answer.notices.append(Notice(code='history_not_saved',
                        text=text(answer.answerLanguage, 'history_not_saved') + (text(answer.answerLanguage, 'history_full') if exc.code == 'history_full' else '')))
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
                            elif (s.query.active_task is None
                                  or s.query.active_task.status not in ('awaiting_slot', 'awaiting_candidate')):
                                origin_page: SessionObject | None = (
                                    {'type': body.pageObject.type, 'id': body.pageObject.id}
                                    if body.pageObject is not None else None
                                )
                                s.query.active_task = ActiveTask(
                                    status='failed',
                                    base_call=None,
                                    origin_page=origin_page,
                                    origin_question=body.message[:2000],
                                )
                        exc.retry_conversation = cid
                elif (exc.code in ('source_changed', 'search_changed') and body.pageCursor
                      and s.query.pending_page and body.pageCursor == s.query.pending_page.token):
                    s.query.pending_page = None
                raise
            finally:
                s.busy=False
                s.touched=self.clock()
        task=asyncio.create_task(work())
        s.turns[body.requestId]=(fingerprint,task)
        while len(s.turns)>self.config.history_limit:
            old=next(iter(s.turns))
            del s.turns[old]
            s.expired.add(old)
        answer = await asyncio.shield(task)
        if self.sessions.get(cid) is not s:
            raise Failure(409, 'conversation_expired', 'Conversation session was revoked.')
        return answer
