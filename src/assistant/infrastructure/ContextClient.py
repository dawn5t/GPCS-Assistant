"""GPCS Context GenBank registration and constrained readback."""

from typing import TypeVar

import httpx
from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

from assistant.contracts.Context import (
    GENBANK_SUFFIXES, ContextDetail, ContextFields, ContextInput, ContextMetadataEntry, ContextReadback,
    ContextUnitSummary, FrozenContext,
)
from assistant.contracts.Upload import MetadataRequirement
from assistant.infrastructure.ExperimentClient import CatalogPage
from assistant.infrastructure.Registration import REGISTRATION_REJECTION_STATUSES, RegistrationID, RegistrationResponse


Value = TypeVar('Value')
CATALOG_PAGE_SIZE = 100
REQUIRED_FIELDS = {1: True, 2: True, 3: False, 4: False, 5: False, 6: False, 7: False}
OPTIONAL_VALUES = {4: '', 5: '', 6: 'label', 7: ''}


class ContextTargetError(RuntimeError):
    def __init__(self, code: str, message: str, *, rejected: bool = False):
        super().__init__(message)
        self.code = code
        self.rejected = rejected


class FileFormat(BaseModel):
    model_config = ConfigDict(strict=True)
    name: str
    multipleFiles: bool
    defaultSuffixes: list[str]
    acceptedSuffixes: list[list[str]]


class FileSpecs(BaseModel):
    fileFormats: list[FileFormat]


class Registration(RegistrationResponse):
    contextID: RegistrationID


