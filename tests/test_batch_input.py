import csv
from io import BytesIO, StringIO

from openpyxl import Workbook

from assistant.application.upload.BatchInput import read_batch_method, read_batch_note, read_batch_table
from assistant.contracts.Method import MethodDetail
from test_experiment_input import HEADER, ROWS, profile


def test_batch_table_preserves_measurement_origins_and_replicates_across_sheets():
    workbook = Workbook()
    first = workbook.active
    first.title = 'Morning'
    first.append(['Experiment', 'Batch sample'])
    first.append(['Author', 'Researcher'])
    first.append(['Date', '2026-12-01'])
    workbook.create_sheet('Empty')
    second = workbook.create_sheet('Afternoon')
    headers = [*HEADER[:4], 'Signal[one]', 'Signal[two]', *HEADER[5:]]
    for sheet, record_id, first_value, second_value in [
        (first, 'REC-A', 0, -2.5), (second, 'REC-B', 1, 2),
    ]:
        sheet.append(headers)
        sheet.append([record_id, *ROWS[0][1:4], first_value, second_value, *ROWS[0][5:]])
    contexts = workbook.create_sheet('Contexts')
    contexts.append(['Name', 'Host', 'ContextType', 'File'])
    contexts.append(['Background', 'Host A', 'Plasmid', 'context.gb'])
    content = BytesIO()
    workbook.save(content)

    result = read_batch_table('batch.xlsx', content.getvalue(), profile(), 4, 64_000)

    assert result.issues == []
    assert (result.metadata.name, result.metadata.author, result.metadata.date) == (
        'Batch sample', 'Researcher', '2026-12-01',
    )
    assert result.metadata.locations['name'] == 'Morning!2:1'
    assert [(hint.name, hint.host, hint.context_type, hint.file_name) for hint in result.contexts] == [
        ('Background', 'Host A', 'Plasmid', 'context.gb'),
    ]
    rows = list(csv.DictReader(StringIO(result.csv.decode())))
    assert [(row['ID'], row['Sample'], row['Signal'], row['Part']) for row in rows] == [
        ('REC-A_one', 'SAMPLE-A', '0', 'Alias'),
        ('REC-A_two', 'SAMPLE-A', '-2.5', 'Alias'),
        ('REC-B_one', 'SAMPLE-A', '1', 'Alias'),
        ('REC-B_two', 'SAMPLE-A', '2', 'Alias'),
    ]
    assert [result.locations[f'CSV!5:{row}'] for row in range(2, 6)] == [
        'Morning!5:5', 'Morning!6:5', 'Afternoon!5:2', 'Afternoon!6:2',
    ]


def test_exported_method_keeps_order_original_descriptions_and_non_target_source_id():
    source = (
        '# Batch \\#1\n\nID: 42  \nDate: 2026-12-01  \nAuthor: A\\. Researcher\n\n'
        '## 1. Capture\\.\n\nInitial text\n\n## Supporting detail\n\n```md\n## A literal line\n```\n\n'
        '## 2. Review\n\n  Kept indent\n\n'
    ).encode()

    result = read_batch_method('method.md', source)

    assert result.issues == []
    assert result.source_id == 42
    assert (result.fields.name, result.fields.author, result.fields.date) == (
        'Batch #1', 'A. Researcher', '2026-12-01',
    )
    assert [(step.name, step.description) for step in result.fields.operations] == [
        ('Capture.', 'Initial text\n\n## Supporting detail\n\n```md\n## A literal line\n```'),
        ('Review', '  Kept indent\n'),
    ]
    assert result.locations['source_id'] == 'method.md:3'
    assert result.locations['operations.0.name'] == 'method.md:7'


def test_note_supplies_fields_and_explicit_object_bindings_for_peer_steps():
    note = read_batch_note(
        'Experiment: Recorded run\nAuthor: Study author\nDate: 2026-12-02\nMethod ID: 7\n'
        'Context: Background | Host A | Plasmid | context.gbk\nPart: Alias | part.gb\n'
        '方法作者：Procedure author\nMethod date: 2026-12-01\nMethod: Recorded procedure\n'
    )
    result = read_batch_method('method.md', b'# Capture\nWrite value.\n\n# Review\nCheck record.\n',
                               author=note.method_author, date=note.method_date, name=note.method_name,
                               fallback_locations=note.method_locations)

    assert note.issues == []
    assert note.metadata.method_id == 7
    assert note.metadata.locations['method_id'] == 'Note:4'
    assert (note.contexts[0].name, note.contexts[0].file_name, note.contexts[0].location) == (
        'Background', 'context.gbk', 'Note:5',
    )
    assert [(part.alias, part.file_name) for part in note.parts] == [('Alias', 'part.gb')]
    assert result.issues == []
    assert result.source_id is None
    assert (result.fields.name, result.fields.author, result.fields.date) == (
        'Recorded procedure', 'Procedure author', '2026-12-01',
    )
    assert result.locations['author'] == 'Note:7'
    assert [step.name for step in result.fields.operations] == ['Capture', 'Review']


