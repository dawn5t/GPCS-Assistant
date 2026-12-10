"""Prepare the fixed experiment layout and its independent readback fields."""

import csv
import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from io import StringIO

from assistant.contracts.DraftReferences import MissingReference, ReferenceKind
from assistant.contracts.Upload import (
    ExcludedRecord, ExperimentData, Measurement, Quantity, SampleStatisticsAdvisory,
    TargetObject, UploadIssue, UploadProfile,
)
from assistant.infrastructure.ExperimentTable import TableError, read_table


IDENTIFIER = re.compile(r'[A-Za-z_][A-Za-z0-9_.-]{0,99}')
POSITIVE_INT = re.compile(r'[1-9][0-9]{0,18}')
CORE_NULL_TEXT = {'None', 'none'}
NUMERIC = re.compile(r'([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?)(?:\s+(.+))?')

ROW_ONLY_CONTRACT_COLUMNS = frozenset({
    'BiologicalReplicate', 'TargetPartID', 'QCReason', 'ReplicateGroup', 'BiologicalReplicateGroup',
})
GLOBAL_ONLY_CONTRACT_COLUMNS = frozenset({'StrengthMetrics'})
TEXT_CONTRACT_COLUMNS = frozenset({
    'SampleQC', 'ReplicateBasis', 'StrengthMetrics', 'QCReason',
    'ReplicateGroup', 'BiologicalReplicateGroup', 'SampleStatisticsContract',
    'ReplicateType', 'MetricRole', 'NormalizationStatus', 'NormalizationScope',
    'ReferenceSampleIDs', 'BackgroundSampleIDs',
})
VALID_REPLICATE_BASES = frozenset({'biological', 'technical', 'parallel_wells', 'repeated_sampling'})
DEFAULT_STRENGTH_METRICS = frozenset({'RPU', 'RRU', 'RTU'})
GENERIC_ROLE_CONDITIONS = frozenset({
    'SampleStatisticsContract', 'ReplicateBasis', 'ReplicateType',
    'BiologicalReplicate', 'ReplicateGroup', 'BiologicalReplicateGroup',
    'SampleQC', 'QCReason', 'StrengthMetrics', 'MetricRole', 'TargetPartID',
    'NormalizationStatus', 'NormalizationScope',
    'ReferenceSampleIDs', 'BackgroundSampleIDs',
    'ReferenceMedian', 'BackgroundMedian', 'ReferenceMinusBackground',
    'ReferenceNReleased', 'BackgroundNReleased',
})


@dataclass(frozen=True)
class PreparedExperiment:
    csv: bytes
    expected: ExperimentData | None
    issues: list[UploadIssue]
    exclusions: list[ExcludedRecord]
    locations: dict[str, str]
    objects: dict[str, dict[str, TargetObject]]
    missing_references: list[MissingReference] = field(default_factory=list)
    sample_statistics_advisories: list[SampleStatisticsAdvisory] = field(default_factory=list)


def _has_control_chars(value: str) -> bool:
    return any(ch in value for ch in ('\t', '\r', '\n'))


def _is_literal_none(value: str) -> bool:
    return value.strip().casefold() == 'none'


def _validate_contract_profile(sheet: str, positions: dict[str, int], profile: UploadProfile) -> list[UploadIssue]:
    issues: list[UploadIssue] = []

    def header_issue(column: str, detail: str) -> None:
        issues.append(UploadIssue(location=f'{sheet}!{positions[column] + 1}:1',
                                  code='invalid_contract_column', detail=detail))

    for col, unit in profile.globalConditions.items():
        if col in ROW_ONLY_CONTRACT_COLUMNS:
            header_issue(col, f'{col} must be configured in recordConditions rather than globalConditions.')
        elif col in TEXT_CONTRACT_COLUMNS and unit is not None:
            header_issue(col, f'{col} must be configured with unit null (text without unit).')

    for col, unit in profile.recordConditions.items():
        if col in GLOBAL_ONLY_CONTRACT_COLUMNS:
            header_issue(col, f'{col} must be configured in globalConditions rather than recordConditions.')
        elif col == 'BiologicalReplicate' and unit != '':
            header_issue(col, 'BiologicalReplicate must be configured with an empty unit ("").')
        elif col == 'TargetPartID' and unit not in ('', None):
            header_issue(col, 'TargetPartID must be configured with an empty unit ("") or null.')
        elif col in TEXT_CONTRACT_COLUMNS and unit is not None:
            header_issue(col, f'{col} must be configured with unit null (text without unit).')
    return issues


