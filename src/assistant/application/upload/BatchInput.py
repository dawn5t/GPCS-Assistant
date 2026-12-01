"""Resolve source fields and locations for the batch upload workflow."""

import csv
import re
from dataclasses import dataclass, field
from datetime import date
from io import StringIO

from assistant.application.upload.BatchMethodInput import BatchMethod, read_batch_method
from assistant.contracts.Upload import UploadIssue, UploadProfile
from assistant.infrastructure.ExperimentTable import TableError, read_table_sheets


# Preambles and wider source sheets are allowed before normalization to the configured profile.
SOURCE_EXTRA_ROWS = 64
SOURCE_MAX_COLUMNS = 256
REPEATED_HEADING = re.compile(r'(.+?)\s*\[([A-Za-z0-9_-]{1,32})\]')
UNIT_HEADING = re.compile(r'(.+?)\s+\(([^()]+)\)')
POSITIVE_NUMBER = re.compile(r'[1-9][0-9]{0,18}')
METADATA_KEYS = {
    'experiment': 'name', 'experiment name': 'name', 'name': 'name', '实验': 'name', '实验名称': 'name',
    'author': 'author', '作者': 'author', 'date': 'date', '日期': 'date', '实验日期': 'date',
    'method id': 'method_id', 'methodid': 'method_id', '方法编号': 'method_id',
    'experiment id': 'source_id', 'experimentid': 'source_id', '实验编号': 'source_id',
    'reference': 'citation', 'references': 'citation', 'reference id': 'citation', 'referenceid': 'citation',
    'citation': 'citation', 'citations': 'citation', '引用': 'citation', '文献引用': 'citation', '参考文献': 'citation',
}
METHOD_NOTE_KEYS = {
    'method': 'name', 'method name': 'name', '方法': 'name', '方法名称': 'name',
    'method author': 'author', '方法作者': 'author',
    'method date': 'date', '方法日期': 'date',
}


@dataclass
class BatchMetadata:
    name: str | None = None
    author: str | None = None
    date: str | None = None
    method_id: int | None = None
    source_id: int | None = None
    locations: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ContextHint:
    name: str
    host: str | None = None
    context_type: str | None = None
    file_name: str | None = None
    location: str = ''


@dataclass(frozen=True)
class PartHint:
    alias: str
    file_name: str
    location: str


@dataclass(frozen=True)
class BatchNote:
    metadata: BatchMetadata
    contexts: list[ContextHint]
    parts: list[PartHint]
    issues: list[UploadIssue]
    method_name: str | None = None
    method_author: str | None = None
    method_date: str | None = None
    method_locations: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class BatchTable:
    csv: bytes
    metadata: BatchMetadata
    contexts: list[ContextHint]
    locations: dict[str, str]
    headings: list[str]
    issues: list[UploadIssue]


def read_batch_note(note: str) -> BatchNote:
    metadata = BatchMetadata()
    method = BatchMetadata()
    contexts: list[ContextHint] = []
    parts: list[PartHint] = []
    issues: list[UploadIssue] = []
    for number, line in enumerate(note.splitlines(), start=1):
        match = re.fullmatch(r'\s*(?:[-*]\s+)?([^:：]+)[:：]\s*(.*?)\s*', line)
        if not match:
            continue
        key, body = match.groups()
        key = key.strip().casefold()
        location = f'Note:{number}'
        if key in METADATA_KEYS:
            _set_metadata(metadata, METADATA_KEYS[key], body, location, issues)
        elif key in METHOD_NOTE_KEYS:
            _set_metadata(method, METHOD_NOTE_KEYS[key], body, location, issues)
        elif key in {'context', '遗传背景'}:
            _append_context([value.strip() for value in body.split('|')], location, contexts, issues)
        elif key in {'part', '元件'}:
            values = [value.strip() for value in body.split('|')]
            if len(values) != 2 or not all(values):
                issues.append(UploadIssue(location=location, code='invalid_part_binding',
                                          detail='Use a part alias and file name separated by |.'))
            else:
                parts.append(PartHint(*values, location))
    return BatchNote(metadata, contexts, parts, issues, method.name, method.author, method.date, method.locations)


