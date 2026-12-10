"""Prepare traceable object bindings and an experiment plan without registering data."""

import asyncio
import csv
import re
from collections import defaultdict
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import date
from io import StringIO
from pathlib import PurePosixPath
from typing import Any, TypeVar
from uuid import uuid4

from pydantic import ValidationError

from assistant.application.upload.BatchInput import BatchMetadata, BatchNote, ContextHint, read_batch_note, read_batch_table
from assistant.application.upload.BatchMapping import select_reference_checks, validate_column_mapping
from assistant.application.upload.BatchMethodInput import read_batch_method
from assistant.application.upload.BatchObjects import BatchAlias, BatchObjects, TARGET_ERRORS, diagram_name, reference_item, target_number
from assistant.application.upload.BatchPlan import BatchPlan, BatchReference
from assistant.application.upload.ExperimentInput import CORE_NULL_TEXT, prepare_experiment
from assistant.application.upload.ExperimentUpload import ExperimentUpload, compare_experiment
from assistant.contracts.Batch import BatchItem, BatchPreview, BatchPreviewReference, BatchPreviewRow
from assistant.contracts.Context import ContextFields
from assistant.contracts.DraftReferences import ReferenceKind
from assistant.contracts.Part import FILE_SUFFIXES, PartFields
from assistant.contracts.Upload import TargetObject, UploadIssue, UploadProfile
from assistant.infrastructure.BatchStore import StoredBatchFile
from assistant.infrastructure.ModelClient import Model


Value = TypeVar('Value')


async def parallel(calls: list[Callable[[], Coroutine[Any, Any, Value]]], capacity: int) -> list[Value]:
    results = []
    for index in range(0, len(calls), capacity):
        results.extend(await asyncio.gather(*(call() for call in calls[index:index + capacity])))
    return results


def _issue(location: str, code: str, detail: str) -> UploadIssue:
    return UploadIssue(location=location, code=code, detail=detail)


@dataclass(frozen=True)
class BatchPreparation:
    items: list[BatchItem]
    issues: list[UploadIssue]
    plan: BatchPlan | None = None


@dataclass(frozen=True)
class PartMaterial:
    source: StoredBatchFile
    fields: PartFields


def _suffix(file: StoredBatchFile) -> str:
    return PurePosixPath(file.info.name).suffix.lower()


def _source_aliases(normalized: str, profile: UploadProfile,
                    locations: dict[str, str]) -> list[BatchAlias]:
    rows = csv.DictReader(StringIO(normalized))
    columns: dict[str, ReferenceKind] = {'Context': 'context'} | {column: 'part' for column in profile.partColumns}
    found: dict[tuple[ReferenceKind, str], list[str]] = defaultdict(list)
    positions = {name: index for index, name in enumerate(rows.fieldnames or [])}
    for line, row in enumerate(rows, start=2):
        if row['SourceQC'] != 'include':
            continue
        for column, kind in columns.items():
            value = row[column]
            if value and value not in CORE_NULL_TEXT:
                location = f'CSV!{positions[column] + 1}:{line}'
                found[kind, value].append(locations.get(location, location))
    return [BatchAlias(kind, name, source) for (kind, name), source in found.items()]


def _context_hints(hints: list[ContextHint], issues: list[UploadIssue]) -> dict[str, ContextHint]:
    found: dict[str, ContextHint] = {}
    for hint in hints:
        previous = found.get(hint.name)
        if previous and (hint.host, hint.context_type, hint.file_name) != (
                previous.host, previous.context_type, previous.file_name):
            issues.append(_issue(hint.location, 'context_source_conflict', f'Background {hint.name} has conflicting descriptions.'))
        else:
            found[hint.name] = hint
    return found


