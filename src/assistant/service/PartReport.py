"""Render the confirmed Part and its linked original evidence."""

import json
from html import escape

from assistant.contracts.Part import PART_FUNCTIONALITIES
from assistant.i18n.Catalog import Language, report_origin, report_status, report_text
from assistant.infrastructure.PartDraftStore import PartReceipt


def render_part_report(receipt: PartReceipt, origin: str, *, language: Language = 'zh') -> str:
    readback = receipt.readback
    actual = readback.detail if readback else None
    rows = [
        (report_text(language, 'common.field.name'), receipt.entered_fields.name, receipt.fields.name, actual.name if actual else '—'),
        (report_text(language, 'common.field.type'), receipt.entered_fields.functionality, PART_FUNCTIONALITIES[receipt.fields.functionality],
         actual.functionality if actual else '—'),
        (report_text(language, 'common.field.note'), receipt.entered_fields.note, receipt.fields.note, actual.note if actual else '—'),
        (report_text(language, 'common.field.references'), '—', '[]', json.dumps(actual.references, ensure_ascii=False) if actual else '—'),
    ]
    comparison = ''.join(
        f'<tr><th scope="row">{label}</th><td>{escape(entered)}</td><td>{escape(expected)}</td>'
        f'<td>{escape(stored)}</td></tr>' for label, entered, expected, stored in rows
    )
    issues = ''.join(
        f'<li><code>{escape(item.location)} / {escape(item.code)}</code> {escape(item.detail)}</li>'
        for item in receipt.issues
    )
    detail = (
        f'<a href="{escape(origin)}/part/{receipt.object_id}">{escape(report_text(language, "part.detail_link", object_id=receipt.object_id))}</a>'
        if receipt.object_id else '—'
    )
    originals = [entry.model_dump() for entry in readback.originals] if readback else None
    links = [entry.model_dump() for entry in actual.sourceFiles] if actual else None
    proof = json.dumps({'detailLinks': links, 'originals': originals,
                        'downloadSha256': readback.download_sha256 if readback else None,
                        'downloadSize': readback.download_size if readback else None,
                        'downloadBytesEqual': readback.download_equal if readback else None},
                       ensure_ascii=False, indent=2)
    contract = json.dumps(receipt.frozen.model_dump(), ensure_ascii=False, indent=2)
    naming_rules = receipt.frozen.naming_rules or report_text(language, 'part.naming_rules_na')
    approval = receipt.frozen.naming_approval or report_text(language, 'part.naming_approval_missing')
    return f"""<!doctype html>
<html lang="{report_text(language, "html_lang")}"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{report_text(language, "part.title")}</title>
<style>
body {{ max-width: 70rem; margin: 2rem auto; padding: 0 1rem; font: 1rem/1.55 system-ui, sans-serif; color: #18322d; }}
table {{ border-collapse: collapse; width: 100%; }} th, td {{ text-align: left; border-bottom: 1px solid #bcccbe; padding: .35rem; vertical-align: top; }}
td, pre {{ white-space: pre-wrap; overflow-wrap: anywhere; }} h2 {{ margin-top: 2rem; }}
</style>
<main>
<h1>{report_text(language, "part.title")}</h1><p><strong>{report_status(language, "part", receipt.status)}</strong></p>
<dl><dt>{report_text(language, "common.target_library")}</dt><dd>{escape(receipt.target_label)}</dd><dt>{report_text(language, "common.draft")}</dt><dd>{escape(receipt.draft_id)}</dd>
<dt>{report_text(language, "common.confirmed_version")}</dt><dd>{receipt.version}</dd><dt>{report_text(language, "common.registration_request")}</dt><dd>{escape(receipt.request_id)}</dd>
<dt>{report_text(language, "part.object_id")}</dt><dd>{detail}</dd><dt>{report_text(language, "common.id_origin")}</dt><dd>{report_origin(language, receipt.origin)}</dd>
<dt>{report_text(language, "part.naming_rules")}</dt><dd>{escape(naming_rules)}</dd>
<dt>{report_text(language, "part.naming_approval")}</dt><dd>{escape(approval)}</dd></dl>
<h2>{report_text(language, "common.section.input_original")}</h2>
<dl><dt>{report_text(language, "common.original_filename")}</dt><dd>{escape(receipt.source.fileName)}</dd><dt>{report_text(language, "common.byte_size")}</dt><dd>{receipt.source.size}</dd>
<dt>SHA-256</dt><dd><code>{receipt.source.sha256}</code></dd>
<dt>{report_text(language, "part.matched_label")}</dt><dd>{escape(receipt.source.matchedLabel or '—')}</dd></dl>
<h2>{report_text(language, "common.section.metadata_readback")}</h2>
<table><thead><tr><th>{report_text(language, "common.field")}</th><th>{report_text(language, "common.col.entered")}</th><th>{report_text(language, "common.col.confirmed")}</th><th>{report_text(language, "common.col.readback")}</th></tr></thead>
<tbody>{comparison}</tbody></table>
<h2>{report_text(language, "common.section.issues")}</h2><ul>{issues}</ul>
<h2>{report_text(language, "part.section.gpcs_originals")}</h2><pre>{escape(proof)}</pre>
<h2>{report_text(language, "common.section.confirmed_contract")}</h2><pre>{escape(contract)}</pre>
</main></html>"""
