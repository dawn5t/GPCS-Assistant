"""Render the QC report from a durable receipt."""

from html import escape

from assistant.infrastructure.UploadReceipt import Receipt


STATUS_TEXT = {
    'processing': '处理中',
    'blocked': '预检阻断',
    'reservation_conflict': '实验冲突，未发起新登记',
    'rejected': '登记请求被拒绝',
    'uncertain': '登记结果待核对',
    'awaiting_readback': '已取得实验编号，待回读',
    'mismatch': '已取得实验编号，回读有差异',
    'verified': '上传并核验通过',
    'existing': '已有记录核验通过',
}


def render_report(receipt: Receipt, origin: str) -> str:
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
        rows = ''.join(
            f'<tr><td>{escape(link.kind)}</td><td>{escape(link.alias if link.alias is not None else "方法字段")}</td>'
            f'<td>{escape(link.objectName)} ({link.objectId})</td><td><a href="{escape(link.reportUrl)}">'
            f'{escape(link.requestId)}</a></td></tr>' for link in receipt.linked_references
        )
        links = ('<h2>回填依据</h2><table><thead><tr><th>类型</th><th>源称或字段</th><th>目标名称与 GPCS ID</th>'
                 f'<th>对象登记 QC</th></tr></thead><tbody>{rows}</tbody></table>')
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
            f'<dt>作者</dt><dd>{escape(fields.author)}</dd><dt>日期</dt><dd>{escape(fields.date)}</dd>'
            f'<dt>方法编号</dt><dd>{fields.methodID}</dd>'
            if fields else ''
        )
        changes = ''.join(
            f'<tr><td>{escape(change.field)}</td><td>{escape(str(change.before))}</td>'
            f'<td>{escape(str(change.after))}</td><td>{escape(change.source)}</td></tr>'
            for change in receipt.changes
        )
        revision = (f'<h2>确认草稿</h2><dl><dt>版本</dt><dd>{receipt.draft_version}</dd>{metadata}</dl>'
                    '<table><thead><tr><th>字段</th><th>原值</th><th>修订值</th><th>来源</th>'
                    f'</tr></thead><tbody>{changes}</tbody></table>')
    experiment_id = str(receipt.experiment_id) if receipt.experiment_id else '—'
    detail = (f' <a href="{escape(origin)}/experiment/{receipt.experiment_id}">打开实验详情</a>'
              if receipt.experiment_id else '')
    return f"""<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>实验录入 QC</title>
<style>
body {{ max-width: 70rem; margin: 2rem auto; padding: 0 1rem; font: 1rem/1.55 system-ui, sans-serif; color: #18322d; }}
table {{ border-collapse: collapse; width: 100%; }} th, td {{ text-align: left; border-bottom: 1px solid #bcccbe; padding: .35rem; }}
code, td {{ overflow-wrap: anywhere; }} h2 {{ margin-top: 2rem; }}
</style>
<main>
<h1>实验录入 QC</h1>
<p><strong>{STATUS_TEXT[receipt.status]}</strong></p>
<dl><dt>目标库</dt><dd>{escape(receipt.target_label)}</dd><dt>实验编号</dt><dd>{experiment_id}{detail}</dd>
<dt>源文件</dt><dd>{escape(receipt.filename)}</dd><dt>源文件 SHA-256</dt><dd><code>{receipt.source_sha256}</code></dd>
<dt>正式数据与元数据 SHA-256</dt><dd><code>{receipt.payload_sha256 or '—'}</code></dd></dl>
<p>纳入记录 {source_rows}，源 QC 排除 {len(receipt.exclusions)}，唯一样本 {samples}，测量 {measurements}。</p>
{revision}
<h2>预检与回读问题</h2>
<table><thead><tr><th>位置</th><th>类型</th><th>说明</th></tr></thead><tbody>{issues}</tbody></table>
<h2>源 QC 排除</h2>
<table><thead><tr><th>位置</th><th>记录</th><th>原因</th></tr></thead><tbody>{exclusions}</tbody></table>
<h2>对象映射</h2>
<table><thead><tr><th>类型</th><th>源称</th><th>目标名称与 GPCS ID</th></tr></thead><tbody>{objects}</tbody></table>
{links}
<h2>正式测量及来源</h2>
<table><thead><tr><th>位置（列:行）</th><th>测量 ID</th><th>样本</th><th>测量</th>
<th>值</th><th>Context</th><th>Part</th></tr></thead><tbody>{values}</tbody></table>
</main></html>"""
