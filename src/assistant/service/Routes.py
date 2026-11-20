"""HTTP entry points; trusted scope never comes from browser headers."""
import logging
from time import perf_counter
from uuid import uuid4
from fastapi import Request, Query as QueryParam
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from assistant.contracts.Contracts import (
    Query, Answer, ObjectRef, ConversationList, ConversationDetail, HistoryTurn, DeletedConversation,
)
from assistant.application.Access import authorize, capabilities
from assistant.contracts.Failure import Failure
from assistant.infrastructure.GPCSClient import GPCS
from assistant.application.Conversation import Session
from assistant.application.Reply import reply_options, error_message
from typing import Literal

logger = logging.getLogger('uvicorn.error')


def register_routes(app, config, assistant, conversations, history, *, gpcs_transport=None):
    @app.middleware('http')
    async def envelope(request, call_next):
        request_id, started = str(uuid4()), perf_counter()
        response = await call_next(request)
        response.headers['X-Request-ID'] = request_id
        response.headers['Cache-Control'] = 'no-store'
        logger.info('request_completed request_id=%s status=%s duration_ms=%.3f', request_id, response.status_code, (perf_counter()-started)*1000)
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        raw = exc.body if isinstance(exc.body, dict) else {}
        locale = raw.get('locale') if raw else request.query_params.get('locale')
        language = reply_options(str(raw.get('message', '')), locale if locale in ('zh', 'en') else None).language
        return JSONResponse(status_code=422, content={'requestId': str(uuid4()), 'code':'invalid_request','message':error_message('invalid_request', '请求字段无效。', language)})

    @app.get('/assistant/capabilities')
    async def get_capabilities(request: Request, locale: Literal['zh', 'en'] = 'zh'):
        state = capabilities(config)
        if state.scopeKey is None and locale == 'en':
            state.scopeLabel = 'Readable scope not confirmed'
        if state.available:
            try:
                epoch = conversations.authorization_epoch
                await GPCS(config, gpcs_transport, assistant.gpcs_semaphore).probe()
                conversations.verify_authorization(epoch)
            except Failure as exc:
                if exc.status in (401, 403):
                    conversations.revoke_all()
                    return JSONResponse(status_code=exc.status, content={'requestId':None,'code':exc.code,'message':error_message(exc.code, exc.message, locale)})
                state.available = False
                state.recordTypes = []
                state.reasonCode = 'gpcs_unavailable'
        response = JSONResponse(state.model_dump())
        owner = request.cookies.get('gpcs_assistant_browser') or str(uuid4())
        response.set_cookie('gpcs_assistant_browser', owner, max_age=365 * 24 * 60 * 60,
                            httponly=True, samesite='lax', secure=config.cookie_secure)
        return response

    def history_owner(request: Request, scope: str) -> str:
        authorize(config, scope)
        owner = request.cookies.get('gpcs_assistant_browser')
        if not owner:
            raise Failure(404, 'conversation_not_found', '未找到本浏览器的历史会话。')
        return owner

    def history_gpcs() -> GPCS:
        return GPCS(config, gpcs_transport, assistant.gpcs_semaphore,
                    http_limit=config.history_http_limit, timeout_seconds=config.history_timeout_seconds)

    async def verify_answers(gpcs: GPCS, answers: list[Answer], page_objects: list[ObjectRef], *,
                             recheck_candidate_names: bool = False) -> None:
        entities: set[tuple[str, str]] = {(page.type, page.id) for page in page_objects}
        candidate_names: dict[tuple[str, str], str] = {}
        for answer in answers:
            entities.update((source.entityType, source.entityId) for source in answer.sources)
            for candidate in answer.candidates:
                if candidate.type == 'sample':
                    if candidate.experimentId is None:
                        raise Failure(502, 'upstream_invalid', '样本候选缺少实验编号。')
                    entities.add(('experiment', candidate.experimentId))
                else:
                    entity = (candidate.type, candidate.id)
                    entities.add(entity)
                    if recheck_candidate_names:
                        candidate_names[entity] = candidate.name
        for kind, identity in sorted(entities):
            name = candidate_names.get((kind, identity))
            try:
                await gpcs.detail(kind, identity, expected_name=name, target_detail=name is not None)
            except Failure as exc:
                if exc.code == 'object_not_found':
                    raise Failure(409, 'candidate_changed', '匹配对象已有变化，请重新按名称或编号查询。') from None
                raise

    async def verify_history(gpcs: GPCS, turns: list[HistoryTurn]) -> None:
        await gpcs.probe()
        await verify_answers(gpcs, [turn.answer for turn in turns],
                             [turn.pageObject for turn in turns if turn.pageObject])

    def history_error(exc: Failure, locale: Literal['zh', 'en']) -> JSONResponse:
        if exc.status in (401, 403):
            conversations.revoke_all()
        return JSONResponse(status_code=exc.status, content={
            'requestId': None, 'code': exc.code, 'message': error_message(exc.code, exc.message, locale),
        })

    @app.get('/assistant/conversations', response_model=ConversationList)
    async def get_conversations(request: Request, scopeKey: str = QueryParam(min_length=1, max_length=100),
                                offset: int = QueryParam(default=0, ge=0, le=2**63 - 1), locale: Literal['zh', 'en'] = 'zh'):
        try:
            owner = history_owner(request, scopeKey)
            epoch = conversations.authorization_epoch
            listing, first_turns = history.list(owner, scopeKey, offset)
            await verify_history(history_gpcs(), first_turns)
            conversations.verify_authorization(epoch)
            for item in listing.items:
                item.resumable = conversations.resumable(owner, item.conversationId, scopeKey)
            return listing
        except Failure as exc:
            return history_error(exc, locale)

    @app.get('/assistant/conversations/{cid}', response_model=ConversationDetail)
    async def get_conversation(cid: str, request: Request, scopeKey: str = QueryParam(min_length=1, max_length=100),
                               before: int | None = QueryParam(default=None, ge=1, le=2**63 - 1), locale: Literal['zh', 'en'] = 'zh'):
        try:
            owner = history_owner(request, scopeKey)
            epoch = conversations.authorization_epoch
            detail, first_turn = history.detail(owner, cid, scopeKey, before)
            await verify_history(history_gpcs(), [*detail.turns, first_turn])
            conversations.verify_authorization(epoch)
            detail.resumable = conversations.resumable(owner, cid, scopeKey)
            return detail
        except Failure as exc:
            return history_error(exc, locale)

    @app.delete('/assistant/conversations/{cid}', response_model=DeletedConversation)
    async def delete_conversation(cid: str, request: Request, scopeKey: str = QueryParam(min_length=1, max_length=100), locale: Literal['zh', 'en'] = 'zh'):
        try:
            owner = history_owner(request, scopeKey)
            conversations.delete(owner, cid, scopeKey)
            return DeletedConversation(conversationId=cid)
        except Failure as exc:
            return history_error(exc, locale)

    @app.post('/assistant/query', response_model=Answer)
    async def query(body: Query, request: Request):
        language = conversations.reply_language(request.cookies.get('gpcs_assistant_browser'), body)
        try:
            authorize(config, body.scopeKey)
            owner = request.cookies.get('gpcs_assistant_browser')
            if not owner:
                raise Failure(409, 'conversation_expired', '请先刷新访问范围。')
            gpcs = GPCS(config, gpcs_transport, assistant.gpcs_semaphore)
            epoch = conversations.authorization_epoch
            await gpcs.probe()
            conversations.verify_authorization(epoch)
            async def execute(query_body: Query, cid: str, session: Session) -> Answer:
                return Answer.model_validate(await assistant.execute(query_body, cid, session, gpcs=gpcs))
            async def verify_cached(answer: Answer) -> None:
                # A public directory can remain readable after one source is revoked.
                # Rechecks use this request's deadline and HTTP budget, never cache permission.
                await verify_answers(gpcs, [answer], [], recheck_candidate_names=True)
            return await conversations.run(owner, body, execute, verify_cached)
        except Failure as exc:
            if exc.status in (401,403):
                conversations.revoke_all()
            return JSONResponse(status_code=exc.status, content={'requestId':body.requestId,'code':exc.code,'message':error_message(exc.code, exc.message, language)})
