"""Apply validated changes to the last actual query in this conversation."""
import re
from typing import TypeVar

from assistant.application.query.QueryPlan import Condition, Host
from assistant.application.query.QueryPlan import CatalogAction, MethodAction, ObjectAction, PlannedQuery, QueryPlan, SearchAction, Target
from assistant.application.agent.ConditionFields import (
    bound_ops, condition_change_evidence, condition_mentions, experiment_source_columns, referenced_value_mention, requested_removals,
    verified_value_change,
)
from assistant.application.agent.QueryIntent import explicit_context_scope
from assistant.application.agent.RecordResume import record_replacement_matches
from assistant.application.agent.Validation import SPECIES_ALIASES, host_change_operands, host_label_in


Filter = TypeVar('Filter', Host, Condition)


def _remove_echoes(plan: QueryPlan, group: str, current: list[Filter], previous: list[Filter],
                   message: str, *, inherit: bool = False) -> list[Filter]:
    pattern = re.compile(rf'(?:action\.)?{group}\[([0-9]+)\](.*)')
    evidence = set()
    paths = []
    for item in plan.requirements:
        match = pattern.fullmatch(item.path)
        if match:
            paths.append((item, int(match[1]), match[2]))
            if not inherit and item.role == 'filter' and item.quote and item.quote in message:
                evidence.add(int(match[1]))
    retained, indexes = [], {}
    for index, value in enumerate(current):
        if value not in previous or index in evidence:
            indexes[index] = len(retained)
            retained.append(value)
    for item, index, suffix in paths:
        if index in indexes:
            item.path = f'action.{group}[{indexes[index]}]{suffix}'
        elif 0 <= index < len(current):
            plan.requirements.remove(item)
    return retained


def remove_search_echoes(plan: QueryPlan, previous: SearchAction, message: str) -> None:
    """Copied filters retain their original proof and are not new changes."""
    action = plan.action
    if isinstance(action, SearchAction):
        action.conditions = _remove_echoes(plan, 'conditions', action.conditions, previous.conditions, message)
        # A full single-value edit authorizes inheriting a repeated host.
        # A separate host request must still provide current host evidence.
        value_only = bool((not action.hosts or action.hosts == previous.hosts)
                          and len(action.conditions) == 1 and not action.removeConditions
                          and (referenced_value_mention(action.conditions[0], previous, message)
                               or any(verified_value_change(action.conditions[0], mention, previous, message)
                                      for mention in condition_mentions(message, action.conditions))))
        action.hosts = _remove_echoes(plan, 'hosts', action.hosts, previous.hosts, message, inherit=value_only)
        if value_only:
            # The verified command changes a filter value. Presentation is
            # inherited or set from the user's independently checked columns.
            plan.requirements = [item for item in plan.requirements if item.role != 'presentation']


def _has_evidence(plan: QueryPlan, role: str, path: str) -> bool:
    return any(item.role == role and (item.path == path or item.path.startswith(path + '['))
               for item in plan.requirements)


def normalize_record_parent_echo(change: QueryPlan, previous: ObjectAction, message: str) -> None:
    """Bind an echoed ID in a verified record revision to the prior read."""
    action = change.action
    if not (isinstance(action, ObjectAction) and action.tool == previous.tool == 'record_measurements'
            and action.target == previous.target and previous.target.mode == 'id' and previous.target.type == 'experiment'
            and action.recordId and action.recordId != previous.recordId and explicit_context_scope(message) == 'previous'):
        return
    action.target = Target(mode='reference', type='experiment', reference='previous')
    change.requirements = [item for item in change.requirements
                           if item.path.removeprefix('action.') not in ('target', 'target.id')]


