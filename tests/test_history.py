"""Conversation history is exercised through HTTP with real temporary SQLite files."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
from threading import Event

import httpx
import pytest
from fastapi.testclient import TestClient

from assistant.App import create_app
from assistant.Settings import Settings


SCOPE = 'history-fixture-v1'


def configured(**changes):
    return Settings(access_mode='shared', scope_confirmed=True, scope_key=SCOPE,
                    gpcs_url='http://fixture', **changes)


def upstream(request):
    if request.url.path == '/api/part/view':
        return httpx.Response(200, json={'items': []})
    if request.url.path.startswith('/api/experiment/detail/'):
        identity = int(request.url.path.rsplit('/', 1)[1])
        return httpx.Response(200, json={
            'ID': identity, 'name': 'Historical experiment', 'globalEnvironment': [],
            'records': [{'ID': 'zero', 'name': 'signal', 'value': 0, 'unit': '',
                         'sampleID': 'A', 'contextID': None, 'partIDs': [], 'environment': []}],
        })
    return httpx.Response(404)


def ask(client, **changes):
    return client.post('/assistant/query', json={
        'requestId': 'first', 'scopeKey': SCOPE, 'message': '**查看实验7的测量**',
        'pageObject': {'type': 'experiment', 'id': '7'}, **changes,
    })


def history(client, cid=None, **params):
    path = '/assistant/conversations' + (f'/{cid}' if cid else '')
    return client.get(path, params={'scopeKey': SCOPE, **params})


def test_history_survives_app_restart_as_readonly_original_answer(tmp_path):
    config = configured(history_path=tmp_path / 'history.sqlite3',
                        model_url='http://model/v1', model_name='fixture')
    def model(request):
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps({
            'summary': '## 测量\n\n- signal 为 0。', 'sourceIds': ['experiment:7'],
        })}}]})
    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(upstream),
                               model_transport=httpx.MockTransport(model))) as first:
        first.get('/assistant/capabilities')
        answer = ask(first).json()
        cid = answer['conversationId']
        listing = history(first)
        assert listing.status_code == 200
        assert listing.json() == {'scopeKey': SCOPE, 'items': [{
            'conversationId': cid, 'title': '查看实验7的测量', 'updatedAt': listing.json()['items'][0]['updatedAt'],
            'turnCount': 1, 'resumable': True,
        }], 'total': 1, 'hasMore': False}
        detail = history(first, cid).json()
        assert detail['turns'] == [{'sequence': 1, 'message': '**查看实验7的测量**',
                                   'pageObject': {'type': 'experiment', 'id': '7'}, 'answer': answer}]
        assert detail['resumable'] is True
        owner = first.cookies.get('gpcs_assistant_browser')
    def changed(request):
        response = upstream(request)
        if '/detail/' in request.url.path:
            data = response.json()
            data['records'][0]['value'] = 999
            return httpx.Response(200, json=data)
        return response
    def no_model(request):
        raise AssertionError('Reading history must not invoke the model')
    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(changed),
                               model_transport=httpx.MockTransport(no_model))) as second:
        second.cookies.set('gpcs_assistant_browser', owner)
        detail = history(second, cid).json()
        assert detail['turns'][0]['answer'] == answer
        assert detail['resumable'] is False
        assert history(second).json()['items'][0]['resumable'] is False
        assert ask(second, conversationId=cid, requestId='after-restart').json()['code'] == 'conversation_expired'

def test_delete_is_owner_scoped_clears_live_session_and_works_without_upstream():
    unavailable = [False]
    def controlled(request):
        if unavailable[0]:
            raise AssertionError('Local deletion must not contact GPCS')
        return upstream(request)
    app = create_app(configured(), gpcs_transport=httpx.MockTransport(controlled))
    with TestClient(app) as owner, TestClient(app) as other:
        owner.get('/assistant/capabilities')
        other.get('/assistant/capabilities')
        answer = ask(owner).json()
        cid = answer['conversationId']
        url = f'/assistant/conversations/{cid}'
        params = {'scopeKey': SCOPE}
        assert other.delete(url, params=params).json()['code'] == 'conversation_not_found'
        assert history(other, cid).json()['code'] == 'conversation_not_found'
        unavailable[0] = True
        response = owner.delete(url, params=params)
        assert response.status_code == 200
        assert response.json() == {'conversationId': cid, 'deleted': True}
        assert owner.delete(url, params=params).status_code == 404
        assert history(owner, cid).status_code == 404
        unavailable[0] = False
        assert history(owner).json()['total'] == 0
        assert ask(owner, conversationId=cid, requestId='late').json()['code'] == 'conversation_expired'

@pytest.mark.parametrize('limits,first_saved', [
    ({'history_owner_conversations': 1}, True),
    ({'history_service_conversations': 1}, True),
    ({'history_body_bytes': 1}, False),
])
def test_archive_capacity_preserves_answers_and_existing_history(limits, first_saved):
    with TestClient(create_app(configured(**limits), gpcs_transport=httpx.MockTransport(upstream))) as client:
        client.get('/assistant/capabilities')
        first = ask(client).json()
        second = ask(client, requestId='new-conversation').json()
        assert second['facts'][0]['value'] == 0
        notices = {notice['code']: notice['text'] for notice in second['notices']}
        assert 'history_not_saved' in notices
        assert '无法' in notices['history_not_saved']
        listing = history(client).json()
        assert listing['total'] == (1 if first_saved else 0)
        if first_saved:
            assert listing['items'][0]['conversationId'] == first['conversationId']
            continued = ask(client, requestId='continue', conversationId=first['conversationId']).json()
            assert 'history_not_saved' not in {notice['code'] for notice in continued['notices']}
            assert history(client, first['conversationId']).json()['turns'][-1]['answer'] == continued

def test_capabilities_renews_existing_owner_for_one_year_with_cookie_flags():
    with TestClient(create_app(configured(cookie_secure=True),
                              gpcs_transport=httpx.MockTransport(upstream)), base_url='https://testserver') as client:
        client.cookies.set('gpcs_assistant_browser', 'existing-owner-token')
        response = client.get('/assistant/capabilities')
        cookie = response.headers.get('set-cookie', '')
        assert 'gpcs_assistant_browser=existing-owner-token' in cookie
        assert 'Max-Age=31536000' in cookie
        assert 'HttpOnly' in cookie and 'SameSite=lax' in cookie and 'Secure' in cookie

def test_history_title_is_checked_even_when_requested_page_has_no_turns():
    revoked = [False]
    def controlled(request):
        if revoked[0] and '/detail/' in request.url.path:
            return httpx.Response(403)
        return upstream(request)
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(controlled))) as client:
        client.get('/assistant/capabilities')
        answer = ask(client, message='查看实验7的测量（私有实验名称）', pageObject=None).json()
        assert answer['sources']
        revoked[0] = True
        response = history(client, answer['conversationId'], before=1)
        assert response.status_code == 403
        assert '私有实验名称' not in response.text
        assert 'facts' not in response.json()

@pytest.mark.parametrize('status', [401, 403])
@pytest.mark.parametrize('route', ['list', 'detail'])
def test_revoked_entity_blocks_entire_history_page_and_expires_memory(status, route):
    revoked = [False]
    def controlled(request):
        if revoked[0] and '/detail/' in request.url.path:
            return httpx.Response(status)
        return upstream(request)
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(controlled))) as client:
        client.get('/assistant/capabilities')
        answer = ask(client, message='查看实验7的测量（私有实验名称）', pageObject=None).json()
        assert answer['sources']
        cid = answer['conversationId']
        revoked[0] = True
        response = history(client, cid if route == 'detail' else None)
        assert response.status_code == status
        assert 'facts' not in response.json()
        assert '私有实验名称' not in response.text
        revoked[0] = False
        assert ask(client, conversationId=cid, requestId='revoked').json()['code'] == 'conversation_expired'
        assert history(client, cid).json()['resumable'] is False


def test_twenty_turn_pages_keep_all_successful_turns_after_cache_eviction():
    now = [0.0]
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(upstream),
                              clock=lambda: now[0])) as client:
        client.get('/assistant/capabilities')
        answer = ask(client).json()
        cid = answer['conversationId']
        for number in range(2, 26):
            assert ask(client, requestId=f'turn{number}', conversationId=cid).status_code == 200
        recent = history(client, cid).json()
        assert [turn['sequence'] for turn in recent['turns']] == list(range(6, 26))
        assert recent['nextBefore'] == 6 and recent['hasMore'] is True
        earlier = history(client, cid, before=recent['nextBefore']).json()
        assert [turn['sequence'] for turn in earlier['turns']] == [1, 2, 3, 4, 5]
        assert earlier['turns'][0]['answer'] == answer
        assert earlier['nextBefore'] is None and earlier['hasMore'] is False
        assert history(client).json()['items'][0]['turnCount'] == 25
        assert ask(client, conversationId=cid).json()['code'] == 'request_expired'
        now[0] = 1800
        assert history(client, cid).json()['resumable'] is False
        assert ask(client, requestId='expired', conversationId=cid).json()['code'] == 'conversation_expired'


def test_twenty_conversation_pages_and_cross_browser_isolation():
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(upstream))) as client:
        client.get('/assistant/capabilities')
        for number in range(21):
            assert ask(client, requestId=f'conversation{number}', message='标题' * 100).status_code == 200
        first = history(client).json()
        second = history(client, offset=20).json()
        assert first['total'] == second['total'] == 21
        assert len(first['items']) == 20 and first['hasMore'] is True
        assert len(second['items']) == 1 and second['hasMore'] is False
        assert len(first['items'][0]['title']) == 80
        assert len({item['conversationId'] for item in first['items'] + second['items']}) == 21
        with TestClient(client.app) as other:
            other.get('/assistant/capabilities')
            assert history(other).json()['total'] == 0
            assert history(other, first['items'][0]['conversationId']).status_code == 404


@pytest.mark.parametrize('unique_candidates,limit', [(True, 512), (False, 9)])
def test_history_uses_its_own_page_budget_and_deduplicates_entities(unique_candidates, limit):
    def candidates(request):
        if request.url.path == '/api/part/view':
            selected = request.url.params.get('filter')
            number = int(selected.rsplit('batch', 1)[1]) if selected and unique_candidates else 0
            return httpx.Response(200, json={'items': [
                {'ID': number * 8 + index + 1, 'name': f'batch{number} candidate {index}'}
                for index in range(8)
            ] if selected else []})
        if request.url.path.startswith('/api/part/detail/'):
            identity = int(request.url.path.rsplit('/', 1)[1])
            batch, index = divmod(identity - 1, 8)
            return httpx.Response(200, json={'ID': identity, 'name': f'batch{batch} candidate {index}'})
        return httpx.Response(404)
    config = configured(http_limit=10, history_http_limit=limit)
    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(candidates))) as client:
        client.get('/assistant/capabilities')
        cid = None
        for number in range(20):
            batch = number if unique_candidates else 0
            response = ask(client, requestId=f'candidate{number}', conversationId=cid,
                           pageObject=None, message=f'查找名称包含 batch{batch} 的元件')
            assert response.status_code == 200
            assert len(response.json()['candidates']) == 8
            cid = response.json()['conversationId']
        response = history(client, cid)
        assert response.status_code == 200, response.text
        assert len(response.json()['turns']) == 20
        config.history_http_limit = 160 if unique_candidates else 8
        over_budget = history(client, cid)
        assert over_budget.status_code == 422
        assert over_budget.json()['code'] == 'tool_budget'
        assert 'retryable' not in over_budget.json()
        assert 'turns' not in over_budget.json() and 'facts' not in over_budget.json()
        config.history_http_limit = limit
        assert history(client, cid).json()['resumable'] is True

def test_busy_delete_and_concurrent_retries_leave_one_archived_turn():
    entered, release = Event(), Event()
    async def controlled(request):
        if '/detail/' in request.url.path:
            entered.set()
            await asyncio.to_thread(release.wait, 5)
        return upstream(request)
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(controlled))) as client:
        client.get('/assistant/capabilities')
        initial = ask(client, pageObject=None, message='你好').json()
        cid = initial['conversationId']
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(ask, client, requestId='slow', conversationId=cid)
            assert entered.wait(3)
            retry = pool.submit(ask, client, requestId='slow', conversationId=cid)
            busy_delete = client.delete(f'/assistant/conversations/{cid}', params={'scopeKey': SCOPE})
            assert busy_delete.status_code == 409
            assert busy_delete.json()['code'] == 'turn_in_progress'
            release.set()
            assert first.result().json() == retry.result().json()
        assert ask(client, requestId='slow', conversationId=cid).status_code == 200
        detail = history(client, cid).json()
        assert len(detail['turns']) == 2
        assert detail['turns'][-1]['answer']['requestId'] == 'slow'
        assert client.delete(f'/assistant/conversations/{cid}', params={'scopeKey': SCOPE}).status_code == 200
        assert history(client, cid).status_code == 404


def test_cancelled_http_wait_still_finishes_and_archives_the_shielded_turn():
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        async def controlled(request):
            if '/detail/' in request.url.path:
                entered.set()
                await release.wait()
            return upstream(request)
        app = create_app(configured(), gpcs_transport=httpx.MockTransport(controlled))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://fixture') as client:
            await client.get('/assistant/capabilities')
            initial = (await client.post('/assistant/query', json={
                'requestId': 'initial', 'scopeKey': SCOPE, 'message': '你好',
            })).json()
            cid = initial['conversationId']
            task = asyncio.create_task(client.post('/assistant/query', json={
                'requestId': 'cancelled', 'scopeKey': SCOPE, 'conversationId': cid,
                'message': '实验7的测量值', 'pageObject': {'type': 'experiment', 'id': '7'},
            }))
            await asyncio.wait_for(entered.wait(), 3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            release.set()
            for _ in range(50):
                response = await client.get(f'/assistant/conversations/{cid}', params={'scopeKey': SCOPE})
                turns = response.json()['turns']
                if len(turns) == 2:
                    break
                await asyncio.sleep(0.01)
            assert len(turns) == 2
            assert turns[-1]['answer']['requestId'] == 'cancelled'
            assert turns[-1]['answer']['facts'][0]['value'] == 0
    asyncio.run(scenario())


def test_permission_revocation_during_inflight_query_cannot_archive_late_answer():
    entered, release = Event(), Event()
    revoked = [False]
    async def controlled(request):
        if revoked[0]:
            return httpx.Response(403)
        if '/detail/' in request.url.path:
            entered.set()
            await asyncio.to_thread(release.wait, 5)
        return upstream(request)
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(controlled))) as client:
        client.get('/assistant/capabilities')
        initial = ask(client, pageObject=None, message='你好').json()
        cid = initial['conversationId']
        with ThreadPoolExecutor(max_workers=1) as pool:
            late = pool.submit(ask, client, requestId='late', conversationId=cid)
            assert entered.wait(3)
            revoked[0] = True
            assert client.get('/assistant/capabilities').status_code == 403
            release.set()
            assert late.result().json()['code'] == 'conversation_expired'
        revoked[0] = False
        detail = history(client, cid).json()
        assert len(detail['turns']) == 1
        assert detail['resumable'] is False


def test_storage_write_error_keeps_live_answer_and_reports_unrecoverable_history(tmp_path):
    blocker = tmp_path / 'file-not-directory'
    blocker.write_text('fixture', encoding='utf-8')
    with TestClient(create_app(configured(history_path=blocker / 'history.sqlite3'),
                              gpcs_transport=httpx.MockTransport(upstream))) as client:
        client.get('/assistant/capabilities')
        answer = ask(client).json()
        assert answer['facts'][0]['value'] == 0
        assert 'history_not_saved' in {notice['code'] for notice in answer['notices']}
        response = history(client)
        assert response.status_code == 503
        assert response.json()['code'] == 'history_unavailable'
        assert str(tmp_path) not in response.text

def test_scope_change_and_untrusted_cookie_never_cross_archive_ownership(tmp_path):
    config = configured(history_path=tmp_path / 'shared.sqlite3')
    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(upstream))) as client:
        client.get('/assistant/capabilities')
        answer = ask(client).json()
        cid = answer['conversationId']
        owner = client.cookies.get('gpcs_assistant_browser')
        with TestClient(client.app) as forged:
            forged.cookies.set('gpcs_assistant_browser', "../../foreign'OR'1'='1")
            assert history(forged).json()['total'] == 0
            assert history(forged, cid).status_code == 404
            assert forged.delete(f'/assistant/conversations/{cid}', params={'scopeKey': SCOPE}).status_code == 404
        assert history(client, cid, scopeKey='other-scope').json()['code'] == 'scope_changed'
    changed = Settings(access_mode='shared', scope_confirmed=True, scope_key='new-scope',
                       gpcs_url='http://fixture', history_path=config.history_path)
    with TestClient(create_app(changed, gpcs_transport=httpx.MockTransport(upstream))) as client:
        client.cookies.set('gpcs_assistant_browser', owner)
        assert history(client, cid, scopeKey='new-scope').json()['code'] == 'scope_changed'
        assert history(client, scopeKey='new-scope').json()['total'] == 0
        assert client.delete(f'/assistant/conversations/{cid}', params={'scopeKey': 'new-scope'}).status_code == 409


def test_history_deadline_is_independent_and_timeout_returns_no_partial_page():
    delay = [0.0]
    async def controlled(request):
        if '/detail/' in request.url.path:
            await asyncio.sleep(delay[0])
        return upstream(request)
    config = configured()
    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(controlled))) as client:
        client.get('/assistant/capabilities')
        answer = ask(client).json()
        delay[0] = 0.03
        config.turn_timeout_seconds = 0.01
        config.history_timeout_seconds = 0.2
        assert history(client, answer['conversationId']).status_code == 200
        config.history_timeout_seconds = 0.02
        response = history(client, answer['conversationId'])
        assert response.status_code == 504
        assert 'turns' not in response.json() and 'facts' not in response.json()


def test_explicit_query_failure_creates_no_archived_answer():
    def broken(request):
        return httpx.Response(200, json={'items': []}) if request.url.path == '/api/part/view' else httpx.Response(500)
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(broken))) as client:
        client.get('/assistant/capabilities')
        assert ask(client).status_code == 503
        assert history(client).json()['total'] == 0


@pytest.mark.parametrize('path', [
    '/assistant/conversations?scopeKey=history-fixture-v1&offset=-1',
    '/assistant/conversations/id?scopeKey=history-fixture-v1&before=0',
    '/assistant/conversations/id',
    '/assistant/conversations?scopeKey=history-fixture-v1&offset=9223372036854775808',
    '/assistant/conversations/id?scopeKey=history-fixture-v1&before=9223372036854775808',
])
def test_invalid_history_queries_use_existing_error_envelope(path):
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(upstream))) as client:
        client.get('/assistant/capabilities')
        response = client.get(path)
        assert response.status_code == 422
        assert response.json()['code'] == 'invalid_request'
        assert response.headers['Cache-Control'] == 'no-store'

def test_recovered_storage_titles_first_saved_question_without_backfilling_failed_turn():
    config = configured(history_body_bytes=1)
    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(upstream))) as client:
        client.get('/assistant/capabilities')
        unsaved = ask(client, message='首次未保存的问题').json()
        cid = unsaved['conversationId']
        assert 'history_not_saved' in {notice['code'] for notice in unsaved['notices']}
        assert history(client).json()['total'] == 0
        config.history_body_bytes = 128 * 1024 * 1024
        saved = ask(client, requestId='saved', conversationId=cid, message='首次成功保存的问题').json()
        listing = history(client).json()
        assert listing['items'][0]['title'] == '首次成功保存的问题'
        assert listing['items'][0]['turnCount'] == 1
        assert history(client, cid).json()['turns'] == [{
            'sequence': 1, 'message': '首次成功保存的问题',
            'pageObject': {'type': 'experiment', 'id': '7'}, 'answer': saved,
        }]
        assert ask(client, message='首次未保存的问题').json() == unsaved
        assert history(client).json()['items'][0]['turnCount'] == 1

@pytest.mark.parametrize('route', ['list', 'detail', 'retry'])
def test_concurrent_revocation_blocks_late_history_and_cached_answer(route):
    entered, release = Event(), Event()
    blocking, revoked = [False], [False]
    async def controlled(request):
        if request.url.path == '/api/part/view' and revoked[0]:
            return httpx.Response(403)
        if blocking[0] and '/detail/' in request.url.path:
            entered.set()
            await asyncio.to_thread(release.wait, 5)
        return upstream(request)
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(controlled))) as client:
        client.get('/assistant/capabilities')
        answer = ask(client).json()
        cid = answer['conversationId']
        blocking[0] = True
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = (pool.submit(ask, client) if route == 'retry' else
                       pool.submit(history, client, cid if route == 'detail' else None))
            assert entered.wait(3)
            revoked[0] = True
            assert client.get('/assistant/capabilities').status_code == 403
            release.set()
            response = pending.result()
        assert response.status_code == (409 if route == 'retry' else 403)
        assert response.json()['code'] == ('conversation_expired' if route == 'retry' else 'forbidden')
        assert 'facts' not in response.json() and 'turns' not in response.json()
        assert '查看实验7' not in response.text

def test_cancelled_wait_cannot_leave_live_memory_after_background_permission_denial():
    async def scenario():
        entered, release, denied = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def controlled(request):
            if request.url.path == '/api/experiment/detail/8':
                entered.set()
                await release.wait()
                denied.set()
                return httpx.Response(403)
            return upstream(request)
        app = create_app(configured(), gpcs_transport=httpx.MockTransport(controlled))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://fixture') as client:
            await client.get('/assistant/capabilities')
            initial = (await client.post('/assistant/query', json={
                'requestId': 'initial', 'scopeKey': SCOPE, 'message': '实验7的测量值',
            })).json()
            cid = initial['conversationId']
            pending = asyncio.create_task(client.post('/assistant/query', json={
                'requestId': 'denied', 'scopeKey': SCOPE, 'conversationId': cid, 'message': '实验8',
            }))
            await asyncio.wait_for(entered.wait(), 3)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            release.set()
            await asyncio.wait_for(denied.wait(), 3)
            for _ in range(50):
                detail = (await client.get(f'/assistant/conversations/{cid}', params={'scopeKey': SCOPE})).json()
                if detail['resumable'] is False:
                    break
                await asyncio.sleep(0.01)
            assert detail['resumable'] is False
            assert len(detail['turns']) == 1
            following = await client.post('/assistant/query', json={
                'requestId': 'following', 'scopeKey': SCOPE, 'conversationId': cid, 'message': '实验7',
            })
            assert following.json()['code'] == 'conversation_expired'
    asyncio.run(scenario())

@pytest.mark.parametrize('route', ['query', 'capabilities'])
def test_concurrent_revocation_blocks_old_initial_probe_before_session_creation(route):
    entered, release = Event(), Event()
    block_next, revoked = [False], [False]
    async def controlled(request):
        if request.url.path == '/api/part/view':
            if block_next[0]:
                block_next[0] = False
                entered.set()
                await asyncio.to_thread(release.wait, 5)
                return upstream(request)
            if revoked[0]:
                return httpx.Response(403)
        return upstream(request)
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(controlled))) as client:
        client.get('/assistant/capabilities')
        block_next[0] = True
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = (pool.submit(ask, client) if route == 'query' else
                       pool.submit(client.get, '/assistant/capabilities'))
            assert entered.wait(3)
            revoked[0] = True
            assert client.get('/assistant/capabilities').status_code == 403
            release.set()
            response = pending.result()
        assert response.status_code == 403
        assert response.json()['code'] == 'forbidden'
        assert 'facts' not in response.json()
        revoked[0] = False
        assert history(client).json()['total'] == 0


def test_sqlite_exclusive_lock_fails_immediately_without_blocking_capabilities(tmp_path):
    async def scenario():
        config = configured(history_path=tmp_path / 'locked.sqlite3')
        app = create_app(config, gpcs_transport=httpx.MockTransport(upstream))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://fixture') as client:
            await client.get('/assistant/capabilities')
            initial = (await client.post('/assistant/query', json={
                'requestId': 'initial', 'scopeKey': SCOPE, 'message': '实验7',
            })).json()
            cid = initial['conversationId']
            acquired, release, released = Event(), Event(), Event()
            def hold_external_lock():
                with sqlite3.connect(config.history_path) as db:
                    db.execute('BEGIN EXCLUSIVE')
                    acquired.set()
                    release.wait(1)
                    released.set()
                    db.rollback()
            with ThreadPoolExecutor(max_workers=1) as pool:
                lock = pool.submit(hold_external_lock)
                assert await asyncio.to_thread(acquired.wait, 3)
                try:
                    pending = asyncio.create_task(client.get(
                        f'/assistant/conversations/{cid}', params={'scopeKey': SCOPE}))
                    # Let the history handler reach SQLite before scheduling the unrelated request.
                    await asyncio.sleep(0.01)
                    capabilities = await client.get('/assistant/capabilities')
                    assert capabilities.status_code == 200
                    assert not released.is_set(), 'SQLite lock waiting blocked the whole HTTP event loop'
                    response = await pending
                    assert response.status_code == 503
                    assert response.json()['code'] == 'history_unavailable'
                    live = (await client.post('/assistant/query', json={
                        'requestId': 'during-lock', 'scopeKey': SCOPE, 'conversationId': cid, 'message': '实验7的测量值',
                    })).json()
                    assert live['facts'][0]['value'] == 0
                    assert 'history_not_saved' in {notice['code'] for notice in live['notices']}
                finally:
                    release.set()
                    await asyncio.to_thread(lock.result, 3)
            detail = (await client.get(f'/assistant/conversations/{cid}', params={'scopeKey': SCOPE})).json()
            assert detail['resumable'] is True
            assert len(detail['turns']) == 1
    asyncio.run(scenario())


def test_fixed_scope_reconfiguration_separates_same_id_archives(tmp_path):
    """Two fixed shared deployments, not authenticated users of one service."""
    database=tmp_path/'scope-history.sqlite3'
    records=[]
    owner=None
    for scope,label in [('scope-a','Dataset A experiment'),('scope-b','Dataset B experiment')]:
        def scoped_upstream(request):
            response=upstream(request)
            if '/experiment/detail/' in request.url.path:
                data=response.json();data['name']=label
                return httpx.Response(200,json=data)
            return response
        config=Settings(access_mode='shared',scope_confirmed=True,scope_key=scope,
                        gpcs_url='http://fixture',history_path=database)
        with TestClient(create_app(config,gpcs_transport=httpx.MockTransport(scoped_upstream))) as client:
            if owner: client.cookies.set('gpcs_assistant_browser',owner,domain='testserver.local',path='/')
            client.get('/assistant/capabilities')
            owner=client.cookies.get('gpcs_assistant_browser')
            answer=ask(client,scopeKey=scope).json()
            assert any(source['label']==label for source in answer['sources'])
            listing=history(client,scopeKey=scope).json()
            assert listing['total']==1
            assert listing['items'][0]['conversationId']==answer['conversationId']
            for previous in records:
                denied=history(client,previous['conversationId'],scopeKey=scope)
                assert denied.status_code==409
                assert set(denied.json())=={'requestId','code','message'}
                assert previous['sources'][0]['label'] not in denied.text
            records.append(answer)
    assert records[0]['sources'][0]['entityId']==records[1]['sources'][0]['entityId']=='7'