class ContextClient:
    def __init__(self, http: httpx.AsyncClient, response_bytes: int, max_pages: int):
        self.http = http
        self.response_bytes = response_bytes
        self.max_pages = max_pages

    async def _request(self, path: str, schema: TypeAdapter[Value], *,
                       params: dict[str, int | str] | None = None,
                       upload: tuple[ContextInput, str, bytes] | None = None) -> Value:
        method = 'GET' if upload is None else 'POST'
        files = None
        if upload is not None:
            formal, filename, content = upload
            files = {'data': (None, formal.model_dump_json()),
                     'files': (filename, content, 'application/octet-stream')}
        try:
            async with self.http.stream(method, path, params=params, files=files) as response:
                if upload is not None and response.status_code in REGISTRATION_REJECTION_STATUSES:
                    raise ContextTargetError('context_rejected', f'GPCS {path} returned HTTP {response.status_code}.',
                                             rejected=True)
                if response.status_code != 200:
                    raise ContextTargetError('target_http_error', f'GPCS {path} returned HTTP {response.status_code}.')
                payload = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65_536):
                    if len(payload) + len(chunk) > self.response_bytes:
                        raise ContextTargetError('response_limit', f'GPCS {path} exceeded its response size limit.')
                    payload.extend(chunk)
                return schema.validate_json(payload)
        except httpx.HTTPError as exc:
            raise ContextTargetError('target_unavailable', f'GPCS {path} could not be reached.') from exc
        except ValidationError as exc:
            raise ContextTargetError('invalid_response', f'GPCS {path} returned an invalid response.') from exc

    async def freeze(self, fields: ContextFields, suffix: str) -> FrozenContext:
        formats = await self._request('context/specs/file', TypeAdapter(FileSpecs))
        entries = [entry for entry in formats.fileFormats if entry.name == 'Genbank']
        if len(entries) != 1 or entries[0].multipleFiles or len(entries[0].acceptedSuffixes) != 1:
            raise ContextTargetError('context_format', 'The target does not enable a single GenBank context file.')
        file_format = entries[0]
        suffixes = sorted(file_format.acceptedSuffixes[0])
        if (suffix not in suffixes or len(set(suffixes)) != len(suffixes) or not set(suffixes) <= GENBANK_SUFFIXES
                or len(file_format.defaultSuffixes) != 1 or file_format.defaultSuffixes[0] not in suffixes):
            raise ContextTargetError('context_suffix', 'The target GenBank slot does not accept this file extension.')
        metadata = await self._request('context/specs/metadata/Genbank', TypeAdapter(list[MetadataRequirement]))
        by_id = {entry.ID: entry for entry in metadata}
        # Core fixes IDs independently of translated labels or template defaults.
        if len(by_id) != len(metadata) or REQUIRED_FIELDS.keys() - by_id.keys():
            raise ContextTargetError('context_metadata', 'The target Context GenBank fields are incomplete or repeated.')
        if any(by_id[identity].type != 'str' or by_id[identity].mandatory is not mandatory
               for identity, mandatory in REQUIRED_FIELDS.items()):
            raise ContextTargetError('context_metadata', 'Context metadata types or requirements have changed.')
        if any(entry.mandatory and entry.ID not in REQUIRED_FIELDS for entry in metadata):
            raise ContextTargetError('context_metadata', 'The target requires an unsupported context metadata field.')
        values = {1: fields.host, 2: fields.name, 3: fields.contextType, **OPTIONAL_VALUES}
        formal = ContextInput(metadata=[ContextMetadataEntry(ID=identity, value=value)
                                        for identity, value in values.items()])
        return FrozenContext(suffixes=suffixes, default_suffix=file_format.defaultSuffixes[0],
                             spec=sorted(metadata, key=lambda entry: entry.ID), formal=formal)

    async def name_exists(self, name: str) -> bool:
        return bool((await self.candidate_ids({name}, stop_first=True))[name])

    async def candidate_ids(self, names: set[str], *, stop_first: bool = False) -> dict[str, list[int]]:
        selected: dict[str, list[int]] = {name: [] for name in names}
        coverage = None
        last_id = 0
        for index in range(1, self.max_pages + 1):
            offset = (index - 1) * CATALOG_PAGE_SIZE
            result = await self._request('context/view', TypeAdapter(CatalogPage), params={
                'pageIndex': index, 'pageSize': CATALOG_PAGE_SIZE, 'sortBy': 'ID', 'sortOrder': 'asc',
            })
            page = result.pagination
            if coverage is None:
                coverage = (page.pageCount, page.itemCount)
            if (coverage != (page.pageCount, page.itemCount) or page.pageIndex != index
                    or page.pageCount != (page.itemCount + CATALOG_PAGE_SIZE - 1) // CATALOG_PAGE_SIZE
                    or len(result.items) != min(CATALOG_PAGE_SIZE, max(0, page.itemCount - offset))):
                raise ContextTargetError('catalog_changed', 'The context catalog is incomplete or changed.')
            if page.pageCount > self.max_pages:
                raise ContextTargetError('catalog_page_limit', 'The context catalog exceeds the lookup page limit.')
            for item in result.items:
                if item.ID <= last_id:
                    raise ContextTargetError('catalog_changed', 'The context catalog lacks increasing unique IDs.')
                last_id = item.ID
                if item.name in selected:
                    selected[item.name].append(item.ID)
            if (stop_first and any(selected.values())) or index >= page.pageCount:
                return selected
        raise ContextTargetError('catalog_page_limit', 'The context catalog exceeds the lookup page limit.')

    async def register(self, formal: ContextInput, filename: str, content: bytes) -> int:
        reply = await self._request('context/register', TypeAdapter(Registration), upload=(formal, filename, content))
        if reply.contextID == 0:
            reason = reply.rejection_message('The target refused GenBank context registration.')
            raise ContextTargetError('context_rejected', reason, rejected=True)
        return reply.contextID

    async def detail(self, identity: int) -> ContextReadback:
        result = await self._request(f'context/detail/{identity}', TypeAdapter(ContextDetail))
        if result.ID != identity:
            raise ContextTargetError('readback_identity', 'The context details did not confirm the requested ID.')
        unit = result.unit
        summary = ContextUnitSummary(name=unit.name, type=unit.type, subunit_count=len(unit.subunits),
                                     reference_count=len(unit.references)) if unit else None
        return ContextReadback(identity=result.ID, name=result.name, host=result.host,
                               context_type=result.type, unit=summary, references=result.references)
