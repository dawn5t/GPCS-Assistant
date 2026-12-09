"""HTTP entry points; trusted scope never comes from browser headers."""
import logging
from time import perf_counter
from uuid import UUID, uuid4
from fastapi import Request, Query as QueryParam
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from assistant.contracts.Contracts import (
    Query, Answer, ConversationList, ConversationDetail, HistoryTurn, DeletedConversation,
)
from assistant.application.access.Access import authorize, capabilities
from assistant.application.access.SourceAccess import verify_answers
from assistant.contracts.Failure import Failure
from assistant.infrastructure.GPCSClient import GPCS
from assistant.application.conversation.Conversation import QueryState
from assistant.application.conversation.Reply import reply_options
from assistant.i18n.Catalog import error_text
from typing import Literal

logger = logging.getLogger('uvicorn.error')


def diagnostic_query_id(value: str) -> str:
    # Non-browser clients may use arbitrary text as a valid request ID.
    try:
        return str(UUID(value))
    except ValueError:
        return '-'


def register_routes(app, config, assistant, conversations, history, *, gpcs_transport=None):
    @app.middleware('http')
    async def envelope(request, call_next):
        request_id, started = str(uuid4()), perf_counter()
        response = await call_next(request)
        response.headers['X-Request-ID'] = request_id
        response.headers['Cache-Control'] = 'no-store'
        logger.info('request_completed request_id=%s status=%s duration_ms=%.3f%s', request_id, response.status_code,
                    (perf_counter()-started)*1000, getattr(request.state, 'query_diagnostic', ''))
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        raw = exc.body if isinstance(exc.body, dict) else {}
        locale = raw.get('locale') if raw else request.query_params.get('locale')
        language = reply_options(str(raw.get('message', '')), locale if locale in ('zh', 'en') else None).language
        return JSONResponse(status_code=422, content={'requestId': str(uuid4()), 'code':'invalid_request','message':error_text(language, 'invalid_request')})

    @app.get('/assistant/capabilities')
    async def get_capabilities(request: Request, locale: Literal['zh', 'en'] = 'zh'):
        state = capabilities(config, locale)
        query_id = diagnostic_query_id(request.headers.get('X-Assistant-Request-ID', ''))
        probe_error = '-'
        if state.available:
            try:
                epoch = conversations.authorization_epoch
                await GPCS(config, gpcs_transport, assistant.gpcs_semaphore).probe()
                conversations.verify_authorization(epoch)
            except Failure as exc:
                probe_error = exc.code
                if exc.status in (401, 403):
                    conversations.revoke_all()
                    request.state.query_diagnostic = f' stage=preflight query_id={query_id} available=False reason={exc.code} probe_error={probe_error}'
                    return JSONResponse(status_code=exc.status, content={'requestId':None,'code':exc.code,'message':error_text(locale, exc.message_key, fallback_code=exc.code)})
                state.available = False
                state.recordTypes = []
                state.reasonCode = 'gpcs_unavailable'
        request.state.query_diagnostic = f' stage=preflight query_id={query_id} available={state.available} reason={state.reasonCode or "-"} probe_error={probe_error}'
        response = JSONResponse(state.model_dump())
        owner = request.cookies.get('gpcs_assistant_browser') or str(uuid4())
        response.set_cookie('gpcs_assistant_browser', owner, max_age=365 * 24 * 60 * 60,
                            httponly=True, samesite='lax', secure=config.cookie_secure)
        return response

    def history_owner(request: Request, scope: str) -> str:
        authorize(config, scope)
        owner = request.cookies.get('gpcs_assistant_browser')
        if not owner:
            raise Failure(404, 'conversation_not_found', 'Browser owner cookie is missing.')
        return owner

    def history_gpcs() -> GPCS:
        return GPCS(config, gpcs_transport, assistant.gpcs_semaphore,
                    http_limit=config.history_http_limit, timeout_seconds=config.history_timeout_seconds)

    async def verify_history(gpcs: GPCS, turns: list[HistoryTurn]) -> None:
        await gpcs.probe()
        await verify_answers(gpcs, [turn.answer for turn in turns],
                             [turn.pageObject for turn in turns if turn.pageObject])

    def history_error(exc: Failure, locale: Literal['zh', 'en']) -> JSONResponse:
        if exc.status in (401, 403):
            conversations.revoke_all()
        return JSONResponse(status_code=exc.status, content={
            'requestId': None, 'code': exc.code, 'message': error_text(locale, exc.message_key, fallback_code=exc.code),
        })

    @app.get('/assistant/conversations', response_model=ConversationList)
    async def get_conversations(request: Request, scopeKey: str = QueryParam(min_length=1, max_length=100),
                                offset: int = QueryParam(default=0, ge=0, le=2**63 - 1), locale: Literal['zh', 'en'] = 'zh'):
        try:
            owner = history_owner(request, scopeKey)
            epoch = conversations.authorization_epoch
            conversations.flush_pending_revoke()
            listing, first_turns, statuses = history.list(owner, scopeKey, offset)
            await verify_history(history_gpcs(), first_turns)
            conversations.verify_authorization(epoch)
            for item in listing.items:
                item.resumable = conversations.resumable(
                    owner, item.conversationId, scopeKey, persisted=statuses.get(item.conversationId)
                )
            return listing
        except Failure as exc:
            return history_error(exc, locale)

    @app.get('/assistant/conversations/{cid}', response_model=ConversationDetail)
    async def get_conversation(cid: str, request: Request, scopeKey: str = QueryParam(min_length=1, max_length=100),
                               before: int | None = QueryParam(default=None, ge=1, le=2**63 - 1), locale: Literal['zh', 'en'] = 'zh'):
        try:
            owner = history_owner(request, scopeKey)
            epoch = conversations.authorization_epoch
            conversations.flush_pending_revoke()
            detail, first_turn, persisted_status = history.detail(owner, cid, scopeKey, before)
            await verify_history(history_gpcs(), [*detail.turns, first_turn])
            conversations.verify_authorization(epoch)
            detail.resumable = conversations.resumable(owner, cid, scopeKey, persisted=persisted_status)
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
        query_id = diagnostic_query_id(body.requestId)
        request.state.query_diagnostic = f' stage=query query_id={query_id}'
        language = conversations.reply_language(request.cookies.get('gpcs_assistant_browser'), body)
        try:
            authorize(config, body.scopeKey)
            owner = request.cookies.get('gpcs_assistant_browser')
            if not owner:
                raise Failure(409, 'conversation_expired', 'Browser owner cookie is missing.')
            gpcs = GPCS(config, gpcs_transport, assistant.gpcs_semaphore)
            epoch = conversations.authorization_epoch
            async def execute(query_body: Query, cid: str, session: QueryState) -> Answer:
                await gpcs.probe()
                conversations.verify_authorization(epoch)
                return Answer.model_validate(await assistant.execute(query_body, cid, session, gpcs=gpcs,
                    verify_access=lambda: conversations.verify_authorization(epoch)))
            async def verify_cached(answer: Answer | None) -> None:
                # A public directory can remain readable after one source is revoked.
                # Rechecks use this request's deadline and HTTP budget, never cache permission.
                try:
                    await gpcs.probe()
                    conversations.verify_authorization(epoch)
                    if answer is not None:
                        await verify_answers(gpcs, [answer], [], recheck_candidate_names=True)
                except Failure as exc:
                    if exc.code in ('gpcs_unavailable', 'query_timeout'):
                        exc.recover_request = True
                    raise
            return await conversations.run(owner, body, execute, verify_cached)
        except Failure as exc:
            if exc.status in (401,403):
                conversations.revoke_all()
            request.state.query_diagnostic += f' reason={exc.code}'
            content = {'requestId':body.requestId,'code':exc.code,'message':error_text(language, exc.message_key, fallback_code=exc.code)}
            if exc.retry_conversation is not None:
                content.update(retryable=True, conversationId=exc.retry_conversation)
            if exc.recover_request:
                content['recoverRequest'] = True
            return JSONResponse(status_code=exc.status, content=content)
