"""Authenticated file batch intake, confirmation, and QC reporting."""

import re
from contextlib import contextmanager
from html import escape
from typing import Protocol
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from starlette.concurrency import run_in_threadpool

from assistant.Settings import Settings
from assistant.application.upload.BatchPlan import BatchPlan
from assistant.contracts.Batch import BatchItem, BatchPrepare, BatchPreview, BatchPreviewReference, BatchResult
from assistant.contracts.Draft import DraftVersionRequest
from assistant.contracts.Upload import UploadIssue
from assistant.i18n.Catalog import Language, report_advisory_label, report_item_kind, report_status, report_text
from assistant.infrastructure.BatchStore import BatchConflict, BatchInputRejected, BatchLimit, BatchNotFound, BatchStore
from assistant.service.UploadAccess import REPORT_HEADERS, UPLOAD_ROOT, UploadAccess, json_request
from assistant.service.UploadFile import FILE_REQUEST, read_upload_file


BATCH_ROOT = f'{UPLOAD_ROOT}/batches'
BATCH_PATH = f'{BATCH_ROOT}/{{batch_id}}'
VERSION_BODY_BYTES = 4096
# JSON may use escaped surrogate pairs, and file IDs may also be escaped.
PREPARE_BODY_BYTES = 12 * 8000 + 128 * (6 * 36 + 4) + VERSION_BODY_BYTES
RECEIPT_URL = re.compile(
    rf'{UPLOAD_ROOT}/(?:(?:methods|parts|contexts)/receipts/)?'
    r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/report'
)


class BatchWorkflow(Protocol):
    async def prepare(self, batch_id: str, request: BatchPrepare) -> BatchResult: ...

    async def confirm(self, batch_id: str, version: int) -> BatchResult: ...

    async def resume(self, batch_id: str, version: int) -> BatchResult: ...


@contextmanager
def _batch_errors():
    try:
        yield
    except BatchNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except BatchConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except BatchLimit as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except BatchInputRejected as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def register_batch_routes(app: FastAPI, config: Settings, store: BatchStore, workflow: BatchWorkflow) -> None:
    access = UploadAccess(config)

    @app.post(BATCH_PATH, response_model=BatchResult)
    def create_batch(batch_id: UUID, request: Request):
        access.require_write(request)
        return store.create(str(batch_id)).result

    @app.get(BATCH_PATH, response_model=BatchResult)
    def get_batch(batch_id: UUID, request: Request, response: Response):
        access.require_operator(request)
        response.headers['Cache-Control'] = 'no-store'
        with _batch_errors():
            return store.get(str(batch_id)).result

    @app.post(f'{BATCH_PATH}/files/{{file_id}}', response_model=BatchResult, openapi_extra=FILE_REQUEST)
    async def attach_batch_file(batch_id: UUID, file_id: UUID, request: Request):
        access.require_write(request)
        name, content = await read_upload_file(
            request, max_bytes=store.limits.maxFileBytes, deadline=config.upload_deadline,
            suffixes=('.csv', '.xlsx', '.gb', '.gbk', '.md'), type_detail='Expected CSV, XLSX, GenBank, or Markdown',
        )
        with _batch_errors():
            return (await run_in_threadpool(store.attach, str(batch_id), str(file_id), name, content)).result

    @app.post(f'{BATCH_PATH}/files/{{file_id}}/remove', response_model=BatchResult,
              openapi_extra=json_request(DraftVersionRequest))
    async def remove_batch_file(batch_id: UUID, file_id: UUID, request: Request):
        body = await access.json_body(request, DraftVersionRequest, VERSION_BODY_BYTES)
        with _batch_errors():
            return (await run_in_threadpool(store.remove, str(batch_id), str(file_id), body.version)).result

    @app.post(f'{BATCH_PATH}/prepare', response_model=BatchResult, openapi_extra=json_request(BatchPrepare))
    async def prepare_batch(batch_id: UUID, request: Request):
        body = await access.json_body(request, BatchPrepare, PREPARE_BODY_BYTES)
        with _batch_errors():
            return await workflow.prepare(str(batch_id), body)

    @app.post(f'{BATCH_PATH}/confirm', response_model=BatchResult, openapi_extra=json_request(DraftVersionRequest))
    async def confirm_batch(batch_id: UUID, request: Request):
        body = await access.json_body(request, DraftVersionRequest, VERSION_BODY_BYTES)
        with _batch_errors():
            return await workflow.confirm(str(batch_id), body.version)

    @app.post(f'{BATCH_PATH}/resume', response_model=BatchResult, openapi_extra=json_request(DraftVersionRequest))
    async def resume_batch(batch_id: UUID, request: Request):
        body = await access.json_body(request, DraftVersionRequest, VERSION_BODY_BYTES)
        with _batch_errors():
            return await workflow.resume(str(batch_id), body.version)

    @app.get(f'{BATCH_PATH}/report', response_class=HTMLResponse)
    def get_batch_report(batch_id: UUID, request: Request):
        access.require_operator(request)
        with _batch_errors():
            state = store.get(str(batch_id))
        result = state.result
        if result.reportUrl is None and result.reviewUrl is None:
            raise HTTPException(status_code=404, detail='Batch report not found')
        preview = (BatchPlan.model_validate_json(state.plan).preview
                   if result.preview is not None and state.plan else result.preview)
        return HTMLResponse(_render_report(result, preview), headers=REPORT_HEADERS)


