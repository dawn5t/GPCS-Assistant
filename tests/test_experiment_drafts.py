import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event
from uuid import uuid4

import httpx
import pytest
from pydantic import HttpUrl

import assistant.application.upload.ExperimentUpload as upload_module
import assistant.infrastructure.UploadReceipt as receipt_module
from test_experiment_input import profile
from test_experiment_upload import AUTH, ROOT, open_client, rig, send


def post(client, url, action, version, **changes):
    return client.post(f'{url}/{action}', headers=AUTH, json={'version': version, **changes})


def test_draft_defaults_edit_and_conflict_do_not_register(rig):
    config, target = rig
    url = f'{ROOT}/drafts/{uuid4()}'
    with open_client(config, target) as client:
        assert client.get(ROOT, headers=AUTH).json()['draftsAvailable'] is True
        assert send(client, url, headers={}).status_code == 404
        created = send(client, url)
        assert created.status_code == 200
        draft = created.json()
        assert draft['version'] == 1 and draft['status'] == 'ready'
        assert draft['fields'] == {'author': 'Test', 'date': '2026-11-30', 'methodId': 2, 'methodName': 'Method'}
        assert draft['requestId'] is None
        assert send(client, url).json() == draft
        assert client.post(f'{url}/edit', json={'version': 1, 'author': 'Editor'}).status_code == 404
        changed = client.post(f'{url}/edit', headers=AUTH, json={'version': 1, 'author': 'Editor'}).json()
        assert changed['version'] == 2 and changed['fields']['author'] == 'Editor'
        assert changed['changes'] == [{'field': 'author', 'before': 'Test', 'after': 'Editor', 'source': 'manual'}]
        assert client.post(f'{url}/edit', headers=AUTH, json={'version': 1, 'author': 'Stale'}).status_code == 409
    with open_client(config, target) as client:
        assert client.get(url, headers=AUTH).json() == changed
    assert target.posts == 0


def test_model_edits_verified_fields_and_confirms_once_with_report(rig):
    config, target = rig
    config = config.model_copy(update={'model_url': HttpUrl('http://127.0.0.1:9007/v1'), 'model_name': 'test'})
    url = f'{ROOT}/drafts/{uuid4()}'

    def advice(request):
        assert request.url.path == '/v1/chat/completions'
        payload = json.loads(json.loads(request.content)['messages'][1]['content'])
        assert payload == {'instruction': 'Set author to Lin, date to 2026-12-01 and method to 12.',
                           'fields': {'author': 'Test', 'date': '2026-11-30', 'methodId': 2}}
        return model_response(action='edit', author='Lin', date='2026-12-01', methodId=12)

    with open_client(config, target, model_transport=httpx.MockTransport(advice)) as client:
        initial = send(client, url).json()
        suggested = post(client, url, 'suggest', initial['version'],
                         instruction='Set author to Lin, date to 2026-12-01 and method to 12.').json()
        assert suggested['version'] == 2 and suggested['status'] == 'ready'
        assert suggested['fields'] == {
            'author': 'Lin', 'date': '2026-12-01', 'methodId': 12, 'methodName': 'Replacement method',
        }
        assert suggested['changes'] == [
            {'field': 'author', 'before': 'Test', 'after': 'Lin', 'source': 'model'},
            {'field': 'date', 'before': '2026-11-30', 'after': '2026-12-01', 'source': 'model'},
            {'field': 'methodId', 'before': 2, 'after': 12, 'source': 'model'},
        ]
        assert target.posts == 0
        assert post(client, url, 'confirm', 1).status_code == 409
        confirmed = post(client, url, 'confirm', 2).json()
        assert confirmed['status'] == 'confirmed'
        assert confirmed['receipt']['experimentId'] == 7
        assert confirmed['receipt']['status'] == 'verified'
        assert confirmed['receipt']['requestId'] == confirmed['requestId']
        report = client.get(confirmed['receipt']['reportUrl'], headers=AUTH).text
        assert '确认草稿' in report and '2026-12-01' in report and 'Lin' in report and 'model' in report
        assert 'missing' in report and 'REC-A_1' in report
    with open_client(config, target) as client:
        assert post(client, url, 'confirm', 2).json() == confirmed
    assert {key: target.registration_metadata[key] for key in (1, 2, 3, 4)} == {
        1: 'Test run', 2: '2026-12-01', 3: 'Lin', 4: 12,
    }
    assert target.posts == 1