def revise_query(previous: PlannedQuery, change: QueryPlan, message: str,
                 requested_fields: tuple[str, ...], *, relationship_changed: bool = False,
                 value_only: bool = False, record_projection_resolved: bool = False) -> PlannedQuery:
    original = previous.plan.action
    update = change.action
    if type(original) is not type(update) or original.tool != update.tool:
        raise ValueError('A revision must use the previous query tool. Use new for a different request.')

    action = original.model_copy(deep=True)
    fields = list(previous.requested_fields)
    if isinstance(action, SearchAction) and isinstance(update, SearchAction):
        # Removal evidence has already been bound to indices in the unmodified query.
        action.removeConditions = []
        for index in sorted(requested_removals(message, original), reverse=True):
            if any(item.field.casefold() == original.conditions[index].field.casefold() for item in update.conditions):
                raise ValueError('Select one existing condition to remove, without replacing the same condition.')
            del action.conditions[index]
            del fields[index]
        if update.hosts:
            old_label, _ = host_change_operands(message)
            if old_label is None:
                action.hosts = update.hosts
            else:
                matches = [i for i, host in enumerate(action.hosts)
                           if any(host_label_in(label, old_label)
                                  for label in (host.value, *SPECIES_ALIASES.get(host.value, ())))]
                if len(matches) != 1:
                    raise ValueError('Specify which previously queried host to replace.')
                index = matches[0]
                merged = action.hosts[:index] + update.hosts + action.hosts[index + 1:]
                action.hosts = [host for i, host in enumerate(merged) if host not in merged[:i]]
                if len(action.hosts) > 20:
                    raise ValueError('Too many hosts for a single search.')
        merged_indexes = {}
        for i, (condition, requested) in enumerate(zip(update.conditions, requested_fields, strict=True)):
            indexes = [index for index, prior in enumerate(action.conditions)
                       if prior.field.casefold() == condition.field.casefold()]
            if len(indexes) > 1:
                indexes = [index for index in indexes if action.conditions[index].scope == condition.scope]
                if len(indexes) > 1:
                    operands = [item.quote for item in change.requirements if item.role == 'filter' and
                                item.path in (f'action.conditions[{i}]', f'action.conditions[{i}].value')]
                    ops = bound_ops(' '.join(operands))
                    indexes = [index for index in indexes if action.conditions[index].op in ops]
                if len(indexes) != 1:
                    raise ValueError('Specify which condition scope to change.')
            if not indexes:
                if len(action.conditions) >= 3:
                    raise ValueError('At most three conditions can be queried together.')
                merged_indexes[i] = len(action.conditions)
                action.conditions.append(condition)
                fields.append(requested)
                continue
            index = indexes[0]
            merged_indexes[i] = index
            # An ordinary value change retains the earlier comparison and scope.
            changes = {'value': condition.value}
            for key in ('op', 'scope', 'unit'):
                path = f'conditions[{i}].{key}'
                if any(item.role == 'filter' and item.path.removeprefix('action.') == path
                       and condition_change_evidence(condition, key, item.quote, message) for item in change.requirements):
                    changes[key] = getattr(condition, key)
            replacement = action.conditions[index].model_copy(update=changes)
            if replacement.op not in ('eq', 'contains') and not isinstance(replacement.value, (int, float)):
                raise ValueError('The retained numeric comparison requires a numeric value.')
            action.conditions[index] = replacement
            fields[index] = requested
        for requirement in change.requirements:
            match = re.fullmatch(r'(action\.)?(conditions|hosts)\[([0-9]+)\](.*)', requirement.path)
            if match:
                i = int(match[3])
                index = merged_indexes[i] if match[2] == 'conditions' else action.hosts.index(update.hosts[i])
                requirement.path = f'action.{match[2]}[{index}]{match[4]}'
        if not value_only and _has_evidence(change, 'range', 'action.resultRange'):
            action.resultRange = update.resultRange
        if not action.conditions and not action.hosts:
            raise ValueError('Choose at least one filter to keep.')
    elif isinstance(action, ObjectAction) and isinstance(update, ObjectAction):
        if update.target.type != action.target.type:
            raise ValueError('Start a new query when changing the kind of object.')
        if update.target != action.target and update.target.reference != 'previous':
            if update.target.reference != 'demonstrative' and not any(item.role == 'target' and item.path in ('action.target', 'action.target.id',
                       'action.target.value', 'action.target.reference', 'target') for item in change.requirements):
                raise ValueError('Ground the change of object in this turn.')
            if action.recordId and not update.recordId:
                raise ValueError('Identify the record in the new experiment.')
            action.target = update.target
            action.segment = 1
            action.chooseRelated = None
            action.recordId = update.recordId
        if relationship_changed:
            action.relationshipKinds = update.relationshipKinds.copy()
        if _has_evidence(change, 'range', 'action.resultRange'):
            action.resultRange = update.resultRange
        if any(item.path == 'action.content' and item.role in ('target', 'filter') for item in change.requirements):
            action.content = update.content
        if update.fields and _has_evidence(change, 'presentation', 'action.fields'):
            action.fields = update.fields
        if update.recordId and update.recordId != action.recordId:
            evidence = tuple(item.quote for item in change.requirements
                             if item.path == 'action.recordId' and item.role in ('target', 'filter'))
            if (action.tool != 'record_measurements' or not evidence
                    or not record_replacement_matches(message, update.recordId, action.target.id, evidence)):
                raise ValueError('Identify the intended replacement record in this turn.')
            action.recordId = update.recordId
    elif isinstance(action, MethodAction) and update != original:
        raise ValueError('A different method search is a new query.')
    elif isinstance(action, CatalogAction) and update != original:
        raise ValueError('A different catalog search is a new query.')

    display = change.presentation
    if not record_projection_resolved:
        display = previous.plan.presentation.model_copy(deep=True)
        if value_only:
            columns = experiment_source_columns(message)
            if columns is not None:
                display.columns = columns
        else:
            for name, value in change.presentation.model_dump(exclude_unset=True).items():
                if (_has_evidence(change, 'presentation', f'presentation.{name}')
                        or _has_evidence(change, 'presentation', 'presentation')):
                    setattr(display, name, value)
    plan = change.model_copy(update={'action': action, 'presentation': display})
    return PlannedQuery(plan, message, tuple(fields))
