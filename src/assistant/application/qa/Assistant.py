"""Read-only query orchestration with validated model proposals."""
import asyncio
from collections.abc import Sequence
from dataclasses import replace
import re

from assistant.application.conversation.Conversation import AssociationTurn, PendingClarification, QueryState
from assistant.application.conversation.Reply import ReplyOptions, reply_options
from assistant.application.qa import Continuation, TargetResolution
from assistant.application.qa.AgentLoop import is_part_action, project_context
from assistant.application.qa.AssociationIntent import association_intent
from assistant.application.qa.Planning import plan
from assistant.application.qa.QueryIntent import (
    OVERALL, has_named_target, numbered_mentions, record_operand_texts, typed_reference,
)
from assistant.application.qa.RecordProjection import RECORD_DISPLAY_COLUMNS
from assistant.application.qa.RecordResume import retain_record_correction
from assistant.application.qa.Summary import summarize
from assistant.application.qa.Validation import resolve_reference
from assistant.application.query.Associations import AssociationState, association_page
from assistant.application.query.AssociationSummary import summary_page
from assistant.application.query.Fields import catalog_fields, method_body_search, visible_fields
from assistant.application.query.Measurements import record_measurements
from assistant.application.query.Methods import experiment_method, method_detail, method_search
from assistant.application.query.QueryPlan import (
    CatalogAction, DataIntent, DialogueAction, MethodAction, NameRef, ObjectAction, PlannedQuery,
    QueryPlan, SearchAction, SessionObject, Target, TargetKind,
)
from assistant.application.query.Retrieval import (
    empty_result, experiment, experiment_metadata, literal, notice, part_experiments, part_overview,
)
from assistant.contracts.Failure import Failure
from assistant.i18n.Catalog import condition_field_label, entity_label, error_text, text
from assistant.infrastructure.GPCSClient import GPCS
from assistant.infrastructure.ModelClient import Model

SUPPORTED_COLUMNS = {
    'part_experiments': {'experimentId', 'name', 'relationshipKinds', 'methodId', 'source'},
    'experiment_search': set(Continuation.EXPERIMENT_SEARCH_COLUMNS),
    'record_measurements': RECORD_DISPLAY_COLUMNS,
}

DIALOGUE = {
    '你好': 'greeting', '您好': 'greeting', '你好呀': 'greeting',
    '早上好': 'greeting', '晚上好': 'greeting', 'hi': 'greeting',
    'hello': 'greeting', 'hey': 'greeting',
    '谢谢': 'thanks', '谢谢你': 'thanks', 'thanks': 'thanks', 'thank you': 'thanks',
    '你是谁': 'help', '你能做什么': 'help', 'what can you do': 'help',
}
_INTERNAL_REASON_CODE = re.compile(r'^[A-Za-z0-9_.-]+$')


def _target_prompt(kind: TargetKind) -> str:
    return 'sample_parent' if kind == 'sample' else f'target_{kind}'


def _missing_target_prompt(question: str, page, session: QueryState, hint: TargetKind | None = None) -> str | None:
    target = typed_reference(question)
    if target is None and hint is not None:
        target = Target(mode='reference', type=hint, reference='demonstrative')
    if target and not numbered_mentions(question) and not has_named_target(question) and resolve_reference(target, page, session.current) is None:
        return _target_prompt(target.type)
    return None


def _remember_query(
    session: QueryState,
    result,
    plan: QueryPlan,
    question: str,
    fields: tuple[str, ...] = (),
    obj: SessionObject | None = None,
) -> None:
    if result['status'] not in ('answer', 'empty', 'partial', 'sources_only'):
        return
    if not (result['sources'] or result.get('experimentSearch') is not None):
        return
    # Preserve the executed identity and parameters independently of tokens.
    saved = plan.model_copy(deep=True)
    if obj is not None and isinstance(saved.action, ObjectAction):
        if obj['type'] == 'sample' or not (obj['id'].isascii() and obj['id'].isdecimal()):
            session.last_query = None
            return
        saved.action.target = Target(mode='id', type=obj['type'], id=obj['id'])
        saved.action.chooseRelated = None
    session.last_query = PlannedQuery(saved, question, fields)


