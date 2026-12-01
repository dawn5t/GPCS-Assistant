"""Execute and resume a frozen group of independently receipted registrations."""

import asyncio
import logging

from assistant.application.upload.BatchMethodInput import read_batch_method
from assistant.application.upload.BatchObjects import BatchObjects, TARGET_ERRORS
from assistant.application.upload.BatchPlan import BatchPlan, BatchReference, ContextPayload, MethodPayload, PartPayload
from assistant.application.upload.BatchPlanning import BatchPlanning, parallel
from assistant.application.upload.ContextDrafts import ContextDraftConflict, ContextDraftMissing
from assistant.application.upload.ExperimentReferences import object_report_url
from assistant.application.upload.ExperimentUpload import ExperimentUpload, RequestConflict
from assistant.application.upload.MethodDrafts import MethodDraftConflict, MethodDraftMissing, method_differences
from assistant.application.upload.PartDrafts import PartDraftConflict, PartDraftMissing
from assistant.contracts.Batch import BatchItem, BatchPrepare, BatchResult
from assistant.contracts.Part import PartSource
from assistant.contracts.Upload import TargetObject, UploadIssue
from assistant.infrastructure.BatchStore import BatchConflict, BatchState, BatchStore, StoredBatchFile


LOGGER = logging.getLogger('uvicorn.error')
VERIFIED = frozenset({'existing', 'verified'})
NEEDS_READBACK = frozenset({'processing', 'uncertain', 'awaiting_readback', 'mismatch'})
FAILURES = frozenset({'rejected', 'blocked', 'reservation_conflict'})
CHILD_CONFLICTS = (PartDraftConflict, ContextDraftConflict, MethodDraftConflict, RequestConflict)
CHILD_MISSING = (PartDraftMissing, ContextDraftMissing, MethodDraftMissing)
PREVIEW_ROWS = 12


def _problem(item: BatchItem, code: str, detail: str) -> BatchItem:
    return item.model_copy(update={'status': 'blocked', 'issues': [
        UploadIssue(location=item.locations[0] if item.locations else item.name, code=code, detail=detail),
    ]})


