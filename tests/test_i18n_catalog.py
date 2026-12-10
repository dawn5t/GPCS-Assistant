"""Guardrails for bilingual i18n catalogs and language-free Failure construction."""

import ast
from html import escape
from pathlib import Path
import re
from string import Formatter
from typing import Literal, get_args, get_origin

from assistant.contracts.Batch import (
    BatchFile,
    BatchItem,
    BatchItemKind,
    BatchItemStatus,
    BatchPreview,
    BatchPreviewReference,
    BatchPreviewRow,
    BatchResult,
    BatchStatus,
)
from assistant.contracts.Context import ContextFields, ContextInput, ContextSource, FrozenContext
from assistant.contracts.Draft import DraftChange
from assistant.contracts.DraftReferences import LinkedReference
from assistant.contracts.Method import FrozenMethod, MethodFields, MethodInput, MethodStep
from assistant.contracts.Part import FrozenPart, PartFields, PartInput, PartSource
from assistant.contracts.Upload import (
    ExcludedRecord,
    ExperimentData,
    Measurement,
    Quantity,
    SampleStatisticsAdvisory,
    SampleStatisticsAdvisoryCode,
    TargetObject,
    UploadIssue,
    UploadStatus,
)
from assistant.domain.Entities import PUBLIC_OBJECT_FIELDS, TARGET_KINDS
from assistant.i18n import En, Zh
from assistant.i18n.Catalog import (
    LANGUAGE_PROMPT_NAMES,
    SUPPORTED_LANGUAGES,
    ReportScope,
    condition_field_label,
    entity_label,
    error_text,
    field_label,
    nested_key_label,
    report_advisory_label,
    report_item_kind,
    report_origin,
    report_status,
    report_text,
    text,
)
from assistant.infrastructure.ContextDraftStore import ContextReceipt
from assistant.infrastructure.MethodDraftStore import MethodReceipt
from assistant.infrastructure.PartDraftStore import PartReceipt
from assistant.infrastructure.UploadReceipt import Receipt
from assistant.service.BatchRoutes import _render_report
from assistant.service.ContextReport import render_context_report
from assistant.service.MethodReport import render_method_report
from assistant.service.PartReport import render_part_report
from assistant.service.UploadAccess import UPLOAD_ROOT
from assistant.service.UploadReport import render_report

SRC_ROOT = Path(__file__).resolve().parents[1] / 'src' / 'assistant'
ZH_CHAR = re.compile(r'[\u4e00-\u9fff]')
ZH_TEXT_OR_PUNCT = re.compile(r'[\u4e00-\u9fff，。；：！？（）【】《》「」『』、]')
INTERNAL_FAILURE_WHITELIST: set[tuple[str, str]] = {
    ('infrastructure/History.py', 'history_full'),
}


def _placeholders(template: str) -> set[str]:
    return {field for _, field, _, _ in Formatter().parse(template) if field is not None}


def _literal_values(annotation: object) -> set[str]:
    if get_origin(annotation) is Literal:
        return {arg for arg in get_args(annotation) if isinstance(arg, str)}
    values: set[str] = set()
    for arg in get_args(annotation):
        values.update(_literal_values(arg))
    return values


def _strict_static_keys(expr: ast.AST | None) -> list[str] | None:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return [expr.value]
    if isinstance(expr, ast.IfExp):
        left = _strict_static_keys(expr.body)
        right = _strict_static_keys(expr.orelse)
        if left is not None and right is not None:
            return left + right
    return None


def _string_literals(expr: ast.AST | None) -> list[str]:
    if expr is None:
        return []
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return [expr.value]
    if isinstance(expr, ast.IfExp):
        return _string_literals(expr.body) + _string_literals(expr.orelse)
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
        return _string_literals(expr.left) + _string_literals(expr.right)
    if isinstance(expr, ast.JoinedStr):
        values: list[str] = []
        for part in expr.values:
            values.extend(_string_literals(part))
        return values
    return []


