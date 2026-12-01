"""Review Part metadata and the administrative container labels without changing file bytes."""

import re

from assistant.contracts.Part import MAX_PART_NAME_CHARS, MAX_PART_NOTE_CHARS, PART_FUNCTIONALITIES, PartFields
from assistant.contracts.Upload import UploadIssue


LABEL = re.compile(rb' {21}/label=(?:"([^"]*)"|([^"\s][^"]*))')


def _closed_quote(text: bytes) -> bool:
    return (len(text) - len(text.rstrip(b'"'))) % 2 == 1


def review_metadata(source: PartFields) -> tuple[PartFields, list[UploadIssue]]:
    fields = PartFields(
        name=source.name.strip(),
        functionality={'Promoter': 'promoter', 'Terminator': 'terminator'}.get(
            source.functionality, source.functionality),
        note=source.note.replace('\r\n', '\n').replace('\r', '\n').strip(),
    )
    issues = []
    for location, raw, value, limit in (
            ('name', source.name, fields.name, MAX_PART_NAME_CHARS),
            ('note', source.note, fields.note, MAX_PART_NOTE_CHARS)):
        if len(raw) > limit:
            issues.append(UploadIssue(location=location, code='text_limit', detail=f'Use at most {limit} characters.'))
        elif ('=' in value or '\\n' in value or value.startswith('[') and value.endswith(']')
              or any((ord(char) < 32 and char not in '\n\t') or ord(char) == 127 for char in value)
              or location == 'name' and any(char in raw for char in '\t\r\n')):
            issues.append(UploadIssue(location=location, code='unsupported_text',
                                       detail='Remove text that the target metadata file cannot preserve.'))
    if not fields.name:
        issues.append(UploadIssue(location='name', code='missing_value', detail='Enter the approved part name.'))
    if fields.functionality not in PART_FUNCTIONALITIES:
        issues.append(UploadIssue(location='functionality', code='unsupported_type',
                                  detail='Select an explicit part functionality.'))
    return fields, issues


def review_source(source: bytes, name: str) -> tuple[str | None, UploadIssue | None]:
    label = name.encode('utf-8')
    count = 0
    stage = 0
    feature = False
    continued_qualifier = False
    wrapped_label = False
    for line in source.splitlines():
        if line.startswith(b'LOCUS '):
            if stage != 0:
                break
            stage = 1
        elif line.startswith(b'FEATURES '):
            if stage != 1:
                break
            stage = 2
        elif line == b'ORIGIN' or line.startswith(b'ORIGIN '):
            if stage != 2 or continued_qualifier:
                break
            stage = 3
        elif line.rstrip() == b'//':
            if stage != 3:
                break
            stage = 4
        elif stage == 4 and line.strip():
            break
        elif stage == 2 and line[:5] == b' ' * 5:
            if line[5:21].strip():
                if continued_qualifier:
                    break
                feature = True
                continue
            text = line[21:].rstrip()
            if continued_qualifier:
                continued_qualifier = not _closed_quote(text)
                continue
            key, _, value = text.partition(b'=')
            if text.startswith(b'/') and value.startswith(b'"') and not _closed_quote(value[1:]):
                continued_qualifier = True
                wrapped_label |= key == b'/label'
            if feature and not continued_qualifier and (match := LABEL.fullmatch(line.rstrip())):
                value = match[1] if match[1] is not None else match[2]
                if label and value.strip() == label:
                    count += 1
    else:
        if stage == 4:
            if wrapped_label:
                return None, UploadIssue(location='source', code='unverified_source_label',
                                         detail='Use file labels that are recorded on a single qualifier line.')
            if count == 1:
                return name, None
            code = 'source_label_missing' if count == 0 else 'source_label_ambiguous'
            return None, UploadIssue(location='source', code=code,
                                     detail='The approved part name must match exactly one source /label.')
    return None, UploadIssue(location='source', code='unverified_genbank_container',
                             detail='Supply a single GenBank record with FEATURES, ORIGIN and //.')
