"""The opt-in single-operator upload HTTP surface."""

from asyncio import timeout
from hmac import compare_digest
from pathlib import PurePosixPath
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from starlette.datastructures import UploadFile

from assistant.Settings import Settings
from assistant.application.upload.ExperimentUpload import ExperimentUpload, RequestConflict
from assistant.contracts.Upload import UploadResult
from assistant.infrastructure.UploadReceipt import Receipt
from assistant.service.UploadReport import render_report


ROOT = '/assistant/experiment-uploads'


def register_upload_routes(app: FastAPI, config: Settings, upload: ExperimentUpload | None):
    def authorized(request: Request) -> bool:
        if upload is None:
            return False
        tokens = request.headers.getlist('X-GPCS-Upload-Token')
        return len(tokens) == 1 and compare_digest(tokens[0].encode(), config.upload_token.get_secret_value().encode())

    def require_operator(request: Request):
        if not authorized(request):
            raise HTTPException(status_code=404, detail='Upload unavailable')

    @app.get(ROOT)
    async def upload_availability(request: Request):
        if not authorized(request):
            return {'available': False}
        return {'available': True, 'targetLabel': upload.profile.targetLabel}

    @app.post(f'{ROOT}/{{request_id}}', response_model=UploadResult, openapi_extra={
        'requestBody': {
            'required': True,
            'content': {'multipart/form-data': {'schema': {
                'type': 'object', 'required': ['file'], 'additionalProperties': False,
                'properties': {'file': {'type': 'string', 'format': 'binary'}},
            }}},
        },
    })
    async def post_upload(request_id: UUID, request: Request):
        require_operator(request)
        if request.headers.getlist('Origin') != [str(config.upload_origin).rstrip('/')]:
            raise HTTPException(status_code=403, detail='Upload origin not authorized')
        if request.headers.get('Content-Type', '').split(';')[0].lower() != 'multipart/form-data':
            raise HTTPException(status_code=415, detail='Expected one multipart file')
        max_body = config.upload_max_bytes + 16 * 1024
        length = request.headers.get('Content-Length', '')
        if not length.isascii() or not length.isdecimal() or len(length) > 12:
            raise HTTPException(status_code=411, detail='A bounded Content-Length is required')
        if int(length) > max_body:
            raise HTTPException(status_code=413, detail='Upload exceeds the configured size limit')
        consumed = 0

        async def bounded_receive():
            nonlocal consumed
            message = await request.receive()
            consumed += len(message.get('body', b''))
            if consumed > max_body:
                raise HTTPException(status_code=413, detail='Upload exceeds the configured size limit')
            return message

        limited = Request(request.scope, receive=bounded_receive)
        try:
            async with timeout(config.upload_deadline), limited.form(max_files=1, max_fields=0) as form:
                file = form.get('file')
                if len(form) != 1 or not isinstance(file, UploadFile) or not file.filename:
                    raise HTTPException(status_code=400, detail='Expected one file field')
                name = PurePosixPath(file.filename.replace('\\', '/')).name
                if not name or len(name) > 200 or any(ord(char) < 32 for char in name):
                    raise HTTPException(status_code=400, detail='Invalid filename')
                if not name.lower().endswith(('.csv', '.xlsx')):
                    raise HTTPException(status_code=415, detail='Expected CSV or XLSX')
                source = await file.read(config.upload_max_bytes + 1)
                if len(source) > config.upload_max_bytes:
                    raise HTTPException(status_code=413, detail='File exceeds the configured size limit')
        except TimeoutError as exc:
            raise HTTPException(status_code=408, detail='File transfer timed out') from exc
        try:
            receipt = await upload.submit(str(request_id), name, source)
        except RequestConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return _result(receipt)

    @app.get(f'{ROOT}/{{request_id}}', response_model=UploadResult)
    async def get_upload(request_id: UUID, request: Request):
        require_operator(request)
        receipt = await upload.resume(str(request_id))
        if receipt is None:
            raise HTTPException(status_code=404, detail='Upload receipt not found')
        return _result(receipt)

    @app.get(f'{ROOT}/{{request_id}}/report', response_class=HTMLResponse)
    async def get_report(request_id: UUID, request: Request):
        require_operator(request)
        receipt = upload.get(str(request_id))
        if receipt is None:
            raise HTTPException(status_code=404, detail='Upload receipt not found')
        return HTMLResponse(render_report(receipt, str(config.upload_origin).rstrip('/')), headers={
            'Cache-Control': 'no-store',
            'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
            'X-Content-Type-Options': 'nosniff',
            'Referrer-Policy': 'no-referrer',
        })


def _result(receipt: Receipt) -> UploadResult:
    return UploadResult(requestId=receipt.request_id, status=receipt.status, experimentId=receipt.experiment_id,
                        reportUrl=f'{ROOT}/{receipt.request_id}/report')