def model_response(**advice):
    return httpx.Response(200, json={'model': 'test', 'choices': [
        {'finish_reason': 'stop', 'message': {'content': json.dumps(advice)}},
    ]})


@pytest.mark.parametrize('instruction, proposed_id', [
    ('Change the author to Lin.', 12),
    ('Change the author to Lin and use method 2.', 12),
    ('Change the author to Lin and use method 12 or 2.', 12),
    ('Change the author to Lin and use method 12.5.', 12),
    ('Change the date to 2026-12-01 and change the method.', 12),
    ('Change the author to Lin and use method 12-02-2026.', 12),
    ('修改作者，方法改成12或者2。', 12),
    ('Change the author to Lin and use a different method.', None),
    ('修改作者，再把方法换成合适的。', None),
    ('Change the author to Lin and use method 12.', None),
    ('Change the author to Lin and use method 12, or use 2.', 12),
    ('Change the author to Lin. Do not use method 12.', 12),
    ('修改作者，不要用方法12。', 12),
])
def test_model_requires_a_matching_explicit_method_number_for_the_whole_update(rig, instruction, proposed_id):
    config, target = rig
    config = config.model_copy(update={'model_url': HttpUrl('http://127.0.0.1:9007/v1'), 'model_name': 'test'})
    url = f'{ROOT}/drafts/{uuid4()}'
    transport = httpx.MockTransport(lambda _: model_response(
        action='edit', author='Lin', date='2026-12-01', methodId=proposed_id,
    ))
    with open_client(config, target, model_transport=transport) as client:
        initial = send(client, url).json()
        reply = post(client, url, 'suggest', 1, instruction=instruction).json()
        assert reply['clarification'] and reply['changes'] == []
        assert (reply['version'], reply['fields']) == (1, initial['fields'])
        assert client.get(url, headers=AUTH).json() == initial
    assert target.posts == 0


@pytest.mark.parametrize('instruction', [
    '用方法12。',
    '方法改成 12。',
    '例如，把作者改成小林，使用编号为 12 的方法。',
    'use method 12',
])
def test_model_accepts_explicit_method_numbers_in_english_and_chinese(rig, instruction):
    config, target = rig
    config = config.model_copy(update={'model_url': HttpUrl('http://127.0.0.1:9007/v1'), 'model_name': 'test'})
    url = f'{ROOT}/drafts/{uuid4()}'
    transport = httpx.MockTransport(lambda _: model_response(action='edit', methodId=12))
    with open_client(config, target, model_transport=transport) as client:
        assert send(client, url).json()['status'] == 'ready'
        reply = post(client, url, 'suggest', 1, instruction=instruction).json()
        assert reply['version'] == 2 and reply['fields']['methodId'] == 12 and reply['clarification'] is None


def test_invalid_or_unavailable_suggestion_keeps_values_and_allows_manual_repair(rig):
    config, target = rig
    config = config.model_copy(update={'model_url': HttpUrl('http://127.0.0.1:9007/v1'), 'model_name': 'test'})
    url = f'{ROOT}/drafts/{uuid4()}'
    del target.method_names[2]
    responses = iter([model_response(action='edit', author='Invalid', methodId=99),
                      model_response(action='clarify', clarification='Which method ID?'),
                      httpx.Response(503)])
    with open_client(config, target, model_transport=httpx.MockTransport(lambda _: next(responses))) as client:
        initial = send(client, url).json()
        assert initial['status'] == 'needs_review' and initial['issues'][0]['location'] == 'methodId'
        invalid = post(client, url, 'suggest', 1, instruction='Set author and method 99.').json()
        assert invalid['fields'] == initial['fields'] and invalid['version'] == 1
        assert invalid['issues'][-1]['code'] == 'unverified_method'
        assert post(client, url, 'suggest', 1, instruction='Change method.').json()['clarification'] == 'Which method ID?'
        assert post(client, url, 'suggest', 1, instruction='Try again.').json()['clarification']
        assert post(client, url, 'edit', 1, methodId=0).status_code == 422
        assert post(client, url, 'edit', 1, date='2026-02-29').status_code == 422
        assert post(client, url, 'edit', 1, experimentName='Forbidden').status_code == 422
        edited = post(client, url, 'edit', 1, methodId=12).json()
        assert edited['status'] == 'ready' and edited['fields']['methodName'] == 'Replacement method'
    assert target.posts == 0


