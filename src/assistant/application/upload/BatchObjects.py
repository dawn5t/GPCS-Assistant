"""Resolve declared file references against a single authorized target."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import PurePosixPath
from uuid import uuid4

from assistant.application.upload.BatchPlan import BatchReference, ContextPayload, MethodPayload, PartPayload
from assistant.application.upload.ContextDrafts import ContextDrafts
from assistant.application.upload.MethodDrafts import MethodDrafts, method_differences
from assistant.application.upload.PartDrafts import PartDrafts
from assistant.contracts.Batch import BatchItem
from assistant.contracts.Context import ContextFields
from assistant.contracts.DraftReferences import ReferenceKind
from assistant.contracts.Method import MethodDetail, MethodFields, review_method
from assistant.contracts.Part import PART_FUNCTIONALITIES, PartFields, PartSource
from assistant.contracts.Upload import TargetObject, UploadIssue
from assistant.infrastructure.ContextClient import ContextTargetError
from assistant.infrastructure.ExperimentClient import ExperimentClient, UploadUpstreamError
from assistant.infrastructure.MethodClient import MethodTargetError
from assistant.infrastructure.PartClient import PartTargetError


TARGET_ERRORS = (UploadUpstreamError, ContextTargetError, PartTargetError, MethodTargetError, TimeoutError)


@dataclass(frozen=True)
class ObjectDrafts:
    methods: MethodDrafts | None
    parts: PartDrafts | None
    contexts: ContextDrafts | None


@dataclass(frozen=True)
class BatchAlias:
    kind: ReferenceKind
    name: str
    locations: list[str]

    def issue(self, code: str, detail: str) -> UploadIssue:
        location = self.locations[0] if self.locations else self.name
        return UploadIssue(location=location, code=code, detail=f'{self.name}: {detail}')


def target_number(alias: str) -> int | None:
    if alias.isascii() and alias.isdecimal() and len(alias) <= 10 and alias[0] != '0':
        return int(alias)
    return None


def reference_item(alias: BatchAlias, name: str, *, file_id: str | None = None,
                   target: TargetObject | None = None, draft_id: str | None = None,
                   payload: MethodPayload | PartPayload | ContextPayload | None = None) -> BatchReference:
    if isinstance(payload, MethodPayload):
        evidence = ['Method title, author, date and ordered steps from the document']
    elif isinstance(payload, PartPayload):
        evidence = ['Approved part name and type, bound to the original SHA-256']
        if target:
            evidence.append('Compared the target archive and downloaded original to the submitted file')
    elif isinstance(payload, ContextPayload):
        evidence = ['Background name, host and type']
        if target and file_id:
            evidence.append('Target readback covers metadata. Its original file is not exposed.')
    else:
        evidence = ['Target record ID and name']
    item = BatchItem(itemId=str(uuid4()), kind=alias.kind, name=name, status='reuse' if target else 'planned',
                     locations=alias.locations, objectId=target.id if target else None, fileId=file_id, evidence=evidence)
    return BatchReference(item=item, aliases=[alias.name], target=target, draft_id=draft_id, payload=payload)


class BatchObjects:
    def __init__(self, client: ExperimentClient, drafts: ObjectDrafts, deadline: float):
        self.client = client
        self.drafts = drafts
        self.deadline = deadline

    async def existing(self, alias: BatchAlias, *, target: TargetObject | None = None,
                       identity: int | None = None) -> BatchReference:
        async with asyncio.timeout(self.deadline):
            if target is not None:
                await self.client.verify_identity(alias.kind, target.id, target.name)
            elif identity is not None:
                target = await self.client.target_object(alias.kind, identity)
            else:
                raise ValueError('Expected a declared object identity.')
        return reference_item(alias, target.name, target=target)

    async def method(self, alias: BatchAlias, fields: MethodFields, file_id: str,
                     identity: int | None = None, *, reference_check: Callable[[MethodDetail], bool] | None = None
                     ) -> tuple[BatchReference | None, list[UploadIssue]]:
        fields, issues = review_method(fields)
        if issues:
            return None, issues
        methods = self.drafts.methods
        if methods is None:
            return None, [alias.issue('method_unavailable', 'Method intake is disabled for this target.')]
        async with asyncio.timeout(self.deadline):
            matches = ([await methods.client.detail(identity)] if identity else
                       await methods.client.candidates(fields.name))
        same = [item for item in matches if not method_differences(
            fields, item.model_copy(update={'references': []}) if reference_check else item,
        ) and (reference_check is None or reference_check(item))]
        if len(same) == 1:
            target = TargetObject(id=same[0].ID, name=same[0].name)
            return reference_item(alias, fields.name, file_id=file_id, target=target,
                                  payload=MethodPayload(fields=fields)), []
        if matches or reference_check:
            return None, [alias.issue('method_conflict', 'The target has no unique matching method and steps.')]
        identifier = str(uuid4())
        draft = await methods.preview(identifier, fields)
        if draft.frozen is None:
            return None, draft.issues
        return reference_item(alias, fields.name, file_id=file_id, draft_id=identifier,
                              payload=MethodPayload(fields=draft.fields, contract=draft.frozen)), []

    async def part(self, alias: BatchAlias, fields: PartFields, file_id: str, filename: str, content: bytes,
                   candidates: list[int]) -> tuple[BatchReference | None, list[UploadIssue]]:
        parts = self.drafts.parts
        if parts is None:
            return None, [alias.issue('part_unavailable', 'Part intake is disabled for this target.')]
        identifier = str(uuid4())
        draft = await parts.preview(identifier, fields, filename, content)
        if draft.frozen is None:
            return None, draft.issues
        async with asyncio.timeout(self.deadline):
            same = []
            for candidate in candidates:
                if await self.matches_part(candidate, fields, draft.source, content):
                    same.append(candidate)
        if len(same) == 1:
            target = TargetObject(id=same[0], name=fields.name)
            return reference_item(alias, fields.name, file_id=file_id, target=target,
                                  payload=PartPayload(fields=draft.fields, contract=draft.frozen)), []
        if candidates:
            return None, [alias.issue('part_conflict', 'The target has no unique match for the approved name and file.')]
        return reference_item(alias, fields.name, file_id=file_id, draft_id=identifier,
                              payload=PartPayload(fields=draft.fields, contract=draft.frozen)), []

    async def matches_part(self, identity: int, fields: PartFields, source: PartSource, content: bytes) -> bool:
        if self.drafts.parts is None:
            return False
        details = await self.drafts.parts.client.readback(identity, source, content)
        return (details.detail.name == fields.name and details.detail.functionality == PART_FUNCTIONALITIES[fields.functionality]
                and details.download_equal is True)

    async def context(self, alias: BatchAlias, fields: ContextFields, file_id: str | None,
                      filename: str | None, content: bytes | None,
                      candidates: list[int]) -> tuple[BatchReference | None, list[UploadIssue]]:
        contexts = self.drafts.contexts
        if contexts is None:
            return None, [alias.issue('context_unavailable', 'Context intake is disabled for this target.')]
        if candidates and content is not None:
            return None, [alias.issue('context_original_unknown',
                                      'A same-name background is already registered. Confirm its target ID to reuse it.')]
        if candidates:
            async with asyncio.timeout(self.deadline):
                same = [identity for identity in candidates if await self.matches_context(identity, fields)]
            if len(same) == 1:
                target = TargetObject(id=same[0], name=fields.name)
                return reference_item(alias, fields.name, target=target,
                                      payload=ContextPayload(fields=fields)), []
            return None, [alias.issue('context_conflict', 'The target has no unique match for the background metadata.')]
        if content is None or filename is None:
            return None, [alias.issue('context_file_missing', 'Choose the background diagram or provide a target ID.')]
        identifier = str(uuid4())
        draft = await contexts.preview(identifier, fields, filename, content)
        if draft.frozen is None:
            return None, draft.issues
        return reference_item(alias, fields.name, file_id=file_id, draft_id=identifier,
                              payload=ContextPayload(fields=draft.fields, contract=draft.frozen)), []

    async def matches_context(self, identity: int, fields: ContextFields, *, expected_root: bool = False) -> bool:
        if self.drafts.contexts is None:
            return False
        actual = await self.drafts.contexts.client.detail(identity)
        matches = (actual.name, actual.host, actual.context_type) == (fields.name, fields.host, fields.contextType)
        return matches and (not expected_root or (actual.unit is not None
                            and (actual.unit.name, actual.unit.type) == (fields.name, fields.contextType)))

    async def existing_context(self, alias: BatchAlias, target: TargetObject, *, name: str | None,
                               host: str | None, context_type: str | None, file_id: str | None
                               ) -> tuple[BatchReference | None, list[UploadIssue]]:
        if self.drafts.contexts is None:
            return None, [alias.issue('context_unavailable', 'The target cannot verify the supplied background metadata.')]
        async with asyncio.timeout(self.deadline):
            actual = await self.drafts.contexts.client.detail(target.id)
        if (actual.name != target.name or (name is not None and name != actual.name)
                or (host is not None and host != actual.host)
                or (context_type is not None and context_type != actual.context_type)):
            return None, [alias.issue('context_metadata_conflict', 'The supplied background metadata and target ID disagree.')]
        fields = ContextFields(name=actual.name, host=actual.host, contextType=actual.context_type)
        result = reference_item(alias, actual.name, target=target, file_id=file_id, payload=ContextPayload(fields=fields))
        if file_id:
            result.item.issues.append(alias.issue('context_existing_original_unavailable',
                                                  'The published background metadata was verified. Its original file is not exposed.'))
        return result, []


def diagram_name(filename: str) -> str:
    return PurePosixPath(filename).stem
