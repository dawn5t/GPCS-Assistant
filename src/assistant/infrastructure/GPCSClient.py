"""Fixed-origin, GET-only GPCS protocol and bounded response streaming."""
import asyncio
import json
import re
from dataclasses import dataclass
from time import perf_counter
from typing import TypeVar, Literal
import httpx
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError
from assistant.contracts.Failure import Failure
from assistant.contracts.Contracts import EntityKind, StrengthSelectionOutcome, StrengthValue
from assistant.Settings import Settings
from assistant.infrastructure.AssociationProtocol import AssociationPage, ExperimentSummaries

class OriginalFile(BaseModel):
    model_config = ConfigDict(strict=True)
    uploadID: str
    filename: str
    format: str
    size: int = Field(ge=0)
    sha256: str
    uploadedAt: str | None = None


class OriginalFiles(BaseModel):
    items: list[OriginalFile]


class UpstreamRecord(BaseModel):
    model_config = ConfigDict(strict=True)
    ID: str | None = None
    name: str | None = None
    sampleID: str | None = None
    contextID: int | str | None = None
    partIDs: list[int | str] = []
    unit: str | None = None
    value: JsonValue = None
    environment: JsonValue = None

class UpstreamExperiment(BaseModel):
    records: list[UpstreamRecord]

class CatalogItem(BaseModel):
    model_config = ConfigDict(strict=True)
    ID: int | str
    name: str

class UpstreamContext(CatalogItem):
    host: str


class ContextCatalogPage(BaseModel):
    items: list[UpstreamContext]


class CatalogPage(BaseModel):
    items: list[CatalogItem]


class UpstreamSearchCondition(BaseModel):
    model_config = ConfigDict(strict=True)
    name: str
    value: StrengthValue | str
    unit: str
    scope: Literal['experiment', 'record', 'context']
    recordId: str | None = None


class UpstreamSearchItem(BaseModel):
    model_config = ConfigDict(strict=True)
    experimentId: int = Field(ge=1)
    name: str
    methodId: int | None = Field(default=None, ge=1)
    contextIds: list[int]
    recordIds: list[str]
    conditions: list[UpstreamSearchCondition]


