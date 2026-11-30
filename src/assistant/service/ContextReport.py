"""Render local original evidence and GPCS Context metadata readback."""

import json
from html import escape

from assistant.infrastructure.ContextDraftStore import ContextReceipt


STATUS_TEXT = {
    'blocked': '预检阻断',
    'reservation_conflict': '背景名称已被其他请求占用',
    'rejected': '登记请求被拒绝',
    'uncertain': '登记结果待核对',
    'awaiting_readback': '已取得背景编号，待回读',
    'mismatch': '背景回读有差异',
    'verified': '遗传背景已登记，公开字段回读通过',
}


def render_context_report(receipt: ContextReceipt, origin: str) -> str:
    actual = receipt.readback
    rows = [
        ('名称', receipt.entered_fields.name, receipt.fields.name, actual.name if actual else '—'),
        ('宿主', receipt.entered_fields.host, receipt.fields.host, actual.host if actual else '—'),
        ('类型', receipt.entered_fields.contextType, receipt.fields.contextType, actual.context_type if actual else '—'),
        ('引用', '—', '[]', json.dumps(actual.references, ensure_ascii=False) if actual else '—'),
    ]
    comparison = ''.join(
        f'<tr><th scope="row">{key}</th><td>{escape(entered)}</td><td>{escape(expected)}</td>'
        f'<td>{escape(stored)}</td></tr>' for key, entered, expected, stored in rows
    )
    issues = ''.join(f'<li><code>{escape(issue.location)} / {escape(issue.code)}</code> {escape(issue.detail)}</li>'
                     for issue in receipt.issues)
    link = (f'<a href="{escape(origin)}/context/{receipt.object_id}">遗传背景 {receipt.object_id}</a>'
            if receipt.object_id else '—')
    evidence = json.dumps(actual.model_dump() if actual else None, ensure_ascii=False, indent=2)
    contract = json.dumps(receipt.frozen.model_dump(), ensure_ascii=False, indent=2)
    return f"""<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>遗传背景录入 QC</title>
<style>
body {{ max-width: 70rem; margin: 2rem auto; padding: 0 1rem; font: 1rem/1.55 system-ui, sans-serif; color: #18322d; }}
table {{ border-collapse: collapse; width: 100%; }} th, td {{ text-align: left; border-bottom: 1px solid #bcccbe; padding: .35rem; }}
td, pre {{ white-space: pre-wrap; overflow-wrap: anywhere; }} h2 {{ margin-top: 2rem; }}
</style>
<main>
<h1>遗传背景录入 QC</h1><p><strong>{STATUS_TEXT[receipt.status]}</strong></p>
<dl><dt>目标库</dt><dd>{escape(receipt.target_label)}</dd><dt>草稿</dt><dd>{escape(receipt.draft_id)}</dd>
<dt>确认版本</dt><dd>{receipt.version}</dd><dt>登记请求</dt><dd>{escape(receipt.request_id)}</dd>
<dt>GPCS 登记响应编号</dt><dd>{link}</dd></dl>
<h2>输入原件</h2>
<p>原件与摘要保存在助手私有记录。GPCS 未提供目标原件下载，公开详情核对涵盖名称、宿主、类型、引用和单元概要。</p>
<dl><dt>原始文件名</dt><dd>{escape(receipt.source.fileName)}</dd><dt>字节数</dt><dd>{receipt.source.size}</dd>
<dt>SHA-256</dt><dd><code>{receipt.source.sha256}</code></dd></dl>
<h2>元数据回读</h2>
<table><thead><tr><th>字段</th><th>原始填写</th><th>确认值</th><th>最近一次回读</th></tr></thead>
<tbody>{comparison}</tbody></table>
<h2>预检与回读问题</h2><ul>{issues}</ul>
<h2>GPCS 详情与单元概要</h2><pre>{escape(evidence)}</pre>
<h2>确认的登记规格与输入</h2><pre>{escape(contract)}</pre>
</main></html>"""
