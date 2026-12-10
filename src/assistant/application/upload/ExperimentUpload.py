"""Preflight, reserve, submit once, and verify experiment data."""

import asyncio
import hashlib
import json
from collections.abc import Set
from dataclasses import dataclass, replace
from time import time

from assistant.application.upload.ExperimentInput import PreparedExperiment, prepare_experiment
from assistant.contracts.Draft import DraftChange
from assistant.contracts.DraftReferences import LinkedReference, MissingReference, ReferenceIdentity
from assistant.contracts.Upload import ExperimentData, FrozenExperiment, UploadIssue, UploadProfile, UploadStatus
from assistant.infrastructure.ExperimentClient import ExperimentClient, UploadUpstreamError
from assistant.infrastructure.UploadReceipt import Receipt, UploadReceipts


PROFILE_CHANGED_MESSAGE = 'The approved upload profile changed. Start a new draft from the same source file.'


class RequestConflict(ValueError):
    pass


@dataclass(frozen=True)
class _Submission:
    receipt: Receipt
    frozen: FrozenExperiment
    formal: bytes
    metadata_json: str

    @classmethod
    def prepare(cls, receipt: Receipt, frozen: FrozenExperiment):
        formal = frozen.formal_csv.encode('utf-8')
        metadata_json = json.dumps([value.model_dump() for value in frozen.metadata], ensure_ascii=False,
                                  sort_keys=True, separators=(',', ':'))
        completed = receipt.model_copy(update={
            'expected': frozen.expected, 'locations': frozen.locations, 'objects': frozen.objects,
            'exclusions': frozen.exclusions,
            'sample_statistics_advisories': frozen.sample_statistics_advisories,
            'payload_sha256': hashlib.sha256(metadata_json.encode() + b'\0' + formal).hexdigest(),
        })
        return cls(completed, frozen, formal, metadata_json)