def _call_arg(node: ast.Call, position: int, keyword: str) -> ast.AST | None:
    if len(node.args) > position:
        return node.args[position]
    for kw in node.keywords:
        if kw.arg == keyword:
            return kw.value
    return None


def _is_super_init(node: ast.Call) -> bool:
    return (
        isinstance(node.func, ast.Attribute)
        and node.func.attr == '__init__'
        and isinstance(node.func.value, ast.Call)
        and isinstance(node.func.value.func, ast.Name)
        and node.func.value.func.id == 'super'
    )


def _inherits_failure(cls: ast.ClassDef) -> bool:
    for base in cls.bases:
        if isinstance(base, ast.Name) and base.id == 'Failure':
            return True
        if isinstance(base, ast.Attribute) and base.attr == 'Failure':
            return True
    return False


def test_zh_and_en_catalogs_have_matching_keys_and_placeholders():
    assert set(Zh.MESSAGES) == set(En.MESSAGES)
    assert set(Zh.ERRORS) == set(En.ERRORS)
    assert 'request_failed' in Zh.ERRORS
    assert set(Zh.ENTITY_LABELS) == set(En.ENTITY_LABELS) == set(TARGET_KINDS)
    assert set(Zh.OBJECT_FIELD_LABELS) == set(En.OBJECT_FIELD_LABELS) == set(PUBLIC_OBJECT_FIELDS)
    for kind, fields in PUBLIC_OBJECT_FIELDS.items():
        assert set(Zh.OBJECT_FIELD_LABELS[kind]) == set(En.OBJECT_FIELD_LABELS[kind]) == set(fields)
    assert set(Zh.NESTED_LABELS) == set(En.NESTED_LABELS)
    assert set(Zh.CONDITION_FIELD_LABELS) == set(En.CONDITION_FIELD_LABELS)
    assert set(LANGUAGE_PROMPT_NAMES) == set(SUPPORTED_LANGUAGES)

    for key in Zh.MESSAGES:
        assert Zh.MESSAGES[key].strip(), f'Empty Zh.MESSAGES[{key!r}]'
        assert En.MESSAGES[key].strip(), f'Empty En.MESSAGES[{key!r}]'
        assert _placeholders(Zh.MESSAGES[key]) == _placeholders(En.MESSAGES[key]), (
            f'Placeholder mismatch for MESSAGES[{key!r}]'
        )
    for key in Zh.ERRORS:
        assert Zh.ERRORS[key].strip(), f'Empty Zh.ERRORS[{key!r}]'
        assert En.ERRORS[key].strip(), f'Empty En.ERRORS[{key!r}]'

    assert set(Zh.UPLOAD_REPORTS) == set(En.UPLOAD_REPORTS)
    for key in Zh.UPLOAD_REPORTS:
        zh_val, en_val = Zh.UPLOAD_REPORTS[key], En.UPLOAD_REPORTS[key]
        assert zh_val.strip() and en_val.strip(), f'Empty UPLOAD_REPORTS[{key!r}]'
        assert escape(zh_val) == zh_val and escape(en_val) == en_val, f'Unescaped HTML char in UPLOAD_REPORTS[{key!r}]'
        assert not ZH_TEXT_OR_PUNCT.search(en_val), f'Chinese text/punctuation leaked in En.UPLOAD_REPORTS[{key!r}]'
        assert _placeholders(zh_val) == _placeholders(en_val), f'Placeholder mismatch for UPLOAD_REPORTS[{key!r}]'

    upload_statuses = _literal_values(UploadStatus)
    expected_statuses: dict[str, set[str]] = {
        'batch': _literal_values(BatchStatus),
        'batch_item': _literal_values(BatchItemStatus),
        'experiment': upload_statuses,
        'part': upload_statuses,
        'context': upload_statuses - {'processing', 'existing'},
        'method': upload_statuses,
    }
    assert set(Zh.UPLOAD_REPORT_STATUSES) == set(En.UPLOAD_REPORT_STATUSES) == _literal_values(ReportScope) == set(expected_statuses)
    for scope, required_keys in expected_statuses.items():
        assert set(Zh.UPLOAD_REPORT_STATUSES[scope]) == set(En.UPLOAD_REPORT_STATUSES[scope]) == required_keys
        for status in required_keys:
            zh_val = Zh.UPLOAD_REPORT_STATUSES[scope][status]
            en_val = En.UPLOAD_REPORT_STATUSES[scope][status]
            assert zh_val.strip() and en_val.strip()
            assert escape(zh_val) == zh_val and escape(en_val) == en_val
            assert not ZH_TEXT_OR_PUNCT.search(en_val), f'Chinese leaked in En.UPLOAD_REPORT_STATUSES[{scope!r}][{status!r}]'

    assert set(Zh.UPLOAD_REPORT_ITEM_KINDS) == set(En.UPLOAD_REPORT_ITEM_KINDS) == _literal_values(BatchItemKind)
    for kind in Zh.UPLOAD_REPORT_ITEM_KINDS:
        zh_val, en_val = Zh.UPLOAD_REPORT_ITEM_KINDS[kind], En.UPLOAD_REPORT_ITEM_KINDS[kind]
        assert zh_val.strip() and en_val.strip()
        assert escape(zh_val) == zh_val and escape(en_val) == en_val
        assert not ZH_TEXT_OR_PUNCT.search(en_val), f'Chinese leaked in En.UPLOAD_REPORT_ITEM_KINDS[{kind!r}]'

    assert set(Zh.UPLOAD_REPORT_ORIGINS) == set(En.UPLOAD_REPORT_ORIGINS) == {'acknowledged', 'catalog'}
    for origin in Zh.UPLOAD_REPORT_ORIGINS:
        zh_val, en_val = Zh.UPLOAD_REPORT_ORIGINS[origin], En.UPLOAD_REPORT_ORIGINS[origin]
        assert zh_val.strip() and en_val.strip()
        assert escape(zh_val) == zh_val and escape(en_val) == en_val
        assert not ZH_TEXT_OR_PUNCT.search(en_val), f'Chinese leaked in En.UPLOAD_REPORT_ORIGINS[{origin!r}]'

    advisory_codes = _literal_values(SampleStatisticsAdvisoryCode)
    assert set(Zh.UPLOAD_REPORT_ADVISORY_CODES) == set(En.UPLOAD_REPORT_ADVISORY_CODES) == advisory_codes
    for code in advisory_codes:
        zh_val, en_val = Zh.UPLOAD_REPORT_ADVISORY_CODES[code], En.UPLOAD_REPORT_ADVISORY_CODES[code]
        assert zh_val.strip() and en_val.strip()
        assert escape(zh_val) == zh_val and escape(en_val) == en_val
        assert not ZH_TEXT_OR_PUNCT.search(en_val), f'Chinese leaked in En.UPLOAD_REPORT_ADVISORY_CODES[{code!r}]'


