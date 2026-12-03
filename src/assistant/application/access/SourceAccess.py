"""Recheck current access without downgrading recorded evidence requirements."""
from assistant.contracts.Failure import Failure


async def verify_answers(gpcs, answers, page_objects, *, recheck_candidate_names=False):
    entities = {(page.type,page.id) for page in page_objects}
    # Page context carries identity, not record facts. Pure summary histories may
    # check experimental page objects through the same current-access batch API.
    pure_summaries = bool(answers) and all(answer.sourceEvidence is not None for answer in answers)
    strict = {entity for entity in entities if entity[0] != 'experiment' or not pure_summaries}
    method_candidates: set[tuple[str, str]] = set()
    summaries = {}
    names = {}
    for answer in answers:
        evidence = {(e.entityType,e.entityId):e for e in answer.sourceEvidence or []}
        fact_sources = {('experiment',fact.experimentId) for fact in answer.facts}
        for source in answer.sources:
            key = (source.entityType,source.entityId)
            entities.add(key)
            entry = evidence.get(key)
            if source.entityType == 'experiment' and entry and entry.mode == 'association-summary' and entry.scopeKey == gpcs.config.scope_key and key not in fact_sources:
                summaries.setdefault(key, set()).add(entry.generation)
            else:
                strict.add(key)
        for candidate in answer.candidates:
            key = ('experiment',candidate.experimentId) if candidate.type=='sample' else (candidate.type,candidate.id)
            if key[1] is None:
                raise Failure(502, 'upstream_invalid', 'Candidate experiment identity is missing.')
            entities.add(key)
            if candidate.verification == 'method-directory':
                method_candidates.add(('method', candidate.id))
            else:
                strict.add(key)
            if recheck_candidate_names and candidate.type != 'sample' and (
                    candidate.referenceScope is None or candidate.name != candidate.id):
                names[key] = candidate.name
    light = sorted([identity for kind,identity in entities-strict if kind=='experiment'], key=int)
    if recheck_candidate_names:
        for answer in answers:
            association = answer.partExperiments
            if answer.sourceEvidence == [] and association and association.generation:
                # Empty result sets have no experiment identity to batch, but still carry a version.
                kinds = answer.appliedQuery.relationshipKinds if answer.appliedQuery else []
                relation = 'direct' if kinds == ['direct-records'] else 'context' if kinds == ['context-records'] else 'all'
                current = await gpcs.association_summary(association.partId, relation)
                if current.partId != int(association.partId):
                    raise Failure(502, 'upstream_invalid', 'Association summary part identity mismatch.')
                if current.generation != association.generation:
                    raise Failure(409, 'source_changed', 'Association summary generation changed.')
    generation = None
    for offset in range(0,len(light),gpcs.config.source_batch_size):
        batch = light[offset:offset+gpcs.config.source_batch_size]
        data = await gpcs.experiment_summaries(batch)
        if generation is not None and data.generation != generation:
            raise Failure(409, 'source_changed', 'Experiment summary generation changed across batches.')
        generation = data.generation
        if recheck_candidate_names and any(summaries[('experiment',identity)] != {generation} for identity in batch):
            raise Failure(409, 'source_changed', 'Experiment summary generation changed since the cached answer.')
    for kind, identity in sorted(method_candidates - strict):
        rows = await gpcs.catalog_page('method', 1, 'ID=' + identity, page_size=1)
        expected_name = names.get((kind, identity))
        if (len(rows) != 1 or str(rows[0].ID) != identity
                or (expected_name is not None and rows[0].name.strip().casefold() != expected_name.strip().casefold())):
            raise Failure(409, 'candidate_changed', 'Method directory candidate changed.')
    for kind,identity in sorted(strict):
        try:
            await gpcs.detail(kind,identity,expected_name=names.get((kind,identity)),target_detail=(kind,identity) in names)
        except Failure as exc:
            if exc.code=='object_not_found':
                raise Failure(409, 'candidate_changed', 'Matched object is no longer available.') from None
            raise
