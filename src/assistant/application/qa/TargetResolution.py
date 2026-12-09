"""Candidate disambiguation and named/related object target resolution."""
from dataclasses import dataclass
import re
from typing import Literal
from uuid import uuid4

from assistant.application.conversation.Conversation import PendingChoice, QueryState
from assistant.application.conversation.Reply import ReplyOptions, reply_options
from assistant.application.qa.Planning import plan
from assistant.application.qa.QueryIntent import short_context_scope
from assistant.application.qa.Validation import name_selection
from assistant.application.query.AgentProtocol import TerminalCall
from assistant.application.query.QueryPlan import (
    DataIntent, NameRef, ObjectAction, PlannedQuery, QueryPlan, SessionObject,
)
from assistant.application.query.Retrieval import notice
from assistant.contracts.Failure import Failure
from assistant.i18n.Catalog import error_text, text
from assistant.infrastructure.GPCSClient import CatalogMatch, GPCS
from assistant.infrastructure.ModelClient import Model


@dataclass(frozen=True)
class SelectedTarget:
    question: str
    options: ReplyOptions
    proposal: QueryPlan
    obj: SessionObject
    page: SessionObject | None
    terminal_call: TerminalCall | None = None


@dataclass(frozen=True)
class SelectionClarified:
    """Marker indicating an out-of-range natural selection already populated result."""


@dataclass(frozen=True)
class NameResolution:
    obj: SessionObject | None = None
    offered_choice: bool = False


def clear_pending(session: QueryState) -> None:
    session.pending = None


def _show_candidates(result, pending: PendingChoice) -> None:
    for key, obj in pending.candidates.items():
        result['candidates'].append(dict(
            candidateId=key,
            type=obj['type'],
            id=obj['id'],
            name=obj.get('name', obj['id']),
            experimentId=obj.get('experimentId'),
            sampleId=obj.get('sampleId'),
            referenceScope=pending.scopes.get(key),
            verification='method-directory' if pending.method_directory else None,
        ))


def _catalog_object(match: CatalogMatch) -> SessionObject:
    return {'type': match.kind, 'id': match.id, 'name': match.name}


def _candidate_number(message: str) -> int | None:
    """Read a standalone choice ordinal, including an index outside the offered list."""
    reply = message.strip().strip('。.!！').strip().casefold()
    words = ('first', 'second', 'third', 'fourth', 'fifth', 'sixth', 'seventh', 'eighth',
             'ninth', 'tenth', 'eleventh', 'twelfth', 'thirteenth', 'fourteenth', 'fifteenth',
             'sixteenth', 'seventeenth', 'eighteenth', 'nineteenth', 'twentieth')
    numbers = '一 二 三 四 五 六 七 八 九 十 十一 十二 十三 十四 十五 十六 十七 十八 十九 二十'.split()
    digits = re.fullmatch(r'(?:#|option\s+)?([0-9]+)', reply)
    if digits:
        return int(digits[1])
    chinese = re.fullmatch(r'(?:我?选\s*)?第\s*([0-9]+|[一二三四五六七八九十百]+)\s*[个项]', reply)
    if chinese:
        value = chinese[1]
        if value.isdecimal():
            return int(value)
        return numbers.index(value) + 1 if value in numbers else 0
    english = re.fullmatch(r'(?:the )?([a-z]+)(?: one)?', reply)
    if english and english[1] in words:
        return words.index(english[1]) + 1
    return None


def offer_choice(
    result,
    session: QueryState,
    question: str,
    intent: DataIntent,
    objects: list[SessionObject],
    *,
    page_or_previous: bool = False,
    method_directory: bool = False,
    plan: QueryPlan | None = None,
    terminal_call: TerminalCall | None = None,
) -> None:
    pending = PendingChoice(
        question,
        intent,
        {str(uuid4()): obj for obj in objects},
        plan=plan,
        method_directory=method_directory,
        terminal_call=terminal_call,
    )
    pending.reply = ReplyOptions(
        language=result['answerLanguage'],
        style=result['responseStyle'],
        methodContent=reply_options(question).methodContent,
    )
    session.pending = pending
    if page_or_previous:
        pending.scopes = dict(zip(pending.candidates, ('page', 'previous'), strict=True))
    result.update(status='clarification', summary=text(result['answerLanguage'], 'choose'))
    _show_candidates(result, pending)


