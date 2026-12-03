"""Read explicitly requested public fields, preserving values and visible segments."""
import json
from hashlib import sha256
import operator
import re

from assistant.contracts.Contracts import VisibleField, VisibleFields
from assistant.contracts.Failure import Failure
from assistant.i18n.Catalog import field_label, nested_key_label, text
from assistant.infrastructure.VisibleData import public_field
from assistant.application.query.Measurements import competing_record_id
from assistant.application.query.Retrieval import literal


def readable(value, depth=0, language='zh'):
    if value is None:
        return text(language, 'unknown')
    if isinstance(value, dict):
        return '\n'.join('  ' * depth + nested_key_label(language, key) + '：' + readable(item, depth + 1, language)
                         for key, item in value.items()) or text(language, 'no_records')
    if isinstance(value, list):
        return '\n'.join('  ' * depth + f'{index + 1}. ' + readable(item, depth + 1, language)
                         for index, item in enumerate(value)) or text(language, 'no_records')
    return str(value)


async def visible_fields(gpcs, result, obj, question: str, names: list[str], *, segment: int | None = None,
                         expected_signature: str | None = None, record_id: str | None = None,
                         operand_texts: tuple[str, ...] = ()) -> None:
    data = await gpcs.detail(obj['type'], obj['id'], expected_name=obj.get('name'), target_detail=True)
    if 'sequenceLength' in names:
        if isinstance(data.get('sequence'), str):
            data['sequenceLength'] = len(data['sequence'])
        elif 'sequence' in data:
            data['sequenceLength'] = None
    if 'relationships' in names:
        match = re.search(r'第([1-9][0-9]*)页|\bpage\s+([1-9][0-9]*)', question, re.I)
        relationship = await gpcs.structural_page(obj['type'], obj['id'], int(next(v for v in match.groups() if v)) if match else 1)
        data['relationships'] = relationship.model_dump()
        if relationship.partial or relationship.pagination.hasMore:
            result['notices'].append(dict(code='relationship_fields_partial', text=text(result['answerLanguage'], 'relationship_fields_partial')))
    if 'records' in names:
        match = re.search(r'记录\s*ID\s*[:=]\s*([A-Za-z0-9_.:-]+)', question, re.I)
        if record_id is not None or match:
            selected_id=record_id if record_id is not None else match[1]
            records = data.get('records')
            if not isinstance(records, list):
                raise Failure(502, 'upstream_invalid', 'Experiment records list is missing or invalid.')
            if competing_record_id(records, selected_id, operand_texts):
                result.update(status='clarification', summary=text(result['answerLanguage'], 'record_ambiguous'))
                return
            data['records'] = [row for row in records if row.get('ID') == selected_id]
    if 'originals' in names:
        originals = await gpcs.originals(obj['id'])
        data['originals'] = [item.model_dump() for item in originals.items]
    fields = [VisibleField(name=name, value=public_field(name, data.get(name)),
              state='missing' if name not in data else 'null' if data[name] is None else 'present') for name in names]
    signature=sha256(json.dumps([f.model_dump() for f in fields],ensure_ascii=False,sort_keys=True).encode()).hexdigest()
    if expected_signature is not None and signature!=expected_signature:
        raise Failure(409, 'search_changed', 'Visible fields digest changed between segments.')
    result['_continuationGeneration']=signature
    limit = gpcs.config.visible_text_chars
    segments: list[list[VisibleField]] = []
    current: list[VisibleField] = []
    used = 0
    for item in fields:
        raw = item.value if isinstance(item.value, str) else json.dumps(item.value, ensure_ascii=False, separators=(',', ':'))
        if len(raw) > limit:
            if current:
                segments.append(current)
                current, used = [], 0
            for offset in range(0, len(raw), limit):
                segments.append([VisibleField(name=item.name, state=item.state, value=raw[offset:offset + limit],
                    representation='text-fragment' if isinstance(item.value, str) else 'json-fragment',
                    offset=offset, totalCharacters=len(raw))])
        else:
            if current and used + len(raw) > limit:
                segments.append(current)
                current, used = [], 0
            current.append(item)
            used += len(raw)
    if current:
        segments.append(current)
    pages = max(1, len(segments))
    match = re.search(r'第\s*([1-9][0-9]*)\s*段|\bsegment\s+([1-9][0-9]*)', question, re.I)
    page = segment if segment is not None else int(next(v for v in match.groups() if v)) if match else 1
    if page > pages:
        result.update(status='clarification', summary=text(result['answerLanguage'], 'segment_invalid', count=pages))
        return
    shown = segments[page - 1] if segments else []
    lines = []
    for item in shown:
        value = text(result['answerLanguage'], 'field_missing') if item.state == 'missing' else text(result['answerLanguage'], 'unknown') if item.state == 'null' else readable(item.value, language=result['answerLanguage'])
        label = field_label(result['answerLanguage'], obj['type'], item.name)
        if item.representation != 'value':
            label += text(result['answerLanguage'], 'characters', start=item.offset + 1, end=item.offset + len(item.value), total=item.totalCharacters)
        lines.append(label + ':\n' + value)
    summary = f'## {literal(data["name"])}\n\n' + '\n'.join('> ' + literal(line) for line in '\n\n'.join(lines).splitlines())
    if pages > 1:
        summary += text(result['answerLanguage'], 'segments', page=page, pages=pages, next_page=min(page + 1, pages))
    result.update(status='partial' if pages > 1 or any(n['code'] == 'relationship_fields_partial' for n in result['notices']) else 'answer', summary=summary,
                  visibleFields=VisibleFields(entityType=obj['type'], entityId=obj['id'], fields=shown,
                                             page=page, pageCount=pages).model_dump())
    result['sources'].append(dict(sourceId=obj['type'] + ':' + obj['id'], entityType=obj['type'],
                                  entityId=obj['id'], label=data['name']))