def _parse_sample_ids(value: object) -> tuple[str, ...]:
    if not isinstance(value, str) or not value.strip() or _is_literal_none(value):
        return ()
    items = [item.strip() for item in value.split(';')]
    if '' in items or any(_is_literal_none(item) for item in items) or len(set(items)) != len(items):
        return ()
    return tuple(sorted(items))


def _parse_contract_condition(name: str, raw_value: str, unit: str | None) -> tuple[Quantity, str]:
    if _has_control_chars(raw_value):
        raise ValueError('Control characters are not allowed in contract columns.')
    text = raw_value.strip()
    if name == 'BiologicalReplicate':
        quantity, formatted = _quantity(name, raw_value, '')
        if type(quantity.value) is not int or quantity.value <= 0:
            raise ValueError('BiologicalReplicate must be a positive integer without units.')
        return quantity, formatted
    if name == 'SampleQC':
        if not text or _is_literal_none(text):
            raise ValueError('Invalid SampleQC value.')
        if text in ('pass', 'exclude', 'fail'):
            return Quantity(name=name, unit='', value=text), text
        if text.startswith('exclude:'):
            suffix = text[8:].strip()
            if suffix and not _is_literal_none(suffix):
                return Quantity(name=name, unit='', value=text), text
        raise ValueError('SampleQC must be pass, exclude, fail, or exclude:<reason> in lowercase.')
    if name == 'QCReason':
        if text == '':
            return Quantity(name=name, unit='', value=''), ''
        if _is_literal_none(text) or not text[0].isalpha():
            raise ValueError('QCReason must be empty or start with a letter.')
        return Quantity(name=name, unit='', value=text), text
    if name == 'ReplicateBasis':
        if text not in VALID_REPLICATE_BASES:
            raise ValueError('ReplicateBasis must be biological, technical, parallel_wells, or repeated_sampling.')
        return Quantity(name=name, unit='', value=text), text
    if name == 'StrengthMetrics':
        if not text or _is_literal_none(text) or not text[0].isalpha():
            raise ValueError('StrengthMetrics must list semicolon-separated metric names.')
        items = [item.strip() for item in text.split(';')]
        if not items or '' in items or any(_is_literal_none(item) for item in items) or len(set(items)) != len(items):
            raise ValueError('StrengthMetrics contains empty or repeated metric names.')
        return Quantity(name=name, unit='', value=text), text
    if name in ('ReplicateGroup', 'BiologicalReplicateGroup'):
        if not text or _is_literal_none(text) or not text[0].isalpha():
            raise ValueError(f'{name} must be a non-empty text label starting with a letter.')
        return Quantity(name=name, unit='', value=text), text
    if name == 'SampleStatisticsContract':
        if text != 'gpcs-sample-v1':
            raise ValueError('SampleStatisticsContract must be gpcs-sample-v1.')
        return Quantity(name=name, unit='', value=text), text
    return _quantity(name, raw_value, unit)


