"""Render the confirmed Part and its linked original evidence."""

import json
from html import escape

from assistant.contracts.Part import PART_FUNCTIONALITIES
from assistant.infrastructure.PartDraftStore import PartReceipt


STATUS_TEXT = {
    'processing': '处理中',
    'blocked': '预检阻断',
    'reservation_conflict': '元件名称已被其他请求占用',
    'rejected': '登记请求被拒绝',
    'uncertain': '登记结果待核对',
    'awaiting_readback': '已取得元件编号，待回读',
    'mismatch': '元件回读或原件有差异',
    'verified': '元件已登记并核验',
    'existing': '等价已有记录',
}


def render_part_report(receipt: PartReceipt, origin: str) -> str:
    readback = receipt.readback
    actual = readback.detail if readback else None
    rows = [
        ('名称', receipt.entered_fields.name, receipt.fields.name, actual.name if actual else '—'),
        ('类型', receipt.entered_fields.functionality, PART_FUNCTIONALITIES[receipt.fields.functionality],
         actual.functionality if actual else '—'),
        ('说明', receipt.entered_fields.note, receipt.fields.note, actual.note if actual else '—'),
        ('引用', '—', '[]', json.dumps(actual.references, ensure_ascii=False) if actual else '—'),
    ]
    comparison = ''.join(
        f'<tr><th scope="row">{label}</th><td>{escape(entered)}</td><td>{escape(expected)}</td>'
        f'<td>{escape(stored)}</td></tr>' for label, entered, expected, stored in rows
    )
    issues = ''.join(
        f'<li><code>{escape(item.location)} / {escape(item.code)}</code> {escape(item.detail)}</li>'
        for item in receipt.issues
    )
    detail = (f'<a href="{escape(origin)}/part/{receipt.object_id}">元件 {receipt.object_id}</a>'
              if receipt.object_id else '—')
    provenance = {'acknowledged': 'GPCS 登记响应', 'catalog': '按目录核对已有记录，登记来源未确认'}
    originals = [entry.model_dump() for entry in readback.originals] if readback else None
    links = [entry.model_dump() for entry in actual.sourceFiles] if actual else None
    proof = json.dumps({'detailLinks': links, 'originals': originals,
                        'downloadSha256': readback.download_sha256 if readback else None,
                        'downloadSize': readback.download_size if readback else None,
                        'downloadBytesEqual': readback.download_equal if readback else None},
                       ensure_ascii=False, indent=2)
    contract = json.dumps(receipt.frozen.model_dump(), ensure_ascii=False, indent=2)
    naming_rules = receipt.frozen.naming_rules or '不适用'
    approval = receipt.frozen.naming_approval or '该历史回执未保存名称审批依据'
    return f"""<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>元件录入 QC</title>
<style>
body {{ max-width: 70rem; margin: 2rem auto; padding: 0 1rem; font: 1rem/1.55 system-ui, sans-serif; color: #18322d; }}
table {{ border-collapse: collapse; width: 100%; }} th, td {{ text-align: left; border-bottom: 1px solid #bcccbe; padding: .35rem; vertical-align: top; }}
td, pre {{ white-space: pre-wrap; overflow-wrap: anywhere; }} h2 {{ margin-top: 2rem; }}
</style>
<main>
<h1>元件录入 QC</h1><p><strong>{STATUS_TEXT[receipt.status]}</strong></p>
<dl><dt>目标库</dt><dd>{escape(receipt.target_label)}</dd><dt>草稿</dt><dd>{escape(receipt.draft_id)}</dd>
<dt>确认版本</dt><dd>{receipt.version}</dd><dt>登记请求</dt><dd>{escape(receipt.request_id)}</dd>
<dt>元件编号</dt><dd>{detail}</dd><dt>编号来源</dt><dd>{provenance.get(receipt.origin, '—')}</dd>
<dt>参照命名规则</dt><dd>{escape(naming_rules)}</dd>
<dt>名称审批依据</dt><dd>{escape(approval)}</dd></dl>
<h2>输入原件</h2>
<dl><dt>原始文件名</dt><dd>{escape(receipt.source.fileName)}</dd><dt>字节数</dt><dd>{receipt.source.size}</dd>
<dt>SHA-256</dt><dd><code>{receipt.source.sha256}</code></dd>
<dt>源标签</dt><dd>{escape(receipt.source.matchedLabel or '—')}</dd></dl>
<h2>元数据回读</h2>
<table><thead><tr><th>字段</th><th>原始填写</th><th>确认值</th><th>最近一次回读</th></tr></thead>
<tbody>{comparison}</tbody></table>
<h2>预检与回读问题</h2><ul>{issues}</ul>
<h2>GPCS 原件回读</h2><pre>{escape(proof)}</pre>
<h2>确认的登记规格与输入</h2><pre>{escape(contract)}</pre>
</main></html>"""
