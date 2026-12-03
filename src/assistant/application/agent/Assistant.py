"""Read-only query orchestration with validated model proposals."""
from collections.abc import Sequence
import asyncio
import json
from dataclasses import asdict, replace
import re
from uuid import uuid4


from assistant.contracts.Failure import Failure
from assistant.application.conversation.Reply import ReplyOptions, reply_options
from assistant.i18n.Catalog import condition_field_label, entity_label, error_text, text
from assistant.contracts.Contracts import ObjectRef
from assistant.application.conversation.Conversation import PendingChoice, PendingClarification, QueryState, SessionObject
from assistant.infrastructure.GPCSClient import CatalogMatch, GPCS
from assistant.infrastructure.ModelClient import Model
from assistant.application.agent.Planning import name_selection, plan
from assistant.application.agent.AgentLoop import (
    explicit_part_request, is_migrated_action, is_migrated_clarification, is_part_action, project_context,
)
from assistant.application.conversation.Conversation import AssociationTurn
from assistant.application.agent.RecordResume import retain_record_correction
from assistant.application.agent.RecordProjection import RECORD_COLUMNS
from assistant.application.agent.AssociationIntent import association_intent
from assistant.application.query.QueryPlan import ObjectAction, SearchAction, MethodAction, CatalogAction, DialogueAction, PlannedQuery, QueryPlan, Target, TargetKind
from assistant.application.agent.Validation import resolve_reference
from assistant.application.conversation.Conversation import PendingQuery
from assistant.application.query.QueryPlan import ExperimentSearch, SearchCondition, DataIntent, NameRef
from assistant.application.query.Associations import association_page, AssociationState
from assistant.application.query.AssociationSummary import summary_page
from assistant.application.query.Measurements import record_measurements
from assistant.application.query.Pagination import SearchPageState, search_pages
from assistant.application.agent.Summary import summarize
from assistant.application.agent.QueryIntent import (
    OVERALL, has_named_target, numbered_mentions, record_operand_texts, short_context_scope, typed_reference,
)
from assistant.application.query.Fields import visible_fields, method_body_search, catalog_fields
from assistant.application.query.Methods import method_detail, method_search, experiment_method
from assistant.application.query.Retrieval import (
    empty_result, experiment, experiment_metadata, literal, notice, part_experiments, part_overview,
)

SUPPORTED_COLUMNS = {'part_experiments':{'experimentId','name','relationshipKinds','methodId','source'},
                     'experiment_search':{'experimentId','name','matchingRecords','matchingConditions','methodId','source'},
                     'record_measurements':RECORD_COLUMNS}

DIALOGUE = {
    '你好': 'greeting', '您好': 'greeting', '你好呀': 'greeting',
    '早上好': 'greeting', '晚上好': 'greeting', 'hi': 'greeting',
    'hello': 'greeting', 'hey': 'greeting',
    '谢谢': 'thanks', '谢谢你': 'thanks', 'thanks': 'thanks', 'thank you': 'thanks',
    '你是谁': 'help', '你能做什么': 'help', 'what can you do': 'help',
}



def _offer(result, session: QueryState, question: str, intent: DataIntent, objects: list[SessionObject],
           *, page_or_previous: bool = False, method_directory: bool = False) -> None:
    pending = PendingChoice(question, intent, {str(uuid4()): obj for obj in objects}, method_directory=method_directory)
    pending.reply = ReplyOptions(language=result['answerLanguage'], style=result['responseStyle'],
                                 methodContent=reply_options(question).methodContent)
    session.pending = pending
    if page_or_previous:
        pending.scopes = dict(zip(pending.candidates, ('page', 'previous'), strict=True))
    result.update(status='clarification', summary=text(result['answerLanguage'], 'choose'))
    _show_candidates(result, pending)


