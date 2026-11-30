"""Read and present GPCS method records within the current query budget."""
from assistant.application.conversation.Reply import text
from urllib.parse import quote, urlsplit

from assistant.infrastructure.GPCSClient import GPCS
from assistant.contracts.Failure import Failure
from assistant.application.query.Retrieval import notice, literal


async def method_detail(gpcs: GPCS, result, identity: str, *, expected_name: str | None = None) -> None:
    method = await gpcs.method(identity, expected_name=expected_name)
    result['sources'].append(dict(sourceId=f'method:{method.ID}', entityType='method', entityId=str(method.ID), label=method.name))
    lines = [text(result['answerLanguage'], 'method_heading', name=literal(method.name), identity=method.ID)]
    if method.date is not None:
        lines.append(text(result['answerLanguage'], 'date', date=literal(method.date)))
    if method.author is not None:
        lines.append(text(result['answerLanguage'], 'author', author=literal(method.author)))
    used = 0
    partial = False
    for number, step in enumerate(method.operations, 1):
        lines.append(f'### {number}. {literal(step.name)}')
        if used + len(step.description) > gpcs.config.method_text_chars:
            partial = True
            lines.append(text(result['answerLanguage'], 'method_step_limit'))
            break
        lines.append(step.description)
        used += len(step.description)
    if not method.operations:
        lines.append(text(result['answerLanguage'], 'no_steps'))
    if method.references:
        lines.append(text(result['answerLanguage'], 'references'))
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
                label += text(result['answerLanguage'], 'original_link', url=literal(link))
            lines.append('- ' + label)
    if partial:
        notice(result, 'method_text_limit', text(result['answerLanguage'], 'method_text_limit'))
    result.update(status='partial' if partial else 'answer', summary='\n\n'.join(lines))


async def method_search(gpcs: GPCS, result, keyword: str, *, exact: bool = False) -> None:
    search = await gpcs.search_name('method', keyword)
    if exact:
        search.matches[:] = [item for item in search.matches if item.name.strip().casefold()==keyword.strip().casefold()]
    partial = not search.complete or len(search.matches) > gpcs.config.name_candidate_limit
    lines = [text(result['answerLanguage'], 'method_title_heading')]
    for match in search.matches[:gpcs.config.name_candidate_limit]:
        method = await gpcs.method(match.id, expected_name=match.name)
        result['sources'].append(dict(sourceId=f'method:{method.ID}', entityType='method', entityId=str(method.ID), label=method.name))
        lines.append(text(result['answerLanguage'], 'method_link', name=literal(method.name), identity=method.ID, identity2=method.ID))
    if not search.matches:
        lines.append(text(result['answerLanguage'], 'method_title_empty'))
    notice(result, 'method_title_match', text(result['answerLanguage'], 'method_title_match'))
    if partial:
        notice(result, 'name_search_partial', text(result['answerLanguage'], 'methods_partial', count=len(result['sources'])))
    result.update(status='partial' if partial else 'answer' if search.matches else 'empty', summary='\n\n'.join(lines))


async def experiment_method(gpcs: GPCS, result, identity: str, *, expected_name: str | None = None, steps: bool = False) -> None:
    experiment, _ = await gpcs.experiment_metadata(identity, expected_name=expected_name)
    result['sources'].append(dict(sourceId=f'experiment:{experiment.ID}', entityType='experiment', entityId=str(experiment.ID), label=experiment.name))
    if experiment.methodID in (None, 0, '0', ''):
        result.update(status='empty', summary=text(result['answerLanguage'], 'method_unregistered'))
        if not steps:
            result['experimentMethod'] = dict(experimentId=str(experiment.ID), methodId=None, methodName=None, registrationState='unregistered')
            display=result.get('display')
            if display is not None:
                if not display['columns']:
                    display['columns']=['methodId','name','source']
                state=('missing' if 'methodID' not in experiment.model_fields_set else
                       'null' if experiment.methodID is None else 'empty' if experiment.methodID=='' else None)
                if state and 'methodId' in display['columns']:
                    display['columnIssues'].append(dict(entityType='experiment',entityId=str(experiment.ID),column='methodId',state=state))
            if experiment.methodID in (0,'0'):
                notice(result,'method_zero_sentinel',
                       'The saved method ID is 0, which denotes an unregistered method in the GPCS legacy format.' if result['answerLanguage']=='en' else
                       '原始方法编号为 0，按 GPCS 旧版约定表示尚未登记方法。')
        return
    try:
        if steps:
            await method_detail(gpcs, result, str(experiment.methodID))
        else:
            method = await gpcs.method(str(experiment.methodID))
            result['sources'].append(dict(sourceId=f'method:{method.ID}', entityType='method', entityId=str(method.ID), label=method.name))
            result['experimentMethod'] = dict(experimentId=str(experiment.ID), methodId=str(method.ID), methodName=method.name, registrationState='verified')
            result.update(status='answer', summary=text(result['answerLanguage'], 'registered_method_brief',
                experiment=experiment.ID, method=method.ID, name=literal(method.name)))
    except Failure as exc:
        if exc.status in (401, 403):
            raise
        result.update(status='partial', summary=text(result['answerLanguage'], 'method_unavailable'))
        if not steps:
            result['experimentMethod'] = dict(experimentId=str(experiment.ID), methodId=str(experiment.methodID), methodName=None, registrationState='unavailable')
        notice(result, 'method_unavailable', text(result['answerLanguage'], 'method_retry'))