def read_batch_table(filename: str, content: bytes, profile: UploadProfile, max_rows: int,
                     max_unpacked_bytes: int, *, column_map: dict[str, str] | None = None) -> BatchTable:
    """Normalize row layout without resolving the aliases or changing source values."""
    metadata = BatchMetadata()
    contexts: list[ContextHint] = []
    locations: dict[str, str] = {}
    headings: dict[str, None] = {}
    issues: list[UploadIssue] = []
    output = StringIO(newline='')
    writer = csv.writer(output, lineterminator='\n')
    writer.writerow(profile.columns)
    count = 0
    found_header = False
    seen_ids: dict[str, str] = {}
    is_csv = filename.lower().endswith('.csv')
    try:
        sheets = read_table_sheets(filename, content, max_rows + SOURCE_EXTRA_ROWS,
                                   SOURCE_MAX_COLUMNS, max_unpacked_bytes)
    except TableError as exc:
        sheets = {}
        issues.append(UploadIssue(location=exc.location, code='invalid_file', detail=str(exc)))

    for sheet, rows in sheets.items():
        populated = [(number, cells) for number, cells in rows if any(cell.strip() for cell in cells)]
        if not populated:
            continue
        if sheet.casefold() in {'context', 'contexts', '遗传背景'}:
            contexts.extend(_read_context_sheet(sheet, populated, issues))
            continue
        metadata_sheet = sheet.casefold() in {'metadata', 'experiment metadata', '元数据', '实验信息'}
        remaining = iter(populated)
        for header_row, cells in remaining:
            if _read_preamble(sheet, header_row, cells, metadata, contexts, issues, date_cell=not is_csv):
                continue
            if metadata_sheet:
                if [cell.strip().casefold() for cell in cells] != ['key', 'value']:
                    issues.append(UploadIssue(location=f'{sheet}!{header_row}', code='unknown_metadata',
                                              detail='Use a recognized metadata field and its value.'))
                continue
            break
        else:
            continue
        found_header = True
        header = [cell.strip() for cell in cells]
        headings.update(dict.fromkeys(h for h in header if h))
        maps = _column_layout(sheet, header_row, header, profile, column_map or {}, issues)
        if not maps:
            continue
        for column, offset in enumerate(maps[0][1], start=1):
            locations.setdefault(f'CSV!{column}:1', f'{sheet}!{offset + 1}:{header_row}')
        for row_number, row in remaining:
            if len(row) > len(header) or (is_csv and len(row) != len(header)):
                issues.append(UploadIssue(location=f'{sheet}!{row_number}', code='invalid_row',
                                          detail='Column count differs from the header.'))
                continue
            for repeat, offsets, derived_id in maps:
                count += 1
                if count > max_rows:
                    issues.append(UploadIssue(location=f'{sheet}!{row_number}', code='row_limit',
                                              detail='Expanded records exceed the configured row limit.'))
                    return BatchTable(b'', metadata, contexts, locations, list(headings), issues)
                values = [row[offset] if offset < len(row) else '' for offset in offsets]
                for column in range(3, 3 + len(profile.partColumns)):
                    if values[column] in ('None', 'none'):
                        values[column] = ''
                if repeat and derived_id and values[0]:
                    values[0] = f'{values[0]}_{repeat}'
                prior = seen_ids.get(values[0])
                identity_location = f'{sheet}!{offsets[0] + 1}:{row_number}'
                if values[0] and values[-1] == 'include':
                    if prior:
                        issues.append(UploadIssue(location=identity_location, code='duplicate_record_id',
                                                  detail=f'Record ID is also present at {prior}.'))
                    else:
                        seen_ids[values[0]] = identity_location
                writer.writerow(values)
                for column, offset in enumerate(offsets, start=1):
                    locations[f'CSV!{column}:{count + 1}'] = f'{sheet}!{offset + 1}:{row_number}'

    if not issues and not count:
        label = 'No source records were found.' if found_header else 'No measurement header was found.'
        issues.append(UploadIssue(location='File', code='empty_dataset', detail=label))
    return BatchTable(output.getvalue().encode('utf-8') if not issues else b'',
                      metadata, contexts, locations, list(headings), issues)