class ExperimentUpload:
    def __init__(self, client: ExperimentClient, receipts: UploadReceipts, profile: UploadProfile,
                 scope: str, operator: str, *, max_rows: int, max_unpacked_bytes: int, max_objects: int, deadline: float):
        self.client = client
        self.receipts = receipts
        self.profile = profile
        self.scope = scope
        self.operator = operator
        self.max_rows = max_rows
        self.max_unpacked_bytes = max_unpacked_bytes
        self.max_objects = max_objects
        self.deadline = deadline

    async def submit(self, request_id: str, filename: str, source: bytes) -> Receipt:
        receipt = self._new_receipt(request_id, filename, source, self.profile)
        if self._start(receipt, source) is not None:
            return await self.resume(request_id)
        prepared, frozen = await self.preflight(filename, source, self.profile)
        if frozen is None:
            updated = receipt.model_copy(update={
                'status': 'blocked', 'issues': prepared.issues, 'expected': prepared.expected,
                'locations': prepared.locations, 'exclusions': prepared.exclusions, 'objects': prepared.objects,
                'sample_statistics_advisories': prepared.sample_statistics_advisories,
            })
            return self.receipts.save(updated, previous=receipt)
        return await self._register(receipt, _Submission.prepare(receipt, frozen))

    async def preflight(self, filename: str, source: bytes, profile: UploadProfile, *,
                        identify_missing_references: bool = False,
                        checked_references: Set[ReferenceIdentity] = frozenset(), parallelism: int = 1,
                        ) -> tuple[PreparedExperiment, FrozenExperiment | None]:
        prepared = await asyncio.to_thread(prepare_experiment, filename, source, profile,
                                           self.max_rows, self.max_unpacked_bytes)
        check_method = identify_missing_references and (not prepared.issues or bool(prepared.missing_references))
        if prepared.issues and not check_method:
            return prepared, None
        phase = 'methodId' if check_method else 'GPCS'
        try:
            async with asyncio.timeout(self.deadline):
                if check_method:
                    await self.client.verify_objects({'method': prepared.objects['method']}, self.max_objects,
                                                     checked=checked_references)
                if prepared.issues:
                    return prepared, None
                phase = 'GPCS'
                targets = {kind: entries for kind, entries in prepared.objects.items()
                           if kind != 'method' or not check_method}
                await self.client.verify_objects(targets, self.max_objects, checked=checked_references,
                                                 parallelism=parallelism)
                spec = await self.client.registration_spec(profile.templateFile)
                metadata = self.client.metadata(profile, spec)
        except UploadUpstreamError as exc:
            if identify_missing_references and exc.location == 'methodId' and exc.status_code == 404:
                missing = MissingReference(kind='method', alias=None, locations=['methodId'])
                issue = UploadIssue(location='methodId', code='unknown_method', detail=str(exc))
                return replace(prepared, issues=[*prepared.issues, issue],
                               missing_references=[missing, *prepared.missing_references]), None
            issue = UploadIssue(location=exc.location, code='blocked', detail=str(exc))
            return replace(prepared, issues=[*prepared.issues, issue]), None
        except TimeoutError:
            issue = UploadIssue(location=phase, code='blocked', detail='GPCS preflight timed out.')
            return replace(prepared, issues=[*prepared.issues, issue]), None
        return prepared, FrozenExperiment(
            formal_csv=prepared.csv.decode('utf-8'), metadata=metadata, spec=spec, expected=prepared.expected,
            exclusions=prepared.exclusions, locations=prepared.locations, objects=prepared.objects,
            sample_statistics_advisories=prepared.sample_statistics_advisories,
        )

    def _new_receipt(self, request_id: str, filename: str, source: bytes, profile: UploadProfile, *,
                     version: int | None = None, changes: list[DraftChange] | None = None) -> Receipt:
        return Receipt(request_id=request_id, scope=self.scope, operator=self.operator,
                       target_label=profile.targetLabel, filename=filename, experiment_key=profile.key,
                       draft_version=version, changes=changes or [], source_sha256=hashlib.sha256(source).hexdigest(),
                       expires_at=time() + 3 * self.deadline)

    def _start(self, receipt: Receipt, source: bytes, *, formal: bytes | None = None,
               metadata: str | None = None) -> Receipt | None:
        prior_request = self.receipts.create(receipt, source, formal=formal, metadata=metadata)
        if prior_request:
            if prior_request.operator != self.operator or prior_request.draft_version != receipt.draft_version:
                raise RequestConflict('This request ID is unavailable.')
            if receipt.source_sha256 != prior_request.source_sha256 or receipt.filename != prior_request.filename:
                raise RequestConflict('This request ID already identifies a different file.')
        return prior_request

    async def submit_frozen(self, request_id: str, filename: str, source: bytes, profile: UploadProfile,
                            frozen: FrozenExperiment, version: int, changes: list[DraftChange],
                            linked_references: list[LinkedReference], *, batch_parallelism: int | None = None) -> Receipt:
        base = self._new_receipt(request_id, filename, source, profile, version=version, changes=changes).model_copy(
            update={'linked_references': linked_references},
        )
        submission = _Submission.prepare(base, frozen)
        receipt = submission.receipt
        previous = self._start(receipt, source, formal=submission.formal, metadata=submission.metadata_json)
        if previous is not None:
            if batch_parallelism is None or not self.batch_can_continue(previous):
                return await self.resume(request_id)
            if previous.payload_sha256 != receipt.payload_sha256:
                raise RequestConflict('The resumed batch no longer matches its frozen experiment input.')
            receipt = previous
        approved = (self.approves_profile(profile) if batch_parallelism is None
                    else self.approves_batch_profile(profile))
        if not approved:
            return self._finish(receipt, 'blocked', PROFILE_CHANGED_MESSAGE, changed=True)
        try:
            async with asyncio.timeout(self.deadline):
                await self._check_frozen(frozen, parallelism=batch_parallelism or 1)
        except (UploadUpstreamError, TimeoutError) as exc:
            return self._block_frozen(receipt, exc)
        return await self._register(receipt, submission, parallelism=batch_parallelism or 1)

    def approves_profile(self, profile: UploadProfile) -> bool:
        editable_fields = {'targetLabel', 'author', 'date', 'method'}
        return (profile.columns == self.profile.columns
                and profile.model_dump(exclude=editable_fields) == self.profile.model_dump(exclude=editable_fields))

    def experiment_key(self, name: str) -> str:
        if name == self.profile.name:
            return self.profile.key
        return 'batch-' + hashlib.sha256(f'{self.scope}\0{name}'.encode()).hexdigest()

    @staticmethod
    def batch_can_continue(receipt: Receipt) -> bool:
        return (receipt.status == 'processing' and receipt.prior_request_id is None
                and receipt.expires_at is not None and receipt.expires_at <= time())

    def approves_batch_profile(self, profile: UploadProfile) -> bool:
        editable = {'key', 'name', 'author', 'date', 'method', 'parts', 'contexts'}
        return (profile.key == self.experiment_key(profile.name)
                and profile.columns == self.profile.columns
                and profile.model_dump(exclude=editable) == self.profile.model_dump(exclude=editable))

    async def _check_frozen(self, frozen: FrozenExperiment, *, parallelism: int = 1) -> None:
        current = await self.client.registration_spec(frozen.spec.template_file)
        if current != frozen.spec:
            raise UploadUpstreamError('The target CSV registration requirements have changed.')
        await self.client.verify_objects(frozen.objects, self.max_objects, parallelism=parallelism)

    async def _register(self, previous: Receipt, submission: _Submission, *, parallelism: int = 1) -> Receipt:
        frozen = submission.frozen
        # Drafts can spend one deadline on the catalog and a second on the final contract check.
        prewrite_budget = self.deadline if previous.draft_version is None else 2 * self.deadline
        completed = submission.receipt.model_copy(update={'expires_at': time() + prewrite_budget + 5})
        receipt = self.receipts.reserve(completed, previous, completed.experiment_key,
                                        submission.formal, submission.metadata_json)
        if receipt.status != 'processing':
            return receipt
        if receipt.prior_request_id:
            return await self.resume(receipt.request_id)

        try:
            async with asyncio.timeout(self.deadline):
                candidates = await self.client.candidates(frozen.expected.name)
        except (UploadUpstreamError, TimeoutError) as exc:
            return self._finish(receipt, 'blocked', str(exc) or 'The GPCS catalog timed out.', release=True)
        if candidates:
            if len(candidates) != 1:
                return self._finish(receipt, 'reservation_conflict', 'Several experiments have the approved name.')
            return await self._verify(receipt, candidates[0], existing=True, before_write=True)

        if receipt.draft_version is not None:
            try:
                async with asyncio.timeout(self.deadline):
                    await self._check_frozen(frozen, parallelism=parallelism)
            except (UploadUpstreamError, TimeoutError) as exc:
                return self._block_frozen(receipt, exc, release=True)
        if time() >= receipt.expires_at:
            return self._finish(receipt, 'blocked', 'The preflight deadline expired.', release=True)
        submitting = receipt.model_copy(update={'status': 'uncertain', 'expires_at': time() + self.deadline + 5})
        if (current := self.receipts.save(submitting, previous=receipt)) != submitting:
            return current
        receipt = submitting
        try:
            async with asyncio.timeout(self.deadline):
                identity = await self.client.register(submission.formal, frozen.metadata)
        except UploadUpstreamError as exc:
            return self._finish(receipt, 'rejected' if exc.rejected else 'uncertain',
                                str(exc), release=exc.rejected)
        except TimeoutError:
            return self._finish(receipt, 'uncertain', 'Registration timed out. Use the status check.')
        acknowledged = receipt.model_copy(update={'experiment_id': identity, 'status': 'awaiting_readback', 'expires_at': None})
        # A positive ID from this request supersedes any inferred origin.
        receipt = await asyncio.to_thread(self.receipts.acknowledge, acknowledged)
        return await self._verify(receipt, identity)

    def get(self, request_id: str) -> Receipt | None:
        receipt = self.receipts.get(self.scope, request_id)
        return receipt if receipt and receipt.operator == self.operator else None

    async def resume(self, request_id: str) -> Receipt | None:
        receipt = self.get(request_id)
        if receipt is None:
            return receipt
        if receipt.status == 'processing' and not receipt.prior_request_id:
            if receipt.expires_at is not None and receipt.expires_at <= time():
                return self._finish(receipt, 'blocked', 'Interrupted before registration. Start a fresh request.', release=True)
            return receipt
        if receipt.status not in ('processing', 'uncertain', 'awaiting_readback', 'mismatch'):
            return receipt
        if receipt.status == 'uncertain' and receipt.expires_at is not None and time() < receipt.expires_at:
            return receipt
        if receipt.prior_request_id:
            prior = self.receipts.get(self.scope, receipt.prior_request_id)
            if prior is not None and prior.status in ('rejected', 'blocked'):
                return self._finish(receipt, prior.status, 'The prior request did not reach registration.')
            if prior is not None and prior.status == 'reservation_conflict':
                return self._finish(receipt, 'reservation_conflict', 'The prior request encountered an experiment conflict.')
            if prior is not None and prior.experiment_id:
                return await self._verify(receipt, prior.experiment_id, existing=True)
            if prior is not None and prior.expires_at is not None and prior.expires_at > time():
                return receipt
        if receipt.experiment_id:
            return await self._verify(receipt, receipt.experiment_id, existing=bool(receipt.prior_request_id))
        try:
            async with asyncio.timeout(self.deadline):
                candidates = await self.client.candidates(receipt.expected.name)
        except (UploadUpstreamError, TimeoutError):
            return receipt
        if len(candidates) != 1:
            if receipt.status == 'processing':
                return self._finish(receipt, 'uncertain', 'The prior registration could not be confirmed.')
            return receipt
        return await self._verify(receipt, candidates[0], existing=True, before_write=True,
                                  unknown_origin=True)

    def _block_frozen(self, receipt: Receipt, error: UploadUpstreamError | TimeoutError, *,
                      release: bool = False) -> Receipt:
        stale = None
        location = 'GPCS'
        if isinstance(error, UploadUpstreamError):
            location = error.location
            if error.reference_is_stale and any(link.identity == error.reference for link in receipt.linked_references):
                stale = error.reference
        return self._finish(receipt, 'blocked', str(error) or 'GPCS preflight timed out.', release=release,
                            changed=True, location=location, stale_reference=stale)

    def _finish(self, receipt: Receipt, status: UploadStatus, message: str, *,
                release: bool = False, changed: bool = False, location: str = 'GPCS',
                stale_reference: ReferenceIdentity | None = None) -> Receipt:
        updated = receipt.model_copy(update={
            'status': status, 'expires_at': None,
            'stale_reference': stale_reference,
            'issues': [UploadIssue(location=location, code='preflight_changed' if changed else status, detail=message)],
        })
        return self.receipts.save(updated, previous=receipt, release=release)

    async def _verify(self, receipt: Receipt, identity: int, *, existing: bool = False,
                      before_write: bool = False, unknown_origin: bool = False) -> Receipt:
        try:
            async with asyncio.timeout(self.deadline):
                actual = await self.client.detail(identity)
        except (UploadUpstreamError, TimeoutError) as exc:
            if before_write and not unknown_origin:
                return self._finish(receipt, 'blocked', str(exc) or 'Existing experiment verification timed out.',
                                    release=True)
            status = 'uncertain' if before_write else 'awaiting_readback'
            return self._finish(receipt, status, str(exc) or 'Readback timed out.')
        issues = compare_experiment(receipt.expected, actual, receipt.locations)
        if issues:
            status = 'uncertain' if unknown_origin else 'reservation_conflict' if before_write else 'mismatch'
        else:
            status = 'existing' if existing else 'verified'
            if unknown_origin:
                issues = [UploadIssue(location='GPCS', code='unconfirmed_origin',
                                      detail='An existing experiment matched. The interrupted write is unconfirmed.')]
        state = receipt.model_copy(update={
            'status': status,
            'expires_at': None,
            'experiment_id': None if before_write and status != 'existing' else identity,
            'issues': issues,
        })
        return self.receipts.save(state, previous=receipt)