def test_all_failure_and_parse_upstream_calls_use_english_details_and_registered_keys():
    unregistered: list[str] = []
    chinese_details: list[str] = []

    for path in sorted(SRC_ROOT.rglob('*.py')):
        rel = path.relative_to(SRC_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=rel)

        def check_failure_call(call: ast.Call) -> None:
            code_expr = _call_arg(call, 1, 'code')
            detail_expr = _call_arg(call, 2, 'detail')
            key_expr = _call_arg(call, 3, 'message_key')

            for literal_detail in _string_literals(detail_expr):
                if ZH_CHAR.search(literal_detail):
                    chinese_details.append(f'{rel}:{call.lineno}: {literal_detail!r}')

            code_keys = _strict_static_keys(code_expr)
            assert code_keys, f'Dynamic Failure code in {rel}:{call.lineno}'
            explicit_keys: list[str] = []
            if key_expr is not None and not (isinstance(key_expr, ast.Constant) and key_expr.value is None):
                static_keys = _strict_static_keys(key_expr)
                assert static_keys, f'Dynamic Failure message_key in {rel}:{call.lineno}'
                explicit_keys = static_keys
            for key in (*code_keys, *explicit_keys):
                if (rel, key) in INTERNAL_FAILURE_WHITELIST:
                    continue
                if key not in Zh.ERRORS or key not in En.ERRORS:
                    unregistered.append(f'{rel}:{call.lineno}: {key!r}')

        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and _inherits_failure(node):
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Call) and _is_super_init(sub):
                        check_failure_call(sub)
            elif isinstance(node, ast.Call):
                fn = node.func
                name = fn.id if isinstance(fn, ast.Name) else fn.attr if isinstance(fn, ast.Attribute) else None
                if name == 'Failure':
                    check_failure_call(node)
                elif name == 'parse_upstream':
                    detail_expr = _call_arg(node, 2, 'detail')
                    for literal_detail in _string_literals(detail_expr):
                        if ZH_CHAR.search(literal_detail):
                            chinese_details.append(f'{rel}:{node.lineno}: parse_upstream {literal_detail!r}')

    assert not unregistered, 'Unregistered Failure keys:\n' + '\n'.join(unregistered)
    assert not chinese_details, 'Chinese detail strings in Failure/parse_upstream:\n' + '\n'.join(chinese_details)


