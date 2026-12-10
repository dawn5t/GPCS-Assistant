"""Version a draft and hand a confirmed revision to experiment registration."""

import asyncio
import hashlib
import re
from collections.abc import Callable
from uuid import uuid4

from assistant.application.upload.ExperimentReferences import (
    ExperimentReferences, ReferenceTargetUnavailable, reference_profile,
)
from assistant.application.upload.ExperimentUpload import PROFILE_CHANGED_MESSAGE, ExperimentUpload, RequestConflict
from assistant.contracts.Draft import ChangeSource, DraftAdvice, DraftChange, DraftFields, DraftPatch
from assistant.contracts.DraftReferences import DraftLinkRequest, LinkedReference, ReferenceIdentity
from assistant.contracts.Upload import TargetObject, UploadIssue
from assistant.infrastructure.DraftStore import Draft, DraftStore
from assistant.infrastructure.ExperimentClient import UploadUpstreamError
from assistant.infrastructure.ModelClient import Model
from assistant.infrastructure.UploadReceipt import Receipt


DRAFT_INSTRUCTION = (
    'You propose edits to the author, date and methodId of one experiment draft. '
    'For an explicit change, return action edit and only the requested fields. '
    'The date must be an absolute YYYY-MM-DD date and methodId must be a positive integer '
    'explicitly given by the user. Keep names in the user’s original language. '
    'If any requested change is ambiguous, unsupported, or missing a date or method ID, '
    'return action clarify and a concise clarification in the user’s language with no edits. '
    'Do not guess identifiers, alter measurements, or claim to have written any data.'
)
METHOD_NUMBER = r'(?P<identity>[0-9]+)(?![0-9A-Za-z_年月日]|[.．,，/／\-–—]\s*[0-9])'
METHOD_REFERENCES = (
    re.compile(
        r'(?:\bmethod(?=\s|[:#=])(?:\s+(?:id|number|no\.?))?(?:\s+(?:to|as))?'
        r'|方法(?:\s*(?:编号|号码|ID))?(?:\s*(?:改成|改为|设置为|设为|换成|为|是))?)'
        r'\s*[:：#=]?\s*' + METHOD_NUMBER,
        re.IGNORECASE,
    ),
    re.compile(r'编号\s*(?:为|是|[:：#=])?\s*' + METHOD_NUMBER + r'\s*号?\s*的?\s*方法'),
    re.compile(r'(?<![0-9A-Za-z_.．+\-])' + METHOD_NUMBER + r'\s*号\s*的?\s*方法'),
)
METHOD_ALTERNATIVE = re.compile(
    r'\s*(?:[,，、]?\s*(?:or\b|或(?:者|是)?)'
    r'|(?:and\b|[,，/、;；+&]|和|与|以及|到|至|改成|改为|换成)\s*#?\s*[0-9])',
    re.IGNORECASE,
)
METHOD_MENTION = re.compile(r'\bmethods?\b|方法', re.IGNORECASE)
METHOD_NEGATION = re.compile(
    r"\b(?:not|never|avoid|don['’]t|without)\b[^,.;!?\r\n]*\bmethod\b"
    r'|(?:不要|不用|不可|不能|别|不使用|不改用|避免)[^，。；！？\r\n]*方法',
    re.IGNORECASE,
)


def _explicit_method(instruction: str, identity: int) -> bool:
    if METHOD_NEGATION.search(instruction):
        return False
    # Both word orders can mention the same number. Count its location once.
    matches = {}
    for pattern in METHOD_REFERENCES:
        for match in pattern.finditer(instruction):
            span = match.span('identity')
            matches[span] = max(match.end(), matches.get(span, 0))
    if len(matches) != 1:
        return False
    (start, end), after = next(iter(matches.items()))
    return instruction[start:end].lstrip('0') == str(identity) and METHOD_ALTERNATIVE.match(instruction, after) is None


def _archive_confirmation(draft: Draft) -> Draft:
    if draft.request_id is None:
        return draft
    return draft.model_copy(update={
        'request_id': None,
        'previous_request_ids': [*draft.previous_request_ids, draft.request_id],
    })


