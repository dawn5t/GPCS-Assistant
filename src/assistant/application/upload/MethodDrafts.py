"""Confirm one Method INPUT version and reconcile its target receipt."""

import asyncio
import hashlib
import sqlite3
from time import time
from uuid import uuid4

from assistant.contracts.Method import MethodDetail, MethodFields, review_method
from assistant.contracts.Upload import UploadIssue, UploadStatus
from assistant.infrastructure.MethodClient import MethodClient, MethodRejected, MethodTargetError
from assistant.infrastructure.MethodDraftStore import MethodDraft, MethodDraftStore, MethodReceipt


class MethodDraftMissing(LookupError):
    pass


class MethodDraftConflict(RuntimeError):
    pass


def method_differences(expected: MethodFields, actual: MethodDetail) -> list[UploadIssue]:
    differences = []
    for field in ('name', 'author', 'date'):
        if getattr(expected, field) != getattr(actual, field):
            differences.append(UploadIssue(location=field, code='readback_mismatch',
                                           detail='The stored value differs from the confirmed value.'))
    if len(expected.operations) != len(actual.operations):
        differences.append(UploadIssue(location='operations', code='readback_mismatch',
                                       detail='The stored operation count differs from the confirmed count.'))
    for index, (wanted, found) in enumerate(zip(expected.operations, actual.operations)):
        for field in ('name', 'description'):
            if getattr(wanted, field) != getattr(found, field):
                differences.append(UploadIssue(location=f'operations.{index}.{field}', code='readback_mismatch',
                                               detail='The stored value differs at this position.'))
    if actual.references:
        differences.append(UploadIssue(location='references', code='readback_mismatch',
                                       detail='The confirmed Method INPUT has no references.'))
    return differences


def _target_issue(error: MethodTargetError | TimeoutError) -> UploadIssue:
    if isinstance(error, MethodTargetError):
        return UploadIssue(location='GPCS', code=error.code, detail=str(error))
    return UploadIssue(location='GPCS', code='target_timeout', detail='The method target query timed out.')


def _archive_confirmation(draft: MethodDraft) -> MethodDraft:
    if draft.request_id is None:
        return draft
    return draft.model_copy(update={
        'request_id': None, 'previous_request_ids': [*draft.previous_request_ids, draft.request_id],
    })