async def legacy_method_body_search(gpcs, result, term: str) -> None:
    rows = await gpcs.catalog_page('method', 1)
    complete = len(rows) < gpcs.config.page_size
    lines = []
    for row in rows:
        if gpcs.calls >= gpcs.http_limit or len(result['sources']) >= gpcs.config.name_candidate_limit:
            complete = False
            break
        method = await gpcs.method(str(row.ID), expected_name=row.name)
        matches = [(index, step) for index, step in enumerate(method.operations, 1)
                   if term.casefold() in (step.name + ' ' + step.description).casefold()]
        if not matches:
            continue
        result['sources'].append(dict(sourceId=f'method:{method.ID}', entityType='method', entityId=str(method.ID), label=method.name))
        lines.append('## ' + literal(method.name))
        for index, step in matches:
            lines.append(f'### {index}. {literal(step.name)}')
            if len(step.description) > gpcs.config.method_text_chars:
                complete = False
                lines.append(text(result['answerLanguage'], 'long_step'))
            else:
                lines.append(step.description)
    result.update(status='partial' if not complete else 'answer' if lines else 'empty',
                  summary='\n\n'.join(lines) or text(result['answerLanguage'], 'steps_empty'))
    if not complete:
        result['notices'].append(dict(code='method_body_partial', text=text(result['answerLanguage'], 'method_body_partial')))


async def catalog_fields(gpcs, result, search) -> None:
    rows = await gpcs.catalog_page(search.kind, search.page, search.field + search.operator + search.value, page_size=gpcs.config.name_candidate_limit)
    complete = len(rows) < gpcs.config.name_candidate_limit
    lines = []
    for row in rows[:gpcs.config.name_candidate_limit]:
        data = await gpcs.detail(search.kind, str(row.ID), expected_name=row.name, target_detail=True)
        value = data.get(search.field)
        if search.operator == '#':
            matches = isinstance(value, str) and search.value.casefold() in value.casefold()
        elif search.operator == '=':
            matches = value is not None and str(value).casefold() == search.value.casefold()
        else:
            compare = {'>': operator.gt, '<': operator.lt, '>=': operator.ge, '<=': operator.le}
            try:
                matches = compare[search.operator](int(value), int(search.value))
            except (TypeError, ValueError):
                matches = False
        if not matches:
            complete = False
            continue
        result['sources'].append(dict(sourceId=f'{search.kind}:{row.ID}',entityType=search.kind,entityId=str(row.ID),label=row.name))
        lines.append(f'- {literal(row.name)}（{row.ID}）：{literal(value)}')
    result.update(status='partial' if not complete else 'answer' if lines else 'empty',
                  summary='\n'.join(lines) or text(result['answerLanguage'], 'field_empty'))
    if not complete:
        result['notices'].append(dict(code='field_search_partial',text=text(result['answerLanguage'], 'field_page', page=search.page, next_page=search.page + 1)))


async def method_body_search(gpcs, result, term: str, page_number: int = 1, *, expected_generation: str | None = None) -> None:
    cursor, generation = None, expected_generation
    try:
        for index in range(1, page_number + 1):
            page = await gpcs.method_search(term, cursor)
            if generation is not None and generation != page.generation:
                raise Failure(409, 'index_changed', 'Method search generation changed between pages.')
            generation, cursor = page.generation, page.nextCursor
            if index < page_number and not cursor:
                result.update(status='clarification', summary=text(result['answerLanguage'], 'last_page'))
                return
    except Failure as exc:
        if exc.code != 'object_not_found':
            raise
        if page_number != 1:
            result.update(status='clarification', summary=text(result['answerLanguage'], 'method_paging_missing'))
            return
        await legacy_method_body_search(gpcs, result, term)
        return
    lines = []
    partial = False
    for item in page.items:
        method = await gpcs.method(str(item.methodId), expected_name=item.name)
        for step in item.steps:
            if step.index > len(method.operations) or method.operations[step.index - 1].model_dump() != {'name':step.name,'description':step.description}:
                raise Failure(409, 'index_changed', 'Method operation step changed since search indexing.')
        result['sources'].append(dict(sourceId='method:' + str(item.methodId),entityType='method',entityId=str(item.methodId),label=item.name))
        lines.append('## ' + literal(item.name))
        if not item.steps:
            lines.append(text(result['answerLanguage'], 'method_title_hit'))
        for step in item.steps:
            lines.append(f'### {step.index}. {literal(step.name)}')
            if len(step.description) > gpcs.config.method_text_chars:
                partial = True
                lines.append(text(result['answerLanguage'], 'long_step_short'))
            else:
                lines.append(step.description)
    result.update(status='partial' if page.hasMore or partial else 'answer' if lines else 'empty',
                  summary='\n\n'.join(lines) or text(result['answerLanguage'], 'method_body_empty'),
                  methodSearch=dict(page=page_number,pageSize=gpcs.config.name_candidate_limit,total=page.total,hasMore=page.hasMore,generation=page.generation))
