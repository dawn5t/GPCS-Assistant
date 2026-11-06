"""HTTP entry point for the assistant."""

from collections.abc import Awaitable, Callable
import logging
from time import perf_counter
from uuid import uuid4

from fastapi import FastAPI, Request, Response

from gpcs_assistant.contracts import Capabilities
from gpcs_assistant.settings import Settings

logger = logging.getLogger("uvicorn.error")


def create_app(settings: Settings | None = None) -> FastAPI:
    configuration = settings if settings is not None else Settings()
    app = FastAPI(title="GPCS Assistant")

    @app.middleware("http")
    async def log_request(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        request_id = str(uuid4())
        started = perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["X-Request-ID"] = request_id
            response.headers["Cache-Control"] = "no-store"
            return response
        finally:
            logger.info(
                "request_completed request_id=%s status=%s duration_ms=%.3f",
                request_id,
                status,
                (perf_counter() - started) * 1000,
            )

    @app.get("/assistant/capabilities", response_model=Capabilities)
    def capabilities() -> Capabilities:
        return Capabilities(accessMode=configuration.access_mode)

    return app