def _method_before_link(draft: Draft) -> TargetObject | None:
    if draft.method_before_link is not None:
        return draft.method_before_link
    # Legacy links did not record the old name. Restore the configured target
    # only when the last explicit ID selection still points to that target.
    last_change = next((change for change in reversed(draft.changes) if change.field == 'methodId'), None)
    original = draft.profile.method
    return original if last_change is None or last_change.after == original.id else None


class DraftNotFound(LookupError):
    pass


class ExperimentDrafts:
    def __init__(self, upload: ExperimentUpload, store: DraftStore, model: Callable[[str], Model],
                 references: ExperimentReferences):
        self.upload = upload
        self.store = store
        self.model = model
        self.references = references

    def get(self, draft_id: str, version: int | None = None) -> Draft:
        draft = self.store.get(draft_id)
        if draft is None:
            raise DraftNotFound
        if version is not None and draft.version != version:
            raise RequestConflict('The draft has changed. Reload its current version.')
        return draft

    def receipt(self, draft: Draft) -> Receipt | None:
        return self.upload.get(draft.request_id) if draft.request_id else None

    def previous_receipts(self, draft: Draft) -> list[Receipt]:
        return [receipt for request_id in draft.previous_request_ids
                if (receipt := self.upload.get(request_id)) is not None]

    def owns_request(self, request_id: str) -> bool:
        return self.store.has_request(request_id)

    async def create(self, draft_id: str, filename: str, source: bytes) -> Draft:
        digest = hashlib.sha256(source).hexdigest()
        prior = self.store.get(draft_id)
        if prior is None:
            profile = self.upload.profile
            fields = DraftFields(author=profile.author, date=profile.date, methodId=profile.method.id,
                                 methodName=profile.method.name)
            draft = Draft(draft_id=draft_id, filename=filename, source_sha256=digest, profile=profile,
                          fields=fields, issues=[], changes=[], frozen=None)
            draft = await self._preflight(draft, source)
            if self.store.create(draft, source):
                return draft
            prior = self.get(draft_id)
        if prior.source_sha256 != digest or prior.filename != filename:
            raise RequestConflict('This draft ID already identifies a different file.')
        return prior

    async def edit(self, draft_id: str, version: int, patch: DraftPatch) -> Draft:
        return await self._edit(self._editable(draft_id, version), patch, 'manual')

    async def link(self, draft_id: str, selection: DraftLinkRequest) -> Draft:
        draft = self._editable(draft_id, selection.version)
        if not self.upload.approves_profile(draft.profile):
            raise RequestConflict(PROFILE_CHANGED_MESSAGE)
        if not any(entry.kind == selection.kind and entry.alias == selection.alias
                   for entry in draft.missing_references):
            raise RequestConflict('This reference is no longer missing from this draft version.')
        source = self.store.source(draft_id)
        if selection.kind == 'method':
            # A target method can appear even while the experiment stays at the same version.
            try:
                async with asyncio.timeout(self.upload.deadline):
                    await self.upload.client.verify_identity('method', draft.fields.methodId, draft.fields.methodName)
            except UploadUpstreamError as exc:
                if exc.status_code != 404:
                    raise ReferenceTargetUnavailable('The target could not verify the current experiment method.') from exc
            except TimeoutError as exc:
                raise ReferenceTargetUnavailable('The target could not verify the current experiment method.') from exc
            else:
                current = await self._preflight(draft, source)
                self._revise(draft, current)
                raise RequestConflict('This reference is no longer missing from this draft version.')
        linked = await self.references.link(selection)
        fields = draft.fields
        prior_method = draft.method_before_link
        if linked.kind == 'method':
            prior_method = TargetObject(id=fields.methodId, name=fields.methodName)
            fields = fields.model_copy(update={'methodId': linked.objectId, 'methodName': linked.objectName})
        updated = draft.model_copy(update={
            'fields': fields,
            'method_before_link': prior_method,
            'linked_references': [entry for entry in draft.linked_references
                                  if (entry.kind, entry.alias) != (linked.kind, linked.alias)] + [linked],
        })
        refreshed = await self._preflight(updated, source, incoming=linked)
        return self._revise(draft, refreshed)

    async def suggest(self, draft_id: str, version: int, instruction: str) -> tuple[Draft, str | None]:
        draft = self._editable(draft_id, version)
        fields = draft.fields
        advice = await self.model(str(uuid4())).structured(DRAFT_INSTRUCTION, {
            'instruction': instruction,
            'fields': {'author': fields.author, 'date': fields.date.isoformat(), 'methodId': fields.methodId},
        }, DraftAdvice)
        self._editable(draft_id, version)
        if advice is None:
            return draft, 'A verified suggestion is unavailable. Edit the fields directly or try again.'
        if advice.action == 'clarify' or advice.clarification is not None:
            return draft, advice.clarification or 'Specify the author, absolute date or method ID to change.'
        if all(value is None for value in (advice.author, advice.date, advice.methodId)):
            return draft, 'Specify the author, absolute date or method ID to change.'
        mentions_method = METHOD_MENTION.search(instruction) is not None
        if ((mentions_method or advice.methodId is not None)
                and (advice.methodId is None or not _explicit_method(instruction, advice.methodId))):
            return draft, 'Specify one method ID, such as “use method 12” or “使用方法 12”.'
        return await self._edit(draft, advice, 'model'), None

    async def confirm(self, draft_id: str, version: int) -> Draft:
        draft = self.get(draft_id, version)
        if draft.request_id is None:
            if draft.frozen is None:
                return draft
            bound = draft.model_copy(update={'request_id': str(uuid4())})
            draft = bound if self.store.save(bound, draft) else self.get(draft_id, version)
        if draft.frozen is None or draft.request_id is None:
            raise RequestConflict('The draft is not ready to confirm.')
        if self.receipt(draft) is not None:
            receipt = await self.upload.resume(draft.request_id)
        else:
            receipt = await self.upload.submit_frozen(
                draft.request_id, draft.filename, self.store.source(draft_id), draft.profile,
                draft.frozen, draft.version, draft.changes, draft.linked_references,
            )
        if receipt.status == 'blocked' and any(issue.code == 'preflight_changed' for issue in receipt.issues):
            refreshed = (await self._preflight(draft, self.store.source(draft_id), known_stale=receipt.stale_reference)
                         if receipt.stale_reference else draft.model_copy(update={
                             'frozen': None, 'issues': [], 'sample_statistics_advisories': [],
                         }))
            reopened = _archive_confirmation(refreshed.model_copy(update={
                'version': draft.version + 1, 'issues': [*receipt.issues, *refreshed.issues],
            }))
            if self.store.save(reopened, draft):
                return reopened
        return self.get(draft_id)

    async def recheck(self, draft_id: str, version: int) -> Draft:
        draft = self.get(draft_id, version)
        known_stale = None
        if draft.request_id is not None:
            receipt = await self.upload.resume(draft.request_id)
            if receipt is None or receipt.status != 'blocked':
                return self.get(draft_id)
            known_stale = receipt.stale_reference
        refreshed = await self._preflight(draft, self.store.source(draft_id), known_stale=known_stale)
        return self._revise(draft, _archive_confirmation(refreshed))

    def _editable(self, draft_id: str, version: int) -> Draft:
        draft = self.get(draft_id, version)
        if draft.request_id is not None:
            raise RequestConflict('This version already has a confirmation request.')
        return draft

    def _revise(self, previous: Draft, updated: Draft) -> Draft:
        if updated == previous:
            if self.get(previous.draft_id) != previous:
                raise RequestConflict('The draft has changed. Reload its current version.')
            return previous
        updated.version = previous.version + 1
        if not self.store.save(updated, previous):
            raise RequestConflict('The draft has changed. Reload its current version.')
        return updated

    async def _edit(self, draft: Draft, patch: DraftPatch, source: ChangeSource) -> Draft:
        current = draft.fields
        if source == 'manual':
            omissions = [
                UploadIssue(location=field, code='missing_value', detail='Provide a value or omit this field.')
                for field, value in (('author', patch.author), ('date', patch.date), ('methodId', patch.methodId))
                if field in patch.model_fields_set and value is None
            ]
            if omissions:
                return draft.model_copy(update={'issues': [*draft.issues, *omissions]})
        method = TargetObject(id=current.methodId, name=current.methodName)
        if patch.methodId is not None:
            try:
                async with asyncio.timeout(self.upload.deadline):
                    method = await self.upload.client.method(patch.methodId)
            except (UploadUpstreamError, TimeoutError) as exc:
                self._editable(draft.draft_id, draft.version)
                issue = UploadIssue(location='methodId', code='unverified_method',
                                    detail=str(exc) or 'Method verification timed out.')
                return draft.model_copy(update={'issues': [*draft.issues, issue]})

        fields = DraftFields(author=patch.author if patch.author is not None else current.author,
                             date=patch.date if patch.date is not None else current.date,
                             methodId=method.id, methodName=method.name)
        changes = list(draft.changes)
        if current.author != fields.author:
            changes.append(DraftChange(field='author', before=current.author, after=fields.author, source=source))
        if current.date != fields.date:
            changes.append(DraftChange(field='date', before=current.date.isoformat(),
                                       after=fields.date.isoformat(), source=source))
        if current.methodId != fields.methodId:
            changes.append(DraftChange(field='methodId', before=current.methodId, after=fields.methodId, source=source))
        edited = draft.model_copy(update={'fields': fields, 'changes': changes})
        if patch.methodId is not None and (
                draft.method_selection_required
                or (fields.methodId, fields.methodName) != (current.methodId, current.methodName)):
            edited = edited.model_copy(update={
                'linked_references': [link for link in draft.linked_references if link.kind != 'method'],
                'method_before_link': None, 'method_selection_required': False,
            })
        refreshed = await self._preflight(edited, self.store.source(draft.draft_id))
        if source == 'model' and any(issue.location == 'methodId' for issue in refreshed.issues):
            self._editable(draft.draft_id, draft.version)
            return draft.model_copy(update={'issues': refreshed.issues})
        return self._revise(draft, refreshed)

    async def _preflight(self, draft: Draft, source: bytes, *, incoming: LinkedReference | None = None,
                         known_stale: ReferenceIdentity | None = None) -> Draft:
        if not self.upload.approves_profile(draft.profile):
            return draft.model_copy(update={
                'frozen': None, 'missing_references': [], 'sample_statistics_advisories': [], 'issues': [
                    UploadIssue(location='GPCS', code='profile_changed', detail=PROFILE_CHANGED_MESSAGE),
                ],
            })
        review = await self.references.review(draft.linked_references, incoming=incoming, known_stale=[
            link for link in draft.linked_references if link.identity == known_stale
        ])
        links = [link for link in draft.linked_references if link.identity not in review.stale]
        fields = draft.fields
        prior_method = draft.method_before_link
        selection_required = draft.method_selection_required
        if any(kind == 'method' for kind, _, _ in review.stale):
            original = _method_before_link(draft)
            if original is not None:
                fields = fields.model_copy(update={'methodId': original.id, 'methodName': original.name})
            prior_method = None
            selection_required = original is None
        profile = reference_profile(draft.profile, fields, links)
        checked = review.checked
        if selection_required:
            checked = checked | {('method', fields.methodId, fields.methodName)}
        prepared, frozen = await self.upload.preflight(
            draft.filename, source, profile, identify_missing_references=True, checked_references=checked,
        )
        issues = [*prepared.issues, *review.issues]
        if selection_required:
            issues.append(UploadIssue(
                location='methodId', code='method_selection_required',
                detail='The method selected before this older link is unconfirmed. Select a verified method ID.',
            ))
        return draft.model_copy(update={
            'fields': fields, 'linked_references': links, 'method_before_link': prior_method,
            'method_selection_required': selection_required,
            'frozen': None if review.unavailable or selection_required else frozen,
            'issues': issues, 'missing_references': prepared.missing_references,
            'sample_statistics_advisories': prepared.sample_statistics_advisories,
        })
