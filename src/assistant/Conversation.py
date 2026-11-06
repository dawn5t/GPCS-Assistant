"""Single-process bounded sessions and idempotent in-flight tasks."""
import asyncio
from dataclasses import dataclass, field
from collections.abc import Awaitable, Callable
from typing import Literal, NotRequired, TypedDict
from assistant.Contracts import Answer, Query
from assistant.Settings import Settings
from uuid import uuid4
from assistant.Access import Failure

class SessionObject(TypedDict):
    type: Literal['part','experiment','sample']
    id: str
    name: NotRequired[str]
    experimentId: NotRequired[str]
    sampleId: NotRequired[str]

@dataclass
class Session:
    owner: str
    scope: str
    touched: float
    turns: dict[str, tuple[str, asyncio.Task[Answer]]] = field(default_factory=dict)
    expired: set[str] = field(default_factory=set)
    candidates: dict[str, SessionObject] = field(default_factory=dict)
    current: SessionObject | None = None
    page: SessionObject | None = None
    busy: bool = False

class Conversations:
    def __init__(self, config: Settings, clock: Callable[[], float]) -> None:
        self.config, self.clock = config, clock
        self.sessions: dict[str, Session] = {}
        self.initial: dict[tuple[str,str,str],str] = {}

    def revoke_all(self) -> None:
        # Shared upstream authorization applies to the whole fixed dataset.
        self.sessions.clear()
        self.initial.clear()

    async def run(self, owner: str, body: Query, execute: Callable[[Query,str,Session],Awaitable[Answer]], verify_cached: Callable[[Answer],Awaitable[None]]) -> Answer:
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
                raise Failure(409,'conversation_expired','会话已过期，请重新提问。')
        else:
            owned = [(i,s) for i,s in self.sessions.items() if s.owner==owner]
            if len(owned)>=self.config.owner_sessions:
                idle = [(i,s) for i,s in owned if not s.busy]
                if not idle:
                    raise Failure(429,'session_limit','浏览器活动会话已满。')
                del self.sessions[min(idle,key=lambda pair:pair[1].touched)[0]]
            if len(self.sessions)>=self.config.service_sessions:
                raise Failure(429,'service_busy','服务活动会话已满。')
            cid = str(uuid4())
            s = self.sessions[cid] = Session(owner,body.scopeKey,now)
            self.initial[key] = cid
        fingerprint = body.model_dump_json(exclude={'conversationId'})
        if body.requestId in s.expired:
            raise Failure(409,'request_expired','旧请求结果已回收，请重新提问。')
        if body.requestId in s.turns:
            previous, task = s.turns[body.requestId]
            if previous != fingerprint:
                raise Failure(409,'request_conflict','请求编号已用于不同内容。')
            answer = await asyncio.shield(task)
            if self.sessions.get(cid) is not s:
                raise Failure(409,'conversation_expired','会话授权已经失效。')
            await verify_cached(answer)
            return answer
        if s.busy:
            raise Failure(409,'turn_in_progress','上一轮正在处理。')
        if len(s.turns)+len(s.expired)>=self.config.conversation_turns:
            raise Failure(409,'conversation_limit','请开始新会话。')
        s.busy = True
        async def work() -> Answer:
            try:
                async with asyncio.timeout(self.config.turn_timeout_seconds):
                    return await execute(body,cid,s)
            except TimeoutError:
                raise Failure(504,'query_timeout','本轮检索超时。') from None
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
            raise Failure(409,'conversation_expired','会话授权已经失效。')
        return answer