def _declared_ids(note: str, issues: list[UploadIssue]) -> dict[tuple[str, str], int]:
    result: dict[tuple[str, str], int] = {}
    labels = {'part id': 'part', 'context id': 'context', '元件编号': 'part', '背景编号': 'context'}
    for number, line in enumerate(note.splitlines(), start=1):
        match = re.fullmatch(r'\s*([^:：]+)[:：]\s*(.*?)\s*', line)
        label = match[1].strip().lower() if match else ''
        if label in labels:
            name, _, value = match[2].partition('|')
            parsed = [(labels[label], name.strip(), value.strip())]
        else:
            parsed, unresolved = _spoken_reference_ids(line)
            if unresolved:
                issues.append(_issue(f'Note:{number}', 'unapplied_reference_reply',
                                     'Use an explicit role, target ID, and source alias for each reference choice.'))
        for kind, name, value in parsed:
            identity = target_number(value)
            key = kind, name
            if not name or identity is None or (key in result and result[key] != identity):
                issues.append(_issue(f'Note:{number}', 'invalid_reference', 'Use the source alias and a single target ID.'))
            else:
                result[key] = identity
    return result


def _spoken_reference_ids(line: str) -> tuple[list[tuple[str, str, str]], bool]:
    result = []
    unresolved = False
    commands = re.split(r'[;；。]|,?\s+and\s+(?=(?:please\s+)?(?:use|reuse|keep|select|set|do not)\b)|[，,]\s*'
                        r'(?=(?:请|用|使用|复用|沿用|背景|遗传背景|元件))', line, flags=re.I)
    for command in commands:
        command = re.sub(r'^\s*(?:please\s+|请(?:帮我)?\s*)', '', command, flags=re.I)
        english = re.fullmatch(r'\s*(?:use|reuse|keep|select)\s+(?:existing\s+)?(part|context|background)\s+(?:id\s+)?'
                               r'#?([0-9]+)\s+for\s+(.+?)\s*', command, re.I)
        chinese = re.fullmatch(r'\s*(?:用|使用|复用|沿用)\s*(?:已有)?\s*(元件|遗传背景|背景)\s*'
                               r'(?:编号\s*)?#?([0-9]+)\s*(?:号\s*)?(?:对应|替代|匹配)\s*(.+?)\s*', command)
        reversed_chinese = re.fullmatch(r'\s*(元件|遗传背景|背景)\s*(.+?)\s*(?:用|使用|复用|沿用)\s*'
                                        r'(?:编号\s*)?#?([0-9]+)\s*号?\s*', command)
        if english or chinese:
            name, identity, alias = (english or chinese).groups()
        elif reversed_chinese:
            name, alias, identity = reversed_chinese.groups()
        else:
            unresolved |= bool(re.match(
                r"\s*(?:use|reuse|keep|select|set|do not|don['’]t|never)\b.*\b(?:part|context|background|host)\b",
                command, re.I,
            ) or re.match(r'\s*(?:用|使用|复用|沿用|不要|别|不使用).*(?:元件|遗传背景|背景)', command))
            continue
        kind = 'part' if name.casefold() in ('part', '元件') else 'context'
        result.append((kind, alias.strip().rstrip('.,，').strip(' "\'“”'), identity))
    return result, unresolved


def _metadata(source: BatchMetadata, user: BatchMetadata, profile: UploadProfile) -> dict:
    name = user.name or source.name
    if not name:
        return {'name': None, 'author': user.author or source.author, 'date': user.date or source.date,
                'method_id': user.method_id or source.method_id}
    preset = name == profile.name
    return {'name': name, 'author': user.author or source.author or (profile.author if preset else None),
            'date': user.date or source.date or (profile.date.isoformat() if preset else None),
            'method_id': user.method_id or source.method_id}