def test_late_model_result_conflicts_after_manual_revision(rig):
    config, target = rig
    config = config.model_copy(update={'model_url': HttpUrl('http://127.0.0.1:9007/v1'), 'model_name': 'test'})
    url = f'{ROOT}/drafts/{uuid4()}'
    started, release = Event(), Event()

    def advice(_):
        started.set()
        assert release.wait(10)
        return model_response(action='edit', author='Delayed')

    with (open_client(config, target, model_transport=httpx.MockTransport(advice)) as client,
          open_client(config, target) as other, ThreadPoolExecutor() as pool):
        assert send(client, url).json()['version'] == 1
        pending = pool.submit(post, client, url, 'suggest', 1, instruction='Set author to Delayed.')
        try:
            assert started.wait(10)
            assert post(other, url, 'edit', 1, author='Manual').json()['version'] == 2
        finally:
            release.set()
        assert pending.result(10).status_code == 409
        assert other.get(url, headers=AUTH).json()['fields']['author'] == 'Manual'
    assert target.posts == 0


@pytest.mark.parametrize('after_catalog', [False, True])
def test_registration_spec_change_requires_fresh_version_and_explicit_confirmation(rig, after_catalog):
    config, target = rig
    url = f'{ROOT}/drafts/{uuid4()}'
    with open_client(config, target) as client:
        assert send(client, url).json()['status'] == 'ready'
        reviewed = post(client, url, 'edit', 1, author='Reviewed author', date='2026-12-01', methodId=12).json()
        assert reviewed['version'] == 2

        def change_contract():
            target.method_mandatory = False

        if after_catalog:
            target.on_catalog = change_contract
        else:
            change_contract()
        blocked = post(client, url, 'confirm', 2).json()
        assert blocked['status'] == 'needs_review' and blocked['version'] == 3
        assert blocked['requestId'] is None and blocked['issues'][0]['code'] == 'preflight_changed'
        previous, = blocked['previousReceipts']
        assert previous['status'] == 'blocked' and previous['experimentId'] is None
        report = client.get(previous['reportUrl'], headers=AUTH).text
        assert 'Reviewed author' in report and '2026-12-01' in report and '<dd>12</dd>' in report
        assert 'REC-A_1' in report and 'missing' in report
        assert post(client, url, 'confirm', 2).status_code == 409
        refreshed = post(client, url, 'recheck', 3).json()
        assert refreshed['status'] == 'ready' and refreshed['version'] == 4
        assert target.posts == 0
        current = post(client, url, 'confirm', 4).json()
        assert current['receipt']['status'] == 'verified' and current['requestId'] != previous['requestId']
        assert current['previousReceipts'] == [previous]
    assert target.posts == 1


@pytest.mark.parametrize('lost_response', [False, True])
def test_draft_recovery_uses_stable_receipt_and_original_profile(rig, lost_response):
    config, target = rig
    target.lose_receipt = lost_response
    target.hide_detail = not lost_response
    url = f'{ROOT}/drafts/{uuid4()}'
    with open_client(config, target) as client:
        assert send(client, url).json()['status'] == 'ready'
        confirmed = post(client, url, 'confirm', 1).json()
        assert confirmed['receipt']['status'] == ('uncertain' if lost_response else 'awaiting_readback')
        assert target.posts == 1 and confirmed['requestId']
    target.hide_detail = False
    target.read_paths.clear()
    config.upload_profile.write_text(profile().model_copy(update={'key': 'other-run', 'name': 'Different run'}).model_dump_json(),
                                     encoding='utf-8')
    with open_client(config, target) as client:
        assert client.get(url, headers=AUTH).json() == confirmed
        assert target.read_paths == []
        recovered = post(client, url, 'recheck', 1).json()
        assert recovered['receipt']['status'] == ('existing' if lost_response else 'verified')
        assert recovered['receipt']['experimentId'] == 7
        assert recovered['requestId'] == confirmed['requestId']
        assert target.read_paths == (['experiment/view', 'experiment/detail/7'] if lost_response else ['experiment/detail/7'])
        assert post(client, url, 'confirm', 1).json() == recovered
    assert target.posts == 1


