"""Apply a grounded correction to a request-owned draft before its final validation."""
from typing import Literal
import re

from pydantic import Field, ValidationError

from assistant.application.query.QueryPlan import Action, Condition, DialogueAction, Host, MethodAction, ObjectAction, QueryPlan, QueryValue, Requirement, SearchAction, Target
from assistant.application.agent.QueryIntent import without_format_examples
from assistant.application.agent.Validation import requires_exact_title


class Change(QueryValue):
    operation: Literal['set', 'append', 'confirm']
    field: str
    value: str | list[str] | Condition | Host | Target
    quote: str = Field(min_length=1)
    source: Literal['current', 'context'] = 'current'
    start: int | None = Field(default=None, ge=0)


class Correction(QueryValue):
    changes: list[Change]
    unresolvedRequirements: list[str] = Field(default_factory=list)
    clarification: DialogueAction | None = None
    evidence: list[Requirement] = Field(default_factory=list)


class ActionCorrection(Correction):
    reconstructedAction: Action


def supports_record_evidence(draft: QueryPlan, item: Requirement, sources: dict[str, str]) -> bool:
    if not isinstance(draft.action, ObjectAction) or not draft.action.recordId or not item.quote:
        return False
    identity = re.compile(r'(?<![\w./+|\-])' + re.escape(draft.action.recordId) + r'(?![\w/+|\-]|\.\w)', re.ASCII)
    spans: list[tuple[str, int, int]] = []
    for source, message in sources.items():
        if item.source is not None and item.source != source:
            continue
        wording = without_format_examples(message)
        for quote in re.finditer(re.escape(item.quote), wording):
            spans.append((wording, quote.start(), quote.end()))
    if len(spans) > 1 and item.start is not None:
        spans = [span for span in spans if span[1] == item.start]
    if len(spans) != 1:
        return False
    wording, start, end = spans[0]
    # Check the token in the original sentence, including characters outside the quote.
    return any(ref.end() <= end for ref in identity.finditer(wording, start) if ref.start() < end)