def _read_preamble(sheet: str, row: int, cells: list[str], metadata: BatchMetadata,
                   contexts: list[ContextHint], issues: list[UploadIssue], *, date_cell: bool) -> bool:
    first = cells[0].strip().lstrip('#').strip()
    labeled = re.fullmatch(r'([^:：]+)[:：](.*)', first)
    key, inline = labeled.groups() if labeled else (first, '')
    normalized = key.strip().casefold()
    if normalized in METADATA_KEYS and (labeled or len(cells) <= 2):
        values = [inline] if labeled else cells[1:]
        if len(cells) > 2 or (labeled and any(cell.strip() for cell in cells[1:])):
            issues.append(UploadIssue(location=f'{sheet}!1:{row}', code='invalid_metadata',
                                      detail='Use a single value for each metadata field.'))
        else:
            location = f'{sheet}!{1 if labeled else 2}:{row}'
            _set_metadata(metadata, METADATA_KEYS[normalized], values[0].strip() if values else '', location, issues,
                          date_cell=date_cell)
        return True
    if normalized in {'context', '遗传背景'} and (labeled or 2 <= len(cells) <= 5):
        if labeled and any(cell.strip() for cell in cells[1:]):
            issues.append(UploadIssue(location=f'{sheet}!1:{row}', code='invalid_context',
                                      detail='Put all values in the labeled cell or use one column per value.'))
            return True
        values = [value.strip() for value in inline.split('|')] if labeled else [c.strip() for c in cells[1:]]
        _append_context(values, f'{sheet}!1:{row}', contexts, issues)
        return True
    return False


def _set_metadata(metadata: BatchMetadata, key: str, value: str, location: str,
                  issues: list[UploadIssue], *, date_cell: bool = False) -> None:
    if key == 'citation':
        if value:
            issues.append(UploadIssue(location=location, code='experiment_citation_unsupported',
                                      detail='Use the Web experiment upload page to register a dataset with a citation.'))
        return
    if not value:
        issues.append(UploadIssue(location=location, code='missing_metadata', detail=f'Enter a value for {key}.'))
        return
    parsed: int | str = value
    try:
        if key in {'source_id', 'method_id'}:
            if not POSITIVE_NUMBER.fullmatch(value):
                raise ValueError
            parsed = int(value)
            if parsed > 2**63 - 1:
                raise ValueError
        elif key == 'date':
            text = value.removesuffix(' 00:00:00').removesuffix('T00:00:00') if date_cell else value
            if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', text):
                raise ValueError
            parsed = date.fromisoformat(text).isoformat()
    except ValueError:
        issues.append(UploadIssue(location=location, code='invalid_metadata', detail=f'Invalid value for {key}.'))
        return
    if key in metadata.locations:
        previous = getattr(metadata, key)
        if previous != parsed:
            issues.append(UploadIssue(location=location, code='conflicting_metadata',
                                      detail=f'{key} differs from the value at {metadata.locations[key]}.'))
        return
    match key:
        case 'name':
            metadata.name = value
        case 'author':
            metadata.author = value
        case 'date':
            metadata.date = str(parsed)
        case 'method_id':
            metadata.method_id = int(parsed)
        case 'source_id':
            metadata.source_id = int(parsed)
    metadata.locations[key] = location


def _read_context_sheet(sheet: str, rows: list[tuple[int, list[str]]],
                        issues: list[UploadIssue]) -> list[ContextHint]:
    result: list[ContextHint] = []
    fields = {'name': 'Name', 'context': 'Name', 'host': 'Host', 'contexttype': 'ContextType', 'type': 'ContextType',
              'file': 'File', 'filename': 'File', '名称': 'Name', '宿主': 'Host', '类型': 'ContextType', '文件': 'File'}
    header_row, header = rows[0]
    positions: dict[str, int] = {}
    for index, heading in enumerate(header):
        target = fields.get(heading.strip().casefold())
        if not target or target in positions:
            issues.append(UploadIssue(location=f'{sheet}!{index + 1}:{header_row}', code='invalid_context_header',
                                      detail='Use one column each for Name, Host, ContextType and File.'))
            return result
        positions[target] = index
    if 'Name' not in positions:
        issues.append(UploadIssue(location=f'{sheet}!{header_row}', code='invalid_context_header',
                                  detail='Include the Name column.'))
        return result
    for number, cells in rows[1:]:
        if len(cells) > len(header):
            issues.append(UploadIssue(location=f'{sheet}!{number}', code='invalid_context',
                                      detail='Context row has more values than the header.'))
            continue
        values = [cells[positions[name]].strip() if name in positions and positions[name] < len(cells) else ''
                  for name in ('Name', 'Host', 'ContextType', 'File')]
        _append_context(values, f'{sheet}!{positions["Name"] + 1}:{number}', result, issues)
    return result


