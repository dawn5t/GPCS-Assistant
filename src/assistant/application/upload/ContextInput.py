"""Context preflight for administrative values and a single GenBank container."""

from io import BytesIO

from assistant.contracts.Context import ContextFields
from assistant.contracts.Upload import UploadIssue


CONTEXT_TYPES = frozenset({'replication', 'transcription', 'translation', 'other'})
MAX_FIELD_CHARS = 200


def review_context(source: ContextFields, content: bytes) -> tuple[ContextFields, list[UploadIssue]]:
    fields = ContextFields(name=source.name.strip(), host=source.host.strip(), contextType=source.contextType)
    issues: list[UploadIssue] = []
    for location, raw, value in (('name', source.name, fields.name), ('host', source.host, fields.host)):
        if not value:
            issues.append(UploadIssue(location=location, code='missing_value', detail='Supply the confirmed value.'))
        elif len(raw) > MAX_FIELD_CHARS:
            issues.append(UploadIssue(location=location, code='text_limit',
                                       detail=f'Use at most {MAX_FIELD_CHARS} characters.'))
        elif ('=' in value or '\\n' in value or value.startswith('[') and value.endswith(']')
              or any(ord(char) < 32 or ord(char) == 127 for char in raw)):
            issues.append(UploadIssue(location=location, code='unsupported_text',
                                       detail='Supply plain single-line text that the target can preserve.'))
    if fields.contextType not in CONTEXT_TYPES:
        issues.append(UploadIssue(location='contextType', code='unsupported_type',
                                  detail='Select an explicit context type.'))
    if not _single_container(content):
        issues.append(UploadIssue(location='source', code='unverified_genbank_container',
                                  detail='Supply one GenBank record with FEATURES, ORIGIN and //.'))
    return fields, issues


def _single_container(content: bytes) -> bool:
    # This checks container headers only; no feature or sequence text is interpreted.
    expected = ('LOCUS', 'FEATURES', 'ORIGIN', 'end')
    stage = 0
    for line in BytesIO(content):
        if not line.strip():
            continue
        if stage == len(expected) or stage == 0 and not line.startswith(b'LOCUS '):
            return False
        if line.startswith(b'LOCUS '):
            marker = 'LOCUS'
        elif line.startswith(b'FEATURES '):
            marker = 'FEATURES'
        elif line.rstrip() == b'ORIGIN':
            marker = 'ORIGIN'
        elif line.rstrip() == b'//':
            marker = 'end'
        else:
            continue
        if marker != expected[stage]:
            return False
        stage += 1
    return stage == len(expected)