def _issue_rows(issues: list[UploadIssue], item_name: str = '') -> str:
    return ''.join(
        f'<tr><td>{escape(item_name)}</td><td>{escape(issue.location)}</td>'
        f'<td>{escape(issue.code)}</td><td>{escape(issue.detail)}</td></tr>'
        for issue in issues
    )


def _item_row(item: BatchItem, file_names: dict[str, str], *, language: Language = 'zh') -> str:
    source = file_names.get(item.fileId, '') if item.fileId is not None else ''
    locations = '<br>'.join(escape(location) for location in item.locations)
    evidence = '<br>'.join(escape(value) for value in item.evidence)
    receipt = ''
    if item.reportUrl and RECEIPT_URL.fullmatch(item.reportUrl):
        receipt = f'<a href="{escape(item.reportUrl)}">{report_text(language, "batch.view_receipt")}</a>'
    return (
        f'<tr><td>{report_item_kind(language, item.kind)}</td><td>{escape(item.name)}</td>'
        f'<td>{report_status(language, "batch_item", item.status)}</td><td>{item.objectId or "—"}</td>'
        f'<td>{escape(source)}</td><td>{locations}</td><td>{evidence}</td><td>{receipt}</td></tr>'
    )


def _experiment_review(preview: BatchPreview, items: list[BatchItem], *, language: Language = 'zh') -> str:
    confirmed = {item.itemId: item.objectId for item in items if item.status in ('verified', 'existing')}

    def label(reference: BatchPreviewReference) -> str:
        identity = confirmed.get(reference.itemId, reference.objectId)
        return escape(reference.name) + (f' #{identity}' if identity else '')

    rows = ''.join(
        f'<tr><td>{escape(row.recordId)}</td><td>{escape(row.sampleId)}</td><td>{escape(row.location)}</td>'
        f'<td>{escape(row.name)}</td><td>{escape(str(row.value))}</td><td>{escape(row.unit)}</td>'
        f'<td>{label(row.context)}</td><td>{"<br>".join(label(part) for part in row.parts)}</td></tr>'
        for row in preview.rows
    )
    source = (
        f'<dt>{report_text(language, "batch.source_experiment_id")}</dt>'
        f'<dd>{preview.sourceId} {escape(preview.sourceIdLocation or "")}</dd>'
        if preview.sourceId is not None else ''
    )
    advisories = ''
    if preview.sampleStatisticsAdvisories:
        adv_rows = ''.join(
            f'<tr><td>{escape(report_advisory_label(language, item.code))}</td>'
            f'<td>{escape(", ".join(item.missingFields)) or "—"}</td><td>{escape(item.detail)}</td></tr>'
            for item in preview.sampleStatisticsAdvisories
        )
        advisories = (
            f'<h3>{report_text(language, "common.section.sample_statistics_advisories")}</h3>'
            f'<table><thead><tr><th>{report_text(language, "common.col.code")}</th>'
            f'<th>{report_text(language, "common.col.missing_fields")}</th>'
            f'<th>{report_text(language, "common.col.detail")}</th></tr></thead>'
            f'<tbody>{adv_rows}</tbody></table>'
        )
    return f"""<section><h2>{report_text(language, "batch.section.experiment_review")}</h2>
<dl><dt>{report_text(language, "batch.label.experiment")}</dt><dd>{escape(preview.name)}</dd><dt>{report_text(language, "common.author")}</dt><dd>{escape(preview.author)}</dd>
<dt>{report_text(language, "common.date")}</dt><dd>{escape(preview.date)}</dd><dt>{report_text(language, "batch.label.measurement_count")}</dt><dd>{preview.measurementCount}</dd>{source}</dl>
{advisories}
<table><thead><tr><th>{report_text(language, "common.col.record")}</th><th>{report_text(language, "common.col.sample")}</th><th>{report_text(language, "common.source")}</th><th>{report_text(language, "common.col.measurement")}</th><th>{report_text(language, "batch.col.numeric_value")}</th><th>{report_text(language, "batch.col.unit")}</th><th>{report_text(language, "batch.col.context_short")}</th><th>{report_text(language, "batch.col.part")}</th></tr></thead>
<tbody>{rows}</tbody></table></section>"""