class UpstreamConditionFieldCheck(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')
    field: str
    state: Literal['present', 'absent', 'unverified']


class UpstreamSearchPage(BaseModel):
    model_config = ConfigDict(strict=True)
    items: list[UpstreamSearchItem]
    total: int = Field(ge=0)
    hasMore: bool
    nextCursor: str | None
    generation: str = Field(min_length=1)
    conditionFieldChecks: list[UpstreamConditionFieldCheck] | None = None


class UpstreamStrengthMeasure(BaseModel):
    model_config = ConfigDict(strict=True)
    value: StrengthValue
    unit: str | None = None


class UpstreamStrengthMeasurement(BaseModel):
    measure: UpstreamStrengthMeasure


class UpstreamStrengthSelection(BaseModel):
    selectionOutcome: StrengthSelectionOutcome
    measurement: UpstreamStrengthMeasurement | None = None


class UpstreamPartOverview(CatalogItem):
    functionality: str | None = None
    sequence: str | None = None
    note: str | None = None
    strengthSummary: UpstreamStrengthSelection | None = None


class UpstreamDistribution(BaseModel):
    model_config = ConfigDict(strict=True)
    values: list[StrengthValue | str]
    densities: list[int]


class UpstreamCondition(BaseModel):
    model_config = ConfigDict(strict=True)
    name: str
    value: StrengthValue | str | None = None
    unit: str | None = None
    distribution: UpstreamDistribution | None = None


class UpstreamExperimentMetadata(CatalogItem):
    date: str | None = None
    globalEnvironment: list[UpstreamCondition] | None = None
    methodID: int | str | None = None


class UpstreamReference(BaseModel):
    model_config = ConfigDict(strict=True)
    type: str
    ID: str
    namespace: str = ''
    database: str = ''
    link: str | None = None

class UpstreamMethodStep(BaseModel):
    model_config = ConfigDict(strict=True)
    name: str
    description: str

class UpstreamMethod(CatalogItem):
    date: str | None = None
    author: str | None = None
    operations: list[UpstreamMethodStep]
    references: list[UpstreamReference] = Field(default_factory=list)


UpstreamModel = TypeVar('UpstreamModel', bound=BaseModel)


def parse_upstream(schema: type[UpstreamModel], data: dict, detail: str) -> UpstreamModel:
    try:
        return schema.model_validate(data)
    except ValidationError:
        raise Failure(502, 'upstream_invalid', detail) from None


@dataclass(frozen=True)
class CatalogMatch:
    kind: EntityKind
    id: str
    name: str

@dataclass(frozen=True)
class NameSearch:
    matches: list[CatalogMatch]
    complete: bool


def _catalog_literal(name: str) -> str:
    # The upstream filter grammar splits clauses before converting numeral values.
    name = name.strip()
    if not name or re.search(r'[,=<>@#\x00-\x1f\x7f-\x9f]', name):
        raise Failure(422, 'invalid_search_name', 'Search name contains reserved filter symbols or control characters.',
                      message_key='invalid_search_name_symbols')
    try:
        (float if '.' in name else int)(name)
    except ValueError:
        return name
    raise Failure(422, 'invalid_search_name', 'Numeric search name must be queried by typed object ID.',
                  message_key='invalid_search_name_numeric')

class UpstreamPagination(BaseModel):
    model_config = ConfigDict(strict=True)
    page: int = Field(ge=1)
    pageSize: int = Field(ge=1)
    total: int | None = Field(default=None, ge=0)
    hasMore: bool

class UpstreamRelationship(BaseModel):
    model_config = ConfigDict(strict=True)
    experimentID: int | str
    recordID: str | None = None
    contextID: int | str | None = None
    partIDs: list[int | str] = Field(default_factory=list)

class UpstreamRelationshipPage(BaseModel):
    model_config = ConfigDict(strict=True)
    entityType: str
    entityID: int | str
    kind: str
    indexVersion: str
    partial: bool
    items: list[UpstreamRelationship]
    pagination: UpstreamPagination

class StructuralPart(BaseModel):
    model_config = ConfigDict(strict=True)
    partID: int | str
    partName: str | None
    missing: list[str]


class StructuralContext(BaseModel):
    model_config = ConfigDict(strict=True)
    contextID: int | str
    contextName: str
    missing: list[str]


class UpstreamStructuralPage(BaseModel):
    entityType: EntityKind
    entityID: int | str
    kind: str
    indexVersion: str
    partial: bool
    items: list[StructuralPart | StructuralContext]
    pagination: UpstreamPagination


class MethodSearchStep(UpstreamMethodStep):
    index: int = Field(ge=1)


class MethodSearchItem(BaseModel):
    methodId: int | str
    name: str
    steps: list[MethodSearchStep]


class MethodSearchPage(BaseModel):
    items: list[MethodSearchItem]
    total: int = Field(ge=0)
    hasMore: bool
    nextCursor: str | None
    generation: str


class GPCS:
    def __init__(self, config: Settings, transport: httpx.AsyncBaseTransport | None = None,
                 semaphore: asyncio.Semaphore | None = None, *, http_limit: int | None = None,
                 timeout_seconds: float | None = None) -> None:
        self.config, self.transport = config, transport
        self.calls = 0
        self.http_limit = config.http_limit if http_limit is None else http_limit
        self.timeout_seconds = config.turn_timeout_seconds if timeout_seconds is None else timeout_seconds
        self.semaphore = semaphore or asyncio.Semaphore(config.gpcs_concurrency)
        self.deadline = perf_counter() + self.timeout_seconds

    async def read(self, path, params=None, *, target_detail=False):
        remaining = self.deadline - perf_counter() - min(self.config.response_reserve_seconds, self.timeout_seconds / 2)
        if remaining <= 0:
            raise Failure(504, 'query_timeout', 'Query deadline expired before GPCS read.')
        try:
            async with asyncio.timeout(min(remaining,self.config.gpcs_timeout)):
                async with self.semaphore:
                    return await self._read(path, params, target_detail=target_detail)
        except TimeoutError:
            raise Failure(504, 'query_timeout', 'GPCS read timed out.') from None

    async def hosts(self, term: str, page: int) -> list[UpstreamContext]:
        literal = _catalog_literal(term)
        data = await self.read('context/view', {
            'filter': 'host#' + literal, 'pageIndex': page, 'pageSize': self.config.page_size,
        })
        rows = parse_upstream(ContextCatalogPage, data, 'Invalid upstream context catalog payload.').items
        if len(rows) > self.config.page_size or any(
            literal.casefold() not in row.host.casefold() or not re.fullmatch(r'[1-9][0-9]{0,19}', str(row.ID))
            for row in rows
        ):
            raise Failure(502, 'upstream_invalid', 'Upstream host filter rows failed verification.')
        return rows

    async def context_records(self, identity: str, page: int) -> UpstreamRelationshipPage:
        data = await self.read(f'context/{identity}/relationships', {
            'kind': 'records', 'page': page, 'pageSize': self.config.page_size,
        }, target_detail=True)
        result = parse_upstream(UpstreamRelationshipPage, data, 'Invalid upstream context relationship payload.')
        if (result.entityType != 'context' or str(result.entityID) != identity or result.kind != 'records' or
                result.pagination.page != page or result.pagination.pageSize != self.config.page_size or
                len(result.items) > self.config.page_size or
                any(str(row.contextID) != identity or not re.fullmatch(r'[1-9][0-9]{0,19}', str(row.experimentID))
                    for row in result.items)):
            raise Failure(502, 'upstream_invalid', 'Upstream context relationship rows failed verification.')
        return result


    async def experiment_search(self, hosts: list[str], conditions: list[dict], *, cursor: str | None = None) -> UpstreamSearchPage:
        params = [('host', host) for host in hosts]
        params.extend(('condition', json.dumps(condition, ensure_ascii=False)) for condition in conditions)
        if conditions:
            params.append(('checkConditionFields', 'true'))
        params.append(('pageSize', str(min(20, self.config.page_size))))
        if cursor is not None:
            params.append(('cursor', cursor))
        data = await self.read('experiment/search', params, target_detail=True)
        page = parse_upstream(UpstreamSearchPage, data, 'Invalid upstream experiment search page payload.')
        if 'conditionFieldChecks' in page.model_fields_set:
            checks = page.conditionFieldChecks
            names = list(dict.fromkeys(condition['field'] for condition in conditions))
            if (checks is None or [check.field for check in checks] != names
                    or (page.items and any(check.state != 'present' for check in checks))):
                raise Failure(502, 'upstream_invalid', 'Upstream conditionFieldChecks failed verification.')
        return page

    async def probe(self):
        data = await self.read('part/view', {'pageIndex':1,'pageSize':1})
        parse_upstream(CatalogPage, data, 'Invalid upstream read-only probe payload.')

    async def search_name(self, kind: EntityKind, name: str) -> NameSearch:
        path = {'part': 'part/view', 'experiment': 'experiment/view', 'method': 'method/view', 'context': 'context/view', 'calibration': 'calibration/view'}[kind]
        literal = _catalog_literal(name)
        key = literal.casefold()
        matches: dict[str, CatalogMatch] = {}
        page_size = self.config.page_size
        drift = False
        for index in range(1, self.config.name_search_pages + 1):
            data = await self.read(path, {'pageIndex': index, 'pageSize': page_size, 'filter': 'name#' + literal})
            rows = parse_upstream(CatalogPage, data, 'Invalid upstream name search catalog payload.').items
            if len(rows) > page_size:
                raise Failure(502, 'upstream_invalid', 'Upstream name search returned more rows than pageSize.')
            for row in rows:
                identity = str(row.ID)
                if not re.fullmatch(r'[1-9][0-9]{0,19}', identity) or key not in row.name.strip().casefold():
                    raise Failure(502, 'upstream_invalid', 'Upstream name search item failed verification.')
                if identity in matches:
                    drift = True
                else:
                    matches[identity] = CatalogMatch(kind, identity, row.name)
            # Directory totals may describe the full catalog, including non-matches.
            if len(rows) < page_size:
                return NameSearch(list(matches.values()), complete=not drift)
        return NameSearch(list(matches.values()), complete=False)

    async def association_summary(self, identity: str, relation: str, cursor: str | None = None) -> AssociationPage:
        params = {'relation': relation, 'pageSize': self.config.association_page_size}
        if cursor is not None:
            params['cursor'] = cursor
        data = await self.read(f'part/{identity}/experiments', params)
        return parse_upstream(AssociationPage, data, 'Invalid upstream association summary payload.')

    async def experiment_summaries(self, identities: list[str]) -> ExperimentSummaries:
        if not 1 <= len(identities) <= 50:
            raise Failure(422, 'invalid_request', 'Experiment summary batch size must be between 1 and 50.')
        data = await self.read('experiment/summaries', [('ID', identity) for identity in identities])
        result = parse_upstream(ExperimentSummaries, data, 'Invalid upstream experiment summaries payload.')
        actual = [str(item.ID) for item in result.items]
        if actual != sorted(set(identities), key=int):
            raise Failure(502, 'upstream_invalid', 'Experiment summary identities do not match request set.')
        return result

    async def _read(self, path, params=None, *, target_detail=False):
        if self.calls >= self.http_limit:
            raise Failure(422, 'tool_budget', 'HTTP read budget exceeded.')
        self.calls += 1
        remaining = self.deadline - perf_counter()
        if remaining <= 0:
            raise Failure(504, 'query_timeout', 'Query deadline expired before upstream HTTP request.')
        headers = {}
        if self.config.gpcs_authorization:
            headers['Authorization'] = self.config.gpcs_authorization.get_secret_value()
        try:
            async with httpx.AsyncClient(transport=self.transport, follow_redirects=False, trust_env=False) as client:
                async with client.stream('GET', str(self.config.gpcs_url).rstrip('/') + '/api/' + path,
                                         params=params, headers=headers, timeout=httpx.Timeout(min(remaining,self.config.gpcs_timeout), connect=min(remaining,5))) as response:
                    if response.status_code in (401,403):
                        raise Failure(response.status_code, 'unauthenticated' if response.status_code==401 else 'forbidden', 'Upstream denied read access.')
                    summary_route = path == 'experiment/summaries' or bool(re.fullmatch(r'part/[1-9][0-9]*/experiments', path))
                    if summary_route and response.status_code != 200:
                        chunks, size = [], 0
                        async for chunk in response.aiter_bytes():
                            size += len(chunk)
                            if size > self.config.response_bytes:
                                raise Failure(502, 'upstream_invalid', 'Upstream error response exceeded size limit.')
                            chunks.append(chunk)
                        try:
                            failure = json.loads(b''.join(chunks))
                        except ValueError:
                            failure = None
                        if path != 'experiment/summaries' and (response.status_code == 501 or
                                (response.status_code == 404 and failure == {'detail': 'Not Found'})):
                            raise Failure(501, 'summary_unsupported', 'Upstream does not provide the association summary route.')
                        if response.status_code == 409:
                            raise Failure(409, 'source_changed', 'Upstream summary source version changed.')
                        if response.status_code == 422:
                            raise Failure(422, 'invalid_search', 'Invalid upstream summary continuation parameters.')
                        detail = failure.get('detail') if isinstance(failure, dict) else None
                        if response.status_code == 404 and isinstance(detail, dict) and detail.get('code') == 'object_not_found':
                            raise Failure(404, 'object_not_found', 'Upstream reported object_not_found.')
                        raise Failure(503 if response.status_code == 503 else 502, 'gpcs_unavailable' if response.status_code == 503 else 'upstream_invalid', 'Upstream summary endpoint returned an unexpected error.')
                    if response.status_code == 409 and path == 'experiment/search':
                        raise Failure(409, 'search_changed', 'Experiment search generation changed.')
                    if response.status_code == 422 and path == 'experiment/search':
                        raise Failure(422, 'invalid_search', 'Invalid experiment search filter or cursor.')
                    if path == 'method/search' and response.status_code == 409:
                        raise Failure(409, 'index_changed', 'Method search generation changed.')
                    if response.status_code == 404:
                        if target_detail:
                            raise Failure(404, 'object_not_found', 'Target object was not found upstream.')
                        raise Failure(502, 'upstream_invalid', 'Required read-only upstream route returned 404.')
                    if response.status_code != 200:
                        raise Failure(503, 'gpcs_unavailable', 'Upstream GPCS returned an error status.')
                    chunks, size = [], 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > self.config.response_bytes:
                            raise Failure(502, 'upstream_invalid', 'Upstream response exceeded byte limit.')
                        chunks.append(chunk)
                    result = json.loads(b''.join(chunks))
                    if not isinstance(result,dict):
                        raise ValueError()
                    if path.endswith('/relationships'):
                        schema = UpstreamStructuralPage if (params or {}).get('kind') in ('structural-parts', 'structural-contexts') else UpstreamRelationshipPage
                        schema.model_validate(result)
                    return result
        except httpx.TimeoutException:
            raise Failure(504, 'query_timeout', 'GPCS HTTP request timed out.') from None
        except (httpx.HTTPError, OSError):
            raise Failure(503, 'gpcs_unavailable', 'GPCS transport connection failed.') from None
        except (ValueError, TypeError):
            raise Failure(502, 'upstream_invalid', 'GPCS returned invalid JSON or payload shape.') from None

    async def detail(self, kind, identity, *, target_detail=False, expected_name=None, sample_id=None):
        if kind not in ('part','experiment','method','context','calibration') or not str(identity).isdigit() or int(identity)<1:
            raise Failure(422, 'invalid_request', 'Invalid entity kind or numeric object ID.')
        data = await self.read(f'{kind}/detail/{identity}', target_detail=target_detail)
        if str(data.get('ID')) != str(identity) or not isinstance(data.get('name'),str):
            raise Failure(502, 'upstream_invalid', 'Upstream detail identity or name failed verification.')
        if expected_name is not None and expected_name.strip().casefold() != data['name'].strip().casefold():
            raise Failure(404, 'object_not_found', 'Catalog entity name no longer matches detail.')
        if kind == 'experiment':
            parse_upstream(UpstreamExperiment, data, 'Invalid upstream experiment records payload.')
            if sample_id is not None and not any(row.get('sampleID') == sample_id for row in data['records']):
                raise Failure(404, 'object_not_found', 'Requested sample ID no longer exists in experiment detail.')
        return data

    async def context(self, identity: str, *, expected_name: str | None = None) -> UpstreamContext:
        data = await self.detail('context', identity, expected_name=expected_name, target_detail=True)
        return parse_upstream(UpstreamContext, data, 'Invalid upstream context host payload.')

    async def experiment_catalog(self) -> list[CatalogItem]:
        data = await self.read('experiment/view', {'pageIndex': 1, 'pageSize': self.config.page_size})
        rows = parse_upstream(CatalogPage, data, 'Invalid upstream experiment catalog payload.').items
        if len(rows) > self.config.page_size or any(not re.fullmatch(r'[1-9][0-9]{0,19}', str(row.ID)) for row in rows):
            raise Failure(502, 'upstream_invalid', 'Experiment catalog IDs failed verification.')
        return rows

    async def catalog_page(self, kind: EntityKind, page: int, filter: str = '', *, page_size: int | None = None) -> list[CatalogItem]:
        page_size = page_size or self.config.page_size
        data = await self.read(f'{kind}/view', {'pageIndex': page, 'pageSize': page_size, 'filter': filter})
        rows = parse_upstream(CatalogPage, data, 'Invalid upstream catalog page payload.').items
        if len(rows) > page_size or any(not re.fullmatch(r'[1-9][0-9]{0,19}', str(row.ID)) for row in rows):
            raise Failure(502, 'upstream_invalid', 'Catalog page IDs or length failed verification.')
        return rows

    async def structural_page(self, kind: EntityKind, identity: str, page: int) -> UpstreamStructuralPage:
        relation = {'part': 'structural-contexts', 'context': 'structural-parts'}[kind]
        data = await self.read(f'{kind}/{identity}/relationships', {'kind': relation, 'page': page, 'pageSize': self.config.page_size}, target_detail=True)
        result = parse_upstream(UpstreamStructuralPage, data, 'Invalid upstream structural relationship payload.')
        if result.entityType != kind or str(result.entityID) != identity or result.kind != relation or result.pagination.page != page or result.pagination.pageSize != self.config.page_size:
            raise Failure(502, 'upstream_invalid', 'Structural relationship identity or page failed verification.')
        expected = StructuralContext if kind == 'part' else StructuralPart
        for item in result.items:
            identity_value = item.contextID if isinstance(item, StructuralContext) else item.partID
            if not isinstance(item, expected) or not re.fullmatch(r'[1-9][0-9]{0,19}', str(identity_value)):
                raise Failure(502, 'upstream_invalid', 'Structural relationship item failed verification.')
        return result

    async def method_search(self, term: str, cursor: str | None = None) -> MethodSearchPage:
        params = {'text': term, 'pageSize': self.config.name_candidate_limit}
        if cursor:
            params['cursor'] = cursor
        data = await self.read('method/search', params, target_detail=True)
        page = parse_upstream(MethodSearchPage, data, 'Invalid upstream method search payload.')
        if any(not re.fullmatch(r'[1-9][0-9]{0,19}', str(item.methodId)) for item in page.items) or len(page.items) > self.config.name_candidate_limit or page.hasMore != bool(page.nextCursor) or not page.generation:
            raise Failure(502, 'upstream_invalid', 'Method search pagination failed verification.')
        return page

    async def originals(self, identity: str) -> OriginalFiles:
        data = await self.read(f'part/{identity}/originals', target_detail=True)
        return parse_upstream(OriginalFiles, data, 'Invalid upstream original files payload.')

    async def method(self, identity: str, *, expected_name: str | None = None) -> UpstreamMethod:
        data = await self.detail('method', identity, target_detail=True, expected_name=expected_name)
        return parse_upstream(UpstreamMethod, data, 'Invalid upstream method detail payload.')

    async def part_overview(self, identity: str, *, expected_name: str | None) -> UpstreamPartOverview:
        data = await self.detail('part', identity, target_detail=True, expected_name=expected_name)
        return parse_upstream(UpstreamPartOverview, data, 'Invalid upstream part overview payload.')

    async def experiment_metadata(self, identity: str, *, expected_name: str | None,
                                  sample_id: str | None = None) -> tuple[UpstreamExperimentMetadata, int]:
        data = await self.detail('experiment', identity, target_detail=True, expected_name=expected_name, sample_id=sample_id)
        fields = parse_upstream(UpstreamExperimentMetadata, data, 'Invalid upstream experiment metadata payload.')
        return fields, len(data['records'])