class BatchPlanning:
    def __init__(self, upload: ExperimentUpload, objects: BatchObjects, parallelism: int,
                 model: Callable[[str], Model] | None = None):
        self.upload = upload
        self.objects = objects
        self.parallelism = parallelism
        self.model = model

    async def prepare(self, batch_id: str, files: list[StoredBatchFile], instruction: str,
                      prior_contexts: dict[tuple[str, str], TargetObject]) -> BatchPreparation:
        tables = [file for file in files if _suffix(file) in ('.csv', '.xlsx')]
        documents = [file for file in files if _suffix(file) == '.md']
        diagrams = [file for file in files if _suffix(file) in FILE_SUFFIXES]
        if len(tables) != 1:
            return BatchPreparation([], [_issue('Files', 'experiment_table_count', 'Choose one experiment table.')])
        table_file = tables[0]
        base = self.upload.profile

        async def parse(columns: dict[str, str]):
            return await asyncio.to_thread(read_batch_table, table_file.info.name, table_file.content,
                                           base, self.upload.max_rows, self.upload.max_unpacked_bytes,
                                           column_map=columns)

        table = await parse({})
        model = self.model(batch_id) if self.model is not None else None
        if model is not None and table.issues:
            table = await validate_column_mapping(table, base.columns, model, parse)
        note = read_batch_note(instruction)
        issues = [*table.issues, *note.issues]
        if table.metadata.source_id and note.metadata.source_id and table.metadata.source_id != note.metadata.source_id:
            issues.append(_issue('Experiment ID', 'source_identity_conflict',
                                 'The table and the reply declare different source experiment IDs.'))
        metadata = _metadata(table.metadata, note.metadata, base)
        for name in ('name', 'author', 'date'):
            if not metadata[name]:
                issues.append(_issue(name, 'missing_experiment_metadata', f'Provide the experiment {name}.'))
        if not table.csv:
            return BatchPreparation([], issues)
        text = table.csv.decode('utf-8')
        aliases = _source_aliases(text, base, table.locations)
        declared = _declared_ids(instruction, issues)
        for kind, name in declared.keys() - {(alias.kind, alias.name) for alias in aliases}:
            issues.append(_issue('Note', 'unknown_source_alias', f'The supplied {kind} alias is not in the table: {name}'))
        contexts = _context_hints([*table.contexts, *note.contexts], issues)
        refs = []
        method, method_issues = await self._method(documents, note, metadata, base)
        issues.extend(method_issues)
        if method:
            refs.append(method)
        object_refs, object_issues = await self._objects(aliases, diagrams, contexts, note, declared, prior_contexts, model)
        issues.extend(object_issues)
        refs.extend(object_refs)
        refs = self._merge_references(refs, issues)
        used_files = {ref.item.fileId for ref in refs}
        items = [ref.item for ref in refs]
        items.extend(BatchItem(itemId=str(uuid4()), kind='file', name=file.info.name, status='unreferenced',
                               fileId=file.info.fileId) for file in files
                     if file != table_file and file.info.fileId not in used_files)
        for kind in ('part', 'context'):
            if sum(ref.item.kind == kind for ref in refs) > self.upload.max_objects:
                issues.append(_issue(kind, 'object_limit', f'Target verification allows {self.upload.max_objects} {kind} objects.'))
        if issues:
            return BatchPreparation(items, issues)

        # These local markers only let the existing validator check row values before target IDs exist.
        # The plan keeps role/alias bindings and rebuilds the formal CSV using verified IDs at execution.
        profile, placeholder_part_ids = self._validation_profile(refs, metadata)
        if profile is None:
            return BatchPreparation(items, [_issue('Experiment', 'invalid_metadata', 'The experiment fields do not meet the target limits.')])
        prepared = await asyncio.to_thread(
            prepare_experiment, 'normalized.csv', table.csv, profile,
            self.upload.max_rows, self.upload.max_unpacked_bytes,
            placeholder_part_ids=placeholder_part_ids,
        )
        if prepared.issues:
            return BatchPreparation(items, [issue.model_copy(update={'location': table.locations.get(issue.location, issue.location)})
                                            for issue in prepared.issues])
        try:
            async with asyncio.timeout(self.upload.deadline):
                registration = await self.upload.client.registration_spec(base.templateFile)
                self.upload.client.metadata(profile, registration)
                candidates = await self.upload.client.candidates(profile.name)
                if len(candidates) > 1 or (candidates and not all(ref.target for ref in refs)):
                    return BatchPreparation(items, [_issue('Experiment', 'experiment_identity_conflict',
                                                            'This name already exists. Confirm its identity before creating dependent objects.')])
                if candidates:
                    actual = await self.upload.client.detail(candidates[0])
                    differences = compare_experiment(prepared.expected, actual, {
                        identity: table.locations.get(location, location) for identity, location in prepared.locations.items()
                    })
                    if differences:
                        return BatchPreparation(items, differences)
        except TARGET_ERRORS as error:
            return BatchPreparation(items, [_issue('GPCS', 'experiment_preflight', str(error) or 'Target preflight timed out.')])
        experiment = BatchItem(itemId=str(uuid4()), kind='experiment', name=profile.name,
                               status='reuse' if candidates else 'planned', objectId=candidates[0] if candidates else None,
                               fileId=table_file.info.fileId,
                               locations=[*table.metadata.locations.values(), *note.metadata.locations.values()])
        preview = self._preview(profile, prepared, refs, table.locations)
        provenance = note.metadata if note.metadata.source_id is not None else table.metadata
        preview.sourceId = provenance.source_id
        preview.sourceIdLocation = provenance.locations.get('source_id')
        plan = BatchPlan(files=[file.info.fileId for file in files], table_file=table_file.info.fileId,
                         experiment=experiment, request_id=str(uuid4()), references=refs, normalized_csv=text,
                         locations=table.locations, profile=base.model_copy(update={
                             'key': profile.key, 'name': profile.name, 'author': profile.author, 'date': profile.date,
                         }), registration=registration, preview=preview)
        return BatchPreparation([experiment, *items], issues, plan)

    async def _method(self, documents: list[StoredBatchFile], note: BatchNote, metadata: dict,
                      base: UploadProfile) -> tuple[BatchReference | None, list[UploadIssue]]:
        if len(documents) > 1:
            return None, [_issue('Method', 'multiple_methods', 'Choose the document for this experiment method.')]
        alias = BatchAlias('method', note.method_name or 'Method', ['Method'])
        try:
            if documents:
                document = documents[0]
                parsed = read_batch_method(document.info.name, document.content, name=note.method_name,
                                           author=note.method_author, date=note.method_date,
                                           fallback_locations=note.method_locations)
                if parsed.fields is None or any(issue.code != 'method_references_require_review' for issue in parsed.issues):
                    return None, parsed.issues
                alias = BatchAlias('method', parsed.fields.name, list(dict.fromkeys(parsed.locations.values())))
                return await self.objects.method(alias, parsed.fields, document.info.fileId, metadata['method_id'],
                                                 reference_check=parsed.references_match if parsed.issues else None)
            if metadata['method_id'] is not None:
                return await self.objects.existing(alias, identity=metadata['method_id']), []
            if metadata['name'] == base.name:
                return await self.objects.existing(alias, target=base.method), []
        except TARGET_ERRORS as error:
            return None, [alias.issue('method_lookup', str(error) or 'The method lookup timed out.')]
        return None, [alias.issue('missing_method', 'Choose the method document or provide a target method ID.')]

    def _approved_parts(self, diagrams: list[StoredBatchFile]) -> list[PartMaterial]:
        parts = self.objects.drafts.parts
        if parts is None:
            return []
        return [PartMaterial(file, PartFields(name=name, functionality=function, note=''))
                for file in diagrams for name, function, digest in parts.name_approvals
                if file.info.sha256 == digest]

    async def _objects(self, aliases: list[BatchAlias], diagrams: list[StoredBatchFile],
                       contexts: dict[str, ContextHint], note: BatchNote, declared: dict[tuple[str, str], int],
                       prior_contexts: dict[tuple[str, str], TargetObject], model: Model | None
                       ) -> tuple[list[BatchReference], list[UploadIssue]]:
        if len(aliases) > self.upload.max_objects * 8:
            return [], [_issue('References', 'alias_limit', 'Too many distinct aliases for one verification pass.')]
        base = self.upload.profile
        approvals = self._approved_parts(diagrams)
        part_files: dict[str, set[str]] = defaultdict(set)
        for hint in note.parts:
            part_files[hint.alias].add(hint.file_name)
        explicit_ids = {(alias.kind, alias.name): declared.get((alias.kind, alias.name)) or target_number(alias.name)
                        for alias in aliases}
        part_sources: dict[str, list[PartMaterial]] = {}
        part_names: set[str] = set()
        context_names: set[str] = set()
        for alias in aliases:
            explicit = explicit_ids[alias.kind, alias.name]
            if alias.kind == 'part':
                requested = part_files.get(alias.name)
                matches = [entry for entry in approvals if (
                    entry.source.info.name in requested if requested else entry.fields.name == alias.name)]
                part_sources[alias.name] = matches
                if explicit is None:
                    part_names.update(entry.fields.name for entry in matches)
                    if not matches and alias.name not in base.parts:
                        part_names.add(alias.name)
            elif explicit is None and (alias.name in contexts or alias.name not in base.contexts):
                context_names.add(alias.name)
        drafts = self.objects.drafts
        parts, backgrounds = {}, {}
        try:
            async with asyncio.timeout(self.upload.deadline):
                if part_names and drafts.parts:
                    parts = await drafts.parts.client.candidate_ids(part_names)
                if context_names and drafts.contexts:
                    backgrounds = await drafts.contexts.client.candidate_ids(context_names)
        except TARGET_ERRORS as error:
            return [], [_issue('GPCS', 'catalog_lookup_failed', str(error) or 'The target catalog lookup timed out.')]

        async def resolve(alias: BatchAlias):
            try:
                explicit = explicit_ids[alias.kind, alias.name]
                if alias.kind == 'part':
                    matches = part_sources[alias.name]
                    unique = {(entry.fields.name, entry.fields.functionality, entry.source.info.sha256): entry for entry in matches}
                    if len(unique) == 1:
                        candidate = next(iter(unique.values()))
                        return await self.objects.part(alias, candidate.fields, candidate.source.info.fileId,
                                                       candidate.source.info.name, candidate.source.content,
                                                       [explicit] if explicit is not None else parts.get(candidate.fields.name, []))
                    if len(unique) > 1:
                        return None, [alias.issue('multiple_part_sources', 'More than one approved diagram matches this reference.')]
                    attached = alias.name in part_files or any(diagram_name(file.info.name) == alias.name for file in diagrams)
                    if explicit is not None and not attached:
                        return await self.objects.existing(alias, identity=explicit), []
                    if alias.name in base.parts and not attached:
                        return await self.objects.existing(alias, target=base.parts[alias.name]), []
                    return None, [alias.issue('part_proof_missing', self._candidate_prompt(
                        'part', alias.name, parts.get(alias.name, []), 'Provide its approved original or target ID.'))]
                hint = contexts.get(alias.name)
                candidates = [file for file in diagrams if
                              (file.info.name == hint.file_name if hint and hint.file_name else diagram_name(file.info.name) == alias.name)]
                unique = {file.info.sha256: file for file in candidates}
                if len(unique) > 1:
                    return None, [alias.issue('multiple_context_sources', 'Different originals match this background reference.')]
                source = next(iter(unique.values()), None)
                prior = prior_contexts.get((alias.name, source.info.fileId)) if source else None
                if explicit is not None:
                    verified = await self.objects.existing(alias, identity=explicit)
                    prior = verified.target
                    if not hint and not source:
                        return verified, []
                elif source is None and alias.name in base.contexts:
                    prior = base.contexts[alias.name]
                    if not hint:
                        return await self.objects.existing(alias, target=prior), []
                if prior is not None:
                    return await self.objects.existing_context(alias, prior, name=hint.name if hint else None,
                                                               host=hint.host if hint else None,
                                                               context_type=hint.context_type if hint else None,
                                                               file_id=source.info.fileId if source else None)
                if not hint or not hint.host or not hint.context_type:
                    return None, [alias.issue('context_proof_missing', self._candidate_prompt(
                        'context', alias.name, backgrounds.get(alias.name, []), 'Provide its recorded host and type, or target ID.'))]
                if source is None and hint.file_name:
                    return None, [alias.issue('context_file_missing', f'Choose the background diagram {hint.file_name}.')]
                fields = ContextFields(name=hint.name, host=hint.host, contextType=hint.context_type)
                return await self.objects.context(alias, fields, source.info.fileId if source else None,
                                                  source.info.name if source else None,
                                                  source.content if source else None, backgrounds.get(alias.name, []))
            except TARGET_ERRORS as error:
                return None, [alias.issue('reference_lookup', str(error) or 'The target lookup timed out.')]

        outcomes = await parallel([lambda alias=alias: resolve(alias) for alias in aliases], self.parallelism)
        issues = [issue for _, problems in outcomes for issue in problems]
        if model is not None:
            catalogs = {'part': parts, 'context': backgrounds}
            unresolved = [(alias, catalogs[alias.kind][alias.name]) for alias, (ref, _) in zip(aliases, outcomes, strict=True)
                          if ref is None and catalogs[alias.kind].get(alias.name)][:24]
            issues.extend(await self._enrich_candidates(model, unresolved))
        return [ref for ref, _ in outcomes if ref], issues

    async def _enrich_candidates(self, model: Model, unresolved: list[tuple[BatchAlias, list[int]]]) -> list[UploadIssue]:
        selected = await select_reference_checks(model, [(alias.kind, len(ids)) for alias, ids in unresolved])
        evidence = []
        for index in selected:
            alias, identities = unresolved[index]
            checked = []
            for identity in identities[:3]:
                try:
                    async with asyncio.timeout(self.upload.deadline):
                        await self.upload.client.verify_identity(alias.kind, identity, alias.name)
                        if alias.kind == 'context' and self.objects.drafts.contexts:
                            actual = await self.objects.drafts.contexts.client.detail(identity)
                            checked.append(f'#{identity} ({actual.host}, {actual.context_type})')
                        else:
                            checked.append(f'#{identity}')
                except TARGET_ERRORS:
                    continue
            if checked:
                evidence.append(alias.issue('reference_candidates', 'Verified target candidates: ' + ', '.join(checked)))
        return evidence

    @staticmethod
    def _candidate_prompt(kind: ReferenceKind, alias: str, candidates: list[int], fallback: str) -> str:
        if not candidates:
            return fallback
        shown = ', '.join(str(candidate) for candidate in candidates[:12])
        return f'{fallback} Target {kind} IDs named {alias}: {shown}. Reply with “Use existing {kind} <ID> for {alias}”.'

    @staticmethod
    def _merge_references(refs: list[BatchReference], issues: list[UploadIssue]) -> list[BatchReference]:
        unique: dict[tuple[str, str | int], BatchReference] = {}
        for ref in refs:
            key = (ref.item.kind, ref.target.id if ref.target else ref.item.name)
            prior = unique.get(key)
            if prior is None:
                unique[key] = ref
            elif prior.payload != ref.payload or prior.item.fileId != ref.item.fileId:
                issues.append(_issue(ref.item.name, 'reference_source_conflict', 'References to this target have conflicting sources.'))
            else:
                prior.aliases.extend(ref.aliases)
                prior.item.locations.extend(ref.item.locations)
        return list(unique.values())

    def _validation_profile(self, refs: list[BatchReference], metadata: dict) -> tuple[UploadProfile | None, frozenset[int]]:
        base = self.upload.profile
        method = base.method
        contexts, parts = {}, {}
        used = {ref.target.id for ref in refs if ref.target}
        placeholder_part_ids: set[int] = set()
        identity = 1
        for ref in refs:
            if ref.target:
                target = ref.target
            else:
                while identity in used:
                    identity += 1
                target = TargetObject(id=identity, name=ref.item.name)
                if ref.item.kind == 'part':
                    placeholder_part_ids.add(identity)
                identity += 1
            if ref.item.kind == 'method':
                method = target
            else:
                mapping = parts if ref.item.kind == 'part' else contexts
                mapping.update(dict.fromkeys(ref.aliases, target))
        try:
            validated = UploadProfile.model_validate(base.model_dump() | {
                'key': self.upload.experiment_key(metadata['name']), 'name': metadata['name'],
                'author': metadata['author'], 'date': date.fromisoformat(metadata['date']),
                'method': method, 'parts': parts, 'contexts': contexts,
            })
            return validated, frozenset(placeholder_part_ids)
        except (ValidationError, ValueError):
            return None, frozenset()

    @staticmethod
    def _preview(profile, prepared, refs, locations) -> BatchPreview:
        bindings = {'context': {}, 'part': {}}
        for ref in refs:
            if ref.item.kind in bindings:
                mapping = profile.contexts if ref.item.kind == 'context' else profile.parts
                bindings[ref.item.kind][mapping[ref.aliases[0]].id] = BatchPreviewReference(
                    itemId=ref.item.itemId, name=ref.item.name, objectId=ref.item.objectId,
                )
        rows = [BatchPreviewRow(recordId=row.ID, sampleId=row.sampleID, name=row.name, unit=row.unit, value=row.value,
                                location=locations.get(prepared.locations[row.ID], prepared.locations[row.ID]),
                                context=bindings['context'][row.contextID],
                                parts=[bindings['part'][identity] for identity in row.partIDs])
                for row in prepared.expected.records]
        return BatchPreview(name=profile.name, author=profile.author, date=profile.date.isoformat(),
                            measurementCount=len(rows), rows=rows,
                            sampleStatisticsAdvisories=prepared.sample_statistics_advisories)