def _render_report(result: BatchResult, preview: BatchPreview | None = None, *, language: Language = 'zh') -> str:
    file_names = {file.fileId: file.name for file in result.files}
    items = ''.join(_item_row(item, file_names, language=language) for item in result.items)
    files = ''.join(
        f'<tr><td>{escape(file.name)}</td><td>{file.size}</td><td><code>{file.sha256}</code></td></tr>'
        for file in result.files
    )
    issues = _issue_rows(result.issues) + ''.join(_issue_rows(item.issues, item.name) for item in result.items)
    verified = sum(item.status == 'verified' for item in result.items)
    reused = sum(item.status == 'existing' for item in result.items)
    provenance = _experiment_review(preview, result.items, language=language) if preview else ''
    summary = escape(report_text(language, 'batch.summary', files=len(result.files), verified=verified, reused=reused))
    return f"""<!doctype html>
<html lang="{report_text(language, "html_lang")}"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{report_text(language, "batch.title")}</title>
<style>
body {{ max-width: 72rem; margin: 2rem auto; padding: 0 1rem; font: 1rem/1.55 system-ui, sans-serif; color: #18322d; }}
section {{ overflow-x: auto; }}
table {{ border-collapse: collapse; width: 100%; }} th, td {{ text-align: left; border-bottom: 1px solid #bcccbe; padding: .35rem; }}
code, td {{ overflow-wrap: anywhere; }} h2 {{ margin-top: 2rem; }}
</style>
<main>
<h1>{report_text(language, "batch.title")}</h1>
<dl><dt>{report_text(language, "common.target_library")}</dt><dd>{escape(result.targetLabel)}</dd><dt>{report_text(language, "batch.batch_id")}</dt><dd>{escape(result.batchId)}</dd>
<dt>{report_text(language, "batch.current_version")}</dt><dd>{result.version}</dd><dt>{report_text(language, "batch.status")}</dt><dd>{report_status(language, "batch", result.status)}</dd></dl>
<p>{summary}</p>
{provenance}
<section><h2>{report_text(language, "batch.section.items")}</h2>
<table><thead><tr><th>{report_text(language, "common.col.kind")}</th><th>{report_text(language, "common.field.name")}</th><th>{report_text(language, "batch.status")}</th><th>{report_text(language, "batch.col.gpcs_id")}</th><th>{report_text(language, "batch.col.original")}</th><th>{report_text(language, "batch.col.source_location")}</th>
<th>{report_text(language, "batch.col.evidence")}</th><th>{report_text(language, "batch.col.receipt")}</th></tr></thead><tbody>{items}</tbody></table></section>
<section><h2>{report_text(language, "batch.section.issues")}</h2>
<table><thead><tr><th>{report_text(language, "batch.col.item")}</th><th>{report_text(language, "common.col.location")}</th><th>{report_text(language, "common.col.code")}</th><th>{report_text(language, "common.col.detail")}</th></tr></thead><tbody>{issues}</tbody></table>
</section>
<section><h2>{report_text(language, "batch.section.files")}</h2>
<table><thead><tr><th>{report_text(language, "batch.col.file")}</th><th>{report_text(language, "batch.col.bytes")}</th><th>SHA-256</th></tr></thead><tbody>{files}</tbody></table></section>
</main></html>"""
