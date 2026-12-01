"""The fixed-target experiment registration and verification protocol."""

import asyncio
import json
from collections.abc import Set
from typing import TypeVar

import httpx
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from assistant.contracts.DraftReferences import ReferenceIdentity
from assistant.contracts.Upload import (
    CsvFileFormat, ExperimentData, MetadataEntry, MetadataRequirement, MetadataValue,
    PositiveID, RegistrationSpec, TargetObject, UploadProfile,
)
from assistant.infrastructure.Registration import REGISTRATION_REJECTION_STATUSES, RegistrationID, RegistrationResponse


ModelType = TypeVar('ModelType')


class UploadUpstreamError(RuntimeError):
    def __init__(self, message: str, *, rejected: bool = False, location: str = 'GPCS',
                 status_code: int | None = None, identity_mismatch: bool = False):
        super().__init__(message)
        self.rejected = rejected
        self.location = location
        self.status_code = status_code
        self.identity_mismatch = identity_mismatch
        self.reference: ReferenceIdentity | None = None

    @property
    def reference_is_stale(self) -> bool:
        return self.identity_mismatch or self.status_code in (404, 410)


class FileSpecs(BaseModel):
    fileFormats: list[CsvFileFormat]


class Template(BaseModel):
    fileName: str
    description: str | None = None


class CatalogItem(BaseModel):
    model_config = ConfigDict(strict=True)
    ID: PositiveID
    name: str


class Pagination(BaseModel):
    model_config = ConfigDict(strict=True)
    pageIndex: int = Field(ge=1)
    pageCount: int = Field(ge=0)
    itemCount: int = Field(ge=0)


class CatalogPage(BaseModel):
    pagination: Pagination
    items: list[CatalogItem]


class Detail(ExperimentData):
    ID: PositiveID


class Registration(RegistrationResponse):
    experimentID: RegistrationID


