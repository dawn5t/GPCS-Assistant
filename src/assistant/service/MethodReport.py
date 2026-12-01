"""Render Method INPUT provenance, readback, and discrepancies."""

import json
from html import escape

from assistant.contracts.Method import MethodFields
from assistant.infrastructure.MethodDraftStore import MethodReceipt


STATUS_TEXT = {
    'processing': '处理中',
    'blocked': '预检阻断',
    'reservation_conflict': '方法名称已被其他请求占用',
    'rejected': '登记请求被拒绝',
    'uncertain': '登记结果待核对',
    'awaiting_readback': '已取得方法编号，待回读',
    'mismatch': '方法回读有差异',
    'verified': '方法已登记并核验',
    'existing': '等价已有记录',
}


def _values(fields: MethodFields) -> dict[str, str]:
    values = {'name': fields.name, 'author': fields.author, 'date': fields.date}
    for position, step in enumerate(fields.operations):
        values[f'operations.{position}.name'] = step.name
        values[f'operations.{position}.description'] = step.description
    return values


def _cell(value: str | None) -> str:
    return '<td>—</td>' if value is None else f'<td class="value">{escape(value)}</td>'


def render_method_report(receipt: MethodReceipt, origin: str) -> str:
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
    link = (f' <a href="{escape(origin)}/method/{receipt.object_id}">打开方法详情</a>'
            if receipt.object_id else '')
    origins = {'acknowledged': 'GPCS 登记响应', 'catalog': '按目录核对已有记录，登记来源未确认'}
    spec = json.dumps([entry.model_dump() for entry in receipt.frozen.spec], ensure_ascii=False, indent=2)
    payload = json.dumps(receipt.frozen.formal.model_dump(), ensure_ascii=False, indent=2)
    return f"""<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>方法录入 QC</title>
<style>
body {{ max-width: 70rem; margin: 2rem auto; padding: 0 1rem; font: 1rem/1.55 system-ui, sans-serif; color: #18322d; }}
table {{ border-collapse: collapse; width: 100%; }} th, td {{ text-align: left; border-bottom: 1px solid #bcccbe; padding: .35rem; vertical-align: top; }}
td.value, pre {{ white-space: pre-wrap; overflow-wrap: anywhere; }} h2 {{ margin-top: 2rem; }}
</style>
<main>
<h1>方法录入 QC</h1>
<p><strong>{STATUS_TEXT[receipt.status]}</strong></p>
<dl><dt>目标库</dt><dd>{escape(receipt.target_label)}</dd><dt>草稿</dt><dd>{escape(receipt.draft_id)}</dd>
<dt>确认版本</dt><dd>{receipt.version}</dd><dt>登记请求</dt><dd>{escape(receipt.request_id)}</dd>
<dt>方法编号</dt><dd>{identity}{link}</dd><dt>编号来源</dt><dd>{origins.get(receipt.origin, '—')}</dd></dl>
<h2>录入与回读</h2>
<table><thead><tr><th>字段</th><th>原始填写</th><th>确认值</th><th>最近一次回读</th></tr></thead>
<tbody>{rows}</tbody></table>
<h2>预检与回读问题</h2>
<ul>{issues}</ul>
<h2>确认时的目标规格</h2><pre>{escape(spec)}</pre>
<h2>正式 Method INPUT</h2><pre>{escape(payload)}</pre>
</main></html>"""