def test_all_static_i18n_lookups_reference_registered_keys():
    unknown_keys: list[str] = []
    bad_placeholders: list[str] = []

    for path in sorted(SRC_ROOT.rglob('*.py')):
        rel = path.relative_to(SRC_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=rel)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = fn.id if isinstance(fn, ast.Name) else fn.attr if isinstance(fn, ast.Attribute) else None
            if name == 'text':
                key_expr = _call_arg(node, 1, 'key')
                for key in _string_literals(key_expr):
                    if key not in Zh.MESSAGES or key not in En.MESSAGES:
                        unknown_keys.append(f'{rel}:{node.lineno}: text({key!r})')
                        continue
                    expected = _placeholders(Zh.MESSAGES[key])
                    provided = {kw.arg for kw in node.keywords if kw.arg not in (None, 'language', 'key')}
                    has_kwargs = any(kw.arg is None for kw in node.keywords)
                    if not has_kwargs and provided != expected:
                        bad_placeholders.append(
                            f'{rel}:{node.lineno}: text({key!r}) expected {sorted(expected)}, got {sorted(provided)}'
                        )
            elif name == 'error_text':
                key_expr = _call_arg(node, 1, 'key')
                for key in _string_literals(key_expr):
                    if key not in Zh.ERRORS or key not in En.ERRORS:
                        unknown_keys.append(f'{rel}:{node.lineno}: error_text({key!r})')
                fallback_expr = _call_arg(node, 2, 'fallback_code')
                for fallback in _string_literals(fallback_expr):
                    if fallback not in Zh.ERRORS or fallback not in En.ERRORS:
                        unknown_keys.append(f'{rel}:{node.lineno}: error_text(..., fallback_code={fallback!r})')
            elif name == 'report_text':
                key_expr = _call_arg(node, 1, 'key')
                keys = _strict_static_keys(key_expr)
                assert keys, f'Dynamic or missing report_text key in {rel}:{node.lineno}'
                for key in keys:
                    if key not in Zh.UPLOAD_REPORTS or key not in En.UPLOAD_REPORTS:
                        unknown_keys.append(f'{rel}:{node.lineno}: report_text({key!r})')
                        continue
                    expected = _placeholders(Zh.UPLOAD_REPORTS[key])
                    provided = {kw.arg for kw in node.keywords if kw.arg not in (None, 'language', 'key')}
                    has_kwargs = any(kw.arg is None for kw in node.keywords)
                    if not has_kwargs and provided != expected:
                        bad_placeholders.append(
                            f'{rel}:{node.lineno}: report_text({key!r}) expected {sorted(expected)}, got {sorted(provided)}'
                        )
            elif name == 'report_status':
                scope_expr = _call_arg(node, 1, 'scope')
                scopes = _strict_static_keys(scope_expr)
                assert scopes, f'Dynamic or missing report_status scope in {rel}:{node.lineno}'
                status_expr = _call_arg(node, 2, 'status')
                static_statuses = _strict_static_keys(status_expr)
                for scope in scopes:
                    if scope not in Zh.UPLOAD_REPORT_STATUSES or scope not in En.UPLOAD_REPORT_STATUSES:
                        unknown_keys.append(f'{rel}:{node.lineno}: report_status({scope!r})')
                        continue
                    if static_statuses is not None:
                        for status in static_statuses:
                            if status not in Zh.UPLOAD_REPORT_STATUSES[scope] or status not in En.UPLOAD_REPORT_STATUSES[scope]:
                                unknown_keys.append(f'{rel}:{node.lineno}: report_status({scope!r}, {status!r})')

    assert not unknown_keys, 'Unknown i18n keys:\n' + '\n'.join(unknown_keys)
    assert not bad_placeholders, 'Placeholder mismatches:\n' + '\n'.join(bad_placeholders)


