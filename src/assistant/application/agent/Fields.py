"""Recognize explicit public metadata filters and method text searches."""
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class CatalogFilter:
    kind: str
    field: str
    operator: str
    value: str
    page: int = 1


KINDS = {'元件': 'part', '实验': 'experiment', '方法': 'method', '遗传背景': 'context', '校准': 'calibration'}
FIELD_NAMES = {'名称': 'name', '编号': 'ID', '功能': 'functionality', '序列': 'sequence',
               '类型': 'type', '宿主': 'host', '日期': 'date', '作者': 'author'}
ALLOWED = {'part': {'ID', 'name', 'functionality', 'sequence'}, 'context': {'ID', 'name', 'type', 'host'},
           'experiment': {'ID', 'name', 'date', 'author'}, 'method': {'ID', 'name', 'date', 'author'},
           'calibration': {'ID', 'name', 'date', 'author'}}


def catalog_filter(question: str) -> CatalogFilter | None:
    match = re.fullmatch(r'(?:查找|查询|搜索)(名称|编号|功能|序列|类型|宿主|日期|作者)(为|是|包含|>=|<=|>|<)(.+?)的(元件|实验|方法|遗传背景|校准)(?:第([1-9][0-9]*)页)?[？?]?', question.strip())
    if not match:
        return None
    field, op, value, kind, page = match.groups()
    kind, field = KINDS[kind], FIELD_NAMES[field]
    value = value.strip()
    if field == 'name' and page is None:
        return None
    if kind == 'experiment' and field == 'host':
        return None
    if field not in ALLOWED[kind] or re.search(r'[,=<>@#\x00-\x1f]', value):
        raise ValueError('该字段或筛选值不适用于此类对象。')
    if op in ('>', '<', '>=', '<=') and field != 'ID':
        raise ValueError('此处数值范围筛选仅适用于编号。')
    return CatalogFilter(kind, field, {'为': '=', '是': '=', '包含': '#'}.get(op, op), value, int(page or 1))


def method_body_term(question: str) -> tuple[str, int] | None:
    match = re.fullmatch(r'(?:查找|查询|搜索)?(?:步骤|正文)包含(.+?)的(?:实验)?方法(?:[，,]?\s*第([1-9][0-9]*)页)?[？?]?', question.strip())
    return (match[1].strip('「」“”"'), int(match[2] or 1)) if match else None