def _apply_pending_clarification(
    result,
    session: QueryState,
    prepared: PendingClarification,
    options: ReplyOptions,
) -> None:
    TargetResolution.clear_pending(session)
    Continuation.clear_pending_page(session)
    session.clarification = prepared
    if not (prepared.plan and is_part_action(prepared.plan.action)):
        session.association_turns.clear()
    if prepared.plan and prepared.plan.continuation == 'new' and not prepared.failed_target:
        session.failed_request = session.failed_plan = None
    if prepared.condition_options:
        summary = text(options.language, 'condition_combination')
        labels = '\n'.join(f'{index}. {literal(value)}' for index, value in enumerate(prepared.condition_options, 1))
        result.update(status='unsupported', summary=f'{summary}\n\n{labels}')
        return
    summary = text(options.language, _target_prompt(prepared.target) if prepared.target else 'target')
    if prepared.failed_target == 'ambiguous' and prepared.page:
        summary = text(options.language, 'target_failed_ambiguous', page_id=prepared.page['id'])
    elif isinstance(prepared.failed_target, Target) and prepared.page:
        alternative = literal(prepared.failed_target.value or prepared.failed_target.id)
        summary = text(options.language, 'target_failed_or_page', page_id=prepared.page['id'], previous=alternative)
    if prepared.condition_field:
        field = condition_field_label(options.language, prepared.condition_field)
        summary = text(options.language, 'missing_condition_value', field=field)
    if prepared.missing == 'unit':
        summary = text(options.language, 'condition_unit')
    elif prepared.missing == 'record':
        summary = text(options.language, 'missing_record_in_new_experiment')
    elif prepared.missing == 'result_kind':
        summary = text(options.language, 'association_grain')
    elif prepared.missing == 'relationship':
        if (prepared.plan is not None and isinstance(prepared.plan.action, DialogueAction)
                and prepared.plan.action.reason == 'association_context_measurements'):
            summary = text(options.language, 'association_context_measurements')
        else:
            summary = text(options.language, 'association_scope')
    elif prepared.revision_base:
        summary = text(options.language, 'missing_condition_to_remove')
    elif prepared.missing == 'condition' and not prepared.condition_field:
        summary = text(options.language, 'condition_required')
    if prepared.previous and prepared.page:
        TargetResolution.offer_choice(
            result,
            session,
            prepared.question,
            'overview',
            [prepared.page, prepared.previous],
            page_or_previous=True,
            plan=prepared.plan,
        )
        summary = text(
            options.language,
            'target_page_or_previous',
            page_id=prepared.page['id'],
            previous_id=prepared.previous['id'],
        )
    result.update(status='clarification', summary=summary)


def _handle_dialogue_action(
    result,
    session: QueryState,
    proposal: QueryPlan,
    action: DialogueAction,
    question: str,
    page: SessionObject | None,
    options: ReplyOptions,
    max_reply_chars: int,
) -> None:
    if action.tool == 'unsupported':
        reason = action.reason if action.reason in (
            'condition_combination', 'method_body_exact', 'association_context_measurements',
        ) else 'readonly'
        missing = {
            'condition_combination': 'condition',
            'method_body_exact': 'condition',
            'association_context_measurements': 'relationship',
        }.get(reason)
        if missing:
            session.clarification = PendingClarification(
                question[:2000],
                missing,
                None,
                page,
                proposal if reason == 'association_context_measurements' else None,
            )
        result.update(status='unsupported', summary=text(options.language, reason))
        return
    if action.tool == 'clarification':
        result.update(status='clarification', summary=text(options.language, 'target'))
        missing = action.missingSlot or ('target' if action.missingTarget else None)
        if missing:
            session.clarification = PendingClarification(
                question[:2000],
                missing,
                action.missingTarget,
                page,
                proposal if action.reason == 'association_context_measurements' else None,
            )
        if missing == 'target':
            prompt = _missing_target_prompt(question, page, session, action.missingTarget) or 'target'
        elif missing == 'result_kind':
            prompt = 'association_grain'
        elif missing == 'relationship':
            prompt = (
                'association_context_measurements'
                if action.reason == 'association_context_measurements'
                else 'association_scope'
            )
        elif missing in ('condition', 'unit'):
            if action.reason == 'conditions_limit':
                prompt = 'conditions_limit'
            elif action.reason == 'condition_unit':
                prompt = 'condition_unit'
            elif action.reason == 'condition_required':
                prompt = 'condition_required'
            elif action.reason == 'condition_field_ambiguous':
                prompt = 'condition_field_ambiguous'
            elif action.reason == 'invalid_search_name_symbols':
                result['summary'] = error_text(options.language, 'invalid_search_name_symbols')
                return
            else:
                reason = (action.reason or '').strip()
                is_internal = not reason or bool(_INTERNAL_REASON_CODE.fullmatch(reason))
                prompt = ('condition_unit' if missing == 'unit' else 'condition_required') if is_internal else None
        else:
            prompt = _missing_target_prompt(question, page, session, action.missingTarget)
            association = association_intent(question)
            if not prompt and association:
                prompt = association.clarification
        reason = (action.reason or '').strip()
        if not prompt and (not reason or _INTERNAL_REASON_CODE.fullmatch(reason)):
            prompt = 'missing_record_in_new_experiment' if missing == 'record' else 'target'
        if prompt:
            result['summary'] = text(options.language, prompt)
        elif reason:
            result['summary'] = literal(reason[:max_reply_chars])
        return
    reason = action.reason if action.reason in ('greeting', 'thanks', 'help', 'query_paused') else 'help'
    result.update(status='answer', summary=text(options.language, reason))


