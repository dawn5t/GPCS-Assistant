"""Preflight, reserve, submit once, and verify experiment data."""

import asyncio
import hashlib
import json
from time import time

from assistant.application.upload.ExperimentInput import prepare_experiment
from assistant.contracts.Upload import ExperimentData, UploadIssue, UploadProfile, UploadStatus
from assistant.infrastructure.ExperimentClient import ExperimentClient, UploadUpstreamError
from assistant.infrastructure.UploadReceipt import Receipt, UploadReceipts


class RequestConflict(ValueError):
    pass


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
        receipt = Receipt(request_id=request_id, scope=self.scope, operator=self.operator,
                          target_label=self.profile.targetLabel, filename=filename,
                          source_sha256=hashlib.sha256(source).hexdigest(),
                          expires_at=time() + 3 * self.deadline)
        prior_request = self.receipts.create(receipt, source)
        if prior_request:
            if prior_request.operator != self.operator:
                raise RequestConflict('This request ID is unavailable.')
            if receipt.source_sha256 != prior_request.source_sha256 or filename != prior_request.filename:
                raise RequestConflict('This request ID already identifies a different file.')
            return await self.resume(request_id)

        prepared = await asyncio.to_thread(prepare_experiment, filename, source, self.profile,
                                           self.max_rows, self.max_unpacked_bytes)
        receipt.expected = prepared.expected
        receipt.locations = prepared.locations
        receipt.exclusions = prepared.exclusions
        receipt.objects = prepared.objects
        if prepared.issues:
            receipt.status = 'blocked'
            receipt.issues = prepared.issues
            return self.receipts.save(receipt)
        try:
            async with asyncio.timeout(self.deadline):
                await self.client.verify_objects(prepared.objects, self.max_objects)
                entries = await self.client.metadata(self.profile)
                metadata = json.dumps([value.model_dump() for value in entries], ensure_ascii=False,
                                      sort_keys=True, separators=(',', ':'))
                receipt.payload_sha256 = hashlib.sha256(metadata.encode() + b'\0' + prepared.csv).hexdigest()
        except (UploadUpstreamError, TimeoutError) as exc:
            receipt.status = 'blocked'
            receipt.issues = [UploadIssue(location='GPCS', code='blocked',
                                          detail=str(exc) or 'GPCS preflight timed out.')]
            return self.receipts.save(receipt)

        receipt.expires_at = time() + self.deadline + 5
        receipt = self.receipts.reserve(receipt, self.profile.key, prepared.csv, metadata)
        if receipt.status != 'processing':
            return receipt
        if receipt.prior_request_id:
            return await self.resume(request_id)

        try:
            async with asyncio.timeout(self.deadline):
                candidates = await self.client.candidates(self.profile.name)
        except (UploadUpstreamError, TimeoutError) as exc:
            return self._finish(receipt, 'blocked', str(exc) or 'The GPCS catalog timed out.', release=True)
        if candidates:
            if len(candidates) != 1:
                return self._finish(receipt, 'reservation_conflict', 'Several experiments have the approved name.')
            return await self._verify(receipt, candidates[0], existing=True, before_write=True)

        if time() >= receipt.expires_at:
            return self._finish(receipt, 'blocked', 'The preflight deadline expired.', release=True)
        submitting = receipt.model_copy(update={'status': 'uncertain', 'expires_at': time() + self.deadline + 5})
        if (current := self.receipts.save(submitting, previous=receipt)) != submitting:
            return current
        receipt = submitting
        try:
            async with asyncio.timeout(self.deadline):
                identity = await self.client.register(prepared.csv, entries)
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

    def _finish(self, receipt: Receipt, status: UploadStatus, message: str, *,
                release: bool = False) -> Receipt:
        updated = receipt.model_copy(update={
            'status': status, 'expires_at': None, 'issues': [UploadIssue(location='GPCS', code=status, detail=message)],
        })
        return self.receipts.save(updated, previous=receipt, release=self.profile.key if release else None)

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