def test_profile_column_reordering_invalidates_frozen_draft_across_restart(rig):
    config, target = rig
    url = f'{ROOT}/drafts/{uuid4()}'
    earlier = profile().model_copy(update={'measures': {'Signal': 'AU', 'Other': 'AU'}})
    later = earlier.model_copy(update={'measures': {'Other': 'AU', 'Signal': 'AU'}})
    file = {'file': ('test.csv', b'ID,Sample,Context,Part,Signal,Other,Time,SourceQC\n'
                                b'REC-A,SAMPLE-A,Background,Alias,1 AU,2 AU,5 h,include\n', 'text/csv')}
    config.upload_profile.write_text(earlier.model_dump_json(), encoding='utf-8')
    with open_client(config, target) as client:
        assert client.post(url, headers=AUTH, files=file).json()['status'] == 'ready'
    config.upload_profile.write_text(later.model_dump_json(), encoding='utf-8')
    with open_client(config, target) as client:
        blocked = post(client, url, 'confirm', 1).json()
        assert blocked['status'] == 'needs_review' and blocked['version'] == 2
        assert 'start a new draft' in blocked['issues'][0]['detail'].lower()
        refreshed = post(client, url, 'recheck', 2).json()
        assert refreshed['status'] == 'needs_review'
        assert 'start a new draft' in refreshed['issues'][0]['detail'].lower()
        assert post(client, url, 'confirm', refreshed['version']).json()['requestId'] is None
        assert client.post(f'{ROOT}/drafts/{uuid4()}', headers=AUTH, files=file).json()['status'] == 'ready'
    assert target.posts == 0


def test_recheck_archives_the_blocked_current_receipt(rig):
    config, target = rig
    url = f'{ROOT}/drafts/{uuid4()}'
    with open_client(config, target) as client:
        assert send(client, url).json()['status'] == 'ready'
        target.empty_listing_invalid = True
        blocked = post(client, url, 'confirm', 1).json()
        assert blocked['receipt']['status'] == 'blocked'
        target.empty_listing_invalid = False
        reopened = post(client, url, 'recheck', 1).json()
        assert reopened['version'] == 2 and reopened['status'] == 'ready' and reopened['requestId'] is None
        assert reopened['previousReceipts'] == [blocked['receipt']]
    with open_client(config, target) as client:
        assert client.get(url, headers=AUTH).json() == reopened
        assert client.get(blocked['receipt']['reportUrl'], headers=AUTH).status_code == 200
    assert target.posts == 0


def test_reservation_survives_catalog_and_final_frozen_recheck_budgets(rig, monkeypatch):
    config, target = rig
    url = f'{ROOT}/drafts/{uuid4()}'
    simulated_time = 100.0
    catalog_read = Event()
    rechecking, release = Event(), Event()
    respond = target.respond

    def slow_preflight(request):
        nonlocal simulated_time
        if request.url.path.endswith('/experiment/view') and not catalog_read.is_set():
            simulated_time += config.upload_deadline - 1
            catalog_read.set()
        elif request.url.path.endswith('/experiment/specs/file') and catalog_read.is_set() and not rechecking.is_set():
            simulated_time += config.upload_deadline - 1
            rechecking.set()
            assert release.wait(10)
        return respond(request)

    monkeypatch.setattr(target, 'respond', slow_preflight)
    monkeypatch.setattr(upload_module, 'time', lambda: simulated_time)
    monkeypatch.setattr(receipt_module, 'time', lambda: simulated_time)
    with open_client(config, target) as client, open_client(config, target) as follower, ThreadPoolExecutor() as pool:
        assert send(client, url).json()['status'] == 'ready'
        pending = pool.submit(post, client, url, 'confirm', 1)
        try:
            assert rechecking.wait(10)
            duplicate_url = f'{ROOT}/{uuid4()}'
            assert send(follower, duplicate_url).json()['status'] == 'processing'
            assert target.posts == 0
        finally:
            release.set()
        assert pending.result(10).json()['receipt']['status'] == 'verified'
        assert follower.get(duplicate_url, headers=AUTH).json()['status'] == 'existing'
    assert target.posts == 1