async def resolve_selection(
    body,
    model: Model,
    result,
    session: QueryState,
    page: SessionObject | None,
) -> SelectedTarget | SelectionClarified | None:
    if body.pageCursor:
        return None
    question = body.message
    selection = body.selection.candidateId if body.selection else None
    if not selection and session.pending:
        scope = short_context_scope(question)
        if scope:
            selection = next((key for key, value in session.pending.scopes.items() if value == scope), None)
        ordinal = _candidate_number(question)
        if ordinal is not None:
            candidates = list(session.pending.candidates)
            if not 1 <= ordinal <= len(candidates):
                result.update(
                    status='clarification',
                    summary=text(session.pending.reply.language, 'choice_range', count=len(candidates)),
                    answerLanguage=session.pending.reply.language,
                )
                _show_candidates(result, session.pending)
                return SelectionClarified()
            selection = candidates[ordinal - 1]
    if not selection:
        return None
    choice = session.pending
    obj = choice.candidates.get(selection) if choice else None
    if obj is None:
        if (
            choice is None
            and session.recent_turns
            and session.recent_turns[-1].status == 'clarification'
            and any(c.candidate_id == selection for c in session.recent_turns[-1].offered_candidates)
        ):
            raise Failure(
                409,
                'candidate_changed',
                'Historical clarification candidate is no longer active; please query again.',
            )
        raise Failure(422, 'invalid_request', 'Selected candidate does not belong to the active choice.')
    question = choice.question
    options = choice.reply
    if choice.plan is None:
        scope = choice.scopes.get(selection)
        pending_target = session.clarification
        if not scope or not pending_target or model.config.query_orchestrator_mode == 'v2':
            raise Failure(422, 'invalid_request', 'Selected candidate scope does not match active clarification.')
        prepared = await plan(
            model,
            question,
            pending_target.page,
            pending_target.previous,
            selected_scope=scope,
            language=options.language,
        )
        if not isinstance(prepared, PlannedQuery) or not isinstance(prepared.plan.action, ObjectAction):
            raise Failure(500, 'plan_unverified', 'Query requirements could not be verified.')
        proposal = prepared.plan
    else:
        proposal = choice.plan.model_copy(deep=True)
    proposal.action.chooseRelated = None
    if session.clarification:
        page = session.clarification.page
    elif page is None and session.active_task is not None and session.active_task.origin_page is not None:
        page = session.active_task.origin_page
    session.clarification = None
    session.failed_request = session.failed_plan = None
    session.attempting_plan = PlannedQuery(proposal, question, bound_target=obj, page=page)
    result.update(answerLanguage=options.language, responseStyle=options.style)
    return SelectedTarget(
        question=question,
        options=options,
        proposal=proposal,
        obj=obj,
        page=page,
        terminal_call=choice.terminal_call,
    )


async def checked_detail(gpcs: GPCS, obj: SessionObject):
    kind = 'experiment' if obj['type'] == 'sample' else obj['type']
    identity = obj['experimentId'] if obj['type'] == 'sample' else obj['id']
    return await gpcs.detail(
        kind,
        identity,
        target_detail=True,
        expected_name=obj.get('name') if obj['type'] != 'sample' else None,
        sample_id=obj.get('sampleId'),
    )