def _compute_advisories(
    profile: UploadProfile,
    records: list[Measurement],
    global_environment: list[Quantity],
) -> list[SampleStatisticsAdvisory]:
    advisories: list[SampleStatisticsAdvisory] = []
    all_conditions = set(profile.recordConditions) | set(profile.globalConditions)
    is_flowqc = any(
        item.name == 'DataSource' and item.value == 'FlowQC_RPU processed workbooks' and item.unit == ''
        for item in global_environment
    ) or any(
        item.name == 'DataSource' and item.value == 'FlowQC_RPU processed workbooks' and item.unit == ''
        for record in records
        for item in record.environment
    )

    if not is_flowqc:
        missing: list[str] = []
        if 'ReplicateBasis' not in all_conditions and 'ReplicateType' not in all_conditions:
            missing.append('ReplicateBasis')
        if 'BiologicalReplicate' not in profile.recordConditions:
            missing.append('BiologicalReplicate')
        if 'SampleQC' not in all_conditions:
            missing.append('SampleQC')
        if missing:
            advisories.append(SampleStatisticsAdvisory(
                code='missing_contract_columns',
                missingFields=missing,
                detail=(
                    'Missing generic sample statistics contract columns '
                    f'({", ".join(missing)}). Measurements will be stored as source records only.'
                ),
            ))

    if 'ReplicateBasis' in all_conditions:
        global_map = {item.name: item.value for item in global_environment}
        has_non_bio = False
        if 'ReplicateBasis' in global_map and global_map['ReplicateBasis'] != 'biological':
            has_non_bio = True
        else:
            for record in records:
                for item in record.environment:
                    if item.name == 'ReplicateBasis' and item.value != 'biological':
                        has_non_bio = True
                        break
                if has_non_bio:
                    break
        if has_non_bio:
            advisories.append(SampleStatisticsAdvisory(
                code='non_biological_replicate_basis',
                detail='ReplicateBasis is not biological; measurements will remain source records without sample means.',
            ))

    if any(len(record.partIDs) > 1 for record in records) and 'TargetPartID' not in profile.recordConditions:
        advisories.append(SampleStatisticsAdvisory(
            code='multipart_without_target_part',
            missingFields=['TargetPartID'],
            detail='Multi-part constructs without TargetPartID remain combined_parts and will not produce single-part sample means.',
        ))

    if not is_flowqc and 'StrengthMetrics' not in all_conditions and 'MetricRole' not in all_conditions:
        has_standard_strength = any(
            (name in DEFAULT_STRENGTH_METRICS and unit in ('', name))
            or (name in ('Strength', 'strength') and unit in DEFAULT_STRENGTH_METRICS)
            for name, unit in profile.measures.items()
        )
        if not has_standard_strength:
            advisories.append(SampleStatisticsAdvisory(
                code='custom_metric_unmarked',
                missingFields=['StrengthMetrics'],
                detail='Configured measurements are not default RPU/RRU/RTU strength metrics; declare StrengthMetrics in globalConditions to enable sample means.',
            ))
    return advisories


