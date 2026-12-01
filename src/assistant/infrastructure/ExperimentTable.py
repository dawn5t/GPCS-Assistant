"""Read bounded CSV and XLSX tables without evaluating workbooks."""

import csv
from contextlib import closing
from io import BytesIO, StringIO
from re import fullmatch, search
from zipfile import BadZipFile, ZipFile

from defusedxml.ElementTree import parse
from defusedxml.common import DefusedXmlException
from openpyxl import load_workbook
from openpyxl.utils.cell import coordinate_to_tuple
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.xml.constants import SHEET_MAIN_NS
from xml.etree.ElementTree import ParseError


class TableError(ValueError):
    def __init__(self, detail: str, location: str = 'File'):
        super().__init__(detail)
        self.location = location


def read_table(filename: str, data: bytes, max_rows: int, max_columns: int,
               max_unpacked_bytes: int) -> tuple[str, list[list[str]]]:
    try:
        if filename.lower().endswith('.csv'):
            reader = csv.reader(StringIO(data.decode('utf-8-sig'), newline=''), strict=True)
            return 'CSV', _collect(reader, max_rows, max_columns)
        if filename.lower().endswith('.xlsx'):
            return 'Measurements', _read_workbook(data, max_rows, max_columns, max_unpacked_bytes)
    except (UnicodeError, csv.Error, BadZipFile, InvalidFileException, KeyError,
            ValueError, OSError, SyntaxError, ParseError, DefusedXmlException) as exc:
        if isinstance(exc, TableError):
            raise
        raise TableError('Cannot read the selected file as a valid CSV or XLSX.') from exc
    raise TableError('Choose a UTF-8 CSV or a Measurements XLSX.')


def read_table_sheets(filename: str, data: bytes, max_rows: int, max_columns: int,
                      max_unpacked_bytes: int) -> dict[str, list[tuple[int, list[str]]]]:
    """Return each sheet's rows with original line or row numbers."""
    try:
        if filename.lower().endswith('.csv'):
            reader = csv.reader(StringIO(data.decode('utf-8-sig'), newline=''), strict=True)
            rows: list[tuple[int, list[str]]] = []
            start = 1
            for values in reader:
                if len(rows) >= max_rows or len(values) > max_columns:
                    raise TableError('The table exceeds the configured row or column limit.', f'CSV!{start}')
                rows.append((start, values))
                start = reader.line_num + 1
            return {'CSV': rows}
        if filename.lower().endswith('.xlsx'):
            return _read_workbook_sheets(data, max_rows, max_columns, max_unpacked_bytes)
    except TableError:
        raise
    except (UnicodeError, csv.Error, BadZipFile, InvalidFileException, KeyError, IndexError, TypeError,
            ValueError, OSError, SyntaxError, ParseError, DefusedXmlException, RuntimeError, OverflowError) as exc:
        raise TableError('Cannot read the selected file as a valid CSV or XLSX.') from exc
    raise TableError('Choose a UTF-8 CSV or XLSX.')


def _collect(rows, max_rows: int, max_columns: int) -> list[list[str]]:
    collected = []
    for row in rows:
        if len(collected) >= max_rows + 1 or len(row) > max_columns:
            raise TableError('The table exceeds the configured row or column limit.')
        collected.append(list(row))
    return collected


def _read_workbook(data: bytes, max_rows: int, max_columns: int, max_unpacked_bytes: int) -> list[list[str]]:
    with ZipFile(BytesIO(data)) as archive:
        sheets = _worksheet_members(archive, max_unpacked_bytes)
        if len(sheets) != 1:
            raise TableError('The workbook must contain only the Measurements sheet.')
        worksheet_path = next(iter(sheets))
        last_row, width = _worksheet_extent(archive, worksheet_path, 'Measurements', max_rows + 1, max_columns)
    with closing(load_workbook(BytesIO(data), read_only=True, data_only=True, keep_links=False)) as workbook:
        if 'Measurements' not in workbook:
            raise TableError('The workbook needs a Measurements sheet.')
        if len(workbook.sheetnames) != 1:
            raise TableError('The workbook must contain only the Measurements sheet.')
        sheet = workbook['Measurements']
        # In read-only mode openpyxl resolves the workbook relationships to
        # this member. Require it to be the same one checked above.
        if getattr(sheet, '_worksheet_path', None) != worksheet_path:
            raise TableError('The workbook uses an unsupported worksheet layout.')
        return _worksheet_rows(sheet, last_row, width)