class Assistant:
    def __init__(self, config, gpcs_transport=None, model_transport=None):
        self.config, self.gpcs_transport, self.model_transport = config, gpcs_transport, model_transport
        self.gpcs_semaphore = asyncio.Semaphore(config.gpcs_concurrency)

    async def execute(self, body, cid, session: QueryState, *, gpcs=None, verify_access=None):
        options = reply_options(body.message, body.locale)
        result = empty_result(body, cid)
        result.update(answerLanguage=options.language, responseStyle=options.style)
        if options.clarification:
            result.update(status='clarification', summary=text(options.language, options.clarification))
            return result
        page = {'type': body.pageObject.type, 'id': body.pageObject.id} if body.pageObject else None
        gpcs = gpcs or GPCS(self.config, self.gpcs_transport, self.gpcs_semaphore)
        model = Model(self.config, self.model_transport, gpcs.deadline, request_id=body.requestId)
        clarification = session.clarification
        question = body.message
        requested_fields = ()
        context = None
        pending = None
        from_selection = False

        if body.pageCursor:
            resumed = await Continuation.resume_page(
                gpcs,
                body,
                result,
                session,
                page,
                max_state_bytes=self.config.continuation_state_bytes,
            )
            if isinstance(resumed, Continuation.ContinuedSearch):
                return result
            pending = resumed.pending
            options = resumed.options
            proposal = resumed.proposal
            selected_obj = resumed.selected_obj
        else:
            selected = await TargetResolution.resolve_selection(body, model, result, session, page)
            if isinstance(selected, TargetResolution.SelectionClarified):
                return result
            if isinstance(selected, TargetResolution.SelectedTarget):
                from_selection = True
                question = selected.question
                options = selected.options
                proposal = selected.proposal
                selected_obj = selected.obj
                page = selected.page
            else:
                dialogue = DIALOGUE.get(body.message.strip().casefold().rstrip('!?！？。.,，;；').strip())
                if dialogue:
                    result.update(status='answer', summary=text(options.language, dialogue)[:self.config.chat_reply_chars])
                    return result
                if (self.config.query_orchestrator_mode == 'v2' and verify_access is not None
                        and session.failed_draft is None):
                    model.call_limit = self.config.max_model_calls or self.config.model_calls
                    context = await project_context(gpcs, session, body.message, verify_access)
                    if context.needs_choice:
                        result.update(status='clarification', summary=text(options.language, 'choose'))
                        return result
                prepared = await plan(
                    model,
                    body.message,
                    page,
                    session.current,
                    language=options.language,
                    pending=clarification,
                    last=session.last_query,
                    failed_request=session.failed_request,
                    failed_plan=session.failed_plan,
                    failed_draft=session.failed_draft,
                    proposal_context=context,
                )
                if isinstance(prepared, PendingClarification):
                    _apply_pending_clarification(result, session, prepared, options)
                    return result
                proposal, question = prepared.plan, prepared.question
                if proposal.continuation == 'new' and not (
                    isinstance(proposal.action, ObjectAction)
                    and proposal.action.target.type == 'part'
                    and proposal.action.tool in ('part_experiments', 'measurements')
                ):
                    session.association_turns.clear()
                if prepared.display_limited:
                    result['notices'].append(dict(code='display_limited', text=text(options.language, 'display_limited')))
                page, selected_obj = prepared.page, prepared.bound_target
                requested_fields = prepared.requested_fields
                if not (isinstance(proposal.action, DialogueAction) and proposal.action.tool == 'conversation'):
                    session.attempting_plan = prepared
                    session.failed_request = session.failed_plan = None
                    TargetResolution.clear_pending(session)
                    Continuation.clear_pending_page(session)
                    session.clarification = None

        action = proposal.action
        columns = proposal.presentation.columns
        result['display'] = dict(
            format=proposal.presentation.format,
            columns=columns,
            sourcePlacement=proposal.presentation.sourcePlacement,
            unavailableColumns=[c for c in columns if c not in SUPPORTED_COLUMNS.get(action.tool, set(columns))],
            columnIssues=[],
        )
        if isinstance(action, DialogueAction):
            _handle_dialogue_action(result, session, proposal, action, question, page, options, self.config.chat_reply_chars)
            return result
        if isinstance(action, SearchAction):
            await Continuation.run_experiment_search(
                gpcs,
                result,
                session,
                proposal,
                options,
                body.requestId,
                requested_fields,
                max_state_bytes=self.config.continuation_state_bytes,
            )
            _remember_query(session, result, proposal, question, requested_fields)
            return result
        if isinstance(action, CatalogAction):
            await catalog_fields(gpcs, result, action)
            _remember_query(session, result, proposal, question)
            return result
        if isinstance(action, MethodAction):
            if action.searchIn == 'body':
                await method_body_search(
                    gpcs,
                    result,
                    action.term,
                    action.page,
                    expected_generation=pending.generation if body.pageCursor else None,
                )
                query_id = pending.query_id if body.pageCursor else body.requestId
                Continuation.save_method_search_page(session, result, proposal, options, query_id)
            else:
                await method_search(gpcs, result, action.term, exact=action.match == 'exact')
            Continuation.enforce_continuation_limit(session, result, self.config.continuation_state_bytes)
            if not body.pageCursor:
                _remember_query(session, result, proposal, question)
            return result

        target = action.target
        obj = selected_obj
        if target.mode == 'name' and not from_selection:
            intent = {
                'part_experiments': 'part_experiments',
                'experiment_method': 'experiment_method',
                'measurements': 'measurements',
                'record_measurements': 'record_measurements',
            }.get(action.tool, 'overview')
            if target.match == 'contains':
                intent = 'find'
            resolved = await TargetResolution.resolve_name(
                gpcs,
                result,
                session,
                question,
                intent,
                NameRef(type=target.type, name=target.value),
                match=target.match,
                candidate_limit=self.config.name_candidate_limit,
                proposal=proposal,
            )
            obj = resolved.obj
            if not resolved.offered_choice and obj is None and action.tool == 'record_measurements':
                if (clarification and clarification.missing == 'target' and clarification.target == 'experiment'
                        and proposal.continuation == 'clarification'):
                    if context is not None:
                        kept = proposal.model_copy(deep=True)
                        kept.action.target = Target(mode='reference', reference='demonstrative', type='experiment')
                        kept.continuation = 'new'
                        kept.unresolvedRequirements = []
                        session.clarification = PendingClarification(
                            question, 'target', 'experiment', clarification.page, kept,
                        )
                    else:
                        retained = retain_record_correction(clarification, proposal, question)
                        session.clarification = retained if retained.plan else replace(retained, plan=proposal)
                    result['status'] = 'clarification'
                elif result['status'] == 'clarification':
                    kept = proposal.model_copy(deep=True)
                    if context is not None:
                        kept.action.target = Target(mode='reference', reference='demonstrative', type='experiment')
                        kept.continuation = 'new'
                        kept.unresolvedRequirements = []
                    session.clarification = PendingClarification(question, 'target', 'experiment', page, kept)
            if obj is None:
                return result
        if action.chooseRelated:
            await TargetResolution.offer_related(
                gpcs, result, session, body.message, action.chooseRelated, obj, proposal=proposal,
            )
            return result
        try:
            if action.tool == 'part_experiments':
                part = await gpcs.detail('part', obj['id'], target_detail=True, expected_name=obj.get('name'))
                previous = pending.state if body.pageCursor else None
                query_id = previous.query_id if previous else body.requestId
                try:
                    if isinstance(previous, AssociationState):
                        raise Failure(501, 'summary_unsupported', 'Continue the previously selected legacy stream.')
                    state = await summary_page(
                        gpcs,
                        result,
                        part,
                        query_id=query_id,
                        relationship_kinds=action.relationshipKinds,
                        state=previous,
                    )
                except Failure as exc:
                    if exc.code == 'source_changed':
                        Continuation.clear_pending_page(session)
                    if exc.code != 'summary_unsupported' or (previous is not None and not isinstance(previous, AssociationState)):
                        raise
                    if action.relationshipKinds == ['context-records']:
                        Continuation.clear_pending_page(session)
                        result.update(status='clarification', summary=text(options.language, 'legacy_context_association'))
                        return result
                    state = await association_page(
                        gpcs,
                        result,
                        part,
                        query_id=query_id,
                        relationship_kinds=action.relationshipKinds,
                        all_results=action.resultRange == 'all',
                        state=previous,
                    )
                Continuation.save_part_experiments_page(session, proposal, options, obj['id'], state)
                result['appliedQuery'] = dict(
                    hosts=[],
                    conditions=[],
                    combination='and',
                    sameRecord=True,
                    resultKind='experiments',
                    relationshipKinds=action.relationshipKinds,
                )
                kinds = {kind for row in result['partExperiments']['experiments'] for kind in row['relationshipKinds']}
                if options.style != 'ids_names':
                    result['summary'] = '\n'.join(
                        '- ' + text(options.language, key)
                        for kind, key in [('direct-records', 'direct_association'), ('context-records', 'context_association')]
                        if kind in kinds
                    ) or None
                session.related = [
                    {'type': 'experiment', 'id': item['experimentId'], 'name': item['name']}
                    for item in result['experimentDetails']
                ]
            elif action.tool == 'record_measurements':
                operands = record_operand_texts(question, action.recordId)
                await record_measurements(gpcs, result, obj, action.recordId, operand_texts=operands)
            elif action.tool == 'experiment_method':
                await experiment_method(gpcs, result, obj['id'], expected_name=obj.get('name'), steps=action.content == 'steps')
            elif action.tool == 'object_details' and action.fields:
                operands = record_operand_texts(question, action.recordId) if action.recordId else ()
                await visible_fields(
                    gpcs,
                    result,
                    obj,
                    '',
                    action.fields,
                    segment=action.segment,
                    expected_signature=pending.generation if body.pageCursor else None,
                    record_id=action.recordId,
                    operand_texts=operands,
                )
                query_id = pending.query_id if body.pageCursor else body.requestId
                Continuation.save_fields_page(session, result, proposal, options, obj, query_id)
            else:
                await self._retrieve(
                    gpcs,
                    model,
                    result,
                    session,
                    page,
                    obj,
                    question,
                    'measurements' if action.tool == 'measurements' else 'overview',
                    relationship_kinds=action.relationshipKinds,
                )
        except Failure as exc:
            if exc.code != 'object_not_found':
                raise
            TargetResolution.clear_pending(session)
            result.update(
                status='clarification' if from_selection else 'empty',
                summary=(
                    text(options.language, 'match_changed')
                    if from_selection
                    else text(options.language, 'object_empty', kind=entity_label(options.language, obj['type']), identity=obj['id'])
                ),
            )
            return result
        TargetResolution.clear_pending(session)
        session.current, session.page = obj, page
        if (self.config.query_orchestrator_mode == 'v2' and obj['type'] == 'part'
                and action.tool in ('part_experiments', 'measurements') and not body.pageCursor
                and result['status'] in ('answer', 'empty', 'partial', 'sources_only')):
            if session.association_turns and session.association_turns[-1].part_id != obj['id']:
                session.association_turns.clear()
            session.association_turns.append(AssociationTurn(obj['id'], action.tool))
            del session.association_turns[:-6]
        Continuation.enforce_continuation_limit(session, result, self.config.continuation_state_bytes)
        if not body.pageCursor:
            _remember_query(session, result, proposal, question, obj=obj)
        return result

    async def _retrieve(
        self,
        gpcs,
        model,
        result,
        session,
        page,
        obj,
        question,
        intent: DataIntent,
        *,
        candidate=False,
        relationship_kinds: Sequence[str] = ('direct-records', 'context-records'),
    ):
        kind = obj['type']
        if intent == 'find' or (intent == 'part_experiments' and kind != 'part') or (intent == 'experiment_method' and kind not in ('experiment', 'sample')):
            result.update(status='clarification', summary=text(result['answerLanguage'], 'query_target'))
            return
        try:
            related = await self._retrieve_evidence(
                gpcs, model, result, obj, question, intent, relationship_kinds=relationship_kinds,
            )
        except Failure as exc:
            if exc.code != 'object_not_found':
                raise
            TargetResolution.clear_pending(session)
            if candidate or 'name' in obj:
                result.update(status='clarification', summary=text(result['answerLanguage'], 'match_changed'))
            else:
                result.update(
                    status='empty',
                    summary=text(result['answerLanguage'], 'object_empty', kind=entity_label(result['answerLanguage'], kind), identity=obj['id']),
                )
            return

        current: SessionObject = {'type': kind, 'id': obj['id']}
        if kind == 'sample':
            current.update(experimentId=obj['experimentId'], sampleId=obj['sampleId'])
        session.current, session.page = current, page
        TargetResolution.clear_pending(session)
        session.related = related

    async def _retrieve_evidence(
        self,
        gpcs,
        model,
        result,
        obj: SessionObject,
        question: str,
        intent: DataIntent,
        *,
        relationship_kinds: Sequence[str] = ('direct-records', 'context-records'),
    ) -> list[SessionObject]:
        kind = obj['type']
        if intent == 'experiment_method':
            await experiment_method(
                gpcs,
                result,
                obj.get('experimentId', obj['id']),
                expected_name=obj.get('name') if kind == 'experiment' else None,
                steps=reply_options(question).methodContent == 'steps',
            )
            return []
        if kind == 'context':
            context = await gpcs.context(obj['id'], expected_name=obj.get('name'))
            result['sources'].append(dict(
                sourceId=f'context:{context.ID}', entityType='context', entityId=str(context.ID), label=context.name,
            ))
            result.update(
                status='answer',
                summary=text(
                    result['answerLanguage'],
                    'context_overview',
                    identity=context.ID,
                    name=literal(context.name),
                    host=literal(context.host),
                ),
            )
            return []
        if kind == 'method':
            await method_detail(gpcs, result, obj['id'], expected_name=obj.get('name'))
            return []
        if kind == 'part' and intent == 'overview':
            part = await gpcs.part_overview(obj['id'], expected_name=obj.get('name'))
            part_overview(result, part, self.config.overview_note_chars)
            return []
        if ((kind == 'experiment' and intent in ('overview', 'experiment_conditions'))
                or (kind == 'sample' and intent == 'experiment_conditions' and OVERALL.search(question))):
            fields, count = await gpcs.experiment_metadata(
                obj.get('experimentId', obj['id']),
                expected_name=obj.get('name') if kind == 'experiment' else None,
                sample_id=obj.get('sampleId'),
            )
            experiment_metadata(
                result,
                fields,
                count,
                conditions=intent == 'experiment_conditions',
                text_limit=self.config.evidence_chars,
            )
            return []

        data = await TargetResolution.checked_detail(gpcs, obj)
        associations_only = kind == 'part' and intent != 'measurements'
        if kind == 'part':
            await part_experiments(gpcs, result, data, relationship_kinds)
            result['appliedQuery'] = dict(
                hosts=[],
                conditions=[],
                combination='and',
                sameRecord=True,
                resultKind='records',
                relationshipKinds=list(relationship_kinds),
            )
            verified_ids = {row['experimentId'] for row in result['partExperiments']['experiments']}
            related = [
                {'type': 'experiment', 'id': item['experimentId'], 'name': item['name']}
                for item in result['experimentDetails']
                if item['experimentId'] in verified_ids
            ]
        else:
            experiment(result, data)
            if kind == 'sample':
                result['facts'] = [fact for fact in result['facts'] if fact['sampleId'] == obj['sampleId']]
            samples = dict.fromkeys(fact['sampleId'] for fact in result['facts'] if fact['sampleId'])
            related = [
                {'type': 'sample', 'id': sample, 'name': sample, 'experimentId': str(data['ID']), 'sampleId': sample}
                for sample in samples
            ]
        if associations_only:
            kinds = {kind for row in result['partExperiments']['experiments'] for kind in row['relationshipKinds']}
            notes = [
                text(result['answerLanguage'], key)
                for kind, key in [('direct-records', 'direct_association'), ('context-records', 'context_association')]
                if kind in kinds
            ]
            result['summary'] = '\n'.join('- ' + note for note in notes) if result['responseStyle'] != 'ids_names' and notes else None
            if result['status'] not in ('empty', 'partial'):
                result['status'] = 'answer'
        elif result['status'] != 'empty':
            result['summary'] = await summarize(model, question, result)
            if result['summary'] and result['status'] != 'partial':
                result['status'] = 'answer'
            elif not result['summary']:
                notice(result, 'model_unavailable', text(result['answerLanguage'], 'model_unavailable'))
        if not associations_only:
            result.update(presentation='measurements', partExperiments=None)
        return related