def test_note_reports_conflicting_or_invalid_method_specific_metadata():
    note = read_batch_note(
        'Author: Study author\nDate: 2026-12-02\nMethod author: A\n方法作者：B\n方法日期：2026-02-30\n'
    )
    assert note.metadata.author == 'Study author'
    assert note.metadata.date == '2026-12-02'
    assert note.method_author == 'A'
    assert note.method_date is None
    assert [(issue.code, issue.location) for issue in note.issues] == [
        ('conflicting_metadata', 'Note:4'), ('invalid_metadata', 'Note:5'),
    ]


def test_method_document_and_explicit_note_must_agree_on_method_metadata():
    note = read_batch_note('Method author: Note author')
    source = b'# Method\n\nAuthor: Document author\nDate: 2026-12-01\n\n## Capture\nWrite value.\n'
    result = read_batch_method('method.md', source, author=note.method_author,
                               fallback_locations=note.method_locations)
    assert [(issue.code, issue.location) for issue in result.issues] == [
        ('conflicting_method_metadata', 'Note:1'),
    ]
    assert 'method.md:3' in result.issues[0].detail


def test_same_row_backgrounds_need_sources_and_stable_record_ids():
    source = (
        'Sample,Row A,Row B,Context A,Context B,Part,Reading,Reading,Time,SourceQC\n'
        'SAMPLE-A,REC-A,REC-B,Background,Second,Alias,0,-2.5 AU,5 h,include\n'
    ).encode()
    mapping = {
        'Row A': 'ID[a]', 'Row B': 'ID[b]', 'Context A': 'Context[a]', 'Context B': 'Context[b]',
        'CSV!7:1': 'Signal (AU)[a]', 'CSV!8:1': 'Signal (AU)[b]',
    }
    result = read_batch_table('repeats.csv', source, profile(), 3, 64_000, column_map=mapping)
    assert result.issues == []
    assert [(row['ID'], row['Context'], row['Signal']) for row in csv.DictReader(StringIO(result.csv.decode()))] == [
        ('REC-A', 'Background', '0'), ('REC-B', 'Second', '-2.5 AU'),
    ]
    assert result.locations['CSV!3:3'] == 'CSV!5:2'

    ambiguous = source.replace(b'Row A,Row B', b'ID,Row B')
    result = read_batch_table('repeats.csv', ambiguous, profile(), 3, 64_000, column_map=mapping)
    assert any(issue.code == 'ambiguous_context' and issue.location == 'CSV!1' for issue in result.issues)
    assert result.csv == b''


def test_batch_table_reports_expansion_and_unpacked_limits():
    header = ','.join([*HEADER[:4], 'Signal[one]', 'Signal[two]', *HEADER[5:]])
    record = 'REC-A,SAMPLE-A,Background,Alias,0,-2.5,5 h,include'
    result = read_batch_table('sample.csv', f'{header}\n{record}\n'.encode(), profile(), 1, 64_000)
    assert [(issue.code, issue.location) for issue in result.issues] == [('row_limit', 'CSV!2')]
    workbook = Workbook()
    workbook.active.append(HEADER)
    workbook.active.append(ROWS[0])
    content = BytesIO()
    workbook.save(content)
    result = read_batch_table('sample.xlsx', content.getvalue(), profile(), 4, 100)
    assert result.issues[0].code == 'invalid_file'
    assert 'unpacked size limit' in result.issues[0].detail


def test_column_mapping_cannot_discard_an_explicit_incompatible_unit():
    source = (
        'Experiment: Batch：name\nID,Sample,Context,Part,Reading (mV),Time,SourceQC\n'
        'REC-A,SAMPLE-A,Background,Alias,0,5 h,include\n'
    ).encode()
    result = read_batch_table('source.csv', source, profile(), 1, 64_000,
                              column_map={'Reading (mV)': 'Signal'})
    assert result.metadata.name == 'Batch：name'
    assert [(issue.location, issue.code) for issue in result.issues] == [('CSV!5:2', 'incompatible_unit')]
    assert result.csv == b''


def test_method_references_are_extracted_and_require_target_evidence():
    source = (
        '# Method\n\nID: 42\nDate: 2026-12-01\nAuthor: Researcher\n\n'
        '## 1. Capture\n\nWrite value.\n\n## References\n\n'
        '- [DOI: journal/example](<https://example.invalid/method>)\n'
    ).encode()
    result = read_batch_method('method.md', source)
    assert [(issue.code, issue.location) for issue in result.issues] == [
        ('method_references_require_review', 'method.md:11'),
    ]
    assert [(reference.label, reference.link, reference.location) for reference in result.references] == [
        ('DOI: journal/example', 'https://example.invalid/method', 'method.md:13'),
    ]
    assert [step.description for step in result.fields.operations] == ['Write value.']
    confirmed = MethodDetail(ID=20, references=[
        {'namespace': 'DOI', 'ID': 'journal/example', 'link': 'https://example.invalid/method'},
    ], **result.fields.model_dump())
    assert result.references_match(confirmed)
    assert not result.references_match(confirmed.model_copy(update={'references': []}))
