import csv
from io import BytesIO, StringIO

from openpyxl import Workbook

from assistant.application.upload.ExperimentInput import prepare_experiment
from assistant.contracts.Upload import UploadProfile


def profile():
    return UploadProfile.model_validate({
        'key': 'test-run', 'targetLabel': 'Test', 'name': 'Test run', 'date': '2026-11-30',
        'author': 'Test', 'method': {'id': 2, 'name': 'Method'},
        'contexts': {'Background': {'id': 3, 'name': 'Background'}},
        'parts': {'Alias': {'id': 4, 'name': 'Part name'}}, 'partColumns': ['Part'],
        'measures': {'Signal': 'AU'}, 'recordConditions': {}, 'globalConditions': {'Time': 'h'},
    })


HEADER = ['ID', 'Sample', 'Context', 'Part', 'Signal', 'Time', 'SourceQC']
ROWS = [
    ['REC-A', 'SAMPLE-A', 'Background', 'Alias', 0, '5 h', 'include'],
    ['REC-B', 'SAMPLE-A', 'Background', 'Alias', '-2.5 AU', '5 h', 'include'],
    ['REC-C', 'SAMPLE-B', 'Background', 'Alias', '', '5 h', 'exclude:missing'],
]


def source_bytes(rows):
    data = StringIO()
    csv.writer(data).writerows([HEADER, *rows])
    return data.getvalue().encode()


def test_csv_and_xlsx_have_the_same_canonical_output_and_source_audit():
    workbook = Workbook()
    workbook.active.title = 'Measurements'
    for row in [HEADER, *ROWS]:
        workbook.active.append(row)
    xlsx = BytesIO()
    workbook.save(xlsx)
    first = prepare_experiment('test.csv', source_bytes(ROWS), profile(), 10)
    second = prepare_experiment('test.xlsx', xlsx.getvalue(), profile(), 10)
    assert first.issues == second.issues == []
    assert first.csv == second.csv
    assert list(csv.DictReader(StringIO(first.csv.decode()))) == [
        {'ID': 'REC-A', 'Sample': 'SAMPLE-A', 'Context': '3', 'Part': '4', 'Signal': '0 AU', 'Time': '5 h'},
        {'ID': 'REC-B', 'Sample': 'SAMPLE-A', 'Context': '3', 'Part': '4', 'Signal': '-2.5 AU', 'Time': '5 h'},
    ]
    assert [(record.ID, record.sampleID, record.value) for record in first.expected.records] == [
        ('REC-A_1', 'SAMPLE-A', 0), ('REC-B_1', 'SAMPLE-A', -2.5),
    ]
    assert [(item.location, item.reason) for item in second.exclusions] == [('Measurements!7:4', 'missing')]


def test_ambiguous_ids_and_changing_global_conditions_block_preflight():
    rows = [
        ['001', 'SAMPLE-A', 'Background', 'Alias', 0, '5 h', 'include'],
        ['1', 'SAMPLE-A', 'Background', 'Alias', 1, '7 h', 'include'],
    ]
    result = prepare_experiment('test.csv', source_bytes(rows), profile(), 10)
    assert not result.csv
    assert [(issue.location, issue.code) for issue in result.issues] == [
        ('CSV!1:2', 'invalid_identifier'), ('CSV!1:3', 'invalid_identifier'),
    ]
    rows[0][0], rows[1][0] = 'REC-A', 'REC-B'
    result = prepare_experiment('test.csv', source_bytes(rows), profile(), 10)
    assert result.issues[0].code == 'global_condition_changed'


def test_workbook_reports_uncached_formulas_and_out_of_layout_cells():
    for cell, value, expected in [
        ('E2', '=1+2', 'Measurements!E2 has no saved formula value.'),
        ('XFD2', 1, 'Measurements!XFD2 exceeds the configured table limits.'),
    ]:
        workbook = Workbook()
        workbook.active.title = 'Measurements'
        workbook.active.append(HEADER)
        workbook.active.append(ROWS[0])
        workbook.active[cell] = value
        data = BytesIO()
        workbook.save(data)
        result = prepare_experiment('test.xlsx', data.getvalue(), profile(), 10)
        assert result.issues[0].detail == expected and result.csv == b''


def test_core_reserved_null_strings_cannot_be_ids():
    row = ['None', 'none', 'Background', 'Alias', 0, '5 h', 'include']
    prepared = prepare_experiment('test.csv', source_bytes([row]), profile(), 10)
    assert [(i.location, i.code) for i in prepared.issues] == [
        ('CSV!1:2', 'invalid_identifier'), ('CSV!2:2', 'invalid_identifier'),
    ]
