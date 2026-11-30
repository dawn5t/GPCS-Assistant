"""The opt-in single-operator upload HTTP surface."""

from asyncio import timeout
from hmac import compare_digest
from pathlib import PurePosixPath
from typing import TypeVar
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import ValidationError
from starlette.datastructures import UploadFile

from assistant.Settings import Settings
from assistant.application.upload.ExperimentDrafts import DraftNotFound, ExperimentDrafts
from assistant.application.upload.ExperimentUpload import ExperimentUpload, RequestConflict
from assistant.contracts.Draft import DraftEdit, DraftResult, DraftSuggest, DraftVersionRequest
from assistant.contracts.Upload import UploadResult
from assistant.infrastructure.DraftStore import Draft
from assistant.infrastructure.UploadReceipt import Receipt
from assistant.service.UploadReport import render_report


ROOT = '/assistant/experiment-uploads'
DRAFTS = f'{ROOT}/drafts'
DraftBody = TypeVar('DraftBody', bound=DraftVersionRequest)

FILE_REQUEST = {
    'requestBody': {
        'required': True,
        'content': {'multipart/form-data': {'schema': {
            'type': 'object', 'required': ['file'], 'additionalProperties': False,
            'properties': {'file': {'type': 'string', 'format': 'binary'}},
        }}},
    },
}


