"""Read a bounded CSV or the Measurements sheet of a bounded XLSX."""

import csv
from contextlib import closing
from io import BytesIO, StringIO
from re import fullmatch
from zipfile import BadZipFile, ZipFile

from defusedxml.ElementTree import parse
from defusedxml.common import DefusedXmlException
from openpyxl import load_workbook
from openpyxl.utils.cell import coordinate_to_tuple
from openpyxl.utils.exceptions import InvalidFileException
from xml.etree.ElementTree import ParseError


class TableError(ValueError):
    pass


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


def _collect(rows, max_rows: int, max_columns: int) -> list[list[str]]:
    collected = []
    for row in rows:
        if len(collected) >= max_rows + 1 or len(row) > max_columns:
            raise TableError('The table exceeds the configured row or column limit.')
        collected.append(list(row))
    return collected


def _read_workbook(data: bytes, max_rows: int, max_columns: int, max_unpacked_bytes: int) -> list[list[str]]:
    with ZipFile(BytesIO(data)) as archive:
        entries = archive.infolist()
        if len(entries) > 512 or len({entry.filename for entry in entries}) != len(entries):
            raise TableError('The workbook contains too many or duplicate ZIP entries.')
        if sum(entry.file_size for entry in entries) > max_unpacked_bytes:
            raise TableError('The workbook exceeds the unpacked size limit.')
        sheets = [entry for entry in entries if fullmatch(r'xl/worksheets/sheet[0-9]+\.xml', entry.filename)]
        if len(sheets) != 1:
            raise TableError('The workbook must contain only the Measurements sheet.')
        worksheet_path = sheets[0].filename
        with archive.open(worksheet_path) as xml:
            page = parse(xml)
        last_row = 0
        for row in page.iterfind('.//{*}sheetData/{*}row'):
            row_number = int(row.get('r', '0'))
            if not last_row < row_number <= max_rows + 1:
                raise TableError('The workbook exceeds the configured row limit.')
            last_row = row_number
            last_column = 0
            for cell in row.findall('{*}c'):
                address = cell.get('r', '')
                y, x = coordinate_to_tuple(address)
                if y != row_number or not last_column < x <= max_columns:
                    raise TableError(f'Measurements!{address} exceeds the configured table limits.')
                last_column = x
                if cell.find('{*}f') is not None and not cell.findtext('{*}v'):
                    raise TableError(f'Measurements!{address} has no saved formula value.')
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
        if not last_row:
            return []
        sheet.reset_dimensions()
        rows = []
        for row in sheet.iter_rows(max_row=last_row, max_col=max_columns):
            values = ['' if cell.value is None else str(cell.value) for cell in row]
            while values and values[-1] == '':
                values.pop()
            rows.append(values)
        return rows
