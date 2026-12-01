"""Express existing scripted model decisions using the planner's requested wire format."""
import json

from assistant.application.query.QueryPlan import QueryPlan


def model_content(request, scripted):
    payload = json.loads(json.loads(request.content)['messages'][-1]['content'])
    if not payload.get('repair') or 'action' not in scripted:
        return json.dumps(scripted)
    # Diff every scripted edit, including ones outside the server's allow-list.
    # Negative scenarios must still deliver their attempted scope/target changes.
    original = payload['previousPlan']
    revised = QueryPlan.model_validate(scripted).model_dump()
    if 'action' in payload['allowed']:
        return json.dumps(dict(changes=[], reconstructedAction=revised['action'], evidence=revised['requirements']))
    if revised['action']['tool'] in ('clarification', 'unsupported') and revised['action'] != original['action']:
        return json.dumps(dict(changes=[], clarification=revised['action']))
    changes = []
    for group in ('action', 'presentation'):
        for key in revised[group].keys() | original[group].keys():
            before = original[group].get(key)
            after = revised[group].get(key)
            if before == after:
                continue
            path = f'{group}.{key}'
            fields = [(path, after, 'set')]
            if key in ('hosts', 'conditions') and isinstance(before, list) and isinstance(after, list):
                fields = [(f'{path}[{i}]', item, 'append' if i >= len(before) else 'set')
                          for i, item in enumerate(after) if i >= len(before) or before[i] != item]
                if len(before) > len(after):
                    fields.append((path, after, 'set'))
            for field, value, operation in fields:
                evidence = next((r for r in revised['requirements'] if r['path'] == field or
                                 r['path'].startswith(field + '.')), {})
                changes.append(dict(field=field, value=value, operation=operation,
                                    quote=evidence.get('quote', payload['message'].split('格式示例')[0]),
                                    source=evidence.get('source') or 'current', start=evidence.get('start')))
    if revised['continuation'] != original['continuation']:
        changes.append(dict(field='continuation', value=revised['continuation'], operation='set', quote=payload['message']))
    return json.dumps(dict(changes=changes, unresolvedRequirements=revised['unresolvedRequirements']))