def prepare_experiment(filename: str, data: bytes, profile: UploadProfile,
                       max_rows: int, max_unpacked_bytes: int = 16 * 1024 * 1024,
                       *, placeholder_part_ids: frozenset[int] = frozenset()) -> PreparedExperiment:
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
    contract_profile_issues = _validate_contract_profile(sheet, positions, profile)
    if contract_profile_issues:
        return PreparedExperiment(b'', None, contract_profile_issues, exclusions, locations, objects)

    records: list[Measurement] = []
    global_environment: list[Quantity] | None = None
    used_ids: set[str] = set()
    output = StringIO(newline='')
    writer = csv.DictWriter(output, profile.columns[:-1], lineterminator='\n')
    writer.writeheader()
    bio_rows: list[tuple[int, str, int, list[int], int | None, list[Quantity], list[Quantity]]] = []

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
        row_part_aliases: dict[str, TargetObject] = {}
        unresolved_part_aliases: set[str] = set()
        non_empty_part_cells = 0
        for field in profile.partColumns:
            alias = raw[field]
            if alias == '':
                raw[field] = 'None'
                continue
            non_empty_part_cells += 1
            part = profile.parts.get(alias)
            if part is None:
                add_issue(field, 'unknown_part', f'Unmapped Part: {alias}')
                unresolved_part_aliases.add(alias)
                if qc == 'include':
                    missing.setdefault(('part', alias), []).append(location(field))
                continue
            objects['part'][alias] = part
            row_part_aliases[alias] = part
            part_ids.add(part.id)
            raw[field] = str(part.id)

        quantities: dict[str, Quantity] = {}
        for field, unit in profile.measures.items():
            try:
                quantity, raw[field] = _quantity(field, raw[field], unit)
                quantities[field] = quantity
            except ValueError:
                add_issue(field, 'invalid_value', 'Missing, invalid, or incompatible with the configured unit.')

        for columns in (profile.recordConditions, profile.globalConditions):
            for field, unit in columns.items():
                if field == 'TargetPartID':
                    raw_target = raw[field]
                    if _has_control_chars(raw_target):
                        add_issue(field, 'invalid_target_part_id', 'Control characters are not allowed in TargetPartID.')
                        continue
                    text = raw_target.strip()
                    if text == '':
                        if (len(part_ids) == 0 and not unresolved_part_aliases) or (
                            non_empty_part_cells == 1
                            and (len(part_ids) == 1 or len(unresolved_part_aliases) == 1)
                        ):
                            quantities[field] = Quantity(name=field, unit='', value='')
                            raw[field] = ''
                        else:
                            add_issue(field, 'invalid_target_part_id',
                                      'Specify the target part alias or positive ID for a multi-part construct.')
                    elif _is_literal_none(text):
                        add_issue(field, 'invalid_target_part_id', 'TargetPartID cannot be None.')
                    elif text in unresolved_part_aliases:
                        continue
                    elif text in row_part_aliases:
                        resolved_id = row_part_aliases[text].id
                        quantities[field] = Quantity(name=field, unit='', value=resolved_id)
                        raw[field] = str(resolved_id)
                    elif POSITIVE_INT.fullmatch(text):
                        numeric_id = int(text)
                        if numeric_id in placeholder_part_ids:
                            add_issue(field, 'invalid_target_part_id',
                                      'Use the part alias rather than a temporary placeholder ID for a new part in this batch.')
                        elif numeric_id in part_ids:
                            quantities[field] = Quantity(name=field, unit='', value=numeric_id)
                            raw[field] = str(numeric_id)
                        else:
                            add_issue(field, 'invalid_target_part_id',
                                      'TargetPartID must match one of the parts listed in this row.')
                    else:
                        add_issue(field, 'invalid_target_part_id',
                                  'TargetPartID must match a part alias or positive ID listed in this row.')
                    continue
                try:
                    quantity, raw[field] = _parse_contract_condition(field, raw[field], unit)
                    quantities[field] = quantity
                except ValueError as exc:
                    add_issue(field, 'invalid_value', str(exc) or 'Missing, invalid, or incompatible with the configured unit.')

        if ('SampleQC' in quantities and quantities['SampleQC'].value == 'pass'
                and 'QCReason' in quantities and quantities['QCReason'].value != ''):
            add_issue('QCReason', 'conflicting_sample_qc', 'QCReason must be empty when SampleQC is pass.')
        if ('ReplicateGroup' in quantities and 'BiologicalReplicateGroup' in quantities
                and quantities['ReplicateGroup'].value != quantities['BiologicalReplicateGroup'].value):
            add_issue('BiologicalReplicateGroup', 'invalid_value',
                      'ReplicateGroup and BiologicalReplicateGroup must match on the same row.')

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
        target_part_val = quantities['TargetPartID'].value if 'TargetPartID' in quantities else None
        target_part_id = target_part_val if type(target_part_val) is int else None
        bio_rows.append((row_number, raw['Sample'], context.id, sorted(part_ids), target_part_id, environment, current_environment))
        for ordinal, field in enumerate(profile.measures, start=1):
            identity = f'{raw["ID"]}_{ordinal}'
            measurement = quantities[field]
            locations[identity] = f'{sheet}!{positions[field] + 1}:{row_number}'
            records.append(Measurement(ID=identity, sampleID=raw['Sample'], contextID=context.id,
                                       partIDs=sorted(part_ids), name=field, value=measurement.value,
                                       unit=measurement.unit, measure=measurement, environment=environment))
        writer.writerow(raw)

    # Core-aligned biological replicate group uniqueness check (includes SampleQC=exclude:* rows).
    has_bio_contract_cols = (
        'BiologicalReplicate' in profile.recordConditions
        and ('SampleQC' in profile.recordConditions or 'SampleQC' in profile.globalConditions)
    )
    if has_bio_contract_cols and bio_rows:
        seen_samples: dict[tuple, dict[str, int]] = defaultdict(dict)
        seen_reps: dict[tuple, dict[int, int]] = defaultdict(dict)
        reported_cells: set[tuple[int, str]] = set()
        for row_number, sample_id, context_id, sorted_parts, target_part_id, record_env, global_env in bio_rows:
            effective_map = {item.name: item for item in global_env}
            for item in record_env:
                effective_map[item.name] = item
            basis_item = effective_map.get('ReplicateBasis')
            if basis_item is None or basis_item.value != 'biological':
                continue
            comparable = tuple(sorted(
                (item.name, type(item.value).__name__, item.value, item.unit)
                for item in effective_map.values()
                if item.name not in GENERIC_ROLE_CONDITIONS
                and item.value is not None
                and not (isinstance(item.value, str) and not item.value.strip())
            ))
            rep_group_item = effective_map.get('ReplicateGroup') or effective_map.get('BiologicalReplicateGroup')
            rep_group = rep_group_item.value if rep_group_item is not None else None
            norm_scope_item = effective_map.get('NormalizationScope')
            norm_scope = norm_scope_item.value if norm_scope_item is not None else None
            ref_ids = _parse_sample_ids(effective_map['ReferenceSampleIDs'].value) if 'ReferenceSampleIDs' in effective_map else ()
            bg_ids = _parse_sample_ids(effective_map['BackgroundSampleIDs'].value) if 'BackgroundSampleIDs' in effective_map else ()
            normalized_sample = sample_id.strip()
            rep_item = effective_map.get('BiologicalReplicate')
            rep_num = rep_item.value if rep_item is not None and type(rep_item.value) is int else None
            for metric_name, metric_unit in profile.measures.items():
                group_key = (
                    context_id, tuple(sorted_parts), target_part_id,
                    metric_name, metric_unit, comparable,
                    rep_group, norm_scope, ref_ids, bg_ids,
                )
                if normalized_sample in seen_samples[group_key]:
                    if (row_number, 'Sample') not in reported_cells:
                        reported_cells.add((row_number, 'Sample'))
                        issues.append(UploadIssue(
                            location=f'{sheet}!{positions["Sample"] + 1}:{row_number}',
                            code='duplicate_sample_in_group',
                            detail=f'Sample {normalized_sample} is repeated within the same biological replicate group.',
                        ))
                else:
                    seen_samples[group_key][normalized_sample] = row_number
                if rep_num is not None:
                    if rep_num in seen_reps[group_key]:
                        if (row_number, 'BiologicalReplicate') not in reported_cells:
                            reported_cells.add((row_number, 'BiologicalReplicate'))
                            issues.append(UploadIssue(
                                location=f'{sheet}!{positions["BiologicalReplicate"] + 1}:{row_number}',
                                code='duplicate_biological_replicate',
                                detail=f'BiologicalReplicate {rep_num} is repeated within the same biological replicate group.',
                            ))
                    else:
                        seen_reps[group_key][rep_num] = row_number

    advisories = _compute_advisories(profile, records, global_environment or []) if records else []
    if not issues and not records:
        issues.append(UploadIssue(location=sheet, code='empty_dataset', detail='No records are included.'))
    if issues:
        return PreparedExperiment(b'', None, issues, exclusions, locations, objects, [
            MissingReference(kind=kind, alias=alias, locations=sources) for (kind, alias), sources in missing.items()
        ], advisories)
    expected = ExperimentData(name=profile.name, date=profile.date.isoformat(), author=profile.author,
                              methodID=profile.method.id, globalEnvironment=global_environment or [],
                              records=records, references=[])
    return PreparedExperiment(output.getvalue().encode('utf-8'), expected, issues, exclusions, locations, objects,
                              sample_statistics_advisories=advisories)


def _quantity(name: str, value: str, unit: str | None) -> tuple[Quantity, str]:
    text = value.strip()
    if unit is None:
        if not text or _is_literal_none(text) or not text[0].isalpha():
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