class BatchRegistration:
    def __init__(self, store: BatchStore, planner: BatchPlanning, upload: ExperimentUpload,
                 objects: BatchObjects, parallelism: int):
        self.store = store
        self.planner = planner
        self.upload = upload
        self.objects = objects
        self.parallelism = parallelism
        self.tasks: dict[str, asyncio.Task] = {}

    def start_pending(self) -> None:
        for state in self.store.pending():
            self._schedule(state)

    async def close(self) -> None:
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def prepare(self, batch_id: str, request: BatchPrepare) -> BatchResult:
        previous = self.store.get(batch_id)
        result = self._current(previous, request.version)
        if result.status in ('running', 'complete'):
            raise BatchConflict('The current version is already confirmed.')
        if result.reportUrl and ((result.status == 'partial' and not result.canAmend)
                                or any(item.status in NEEDS_READBACK for item in result.items)):
            raise BatchConflict('Check the outstanding registration results before changing this batch.')
        files = self.store.sources(batch_id, request.fileIds)
        past = self._successful_contexts(previous)
        instruction = result.appliedNote if request.note is None else request.note
        preparation = await self.planner.prepare(batch_id, files, instruction, past)
        archived = [item for item in result.items if item.reportUrl and item.status in VERIFIED | FAILURES | {'reuse'}]
        current = {(item.kind, item.objectId, item.fileId) for item in preparation.items if item.objectId}
        # Keep the original verified outcome and report when a new plan reuses it.
        matched = {(item.kind, item.objectId, item.fileId): item for item in archived
                   if item.status in VERIFIED | {'reuse'} and item.objectId and (item.kind, item.objectId, item.fileId) in current}
        items = [item.model_copy(update={'reportUrl': old.reportUrl})
                 if (old := matched.get((item.kind, item.objectId, item.fileId))) else item for item in preparation.items]
        archived = [item for item in archived if item not in matched.values()]
        revised = result.model_copy(update={
            'version': result.version + 1, 'status': 'ready' if preparation.plan else 'needs_input',
            'canAmend': False, 'items': [*items, *archived], 'issues': preparation.issues,
            'appliedNote': instruction,
            'reviewUrl': f'/assistant/experiment-uploads/batches/{batch_id}/report' if preparation.plan else None,
            'preview': preparation.plan.preview.model_copy(update={'rows': preparation.plan.preview.rows[:PREVIEW_ROWS]})
            if preparation.plan and preparation.plan.preview else None,
        })
        plan = preparation.plan.model_dump_json() if preparation.plan else previous.plan
        return self.store.replace(previous, revised, plan).result

    async def confirm(self, batch_id: str, version: int) -> BatchResult:
        previous = self.store.get(batch_id)
        result = self._current(previous, version)
        if result.status in ('running', 'complete', 'partial'):
            if result.status == 'running':
                self._schedule(previous)
            return result
        if result.status != 'ready' or previous.plan is None:
            raise BatchConflict('Prepare a valid version before confirming the batch.')
        confirmed = result.model_copy(update={
            'status': 'running', 'canAmend': False,
            'reportUrl': f'/assistant/experiment-uploads/batches/{batch_id}/report',
        })
        state = self.store.replace(previous, confirmed, previous.plan)
        self._schedule(state)
        return state.result

    async def resume(self, batch_id: str, version: int) -> BatchResult:
        previous = self.store.get(batch_id)
        result = self._current(previous, version)
        if result.status == 'partial' and previous.plan:
            running = result.model_copy(update={'status': 'running', 'canAmend': False})
            previous = self.store.replace(previous, running, previous.plan)
        if previous.result.status == 'running':
            self._schedule(previous)
        return previous.result

    @staticmethod
    def _current(state: BatchState, version: int) -> BatchResult:
        if version != state.result.version:
            raise BatchConflict('This batch version has changed. Read the current plan.')
        return state.result

    @staticmethod
    def _successful_contexts(state: BatchState) -> dict[tuple[str, str], TargetObject]:
        if state.result.reportUrl is None or state.plan is None:
            return {}
        items = {item.itemId: item for item in state.result.items}
        plan = BatchPlan.model_validate_json(state.plan)
        matches = {}
        for ref in plan.references:
            item = items.get(ref.item.itemId)
            if (item and item.kind == 'context' and item.fileId and item.objectId and item.reportUrl
                    and item.status in VERIFIED | {'reuse'}):
                for alias in ref.aliases:
                    matches[alias, item.fileId] = TargetObject(id=item.objectId, name=item.name)
        return matches

    def _schedule(self, state: BatchState) -> None:
        batch_id = state.result.batchId
        existing = self.tasks.get(batch_id)
        if existing is None or existing.done():
            self.tasks[batch_id] = asyncio.create_task(self._execute(state))

    async def _execute(self, state: BatchState) -> None:
        batch_id, version = state.result.batchId, state.result.version
        try:
            plan = BatchPlan.model_validate_json(state.plan)
            files = {source.info.fileId: source for source in self.store.sources(batch_id, plan.files)}
            existing_experiment = self.upload.get(plan.request_id)
            if existing_experiment is not None and not self.upload.batch_can_continue(existing_experiment):
                experiment = self._experiment_receipt(plan.experiment, await self.upload.resume(plan.request_id))
                self._record(batch_id, version, experiment)
                self._finish(batch_id, version, experiment.status in VERIFIED)
                return
            write_barrier = await self._write_barrier(plan)
            initial = {item.itemId: item for item in state.result.items}

            async def execute_reference(ref: BatchReference) -> BatchItem:
                prior = initial[ref.item.itemId]
                if prior.status in VERIFIED | FAILURES:
                    return prior
                self._record(batch_id, version, prior.model_copy(update={'status': 'processing'}))
                outcome = await self._reference(ref, files.get(ref.item.fileId), prior, only_read=write_barrier is not None)
                self._record(batch_id, version, outcome)
                return outcome

            original_objects = [ref for ref in plan.references if ref.item.kind != 'context']
            backgrounds = [ref for ref in plan.references if ref.item.kind == 'context']
            completed = await parallel([lambda ref=ref: execute_reference(ref) for ref in original_objects], self.parallelism)
            completed.extend(await parallel([lambda ref=ref: execute_reference(ref) for ref in backgrounds], self.parallelism))
            by_item = {item.itemId: item for item in completed}
            outcomes = [by_item[ref.item.itemId] for ref in plan.references]
            ready = all(item.status in VERIFIED and item.objectId for item in outcomes)
            if write_barrier is not None:
                experiment = _problem(plan.experiment, 'preflight_changed', write_barrier)
                self._record(batch_id, version, experiment)
            elif ready:
                current = self.store.get(batch_id).result
                experiment = next(item for item in current.items if item.itemId == plan.experiment.itemId)
                if experiment.status not in VERIFIED:
                    self._record(batch_id, version, experiment.model_copy(update={'status': 'processing'}))
                    experiment = await self._experiment(plan, files, outcomes, version)
                    self._record(batch_id, version, experiment)
            else:
                experiment = _problem(plan.experiment, 'dependency_blocked',
                                      'The experiment is waiting for its required object readbacks.')
                self._record(batch_id, version, experiment)
            self._finish(batch_id, version, experiment.status in VERIFIED)
        except BatchConflict:
            # Another worker has already advanced the same confirmed plan.
            return
        except Exception:
            LOGGER.exception('File batch processing interrupted batch_id=%s', batch_id)
            self._finish(batch_id, version, False, interrupted=True)
        finally:
            if self.tasks.get(batch_id) is asyncio.current_task():
                self.tasks.pop(batch_id, None)

    async def _write_barrier(self, plan: BatchPlan) -> str | None:
        if not self.upload.approves_batch_profile(plan.profile):
            return 'The experiment target configuration changed. Review a new plan.'
        try:
            async with asyncio.timeout(self.upload.deadline):
                current = await self.upload.client.registration_spec(plan.profile.templateFile)
                if current != plan.registration:
                    return 'The experiment registration requirements changed. Review a new plan.'
                candidates = await self.upload.client.candidates(plan.profile.name)
        except TARGET_ERRORS as error:
            return str(error) or 'The target preflight timed out.'
        if len(candidates) > 1 or (candidates and any(ref.target is None for ref in plan.references)):
            return 'An existing experiment with this name prevents unverified dependent registrations.'
        if plan.experiment.objectId is not None and candidates != [plan.experiment.objectId]:
            return 'The previously verified experiment ID changed. Review a new plan.'
        return None

    def _record(self, batch_id: str, version: int, item: BatchItem) -> None:
        state = self.store.get(batch_id)
        result = self._current(state, version)
        if result.status != 'running':
            raise BatchConflict('This batch is no longer running.')
        revised = [item if old.itemId == item.itemId else old for old in result.items]
        self.store.replace(state, result.model_copy(update={'items': revised}), state.plan)

    def _finish(self, batch_id: str, version: int, success: bool, interrupted: bool = False) -> None:
        state = self.store.get(batch_id)
        if state.result.version != version or state.result.status != 'running':
            return
        issues = [UploadIssue(location='Batch', code='processing_interrupted',
                              detail='Check the original batch status to continue.')] if interrupted else []
        result = state.result.model_copy(update={
            'status': 'complete' if success else 'partial', 'issues': issues,
            'canAmend': not success and not interrupted and not any(item.status in NEEDS_READBACK for item in state.result.items),
        })
        try:
            self.store.replace(state, result, state.plan)
        except BatchConflict:
            return

    async def _reference(self, ref: BatchReference, source: StoredBatchFile | None, prior: BatchItem,
                         *, only_read: bool) -> BatchItem:
        try:
            if ref.target:
                if not await self._verify_reuse(ref, source):
                    return _problem(prior, 'existing_object_changed', 'The existing target object no longer matches the plan.')
                return ref.item.model_copy(update={'status': 'existing', 'reportUrl': prior.reportUrl})
            return await self._register_object(ref, source, prior, only_read=only_read)
        except TARGET_ERRORS as error:
            return _problem(prior, 'reference_check_failed', str(error) or 'The reference verification timed out.')
        except CHILD_CONFLICTS as error:
            return _problem(ref.item, 'reference_conflict', str(error))

    async def _verify_reuse(self, ref: BatchReference, source: StoredBatchFile | None) -> bool:
        target, payload = ref.target, ref.payload
        drafts = self.objects.drafts
        async with asyncio.timeout(self.upload.deadline):
            if isinstance(payload, MethodPayload) and drafts.methods and source:
                stored = await drafts.methods.client.detail(target.id)
                parsed = read_batch_method(source.info.name, source.content, name=payload.fields.name,
                                           author=payload.fields.author, date=payload.fields.date)
                return parsed.references_match(stored) and not method_differences(
                    payload.fields, stored.model_copy(update={'references': []}))
            if isinstance(payload, PartPayload) and source:
                original = PartSource(fileName=source.info.name, size=source.info.size,
                                      sha256=source.info.sha256, matchedLabel=payload.fields.name)
                return await self.objects.matches_part(target.id, payload.fields, original, source.content)
            if isinstance(payload, ContextPayload):
                return await self.objects.matches_context(target.id, payload.fields, expected_root=payload.contract is not None)
            await self.upload.client.verify_identity(ref.item.kind, target.id, target.name)
        return True

    async def _register_object(self, ref: BatchReference, source: StoredBatchFile | None, prior: BatchItem,
                               *, only_read: bool) -> BatchItem:
        drafts = self.objects.drafts
        payload = ref.payload
        original = None
        if isinstance(payload, MethodPayload) and drafts.methods:
            service = drafts.methods
        elif isinstance(payload, PartPayload) and drafts.parts and source:
            service = drafts.parts
            original = source
        elif isinstance(payload, ContextPayload) and drafts.contexts and source:
            service = drafts.contexts
            original = source
        else:
            return _problem(ref.item, 'object_unavailable', 'The target or original for this object is unavailable.')
        if only_read:
            try:
                draft = service.get(ref.draft_id)
            except CHILD_MISSING:
                return ref.item
            saved = service.receipt(draft.request_id) if draft.request_id else None
            if saved is None or saved.status is None:
                return ref.item
            if saved.status in NEEDS_READBACK:
                await service.recheck(draft.draft_id, draft.version)
                saved = service.receipt(saved.request_id)
            return self._child_receipt(ref, saved)
        if original is not None:
            draft = await service.create(ref.draft_id, payload.fields, original.info.name, original.content)
        else:
            draft = await service.create(ref.draft_id, payload.fields)
        if draft.request_id:
            receipt = service.receipt(draft.request_id)
            if receipt and receipt.status in (VERIFIED | FAILURES):
                return self._child_receipt(ref, receipt)
        if draft.version != 1 or draft.frozen != payload.contract:
            return _problem(ref.item, 'preflight_changed', 'The source or target no longer matches its confirmed plan.')
        if prior.status in NEEDS_READBACK and draft.request_id:
            draft = await service.recheck(draft.draft_id, draft.version)
        else:
            draft = await service.confirm(draft.draft_id, draft.version)
        request_id = draft.request_id or (draft.previous_request_ids[-1] if draft.previous_request_ids else None)
        receipt = service.receipt(request_id) if request_id else None
        if receipt is None:
            return _problem(ref.item, 'registration_unavailable', 'The object confirmation could not be verified.')
        return self._child_receipt(ref, receipt)

    @staticmethod
    def _child_receipt(ref: BatchReference, receipt) -> BatchItem:
        return ref.item.model_copy(update={'status': receipt.status or 'processing', 'objectId': receipt.object_id,
                                           'reportUrl': object_report_url(ref.item.kind, receipt.request_id),
                                           'issues': receipt.issues})

    async def _experiment(self, plan: BatchPlan, files: dict[str, StoredBatchFile], outcomes: list[BatchItem],
                          version: int) -> BatchItem:
        receipt = self.upload.get(plan.request_id)
        if receipt is None or self.upload.batch_can_continue(receipt):
            if not self.upload.approves_batch_profile(plan.profile):
                return _problem(plan.experiment, 'preflight_changed', 'The experiment target configuration changed.')
            stale = await self._final_reference_review(plan, files, outcomes)
            if stale:
                return plan.experiment.model_copy(update={'status': 'blocked', 'issues': stale})
            contexts, parts = {}, {}
            method = plan.profile.method
            for ref, item in zip(plan.references, outcomes, strict=True):
                target = TargetObject(id=item.objectId, name=item.name)
                if item.kind == 'method':
                    method = target
                else:
                    mapping = parts if item.kind == 'part' else contexts
                    mapping.update(dict.fromkeys(ref.aliases, target))
            profile = plan.profile.model_copy(update={'contexts': contexts, 'parts': parts, 'method': method})
            prepared, frozen = await self.upload.preflight('normalized.csv', plan.normalized_csv.encode('utf-8'), profile,
                                                            parallelism=self.parallelism)
            if frozen is None or frozen.spec != plan.registration:
                issues = prepared.issues or [UploadIssue(location='GPCS', code='preflight_changed',
                                                        detail='The experiment specification changed.')]
                return plan.experiment.model_copy(update={'status': 'blocked', 'issues': issues})
            frozen = frozen.model_copy(update={'locations': {
                identity: plan.locations.get(location, location) for identity, location in frozen.locations.items()},
                'exclusions': [excluded.model_copy(update={'location': plan.locations.get(excluded.location, excluded.location)})
                               for excluded in frozen.exclusions],
            })
            original = files[plan.table_file]
            receipt = await self.upload.submit_frozen(plan.request_id, original.info.name, original.content, profile,
                                                      frozen, version, [], [], batch_parallelism=self.parallelism)
        else:
            receipt = await self.upload.resume(plan.request_id)
        return self._experiment_receipt(plan.experiment, receipt)

    async def _final_reference_review(self, plan: BatchPlan, files: dict[str, StoredBatchFile],
                                      outcomes: list[BatchItem]) -> list[UploadIssue]:
        async def check(reference: BatchReference, item: BatchItem) -> UploadIssue | None:
            resolved = reference.model_copy(update={'target': TargetObject(id=item.objectId, name=item.name)})
            try:
                if await self._verify_reuse(resolved, files.get(item.fileId)):
                    return None
                message = 'Current target evidence conflicts with the confirmed reference.'
            except TARGET_ERRORS as error:
                message = str(error) or 'The target reference could not be verified again.'
            return UploadIssue(location=item.locations[0] if item.locations else item.name,
                               code='reference_changed', detail=f'{item.name}: {message}')

        calls = [lambda ref=ref, item=item: check(ref, item)
                 for ref, item in zip(plan.references, outcomes, strict=True) if ref.payload is not None]
        return [issue for issue in await parallel(calls, self.parallelism) if issue is not None]

    @staticmethod
    def _experiment_receipt(item: BatchItem, receipt) -> BatchItem:
        return item.model_copy(update={
            'status': receipt.status, 'objectId': receipt.experiment_id,
            'reportUrl': f'/assistant/experiment-uploads/{receipt.request_id}/report', 'issues': receipt.issues,
        })