def compare_experiment(expected: ExperimentData, actual: ExperimentData,
                       locations: dict[str, str]) -> list[UploadIssue]:
    issues = []
    for field in ('name', 'date', 'author', 'methodID', 'references', 'globalEnvironment'):
        first, second = getattr(expected, field), getattr(actual, field)
        if field == 'globalEnvironment':
            first = sorted(first, key=lambda value: value.name)
            second = sorted(second, key=lambda value: value.name)
        if first != second:
            issues.append(UploadIssue(location='Experiment metadata', code='field_mismatch',
                                      detail=f'{field}: expected {first!s}, read back {second!s}'))
    matched = set()
    expected_records = {row.ID: row for row in expected.records}
    for row in actual.records:
        location = locations.get(row.ID, 'GPCS record list')
        other = expected_records.get(row.ID)
        if row.ID in matched or other is None:
            issues.append(UploadIssue(location=location, code='unexpected_record',
                                      detail=f'Extra or repeated measurement {row.ID}'))
        else:
            for field in ('name', 'sampleID', 'value', 'unit', 'contextID', 'partIDs', 'environment', 'measure'):
                first, second = getattr(other, field), getattr(row, field)
                if field == 'partIDs':
                    first, second = sorted(first), sorted(second)
                if field == 'environment':
                    first = sorted(first, key=lambda value: value.name)
                    second = sorted(second, key=lambda value: value.name)
                if first != second:
                    issues.append(UploadIssue(location=location, code='measurement_mismatch',
                                              detail=f'{row.ID} {field}: expected {first!s}, read back {second!s}'))
        matched.add(row.ID)
    for identity in expected_records.keys() - matched:
        issues.append(UploadIssue(location=locations[identity], code='missing_record', detail=identity))
    return issues
