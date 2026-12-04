"""Render local original evidence and GPCS Context metadata readback."""

import json
from html import escape

from assistant.i18n.Catalog import Language, report_status, report_text
from assistant.infrastructure.ContextDraftStore import ContextReceipt


def render_context_report(receipt: ContextReceipt, origin: str, *, language: Language = 'zh') -> str:
    actual = receipt.readback
    rows = [
        (report_text(language, 'common.field.name'), receipt.entered_fields.name, receipt.fields.name, actual.name if actual else '—'),
        (report_text(language, 'common.field.host'), receipt.entered_fields.host, receipt.fields.host, actual.host if actual else '—'),
        (report_text(language, 'common.field.type'), receipt.entered_fields.contextType, receipt.fields.contextType, actual.context_type if actual else '—'),
        (report_text(language, 'common.field.references'), '—', '[]', json.dumps(actual.references, ensure_ascii=False) if actual else '—'),
    ]
    comparison = ''.join(
        f'<tr><th scope="row">{key}</th><td>{escape(entered)}</td><td>{escape(expected)}</td>'
        f'<td>{escape(stored)}</td></tr>' for key, entered, expected, stored in rows
    )
    issues = ''.join(f'<li><code>{escape(issue.location)} / {escape(issue.code)}</code> {escape(issue.detail)}</li>'
                     for issue in receipt.issues)
    link = (
        f'<a href="{escape(origin)}/context/{receipt.object_id}">{escape(report_text(language, "context.detail_link", object_id=receipt.object_id))}</a>'
        if receipt.object_id else '—'
    )
    evidence = json.dumps(actual.model_dump() if actual else None, ensure_ascii=False, indent=2)
    contract = json.dumps(receipt.frozen.model_dump(), ensure_ascii=False, indent=2)
    return f"""<!doctype html>
<html lang="{report_text(language, "html_lang")}"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{report_text(language, "context.title")}</title>
<style>
body {{ max-width: 70rem; margin: 2rem auto; padding: 0 1rem; font: 1rem/1.55 system-ui, sans-serif; color: #18322d; }}
table {{ border-collapse: collapse; width: 100%; }} th, td {{ text-align: left; border-bottom: 1px solid #bcccbe; padding: .35rem; }}
td, pre {{ white-space: pre-wrap; overflow-wrap: anywhere; }} h2 {{ margin-top: 2rem; }}
</style>
<main>
<h1>{report_text(language, "context.title")}</h1><p><strong>{report_status(language, "context", receipt.status)}</strong></p>
<dl><dt>{report_text(language, "common.target_library")}</dt><dd>{escape(receipt.target_label)}</dd><dt>{report_text(language, "common.draft")}</dt><dd>{escape(receipt.draft_id)}</dd>
<dt>{report_text(language, "common.confirmed_version")}</dt><dd>{receipt.version}</dd><dt>{report_text(language, "common.registration_request")}</dt><dd>{escape(receipt.request_id)}</dd>
<dt>{report_text(language, "context.response_id")}</dt><dd>{link}</dd></dl>
<h2>{report_text(language, "common.section.input_original")}</h2>
<p>{report_text(language, "context.original_note")}</p>
<dl><dt>{report_text(language, "common.original_filename")}</dt><dd>{escape(receipt.source.fileName)}</dd><dt>{report_text(language, "common.byte_size")}</dt><dd>{receipt.source.size}</dd>
<dt>SHA-256</dt><dd><code>{receipt.source.sha256}</code></dd></dl>
<h2>{report_text(language, "common.section.metadata_readback")}</h2>
<table><thead><tr><th>{report_text(language, "common.field")}</th><th>{report_text(language, "common.col.entered")}</th><th>{report_text(language, "common.col.confirmed")}</th><th>{report_text(language, "common.col.readback")}</th></tr></thead>
<tbody>{comparison}</tbody></table>
<h2>{report_text(language, "common.section.issues")}</h2><ul>{issues}</ul>
<h2>{report_text(language, "context.section.gpcs_detail")}</h2><pre>{escape(evidence)}</pre>
<h2>{report_text(language, "common.section.confirmed_contract")}</h2><pre>{escape(contract)}</pre>
</main></html>"""
