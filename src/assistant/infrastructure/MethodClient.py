"""Translate the target Method INPUT protocol and bound its catalog reads."""

from typing import TypeVar

import httpx
from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

from assistant.contracts.Method import FrozenMethod, MethodDetail, MethodFields, MethodInput, MethodMetadataEntry
from assistant.contracts.Upload import MetadataRequirement
from assistant.infrastructure.ExperimentClient import CatalogPage
from assistant.infrastructure.Registration import REGISTRATION_REJECTION_STATUSES, RegistrationID, RegistrationResponse


ResponseValue = TypeVar('ResponseValue')
CATALOG_PAGE_SIZE = 100
METHOD_FIELDS = {1: True, 2: True, 3: True, 4: False}


class MethodTargetError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class MethodRejected(RuntimeError):
    pass


class FileFormat(BaseModel):
    model_config = ConfigDict(strict=True)
    name: str
    multipleFiles: bool
    defaultSuffixes: list[str]
    acceptedSuffixes: list[list[str]]


class FileSpecs(BaseModel):
    fileFormats: list[FileFormat]


class Registration(RegistrationResponse):
    methodID: RegistrationID


class MethodClient:
    def __init__(self, http: httpx.AsyncClient, max_response_bytes: int, max_pages: int, max_candidates: int):
        self.http = http
        self.max_response_bytes = max_response_bytes
        self.max_pages = max_pages
        self.max_candidates = max_candidates

    async def _request(self, path: str, schema: TypeAdapter[ResponseValue], *,
                       params: dict[str, int | str] | None = None,
                       registration: MethodInput | None = None) -> ResponseValue:
        method = 'GET' if registration is None else 'POST'
        # A (None, value) file tuple sends a multipart text field without a filename.
        files = None if registration is None else {'data': (None, registration.model_dump_json())}
        try:
            async with self.http.stream(method, path, params=params, files=files) as response:
                if registration is not None and response.status_code in REGISTRATION_REJECTION_STATUSES:
                    raise MethodRejected(f'GPCS {path} returned HTTP {response.status_code}.')
                if response.status_code != 200:
                    raise MethodTargetError('target_http_error', f'GPCS {path} returned HTTP {response.status_code}.')
                payload = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65_536):
                    if len(payload) + len(chunk) > self.max_response_bytes:
                        raise MethodTargetError('response_limit', f'GPCS {path} exceeded the response size limit.')
                    payload.extend(chunk)
                return schema.validate_json(payload)
        except httpx.HTTPError as exc:
            raise MethodTargetError('target_unavailable', f'GPCS {path} could not be reached.') from exc
        except ValidationError as exc:
            raise MethodTargetError('invalid_response', f'GPCS {path} returned an invalid response.') from exc

    async def freeze(self, fields: MethodFields) -> FrozenMethod:
        specs = await self._request('method/specs/file', TypeAdapter(FileSpecs))
        formats = [item for item in specs.fileFormats if item.name == 'INPUT']
        if len(formats) != 1 or formats[0].multipleFiles or formats[0].defaultSuffixes or formats[0].acceptedSuffixes:
            raise MethodTargetError('method_format', 'The target does not provide file-free Method INPUT.')
        metadata = await self._request('method/specs/metadata/INPUT', TypeAdapter(list[MetadataRequirement]))
        # Core MethodRegistration fixes the ID-to-argument mapping. Template
        # entries only supply defaults, and the API labels are localized.
        by_id = {entry.ID: entry for entry in metadata}
        if len(by_id) != len(metadata) or METHOD_FIELDS.keys() - by_id.keys():
            raise MethodTargetError('method_metadata', 'The target Method INPUT metadata fields are incomplete or repeated.')
        if any(by_id[key].type != 'str' or by_id[key].mandatory is not mandatory
               for key, mandatory in METHOD_FIELDS.items()):
            raise MethodTargetError('method_metadata', 'The target Method INPUT field types or requirements have changed.')
        if any(entry.mandatory and entry.ID not in METHOD_FIELDS for entry in metadata):
            raise MethodTargetError('method_metadata', 'The target requires an unsupported Method INPUT field.')
        return FrozenMethod(spec=sorted(metadata, key=lambda entry: entry.ID), formal=MethodInput(metadata=[
            MethodMetadataEntry(ID=1, value=fields.name),
            MethodMetadataEntry(ID=2, value=fields.date),
            MethodMetadataEntry(ID=3, value=fields.author),
            MethodMetadataEntry(ID=4, value=''),
        ], operations=fields.operations))

    async def candidates(self, name: str) -> list[MethodDetail]:
        selected: list[int] = []
        last_id = 0
        coverage: tuple[int, int] | None = None
        for index in range(1, self.max_pages + 1):
            offset = (index - 1) * CATALOG_PAGE_SIZE
            result = await self._request('method/view', TypeAdapter(CatalogPage), params={
                'pageIndex': index, 'pageSize': CATALOG_PAGE_SIZE, 'sortBy': 'ID', 'sortOrder': 'asc',
            })
            page = result.pagination
            if coverage is None:
                coverage = (page.pageCount, page.itemCount)
            if (coverage != (page.pageCount, page.itemCount) or page.pageIndex != index
                    or page.pageCount != (page.itemCount + CATALOG_PAGE_SIZE - 1) // CATALOG_PAGE_SIZE
                    or len(result.items) != min(CATALOG_PAGE_SIZE, max(0, page.itemCount - offset))):
                raise MethodTargetError('catalog_changed', 'The method catalog is incomplete or changed during lookup.')
            if page.pageCount > self.max_pages:
                raise MethodTargetError('catalog_page_limit', 'The method catalog exceeds the lookup page limit.')
            for item in result.items:
                if item.ID <= last_id:
                    raise MethodTargetError('catalog_changed', 'The method catalog does not have increasing unique IDs.')
                last_id = item.ID
                if item.name == name:
                    selected.append(item.ID)
                    if len(selected) > self.max_candidates:
                        raise MethodTargetError('catalog_candidate_limit', 'Too many same-name methods for a complete lookup.')
            if index >= page.pageCount:
                break
        details = []
        for identity in selected:
            detail = await self.detail(identity)
            if detail.name != name:
                raise MethodTargetError('catalog_changed', 'A same-name method changed during lookup.')
            details.append(detail)
        return details

    async def register(self, formal: MethodInput) -> int:
        result = await self._request('method/register', TypeAdapter(Registration), registration=formal)
        if result.methodID == 0:
            raise MethodRejected(result.rejection_message('The target refused Method INPUT (methodID 0).'))
        return result.methodID

    async def detail(self, identity: int) -> MethodDetail:
        result = await self._request(f'method/detail/{identity}', TypeAdapter(MethodDetail))
        if result.ID != identity:
            raise MethodTargetError('readback_identity', 'The method details did not confirm the requested ID.')
        return result