def test_service_layer_contains_no_hardcoded_chinese():
    hits: list[str] = []
    for path in sorted((SRC_ROOT / 'service').rglob('*.py')):
        rel = path.relative_to(SRC_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and ZH_TEXT_OR_PUNCT.search(node.value):
                hits.append(f'{rel}:{node.lineno}: {node.value!r}')
    assert not hits, 'Hardcoded Chinese text/punctuation in service/:\n' + '\n'.join(hits)


def test_catalog_helpers_preserve_contract_wording_and_fallbacks():
    assert '重试' in error_text('zh', 'model_unavailable')
    assert error_text('en', 'invalid_request') == 'The request fields are invalid.'
    assert 'typed object ID' in error_text('en', 'invalid_search_name_symbols')
    assert 'typed object ID' in error_text('en', 'invalid_search_name_numeric')
    assert 'new query' in error_text('en', 'source_changed')
    assert 'scope' in error_text('en', 'scope_changed').lower()
    assert error_text('zh', 'turn_in_progress_delete') != error_text('zh', 'turn_in_progress')
    assert error_text('zh', 'unknown_key', fallback_code='page_expired') == Zh.ERRORS['page_expired']
    assert error_text('en', 'unknown_key', fallback_code='also_unknown') == En.ERRORS['request_failed']
    assert entity_label('zh', 'part') == '元件'
    assert entity_label('en', 'part') == 'part'
    assert field_label('zh', 'part', 'relationships') == '关联背景'
    assert field_label('zh', 'context', 'relationships') == '关联元件'
    assert field_label('en', 'part', 'sequenceLength') == 'sequenceLength'
    assert nested_key_label('zh', 'sampleID') == '样本编号'
    assert nested_key_label('en', 'sampleID') == 'sampleID'
    assert condition_field_label('zh', 'Medium') == '培养基'
    assert condition_field_label('en', 'Medium') == 'Medium'
    assert text('zh', 'scope_unconfirmed') == '访问范围待核实'
    assert text('en', 'scope_unconfirmed') == 'Readable scope not confirmed'
    assert report_text('zh', 'batch.title') == '批量录入 QC'
    assert report_text('en', 'batch.title') == 'Batch Upload QC'
    assert report_status('zh', 'experiment', 'verified') == '上传并核验通过'
    assert report_status('en', 'experiment', 'verified') == 'Uploaded and verified'
    assert report_status('zh', 'batch_item', 'verified') == '登记并核验通过'
    assert report_item_kind('zh', 'context') == '遗传背景'
    assert report_item_kind('en', 'context') == 'Genetic context'
    assert report_origin('zh', 'acknowledged') == 'GPCS 登记响应'
    assert report_origin('en', 'acknowledged') == 'GPCS registration response'
    assert report_origin('zh', None) == '—'
    assert report_origin('en', 'unknown') == '—'
    assert report_advisory_label('zh', 'missing_contract_columns') == Zh.UPLOAD_REPORT_ADVISORY_CODES['missing_contract_columns']
    assert report_advisory_label('en', 'missing_contract_columns') == En.UPLOAD_REPORT_ADVISORY_CODES['missing_contract_columns']
    assert report_advisory_label('en', 'unregistered_code') == 'unregistered_code'


def test_upload_reports_render_bilingually():
    exp_receipt = Receipt(
        request_id='req-1',
        scope='demo-scope',
        operator='op-1',
        status='verified',
        target_label='demo',
        filename='exp.csv',
        source_sha256='a' * 64,
        payload_sha256='f' * 64,
        experiment_id=42,
        draft_version=2,
        changes=[DraftChange(field='author', before='A', after='B', source='manual')],
        expected=ExperimentData(
            name='Exp1',
            author='B',
            date='2026-01-01',
            methodID=3,
            globalEnvironment=[],
            references=[],
            records=[Measurement(
                ID='1_1',
                sampleID='S1',
                name='OD600',
                value=1.2,
                unit='AU',
                contextID=9,
                partIDs=[7],
                measure=Quantity(name='OD600', value=1.2, unit='AU'),
                environment=[],
            )],
        ),
        locations={'1_1': 'A:2'},
        issues=[UploadIssue(location='row:1', code='warn', detail='note')],
        exclusions=[ExcludedRecord(location='row:2', recordId='1_2', reason='qc')],
        sample_statistics_advisories=[SampleStatisticsAdvisory(
            code='missing_contract_columns',
            detail='Add ReplicateBasis, BiologicalReplicate, and SampleQC to enable default sample statistics.',
            missingFields=['ReplicateBasis', 'BiologicalReplicate', 'SampleQC'],
        )],
        objects={'part': {'pA': TargetObject(id=7, name='P1')}},
        linked_references=[
            LinkedReference(
                kind='method',
                alias=None,
                objectId=3,
                objectName='M1',
                requestId='r0',
                reportUrl='/assistant/upload/methods/receipts/00000000-0000-0000-0000-000000000001/report',
            ),
            LinkedReference(
                kind='part',
                alias='pA',
                objectId=7,
                objectName='P1',
                requestId='r1',
                reportUrl='/assistant/upload/parts/receipts/00000000-0000-0000-0000-000000000002/report',
            ),
        ],
    )
    zh_exp = render_report(exp_receipt, 'https://gpcs.example')
    en_exp = render_report(exp_receipt, 'https://gpcs.example', language='en')
    assert '<html lang="zh-CN">' in zh_exp and '实验录入 QC' in zh_exp and '上传并核验通过' in zh_exp and '回填依据' in zh_exp
    assert '<html lang="en">' in en_exp and 'Experiment Upload QC' in en_exp and 'Uploaded and verified' in en_exp and 'Backfill references' in en_exp
    assert not ZH_TEXT_OR_PUNCT.search(en_exp)

    part_fields = PartFields(name='P1', functionality='promoter', note='n')
    part_receipt = PartReceipt(
        request_id='req-2',
        draft_id='draft-2',
        version=1,
        status='verified',
        target_label='demo',
        entered_fields=part_fields,
        fields=part_fields,
        source=PartSource(fileName='p1.gb', size=10, sha256='b' * 64, matchedLabel=None),
        frozen=FrozenPart(suffixes=['.gb'], spec=[], formal=PartInput(metadata=[])),
        object_id=7,
        origin='acknowledged',
    )
    zh_part = render_part_report(part_receipt, 'https://gpcs.example')
    en_part = render_part_report(part_receipt, 'https://gpcs.example', language='en')
    assert '<html lang="zh-CN">' in zh_part and '元件录入 QC' in zh_part and '元件已登记并核验' in zh_part
    assert '<html lang="en">' in en_part and 'Part Upload QC' in en_part and 'Part registered and verified' in en_part
    assert not ZH_TEXT_OR_PUNCT.search(en_part)

    ctx_fields = ContextFields(name='C1', host='E. coli', contextType='Plasmid')
    ctx_receipt = ContextReceipt(
        request_id='req-3',
        draft_id='draft-3',
        version=1,
        status='verified',
        target_label='demo',
        entered_fields=ctx_fields,
        fields=ctx_fields,
        source=ContextSource(fileName='c1.gb', size=12, sha256='c' * 64),
        frozen=FrozenContext(suffixes=['.gb'], default_suffix='.gb', spec=[], formal=ContextInput(metadata=[])),
        object_id=9,
    )
    zh_ctx = render_context_report(ctx_receipt, 'https://gpcs.example')
    en_ctx = render_context_report(ctx_receipt, 'https://gpcs.example', language='en')
    assert '<html lang="zh-CN">' in zh_ctx and '遗传背景录入 QC' in zh_ctx and '未提供目标原件下载' in zh_ctx
    assert '<html lang="en">' in en_ctx and 'Genetic Context Upload QC' in en_ctx
    assert not ZH_TEXT_OR_PUNCT.search(en_ctx)

    method_fields = MethodFields(name='M1', author='Alice', date='2026-01-01',
                                 operations=[MethodStep(name='Step 1', description='Run')])
    method_receipt = MethodReceipt(
        request_id='req-4',
        draft_id='draft-4',
        version=1,
        status='verified',
        target_label='demo',
        source=method_fields,
        fields=method_fields,
        frozen=FrozenMethod(
            spec=[],
            formal=MethodInput(metadata=[], operations=[MethodStep(name='Step 1', description='Run')]),
        ),
        object_id=11,
        origin='catalog',
    )
    zh_method = render_method_report(method_receipt, 'https://gpcs.example')
    en_method = render_method_report(method_receipt, 'https://gpcs.example', language='en')
    assert '<html lang="zh-CN">' in zh_method and '方法录入 QC' in zh_method and '方法已登记并核验' in zh_method
    assert '<html lang="en">' in en_method and 'Method Upload QC' in en_method and 'Method registered and verified' in en_method
    assert not ZH_TEXT_OR_PUNCT.search(en_method)

    batch_result = BatchResult(
        batchId='batch-1',
        version=2,
        status='complete',
        targetLabel='demo',
        files=[BatchFile(fileId='f1', name='exp.csv', size=20, sha256='d' * 64)],
        items=[BatchItem(
            itemId='i1',
            kind='experiment',
            name='Exp1',
            status='verified',
            objectId=42,
            fileId='f1',
            reportUrl=f'{UPLOAD_ROOT}/00000000-0000-0000-0000-000000000003/report',
        )],
    )
    preview = BatchPreview(
        name='Exp1',
        author='Alice',
        date='2026-01-01',
        measurementCount=1,
        sourceId=99,
        sourceIdLocation='meta:1',
        rows=[BatchPreviewRow(
            recordId='1_1',
            sampleId='S1',
            location='A2',
            name='OD600',
            value=1.2,
            unit='AU',
            context=BatchPreviewReference(itemId='c1', name='C1', objectId=9),
            parts=[BatchPreviewReference(itemId='p1', name='P1', objectId=7)],
        )],
        sampleStatisticsAdvisories=[SampleStatisticsAdvisory(
            code='custom_metric_unmarked',
            detail='Declare StrengthMetrics or MetricRole if this metric is a strength readout.',
        )],
    )
    zh_batch = _render_report(batch_result, preview)
    en_batch = _render_report(batch_result, preview, language='en')
    assert '<html lang="zh-CN">' in zh_batch and '批量录入 QC' in zh_batch and '查看回执与核验范围' in zh_batch and '样本统计就绪提示' in zh_batch
    assert '<html lang="en">' in en_batch and 'Batch Upload QC' in en_batch and 'View receipt and verification scope' in en_batch and 'Sample statistics readiness advisories' in en_batch
    assert not ZH_TEXT_OR_PUNCT.search(en_batch)