def _read_workbook_sheets(data: bytes, max_rows: int, max_columns: int,
                          max_unpacked_bytes: int) -> dict[str, list[tuple[int, list[str]]]]:
    with ZipFile(BytesIO(data)) as archive:
        paths = _worksheet_members(archive, max_unpacked_bytes)
        with closing(load_workbook(BytesIO(data), read_only=True, data_only=True, keep_links=False)) as workbook:
            extents: dict[str, tuple[int, int]] = {}
            for name in workbook.sheetnames:
                path = getattr(workbook[name], '_worksheet_path', None)
                if path not in paths:
                    raise TableError('The workbook uses an unsupported worksheet layout.', name)
                paths.remove(path)
                height, width = _worksheet_extent(archive, path, name, max_rows, max_columns)
                extents[name] = (height, width)
                max_rows -= height
            if paths:
                raise TableError('The workbook uses an unsupported worksheet layout.')
            return {
                name: list(enumerate(_worksheet_rows(workbook[name], height, width), start=1))
                for name, (height, width) in extents.items()
            }


def _worksheet_members(archive: ZipFile, max_unpacked_bytes: int) -> set[str]:
    entries = archive.infolist()
    if len(entries) > 512 or len({entry.filename for entry in entries}) != len(entries):
        raise TableError('The workbook contains too many or duplicate ZIP entries.')
    if sum(entry.file_size for entry in entries) > max_unpacked_bytes:
        raise TableError('The workbook exceeds the unpacked size limit.')
    return {entry.filename for entry in entries if fullmatch(r'xl/worksheets/sheet[0-9]+\.xml', entry.filename)}


def _worksheet_extent(archive: ZipFile, path: str, name: str, max_rows: int, max_columns: int) -> tuple[int, int]:
    with archive.open(path) as xml:
        page = parse(xml)
    last_row = 0
    width = 0
    # Match all rows read by openpyxl even if they are outside sheetData.
    for row in page.iterfind(f'.//{{{SHEET_MAIN_NS}}}row'):
        row_number = int(row.get('r', '0'))
        if not last_row < row_number <= max_rows:
            raise TableError('The workbook exceeds the configured row limit.', f'{name}!{row_number}')
        last_row = row_number
        last_column = 0
        for cell in row.findall(f'{{{SHEET_MAIN_NS}}}c'):
            address = cell.get('r', '')
            location = f'{name}!{address}'
            if not fullmatch(r'[A-Z]{1,3}[1-9][0-9]{0,6}', address):
                raise TableError(f'{location} is not a valid cell address.', location)
            y, x = coordinate_to_tuple(address)
            if y != row_number or not last_column < x <= max_columns:
                raise TableError(f'{location} exceeds the configured table limits.', location)
            last_column = x
            if cell.find('{*}f') is not None and not cell.findtext('{*}v'):
                raise TableError(f'{location} has no saved formula value.', location)
        width = max(width, last_column)
    return last_row, width


def _worksheet_rows(sheet, height: int, width: int) -> list[list[str]]:
    if not width:
        return [[] for _ in range(height)]
    sheet.reset_dimensions()
    rows: list[list[str]] = []
    for row in sheet.iter_rows(max_row=height, max_col=width, values_only=True):
        values = ['' if value is None else str(value) for value in row]
        while values and values[-1] == '':
            values.pop()
        rows.append(values)
    return rows
