"""Render Method INPUT provenance, readback, and discrepancies."""

import json
from html import escape

from assistant.contracts.Method import MethodFields
from assistant.i18n.Catalog import Language, report_origin, report_status, report_text
from assistant.infrastructure.MethodDraftStore import MethodReceipt


def _values(fields: MethodFields) -> dict[str, str]:
    values = {'name': fields.name, 'author': fields.author, 'date': fields.date}
    for position, step in enumerate(fields.operations):
        values[f'operations.{position}.name'] = step.name
        values[f'operations.{position}.description'] = step.description
    return values


def _cell(value: str | None) -> str:
    return '<td>—</td>' if value is None else f'<td class="value">{escape(value)}</td>'


def render_method_report(receipt: MethodReceipt, origin: str, *, language: Language = 'zh') -> str:
    source, expected = _values(receipt.source), _values(receipt.fields)
    detail = receipt.readback
    actual = _values(detail) if detail else {}
    expected['references'] = '[]'
    if detail:
        actual['references'] = json.dumps(detail.references, ensure_ascii=False)
    paths = list(dict.fromkeys((*source, *expected, *actual)))
    rows = ''.join(
        f'<tr><th scope="row">{escape(path)}</th>{_cell(source.get(path))}'
        f'{_cell(expected.get(path))}{_cell(actual.get(path))}</tr>' for path in paths
    )
    issues = ''.join(
        f'<li><code>{escape(item.location)} / {escape(item.code)}</code> {escape(item.detail)}</li>'
        for item in receipt.issues
    )
    identity = str(receipt.object_id) if receipt.object_id else '—'
    link = (
        f' <a href="{escape(origin)}/method/{receipt.object_id}">{report_text(language, "method.open_detail")}</a>'
        if receipt.object_id else ''
    )
    spec = json.dumps([entry.model_dump() for entry in receipt.frozen.spec], ensure_ascii=False, indent=2)
    payload = json.dumps(receipt.frozen.formal.model_dump(), ensure_ascii=False, indent=2)
    return f"""<!doctype html>
<html lang="{report_text(language, "html_lang")}"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{report_text(language, "method.title")}</title>
<style>
body {{ max-width: 70rem; margin: 2rem auto; padding: 0 1rem; font: 1rem/1.55 system-ui, sans-serif; color: #18322d; }}
table {{ border-collapse: collapse; width: 100%; }} th, td {{ text-align: left; border-bottom: 1px solid #bcccbe; padding: .35rem; vertical-align: top; }}
td.value, pre {{ white-space: pre-wrap; overflow-wrap: anywhere; }} h2 {{ margin-top: 2rem; }}
</style>
<main>
<h1>{report_text(language, "method.title")}</h1>
<p><strong>{report_status(language, "method", receipt.status)}</strong></p>
<dl><dt>{report_text(language, "common.target_library")}</dt><dd>{escape(receipt.target_label)}</dd><dt>{report_text(language, "common.draft")}</dt><dd>{escape(receipt.draft_id)}</dd>
<dt>{report_text(language, "common.confirmed_version")}</dt><dd>{receipt.version}</dd><dt>{report_text(language, "common.registration_request")}</dt><dd>{escape(receipt.request_id)}</dd>
<dt>{report_text(language, "method.object_id")}</dt><dd>{identity}{link}</dd><dt>{report_text(language, "common.id_origin")}</dt><dd>{report_origin(language, receipt.origin)}</dd></dl>
<h2>{report_text(language, "method.section.readback")}</h2>
<table><thead><tr><th>{report_text(language, "common.field")}</th><th>{report_text(language, "common.col.entered")}</th><th>{report_text(language, "common.col.confirmed")}</th><th>{report_text(language, "common.col.readback")}</th></tr></thead>
<tbody>{rows}</tbody></table>
<h2>{report_text(language, "common.section.issues")}</h2>
<ul>{issues}</ul>
<h2>{report_text(language, "method.section.spec")}</h2><pre>{escape(spec)}</pre>
<h2>{report_text(language, "method.section.formal")}</h2><pre>{escape(payload)}</pre>
</main></html>"""