def merge_correction(draft: QueryPlan, correction: Correction, allowed: set[str],
                     sources: dict[str, str], *, evidence_paths: set[str]) -> QueryPlan:
    plan = draft.model_copy(deep=True)
    if correction.unresolvedRequirements:
        raise ValueError('The correction still has unresolved requirements.')
    if correction.clarification is not None:
        if (correction.changes or correction.clarification.tool not in ('clarification', 'unsupported')
                or 'clarification' not in allowed):
            raise ValueError('The question already supplies the required information.')
        return QueryPlan(action=correction.clarification)
    if isinstance(correction, ActionCorrection):
        if 'action' not in allowed:
            raise ValueError('The draft already has a verified operation.')
        replacement = correction.reconstructedAction
        if isinstance(draft.action, ObjectAction) and isinstance(replacement, ObjectAction):
            if 'action.target' not in allowed and draft.action.target != replacement.target:
                raise ValueError('A reconstruction cannot replace the confirmed parent.')
        plan.action = replacement
        plan.requirements = [r for r in plan.requirements if r.role == 'presentation']
    used = set()
    for change in correction.changes:
        path = change.field
        if path in used:
            raise ValueError('The correction changed a locked or repeated field.')
        used.add(path)
        if path not in allowed:
            # A confirmation can repeat the locked record in both response fields.
            # Only the matching evidence below is applied and validated.
            if (path == 'action.recordId' and path in evidence_paths and change.operation == 'confirm'
                    and isinstance(draft.action, ObjectAction) and change.value == draft.action.recordId
                    and any(item.path == path and item.quote == change.quote and item.source == change.source
                            and (item.start is None or change.start is None or item.start == change.start)
                            for item in correction.evidence)):
                continue
            raise ValueError('The correction changed a locked or repeated field.')
        original = sources.get(change.source, '')
        evidence = original if path.startswith('presentation.') else without_format_examples(original)
        starts = [m.start() for m in re.finditer(re.escape(change.quote), evidence)]
        if len(starts) == 1:
            start = starts[0]
        elif change.start is not None and change.start in starts:
            start = change.start
        else:
            raise ValueError('The correction must cite a unique span in the specified turn.')
        value = change.value
        role = 'target'
        if path == 'continuation' and value in ('new', 'revision', 'clarification'):
            plan.continuation = value
            continue
        if path == 'presentation.columns' and isinstance(value, list):
            plan.presentation = plan.presentation.model_copy(update={'columns': value})
            role = 'presentation'
        elif path == 'presentation.sourcePlacement' and value in ('afterTable', 'default'):
            plan.presentation = plan.presentation.model_copy(update={'sourcePlacement': value})
            role = 'presentation'
        elif isinstance(plan.action, ObjectAction) and path == 'action.tool' and value in ('part_experiments', 'measurements'):
            plan.action.tool = value
        elif isinstance(plan.action, ObjectAction) and path == 'action.relationshipKinds' and isinstance(value, list):
            plan.action.relationshipKinds = value
            role = 'filter'
        elif isinstance(plan.action, ObjectAction) and path == 'action.target' and isinstance(value, Target):
            plan.action.target = value
        elif isinstance(plan.action, ObjectAction) and path == 'action.recordId' and isinstance(value, str):
            plan.action.recordId = value
        elif isinstance(plan.action, ObjectAction) and path == 'action.fields' and isinstance(value, list):
            plan.action.fields = value
            role = 'presentation'
        elif isinstance(plan.action, MethodAction) and path == 'action.match' and (
                value == plan.action.match or (value == 'exact' and requires_exact_title(sources[change.source]))):
            plan.action.match = value
            role = 'filter'
        elif isinstance(plan.action, SearchAction) and path == 'action.resultKind' and value == 'experiments':
            if not re.search(r'实验|\bexperiments?\b', change.quote, re.I):
                raise ValueError('The result kind requires evidence identifying experiments.')
            plan.action.resultKind = 'experiments'
            role = 'range'
        elif isinstance(plan.action, SearchAction) and path == 'action.conditions[0].value':
            if change.operation != 'set' or not isinstance(value, str) or len(plan.action.conditions) != 1:
                raise ValueError('Set the text value of the single permitted filter.')
            plan.action.conditions[0] = plan.action.conditions[0].model_copy(update={'value': value})
            role = 'filter'
        elif isinstance(plan.action, SearchAction) and path.startswith(('action.conditions[', 'action.hosts[')):
            is_host = path.startswith('action.hosts[')
            if not isinstance(value, Host if is_host else Condition):
                raise ValueError('The correction has the wrong filter type.')
            index = int(path.split('[')[1][:-1])
            items = plan.action.hosts if is_host else plan.action.conditions
            if change.operation == 'append' and index == len(items):
                items.append(value)
            elif change.operation == 'set' and index < len(items):
                items[index] = value
            elif change.operation != 'confirm' or index >= len(items) or items[index] != value:
                raise ValueError('The corrected filter must identify one permitted item.')
            role = 'filter'
            if is_host:
                plan.action.hosts = items
            else:
                plan.action.conditions = items
        else:
            raise ValueError('The corrected value is invalid for this field.')
        if change.operation == 'append' and not path.startswith(('action.conditions[', 'action.hosts[')):
            raise ValueError('Only a new filter can be appended.')
        if change.operation == 'confirm' and not path.startswith(('action.conditions[', 'action.hosts[')):
            raise ValueError('Only filter evidence can be confirmed without replacing the filter.')
        plan.requirements = [r for r in plan.requirements if r.path != path and not r.path.startswith(path + '.')]
        plan.requirements.append(Requirement(path=path, role=role, quote=change.quote, source=change.source, start=start))
    seen_evidence: set[str] = set()
    for requirement in correction.evidence:
        path = requirement.path
        can_change_parameter = any(path == p or path.startswith((p + '.', p + '[')) for p in allowed)
        record_roles = {item.role for item in draft.requirements
                        if item.path == path and item.role in ('target', 'filter')}
        evidence_only = (path == 'action.recordId' and path in evidence_paths
                         and requirement.role in (record_roles or {'target', 'filter'}))
        if path in seen_evidence or not (can_change_parameter or evidence_only):
            raise ValueError('The evidence addresses a locked field.')
        if evidence_only and not can_change_parameter and not supports_record_evidence(draft, requirement, sources):
            raise ValueError('The evidence must support the unchanged record identity.')
        seen_evidence.add(path)
        plan.requirements = [r for r in plan.requirements if r.path != requirement.path]
        plan.requirements.append(requirement)
    try:
        return QueryPlan.model_validate(plan.model_dump(exclude_unset=True))
    except ValidationError as exc:
        raise ValueError('Corrected parameters failed schema validation.') from exc
