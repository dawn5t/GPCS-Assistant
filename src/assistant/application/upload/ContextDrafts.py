"""Version Context GenBank intake and verify only IDs acknowledged by GPCS."""

import asyncio
import hashlib
import sqlite3
from pathlib import PurePosixPath
from uuid import uuid4

from assistant.application.upload.ContextInput import review_context
from assistant.contracts.Context import ContextFields, ContextReadback, ContextSource
from assistant.contracts.Upload import UploadIssue
from assistant.infrastructure.ContextClient import ContextClient, ContextTargetError
from assistant.infrastructure.ContextDraftStore import ContextDraft, ContextDraftStore, ContextReceipt


class ContextDraftMissing(LookupError):
    pass


class ContextDraftConflict(RuntimeError):
    pass


def _target_issue(error: ContextTargetError | TimeoutError) -> UploadIssue:
    if isinstance(error, ContextTargetError):
        return UploadIssue(location='GPCS', code=error.code, detail=str(error))
    return UploadIssue(location='GPCS', code='target_timeout', detail='The context target request timed out.')


def _differences(expected: ContextFields, actual: ContextReadback) -> list[UploadIssue]:
    differences = []
    for location, wanted, stored in (
            ('name', expected.name, actual.name), ('host', expected.host, actual.host),
            ('contextType', expected.contextType, actual.context_type), ('references', [], actual.references)):
        if wanted != stored:
            differences.append(UploadIssue(location=location, code='readback_mismatch',
                                            detail='The stored value differs from the confirmed value.'))
    if actual.unit is None:
        differences.append(UploadIssue(location='unit', code='missing_unit', detail='The target has no root unit.'))
    elif actual.unit.name != expected.name or actual.unit.type != expected.contextType:
        differences.append(UploadIssue(location='unit', code='readback_mismatch',
                                        detail='The root unit name or type differs from the confirmed value.'))
    return differences


def _archive_confirmation(draft: ContextDraft) -> ContextDraft:
    return draft.model_copy(update={
        'request_id': None, 'previous_request_ids': [*draft.previous_request_ids, draft.request_id],
    })