def test_draft_confirmation_restarts_after_receipt_creation_was_interrupted(rig):
    config, target = rig
    url = f'{ROOT}/drafts/{uuid4()}'
    with open_client(config, target, raise_server_exceptions=False) as client:
        assert send(client, url).json()['status'] == 'ready'
        with closing(sqlite3.connect(config.upload_directory / 'receipts.sqlite3')) as lock:
            lock.execute('BEGIN IMMEDIATE')
            assert post(client, url, 'confirm', 1).status_code == 500
        reserved = client.get(url, headers=AUTH).json()
        assert reserved['status'] == 'confirmed' and reserved['requestId'] and reserved['receipt'] is None
    with open_client(config, target) as client:
        assert post(client, url, 'recheck', 1).json() == reserved
        assert send(client, f"{ROOT}/{reserved['requestId']}").status_code == 409
        assert target.posts == 0
        result = post(client, url, 'confirm', 1).json()
        assert result['receipt']['status'] == 'verified' and result['requestId'] == reserved['requestId']
    assert target.posts == 1


def test_simultaneous_confirmations_share_one_request(rig):
    config, target = rig
    url = f'{ROOT}/drafts/{uuid4()}'
    started, release = Event(), Event()

    def hold_registration():
        started.set()
        assert release.wait(10)

    target.on_register = hold_registration
    with open_client(config, target) as first, open_client(config, target) as second, ThreadPoolExecutor() as pool:
        assert send(first, url).json()['status'] == 'ready'
        pending = pool.submit(post, first, url, 'confirm', 1)
        try:
            assert started.wait(10)
            duplicate = post(second, url, 'confirm', 1).json()
            assert duplicate['receipt']['status'] == 'uncertain'
        finally:
            release.set()
        finished = pending.result(10).json()
        assert finished['receipt']['status'] == 'verified' and finished['requestId'] == duplicate['requestId']
    assert target.posts == 1


def test_draft_is_private_to_its_operator_and_target(rig):
    config, target = rig
    url = f'{ROOT}/drafts/{uuid4()}'
    with open_client(config, target) as client:
        assert send(client, url).status_code == 200
        assert client.get(url).status_code == 404
        denied = client.post(f'{url}/confirm', headers={**AUTH, 'Origin': 'https://example.invalid'}, json={'version': 1})
        assert denied.status_code == 403
    for changed in ({'upload_operator_key': 'other-operator'}, {'upload_target_key': 'other-target'}):
        with open_client(config.model_copy(update=changed), target) as client:
            assert client.get(url, headers=AUTH).status_code == 404
            assert post(client, url, 'confirm', 1).status_code == 404
    assert target.posts == 0


@pytest.mark.parametrize('legacy', [False, True])
def test_expired_receipt_releases_original_reservation_after_profile_change(rig, legacy):
    config, target = rig
    source_profile = profile()
    request_url = f'{ROOT}/{uuid4()}'
    with open_client(config, target) as client:
        assert send(client, request_url).json()['status'] == 'verified'
    # Seed the durable state of a process interrupted before registration.
    # Legacy receipts cannot provide a preset key even when they own a reservation.
    with closing(sqlite3.connect(config.upload_directory / 'receipts.sqlite3')) as database, database:
        state = json.loads(database.execute('SELECT state FROM receipt').fetchone()[0])
        state.update(status='processing', expires_at=0, experiment_id=None)
        if legacy:
            state.pop('experiment_key')
        database.execute('UPDATE receipt SET state=?', (json.dumps(state),))
    target.saved = False
    config.upload_profile.write_text(source_profile.model_copy(update={'key': 'other-run'}).model_dump_json(),
                                     encoding='utf-8')
    with open_client(config, target) as client:
        assert client.get(request_url, headers=AUTH).json()['status'] == 'blocked'
    config.upload_profile.write_text(source_profile.model_copy(update={'author': 'New author'}).model_dump_json(),
                                     encoding='utf-8')
    with open_client(config, target) as client:
        assert send(client, f'{ROOT}/{uuid4()}').json()['status'] == 'verified'
    assert target.posts == 2