class MethodDrafts:
    def __init__(self, client: MethodClient, store: MethodDraftStore, target_label: str, deadline: float):
        self.client = client
        self.store = store
        self.target_label = target_label
        self.deadline = deadline

    def get(self, draft_id: str, version: int | None = None) -> MethodDraft:
        draft = self.store.get(draft_id)
        if draft is None:
            raise MethodDraftMissing
        if version is not None and draft.version != version:
            raise MethodDraftConflict('The method draft has changed. Reload its current version.')
        return draft

    def receipt(self, request_id: str) -> MethodReceipt | None:
        return self.store.receipt(request_id)

    async def preview(self, draft_id: str, source: MethodFields) -> MethodDraft:
        digest = hashlib.sha256(source.model_dump_json().encode()).hexdigest()
        draft = MethodDraft(draft_id=draft_id, created_from=digest, source=source,
                            fields=source, issues=[], frozen=None)
        return await self._review(draft)

    async def create(self, draft_id: str, source: MethodFields) -> MethodDraft:
        # Compare repeated creation against the initial fields even after edits.
        prior = self.store.get(draft_id)
        if prior is None:
            draft = await self.preview(draft_id, source)
            if self.store.create(draft):
                return draft
            prior = self.get(draft_id)
        if prior.created_from != hashlib.sha256(source.model_dump_json().encode()).hexdigest():
            raise MethodDraftConflict('This draft ID already identifies different method input.')
        return prior

    async def _review(self, draft: MethodDraft) -> MethodDraft:
        fields, issues = review_method(draft.source)
        frozen = None
        if not issues:
            try:
                async with asyncio.timeout(self.deadline):
                    frozen = await self.client.freeze(fields)
            except (MethodTargetError, TimeoutError) as exc:
                issues.append(_target_issue(exc))
        return draft.model_copy(update={'fields': fields, 'issues': issues, 'frozen': frozen})

    def _revise(self, draft: MethodDraft, previous: MethodDraft) -> MethodDraft:
        if draft == previous:
            if self.get(previous.draft_id) == previous:
                return previous
        else:
            draft.version = previous.version + 1
            if self.store.save(draft, previous):
                return draft
        raise MethodDraftConflict('The method draft has changed. Reload its current version.')

    async def edit(self, draft_id: str, version: int, source: MethodFields) -> MethodDraft:
        draft = self.get(draft_id, version)
        if draft.request_id:
            raise MethodDraftConflict('This method version already has a confirmation request.')
        reviewed = await self._review(draft.model_copy(update={'source': source}))
        return self._revise(reviewed, draft)

    async def confirm(self, draft_id: str, version: int) -> MethodDraft:
        draft = self.get(draft_id, version)
        if draft.request_id is None:
            if draft.frozen is None:
                return draft
            receipt = MethodReceipt(request_id=str(uuid4()), draft_id=draft_id, version=version,
                                    target_label=self.target_label, source=draft.source, fields=draft.fields,
                                    frozen=draft.frozen)
            self.store.bind(draft, receipt)
            draft = self.get(draft_id, version)
        return await self._resume(draft, recheck=False)

    async def recheck(self, draft_id: str, version: int) -> MethodDraft:
        draft = self.get(draft_id, version)
        if draft.request_id is None:
            return self._revise(await self._review(draft), draft)
        return await self._resume(draft, recheck=True)

    async def _resume(self, draft: MethodDraft, *, recheck: bool) -> MethodDraft:
        receipt = self.receipt(draft.request_id)
        if receipt.status is None:
            await self._register(draft, receipt)
        elif receipt.status == 'uncertain' and (receipt.attempt_until is None or receipt.attempt_until <= time()):
            await self._lookup(receipt, after_attempt=True)
        elif receipt.object_id and (recheck or receipt.status == 'awaiting_readback'):
            await self._readback(receipt)
        elif recheck and receipt.status in ('blocked', 'rejected', 'reservation_conflict'):
            reviewed = await self._review(_archive_confirmation(draft))
            return self._revise(reviewed, draft)
        return self.get(draft.draft_id)

    async def _register(self, draft: MethodDraft, receipt: MethodReceipt) -> None:
        if not await self._lookup(receipt, after_attempt=False):
            return
        reviewed = await self._review(draft)
        if reviewed.frozen != receipt.frozen:
            issue = UploadIssue(location='GPCS', code='preflight_changed',
                                detail='Target Method INPUT changed. Review and confirm the new version.')
            updated = receipt.model_copy(update={'status': 'blocked', 'issues': [issue, *reviewed.issues]})
            reopened = _archive_confirmation(reviewed).model_copy(update={
                'version': draft.version + 1,
                'issues': [issue, *reviewed.issues],
            })
            self.store.save_receipt(updated, receipt, release=True, new_version=(reopened, draft))
            return
        attempted = receipt.model_copy(update={
            'status': 'uncertain', 'attempt_until': time() + self.deadline,
            'issues': [UploadIssue(location='GPCS', code='write_result_unknown',
                                   detail='The method registration response has not been saved.')],
        })
        if not self.store.save_receipt(attempted, receipt):
            return
        try:
            async with asyncio.timeout(self.deadline):
                identity = await self.client.register(receipt.frozen.formal)
        except MethodRejected as exc:
            self._finish_attempt(attempted, 'rejected', UploadIssue(location='GPCS', code='method_rejected',
                                                                  detail=str(exc)), release=True)
            return
        except (MethodTargetError, TimeoutError) as exc:
            self._finish_attempt(attempted, 'uncertain', _target_issue(exc))
            return

        acknowledged = await self._acknowledge(attempted, identity)
        if acknowledged:
            await self._readback(acknowledged)

    def _finish_attempt(self, attempted: MethodReceipt, status: UploadStatus, issue: UploadIssue,
                        *, release: bool = False) -> None:
        updated = attempted.model_copy(update={'status': status, 'attempt_until': None, 'issues': [issue]})
        self.store.save_receipt(updated, attempted, release=release)

    async def _acknowledge(self, attempted: MethodReceipt, identity: int) -> MethodReceipt | None:
        current = attempted
        acknowledged = attempted.model_copy(update={
            'status': 'awaiting_readback', 'object_id': identity, 'origin': 'acknowledged', 'attempt_until': None,
            'issues': [UploadIssue(location='GPCS', code='readback_pending', detail='Waiting for method details.')],
        })
        for _ in range(6):
            try:
                if self.store.save_receipt(acknowledged, current):
                    return acknowledged
                # A read-only reconciliation may have raced with a late positive acknowledgement.
                current = self.receipt(attempted.request_id)
            except sqlite3.OperationalError as exc:
                if (getattr(exc, 'sqlite_errorcode', 0) & 0xFF) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                await asyncio.sleep(0.05)
        return None

    async def _lookup(self, receipt: MethodReceipt, *, after_attempt: bool) -> bool:
        detail = None
        try:
            async with asyncio.timeout(self.deadline):
                candidates = await self.client.candidates(receipt.fields.name)
        except (MethodTargetError, TimeoutError) as exc:
            issue = _target_issue(exc)
        else:
            if not candidates and not after_attempt:
                return True
            equal = [candidate for candidate in candidates if not method_differences(receipt.fields, candidate)]
            if len(equal) == 1:
                detail = equal[0]
                issue = UploadIssue(location='GPCS', code='catalog_match',
                                    detail='An equivalent method was found. Registration origin is unconfirmed.'
                                    if after_attempt else 'An equivalent method already exists.')
            elif not candidates:
                issue = UploadIssue(location='GPCS', code='no_catalog_match',
                                    detail='No same-name method is visible. The previous write result is still unknown.')
            else:
                issue = UploadIssue(location='name', code='same_name_conflict',
                                    detail='The same-name methods do not contain exactly one equivalent record.')
        status = 'existing' if detail else 'uncertain' if after_attempt else 'blocked'
        updated = receipt.model_copy(update={
            'status': status, 'readback': detail, 'object_id': detail.ID if detail else None,
            'origin': 'catalog' if detail else None, 'attempt_until': None, 'issues': [issue],
        })
        self.store.save_receipt(updated, receipt, release=not after_attempt)
        return False

    async def _readback(self, receipt: MethodReceipt) -> None:
        try:
            async with asyncio.timeout(self.deadline):
                detail = await self.client.detail(receipt.object_id)
        except (MethodTargetError, TimeoutError) as exc:
            updated = receipt.model_copy(update={'status': 'awaiting_readback', 'issues': [_target_issue(exc)]})
        else:
            issues = method_differences(receipt.fields, detail)
            status = 'mismatch' if issues else 'verified' if receipt.origin == 'acknowledged' else 'existing'
            if status == 'existing':
                issues = [UploadIssue(location='GPCS', code='catalog_match',
                                      detail='Equivalent catalog record. Registration origin is unconfirmed.')]
            updated = receipt.model_copy(update={'status': status, 'readback': detail, 'issues': issues})
        self.store.save_receipt(updated, receipt, release=updated.status == 'verified')