class ContextDrafts:
    def __init__(self, client: ContextClient, store: ContextDraftStore, target_label: str, deadline: float):
        self.client = client
        self.store = store
        self.target_label = target_label
        self.deadline = deadline

    def get(self, draft_id: str, version: int | None = None) -> ContextDraft:
        draft = self.store.get(draft_id)
        if draft is None:
            raise ContextDraftMissing
        if version is not None and draft.version != version:
            raise ContextDraftConflict('The context draft has changed. Reload its current version.')
        return draft

    def receipt(self, request_id: str) -> ContextReceipt | None:
        return self.store.receipt(request_id)

    async def preview(self, draft_id: str, fields: ContextFields, filename: str, content: bytes) -> ContextDraft:
        source = ContextSource(fileName=filename, size=len(content), sha256=hashlib.sha256(content).hexdigest())
        draft = ContextDraft(draft_id=draft_id, initial_fields=fields, entered_fields=fields,
                             fields=fields, source=source, issues=[])
        return await self._review(draft, content)

    async def create(self, draft_id: str, fields: ContextFields, filename: str, content: bytes) -> ContextDraft:
        prior = self.store.get(draft_id)
        if prior is None:
            reviewed = await self.preview(draft_id, fields, filename, content)
            if self.store.create(reviewed, content):
                return reviewed
            prior = self.get(draft_id)
        if (prior.source.sha256 != hashlib.sha256(content).hexdigest()
                or prior.source.fileName != filename or prior.source.size != len(content)
                or prior.initial_fields != fields):
            raise ContextDraftConflict('This draft ID identifies different source bytes or initial fields.')
        return prior

    async def _review(self, draft: ContextDraft, content: bytes) -> ContextDraft:
        fields, issues = review_context(draft.entered_fields, content)
        if len(content) != draft.source.size or hashlib.sha256(content).hexdigest() != draft.source.sha256:
            issues.append(UploadIssue(location='source', code='source_integrity',
                                      detail='The stored original does not match its accepted size and SHA-256.'))
        frozen = None
        if not issues:
            try:
                async with asyncio.timeout(self.deadline):
                    frozen = await self.client.freeze(fields, PurePosixPath(draft.source.fileName).suffix.lower())
            except (ContextTargetError, TimeoutError) as exc:
                issues.append(_target_issue(exc))
        return draft.model_copy(update={'fields': fields, 'issues': issues, 'frozen': frozen})

    def _revise(self, draft: ContextDraft, previous: ContextDraft) -> ContextDraft:
        if draft == previous:
            if self.get(previous.draft_id) == previous:
                return previous
        else:
            draft.version = previous.version + 1
            if self.store.save(draft, previous):
                return draft
        raise ContextDraftConflict('The context draft has changed. Reload its current version.')

    async def edit(self, draft_id: str, version: int, fields: ContextFields) -> ContextDraft:
        draft = self.get(draft_id, version)
        if draft.request_id:
            raise ContextDraftConflict('This context version already has a confirmation request.')
        edited = draft.model_copy(update={'entered_fields': fields})
        return self._revise(await self._review(edited, self.store.content(draft_id)), draft)

    async def confirm(self, draft_id: str, version: int) -> ContextDraft:
        draft = self.get(draft_id, version)
        if draft.request_id is None:
            if draft.frozen is None:
                return draft
            self.store.bind(draft, ContextReceipt(request_id=str(uuid4()), draft_id=draft_id, version=version,
                                                  target_label=self.target_label, entered_fields=draft.entered_fields,
                                                  fields=draft.fields, source=draft.source, frozen=draft.frozen))
            draft = self.get(draft_id, version)
        return await self._resume(draft, recheck=False)

    async def recheck(self, draft_id: str, version: int) -> ContextDraft:
        draft = self.get(draft_id, version)
        if draft.request_id is None:
            return self._revise(await self._review(draft, self.store.content(draft_id)), draft)
        return await self._resume(draft, recheck=True)

    async def _resume(self, draft: ContextDraft, *, recheck: bool) -> ContextDraft:
        receipt = self.receipt(draft.request_id)
        if receipt.status is None:
            await self._register(draft, receipt)
        elif receipt.object_id and (recheck or receipt.status == 'awaiting_readback'):
            await self._readback(receipt)
        elif recheck and receipt.status in ('blocked', 'rejected', 'reservation_conflict'):
            changed = await self._review(_archive_confirmation(draft), self.store.content(draft.draft_id))
            return self._revise(changed, draft)
        # A lost result has no identity to query. Context exposes no target
        # original bytes, so matching catalog names cannot prove provenance.
        return self.get(draft.draft_id)

    async def _register(self, draft: ContextDraft, receipt: ContextReceipt) -> None:
        try:
            async with asyncio.timeout(self.deadline):
                occupied = await self.client.name_exists(receipt.fields.name)
        except (ContextTargetError, TimeoutError) as exc:
            self.store.save_receipt(receipt.model_copy(update={'status': 'blocked', 'issues': [_target_issue(exc)]}),
                                    receipt, release=True)
            return
        if occupied:
            issue = UploadIssue(location='name', code='same_name_conflict',
                                detail='A context has this name. The target cannot prove an original file match.')
            self.store.save_receipt(receipt.model_copy(update={'status': 'blocked', 'issues': [issue]}),
                                    receipt, release=True)
            return

        content = self.store.content(draft.draft_id)
        reviewed = await self._review(draft, content)
        if reviewed.frozen != receipt.frozen:
            issue = UploadIssue(location='GPCS', code='preflight_changed',
                                detail='The target GenBank contract or source changed. Confirm the new version.')
            issues = [issue, *reviewed.issues]
            reopened = _archive_confirmation(reviewed).model_copy(update={'version': draft.version + 1, 'issues': issues})
            blocked = receipt.model_copy(update={'status': 'blocked', 'issues': issues})
            self.store.save_receipt(blocked, receipt, release=True, new_version=(reopened, draft))
            return

        attempted = receipt.model_copy(update={'status': 'uncertain', 'issues': [UploadIssue(
            location='GPCS', code='write_result_unknown',
            detail='No acknowledged context ID has been saved. The target cannot verify the original by name.',
        )]})
        if not self.store.save_receipt(attempted, receipt):
            return
        try:
            async with asyncio.timeout(self.deadline):
                identity = await self.client.register(receipt.frozen.formal, receipt.source.fileName, content)
        except (ContextTargetError, TimeoutError) as exc:
            rejected = isinstance(exc, ContextTargetError) and exc.rejected
            updated = attempted.model_copy(update={
                'status': 'rejected' if rejected else 'uncertain',
                'issues': [_target_issue(exc)] if rejected else [_target_issue(exc), *attempted.issues],
            })
            self.store.save_receipt(updated, attempted, release=rejected)
            return
        acknowledged = await self._acknowledge(attempted, identity)
        if acknowledged:
            await self._readback(acknowledged)

    async def _acknowledge(self, previous: ContextReceipt, identity: int) -> ContextReceipt | None:
        acknowledged = previous.model_copy(update={
            'status': 'awaiting_readback', 'object_id': identity,
            'issues': [UploadIssue(location='GPCS', code='readback_pending', detail='Waiting for context details.')],
        })
        for _ in range(6):
            try:
                return acknowledged if self.store.save_receipt(acknowledged, previous) else None
            except sqlite3.OperationalError as exc:
                if (getattr(exc, 'sqlite_errorcode', 0) & 0xFF) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                await asyncio.sleep(0.05)
        return None

    async def _readback(self, receipt: ContextReceipt) -> None:
        try:
            async with asyncio.timeout(self.deadline):
                actual = await self.client.detail(receipt.object_id)
        except (ContextTargetError, TimeoutError) as exc:
            updated = receipt.model_copy(update={'status': 'awaiting_readback', 'issues': [_target_issue(exc)]})
        else:
            issues = _differences(receipt.fields, actual)
            updated = receipt.model_copy(update={'status': 'mismatch' if issues else 'verified',
                                                 'readback': actual, 'issues': issues})
        self.store.save_receipt(updated, receipt, release=updated.status == 'verified')
