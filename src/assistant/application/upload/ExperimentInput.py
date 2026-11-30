"""Prepare the fixed experiment layout and its independent readback fields."""

import csv
import math
import re
from dataclasses import dataclass, field
from decimal import Decimal
from io import StringIO

from assistant.contracts.DraftReferences import MissingReference, ReferenceKind
from assistant.contracts.Upload import (
    ExcludedRecord, ExperimentData, Measurement, Quantity, TargetObject, UploadIssue, UploadProfile,
)
from assistant.infrastructure.ExperimentTable import TableError, read_table


IDENTIFIER = re.compile(r'[A-Za-z_][A-Za-z0-9_.-]{0,99}')
CORE_NULL_TEXT = {'None', 'none'}
NUMERIC = re.compile(r'([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?)(?:\s+(.+))?')


@dataclass(frozen=True)
class PreparedExperiment:
    csv: bytes
    expected: ExperimentData | None
    issues: list[UploadIssue]
    exclusions: list[ExcludedRecord]
    locations: dict[str, str]
    objects: dict[str, dict[str, TargetObject]]
    missing_references: list[MissingReference] = field(default_factory=list)


def prepare_experiment(filename: str, data: bytes, profile: UploadProfile,
                       max_rows: int, max_unpacked_bytes: int = 16 * 1024 * 1024) -> PreparedExperiment:
    issues: list[UploadIssue] = []
    exclusions: list[ExcludedRecord] = []
    locations: dict[str, str] = {}
    objects: dict[str, dict[str, TargetObject]] = {'part': {}, 'context': {}, 'method': {'method': profile.method}}
    missing: dict[tuple[ReferenceKind, str], list[str]] = {}
    try:
        sheet, table = read_table(filename, data, max_rows, len(profile.columns), max_unpacked_bytes)
    except TableError as exc:
        return PreparedExperiment(b'', None, [UploadIssue(location='File', code='invalid_file', detail=str(exc))],
                                  exclusions, locations, objects)
    header = table[0] if table else []
    if len(header) != len(profile.columns) or set(header) != set(profile.columns):
        issues.append(UploadIssue(location=f'{sheet}!1', code='invalid_header',
                                  detail='Expected these columns, once each: ' + ', '.join(profile.columns)))
        return PreparedExperiment(b'', None, issues, exclusions, locations, objects)

    positions = {name: offset for offset, name in enumerate(header)}
    records: list[Measurement] = []
    global_environment: list[Quantity] | None = None
    used_ids: set[str] = set()
    output = StringIO(newline='')
    writer = csv.DictWriter(output, profile.columns[:-1], lineterminator='\n')
    writer.writeheader()
    for row_number, cells in enumerate(table[1:], start=2):
        if not cells or all(not cell.strip() for cell in cells):
            continue
        if sheet == 'Measurements':
            cells.extend([''] * (len(header) - len(cells)))
        if len(cells) != len(header):
            issues.append(UploadIssue(location=f'{sheet}!{row_number}', code='invalid_row',
                                      detail='Column count differs from the header.'))
            continue
        raw = dict(zip(header, cells, strict=True))
        issue_count = len(issues)

        def location(column: str) -> str:
            return f'{sheet}!{positions[column] + 1}:{row_number}'

        def add_issue(column: str, code: str, detail: str) -> None:
            issues.append(UploadIssue(location=location(column), code=code, detail=detail))

        qc = raw.pop('SourceQC')
        if qc.startswith('exclude:') and qc[8:].strip():
            exclusions.append(ExcludedRecord(location=f'{sheet}!{positions["SourceQC"] + 1}:{row_number}',
                                             recordId=raw['ID'], reason=qc[8:].strip()))
            continue
        if qc != 'include':
            add_issue('SourceQC', 'invalid_source_qc', 'Use include or exclude:<reason>.')
        for field in ('ID', 'Sample'):
            if not IDENTIFIER.fullmatch(raw[field]) or raw[field] in CORE_NULL_TEXT:
                add_issue(field, 'invalid_identifier', 'Use a stable text ID starting with a letter or underscore.')
        if raw['ID'] in used_ids:
            add_issue('ID', 'duplicate_record_id', 'Record ID is repeated.')
        used_ids.add(raw['ID'])

        context = profile.contexts.get(raw['Context'])
        if context is None:
            add_issue('Context', 'unknown_context', f'Unmapped context: {raw["Context"]}')
            if qc == 'include' and raw['Context']:
                missing.setdefault(('context', raw['Context']), []).append(location('Context'))
        else:
            objects['context'][raw['Context']] = context
            raw['Context'] = str(context.id)
        part_ids: set[int] = set()
        for field in profile.partColumns:
            if raw[field] == '':
                raw[field] = 'None'
                continue
            part = profile.parts.get(raw[field])
            if part is None:
                add_issue(field, 'unknown_part', f'Unmapped Part: {raw[field]}')
                if qc == 'include':
                    missing.setdefault(('part', raw[field]), []).append(location(field))
                continue
            objects['part'][raw[field]] = part
            part_ids.add(part.id)
            raw[field] = str(part.id)

        quantities: dict[str, Quantity] = {}
        for columns in (profile.measures, profile.recordConditions, profile.globalConditions):
            for field, unit in columns.items():
                try:
                    quantity, raw[field] = _quantity(field, raw[field], unit)
                    quantities[field] = quantity
                except ValueError:
                    add_issue(field, 'invalid_value', 'Missing, invalid, or incompatible with the configured unit.')
        if len(issues) != issue_count or context is None:
            continue
        current_environment = [quantities[field] for field in profile.globalConditions]
        if global_environment is None:
            global_environment = current_environment
        elif current_environment != global_environment:
            for prior, current in zip(global_environment, current_environment, strict=True):
                if prior != current:
                    add_issue(current.name, 'global_condition_changed', 'Global condition varies across included rows.')
            continue
        environment = [quantities[field] for field in profile.recordConditions]
        for ordinal, field in enumerate(profile.measures, start=1):
            identity = f'{raw["ID"]}_{ordinal}'
            measurement = quantities[field]
            locations[identity] = f'{sheet}!{positions[field] + 1}:{row_number}'
            records.append(Measurement(ID=identity, sampleID=raw['Sample'], contextID=context.id,
                                       partIDs=sorted(part_ids), name=field, value=measurement.value,
                                       unit=measurement.unit, measure=measurement, environment=environment))
        writer.writerow(raw)

    if not issues and not records:
        issues.append(UploadIssue(location=sheet, code='empty_dataset', detail='No records are included.'))
    if issues:
        return PreparedExperiment(b'', None, issues, exclusions, locations, objects, [
            MissingReference(kind=kind, alias=alias, locations=sources) for (kind, alias), sources in missing.items()
        ])
    expected = ExperimentData(name=profile.name, date=profile.date.isoformat(), author=profile.author,
                              methodID=profile.method.id, globalEnvironment=global_environment or [],
                              records=records, references=[])
    return PreparedExperiment(output.getvalue().encode('utf-8'), expected, issues, exclusions, locations, objects)


def _quantity(name: str, value: str, unit: str | None) -> tuple[Quantity, str]:
    text = value.strip()
    if unit is None:
        if not text or text in CORE_NULL_TEXT or not text[0].isalpha():
            raise ValueError('Unsupported text value.')
        return Quantity(name=name, unit='', value=text), text
    match = NUMERIC.fullmatch(text)
    if not match or match[2] not in (None, unit) or len(match[1]) > 64:
        raise ValueError('Unsupported numeric value or unit.')
    number = Decimal(match[1])
    if number and not -100 <= number.adjusted() <= 100:
        raise ValueError('Unsupported numerical magnitude.')
    if number == number.to_integral_value():
        result = int(number)
        if abs(result) > 2**53 - 1:
            raise ValueError('Integer exceeds the supported range.')
    else:
        result = float(number)
        if not math.isfinite(result) or Decimal(str(result)) != number:
            raise ValueError('Numerical precision cannot be preserved.')
    number_text = str(result) if type(result) is int else format(Decimal(str(result)), 'f')
    return Quantity(name=name, unit=unit, value=result), f'{number_text} {unit}'.rstrip()
