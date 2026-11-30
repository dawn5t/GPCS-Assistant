"""Operator-scoped Method INPUT drafts and receipt reports."""

from uuid import UUID

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from assistant.Settings import Settings
from assistant.application.upload.MethodDrafts import MethodDraftConflict, MethodDraftMissing, MethodDrafts
from assistant.contracts.Draft import DraftVersionRequest
from assistant.contracts.Method import MethodDraftResult, MethodEdit, MethodFields, MethodReceiptResult
from assistant.infrastructure.MethodDraftStore import MethodDraft, MethodReceipt
from assistant.service.MethodReport import render_method_report
from assistant.service.UploadAccess import REPORT_HEADERS, UPLOAD_ROOT, UploadAccess, json_request


METHOD_ROOT = f'{UPLOAD_ROOT}/methods'
DRAFTS = f'{METHOD_ROOT}/drafts'
RECEIPTS = f'{METHOD_ROOT}/receipts'


def _summary(receipt: MethodReceipt | None) -> MethodReceiptResult | None:
    if receipt is None or receipt.status is None:
        return None
    return MethodReceiptResult(requestId=receipt.request_id, status=receipt.status, objectId=receipt.object_id,
                               reportUrl=f'{RECEIPTS}/{receipt.request_id}/report')


def register_method_routes(app: FastAPI, config: Settings, methods: MethodDrafts | None) -> None:
    if methods is None:
        return
    access = UploadAccess(config)

    def result(draft: MethodDraft) -> MethodDraftResult:
        receipt = methods.receipt(draft.request_id) if draft.request_id else None
        previous = [summary for request_id in draft.previous_request_ids
                    if (summary := _summary(methods.receipt(request_id))) is not None]
        status = 'confirmed' if draft.request_id else 'ready' if draft.frozen is not None else 'needs_review'
        return MethodDraftResult(draftId=draft.draft_id, version=draft.version, status=status,
                                 targetLabel=methods.target_label, fields=draft.fields,
                                 issues=[*draft.issues, *(receipt.issues if receipt else [])],
                                 receipt=_summary(receipt), previousReceipts=previous)

    @app.exception_handler(MethodDraftMissing)
    async def missing(_request: Request, _error: MethodDraftMissing):
        return JSONResponse({'detail': 'Method draft not found'}, status_code=404)

    @app.exception_handler(MethodDraftConflict)
    async def conflict(_request: Request, error: MethodDraftConflict):
        return JSONResponse({'detail': str(error)}, status_code=409)

    @app.post(f'{DRAFTS}/{{draft_id}}', response_model=MethodDraftResult, openapi_extra=json_request(MethodFields))
    async def create(draft_id: UUID, request: Request):
        source = await access.json_body(request, MethodFields, config.upload_max_bytes)
        return result(await methods.create(str(draft_id), source))

    @app.get(f'{DRAFTS}/{{draft_id}}', response_model=MethodDraftResult)
    async def get(draft_id: UUID, request: Request):
        access.require_operator(request)
        return result(methods.get(str(draft_id)))

    @app.post(f'{DRAFTS}/{{draft_id}}/edit', response_model=MethodDraftResult, openapi_extra=json_request(MethodEdit))
    async def edit(draft_id: UUID, request: Request):
        body = await access.json_body(request, MethodEdit, config.upload_max_bytes)
        fields = MethodFields(name=body.name, author=body.author, date=body.date, operations=body.operations)
        return result(await methods.edit(str(draft_id), body.version, fields))

    @app.post(f'{DRAFTS}/{{draft_id}}/confirm', response_model=MethodDraftResult,
              openapi_extra=json_request(DraftVersionRequest))
    async def confirm(draft_id: UUID, request: Request):
        body = await access.json_body(request, DraftVersionRequest, config.upload_max_bytes)
        return result(await methods.confirm(str(draft_id), body.version))

    @app.post(f'{DRAFTS}/{{draft_id}}/recheck', response_model=MethodDraftResult,
              openapi_extra=json_request(DraftVersionRequest))
    async def recheck(draft_id: UUID, request: Request):
        body = await access.json_body(request, DraftVersionRequest, config.upload_max_bytes)
        return result(await methods.recheck(str(draft_id), body.version))

    @app.get(f'{RECEIPTS}/{{request_id}}/report', response_class=HTMLResponse)
    async def report(request_id: UUID, request: Request):
        access.require_operator(request)
        receipt = methods.receipt(str(request_id))
        if receipt is None or receipt.status is None:
            raise HTTPException(status_code=404, detail='Method receipt not found')
        return HTMLResponse(render_method_report(receipt, access.origin), headers=REPORT_HEADERS)
