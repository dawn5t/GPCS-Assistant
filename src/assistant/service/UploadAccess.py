"""Shared upload request authentication and bounded HTTP input."""

from asyncio import timeout
from hmac import compare_digest
from typing import TypeVar

from fastapi import HTTPException, Request
from pydantic import BaseModel, ValidationError

from assistant.Settings import Settings


UPLOAD_ROOT = '/assistant/experiment-uploads'
REPORT_HEADERS = {
    'Cache-Control': 'no-store',
    'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
    'X-Content-Type-Options': 'nosniff',
    'Referrer-Policy': 'no-referrer',
}
Body = TypeVar('Body', bound=BaseModel)


class UploadAccess:
    def __init__(self, config: Settings):
        self.origin = str(config.upload_origin).rstrip('/')
        self.token = config.upload_token.get_secret_value().encode() if config.upload_token else None
        self.deadline = config.upload_deadline

    def authorized(self, request: Request) -> bool:
        tokens = request.headers.getlist('X-GPCS-Upload-Token')
        return self.token is not None and len(tokens) == 1 and compare_digest(tokens[0].encode(), self.token)

    def require_operator(self, request: Request) -> None:
        if not self.authorized(request):
            raise HTTPException(status_code=404, detail='Upload unavailable')

    def require_write(self, request: Request) -> None:
        self.require_operator(request)
        if request.headers.getlist('Origin') != [self.origin]:
            raise HTTPException(status_code=403, detail='Upload origin not authorized')

    async def json_body(self, request: Request, schema: type[Body], max_body: int) -> Body:
        self.require_write(request)
        if request.headers.get('Content-Type', '').split(';')[0].lower() != 'application/json':
            raise HTTPException(status_code=415, detail='Expected a JSON body')
        body = bytearray()
        try:
            async with timeout(self.deadline):
                async for chunk in request.stream():
                    if len(body) + len(chunk) > max_body:
                        raise HTTPException(status_code=413, detail='Request exceeds the configured size limit')
                    body.extend(chunk)
        except TimeoutError as exc:
            raise HTTPException(status_code=408, detail='Draft request timed out') from exc
        try:
            return schema.model_validate_json(body)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=[
                {'loc': ['body', *item['loc']], 'msg': item['msg'], 'type': item['type']}
                for item in exc.errors(include_input=False, include_context=False, include_url=False)
            ]) from exc


def json_request(schema: type[BaseModel]) -> dict:
    # Nested steps are also used in the response and are registered by FastAPI.
    request_schema = schema.model_json_schema(ref_template='#/components/schemas/{model}')
    request_schema.pop('$defs', None)
    return {'requestBody': {'required': True, 'content': {'application/json': {'schema': request_schema}}}}
