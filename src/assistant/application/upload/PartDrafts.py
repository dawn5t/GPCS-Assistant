"""Confirm a file-backed Part version and reconcile its durable receipt."""

import asyncio
import hashlib
import sqlite3
from pathlib import PurePosixPath
from time import time
from uuid import uuid4

from assistant.application.upload.PartInput import review_metadata, review_source
from assistant.contracts.Part import (
    NAME_RULES_VERSION, PART_FUNCTIONALITIES, PartFields, PartNameApproval, PartReadback, PartSource,
)
from assistant.contracts.Upload import UploadIssue
from assistant.infrastructure.PartClient import PartClient, PartTargetError
from assistant.infrastructure.PartDraftStore import PartDraft, PartDraftStore, PartReceipt


class PartDraftMissing(LookupError):
    pass


class PartDraftConflict(RuntimeError):
    pass


def _target_issue(error: PartTargetError | TimeoutError) -> UploadIssue:
    if isinstance(error, PartTargetError):
        return UploadIssue(location='GPCS', code=error.code, detail=str(error))
    return UploadIssue(location='GPCS', code='target_timeout', detail='The part target request timed out.')


def part_differences(expected: PartFields, actual: PartReadback) -> list[UploadIssue]:
    mismatches = []
    detail = actual.detail
    for location, wanted, stored in (
            ('name', expected.name, detail.name),
            ('functionality', PART_FUNCTIONALITIES[expected.functionality], detail.functionality),
            ('note', expected.note, detail.note), ('references', [], detail.references)):
        if wanted != stored:
            mismatches.append(UploadIssue(location=location, code='readback_mismatch',
                                           detail='The stored value differs from the confirmed value.'))
    if actual.download_equal is not True:
        mismatches.append(UploadIssue(location='source', code='original_mismatch',
                                       detail='The linked original name, size, SHA-256 or downloaded bytes differ.'))
    return mismatches


def _archive_confirmation(draft: PartDraft) -> PartDraft:
    if draft.request_id is None:
        return draft
    return draft.model_copy(update={
        'request_id': None, 'previous_request_ids': [*draft.previous_request_ids, draft.request_id],
    })


