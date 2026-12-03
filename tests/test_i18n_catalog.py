"""Guardrails for bilingual i18n catalogs and language-free Failure construction."""

import ast
from pathlib import Path
import re
from string import Formatter

from assistant.domain.Entities import PUBLIC_OBJECT_FIELDS, TARGET_KINDS
from assistant.i18n import En, Zh
from assistant.i18n.Catalog import (
    LANGUAGE_PROMPT_NAMES,
    SUPPORTED_LANGUAGES,
    condition_field_label,
    entity_label,
    error_text,
    field_label,
    nested_key_label,
    text,
)

SRC_ROOT = Path(__file__).resolve().parents[1] / 'src' / 'assistant'
ZH_CHAR = re.compile(r'[\u4e00-\u9fff]')
INTERNAL_FAILURE_WHITELIST: set[tuple[str, str]] = {
    ('infrastructure/History.py', 'history_full'),
}


def _placeholders(template: str) -> set[str]:
    return {field for _, field, _, _ in Formatter().parse(template) if field is not None}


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

            code_keys = _string_literals(code_expr)
            assert code_keys, f'Dynamic Failure code in {rel}:{call.lineno}'
            for key in (*code_keys, *_string_literals(key_expr)):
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
            if name == 'text' and len(node.args) >= 2:
                for key in _string_literals(node.args[1]):
                    if key not in Zh.MESSAGES or key not in En.MESSAGES:
                        unknown_keys.append(f'{rel}:{node.lineno}: text({key!r})')
                        continue
                    expected = _placeholders(Zh.MESSAGES[key])
                    provided = {kw.arg for kw in node.keywords if kw.arg is not None}
                    has_kwargs = any(kw.arg is None for kw in node.keywords)
                    if not has_kwargs and provided != expected:
                        bad_placeholders.append(
                            f'{rel}:{node.lineno}: text({key!r}) expected {sorted(expected)}, got {sorted(provided)}'
                        )
            elif name == 'error_text' and len(node.args) >= 2:
                for key in _string_literals(node.args[1]):
                    if key not in Zh.ERRORS or key not in En.ERRORS:
                        unknown_keys.append(f'{rel}:{node.lineno}: error_text({key!r})')

    assert not unknown_keys, 'Unknown i18n keys:\n' + '\n'.join(unknown_keys)
    assert not bad_placeholders, 'Placeholder mismatches:\n' + '\n'.join(bad_placeholders)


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
