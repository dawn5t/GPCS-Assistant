"""Render the QC report from a durable receipt."""

from html import escape

from assistant.i18n.Catalog import Language, report_advisory_label, report_status, report_text
from assistant.infrastructure.UploadReceipt import Receipt


def render_report(receipt: Receipt, origin: str, *, language: Language = 'zh') -> str:
    records = receipt.expected.records if receipt.expected else []
    measurements = len(records)
    samples = len({record.sampleID for record in records})
    source_rows = len({location.split(':')[-1] for location in receipt.locations.values()})
    issues = ''.join(
        f'<tr><td>{escape(issue.location)}</td><td>{escape(issue.code)}</td><td>{escape(issue.detail)}</td></tr>'
        for issue in receipt.issues
    )
    exclusions = ''.join(
        f'<tr><td>{escape(item.location)}</td><td>{escape(item.recordId)}</td><td>{escape(item.reason)}</td></tr>'
        for item in receipt.exclusions
    )
    objects = ''.join(
        f'<tr><td>{escape(kind)}</td><td>{escape(alias)}</td><td>{escape(target.name)} ({target.id})</td></tr>'
        for kind, aliases in receipt.objects.items() for alias, target in aliases.items()
    )
    links = ''
    if receipt.linked_references:
        method_field = report_text(language, 'experiment.method_field')
        rows = ''.join(
            f'<tr><td>{escape(link.kind)}</td><td>{escape(link.alias if link.alias is not None else method_field)}</td>'
            f'<td>{escape(link.objectName)} ({link.objectId})</td><td><a href="{escape(link.reportUrl)}">'
            f'{escape(link.requestId)}</a></td></tr>' for link in receipt.linked_references
        )
        links = (
            f'<h2>{report_text(language, "experiment.section.linked_references")}</h2>'
            f'<table><thead><tr><th>{report_text(language, "common.col.kind")}</th><th>{report_text(language, "experiment.col.source_or_field")}</th>'
            f'<th>{report_text(language, "experiment.col.target_id")}</th><th>{report_text(language, "experiment.col.object_qc")}</th></tr></thead>'
            f'<tbody>{rows}</tbody></table>'
        )
    values = ''.join(
        f'<tr><td>{escape(receipt.locations[row.ID])}</td><td>{escape(row.ID)}</td>'
        f'<td>{escape(row.sampleID)}</td><td>{escape(row.name)}</td><td>{escape(str(row.value))} '
        f'{escape(row.unit)}</td><td>{row.contextID}</td><td>{escape(", ".join(map(str, row.partIDs)))}</td></tr>'
        for row in records
    )
    revision = ''
    if receipt.draft_version is not None:
        fields = receipt.expected
        metadata = (
            f'<dt>{report_text(language, "common.author")}</dt><dd>{escape(fields.author)}</dd>'
            f'<dt>{report_text(language, "common.date")}</dt><dd>{escape(fields.date)}</dd>'
            f'<dt>{report_text(language, "experiment.method_id")}</dt><dd>{fields.methodID}</dd>'
            if fields else ''
        )
        changes = ''.join(
            f'<tr><td>{escape(change.field)}</td><td>{escape(str(change.before))}</td>'
            f'<td>{escape(str(change.after))}</td><td>{escape(change.source)}</td></tr>'
            for change in receipt.changes
        )
        revision = (
            f'<h2>{report_text(language, "experiment.section.confirmed_draft")}</h2>'
            f'<dl><dt>{report_text(language, "common.version")}</dt><dd>{receipt.draft_version}</dd>{metadata}</dl>'
            f'<table><thead><tr><th>{report_text(language, "common.field")}</th><th>{report_text(language, "experiment.col.before")}</th>'
            f'<th>{report_text(language, "experiment.col.after")}</th><th>{report_text(language, "common.source")}</th>'
            f'</tr></thead><tbody>{changes}</tbody></table>'
        )
    experiment_id = str(receipt.experiment_id) if receipt.experiment_id else '—'
    detail = (
        f' <a href="{escape(origin)}/experiment/{receipt.experiment_id}">{report_text(language, "experiment.open_detail")}</a>'
        if receipt.experiment_id else ''
    )
    advisories = ''
    if receipt.sample_statistics_advisories:
        adv_rows = ''.join(
            f'<tr><td>{escape(report_advisory_label(language, item.code))}</td>'
            f'<td>{escape(", ".join(item.missingFields)) or "—"}</td><td>{escape(item.detail)}</td></tr>'
            for item in receipt.sample_statistics_advisories
        )
        advisories = (
            f'<h2>{report_text(language, "common.section.sample_statistics_advisories")}</h2>'
            f'<table><thead><tr><th>{report_text(language, "common.col.code")}</th>'
            f'<th>{report_text(language, "common.col.missing_fields")}</th>'
            f'<th>{report_text(language, "common.col.detail")}</th></tr></thead>'
            f'<tbody>{adv_rows}</tbody></table>'
        )
    summary = escape(report_text(
        language,
        'experiment.summary',
        source_rows=source_rows,
        exclusions=len(receipt.exclusions),
        samples=samples,
        measurements=measurements,
    ))
    return f"""<!doctype html>
<html lang="{report_text(language, "html_lang")}"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{report_text(language, "experiment.title")}</title>
<style>
body {{ max-width: 70rem; margin: 2rem auto; padding: 0 1rem; font: 1rem/1.55 system-ui, sans-serif; color: #18322d; }}
table {{ border-collapse: collapse; width: 100%; }} th, td {{ text-align: left; border-bottom: 1px solid #bcccbe; padding: .35rem; }}
code, td {{ overflow-wrap: anywhere; }} h2 {{ margin-top: 2rem; }}
</style>
<main>
<h1>{report_text(language, "experiment.title")}</h1>
<p><strong>{report_status(language, "experiment", receipt.status)}</strong></p>
<dl><dt>{report_text(language, "common.target_library")}</dt><dd>{escape(receipt.target_label)}</dd><dt>{report_text(language, "experiment.experiment_id")}</dt><dd>{experiment_id}{detail}</dd>
<dt>{report_text(language, "experiment.source_file")}</dt><dd>{escape(receipt.filename)}</dd><dt>{report_text(language, "experiment.source_sha256")}</dt><dd><code>{receipt.source_sha256}</code></dd>
<dt>{report_text(language, "experiment.payload_sha256")}</dt><dd><code>{receipt.payload_sha256 or '—'}</code></dd></dl>
<p>{summary}</p>
{revision}
{advisories}
<h2>{report_text(language, "common.section.issues")}</h2>
<table><thead><tr><th>{report_text(language, "common.col.location")}</th><th>{report_text(language, "common.col.code")}</th><th>{report_text(language, "common.col.detail")}</th></tr></thead><tbody>{issues}</tbody></table>
<h2>{report_text(language, "experiment.section.exclusions")}</h2>
<table><thead><tr><th>{report_text(language, "common.col.location")}</th><th>{report_text(language, "common.col.record")}</th><th>{report_text(language, "experiment.col.reason")}</th></tr></thead><tbody>{exclusions}</tbody></table>
<h2>{report_text(language, "experiment.section.object_map")}</h2>
<table><thead><tr><th>{report_text(language, "common.col.kind")}</th><th>{report_text(language, "experiment.col.alias")}</th><th>{report_text(language, "experiment.col.target_id")}</th></tr></thead><tbody>{objects}</tbody></table>
{links}
<h2>{report_text(language, "experiment.section.measurements")}</h2>
<table><thead><tr><th>{report_text(language, "experiment.col.location_col_row")}</th><th>{report_text(language, "experiment.col.measurement_id")}</th><th>{report_text(language, "common.col.sample")}</th><th>{report_text(language, "common.col.measurement")}</th>
<th>{report_text(language, "experiment.col.value")}</th><th>Context</th><th>Part</th></tr></thead><tbody>{values}</tbody></table>
</main></html>"""
