"""Trusted operator routes for one-original GenBank Part drafts."""

from asyncio import timeout
from pathlib import PurePosixPath
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import ValidationError
from starlette.datastructures import UploadFile

from assistant.Settings import Settings
from assistant.application.upload.PartDrafts import PartDraftConflict, PartDraftMissing, PartDrafts
from assistant.contracts.Draft import DraftVersionRequest
from assistant.contracts.Part import FILE_SUFFIXES, PartDraftResult, PartEdit, PartFields, PartReceiptResult
from assistant.infrastructure.PartDraftStore import PartDraft, PartReceipt
from assistant.service.PartReport import render_part_report
from assistant.service.UploadAccess import REPORT_HEADERS, UPLOAD_ROOT, UploadAccess, json_request


PART_ROOT = f'{UPLOAD_ROOT}/parts'
DRAFTS = f'{PART_ROOT}/drafts'
RECEIPTS = f'{PART_ROOT}/receipts'
METADATA_BYTES = 32 * 1024
MULTIPART_OVERHEAD_BYTES = 16 * 1024
FILE_REQUEST = {'requestBody': {'required': True, 'content': {'multipart/form-data': {'schema': {
    'type': 'object', 'required': ['file', 'data'], 'additionalProperties': False,
    'properties': {'file': {'type': 'string', 'format': 'binary'}, 'data': {'type': 'string'}},
}}}}}


async def read_part_upload(request: Request, config: Settings) -> tuple[PartFields, str, bytes]:
    if request.headers.get('Content-Type', '').split(';')[0].lower() != 'multipart/form-data':
        raise HTTPException(status_code=415, detail='Expected a multipart file and JSON data field')
    length = request.headers.get('Content-Length', '')
    maximum_body = config.upload_max_bytes + METADATA_BYTES + MULTIPART_OVERHEAD_BYTES
    if not length.isascii() or not length.isdecimal() or len(length) > 12:
        raise HTTPException(status_code=411, detail='A bounded Content-Length is required')
    if int(length) > maximum_body:
        raise HTTPException(status_code=413, detail='Request exceeds the configured size limit')
    received = 0

    async def receive():
        nonlocal received
        message = await request.receive()
        received += len(message.get('body', b''))
        if received > maximum_body:
            raise HTTPException(status_code=413, detail='Request exceeds the configured size limit')
        return message

    limited = Request(request.scope, receive=receive)
    try:
        async with timeout(config.upload_deadline), limited.form(max_files=1, max_fields=1) as form:
            file = form.get('file')
            metadata = form.get('data')
            if len(form) != 2 or not isinstance(file, UploadFile) or not isinstance(metadata, str):
                raise HTTPException(status_code=400, detail='Expected exactly one file and one JSON data field')
            filename = file.filename
            if (not filename or len(filename) > 200 or any(char in filename for char in '/\\')
                    or any(ord(char) < 32 or ord(char) == 127 for char in filename)):
                raise HTTPException(status_code=400, detail='Invalid original file name')
            if PurePosixPath(filename).suffix.lower() not in FILE_SUFFIXES:
                raise HTTPException(status_code=415, detail='Expected a .gb or .gbk GenBank file')
            if len(metadata.encode('utf-8')) > METADATA_BYTES:
                raise HTTPException(status_code=413, detail='The metadata exceeds its size limit')
            content = await file.read(config.upload_max_bytes + 1)
            if len(content) > config.upload_max_bytes:
                raise HTTPException(status_code=413, detail='The original exceeds the configured file size limit')
    except TimeoutError as exc:
        raise HTTPException(status_code=408, detail='Part file transfer timed out') from exc
    try:
        return PartFields.model_validate_json(metadata), filename, content
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=[
            {'loc': ['body', 'data', *item['loc']], 'msg': item['msg'], 'type': item['type']}
            for item in exc.errors(include_input=False, include_context=False, include_url=False)
        ]) from exc


def _summary(receipt: PartReceipt | None) -> PartReceiptResult | None:
    if receipt is None or receipt.status is None:
        return None
    return PartReceiptResult(requestId=receipt.request_id, status=receipt.status, objectId=receipt.object_id,
                             reportUrl=f'{RECEIPTS}/{receipt.request_id}/report')


def register_part_routes(app: FastAPI, config: Settings, parts: PartDrafts | None) -> None:
    if parts is None:
        return
    access = UploadAccess(config)

    def result(draft: PartDraft) -> PartDraftResult:
        receipt = parts.receipt(draft.request_id) if draft.request_id else None
        previous = [summary for request_id in draft.previous_request_ids
                    if (summary := _summary(parts.receipt(request_id))) is not None]
        status = 'confirmed' if draft.request_id else 'ready' if draft.frozen is not None else 'needs_review'
        return PartDraftResult(draftId=draft.draft_id, version=draft.version, status=status,
                               targetLabel=parts.target_label, fields=draft.fields, source=draft.source,
                               issues=[*draft.issues, *(receipt.issues if receipt else [])],
                               receipt=_summary(receipt), previousReceipts=previous)

    @app.exception_handler(PartDraftMissing)
    async def missing(_request: Request, _error: PartDraftMissing):
        return JSONResponse({'detail': 'Part draft not found'}, status_code=404)

    @app.exception_handler(PartDraftConflict)
    async def conflict(_request: Request, error: PartDraftConflict):
        return JSONResponse({'detail': str(error)}, status_code=409)

    @app.post(f'{DRAFTS}/{{draft_id}}', response_model=PartDraftResult, openapi_extra=FILE_REQUEST)
    async def create(draft_id: UUID, request: Request):
        access.require_write(request)
        fields, filename, content = await read_part_upload(request, config)
        return result(await parts.create(str(draft_id), fields, filename, content))

    @app.get(f'{DRAFTS}/{{draft_id}}', response_model=PartDraftResult)
    async def get(draft_id: UUID, request: Request):
        access.require_operator(request)
        return result(parts.get(str(draft_id)))

    @app.post(f'{DRAFTS}/{{draft_id}}/edit', response_model=PartDraftResult, openapi_extra=json_request(PartEdit))
    async def edit(draft_id: UUID, request: Request):
        body = await access.json_body(request, PartEdit, METADATA_BYTES)
        fields = PartFields(name=body.name, functionality=body.functionality, note=body.note)
        return result(await parts.edit(str(draft_id), body.version, fields))

    @app.post(f'{DRAFTS}/{{draft_id}}/confirm', response_model=PartDraftResult,
              openapi_extra=json_request(DraftVersionRequest))
    async def confirm(draft_id: UUID, request: Request):
        body = await access.json_body(request, DraftVersionRequest, METADATA_BYTES)
        return result(await parts.confirm(str(draft_id), body.version))

    @app.post(f'{DRAFTS}/{{draft_id}}/recheck', response_model=PartDraftResult,
              openapi_extra=json_request(DraftVersionRequest))
    async def recheck(draft_id: UUID, request: Request):
        body = await access.json_body(request, DraftVersionRequest, METADATA_BYTES)
        return result(await parts.recheck(str(draft_id), body.version))

    @app.get(f'{RECEIPTS}/{{request_id}}/report', response_class=HTMLResponse)
    async def report(request_id: UUID, request: Request):
        access.require_operator(request)
        receipt = parts.receipt(str(request_id))
        if receipt is None or receipt.status is None:
            raise HTTPException(status_code=404, detail='Part receipt not found')
        return HTMLResponse(render_part_report(receipt, access.origin), headers=REPORT_HEADERS)
