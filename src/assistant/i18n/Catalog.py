"""Unified bilingual rendering helpers for user-facing messages, errors, and labels."""

from typing import Literal

from assistant.i18n import En, Zh

Language = Literal['zh', 'en']
ReportScope = Literal['batch', 'batch_item', 'experiment', 'part', 'context', 'method']
SUPPORTED_LANGUAGES: tuple[Language, ...] = ('zh', 'en')
LANGUAGE_PROMPT_NAMES: dict[Language, str] = {'zh': 'Chinese', 'en': 'English'}

_CATALOGS = {'zh': Zh, 'en': En}


def text(language: Language, key: str, **values: object) -> str:
    return _CATALOGS[language].MESSAGES[key].format(**values)


def error_text(language: Language, key: str, *, fallback_code: str | None = None) -> str:
    errors = _CATALOGS[language].ERRORS
    if key in errors:
        return errors[key]
    if fallback_code is not None and fallback_code in errors:
        return errors[fallback_code]
    return errors['request_failed']


def entity_label(language: Language, kind: str) -> str:
    return _CATALOGS[language].ENTITY_LABELS.get(kind, kind)


def field_label(language: Language, kind: str, field: str) -> str:
    return _CATALOGS[language].OBJECT_FIELD_LABELS.get(kind, {}).get(field, field)


def nested_key_label(language: Language, key: str) -> str:
    return _CATALOGS[language].NESTED_LABELS.get(key, key)


def condition_field_label(language: Language, field: str) -> str:
    return _CATALOGS[language].CONDITION_FIELD_LABELS.get(field, field)


def report_text(language: Language, key: str, **values: object) -> str:
    return _CATALOGS[language].UPLOAD_REPORTS[key].format(**values)


def report_status(language: Language, scope: ReportScope, status: str) -> str:
    return _CATALOGS[language].UPLOAD_REPORT_STATUSES[scope][status]


def report_item_kind(language: Language, kind: str) -> str:
    return _CATALOGS[language].UPLOAD_REPORT_ITEM_KINDS[kind]


def report_origin(language: Language, origin: str | None) -> str:
    if origin is None:
        return '—'
    return _CATALOGS[language].UPLOAD_REPORT_ORIGINS.get(origin, '—')


def report_advisory_label(language: Language, code: str) -> str:
    return _CATALOGS[language].UPLOAD_REPORT_ADVISORY_CODES.get(code, code)
