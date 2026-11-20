"""Read-only query orchestration with validated model proposals."""
import asyncio
import re
from uuid import uuid4

from pydantic import ValidationError

from assistant.contracts.Failure import Failure
from assistant.application.Reply import QueryError, ReplyOptions, reply_options, text, error_message
from assistant.application.agent.Request import query_text
from assistant.contracts.Contracts import ObjectRef
from assistant.application.Conversation import PendingChoice, Session, SessionObject
from assistant.infrastructure.GPCSClient import CatalogMatch, GPCS
from assistant.infrastructure.ModelClient import Model
from assistant.application.agent.Planning import plan
from assistant.application.agent.Discovery import analyze_experiment_search
from assistant.application.query.Pagination import search_page
from assistant.application.agent.Summary import summarize
from assistant.application.agent.QueryIntent import (
    ENTITY, OVERALL, QUOTED_NAME, DataIntent, NameRef, Question, analyze_question,
    entity_kind, literal_name_in,
)
from assistant.application.query.Fields import requested_fields, visible_fields, method_body_search, catalog_fields
from assistant.application.agent.Fields import catalog_filter, method_body_term
from assistant.application.query.Methods import method_detail, method_search, experiment_method
from assistant.application.query.Retrieval import (
    empty_result, experiment, experiment_metadata, literal, notice, part_experiments, part_overview,
)

UNSUPPORTED = re.compile(
    r'修改|删除|上传|保存|写入|新增|调用其他\s*API|外部\s*API|https?://|'
    r'\b(?:write|update|delete|upload|save|insert|modify|create|remove|PubMed|UniProt|NCBI)\b', re.I,
)
DIALOGUE = {
    '你好': 'greeting', '您好': 'greeting', '你好呀': 'greeting',
    '早上好': 'greeting', '晚上好': 'greeting', 'hi': 'greeting',
    'hello': 'greeting', 'hey': 'greeting',
    '谢谢': 'thanks', '谢谢你': 'thanks', 'thanks': 'thanks', 'thank you': 'thanks',
    '你是谁': 'help', '你能做什么': 'help', 'what can you do': 'help',
}



def _reference(hints: Question, page: SessionObject | None, session: Session) -> SessionObject | None:
    def compatible(obj: SessionObject | None) -> bool:
        if not obj:
            return False
        kind = 'experiment' if obj['type'] == 'sample' else obj['type']
        expected = hints.reference_type or ('part' if hints.intent == 'part_experiments' else None)
        return expected is None or kind == expected

    if hints.reference == 'page':
        return page if compatible(page) else None
    if hints.reference == 'previous':
        return session.current if compatible(session.current) else None
    if hints.reference in ('context', 'demonstrative'):
        if hints.reference == 'demonstrative' and page != session.page and compatible(page):
            return page
        if compatible(session.current):
            return session.current
        return page if compatible(page) else None
    return None


def _offer(result, session: Session, question: str, intent: DataIntent, objects: list[SessionObject]) -> None:
    pending = PendingChoice(question, intent, {str(uuid4()): obj for obj in objects})
    pending.reply = ReplyOptions(language=result['answerLanguage'], style=result['responseStyle'],
                                 methodContent=reply_options(question).methodContent)
    session.pending = pending
    result.update(status='clarification', summary=text(result['answerLanguage'], 'choose'))
    for key, obj in pending.candidates.items():
        result['candidates'].append(dict(candidateId=key, type=obj['type'], id=obj['id'],
                                         name=obj.get('name', obj['id']), experimentId=obj.get('experimentId'),
                                         sampleId=obj.get('sampleId')))


def _catalog_object(match: CatalogMatch) -> SessionObject:
    return {'type': match.kind, 'id': match.id, 'name': match.name}


async def _checked_detail(gpcs: GPCS, obj: SessionObject):
    kind = 'experiment' if obj['type'] == 'sample' else obj['type']
    identity = obj['experimentId'] if obj['type'] == 'sample' else obj['id']
    return await gpcs.detail(kind, identity, target_detail=True,
                             expected_name=obj.get('name') if obj['type'] != 'sample' else None,
                             sample_id=obj.get('sampleId'))


