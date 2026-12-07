"""Static dependency guardrails enforcing acyclic package boundaries."""

import ast
from pathlib import Path
import sys

SRC_ROOT = Path(__file__).resolve().parents[1] / 'src'
ASSISTANT_ROOT = SRC_ROOT / 'assistant'
STDLIB_NAMES = set(sys.stdlib_module_names) | {'__future__'}


def _module_name(path: Path) -> str:
    rel = path.relative_to(SRC_ROOT).with_suffix('')
    parts = list(rel.parts)
    if parts[-1] == '__init__':
        parts.pop()
    return '.'.join(parts)


def _package_parts(path: Path) -> list[str]:
    rel = path.relative_to(SRC_ROOT).with_suffix('')
    parts = list(rel.parts)
    return parts[:-1]


def _imported_targets(path: Path) -> list[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding='utf-8'), filename=path.as_posix())
    pkg = _package_parts(path)
    targets: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                targets.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                keep = len(pkg) - (node.level - 1)
                base_parts = pkg[:keep] if keep > 0 else []
                if node.module:
                    base_parts = [*base_parts, *node.module.split('.')]
                base = '.'.join(base_parts)
            else:
                base = node.module or ''
            if base:
                targets.append((node.lineno, base))
            for alias in node.names:
                if alias.name == '*':
                    continue
                targets.append((node.lineno, f'{base}.{alias.name}' if base else alias.name))
    return targets


def _matches_prefix(target: str, prefix: str) -> bool:
    return target == prefix or target.startswith(prefix + '.')


def _iter_package_files(package_rel: str) -> list[Path]:
    files = sorted((ASSISTANT_ROOT / package_rel).rglob('*.py'))
    assert files, f'No Python files found under {package_rel}'
    return files


def _assert_forbidden(package_rel: str, forbidden: tuple[str, ...], *, exclude: frozenset[str] = frozenset()) -> None:
    violations: list[str] = []
    for path in _iter_package_files(package_rel):
        if path.name in exclude:
            continue
        module = _module_name(path)
        for line, target in _imported_targets(path):
            if any(_matches_prefix(target, prefix) for prefix in forbidden):
                violations.append(f'{module}:{line} imports forbidden {target}')
    assert not violations, '\n'.join(violations)


def _assert_file_forbidden(file_rel: str, forbidden: tuple[str, ...]) -> None:
    path = ASSISTANT_ROOT / file_rel
    assert path.is_file(), f'Expected Python module at {file_rel}'
    module = _module_name(path)
    violations = [
        f'{module}:{line} imports forbidden {target}'
        for line, target in _imported_targets(path)
        if any(_matches_prefix(target, prefix) for prefix in forbidden)
    ]
    assert not violations, '\n'.join(violations)


def _assert_whitelist(package_rel: str, allowed_assistant_prefixes: tuple[str, ...]) -> None:
    violations: list[str] = []
    for path in _iter_package_files(package_rel):
        module = _module_name(path)
        for line, target in _imported_targets(path):
            top = target.split('.', 1)[0]
            if top in STDLIB_NAMES:
                continue
            if any(_matches_prefix(target, prefix) for prefix in allowed_assistant_prefixes):
                continue
            violations.append(f'{module}:{line} imports disallowed {target}')
    assert not violations, '\n'.join(violations)


def test_domain_depends_only_on_stdlib_and_domain():
    _assert_whitelist('domain', ('assistant.domain',))


def test_i18n_depends_only_on_stdlib_domain_and_i18n():
    _assert_whitelist('i18n', ('assistant.i18n', 'assistant.domain'))


def test_contracts_do_not_depend_on_outer_layers():
    _assert_forbidden(
        'contracts',
        ('assistant.application', 'assistant.infrastructure', 'assistant.service', 'assistant.i18n'),
    )


def test_infrastructure_does_not_depend_on_application_service_or_i18n():
    _assert_forbidden(
        'infrastructure',
        ('assistant.application', 'assistant.service', 'assistant.i18n'),
    )


def test_query_does_not_depend_on_conversation_or_qa():
    _assert_forbidden(
        'application/query',
        ('assistant.application.conversation', 'assistant.application.qa'),
    )


def test_conversation_does_not_depend_on_qa():
    _assert_forbidden(
        'application/conversation',
        ('assistant.application.qa',),
    )


def test_upload_does_not_depend_on_qa_or_query():
    _assert_forbidden(
        'application/upload',
        ('assistant.application.qa', 'assistant.application.query'),
    )


def test_no_legacy_agent_package_imports_in_src():
    _assert_forbidden('.', ('assistant.application.agent',))


def test_qa_internal_dependency_boundaries():
    _assert_forbidden(
        'application/qa',
        (
            'assistant.application.qa.Assistant',
            'assistant.application.qa.TargetResolution',
            'assistant.application.qa.Continuation',
        ),
        exclude=frozenset({'Assistant.py'}),
    )
    _assert_file_forbidden(
        'application/qa/Continuation.py',
        ('assistant.application.qa.Planning', 'assistant.application.qa.AgentLoop'),
    )


def test_v2_lean_orchestrator_does_not_import_legacy_regex_modules():
    legacy_modules = (
        'assistant.application.qa.Planning',
        'assistant.application.qa.PlanRepair',
        'assistant.application.qa.Validation',
        'assistant.application.qa.AssociationIntent',
        'assistant.application.qa.ConditionFields',
        'assistant.application.qa.ConditionOperands',
        'assistant.application.qa.RecordResume',
        'assistant.application.qa.RecordProjection',
        'assistant.application.qa.QueryIntent',
        'assistant.application.qa.Followups',
    )
    for rel in (
        'application/qa/PromptBuilder.py',
        'application/qa/TaskMerger.py',
        'application/qa/ActionGuard.py',
        'application/qa/AgentLoop.py',
    ):
        _assert_file_forbidden(rel, legacy_modules)
    _assert_file_forbidden(
        'application/qa/Planning.py',
        (
            'assistant.application.qa.AgentLoop',
            'assistant.application.qa.ActionGuard',
            'assistant.application.qa.TaskMerger',
            'assistant.application.qa.PromptBuilder',
        ),
    )
