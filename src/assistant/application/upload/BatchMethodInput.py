"""Read peer-heading and GPCS-exported method Markdown."""

import re
from dataclasses import dataclass, field

from assistant.contracts.Method import MethodDetail, MethodFields, MethodStep, review_method
from assistant.contracts.Upload import UploadIssue


HEADING = re.compile(r' {0,3}(#{1,6})[ \t]+(.*)')
FENCE = re.compile(r' {0,3}(`{3,}|~{3,})(.*)')
NUMBERED_STEP = re.compile(r'([1-9][0-9]{0,2})\.[ \t]+(.+)')
ESCAPED_TEXT = re.compile(r'\\([\\`*_{}\[\]<>#+.!|$])')
METADATA = re.compile(r'\s*(?:[-*]\s+)?(ID|Date|Author|Name|Title|编号|日期|作者|方法名称)\s*[:：]\s*(.*?)\s*', re.I)
METADATA_KEYS = {
    'id': 'source_id', 'date': 'date', 'author': 'author', 'name': 'name', 'title': 'name',
    '编号': 'source_id', '日期': 'date', '作者': 'author', '方法名称': 'name',
}
REFERENCES = {'references', 'reference', '参考文献', '引用'}
REFERENCE_LINK = re.compile(r'\[(.+)\]\(<(https?://[^\s<>]+)>\)')


@dataclass(frozen=True)
class MethodReferenceHint:
    label: str
    link: str | None
    location: str


@dataclass(frozen=True)
class BatchMethod:
    fields: MethodFields | None
    source_id: int | None
    issues: list[UploadIssue]
    locations: dict[str, str]
    references: list[MethodReferenceHint] = field(default_factory=list)

    def references_match(self, detail: MethodDetail) -> bool:
        """Compare the reference fields exposed by the Markdown exporter and target detail."""
        if len(self.references) != len(detail.references):
            return False
        for source, target in zip(self.references, detail.references, strict=True):
            if not isinstance(target, dict):
                return False
            namespace, reference_id, link = (target.get(key, '') for key in ('namespace', 'ID', 'link'))
            if not all(isinstance(value, str) for value in (namespace, reference_id, link)):
                return False
            label = ': '.join(value for value in (namespace, reference_id) if value)
            if source.label != label or (source.link or '') != link:
                return False
        return True


@dataclass(frozen=True)
class _Heading:
    line: int
    level: int
    text: str


