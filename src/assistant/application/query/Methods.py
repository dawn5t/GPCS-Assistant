"""Read and present GPCS method records within the current query budget."""
from dataclasses import dataclass
from hashlib import sha256
import json
from urllib.parse import quote, urlsplit
from uuid import uuid4

from assistant.infrastructure.GPCSClient import GPCS
from assistant.contracts.Failure import Failure
from assistant.application.query.Retrieval import notice, literal
from assistant.i18n.Catalog import text


@dataclass(frozen=True)
class MethodTitlePageState:
    token: str
    query_id: str
    offset: int
    page: int
    total: int
    generation: str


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


def _title_generation(matches: list, complete: bool) -> str:
    payload = json.dumps(
        {'complete': complete, 'items': [[item.id, item.name] for item in matches]},
        ensure_ascii=False,
        separators=(',', ':'),
    )
    return sha256(payload.encode('utf-8')).hexdigest()


async def method_search(
    gpcs: GPCS,
    result,
    keyword: str,
    *,
    exact: bool = False,
    all_results: bool = False,
    state: MethodTitlePageState | None = None,
    query_id: str | None = None,
) -> MethodTitlePageState | None:
    search = await gpcs.search_name('method', keyword)
    if exact:
        search.matches[:] = [item for item in search.matches if item.name.strip().casefold() == keyword.strip().casefold()]
    generation = _title_generation(search.matches, search.complete)
    if state is not None and state.generation != generation:
        raise Failure(409, 'search_changed', 'Method catalog changed between pages.', message_key='index_changed')

    lines = [text(result['answerLanguage'], 'method_title_heading')]
    if not all_results and state is None:
        partial = not search.complete or len(search.matches) > gpcs.config.name_candidate_limit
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
        return None

    offset = state.offset if state is not None else 0
    page_number = (state.page + 1) if state is not None else 1
    active_query_id = state.query_id if state is not None else (query_id or '')
    pending_matches = search.matches[offset:]
    remaining_budget = max(0, gpcs.http_limit - gpcs.calls)
    if pending_matches and remaining_budget == 0:
        raise Failure(422, 'tool_budget', 'HTTP call budget exhausted before verifying matched methods.')
    selected = pending_matches[:remaining_budget]
    for match in selected:
        method = await gpcs.method(match.id, expected_name=match.name)
        result['sources'].append(dict(sourceId=f'method:{method.ID}', entityType='method', entityId=str(method.ID), label=method.name))
        lines.append(text(result['answerLanguage'], 'method_link', name=literal(method.name), identity=method.ID, identity2=method.ID))
    if not search.matches:
        lines.append(text(result['answerLanguage'], 'method_title_empty'))
    notice(result, 'method_title_match', text(result['answerLanguage'], 'method_title_match'))

    next_offset = offset + len(selected)
    has_more = next_offset < len(search.matches)
    partial = has_more or not search.complete
    if partial:
        notice(result, 'name_search_partial', text(result['answerLanguage'], 'methods_partial', count=len(result['sources'])))

    next_state: MethodTitlePageState | None = None
    if has_more or state is not None:
        if has_more:
            next_state = MethodTitlePageState(
                token=str(uuid4()),
                query_id=active_query_id,
                offset=next_offset,
                page=page_number,
                total=len(search.matches),
                generation=generation,
            )
        result['methodSearch'] = dict(
            page=page_number,
            pageSize=len(selected),
            total=len(search.matches),
            hasMore=has_more,
            generation=generation,
            queryId=active_query_id or None,
            nextCursor=next_state.token if next_state is not None else None,
        )
    result.update(status='partial' if partial else 'answer' if result['sources'] else 'empty', summary='\n\n'.join(lines))
    return next_state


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
                notice(result, 'method_zero_sentinel', text(result['answerLanguage'], 'method_zero_sentinel_legacy'))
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
