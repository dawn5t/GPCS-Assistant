"""Operator-scoped Context GenBank drafts and receipt reports."""

from uuid import UUID

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from assistant.Settings import Settings
from assistant.application.upload.ContextDrafts import ContextDraftConflict, ContextDraftMissing, ContextDrafts
from assistant.contracts.Context import GENBANK_SUFFIXES, ContextDraftResult, ContextEdit, ContextFields, ContextReceiptResult
from assistant.contracts.Draft import DraftVersionRequest
from assistant.infrastructure.ContextDraftStore import ContextDraft, ContextReceipt
from assistant.service.ContextReport import render_context_report
from assistant.service.GenbankUpload import FILE_REQUEST, METADATA_BYTES, read_genbank_upload
from assistant.service.UploadAccess import REPORT_HEADERS, UPLOAD_ROOT, UploadAccess, json_request


CONTEXT_ROOT = f'{UPLOAD_ROOT}/contexts'
DRAFTS = f'{CONTEXT_ROOT}/drafts'
RECEIPTS = f'{CONTEXT_ROOT}/receipts'


def _summary(receipt: ContextReceipt | None) -> ContextReceiptResult | None:
    if receipt is None or receipt.status is None:
        return None
    return ContextReceiptResult(requestId=receipt.request_id, status=receipt.status, objectId=receipt.object_id,
                                reportUrl=f'{RECEIPTS}/{receipt.request_id}/report')


def register_context_routes(app: FastAPI, config: Settings, contexts: ContextDrafts | None) -> None:
    if contexts is None:
        return
    access = UploadAccess(config)

    def result(draft: ContextDraft) -> ContextDraftResult:
        receipt = contexts.receipt(draft.request_id) if draft.request_id else None
        previous = [summary for request_id in draft.previous_request_ids
                    if (summary := _summary(contexts.receipt(request_id))) is not None]
        status = 'confirmed' if draft.request_id else 'ready' if draft.frozen is not None else 'needs_review'
        return ContextDraftResult(draftId=draft.draft_id, version=draft.version, status=status,
                                  targetLabel=contexts.target_label, fields=draft.fields, source=draft.source,
                                  issues=[*draft.issues, *(receipt.issues if receipt else [])],
                                  receipt=_summary(receipt), previousReceipts=previous)

    @app.exception_handler(ContextDraftMissing)
    async def missing(_request: Request, _error: ContextDraftMissing):
        return JSONResponse({'detail': 'Context draft not found'}, status_code=404)

    @app.exception_handler(ContextDraftConflict)
    async def conflict(_request: Request, error: ContextDraftConflict):
        return JSONResponse({'detail': str(error)}, status_code=409)

    @app.post(f'{DRAFTS}/{{draft_id}}', response_model=ContextDraftResult, openapi_extra=FILE_REQUEST)
    async def create(draft_id: UUID, request: Request):
        access.require_write(request)
        fields, filename, content = await read_genbank_upload(
            request, ContextFields, max_file_bytes=config.upload_max_bytes,
            deadline=config.upload_deadline, suffixes=GENBANK_SUFFIXES, timeout_detail='Context file transfer timed out',
        )
        return result(await contexts.create(str(draft_id), fields, filename, content))

    @app.get(f'{DRAFTS}/{{draft_id}}', response_model=ContextDraftResult)
    async def get(draft_id: UUID, request: Request):
        access.require_operator(request)
        return result(contexts.get(str(draft_id)))

    @app.post(f'{DRAFTS}/{{draft_id}}/edit', response_model=ContextDraftResult, openapi_extra=json_request(ContextEdit))
    async def edit(draft_id: UUID, request: Request):
        body = await access.json_body(request, ContextEdit, METADATA_BYTES)
        fields = ContextFields(name=body.name, host=body.host, contextType=body.contextType)
        return result(await contexts.edit(str(draft_id), body.version, fields))

    @app.post(f'{DRAFTS}/{{draft_id}}/confirm', response_model=ContextDraftResult,
              openapi_extra=json_request(DraftVersionRequest))
    async def confirm(draft_id: UUID, request: Request):
        body = await access.json_body(request, DraftVersionRequest, METADATA_BYTES)
        return result(await contexts.confirm(str(draft_id), body.version))

    @app.post(f'{DRAFTS}/{{draft_id}}/recheck', response_model=ContextDraftResult,
              openapi_extra=json_request(DraftVersionRequest))
    async def recheck(draft_id: UUID, request: Request):
        body = await access.json_body(request, DraftVersionRequest, METADATA_BYTES)
        return result(await contexts.recheck(str(draft_id), body.version))

    @app.get(f'{RECEIPTS}/{{request_id}}/report', response_class=HTMLResponse)
    async def report(request_id: UUID, request: Request):
        access.require_operator(request)
        receipt = contexts.receipt(str(request_id))
        if receipt is None or receipt.status is None:
            raise HTTPException(status_code=404, detail='Context receipt not found')
        return HTMLResponse(render_context_report(receipt, access.origin), headers=REPORT_HEADERS)