async def resolve_name(
    gpcs: GPCS,
    result,
    session: QueryState,
    question: str,
    intent: DataIntent,
    target: NameRef,
    *,
    match: str = 'exact',
    candidate_limit: int,
    proposal: QueryPlan | None = None,
    terminal_call: TerminalCall | None = None,
) -> NameResolution:
    try:
        kind = target.type or {'part_experiments': 'part', 'experiment_method': 'experiment'}.get(intent)
        if kind == 'experiment' and intent == 'part_experiments':
            result.update(status='clarification', summary=text(result['answerLanguage'], 'part_target'))
            return NameResolution()
        matches: list[CatalogMatch] = []
        complete = True
        kinds = (kind,) if kind else ('part', 'experiment')
        for entity in kinds:
            search = await gpcs.search_name(entity, target.name)
            matches.extend(search.matches)
            complete = complete and search.complete

        key = target.name.strip().casefold()
        exact = [item for item in matches if item.name.strip().casefold() == key]
        if match == 'exact':
            matches = exact
        elif exact and complete and intent != 'find':
            matches = exact
        requires_selection = kind == 'method' and name_selection(question) == 'required'
        if len(matches) == 1 and complete and intent != 'find' and not requires_selection:
            return NameResolution(obj=_catalog_object(matches[0]))

        partial = not complete or len(matches) > candidate_limit
        if partial:
            notice(result, 'name_search_partial', text(result['answerLanguage'], 'name_partial'))
        if not matches:
            result.update(
                status='clarification' if partial else 'empty',
                summary=text(result['answerLanguage'], 'name_empty'),
            )
            return NameResolution()
        matches.sort(key=lambda item: (item.name.strip().casefold() != key, item.kind != 'part', int(item.id)))
        objects = [_catalog_object(item) for item in matches[:candidate_limit]]
        is_record_measurements = (
            intent == 'record_measurements'
            or (proposal is not None and isinstance(proposal.action, ObjectAction) and proposal.action.tool == 'record_measurements')
        )
        if is_record_measurements:
            # Verify only candidate identities before asking the user to choose.
            try:
                summaries = await gpcs.experiment_summaries([candidate['id'] for candidate in objects])
            except Failure as exc:
                if exc.code not in ('upstream_invalid', 'object_not_found'):
                    raise
                summaries = None
            names = {str(row.ID): row.name.strip().casefold() for row in summaries.items} if summaries else {}
            if any(names.get(candidate['id']) != candidate['name'].strip().casefold() for candidate in objects):
                result.update(status='clarification', summary=text(result['answerLanguage'], 'record_experiment_id'))
                return NameResolution()
        elif kind != 'method':
            for candidate in objects:
                await checked_detail(gpcs, candidate)
        offer_choice(
            result,
            session,
            question,
            'record_measurements' if is_record_measurements else ('overview' if intent == 'find' else intent),
            objects,
            method_directory=kind == 'method',
            plan=proposal,
            terminal_call=terminal_call,
        )
        return NameResolution(offered_choice=True)
    except Failure as exc:
        if exc.code not in ('invalid_search_name', 'object_not_found'):
            raise
        language = result['answerLanguage']
        summary = (
            error_text(language, exc.message_key, fallback_code=exc.code)
            if exc.code == 'invalid_search_name'
            else text(language, 'match_changed')
        )
        result.update(status='clarification', summary=summary)
        return NameResolution()


async def offer_related(
    gpcs: GPCS,
    result,
    session: QueryState,
    question: str,
    choice_type: Literal['sample', 'experiment'],
    obj: SessionObject | None,
    *,
    proposal: QueryPlan | None = None,
    terminal_call: TerminalCall | None = None,
) -> None:
    candidates = [item for item in session.related if item['type'] == choice_type] if obj and obj == session.current else []
    if not candidates:
        result.update(status='clarification', summary=text(result['answerLanguage'], 'related_first'))
        return
    try:
        if choice_type == 'sample':
            # All sample choices share the same verified experiment.
            data = await checked_detail(gpcs, obj)
            sample_ids = {row.get('sampleID') for row in data['records']}
            if any(candidate['sampleId'] not in sample_ids for candidate in candidates):
                raise Failure(404, 'object_not_found', 'Related sample no longer exists in experiment.')
        else:
            for candidate in candidates:
                await checked_detail(gpcs, candidate)
    except Failure as exc:
        if exc.code != 'object_not_found':
            raise
        result.update(status='clarification', summary=text(result['answerLanguage'], 'related_changed'))
        return
    intent: DataIntent = 'measurements' if choice_type == 'sample' else 'experiment_conditions'
    offer_choice(result, session, question, intent, candidates, plan=proposal, terminal_call=terminal_call)
