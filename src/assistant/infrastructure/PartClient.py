"""The fixed-target GenBank Part protocol and exact original download check."""

import hashlib
from typing import TypeVar

import httpx
from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

from assistant.contracts.Part import (
    FILE_SUFFIXES, FrozenPart, PartDetail, PartFields, PartInput, PartMetadataEntry,
    PartOriginal, PartReadback, PartSource,
)
from assistant.contracts.Upload import MetadataRequirement
from assistant.infrastructure.ExperimentClient import CatalogPage
from assistant.infrastructure.Registration import REGISTRATION_REJECTION_STATUSES, RegistrationID, RegistrationResponse


Value = TypeVar('Value')
CATALOG_PAGE_SIZE = 100
FIELD_SPECS = {
    1: ('str', True), 2: ('str', False), 3: ('str', True), 4: ('int', False),
    5: ('int', False), 6: ('int', False), 7: ('bool', False), 8: ('str', False), 9: ('str', False),
}
SUPPORTED_DEFAULTS = {4: 0, 5: 0, 6: None, 7: True}


class PartTargetError(RuntimeError):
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
    partID: RegistrationID


class Originals(BaseModel):
    items: list[PartOriginal]


class PartClient:
    def __init__(self, http: httpx.AsyncClient, response_bytes: int, file_bytes: int,
                 max_pages: int, max_candidates: int):
        self.http = http
        self.response_bytes = response_bytes
        self.file_bytes = file_bytes
        self.max_pages = max_pages
        self.max_candidates = max_candidates

    async def _response(self, path: str, limit: int, *, params: dict[str, int | str] | None = None,
                        upload: tuple[PartInput, str, bytes] | None = None) -> bytearray:
        method = 'GET' if upload is None else 'POST'
        files = None
        if upload:
            formal, filename, source = upload
            files = {'data': (None, formal.model_dump_json()), 'files': (filename, source, 'application/octet-stream')}
        try:
            async with self.http.stream(method, path, params=params, files=files) as response:
                if upload and response.status_code in REGISTRATION_REJECTION_STATUSES:
                    raise PartTargetError('part_rejected', f'GPCS {path} returned HTTP {response.status_code}.',
                                          rejected=True)
                if response.status_code != 200:
                    raise PartTargetError('target_http_error', f'GPCS {path} returned HTTP {response.status_code}.')
                payload = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65_536):
                    if len(payload) + len(chunk) > limit:
                        raise PartTargetError('response_limit', f'GPCS {path} exceeded its response size limit.')
                    payload.extend(chunk)
                return payload
        except httpx.HTTPError as exc:
            raise PartTargetError('target_unavailable', f'GPCS {path} could not be reached.') from exc

    async def _json(self, path: str, schema: TypeAdapter[Value], **request) -> Value:
        response = await self._response(path, self.response_bytes, **request)
        try:
            return schema.validate_json(response)
        except ValidationError as exc:
            raise PartTargetError('invalid_response', f'GPCS {path} returned an invalid response.') from exc

    async def freeze(self, fields: PartFields, suffix: str) -> FrozenPart:
        specs = await self._json('part/specs/file', TypeAdapter(FileSpecs))
        available = [entry for entry in specs.fileFormats if entry.name == 'Genbank']
        if len(available) != 1 or available[0].multipleFiles or len(available[0].acceptedSuffixes) != 1:
            raise PartTargetError('part_format', 'The target does not enable single-file GenBank part registration.')
        file_format = available[0]
        suffixes = sorted(file_format.acceptedSuffixes[0])
        if (not set(suffixes) <= FILE_SUFFIXES or suffix not in suffixes
                or len(file_format.defaultSuffixes) != 1 or file_format.defaultSuffixes[0] not in suffixes):
            raise PartTargetError('part_suffix', 'The target GenBank slot does not accept this file extension.')
        specs = await self._json('part/specs/metadata/Genbank', TypeAdapter(list[MetadataRequirement]))
        metadata = {entry.ID: entry for entry in specs}
        # PartFileRegistration defines these role IDs independently of localized labels.
        if len(metadata) != len(specs) or FIELD_SPECS.keys() - metadata.keys():
            raise PartTargetError('part_metadata', 'The target GenBank part metadata is incomplete or repeated.')
        if any((metadata[identity].type, metadata[identity].mandatory) != contract
               for identity, contract in FIELD_SPECS.items()):
            raise PartTargetError('part_metadata', 'Part metadata types or requirements have changed.')
        if any(entry.mandatory and entry.ID not in FIELD_SPECS for entry in specs):
            raise PartTargetError('part_metadata', 'The target requires an unsupported part metadata field.')
        for identity, expected in SUPPORTED_DEFAULTS.items():
            current = metadata[identity].default
            if type(current) is not type(expected) or current != expected:
                raise PartTargetError('part_defaults',
                                      'The target defaults for positions or associated features require review.')
        values = {
            1: fields.name, 2: 'label', 3: fields.functionality, **SUPPORTED_DEFAULTS, 8: fields.note, 9: '',
        }
        return FrozenPart(suffixes=suffixes, spec=sorted(specs, key=lambda entry: entry.ID),
                          formal=PartInput(metadata=[PartMetadataEntry(ID=identity, value=value)
                                                     for identity, value in sorted(values.items())]))

    async def candidates(self, name: str) -> list[int]:
        return (await self.candidate_ids({name}))[name]

    async def candidate_ids(self, names: set[str]) -> dict[str, list[int]]:
        selected: dict[str, list[int]] = {name: [] for name in names}
        coverage = None
        last_id = 0
        for index in range(1, self.max_pages + 1):
            offset = (index - 1) * CATALOG_PAGE_SIZE
            result = await self._json('part/view', TypeAdapter(CatalogPage), params={
                'pageIndex': index, 'pageSize': CATALOG_PAGE_SIZE, 'sortBy': 'ID', 'sortOrder': 'asc',
            })
            page = result.pagination
            if coverage is None:
                coverage = (page.pageCount, page.itemCount)
            if (coverage != (page.pageCount, page.itemCount) or page.pageIndex != index
                    or page.pageCount != (page.itemCount + CATALOG_PAGE_SIZE - 1) // CATALOG_PAGE_SIZE
                    or len(result.items) != min(CATALOG_PAGE_SIZE, max(0, page.itemCount - offset))):
                raise PartTargetError('catalog_changed', 'The part catalog is incomplete or changed during lookup.')
            if page.pageCount > self.max_pages:
                raise PartTargetError('catalog_page_limit', 'The part catalog exceeds its lookup page limit.')
            for item in result.items:
                if item.ID <= last_id:
                    raise PartTargetError('catalog_changed', 'The part catalog does not have increasing unique IDs.')
                last_id = item.ID
                if item.name in selected:
                    selected[item.name].append(item.ID)
                    if len(selected[item.name]) > self.max_candidates:
                        raise PartTargetError('catalog_candidate_limit', 'Too many same-name parts for complete lookup.')
            if index >= page.pageCount:
                return selected
        raise PartTargetError('catalog_page_limit', 'The part catalog exceeds its lookup page limit.')

    async def register(self, formal: PartInput, filename: str, source: bytes) -> int:
        response = await self._json('part/register', TypeAdapter(Registration), upload=(formal, filename, source))
        if response.partID == 0:
            reason = response.rejection_message('The target refused GenBank part registration.')
            raise PartTargetError('part_rejected', reason, rejected=True)
        return response.partID

    async def readback(self, identity: int, source: PartSource, content: bytes) -> PartReadback:
        detail = await self._json(f'part/detail/{identity}', TypeAdapter(PartDetail))
        if detail.ID != identity:
            raise PartTargetError('readback_identity', 'The part details did not confirm the requested ID.')
        originals = await self._json(f'part/{identity}/originals', TypeAdapter(Originals))
        result = PartReadback(detail=detail, originals=originals.items)
        if len(detail.sourceFiles) != 1 or len(originals.items) != 1:
            return result
        link = detail.sourceFiles[0]
        archive = originals.items[0]
        if (link.uploadID != archive.uploadID or link.format != archive.format or link.sha256 != archive.sha256
                or archive.format != 'genbank' or archive.size != source.size or archive.sha256 != source.sha256
                or archive.filename != source.fileName):
            return result
        downloaded = await self._response(f'part/{identity}/originals/{archive.uploadID}/download', self.file_bytes)
        result.download_sha256 = hashlib.sha256(downloaded).hexdigest()
        result.download_size = len(downloaded)
        result.download_equal = downloaded == content
        return result
