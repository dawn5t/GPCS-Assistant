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


def parse_upstream(schema: type[UpstreamModel], data: dict, message: str) -> UpstreamModel:
    try:
        return schema.model_validate(data)
    except ValidationError:
        raise Failure(502, 'upstream_invalid', message) from None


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
        raise Failure(422, 'invalid_search_name', '请提供不含筛选符号的名称，或使用带类型的编号。')
    try:
        (float if '.' in name else int)(name)
    except ValueError:
        return name
    raise Failure(422, 'invalid_search_name', '纯数字名称请改用带类型的对象编号。')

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
            raise Failure(504,'query_timeout','本轮检索超时。')
        try:
            async with asyncio.timeout(min(remaining,self.config.gpcs_timeout)):
                async with self.semaphore:
                    return await self._read(path, params, target_detail=target_detail)
        except TimeoutError:
            raise Failure(504,'query_timeout','本轮检索超时。') from None

    async def hosts(self, term: str, page: int) -> list[UpstreamContext]:
        literal = _catalog_literal(term)
        data = await self.read('context/view', {
            'filter': 'host#' + literal, 'pageIndex': page, 'pageSize': self.config.page_size,
        })
        rows = parse_upstream(ContextCatalogPage, data, '生物背景目录格式无效。').items
        if len(rows) > self.config.page_size or any(
            literal.casefold() not in row.host.casefold() or not re.fullmatch(r'[1-9][0-9]{0,19}', str(row.ID))
            for row in rows
        ):
            raise Failure(502, 'upstream_invalid', '宿主筛选结果无法核对。')
        return rows

    async def context_records(self, identity: str, page: int) -> UpstreamRelationshipPage:
        data = await self.read(f'context/{identity}/relationships', {
            'kind': 'records', 'page': page, 'pageSize': self.config.page_size,
        }, target_detail=True)
        result = parse_upstream(UpstreamRelationshipPage, data, '背景关联记录格式无效。')
        if (result.entityType != 'context' or str(result.entityID) != identity or result.kind != 'records' or
                result.pagination.page != page or result.pagination.pageSize != self.config.page_size or
                len(result.items) > self.config.page_size or
                any(str(row.contextID) != identity or not re.fullmatch(r'[1-9][0-9]{0,19}', str(row.experimentID))
                    for row in result.items)):
            raise Failure(502, 'upstream_invalid', '背景关联记录无法核对。')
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
        page = parse_upstream(UpstreamSearchPage, data, '实验分页返回格式无效。')
        if 'conditionFieldChecks' in page.model_fields_set:
            checks = page.conditionFieldChecks
            names = list(dict.fromkeys(condition['field'] for condition in conditions))
            if (checks is None or [check.field for check in checks] != names
                    or (page.items and any(check.state != 'present' for check in checks))):
                raise Failure(502, 'upstream_invalid', '实验条件字段核对结果无效。')
        return page

    async def probe(self):
        data = await self.read('part/view', {'pageIndex':1,'pageSize':1})
        parse_upstream(CatalogPage, data, '只读访问探测返回无效。')

    async def search_name(self, kind: EntityKind, name: str) -> NameSearch:
        path = {'part': 'part/view', 'experiment': 'experiment/view', 'method': 'method/view', 'context': 'context/view', 'calibration': 'calibration/view'}[kind]
        literal = _catalog_literal(name)
        key = literal.casefold()
        matches: dict[str, CatalogMatch] = {}
        page_size = self.config.page_size
        drift = False
        for index in range(1, self.config.name_search_pages + 1):
            data = await self.read(path, {'pageIndex': index, 'pageSize': page_size, 'filter': 'name#' + literal})
            rows = parse_upstream(CatalogPage, data, '名称查找返回的列表无效。').items
            if len(rows) > page_size:
                raise Failure(502, 'upstream_invalid', '名称查找返回的行数超过请求上限。')
            for row in rows:
                identity = str(row.ID)
                if not re.fullmatch(r'[1-9][0-9]{0,19}', identity) or key not in row.name.strip().casefold():
                    raise Failure(502, 'upstream_invalid', '名称查找返回的对象无法核对。')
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
        return parse_upstream(AssociationPage, data, '关联汇总响应无效。')

    async def experiment_summaries(self, identities: list[str]) -> ExperimentSummaries:
        if not 1 <= len(identities) <= 50:
            raise Failure(422, 'invalid_request', '实验摘要批量大小无效。')
        data = await self.read('experiment/summaries', [('ID', identity) for identity in identities])
        result = parse_upstream(ExperimentSummaries, data, '实验摘要响应无效。')
        actual = [str(item.ID) for item in result.items]
        if actual != sorted(set(identities), key=int):
            raise Failure(502, 'upstream_invalid', '实验摘要身份集合不完整。')
        return result

    async def _read(self, path, params=None, *, target_detail=False):
        if self.calls >= self.http_limit:
            raise Failure(422, 'tool_budget', '本次读取超过允许的调用次数。')
        self.calls += 1
        remaining = self.deadline - perf_counter()
        if remaining <= 0:
            raise Failure(504, 'query_timeout', '本轮检索超时。')
        headers = {}
        if self.config.gpcs_authorization:
            headers['Authorization'] = self.config.gpcs_authorization.get_secret_value()
        try:
            async with httpx.AsyncClient(transport=self.transport, follow_redirects=False, trust_env=False) as client:
                async with client.stream('GET', str(self.config.gpcs_url).rstrip('/') + '/api/' + path,
                                         params=params, headers=headers, timeout=httpx.Timeout(min(remaining,self.config.gpcs_timeout), connect=min(remaining,5))) as response:
                    if response.status_code in (401,403):
                        raise Failure(response.status_code, 'unauthenticated' if response.status_code==401 else 'forbidden', '上游拒绝读取，本轮证据已清除。')
                    summary_route = path == 'experiment/summaries' or bool(re.fullmatch(r'part/[1-9][0-9]*/experiments', path))
                    if summary_route and response.status_code != 200:
                        chunks, size = [], 0
                        async for chunk in response.aiter_bytes():
                            size += len(chunk)
                            if size > self.config.response_bytes:
                                raise Failure(502, 'upstream_invalid', '上游响应超过大小限制。')
                            chunks.append(chunk)
                        try:
                            failure = json.loads(b''.join(chunks))
                        except ValueError:
                            failure = None
                        if path != 'experiment/summaries' and (response.status_code == 501 or
                                (response.status_code == 404 and failure == {'detail': 'Not Found'})):
                            raise Failure(501, 'summary_unsupported', '上游未提供关联汇总接口。')
                        if response.status_code == 409:
                            raise Failure(409, 'source_changed', '来源版本已有变化，请重新查询。')
                        if response.status_code == 422:
                            raise Failure(422, 'invalid_search', '汇总续查参数无效。')
                        detail = failure.get('detail') if isinstance(failure, dict) else None
                        if response.status_code == 404 and isinstance(detail, dict) and detail.get('code') == 'object_not_found':
                            raise Failure(404, 'object_not_found', '当前范围内未找到该对象。')
                        raise Failure(503 if response.status_code == 503 else 502, 'gpcs_unavailable' if response.status_code == 503 else 'upstream_invalid', '汇总来源暂时无法核验。')
                    if response.status_code == 409 and path == 'experiment/search':
                        raise Failure(409, 'search_changed', '实验数据已有变化，请从第一页重新查询。')
                    if response.status_code == 422 and path == 'experiment/search':
                        raise Failure(422, 'invalid_search', '实验筛选或续页条件无效，请重新提问。')
                    if path == 'method/search' and response.status_code == 409:
                        raise Failure(409, 'index_changed', '方法数据已有变化，请从第一页重新查询。')
                    if response.status_code == 404:
                        if target_detail:
                            raise Failure(404, 'object_not_found', '当前范围内未找到该对象。')
                        raise Failure(502, 'upstream_invalid', '目标记录或所需只读接口不存在。')
                    if response.status_code != 200:
                        raise Failure(503,'gpcs_unavailable','GPCS 暂时无法读取。')
                    chunks, size = [], 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > self.config.response_bytes:
                            raise Failure(502,'upstream_invalid','上游响应超过大小限制。')
                        chunks.append(chunk)
                    result = json.loads(b''.join(chunks))
                    if not isinstance(result,dict):
                        raise ValueError()
                    if path.endswith('/relationships'):
                        schema = UpstreamStructuralPage if (params or {}).get('kind') in ('structural-parts', 'structural-contexts') else UpstreamRelationshipPage
                        schema.model_validate(result)
                    return result
        except httpx.TimeoutException:
            raise Failure(504,'query_timeout','GPCS 请求超时。') from None
        except (httpx.HTTPError, OSError):
            raise Failure(503,'gpcs_unavailable','GPCS 暂时无法连接。') from None
        except (ValueError, TypeError):
            raise Failure(502,'upstream_invalid','GPCS 返回格式无效。') from None

    async def detail(self, kind, identity, *, target_detail=False, expected_name=None, sample_id=None):
        if kind not in ('part','experiment','method','context','calibration') or not str(identity).isdigit() or int(identity)<1:
            raise Failure(422,'invalid_request','对象编号无效。')
        data = await self.read(f'{kind}/detail/{identity}', target_detail=target_detail)
        if str(data.get('ID')) != str(identity) or not isinstance(data.get('name'),str):
            raise Failure(502,'upstream_invalid','对象身份无法核对。')
        if expected_name is not None and expected_name.strip().casefold() != data['name'].strip().casefold():
            raise Failure(404, 'object_not_found', '目录中的名称已变化。')
        if kind == 'experiment':
            parse_upstream(UpstreamExperiment, data, '实验记录字段类型无效。')
            if sample_id is not None and not any(row.get('sampleID') == sample_id for row in data['records']):
                raise Failure(404, 'object_not_found', '该样本已无法核对。')
        return data

    async def context(self, identity: str, *, expected_name: str | None = None) -> UpstreamContext:
        data = await self.detail('context', identity, expected_name=expected_name, target_detail=True)
        return parse_upstream(UpstreamContext, data, '背景宿主字段无效。')

    async def experiment_catalog(self) -> list[CatalogItem]:
        data = await self.read('experiment/view', {'pageIndex': 1, 'pageSize': self.config.page_size})
        rows = parse_upstream(CatalogPage, data, '实验目录无效。').items
        if len(rows) > self.config.page_size or any(not re.fullmatch(r'[1-9][0-9]{0,19}', str(row.ID)) for row in rows):
            raise Failure(502, 'upstream_invalid', '实验目录身份无法核对。')
        return rows

    async def catalog_page(self, kind: EntityKind, page: int, filter: str = '', *, page_size: int | None = None) -> list[CatalogItem]:
        page_size = page_size or self.config.page_size
        data = await self.read(f'{kind}/view', {'pageIndex': page, 'pageSize': page_size, 'filter': filter})
        rows = parse_upstream(CatalogPage, data, '目录格式无效。').items
        if len(rows) > page_size or any(not re.fullmatch(r'[1-9][0-9]{0,19}', str(row.ID)) for row in rows):
            raise Failure(502, 'upstream_invalid', '目录编号或页长无效。')
        return rows

    async def structural_page(self, kind: EntityKind, identity: str, page: int) -> UpstreamStructuralPage:
        relation = {'part': 'structural-contexts', 'context': 'structural-parts'}[kind]
        data = await self.read(f'{kind}/{identity}/relationships', {'kind': relation, 'page': page, 'pageSize': self.config.page_size}, target_detail=True)
        result = parse_upstream(UpstreamStructuralPage, data, '结构关系格式无效。')
        if result.entityType != kind or str(result.entityID) != identity or result.kind != relation or result.pagination.page != page or result.pagination.pageSize != self.config.page_size:
            raise Failure(502, 'upstream_invalid', '结构关系身份或页码无法核对。')
        expected = StructuralContext if kind == 'part' else StructuralPart
        for item in result.items:
            identity_value = item.contextID if isinstance(item, StructuralContext) else item.partID
            if not isinstance(item, expected) or not re.fullmatch(r'[1-9][0-9]{0,19}', str(identity_value)):
                raise Failure(502, 'upstream_invalid', '结构关系条目无法核对。')
        return result

    async def method_search(self, term: str, cursor: str | None = None) -> MethodSearchPage:
        params = {'text': term, 'pageSize': self.config.name_candidate_limit}
        if cursor:
            params['cursor'] = cursor
        data = await self.read('method/search', params, target_detail=True)
        page = parse_upstream(MethodSearchPage, data, '方法搜索返回格式无效。')
        if any(not re.fullmatch(r'[1-9][0-9]{0,19}', str(item.methodId)) for item in page.items) or len(page.items) > self.config.name_candidate_limit or page.hasMore != bool(page.nextCursor) or not page.generation:
            raise Failure(502, 'upstream_invalid', '方法搜索分页无法核对。')
        return page

    async def originals(self, identity: str) -> OriginalFiles:
        data = await self.read(f'part/{identity}/originals', target_detail=True)
        return parse_upstream(OriginalFiles, data, '原件元数据格式无效。')

    async def method(self, identity: str, *, expected_name: str | None = None) -> UpstreamMethod:
        data = await self.detail('method', identity, target_detail=True, expected_name=expected_name)
        return parse_upstream(UpstreamMethod, data, '实验方法字段格式无效。')

    async def part_overview(self, identity: str, *, expected_name: str | None) -> UpstreamPartOverview:
        data = await self.detail('part', identity, target_detail=True, expected_name=expected_name)
        return parse_upstream(UpstreamPartOverview, data, '元件概览字段格式无效。')

    async def experiment_metadata(self, identity: str, *, expected_name: str | None,
                                  sample_id: str | None = None) -> tuple[UpstreamExperimentMetadata, int]:
        data = await self.detail('experiment', identity, target_detail=True, expected_name=expected_name, sample_id=sample_id)
        fields = parse_upstream(UpstreamExperimentMetadata, data, '实验概览或整体条件字段无效。')
        return fields, len(data['records'])