def register_upload_routes(app: FastAPI, config: Settings, upload: ExperimentUpload | None,
                           drafts: ExperimentDrafts | None):
    def authorized(request: Request) -> bool:
        if upload is None:
            return False
        tokens = request.headers.getlist('X-GPCS-Upload-Token')
        return len(tokens) == 1 and compare_digest(tokens[0].encode(), config.upload_token.get_secret_value().encode())

    def require_operator(request: Request):
        if not authorized(request):
            raise HTTPException(status_code=404, detail='Upload unavailable')

    def require_write(request: Request):
        require_operator(request)
        if request.headers.getlist('Origin') != [str(config.upload_origin).rstrip('/')]:
            raise HTTPException(status_code=403, detail='Upload origin not authorized')

    @app.get(ROOT)
    async def upload_availability(request: Request):
        if not authorized(request):
            return {'available': False}
        return {'available': True, 'targetLabel': upload.profile.targetLabel, 'draftsAvailable': drafts is not None}

    async def read_file(request: Request) -> tuple[str, bytes]:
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
        return name, source

    @app.post(f'{ROOT}/{{request_id}}', response_model=UploadResult, openapi_extra=FILE_REQUEST)
    async def post_upload(request_id: UUID, request: Request):
        require_write(request)
        if drafts is not None and drafts.owns_request(str(request_id)):
            raise HTTPException(status_code=409, detail='This request ID belongs to a draft confirmation.')
        name, source = await read_file(request)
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

    async def draft_body(request: Request, schema: type[DraftBody]) -> DraftBody:
        require_write(request)
        if request.headers.get('Content-Type', '').split(';')[0].lower() != 'application/json':
            raise HTTPException(status_code=415, detail='Expected a JSON body')
        # A character may occupy twelve bytes as a JSON surrogate pair.
        max_body = 12 * config.upload_draft_instruction_chars + 4096
        body = bytearray()
        try:
            async with timeout(config.upload_deadline):
                async for chunk in request.stream():
                    if len(body) + len(chunk) > max_body:
                        raise HTTPException(status_code=413, detail='Request exceeds the configured size limit')
                    body.extend(chunk)
        except TimeoutError as exc:
            raise HTTPException(status_code=408, detail='Draft request timed out') from exc
        try:
            result = schema.model_validate_json(body)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=[
                {'loc': ['body', *item['loc']], 'msg': item['msg'], 'type': item['type']}
                for item in exc.errors(include_input=False, include_context=False, include_url=False)
            ]) from exc
        if isinstance(result, DraftSuggest) and len(result.instruction) > config.upload_draft_instruction_chars:
            raise HTTPException(status_code=422, detail='Suggestion instruction exceeds the configured character limit')
        return result

    def draft_result(draft: Draft, clarification: str | None = None) -> DraftResult:
        receipt = drafts.receipt(draft)
        status = 'confirmed' if draft.request_id else 'ready' if draft.frozen is not None else 'needs_review'
        return DraftResult(draftId=draft.draft_id, version=draft.version, status=status,
                           targetLabel=draft.profile.targetLabel, experimentName=draft.profile.name,
                           sourceName=draft.filename, fields=draft.fields, issues=draft.issues, changes=draft.changes,
                           requestId=draft.request_id, receipt=_result(receipt) if receipt else None,
                           previousReceipts=[_result(prior) for prior in drafts.previous_receipts(draft)],
                           clarification=clarification)

    @app.post(f'{DRAFTS}/{{draft_id}}', response_model=DraftResult, openapi_extra=FILE_REQUEST)
    async def post_draft(draft_id: UUID, request: Request):
        require_write(request)
        name, source = await read_file(request)
        try:
            return draft_result(await drafts.create(str(draft_id), name, source))
        except RequestConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get(f'{DRAFTS}/{{draft_id}}', response_model=DraftResult)
    async def get_draft(draft_id: UUID, request: Request):
        require_operator(request)
        try:
            return draft_result(drafts.get(str(draft_id)))
        except DraftNotFound as exc:
            raise HTTPException(status_code=404, detail='Draft not found') from exc

    @app.post(f'{DRAFTS}/{{draft_id}}/edit', response_model=DraftResult, openapi_extra=_json_request(DraftEdit))
    async def edit_draft(draft_id: UUID, request: Request):
        body = await draft_body(request, DraftEdit)
        try:
            return draft_result(await drafts.edit(str(draft_id), body.version, body))
        except DraftNotFound as exc:
            raise HTTPException(status_code=404, detail='Draft not found') from exc
        except RequestConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post(f'{DRAFTS}/{{draft_id}}/suggest', response_model=DraftResult, openapi_extra=_json_request(DraftSuggest))
    async def suggest_draft(draft_id: UUID, request: Request):
        body = await draft_body(request, DraftSuggest)
        try:
            draft, clarification = await drafts.suggest(str(draft_id), body.version, body.instruction)
            return draft_result(draft, clarification)
        except DraftNotFound as exc:
            raise HTTPException(status_code=404, detail='Draft not found') from exc
        except RequestConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post(f'{DRAFTS}/{{draft_id}}/confirm', response_model=DraftResult,
              openapi_extra=_json_request(DraftVersionRequest))
    async def confirm_draft(draft_id: UUID, request: Request):
        body = await draft_body(request, DraftVersionRequest)
        try:
            return draft_result(await drafts.confirm(str(draft_id), body.version))
        except DraftNotFound as exc:
            raise HTTPException(status_code=404, detail='Draft not found') from exc
        except RequestConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post(f'{DRAFTS}/{{draft_id}}/recheck', response_model=DraftResult,
              openapi_extra=_json_request(DraftVersionRequest))
    async def recheck_draft(draft_id: UUID, request: Request):
        body = await draft_body(request, DraftVersionRequest)
        try:
            return draft_result(await drafts.recheck(str(draft_id), body.version))
        except DraftNotFound as exc:
            raise HTTPException(status_code=404, detail='Draft not found') from exc
        except RequestConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc


def _json_request(schema: type[DraftVersionRequest]) -> dict:
    return {'requestBody': {'required': True, 'content': {'application/json': {'schema': schema.model_json_schema()}}}}


def _result(receipt: Receipt) -> UploadResult:
    return UploadResult(requestId=receipt.request_id, status=receipt.status, experimentId=receipt.experiment_id,
                        reportUrl=f'{ROOT}/{receipt.request_id}/report')