def _append_context(values: list[str], location: str, result: list[ContextHint],
                    issues: list[UploadIssue]) -> None:
    if not values or not values[0] or len(values) > 4:
        issues.append(UploadIssue(location=location, code='invalid_context',
                                  detail='Use Name, Host, ContextType and the optional file name.'))
        return
    name, host, context_type, file_name = (values + [''] * (4 - len(values)))
    result.append(ContextHint(name, host or None, context_type or None, file_name or None, location))


def _column_layout(sheet: str, row: int, headings: list[str], profile: UploadProfile, column_map: dict[str, str],
                   issues: list[UploadIssue]) -> list[tuple[str, list[int], bool]]:
    issue_count = len(issues)
    exact = set(profile.columns)
    known: dict[str, str | None] = {}
    for heading in profile.columns:
        key = heading.casefold()
        known[key] = heading if key not in known else None
    units = profile.measures | profile.recordConditions | profile.globalConditions
    shared: dict[str, int] = {}
    repeats: dict[str, dict[str, int]] = {}
    for offset, original in enumerate(headings):
        location = f'{sheet}!{offset + 1}:{row}'
        heading = column_map.get(location, column_map.get(original, original))
        canonical, repeat, unit = _heading_parts(heading, exact, known)
        if not canonical:
            issues.append(UploadIssue(location=location, code='unknown_column',
                                      detail=f'Cannot map source column {original!r} to the experiment format.'))
            continue
        _, _, source_unit = _heading_parts(original, exact, known)
        if any(value is not None and units.get(canonical) != value for value in (unit, source_unit)):
            issues.append(UploadIssue(location=location, code='incompatible_unit',
                                      detail=f'The declared unit for {canonical} differs from the configured unit.'))
        group = repeats.setdefault(repeat, {}) if repeat else shared
        if canonical in group:
            issues.append(UploadIssue(location=location, code='ambiguous_column',
                                      detail=f'{canonical} has more than one source in the same record.'))
        else:
            group[canonical] = offset

    location = f'{sheet}!{row}'
    repeated_columns = {column for group in repeats.values() for column in group}
    if repeated_columns & shared.keys():
        issues.append(UploadIssue(location=location, code='ambiguous_column',
                                  detail='A column cannot have both shared and repeated sources.'))
    if repeats and profile.measures.keys() & shared.keys():
        issues.append(UploadIssue(location=location, code='ambiguous_readout',
                                  detail='Identify the readout source for every repeated record.'))
    if 'Context' in repeated_columns and 'ID' in shared:
        issues.append(UploadIssue(location=location, code='ambiguous_context',
                                  detail='Provide an explicit record ID for every repeated background.'))
    layout: list[tuple[str, list[int], bool]] = []
    for repeat, group in (repeats or {'': {}}).items():
        columns = shared | group
        missing = [column for column in profile.columns if column not in columns]
        if missing:
            suffix = f' for repeat {repeat}' if repeat else ''
            issues.append(UploadIssue(location=location, code='missing_columns',
                                      detail=f'Use the missing columns{suffix} ({", ".join(missing)}).'))
        else:
            layout.append((repeat, [columns[column] for column in profile.columns], 'ID' in shared))
    return layout if len(issues) == issue_count else []


def _heading_parts(heading: str, exact: set[str], known: dict[str, str | None]) -> tuple[str | None, str, str | None]:
    if heading in exact:
        return heading, '', None
    repeated = REPEATED_HEADING.fullmatch(heading)
    base, repeat = repeated.groups() if repeated else (heading, '')
    if base in exact or known.get(base.casefold()):
        return base if base in exact else known[base.casefold()], repeat, None
    declared = UNIT_HEADING.fullmatch(base)
    if not declared:
        return None, repeat, None
    name, unit = declared.groups()
    return name if name in exact else known.get(name.casefold()), repeat, unit