class ExperimentClient:
    def __init__(self, http: httpx.AsyncClient, max_response_bytes: int, max_pages: int):
        self.http = http
        self.max_response_bytes = max_response_bytes
        self.max_pages = max_pages

    async def _request(self, path: str, schema: type[ModelType] | object, *, method: str = 'GET',
                       params=None, data=None, files=None) -> ModelType:
        try:
            async with self.http.stream(method, path, params=params, data=data, files=files) as response:
                if response.status_code != 200:
                    raise UploadUpstreamError(
                        f'GPCS {path} returned HTTP {response.status_code}.',
                        rejected=method == 'POST' and response.status_code in REGISTRATION_REJECTION_STATUSES,
                        status_code=response.status_code,
                    )
                payload = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    payload.extend(chunk)
                    if len(payload) > self.max_response_bytes:
                        raise UploadUpstreamError(f'GPCS {path} exceeded the response limit.')
                return TypeAdapter(schema).validate_json(payload)
        except httpx.HTTPError as exc:
            raise UploadUpstreamError(f'GPCS {path} could not be reached.') from exc
        except ValidationError as exc:
            raise UploadUpstreamError(f'GPCS {path} returned an unverified response.') from exc

    async def registration_spec(self, template_file: str) -> RegistrationSpec:
        specs = await self._request('experiment/specs/file', FileSpecs)
        formats = [value for value in specs.fileFormats if value.name == 'CSV']
        if len(formats) != 1 or formats[0].multipleFiles or formats[0].acceptedSuffixes != [['.csv']]:
            raise UploadUpstreamError('The target must enable single-file CSV registration.')
        templates = await self._request('experiment/templates/CSV', list[Template])
        matches = [item for item in templates if item.fileName == template_file]
        if len(matches) != 1:
            raise UploadUpstreamError('The approved target CSV template is unavailable or ambiguous.')
        entries = await self._request('experiment/specs/metadata/CSV', list[MetadataRequirement])
        if len({entry.ID for entry in entries}) != len(entries):
            raise UploadUpstreamError('The target CSV metadata fields are ambiguous.')
        return RegistrationSpec(file_format=formats[0], template_file=template_file,
                                template_description=matches[0].description,
                                metadata=sorted(entries, key=lambda item: item.ID))

    @staticmethod
    def metadata(profile: UploadProfile, spec: RegistrationSpec) -> list[MetadataEntry]:
        # The API returns translated labels. IDs and types are the registration contract.
        values: dict[int, MetadataValue] = {
            1: profile.name, 2: profile.date.isoformat(), 3: profile.author, 4: profile.method.id,
            8: False, 10: False, 13: '', 14: 'ID', 15: 'Sample', 16: list(profile.measures),
            17: profile.partColumns, 19: 'Context', 21: list(profile.recordConditions),
            22: list(profile.globalConditions),
        }
        by_id = {entry.ID: entry for entry in spec.metadata}
        if values.keys() - by_id.keys():
            raise UploadUpstreamError('The target CSV metadata fields are incomplete or ambiguous.')
        if any(entry.mandatory and entry.ID not in values for entry in spec.metadata):
            raise UploadUpstreamError('The target requires an unsupported metadata field.')
        result = []
        for identity, value in values.items():
            field = by_id[identity]
            if field.type != type(value).__name__:
                raise UploadUpstreamError(f'The target CSV metadata type for field {identity} has changed.')
            result.append(MetadataEntry(ID=field.ID, value=value))
        return sorted(result, key=lambda item: item.ID)

    async def verify_objects(self, objects: dict[str, dict[str, TargetObject]], limit: int, *,
                             checked: Set[ReferenceIdentity] = frozenset(), parallelism: int = 1) -> None:
        pending: list[ReferenceIdentity] = []
        for kind, aliases in objects.items():
            targets = {(target.id, target.name) for target in aliases.values()}
            if len(targets) > limit:
                raise UploadUpstreamError(f'Too many {kind} references for one upload.')
            for identity, name in sorted(targets):
                if (kind, identity, name) not in checked:
                    pending.append((kind, identity, name))
        for start in range(0, len(pending), parallelism):
            outcomes = await asyncio.gather(
                *(self.verify_identity(*reference) for reference in pending[start:start + parallelism]),
                return_exceptions=True,
            )
            for outcome in outcomes:
                if isinstance(outcome, BaseException):
                    raise outcome

    async def target_object(self, kind: str, identity: int) -> TargetObject:
        if kind == 'method':
            return await self.method(identity)
        item = await self._request(f'{kind}/detail/{identity}', CatalogItem)
        if item.ID != identity or not item.name.strip():
            raise UploadUpstreamError(f'Target {kind} {identity} did not confirm its identity.',
                                      identity_mismatch=True)
        return TargetObject(id=item.ID, name=item.name)

    async def verify_identity(self, kind: str, identity: int, name: str) -> None:
        try:
            if kind == 'method':
                found_id, found_name = identity, (await self.method(identity)).name
            else:
                item = await self._request(f'{kind}/detail/{identity}', CatalogItem)
                found_id, found_name = item.ID, item.name
            if found_id != identity or found_name != name:
                raise UploadUpstreamError(
                    f'Target {kind} {identity} does not match its approved name.',
                    location='methodId' if kind == 'method' else 'GPCS', identity_mismatch=True,
                )
        except UploadUpstreamError as exc:
            exc.reference = (kind, identity, name)
            raise

    async def method(self, identity: int) -> TargetObject:
        try:
            item = await self._request(f'method/detail/{identity}', CatalogItem)
        except UploadUpstreamError as exc:
            raise UploadUpstreamError(str(exc), location='methodId', status_code=exc.status_code) from exc
        if item.ID != identity or not item.name.strip():
            raise UploadUpstreamError('The method response did not confirm the requested ID and name.',
                                      location='methodId', identity_mismatch=True)
        return TargetObject(id=item.ID, name=item.name)

    async def candidates(self, name: str) -> list[int]:
        page_size = 100
        seen = set()
        selected = []
        expected_pages = None
        for index in range(1, self.max_pages + 1):
            result = await self._request('experiment/view', CatalogPage,
                                         params={'pageIndex': index, 'pageSize': page_size})
            page = result.pagination
            if expected_pages is None:
                expected_pages = (page.pageCount, page.itemCount)
            if (expected_pages != (page.pageCount, page.itemCount) or page.pageIndex != index
                    or page.pageCount != (page.itemCount + page_size - 1) // page_size
                    or len(result.items) != min(page_size, max(0, page.itemCount - len(seen)))):
                raise UploadUpstreamError('Experiment listing is incomplete or changed during preflight.')
            for item in result.items:
                if item.ID in seen:
                    raise UploadUpstreamError('Experiment listing returned duplicate IDs.')
                seen.add(item.ID)
                if item.name == name:
                    selected.append(item.ID)
            if index >= page.pageCount:
                return selected
        raise UploadUpstreamError('Experiment listing exceeded the target page limit.')

    async def register(self, csv: bytes, metadata: list[MetadataEntry]) -> int:
        payload = {'fileType': 'CSV', 'metadata': [entry.model_dump() for entry in metadata]}
        receipt = await self._request('experiment/register', Registration, method='POST',
                                      data={'data': json.dumps(payload)},
                                      files={'files': ('experiment.csv', csv, 'text/csv')})
        if receipt.experimentID == 0:
            raise UploadUpstreamError(receipt.rejection_message('The target refused experiment registration.'),
                                      rejected=True)
        return receipt.experimentID

    async def detail(self, experiment_id: int) -> ExperimentData:
        result = await self._request(f'experiment/detail/{experiment_id}', Detail)
        if result.ID != experiment_id:
            raise UploadUpstreamError('The readback experiment ID does not match the receipt.')
        return result