class PartDrafts:
    def __init__(self, client: PartClient, store: PartDraftStore, target_label: str, deadline: float,
                 *, name_approvals: list[PartNameApproval]):
        self.client = client
        self.store = store
        self.target_label = target_label
        self.deadline = deadline
        self.name_approvals: dict[tuple[str, str, str], str] = {}
        for approval in name_approvals:
            key = (approval.name, approval.functionality, approval.sha256)
            if key in self.name_approvals:
                raise ValueError('Duplicate part name approval for the same type and source.')
            self.name_approvals[key] = approval.reference

    def _name_approval(self, fields: PartFields, source: PartSource) -> str | None:
        return self.name_approvals.get((fields.name, fields.functionality, source.sha256))

    def get(self, draft_id: str, version: int | None = None) -> PartDraft:
        draft = self.store.get(draft_id)
        if draft is None:
            raise PartDraftMissing
        if version is not None and draft.version != version:
            raise PartDraftConflict('The part draft has changed. Reload its current version.')
        return draft

    def receipt(self, request_id: str) -> PartReceipt | None:
        return self.store.receipt(request_id)

    async def preview(self, draft_id: str, fields: PartFields, filename: str, content: bytes) -> PartDraft:
        source = PartSource(fileName=filename, size=len(content), sha256=hashlib.sha256(content).hexdigest(),
                            matchedLabel=None)
        draft = PartDraft(draft_id=draft_id, initial_fields=fields, entered_fields=fields,
                          fields=fields, source=source, issues=[])
        return await self._review(draft, content)

    async def create(self, draft_id: str, fields: PartFields, filename: str, content: bytes) -> PartDraft:
        prior = self.store.get(draft_id)
        if prior is None:
            draft = await self.preview(draft_id, fields, filename, content)
            if self.store.create(draft, content):
                return draft
            prior = self.get(draft_id)
        if (prior.source.sha256 != hashlib.sha256(content).hexdigest()
                or prior.source.fileName != filename or prior.source.size != len(content)
                or prior.initial_fields != fields):
            raise PartDraftConflict('This draft ID already identifies a different file or different initial fields.')
        return prior

    async def _review(self, draft: PartDraft, content: bytes) -> PartDraft:
        fields, issues = review_metadata(draft.entered_fields)
        matched_label, file_issue = review_source(content, fields.name)
        if file_issue is not None:
            issues.append(file_issue)
        if len(content) != draft.source.size or hashlib.sha256(content).hexdigest() != draft.source.sha256:
            issues.append(UploadIssue(location='source', code='source_integrity',
                                      detail='The stored original does not match its accepted size and SHA-256.'))
        frozen = None
        if not issues:
            approval = self._name_approval(fields, draft.source)
            if approval is None:
                issues.append(UploadIssue(location='name', code='part_name_unapproved',
                                          detail='This name, type and original file need a matching name approval for the target.'))
            else:
                try:
                    async with asyncio.timeout(self.deadline):
                        frozen = await self.client.freeze(fields, PurePosixPath(draft.source.fileName).suffix.lower())
                    frozen = frozen.model_copy(update={
                        'naming_rules': NAME_RULES_VERSION if fields.functionality != 'CDS' else None,
                        'naming_approval': approval,
                    })
                except (PartTargetError, TimeoutError) as exc:
                    issues.append(_target_issue(exc))
        source = draft.source.model_copy(update={'matchedLabel': matched_label})
        return draft.model_copy(update={'fields': fields, 'source': source, 'issues': issues, 'frozen': frozen})

    def _revise(self, draft: PartDraft, previous: PartDraft) -> PartDraft:
        if draft == previous:
            if self.get(previous.draft_id) == previous:
                return previous
        else:
            draft.version = previous.version + 1
            if self.store.save(draft, previous):
                return draft
        raise PartDraftConflict('The part draft has changed. Reload its current version.')

    async def edit(self, draft_id: str, version: int, fields: PartFields) -> PartDraft:
        draft = self.get(draft_id, version)
        if draft.request_id:
            raise PartDraftConflict('This part version already has a confirmation request.')
        revised = draft.model_copy(update={'entered_fields': fields})
        return self._revise(await self._review(revised, self.store.content(draft_id)), draft)

    async def confirm(self, draft_id: str, version: int) -> PartDraft:
        draft = self.get(draft_id, version)
        if draft.request_id is None:
            if draft.frozen is None:
                return draft
            self.store.bind(draft, PartReceipt(request_id=str(uuid4()), draft_id=draft_id, version=version,
                                               target_label=self.target_label, entered_fields=draft.entered_fields,
                                               fields=draft.fields, source=draft.source, frozen=draft.frozen))
            draft = self.get(draft_id, version)
        return await self._resume(draft, recheck=False)

    async def recheck(self, draft_id: str, version: int) -> PartDraft:
        draft = self.get(draft_id, version)
        if not draft.request_id:
            return self._revise(await self._review(draft, self.store.content(draft_id)), draft)
        return await self._resume(draft, recheck=True)

    async def _resume(self, draft: PartDraft, *, recheck: bool) -> PartDraft:
        receipt = self.receipt(draft.request_id)
        if receipt.status is None:
            await self._register(draft, receipt)
        elif receipt.status == 'uncertain' and (receipt.attempt_until is None or receipt.attempt_until <= time()):
            await self._lookup(receipt, self.store.content(draft.draft_id), after_attempt=True)
        elif receipt.object_id and (recheck or receipt.status == 'awaiting_readback'):
            await self._readback(receipt, self.store.content(draft.draft_id))
        elif recheck and receipt.status in ('blocked', 'rejected', 'reservation_conflict'):
            reviewed = await self._review(_archive_confirmation(draft), self.store.content(draft.draft_id))
            return self._revise(reviewed, draft)
        return self.get(draft.draft_id)

    async def _register(self, draft: PartDraft, receipt: PartReceipt) -> None:
        content = self.store.content(draft.draft_id)
        approval = self._name_approval(receipt.fields, receipt.source)
        if (approval is not None and approval == receipt.frozen.naming_approval
                and not await self._lookup(receipt, content, after_attempt=False)):
            return
        reviewed = await self._review(draft, content)
        if reviewed.frozen != receipt.frozen:
            issue = UploadIssue(location='GPCS', code='preflight_changed',
                                detail='The input or target GenBank contract changed. Review and confirm the new version.')
            issues = [issue, *reviewed.issues]
            blocked = receipt.model_copy(update={'status': 'blocked', 'issues': issues})
            reopened = _archive_confirmation(reviewed).model_copy(update={'version': draft.version + 1, 'issues': issues})
            self.store.save_receipt(blocked, receipt, release=True, new_version=(reopened, draft))
            return

        attempted = receipt.model_copy(update={
            'status': 'uncertain', 'attempt_until': time() + self.deadline,
            'issues': [UploadIssue(location='GPCS', code='write_result_unknown',
                                   detail='The part registration response has not been saved.')],
        })
        if not self.store.save_receipt(attempted, receipt):
            return
        try:
            async with asyncio.timeout(self.deadline):
                identity = await self.client.register(receipt.frozen.formal, receipt.source.fileName, content)
        except (PartTargetError, TimeoutError) as exc:
            rejected = isinstance(exc, PartTargetError) and exc.rejected
            updated = attempted.model_copy(update={
                'status': 'rejected' if rejected else 'uncertain', 'attempt_until': None, 'issues': [_target_issue(exc)],
            })
            self.store.save_receipt(updated, attempted, release=rejected)
            return
        acknowledged = await self._acknowledge(attempted, identity)
        if acknowledged:
            await self._readback(acknowledged, content)

    async def _acknowledge(self, attempted: PartReceipt, identity: int) -> PartReceipt | None:
        current = attempted
        acknowledged = attempted.model_copy(update={
            'status': 'awaiting_readback', 'object_id': identity, 'origin': 'acknowledged', 'attempt_until': None,
            'issues': [UploadIssue(location='GPCS', code='readback_pending', detail='Waiting for part details and original.')],
        })
        for _ in range(6):
            try:
                if self.store.save_receipt(acknowledged, current):
                    return acknowledged
                current = self.receipt(attempted.request_id)
            except sqlite3.OperationalError as exc:
                if (getattr(exc, 'sqlite_errorcode', 0) & 0xFF) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                await asyncio.sleep(0.05)
        return None

    async def _lookup(self, receipt: PartReceipt, content: bytes, *, after_attempt: bool) -> bool:
        matched = None
        try:
            async with asyncio.timeout(self.deadline):
                identities = await self.client.candidates(receipt.fields.name)
                matching = []
                for identity in identities:
                    current = await self.client.readback(identity, receipt.source, content)
                    if current.detail.name != receipt.fields.name:
                        raise PartTargetError('catalog_changed', 'A same-name part changed during lookup.')
                    if not part_differences(receipt.fields, current):
                        matching.append(current)
        except (PartTargetError, TimeoutError) as exc:
            issue = _target_issue(exc)
        else:
            if not identities and not after_attempt:
                return True
            if len(matching) == 1:
                matched = matching[0]
                issue = UploadIssue(location='GPCS', code='catalog_match',
                                    detail='Equivalent part and linked original found; registration origin is unconfirmed.'
                                    if after_attempt else 'An equivalent part and linked original already exist.')
            elif not identities:
                issue = UploadIssue(location='GPCS', code='no_catalog_match',
                                    detail='No same-name part is visible. The previous write result is still unknown.')
            else:
                issue = UploadIssue(location='name', code='same_name_conflict',
                                    detail='Same-name parts do not contain exactly one matching record and original.')
        updated = receipt.model_copy(update={
            'status': 'existing' if matched else 'uncertain' if after_attempt else 'blocked',
            'readback': matched, 'object_id': matched.detail.ID if matched else None,
            'origin': 'catalog' if matched else None, 'attempt_until': None, 'issues': [issue],
        })
        self.store.save_receipt(updated, receipt, release=not after_attempt)
        return False

    async def _readback(self, receipt: PartReceipt, content: bytes) -> None:
        try:
            async with asyncio.timeout(self.deadline):
                actual = await self.client.readback(receipt.object_id, receipt.source, content)
        except (PartTargetError, TimeoutError) as exc:
            updated = receipt.model_copy(update={'status': 'awaiting_readback', 'issues': [_target_issue(exc)]})
        else:
            issues = part_differences(receipt.fields, actual)
            status = 'mismatch' if issues else 'verified' if receipt.origin == 'acknowledged' else 'existing'
            if status == 'existing':
                issues = [UploadIssue(location='GPCS', code='catalog_match',
                                      detail='Equivalent part and linked original; registration origin is unconfirmed.')]
            updated = receipt.model_copy(update={'status': status, 'readback': actual, 'issues': issues})
        self.store.save_receipt(updated, receipt, release=updated.status == 'verified')