def _show_candidates(result, pending: PendingChoice) -> None:
    for key, obj in pending.candidates.items():
        result['candidates'].append(dict(candidateId=key, type=obj['type'], id=obj['id'],
                                         name=obj.get('name', obj['id']),
                                         experimentId=obj.get('experimentId'),
                                         sampleId=obj.get('sampleId'), referenceScope=pending.scopes.get(key),
                                         verification='method-directory' if pending.method_directory else None))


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


def _applied_search(result, action: SearchAction) -> None:
    if result.get('experimentSearch') is not None:
        result['appliedQuery'] = dict(hosts=[host.model_dump() for host in action.hosts],
            conditions=[condition.model_dump() for condition in action.conditions], combination='and',
            sameRecord=True, resultKind='experiments', relationshipKinds=[])


def _target_prompt(kind: TargetKind) -> str:
    return 'sample_parent' if kind == 'sample' else f'target_{kind}'


def _missing_target_prompt(question: str, page, session: QueryState, hint: TargetKind | None = None) -> str | None:
    target = typed_reference(question)
    if target is None and hint is not None:
        target = Target(mode='reference', type=hint, reference='demonstrative')
    if target and not numbered_mentions(question) and not has_named_target(question) and resolve_reference(target, page, session.current) is None:
        return _target_prompt(target.type)
    return None


async def _checked_detail(gpcs: GPCS, obj: SessionObject):
    kind = 'experiment' if obj['type'] == 'sample' else obj['type']
    identity = obj['experimentId'] if obj['type'] == 'sample' else obj['id']
    return await gpcs.detail(kind, identity, target_detail=True,
                             expected_name=obj.get('name') if obj['type'] != 'sample' else None,
                             sample_id=obj.get('sampleId'))


def _remember_query(session: QueryState, result, plan: QueryPlan, question: str,
                    fields: tuple[str, ...] = (), obj: SessionObject | None = None) -> None:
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


