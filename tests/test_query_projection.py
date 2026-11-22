import pytest
from pydantic import ValidationError

from assistant.contracts.Contracts import Answer


def answer_payload():
    return dict(requestId='projection', conversationId='conversation', scopeKey='fixture',
                status='partial', summary=None, candidates=[], facts=[], experimentDetails=[],
                sources=[dict(sourceId='experiment:7', entityType='experiment', entityId='7', label='Fixture')],
                coverage=dict(direct=None, context=None, records=None), notices=[])


def test_projection_round_trip_preserves_unread_cell_and_requested_columns():
    payload = answer_payload()
    payload['display'] = dict(format='table', columns=['experimentId', 'methodId'], unavailableColumns=[],
                              columnIssues=[dict(entityType='experiment', entityId='7', column='methodId', state='unread')])
    decoded = Answer.model_validate_json(Answer.model_validate(payload).model_dump_json()).model_dump()
    assert decoded['display']['columns'] == ['experimentId', 'methodId']
    assert decoded['display']['columnIssues'][0]['state'] == 'unread'


def test_projection_rejects_conflicting_states_for_one_cell():
    payload = answer_payload()
    payload['display'] = dict(columns=['methodId'], columnIssues=[
        dict(entityType='experiment', entityId='7', column='methodId', state='null'),
        dict(entityType='experiment', entityId='7', column='methodId', state='unread')])
    with pytest.raises(ValidationError):
        Answer.model_validate(payload)


def test_projection_rejects_issue_for_unrequested_column():
    payload = answer_payload()
    payload['display'] = dict(columns=['experimentId'], columnIssues=[
        dict(entityType='experiment', entityId='7', column='methodId', state='unread')])
    with pytest.raises(ValidationError):
        Answer.model_validate(payload)


def test_old_answer_without_projection_remains_readable():
    answer = Answer.model_validate(answer_payload())
    assert answer.status == 'partial'
    assert answer.model_dump().get('display') is None