def read_batch_method(filename: str, content: bytes, *, author: str | None = None, date: str | None = None,
                      name: str | None = None, fallback_locations: dict[str, str] | None = None) -> BatchMethod:
    issues: list[UploadIssue] = []
    locations: dict[str, str] = {}
    if not filename.lower().endswith('.md'):
        return BatchMethod(None, None, [UploadIssue(location=filename, code='unsupported_method',
                                                    detail='Choose a UTF-8 Markdown method file.')], locations)
    try:
        text = content.decode('utf-8-sig')
    except UnicodeError:
        return BatchMethod(None, None, [UploadIssue(location=filename, code='invalid_method',
                                                    detail='The method document is not UTF-8.')], locations)
    lines = text.replace('\r\n', '\n').replace('\r', '\n').split('\n')
    headings = _headings(lines)

    def add_issue(line: int, code: str, detail: str) -> None:
        issues.append(UploadIssue(location=f'{filename}:{line + 1}', code=code, detail=detail))

    if not headings:
        add_issue(0, 'missing_steps', 'Use Markdown headings to identify the method steps.')
        return BatchMethod(None, None, issues, locations)

    first = headings[0]
    top_level = [heading for heading in headings if heading.level == first.level]
    title = None
    ordered_children = [
        heading for heading in headings[1:] if heading.level == 2 and (
            NUMBERED_STEP.fullmatch(heading.text) or heading.text.casefold() in REFERENCES
        )
    ]
    numbered_children = [heading for heading in ordered_children if NUMBERED_STEP.fullmatch(heading.text)]
    if first.level == 1 and numbered_children and numbered_children[0].line < (
        top_level[1].line if len(top_level) > 1 else len(lines)
    ):
        # The exporter delimits steps by numbered level-two headings; other headings can occur in the body.
        title, top_level = first, ordered_children
    elif first.level == 1 and len(top_level) == 1:
        children = [heading for heading in headings[1:] if heading.level > 1]
        if children:
            title = first
            top_level = [heading for heading in children if heading.level == children[0].level]
    first_step = top_level[0]
    metadata: dict[str, str] = {}
    for index in range(first_step.line):
        if (title and index == title.line) or not lines[index].strip():
            continue
        match = METADATA.fullmatch(lines[index])
        if not match:
            add_issue(index, 'unrecognized_method_preamble', 'Identify this text as method metadata or a step.')
            continue
        label, value = match.groups()
        key = METADATA_KEYS[label.casefold()]
        value = _plain_text(value)
        if key in metadata and metadata[key] != value:
            add_issue(index, 'conflicting_method_metadata', f'{label} differs from {locations[key]}.')
            continue
        metadata[key] = value
        locations.setdefault(key, f'{filename}:{index + 1}')

    source_id = None
    if 'source_id' in metadata:
        source = metadata['source_id']
        if re.fullmatch(r'[1-9][0-9]{0,18}', source) and int(source) <= 2**63 - 1:
            source_id = int(source)
        else:
            issues.append(UploadIssue(location=locations['source_id'], code='invalid_method_source_id',
                                      detail='The exported source ID must be a positive integer.'))
    if title:
        title_text = _plain_text(title.text)
        if 'name' in metadata and metadata['name'] != title_text:
            add_issue(title.line, 'conflicting_method_metadata', f'Method title differs from {locations["name"]}.')
        metadata['name'] = title_text
        locations['name'] = f'{filename}:{title.line + 1}'

    operations: list[MethodStep] = []
    references: list[MethodReferenceHint] = []
    numbered = title is not None and (
        'source_id' in metadata or any(NUMBERED_STEP.fullmatch(heading.text) for heading in top_level)
    )
    seen_references = False
    for index, heading in enumerate(top_level):
        is_last = index + 1 == len(top_level)
        end_line = len(lines) if is_last else top_level[index + 1].line
        description_start = heading.line + 1
        if description_start < end_line and lines[description_start] == '':
            description_start += 1
        description_end = end_line
        if description_end > description_start and lines[description_end - 1] == '':
            description_end -= 1
        body = '\n'.join(lines[description_start:description_end])
        if heading.text.casefold() in REFERENCES:
            if seen_references:
                add_issue(heading.line, 'ambiguous_method_references', 'Use a single References section.')
            seen_references = True
            if body.strip():
                add_issue(heading.line, 'method_references_require_review',
                          'Verify the document references against an existing method in the target.')
                for reference_line in range(description_start, description_end):
                    entry = lines[reference_line].strip()
                    if not entry:
                        continue
                    bullet = re.fullmatch(r'-[ \t]+(.+)', entry)
                    if not bullet:
                        add_issue(reference_line, 'unrecognized_method_reference', 'Use one reference per bullet.')
                        continue
                    linked = REFERENCE_LINK.fullmatch(bullet[1])
                    label, link = linked.groups() if linked else (bullet[1], None)
                    references.append(MethodReferenceHint(_plain_text(label), link, f'{filename}:{reference_line + 1}'))
            continue
        if seen_references:
            add_issue(heading.line, 'ambiguous_method_steps', 'Place references after all method steps.')
        step_name = heading.text
        if numbered:
            number = NUMBERED_STEP.fullmatch(step_name)
            if not number or int(number[1]) != len(operations) + 1:
                add_issue(heading.line, 'invalid_step_order', 'Number the steps consecutively in source order.')
            if number:
                step_name = number[2]
        locations[f'operations.{len(operations)}.name'] = f'{filename}:{heading.line + 1}'
        locations[f'operations.{len(operations)}.description'] = f'{filename}:{description_start + 1}'
        operations.append(MethodStep(name=_plain_text(step_name), description=body))

    metadata_fallback = {'name': name, 'author': author, 'date': date}
    for key, fallback in metadata_fallback.items():
        fallback_location = (fallback_locations or {}).get(key, 'Batch metadata')
        if key not in metadata:
            metadata[key] = fallback or ''
            locations[key] = fallback_location if fallback else filename
        elif fallback is not None and fallback != metadata[key]:
            issues.append(UploadIssue(location=fallback_location, code='conflicting_method_metadata',
                                      detail=f'Method {key} differs from the value at {locations[key]}.'))
    fields, validation = review_method(MethodFields(name=metadata['name'], author=metadata['author'],
                                                   date=metadata['date'], operations=operations))
    issues.extend(UploadIssue(location=locations.get(issue.location, filename), code=issue.code,
                              detail=issue.detail) for issue in validation)
    return BatchMethod(fields if not validation else None, source_id, issues, locations, references)


def _headings(lines: list[str]) -> list[_Heading]:
    headings: list[_Heading] = []
    fence = ''
    for index, line in enumerate(lines):
        marker = FENCE.fullmatch(line)
        if fence:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                fence = ''
            continue
        if marker:
            fence = marker[1]
            continue
        match = HEADING.fullmatch(line)
        if match:
            text = re.sub(r'[ \t]+#+[ \t]*$', '', match[2]).strip()
            headings.append(_Heading(index, len(match[1]), text))
    return headings


def _plain_text(markdown: str) -> str:
    return ESCAPED_TEXT.sub(r'\1', markdown)