class Assistant:
    def __init__(self,config,gpcs_transport=None,model_transport=None):
        self.config,self.gpcs_transport,self.model_transport=config,gpcs_transport,model_transport
        self.gpcs_semaphore=asyncio.Semaphore(config.gpcs_concurrency)

    async def execute(self, body, cid, session: QueryState, *, gpcs=None, verify_access=None):
        options = reply_options(body.message, body.locale)
        result = empty_result(body,cid)
        result.update(answerLanguage=options.language,responseStyle=options.style)
        if options.clarification:
            result.update(status='clarification',summary=text(options.language,options.clarification))
            return result
        page = {'type':body.pageObject.type,'id':body.pageObject.id} if body.pageObject else None
        gpcs = gpcs or GPCS(self.config,self.gpcs_transport,self.gpcs_semaphore)
        model = Model(self.config,self.model_transport,gpcs.deadline,request_id=body.requestId)
        pending = session.pending_page
        clarification = session.clarification
        question = body.message
        requested_fields = ()
        context = None
        selection = body.selection.candidateId if body.selection else None
        if not selection and session.pending and not body.pageCursor:
            scope = short_context_scope(question)
            if scope:
                selection = next((key for key, value in session.pending.scopes.items() if value == scope), None)
            ordinal = _candidate_number(question)
            if ordinal is not None:
                candidates = list(session.pending.candidates)
                if not 1 <= ordinal <= len(candidates):
                    result.update(status='clarification', summary=text(session.pending.reply.language, 'choice_range',
                                                                      count=len(candidates)),
                                  answerLanguage=session.pending.reply.language)
                    _show_candidates(result, session.pending)
                    return result
                selection = candidates[ordinal - 1]
        if body.pageCursor:
            if pending is None or pending.token != body.pageCursor:
                raise Failure(409, 'page_expired', 'Pagination cursor does not match active state.')
            options = pending.reply
            result.update(answerLanguage=options.language, responseStyle=options.style)
            proposal = pending.plan
            if pending.kind == 'experiment_search':
                if not isinstance(pending.state, SearchPageState):
                    raise Failure(409, 'page_expired', 'Experiment search continuation state is missing.')
                try:
                    state = await search_pages(
                        gpcs, result, None,
                        query_id=pending.state.query_id,
                        all_results=isinstance(proposal.action, SearchAction) and proposal.action.resultRange == 'all',
                        state=pending.state,
                    )
                except Failure as exc:
                    if exc.status == 409:
                        session.pending_page = None
                    raise
                session.pending_page = (
                    PendingQuery(state.token, proposal, options, 'experiment_search', state, query_id=state.query_id)
                    if state else None
                )
                if proposal:
                    result['display'] = dict(
                        format=proposal.presentation.format,
                        columns=proposal.presentation.columns,
                        sourcePlacement=proposal.presentation.sourcePlacement,
                        unavailableColumns=[c for c in proposal.presentation.columns if c not in SUPPORTED_COLUMNS['experiment_search']],
                        columnIssues=[],
                    )
                    if isinstance(proposal.action, SearchAction):
                        _applied_search(result, proposal.action)
                self._limit_continuation(session, result)
                return result
            selected_obj = (resolve_reference(proposal.action.target, page, session.current)
                            if isinstance(proposal.action, ObjectAction) else None)
        elif selection:
            choice=session.pending
            obj=choice.candidates.get(selection) if choice else None
            if obj is None:
                raise Failure(422, 'invalid_request', 'Selected candidate does not belong to the active choice.')
            question=choice.question
            options=choice.reply
            if choice.plan is None:
                scope = choice.scopes.get(selection)
                pending_target = session.clarification
                if not scope or not pending_target:
                    raise Failure(422, 'invalid_request', 'Selected candidate scope does not match active clarification.')
                prepared = await plan(model, question, pending_target.page, pending_target.previous,
                                      selected_scope=scope, language=options.language)
                if not isinstance(prepared, PlannedQuery) or not isinstance(prepared.plan.action, ObjectAction):
                    raise Failure(500, 'plan_unverified', 'Query requirements could not be verified.')
                proposal = prepared.plan
            else:
                proposal=choice.plan.model_copy(deep=True)
            selected_obj=obj
            proposal.action.chooseRelated=None
            if session.clarification:
                page = session.clarification.page
            session.clarification = None
            session.failed_request = session.failed_plan = None
            session.attempting_plan = PlannedQuery(proposal, question, bound_target=obj, page=page)
            result.update(answerLanguage=options.language,responseStyle=options.style)
        else:
            dialogue=DIALOGUE.get(body.message.strip().casefold().rstrip('!?！？。.,，;；').strip())
            if dialogue:
                result.update(status='answer',summary=text(options.language,dialogue)[:self.config.chat_reply_chars])
                return result
            last_action = session.last_query.plan.action if session.last_query else None
            has_unmigrated_last = last_action is not None and not is_migrated_action(last_action)
            migrated_failed = (
                session.failed_request is None
                or (session.failed_draft is None
                    and (session.failed_plan is None or is_migrated_action(session.failed_plan.plan.action)))
            )
            migrated_pending = clarification is None or is_migrated_clarification(clarification)
            migrated_choice = (
                session.pending is not None
                and (session.pending.plan is None or is_migrated_action(session.pending.plan.action))
            )
            if (self.config.query_orchestrator_mode == 'v2' and verify_access is not None
                    and migrated_pending and migrated_failed
                    and (not has_unmigrated_last or clarification is not None
                         or migrated_choice or explicit_part_request(body.message))):
                model.call_limit = self.config.max_model_calls or self.config.model_calls
                context = await project_context(gpcs, session, body.message, verify_access)
                if context.needs_choice:
                    result.update(status='clarification', summary=text(options.language, 'choose'))
                    return result
            prepared = await plan(model, body.message, page, session.current, language=options.language,
                                  pending=clarification, last=session.last_query,
                                  failed_request=session.failed_request, failed_plan=session.failed_plan,
                                  failed_draft=session.failed_draft, proposal_context=context)
            if isinstance(prepared, PendingClarification):
                session.pending = session.pending_page = None
                session.clarification = prepared
                if not (prepared.plan and is_part_action(prepared.plan.action)):
                    session.association_turns.clear()
                if prepared.plan and prepared.plan.continuation == 'new' and not prepared.failed_target:
                    session.failed_request = session.failed_plan = None
                if prepared.condition_options:
                    summary = text(options.language, 'condition_combination')
                    labels = '\n'.join(f'{index}. {literal(value)}' for index, value in enumerate(prepared.condition_options, 1))
                    result.update(status='unsupported', summary=f'{summary}\n\n{labels}')
                    return result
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
                    _offer(result, session, prepared.question, 'overview', [prepared.page, prepared.previous],
                           page_or_previous=True)
                    session.pending.plan = prepared.plan
                    summary = text(options.language, 'target_page_or_previous', page_id=prepared.page['id'],
                                   previous_id=prepared.previous['id'])
                result.update(status='clarification', summary=summary)
                return result
            proposal, question = prepared.plan, prepared.question
            if proposal.continuation == 'new' and not (isinstance(proposal.action, ObjectAction)
                    and proposal.action.target.type == 'part' and proposal.action.tool in ('part_experiments', 'measurements')):
                session.association_turns.clear()
            if prepared.display_limited:
                result['notices'].append(dict(code='display_limited', text=text(options.language, 'display_limited')))
            page, selected_obj = prepared.page, prepared.bound_target
            requested_fields = prepared.requested_fields
            if not (isinstance(proposal.action, DialogueAction) and proposal.action.tool=='conversation'):
                session.attempting_plan = prepared
                session.failed_request = session.failed_plan = None
                session.pending = None
                session.pending_page = None
                session.clarification = None
        action=proposal.action
        columns=proposal.presentation.columns
        result['display']=dict(format=proposal.presentation.format,columns=columns,sourcePlacement=proposal.presentation.sourcePlacement,
            unavailableColumns=[c for c in columns if c not in SUPPORTED_COLUMNS.get(action.tool,set(columns))],columnIssues=[])
        if isinstance(action,DialogueAction):
            if action.tool == 'unsupported':
                reason = action.reason if action.reason in ('condition_combination', 'method_body_exact',
                                                            'association_context_measurements') else 'readonly'
                missing = {'condition_combination': 'condition', 'method_body_exact': 'condition',
                           'association_context_measurements': 'relationship'}.get(reason)
                if missing:
                    session.clarification = PendingClarification(question[:2000], missing, None, page,
                        proposal if reason == 'association_context_measurements' else None)
                result.update(status='unsupported', summary=text(options.language, reason))
                return result
            if action.tool == 'clarification':
                result.update(status='clarification', summary=text(options.language, 'target'))
                missing = action.missingSlot or ('target' if action.missingTarget else None)
                if missing:
                    session.clarification = PendingClarification(question[:2000], missing, action.missingTarget, page,
                        proposal if action.reason == 'association_context_measurements' else None)
                if missing == 'target':
                    prompt = _missing_target_prompt(question, page, session, action.missingTarget) or 'target'
                elif missing == 'result_kind':
                    prompt = 'association_grain'
                elif missing == 'relationship':
                    prompt = ('association_context_measurements' if action.reason == 'association_context_measurements'
                              else 'association_scope')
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
                        return result
                    else:
                        prompt = None if action.reason else ('condition_unit' if missing == 'unit' else 'condition_required')
                else:
                    prompt = _missing_target_prompt(question, page, session, action.missingTarget)
                    association = association_intent(question)
                    if not prompt and association:
                        prompt = association.clarification
                if prompt:
                    result['summary'] = text(options.language, prompt)
                elif action.reason:
                    result['summary'] = literal(action.reason[:self.config.chat_reply_chars])
            else:
                reason = action.reason if action.reason in ('greeting', 'thanks', 'help', 'query_paused') else 'help'
                result.update(status='answer', summary=text(options.language, reason))
            return result
        if isinstance(action, SearchAction):
            operators = {'eq': '=', 'contains': '#', 'gt': '>', 'gte': '>=', 'lt': '<', 'lte': '<='}
            search = ExperimentSearch(
                hosts=[host.value for host in action.hosts],
                conditions=[SearchCondition(condition.field, operators[condition.op], condition.value,
                                            condition.scope, condition.unit, requested)
                            for condition, requested in zip(action.conditions, requested_fields, strict=True)],
                methods=action.includeMethods, host_groups=any(host.match == 'group' for host in action.hosts),
            )
            session.pending_page = None
            try:
                state = await search_pages(
                    gpcs, result, search,
                    query_id=body.requestId,
                    all_results=action.resultRange == 'all',
                )
            except Failure as exc:
                if exc.status == 409:
                    session.pending_page = None
                raise
            session.pending_page = (
                PendingQuery(state.token, proposal, options, 'experiment_search', state, query_id=state.query_id)
                if state else None
            )
            _applied_search(result, action)
            self._limit_continuation(session, result)
            _remember_query(session, result, proposal, question, requested_fields)
            return result
        if isinstance(action,CatalogAction):
            await catalog_fields(gpcs,result,action)
            _remember_query(session, result, proposal, question)
            return result
        if isinstance(action,MethodAction):
            if action.searchIn=='body':
                await method_body_search(gpcs,result,action.term,action.page,expected_generation=pending.generation if body.pageCursor else None)
                query_id=pending.query_id if body.pageCursor else body.requestId
                if result.get('methodSearch') is not None:
                    result['methodSearch'].update(queryId=query_id,nextCursor=None)
                if result.get('methodSearch',{}).get('hasMore'):
                    following=proposal.model_copy(deep=True)
                    following.action.page+=1
                    token=str(uuid4())
                    query_id=pending.query_id if body.pageCursor else body.requestId
                    session.pending_page=PendingQuery(token,following,options,'method_search',query_id=query_id,generation=result['methodSearch']['generation'])
                    result['methodSearch'].update(queryId=query_id,nextCursor=token)
                else:
                    session.pending_page=None
            else:
                await method_search(gpcs,result,action.term,exact=action.match=='exact')
            self._limit_continuation(session,result)
            if not body.pageCursor:
                _remember_query(session, result, proposal, question)
            return result
        target=action.target
        obj=selected_obj
        if target.mode=='name' and not selection:
            intent={'part_experiments':'part_experiments','experiment_method':'experiment_method',
                    'measurements':'measurements','record_measurements':'record_measurements'}.get(action.tool,'overview')
            if target.match=='contains': intent='find'
            try:
                obj=await self._resolve_name(gpcs,result,session,question,intent,NameRef(type=target.type,name=target.value),match=target.match)
            except Failure as exc:
                if exc.code not in ('invalid_search_name','object_not_found'): raise
                result.update(status='clarification', summary=error_text(options.language, exc.message_key, fallback_code=exc.code) if exc.code == 'invalid_search_name' else text(options.language, 'match_changed'))
                obj = None
            if session.pending:
                session.pending.plan=proposal
            elif obj is None and action.tool == 'record_measurements':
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
            if obj is None: return result
        if action.chooseRelated:
            await self._offer_related(gpcs,result,session,body.message,action.chooseRelated,obj)
            if session.pending: session.pending.plan=proposal
            return result
        try:
            if action.tool=='part_experiments':
                part=await gpcs.detail('part',obj['id'],target_detail=True,expected_name=obj.get('name'))
                previous = pending.state if body.pageCursor else None
                query_id = previous.query_id if previous else body.requestId
                try:
                    if isinstance(previous, AssociationState):
                        raise Failure(501, 'summary_unsupported', 'Continue the previously selected legacy stream.')
                    state = await summary_page(gpcs, result, part, query_id=query_id,
                        relationship_kinds=action.relationshipKinds, state=previous)
                except Failure as exc:
                    if exc.code == 'source_changed':
                        session.pending_page = None
                    if exc.code != 'summary_unsupported' or (previous is not None and not isinstance(previous, AssociationState)):
                        raise
                    if action.relationshipKinds == ['context-records']:
                        session.pending_page = None
                        result.update(status='clarification', summary=text(options.language, 'legacy_context_association'))
                        return result
                    state = await association_page(gpcs,result,part,query_id=query_id,
                        relationship_kinds=action.relationshipKinds,all_results=action.resultRange=='all',state=previous)
                if state:
                    continued=proposal.model_copy(deep=True)
                    continued.action.target=Target(mode='id',type='part',id=obj['id'])
                    session.pending_page=PendingQuery(state.token,continued,options,'part_experiments',state)
                else:
                    session.pending_page=None
                result['appliedQuery']=dict(hosts=[],conditions=[],combination='and',sameRecord=True,resultKind='experiments',relationshipKinds=action.relationshipKinds)
                kinds={kind for row in result['partExperiments']['experiments'] for kind in row['relationshipKinds']}
                if options.style!='ids_names':
                    result['summary']='\n'.join('- '+text(options.language,key) for kind,key in [('direct-records','direct_association'),('context-records','context_association')] if kind in kinds) or None
                session.related=[{'type':'experiment','id':item['experimentId'],'name':item['name']} for item in result['experimentDetails']]

            elif action.tool=='record_measurements':
                operands = record_operand_texts(question, action.recordId)
                await record_measurements(gpcs,result,obj,action.recordId,operand_texts=operands)
            elif action.tool=='experiment_method':
                await experiment_method(gpcs,result,obj['id'],expected_name=obj.get('name'),steps=action.content=='steps')
            elif action.tool=='object_details' and action.fields:
                operands = record_operand_texts(question, action.recordId) if action.recordId else ()
                await visible_fields(gpcs, result, obj, '', action.fields, segment=action.segment,
                                     expected_signature=pending.generation if body.pageCursor else None,
                                     record_id=action.recordId, operand_texts=operands)
                signature=result.pop('_continuationGeneration',None)
                fields=result.get('visibleFields')
                query_id=pending.query_id if body.pageCursor else body.requestId
                if fields: fields.update(queryId=query_id,nextCursor=None)
                if fields and fields['page']<fields['pageCount']:
                    following=proposal.model_copy(deep=True)
                    following.action.segment+=1
                    following.action.target=Target(mode='id',type=obj['type'],id=obj['id'])
                    token=str(uuid4())
                    query_id=pending.query_id if body.pageCursor else body.requestId
                    session.pending_page=PendingQuery(token,following,options,'fields',query_id=query_id,generation=signature)
                    fields.update(queryId=query_id,nextCursor=token)
                else:
                    session.pending_page=None
            else:
                await self._retrieve(gpcs,model,result,session,page,obj,question,'measurements' if action.tool=='measurements' else 'overview',relationship_kinds=action.relationshipKinds)
        except Failure as exc:
            if exc.code!='object_not_found': raise
            session.pending=None
            result.update(status='clarification' if selection else 'empty', summary=text(options.language, 'match_changed') if selection else text(options.language, 'object_empty', kind=entity_label(options.language, obj['type']), identity=obj['id']))
            return result
        session.pending=None
        session.current,session.page=obj,page
        if (self.config.query_orchestrator_mode == 'v2' and obj['type'] == 'part'
                and action.tool in ('part_experiments', 'measurements') and not body.pageCursor
                and result['status'] in ('answer', 'empty', 'partial', 'sources_only')):
            if session.association_turns and session.association_turns[-1].part_id != obj['id']:
                session.association_turns.clear()
            session.association_turns.append(AssociationTurn(obj['id'], action.tool))
            del session.association_turns[:-6]
        self._limit_continuation(session,result)
        if not body.pageCursor:
            _remember_query(session, result, proposal, question, obj=obj)
        return result

    def _limit_continuation(self, session, result):
        pending = session.pending_page
        if pending is None or pending.plan is None:
            return
        size = len(pending.plan.model_dump_json().encode()) + len(pending.token.encode()) + len((pending.generation or '').encode())
        if pending.state is not None:
            size += len(json.dumps(asdict(pending.state), ensure_ascii=False).encode())
        if size <= self.config.continuation_state_bytes:
            return
        session.pending_page=None
        if result.get('experimentSearch'): result['experimentSearch']['coverage']['nextCursor']=None
        if result.get('partExperiments') and result['partExperiments'].get('coverage'): result['partExperiments']['coverage']['nextCursor']=None
        for field in ('visibleFields','methodSearch'):
            if result.get(field): result[field]['nextCursor']=None
        result['status']='partial'
        notice(result, 'continuation_limit', text(result['answerLanguage'], 'continuation_limit'))

    async def _resolve_name(self, gpcs, result, session, question, intent: DataIntent, target: NameRef, *, match: str = 'exact') -> SessionObject | None:
        kind = target.type or {'part_experiments': 'part', 'experiment_method': 'experiment'}.get(intent)
        if kind == 'experiment' and intent == 'part_experiments':
            result.update(status='clarification', summary=text(result['answerLanguage'], 'part_target'))
            return None
        matches: list[CatalogMatch] = []
        complete = True
        kinds = (kind,) if kind else ('part', 'experiment')
        for entity in kinds:
            search = await gpcs.search_name(entity, target.name)
            matches.extend(search.matches)
            complete = complete and search.complete

        key = target.name.strip().casefold()
        exact = [match for match in matches if match.name.strip().casefold() == key]
        if match=='exact':
            matches = exact
        elif exact and complete and intent != 'find':
            matches = exact
        requires_selection = kind == 'method' and name_selection(question) == 'required'
        if len(matches) == 1 and complete and intent != 'find' and not requires_selection:
            return _catalog_object(matches[0])

        limit = self.config.name_candidate_limit
        partial = not complete or len(matches) > limit
        if partial:
            notice(result, 'name_search_partial', text(result['answerLanguage'], 'name_partial'))
        if not matches:
            result.update(status='clarification' if partial else 'empty', summary=text(result['answerLanguage'], 'name_empty'))
            return None
        matches.sort(key=lambda match: (match.name.strip().casefold() != key, match.kind != 'part', int(match.id)))
        objects = [_catalog_object(match) for match in matches[:limit]]
        if intent == 'record_measurements':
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
                return None
        elif kind != 'method':
            for candidate in objects:
                await _checked_detail(gpcs, candidate)
        _offer(result, session, question, 'overview' if intent == 'find' else intent, objects,
               method_directory=kind == 'method')
        return None

    async def _offer_related(self, gpcs, result, session, question, choice_type, obj):
        candidates = [item for item in session.related if item['type'] == choice_type] if obj and obj == session.current else []
        if not candidates:
            result.update(status='clarification', summary=text(result['answerLanguage'], 'related_first'))
            return
        try:
            if choice_type == 'sample':
                # All sample choices share the same verified experiment.
                data = await _checked_detail(gpcs, obj)
                sample_ids = {row.get('sampleID') for row in data['records']}
                if any(candidate['sampleId'] not in sample_ids for candidate in candidates):
                    raise Failure(404, 'object_not_found', 'Related sample no longer exists in experiment.')
            else:
                for candidate in candidates:
                    await _checked_detail(gpcs, candidate)
        except Failure as exc:
            if exc.code != 'object_not_found':
                raise
            result.update(status='clarification', summary=text(result['answerLanguage'], 'related_changed'))
            return
        intent = 'measurements' if choice_type == 'sample' else 'experiment_conditions'
        _offer(result, session, question, intent, candidates)

    async def _retrieve(self, gpcs, model, result, session, page, obj, question, intent: DataIntent, *, candidate=False, relationship_kinds: Sequence[str]=('direct-records','context-records')):
        kind = obj['type']
        if intent == 'find' or (intent == 'part_experiments' and kind != 'part') or (intent == 'experiment_method' and kind not in ('experiment', 'sample')):
            result.update(status='clarification', summary=text(result['answerLanguage'], 'query_target'))
            return
        try:
            related = await self._retrieve_evidence(gpcs, model, result, obj, question, intent, relationship_kinds=relationship_kinds)
        except Failure as exc:
            if exc.code != 'object_not_found':
                raise
            session.pending = None
            if candidate or 'name' in obj:
                result.update(status='clarification', summary=text(result['answerLanguage'], 'match_changed'))
            else:
                result.update(status='empty', summary=text(result['answerLanguage'], 'object_empty', kind=entity_label(result['answerLanguage'], kind), identity=obj['id']))
            return

        current: SessionObject = {'type': kind, 'id': obj['id']}
        if kind == 'sample':
            current.update(experimentId=obj['experimentId'], sampleId=obj['sampleId'])
        session.current, session.page = current, page
        session.pending, session.related = None, related

    async def _retrieve_evidence(self, gpcs, model, result, obj: SessionObject, question: str,
                                 intent: DataIntent, *, relationship_kinds: Sequence[str]=('direct-records','context-records')) -> list[SessionObject]:
        kind = obj['type']
        if intent == 'experiment_method':
            await experiment_method(gpcs, result, obj.get('experimentId', obj['id']), expected_name=obj.get('name') if kind == 'experiment' else None,
                                    steps=reply_options(question).methodContent == 'steps')
            return []
        if kind == 'context':
            context = await gpcs.context(obj['id'], expected_name=obj.get('name'))
            result['sources'].append(dict(sourceId=f'context:{context.ID}', entityType='context', entityId=str(context.ID), label=context.name))
            result.update(status='answer', summary=text(result['answerLanguage'], 'context_overview', identity=context.ID, name=literal(context.name), host=literal(context.host)))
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
                expected_name=obj.get('name') if kind == 'experiment' else None, sample_id=obj.get('sampleId'),
            )
            experiment_metadata(result, fields, count, conditions=intent == 'experiment_conditions',
                                text_limit=self.config.evidence_chars)
            return []

        data = await _checked_detail(gpcs, obj)
        associations_only = kind == 'part' and intent != 'measurements'
        if kind == 'part':
            await part_experiments(gpcs, result, data, relationship_kinds)
            result['appliedQuery'] = dict(hosts=[], conditions=[], combination='and', sameRecord=True,
                                          resultKind='records', relationshipKinds=list(relationship_kinds))
            verified_ids = {row['experimentId'] for row in result['partExperiments']['experiments']}
            related = [{'type': 'experiment', 'id': item['experimentId'], 'name': item['name']}
                       for item in result['experimentDetails'] if item['experimentId'] in verified_ids]
        else:
            experiment(result, data)
            if kind == 'sample':
                result['facts'] = [fact for fact in result['facts'] if fact['sampleId'] == obj['sampleId']]
            samples = dict.fromkeys(fact['sampleId'] for fact in result['facts'] if fact['sampleId'])
            related = [{'type': 'sample', 'id': sample, 'name': sample,
                        'experimentId': str(data['ID']), 'sampleId': sample} for sample in samples]
        if associations_only:
            kinds = {kind for row in result['partExperiments']['experiments'] for kind in row['relationshipKinds']}
            notes = [text(result['answerLanguage'], key) for kind, key in
                     [('direct-records', 'direct_association'), ('context-records', 'context_association')] if kind in kinds]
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
