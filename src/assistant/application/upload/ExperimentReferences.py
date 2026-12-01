"""Verify target-specific object receipts and overlay them on one experiment draft."""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID

from assistant.application.upload.ContextDrafts import ContextDraftMissing
from assistant.application.upload.MethodDrafts import MethodDraftMissing
from assistant.application.upload.PartDrafts import PartDraftMissing
from assistant.contracts.Draft import DraftFields
from assistant.contracts.DraftReferences import DraftLinkRequest, LinkedReference, ReferenceIdentity, ReferenceKind
from assistant.contracts.Upload import TargetObject, UploadIssue, UploadProfile, UploadStatus
from assistant.infrastructure.ExperimentClient import ExperimentClient, UploadUpstreamError


class ReferenceNotFound(LookupError):
    pass


class ReferenceUnverified(ValueError):
    pass


class ReferenceTargetUnavailable(RuntimeError):
    pass


class ObjectDraft(Protocol):
    @property
    def draft_id(self) -> str: ...

    @property
    def request_id(self) -> str | None: ...


class ObjectFields(Protocol):
    @property
    def name(self) -> str: ...


class ObjectReceipt(Protocol):
    @property
    def draft_id(self) -> str: ...

    @property
    def object_id(self) -> int | None: ...

    @property
    def status(self) -> UploadStatus | None: ...

    @property
    def fields(self) -> ObjectFields: ...


class ObjectDrafts(Protocol):
    def get(self, draft_id: str) -> ObjectDraft: ...
    def receipt(self, request_id: str) -> ObjectReceipt | None: ...


@dataclass(frozen=True)
class ReferenceReview:
    stale: set[ReferenceIdentity]
    checked: set[ReferenceIdentity]
    issues: list[UploadIssue]
    unavailable: bool


class ExperimentReferences:
    def __init__(self, client: ExperimentClient, sources: Mapping[ReferenceKind, ObjectDrafts],
                 deadline: float, max_objects: int):
        self.client = client
        self.sources = sources
        self.deadline = deadline
        self.max_objects = max_objects

    async def link(self, selection: DraftLinkRequest) -> LinkedReference:
        source = self.sources.get(selection.kind)
        if source is None:
            raise ReferenceNotFound('Object draft not found.')
        try:
            draft = source.get(str(selection.objectDraftId))
        except (ContextDraftMissing, MethodDraftMissing, PartDraftMissing) as exc:
            raise ReferenceNotFound('Object draft not found.') from exc
        receipt = source.receipt(draft.request_id) if draft.request_id else None
        if (receipt is None or receipt.draft_id != draft.draft_id
                or receipt.status != 'verified' or receipt.object_id is None):
            raise ReferenceUnverified('The selected object needs a verified registration receipt.')
        target = TargetObject(id=receipt.object_id, name=receipt.fields.name)
        try:
            async with asyncio.timeout(self.deadline):
                await self.client.verify_identity(selection.kind, target.id, target.name)
        except UploadUpstreamError as exc:
            if exc.reference_is_stale:
                raise ReferenceUnverified('The target no longer confirms the selected object identity.') from exc
            raise ReferenceTargetUnavailable('The target could not verify the selected object.') from exc
        except TimeoutError as exc:
            raise ReferenceTargetUnavailable('The target could not verify the selected object.') from exc
        return LinkedReference(kind=selection.kind, alias=selection.alias, objectId=target.id, objectName=target.name,
                               requestId=draft.request_id, reportUrl=object_report_url(selection.kind, draft.request_id))

    async def review(self, links: list[LinkedReference], *, incoming: LinkedReference | None,
                     known_stale: list[LinkedReference]) -> ReferenceReview:
        outcomes: dict[ReferenceIdentity, Literal['verified', 'stale', 'unavailable']] = {
            link.identity: 'stale' for link in known_stale
        }
        targets: dict[str, set[ReferenceIdentity]] = {}
        for link in links:
            targets.setdefault(link.kind, set()).add(link.identity)
        if incoming is not None and len(targets[incoming.kind]) > self.max_objects:
            raise ReferenceUnverified(f'The draft already has the maximum of {self.max_objects} {incoming.kind} links.')
        bounded = dict.fromkeys(link.identity for link in links
                                if len(targets[link.kind]) <= self.max_objects)
        try:
            async with asyncio.timeout(self.deadline):
                for identity in bounded:
                    if identity in outcomes:
                        continue
                    try:
                        await self.client.verify_identity(*identity)
                    except UploadUpstreamError as exc:
                        outcomes[identity] = 'stale' if exc.reference_is_stale else 'unavailable'
                    else:
                        outcomes[identity] = 'verified'
        except TimeoutError:
            pass

        if incoming is not None:
            outcome = outcomes.get(incoming.identity)
            if outcome == 'stale':
                raise ReferenceUnverified('The target no longer confirms the selected object identity.')
            if outcome != 'verified':
                raise ReferenceTargetUnavailable('The target could not verify the selected object.')
        stale = set()
        issues = []
        unavailable = False
        for link in links:
            outcome = outcomes.get(link.identity)
            if outcome == 'verified':
                continue
            location = 'methodId' if link.kind == 'method' else f'{link.kind}:{link.alias}'
            if outcome == 'stale':
                stale.add(link.identity)
                code, detail = 'linked_reference_stale', 'The target no longer confirms this identity. The link was removed.'
            else:
                unavailable = True
                code, detail = 'linked_reference_unavailable', 'Could not verify this link. Recheck when the target is available.'
            issues.append(UploadIssue(location=location, code=code, detail=f'{link.objectName} ({link.objectId}): {detail}'))
        return ReferenceReview(stale, {link.identity for link in links}, issues, unavailable)


def object_report_url(kind: ReferenceKind, request_id: str) -> str:
    return f'/assistant/experiment-uploads/{kind}s/receipts/{UUID(request_id)}/report'


def reference_profile(base: UploadProfile, fields: DraftFields, links: list[LinkedReference]) -> UploadProfile:
    # Ownership stays with the draft. Approval comparisons still use base.
    parts = dict(base.parts)
    contexts = dict(base.contexts)
    for link in links:
        if link.alias is None:
            continue
        mapping = parts if link.kind == 'part' else contexts
        mapping[link.alias] = TargetObject(id=link.objectId, name=link.objectName)
    return base.model_copy(update={
        'author': fields.author, 'date': fields.date,
        'method': TargetObject(id=fields.methodId, name=fields.methodName),
        'parts': parts, 'contexts': contexts,
    })
