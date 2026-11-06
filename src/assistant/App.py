"""HTTP entry points; trusted scope never comes from browser headers."""
import logging
from time import perf_counter
from uuid import uuid4
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from assistant.Contracts import Query, Answer
from assistant.Settings import Settings
from assistant.Access import Failure, authorize, capabilities
from assistant.Assistant import Assistant
from assistant.GPCSClient import GPCS
from assistant.Conversation import Conversations, Session

logger = logging.getLogger('uvicorn.error')


def create_app(settings=None, *, gpcs_transport=None, model_transport=None, clock=perf_counter):
    config = settings if settings is not None else Settings()
    app = FastAPI(title='GPCS Assistant')
    conversations = Conversations(config, clock)
    assistant = Assistant(config, gpcs_transport, model_transport)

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
        return JSONResponse(status_code=422, content={'requestId': str(uuid4()), 'code':'invalid_request','message':'请求字段无效。'})

    @app.get('/assistant/capabilities')
    async def get_capabilities(request: Request):
        state = capabilities(config)
        if state.available:
            try:
                await GPCS(config, gpcs_transport, assistant.gpcs_semaphore).probe()
            except Failure as exc:
                if exc.status in (401, 403):
                    conversations.revoke_all()
                    return JSONResponse(status_code=exc.status, content={'requestId':None,'code':exc.code,'message':exc.message})
                state.available = False
                state.recordTypes = []
                state.reasonCode = 'gpcs_unavailable'
        response = JSONResponse(state.model_dump())
        if not request.cookies.get('gpcs_assistant_browser'):
            response.set_cookie('gpcs_assistant_browser', str(uuid4()), httponly=True, samesite='lax', secure=config.cookie_secure)
        return response

    @app.post('/assistant/query', response_model=Answer)
    async def query(body: Query, request: Request):
        try:
            authorize(config, body.scopeKey)
            owner = request.cookies.get('gpcs_assistant_browser')
            if not owner:
                raise Failure(409, 'conversation_expired', '请先刷新访问范围。')
            gpcs = GPCS(config, gpcs_transport, assistant.gpcs_semaphore)
            await gpcs.probe()
            async def execute(query_body: Query, cid: str, session: Session) -> Answer:
                return Answer.model_validate(await assistant.execute(query_body, cid, session, gpcs=gpcs))
            async def verify_cached(answer: Answer) -> None:
                # A public directory can remain readable after one source is revoked.
                # Rechecks use this request's deadline and HTTP budget, never cache permission.
                entities = {(source.entityType,source.entityId) for source in answer.sources}
                for candidate in answer.candidates:
                    entities.add(('experiment',candidate.experimentId) if candidate.type=='sample' else (candidate.type,candidate.id))
                for kind,identity in sorted(entities):
                    await gpcs.detail(kind, identity)
            return await conversations.run(owner, body, execute, verify_cached)
        except Failure as exc:
            if exc.status in (401,403):
                conversations.revoke_all()
            return JSONResponse(status_code=exc.status, content={'requestId':body.requestId,'code':exc.code,'message':exc.message})
    return app
