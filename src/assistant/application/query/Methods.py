"""Read and present GPCS method records within the current query budget."""
from urllib.parse import quote, urlsplit

from assistant.infrastructure.GPCSClient import GPCS
from assistant.contracts.Failure import Failure
from assistant.application.query.Retrieval import notice, literal


async def method_detail(gpcs: GPCS, result, identity: str, *, expected_name: str | None = None) -> None:
    method = await gpcs.method(identity, expected_name=expected_name)
    result['sources'].append(dict(sourceId=f'method:{method.ID}', entityType='method', entityId=str(method.ID), label=method.name))
    lines = [f'## 实验方法 {literal(method.name)}（编号 {method.ID}）']
    if method.date is not None:
        lines.append(f'日期：{literal(method.date)}')
    if method.author is not None:
        lines.append(f'作者：{literal(method.author)}')
    used = 0
    partial = False
    for number, step in enumerate(method.operations, 1):
        lines.append(f'### {number}. {literal(step.name)}')
        if used + len(step.description) > gpcs.config.method_text_chars:
            partial = True
            lines.append('本步骤正文超出本轮展示范围，请打开方法详情查看完整内容。')
            break
        lines.append(step.description)
        used += len(step.description)
    if not method.operations:
        lines.append('GPCS 未记录操作步骤。')
    if method.references:
        lines.append('### 参考资料')
        for reference in method.references:
            label = ' / '.join(literal(value) for value in (reference.type, reference.namespace, reference.ID, reference.database) if value)
            link = reference.link
            try:
                url = urlsplit(link) if link else None
                safe = url is not None and url.scheme in ('http', 'https') and bool(url.hostname) and url.username is None and not any(ord(char) < 32 for char in link)
            except ValueError:
                safe = False
            if safe:
                encoded_link = quote(link, safe="/:?#@!$&'*,;=+%-._~")
                label = f'[{label}]({encoded_link})'
            elif link:
                label += f'（原链接：{literal(link)}）'
            lines.append('- ' + label)
    if partial:
        notice(result, 'method_text_limit', '仅展示完整步骤；完整方法原文可从来源详情查看。')
    result.update(status='partial' if partial else 'answer', summary='\n\n'.join(lines))


async def method_search(gpcs: GPCS, result, keyword: str) -> None:
    search = await gpcs.search_name('method', keyword)
    partial = not search.complete or len(search.matches) > gpcs.config.name_candidate_limit
    lines = ['## 方法标题匹配']
    for match in search.matches[:gpcs.config.name_candidate_limit]:
        method = await gpcs.method(match.id, expected_name=match.name)
        result['sources'].append(dict(sourceId=f'method:{method.ID}', entityType='method', entityId=str(method.ID), label=method.name))
        lines.append(f'- [{literal(method.name)}](/method/{method.ID})（编号 {method.ID}）')
    if not search.matches:
        lines.append('当前方法标题查找范围内未找到匹配；本次未检索步骤正文。')
    notice(result, 'method_title_match', '按 GPCS 方法标题匹配，可打开详情查看步骤。')
    if partial:
        notice(result, 'name_search_partial', f'本轮已核对 {len(result["sources"])} 个方法，目录未查完或结果超出展示上限。')
    result.update(status='partial' if partial else 'answer' if search.matches else 'empty', summary='\n\n'.join(lines))


async def experiment_method(gpcs: GPCS, result, identity: str, *, expected_name: str | None = None) -> None:
    experiment, _ = await gpcs.experiment_metadata(identity, expected_name=expected_name)
    result['sources'].append(dict(sourceId=f'experiment:{experiment.ID}', entityType='experiment', entityId=str(experiment.ID), label=experiment.name))
    if experiment.methodID in (None, 0, '0', ''):
        result.update(status='empty', summary='GPCS 未登记该实验所用的方法。')
        return
    try:
        await method_detail(gpcs, result, str(experiment.methodID))
    except Failure as exc:
        if exc.status in (401, 403):
            raise
        result.update(status='partial', summary='已核实实验登记的方法，但方法详情当前不可用。')
        notice(result, 'method_unavailable', '可稍后重试或打开实验来源核对登记。')