class Assistant:
    def __init__(self,config,gpcs_transport=None,model_transport=None):
        self.config,self.gpcs_transport,self.model_transport=config,gpcs_transport,model_transport
        self.gpcs_semaphore=asyncio.Semaphore(config.gpcs_concurrency)

    async def execute(self, body, cid, session: Session, *, gpcs=None):
        options = reply_options(body.message, body.locale)
        if body.selection and session.pending:
            options = session.pending.reply
        elif body.pageCursor and session.pending_page:
            options = session.pending_page.reply
        result = empty_result(body, cid)
        result.update(answerLanguage=options.language, responseStyle=options.style)
        if options.clarification:
            result.update(status='clarification', summary=text(options.language, options.clarification))
            return result
        page: SessionObject | None = {'type': body.pageObject.type, 'id': body.pageObject.id} if body.pageObject else None
        gpcs = gpcs or GPCS(self.config, self.gpcs_transport, self.gpcs_semaphore)
        model = Model(self.config, self.model_transport, gpcs.deadline, request_id=body.requestId)

        if body.pageCursor:
            await search_page(gpcs, result, None, session, body)
            return result

        if body.selection:
            pending = session.pending
            obj = pending.candidates.get(body.selection.candidateId) if pending else None
            if obj is None:
                raise Failure(422, 'invalid_request', '候选不属于本会话当前的选择。')
            await self._retrieve(gpcs, model, result, session, page, obj, pending.question, pending.intent, candidate=True)
            return result

        session.pending = None
        question = body.message
        retrieval_question = query_text(question)
        # The protocol client also enforces the read-only boundary independently of wording.
        if UNSUPPORTED.search(QUOTED_NAME.sub(' ', question)):
            result.update(status='unsupported', summary=text(result['answerLanguage'], 'readonly'))
            return result
        dialogue = DIALOGUE.get(retrieval_question.strip().casefold().rstrip('!?！？。.,，;；').strip())
        if dialogue:
            result.update(status='answer', summary=text(options.language, dialogue)[:self.config.chat_reply_chars])
            return result
        try:
            metadata_filter = catalog_filter(retrieval_question)
            if metadata_filter:
                await catalog_fields(gpcs, result, metadata_filter)
                return result
            body_term = method_body_term(retrieval_question)
            if body_term:
                await method_body_search(gpcs, result, *body_term)
                return result
            discovery = analyze_experiment_search(retrieval_question)
            if discovery is not None:
                await search_page(gpcs, result, discovery, session, body)
                return result
            hints = analyze_question(question)
        except ValidationError:
            result.update(status='clarification', summary=text(result['answerLanguage'], 'name_limit'))
            return result
        except QueryError as exc:
            result.update(status='clarification', summary=text(options.language, exc.code))
            return result

        target, intent = hints.target, hints.intent
        obj = _reference(hints, page, session)
        if hints.choice_type:
            await self._offer_related(gpcs, result, session, question, hints.choice_type, obj)
            return result
        if intent is None or (target is None and obj is None):
            proposal = await plan(model, question, obj)
            if proposal and proposal.intent == 'unsupported':
                result.update(status='unsupported', summary=text(result['answerLanguage'], 'readonly'))
                return result
            if proposal and proposal.intent not in ('clarification', 'conversation'):
                proposed = proposal.target
                if target is None:
                    # Typed numbers are accepted only by the deterministic parser above.
                    if isinstance(proposed, NameRef) and literal_name_in(question, proposed.name):
                        kinds = {entity_kind(word) for word in re.findall(ENTITY, QUOTED_NAME.sub(' ', question), re.I)}
                        kind = next(iter(kinds)) if len(kinds) == 1 else None
                        target = NameRef(type=kind, name=proposed.name)
                    if proposed is not None and target is None:
                        obj = None
                intent = intent or proposal.intent

        intent = intent or 'overview'
        if isinstance(target, NameRef):
            try:
                if intent == 'method_search':
                    await method_search(gpcs, result, target.name)
                    return result
                obj = await self._resolve_name(gpcs, result, session, question, intent, target)
            except Failure as exc:
                if exc.code == 'invalid_search_name':
                    result.update(status='clarification', summary=error_message(exc.code, exc.message, options.language))
                elif exc.code == 'object_not_found':
                    result.update(status='clarification', summary=text(result['answerLanguage'], 'match_changed'))
                else:
                    raise
                return result
            if obj is None:
                return result
        elif isinstance(target, ObjectRef):
            obj = {'type': target.type, 'id': target.id}
        if obj is None:
            result.update(status='clarification', summary=text(result['answerLanguage'], 'target'))
            return result

        await self._retrieve(gpcs, model, result, session, page, obj, question, intent)
        return result

    async def _resolve_name(self, gpcs, result, session, question, intent: DataIntent, target: NameRef) -> SessionObject | None:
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
        if exact and complete and intent != 'find':
            matches = exact
        if len(matches) == 1 and complete and intent != 'find':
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
        for candidate in objects:
            await _checked_detail(gpcs, candidate)
        _offer(result, session, question, 'overview' if intent == 'find' else intent, objects)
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
                    raise Failure(404, 'object_not_found', '样本已变化。')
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

    async def _retrieve(self, gpcs, model, result, session, page, obj, question, intent: DataIntent, *, candidate=False):
        kind = obj['type']
        if intent == 'find' or (intent == 'part_experiments' and kind != 'part') or (intent == 'experiment_method' and kind not in ('experiment', 'sample')):
            result.update(status='clarification', summary=text(result['answerLanguage'], 'query_target'))
            return
        try:
            related = await self._retrieve_evidence(gpcs, model, result, obj, question, intent)
        except Failure as exc:
            if exc.code != 'object_not_found':
                raise
            session.pending = None
            if candidate or 'name' in obj:
                result.update(status='clarification', summary=text(result['answerLanguage'], 'match_changed'))
            else:
                label = {'part': '元件', 'experiment': '实验', 'sample': '样本', 'method': '方法', 'context': '背景'}[kind]
                result.update(status='empty', summary=text(result['answerLanguage'], 'object_empty', kind=kind if result['answerLanguage'] == 'en' else label, identity=obj['id']))
            return

        current: SessionObject = {'type': kind, 'id': obj['id']}
        if kind == 'sample':
            current.update(experimentId=obj['experimentId'], sampleId=obj['sampleId'])
        session.current, session.page = current, page
        session.pending, session.related = None, related

    async def _retrieve_evidence(self, gpcs, model, result, obj: SessionObject, question: str,
                                 intent: DataIntent) -> list[SessionObject]:
        kind = obj['type']
        fields = requested_fields(question, kind)
        if fields:
            await visible_fields(gpcs, result, obj, question, fields)
            return []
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
            await part_experiments(gpcs, result, data)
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
