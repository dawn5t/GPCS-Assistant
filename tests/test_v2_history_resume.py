"""Public HTTP behavior tests for v2 persistent resumable history and SQLite state recovery."""

from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
from threading import Event

import httpx
import pytest
from fastapi.testclient import TestClient

from assistant.App import create_app
from assistant.Settings import Settings


SCOPE = 'v2-history-resume-fixture'


def _configured(history_path, **changes) -> Settings:
    params = {
        'access_mode': 'shared',
        'scope_confirmed': True,
        'scope_key': SCOPE,
        'gpcs_url': 'http://fixture',
        'model_url': 'http://model/v1',
        'model_name': 'fixture',
        'query_orchestrator_mode': 'v2',
        'history_path': history_path,
        **changes,
    }
    return Settings(**params)


def _model_reply(action: dict) -> httpx.Response:
    return httpx.Response(
        200,
        json={'choices': [{'message': {'content': json.dumps({'action': action}, ensure_ascii=False)}}]},
    )


def _upstream(request: httpx.Request) -> httpx.Response:
    if request.url.path == '/api/part/view':
        flt = request.url.params.get('filter', '')
        if 'BCD' in flt:
            return httpx.Response(200, json={'items': [{'ID': 32, 'name': 'BCD8'}, {'ID': 33, 'name': 'BCD9'}]})
        return httpx.Response(200, json={'items': []})
    if request.url.path in ('/api/part/detail/32', '/api/part/detail/33'):
        identity = int(request.url.path.rsplit('/', 1)[1])
        return httpx.Response(
            200,
            json={'ID': identity, 'name': f'BCD{identity - 24}', 'functionality': 'promoter', 'sequence': 'ATGC', 'note': 'ok'},
        )
    if request.url.path == '/api/part/32/experiments':
        return httpx.Response(
            200,
            json={
                'partId': 32,
                'generation': 'g1',
                'items': [
                    {
                        'experimentId': 7,
                        'name': 'Exp7',
                        'relation': 'direct',
                        'methodId': 3,
                        'methodName': '酵母方法 3',
                        'methodState': 'registered',
                        'methodSourceState': 'id',
                        'evidence': {'recordId': 'r1', 'recordIndex': 0, 'contextId': None},
                        'missing': [],
                    },
                ],
                'total': 1,
                'counts': {'directExperiments': 1, 'contextExperiments': 0, 'allExperiments': 1},
                'hasMore': False,
                'nextCursor': None,
                'partial': False,
            },
        )
    if request.url.path == '/api/experiment/summaries':
        return httpx.Response(200, json={'generation': 'g1', 'items': [{'ID': 7, 'name': 'Exp7', 'recordCount': 1}]})
    if request.url.path == '/api/experiment/detail/7':
        return httpx.Response(
            200,
            json={
                'ID': 7,
                'name': 'Exp7',
                'methodID': 3,
                'globalEnvironment': [],
                'records': [{'ID': 'r1', 'partIDs': [32], 'contextID': None, 'environment': []}],
            },
        )
    if request.url.path == '/api/method/view':
        page_index = int(request.url.params.get('pageIndex', '1'))
        page_size = int(request.url.params.get('pageSize', '20'))
        start = (page_index - 1) * page_size
        end = min(25, start + page_size)
        return httpx.Response(200, json={'items': [{'ID': i, 'name': f'酵母方法 {i}'} for i in range(start + 1, end + 1)]})
    if request.url.path.startswith('/api/method/detail/'):
        identity = int(request.url.path.rsplit('/', 1)[1])
        return httpx.Response(200, json={'ID': identity, 'name': f'酵母方法 {identity}', 'operations': [], 'references': []})
    return httpx.Response(404)


def test_v2_history_survives_restart_with_full_context_and_zero_model_history_reads(tmp_path):
    db_path = tmp_path / 'history.sqlite3'
    seen_payloads: list[dict] = []

    def model_turn1(request: httpx.Request) -> httpx.Response:
        return _model_reply({
            'kind': 'object_details',
            'target': {'mode': 'id', 'type': 'part', 'source': 'user_text', 'id': '32'},
        })

    with TestClient(
        create_app(
            _configured(db_path),
            gpcs_transport=httpx.MockTransport(_upstream),
            model_transport=httpx.MockTransport(model_turn1),
        )
    ) as first:
        first.get('/assistant/capabilities')
        r1 = first.post('/assistant/query', json={'requestId': 't1', 'scopeKey': SCOPE, 'message': '查看元件32'})
        assert r1.status_code == 200
        a1 = r1.json()
        cid = a1['conversationId']
        owner = first.cookies.get('gpcs_assistant_browser')

    def no_model(request: httpx.Request) -> httpx.Response:
        raise AssertionError('Reading history must not call the model')

    def changed_upstream(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/api/part/detail/32':
            return httpx.Response(
                200,
                json={'ID': 32, 'name': 'BCD8', 'functionality': 'terminator', 'sequence': 'TTTT', 'note': 'changed'},
            )
        return _upstream(request)

    with TestClient(
        create_app(
            _configured(db_path),
            gpcs_transport=httpx.MockTransport(changed_upstream),
            model_transport=httpx.MockTransport(no_model),
        )
    ) as readonly_check:
        readonly_check.cookies.set('gpcs_assistant_browser', owner)
        listing = readonly_check.get('/assistant/conversations', params={'scopeKey': SCOPE}).json()
        assert listing['items'][0]['resumable'] is True
        detail = readonly_check.get(f'/assistant/conversations/{cid}', params={'scopeKey': SCOPE}).json()
        assert detail['resumable'] is True
        assert detail['turns'][0]['answer'] == a1

    def model_turn2(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode('utf-8'))
        seen_payloads.append(json.loads(body['messages'][1]['content']))
        return _model_reply({
            'kind': 'part_experiments',
            'target': {'mode': 'reference', 'type': 'part', 'source': 'session', 'referenceBasis': 'explicit_previous'},
            'relationshipKinds': ['direct-records', 'context-records'],
            'resultRange': 'all',
        })

    with TestClient(
        create_app(
            _configured(db_path),
            gpcs_transport=httpx.MockTransport(_upstream),
            model_transport=httpx.MockTransport(model_turn2),
        )
    ) as second:
        second.cookies.set('gpcs_assistant_browser', owner)
        r2 = second.post(
            '/assistant/query',
            json={'requestId': 't2', 'scopeKey': SCOPE, 'conversationId': cid, 'message': '它关联了哪些实验？'},
        )
        assert r2.status_code == 200
        a2 = r2.json()
        assert a2['conversationId'] == cid
        assert a2['status'] == 'answer'
        assert a2['partExperiments']['partId'] == '32'
        assert seen_payloads[0]['currentObject'] == {'type': 'part', 'id': '32'}
        assert seen_payloads[0]['activeTask']['baseCall']['kind'] == 'object_details'
        assert len(seen_payloads[0]['recentTurns']) == 1

        detail2 = second.get(f'/assistant/conversations/{cid}', params={'scopeKey': SCOPE}).json()
        assert len(detail2['turns']) == 2
        assert detail2['resumable'] is True


def test_v2_persisted_candidate_selection_works_after_restart_without_422(tmp_path):
    db_path = tmp_path / 'candidates.sqlite3'

    def model_turn1(request: httpx.Request) -> httpx.Response:
        return _model_reply({
            'kind': 'object_details',
            'target': {'mode': 'name', 'type': 'part', 'source': 'user_text', 'value': 'BCD', 'match': 'contains'},
        })

    with TestClient(
        create_app(
            _configured(db_path),
            gpcs_transport=httpx.MockTransport(_upstream),
            model_transport=httpx.MockTransport(model_turn1),
        )
    ) as first:
        first.get('/assistant/capabilities')
        r1 = first.post('/assistant/query', json={'requestId': 'c1', 'scopeKey': SCOPE, 'message': '查找名称包含 BCD 的元件'})
        assert r1.status_code == 200
        a1 = r1.json()
        assert a1['status'] == 'clarification'
        assert len(a1['candidates']) == 2
        cid = a1['conversationId']
        chosen_id = a1['candidates'][0]['candidateId']
        owner = first.cookies.get('gpcs_assistant_browser')

    def no_model(request: httpx.Request) -> httpx.Response:
        raise AssertionError('Clicking a persisted candidate button must not call the model')

    with TestClient(
        create_app(
            _configured(db_path),
            gpcs_transport=httpx.MockTransport(_upstream),
            model_transport=httpx.MockTransport(no_model),
        )
    ) as second:
        second.cookies.set('gpcs_assistant_browser', owner)
        detail = second.get(f'/assistant/conversations/{cid}', params={'scopeKey': SCOPE}).json()
        assert detail['resumable'] is True
        r2 = second.post(
            '/assistant/query',
            json={
                'requestId': 'c2',
                'scopeKey': SCOPE,
                'conversationId': cid,
                'message': '选择：BCD8',
                'selection': {'candidateId': chosen_id},
            },
        )
        assert r2.status_code == 200
        a2 = r2.json()
        assert a2['status'] == 'answer'
        assert any(s['sourceId'] == 'part:32' for s in a2['sources'])


def test_v2_ttl_eviction_turn_limit_request_idempotence_and_expired_page_cursor(tmp_path):
    db_path = tmp_path / 'ttl.sqlite3'
    now = [0.0]

    def model(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode('utf-8'))
        payload = json.loads(body['messages'][1]['content'])
        if '酵母' in payload['message']:
            return _model_reply({
                'kind': 'method_search',
                'term': '酵母',
                'searchIn': 'title',
                'match': 'contains',
                'resultRange': 'all',
            })
        return _model_reply({
            'kind': 'object_details',
            'target': {'mode': 'id', 'type': 'part', 'source': 'user_text', 'id': '32'},
        })

    app = create_app(
        _configured(db_path, conversation_turns=3, owner_sessions=2),
        gpcs_transport=httpx.MockTransport(_upstream),
        model_transport=httpx.MockTransport(model),
        clock=lambda: now[0],
    )
    with TestClient(app) as client:
        client.get('/assistant/capabilities')
        # Conversation 1: 2 turns before TTL expiry
        c1_t1 = client.post('/assistant/query', json={'requestId': 'c1-1', 'scopeKey': SCOPE, 'message': '酵母相关的方法有哪些？'}).json()
        cid1 = c1_t1['conversationId']
        stale_cursor = c1_t1['methodSearch']['nextCursor']
        assert stale_cursor
        c1_t2 = client.post(
            '/assistant/query',
            json={'requestId': 'c1-2', 'scopeKey': SCOPE, 'conversationId': cid1, 'message': '查看元件32'},
        ).json()
        assert c1_t2['status'] == 'answer'

        # Create 2 more conversations so cid1 is evicted from RAM (owner_sessions=2)
        c2 = client.post('/assistant/query', json={'requestId': 'c2-1', 'scopeKey': SCOPE, 'message': '查看元件32'}).json()
        c3 = client.post('/assistant/query', json={'requestId': 'c3-1', 'scopeKey': SCOPE, 'message': '查看元件32'}).json()
        assert c2['conversationId'] != cid1 and c3['conversationId'] != cid1

        # Also advance clock beyond TTL (1800s)
        now[0] = 2000.0
        assert client.get(f'/assistant/conversations/{cid1}', params={'scopeKey': SCOPE}).json()['resumable'] is True

        # Replaying an already-stored requestId after eviction returns 409 request_expired
        replayed = client.post(
            '/assistant/query',
            json={'requestId': 'c1-1', 'scopeKey': SCOPE, 'conversationId': cid1, 'message': '酵母相关的方法有哪些？'},
        )
        assert replayed.status_code == 409
        assert replayed.json()['code'] == 'request_expired'

        # Passing an expired pre-eviction pageCursor returns 409 page_expired without evicting active RAM sessions
        bad_page = client.post(
            '/assistant/query',
            json={
                'requestId': 'c1-bad-cursor',
                'scopeKey': SCOPE,
                'conversationId': cid1,
                'message': '酵母相关的方法有哪些？',
                'pageCursor': stale_cursor,
            },
        )
        assert bad_page.status_code == 409
        assert bad_page.json()['code'] == 'page_expired'

        # 3rd turn succeeds (exact turn count: 2 + 1 == 3, proving no double-counting)
        c1_t3 = client.post(
            '/assistant/query',
            json={'requestId': 'c1-3', 'scopeKey': SCOPE, 'conversationId': cid1, 'message': '查看元件32'},
        )
        assert c1_t3.status_code == 200
        # Now at conversation_turns=3 -> resumable must be False and 4th turn gets 409 conversation_limit
        assert client.get(f'/assistant/conversations/{cid1}', params={'scopeKey': SCOPE}).json()['resumable'] is False
        c1_t4 = client.post(
            '/assistant/query',
            json={'requestId': 'c1-4', 'scopeKey': SCOPE, 'conversationId': cid1, 'message': '查看元件32'},
        )
        assert c1_t4.status_code == 409
        assert c1_t4.json()['code'] == 'conversation_limit'


def test_v2_pre_upgrade_sqlite_schema_auto_migrates_rebuilds_context_and_guards_stale_candidates(tmp_path):
    db_path = tmp_path / 'legacy_schema.sqlite3'
    owner = 'browser-owner-legacy'
    cid_ans = 'conv-preupgrade-answer'
    cid_clar = 'conv-preupgrade-clarify'

    with sqlite3.connect(db_path) as db:
        db.executescript('''
            CREATE TABLE conversations (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, scope TEXT NOT NULL,
                title TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE turns (
                conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                sequence INTEGER NOT NULL, request_id TEXT NOT NULL,
                query_json TEXT NOT NULL, answer_json TEXT NOT NULL,
                created_at TEXT NOT NULL, body_bytes INTEGER NOT NULL,
                PRIMARY KEY (conversation_id, sequence),
                UNIQUE (conversation_id, request_id)
            );
        ''')
        empty_cov = {
            'direct': {'loaded': 0, 'total': None, 'hasMore': False, 'indexPartial': False},
            'context': {'loaded': 0, 'total': None, 'hasMore': False, 'indexPartial': False},
            'records': {'loaded': 0, 'total': None, 'hasMore': False},
        }
        q1 = json.dumps({'requestId': 'old-1', 'scopeKey': SCOPE, 'conversationId': cid_ans, 'message': '查看元件32'})
        a1 = json.dumps({
            'requestId': 'old-1',
            'scopeKey': SCOPE,
            'conversationId': cid_ans,
            'status': 'answer',
            'summary': '元件 32 概览',
            'candidates': [],
            'sources': [{'sourceId': 'part:32', 'entityType': 'part', 'entityId': '32', 'label': 'BCD8'}],
            'facts': [],
            'experimentDetails': [],
            'coverage': empty_cov,
            'notices': [],
            'partOverview': {'partId': '32', 'functionality': 'promoter', 'sequenceLength': 4},
        })
        db.execute(
            'INSERT INTO conversations VALUES (?, ?, ?, ?, ?, ?)',
            (cid_ans, owner, SCOPE, '查看元件32', '2026-12-08T00:00:00Z', '2026-12-08T00:00:00Z'),
        )
        db.execute(
            'INSERT INTO turns VALUES (?, ?, ?, ?, ?, ?, ?)',
            (cid_ans, 1, 'old-1', q1, a1, '2026-12-08T00:00:00Z', len(q1) + len(a1)),
        )

        q2 = json.dumps({'requestId': 'old-c1', 'scopeKey': SCOPE, 'conversationId': cid_clar, 'message': '查找 BCD'})
        a2 = json.dumps({
            'requestId': 'old-c1',
            'scopeKey': SCOPE,
            'conversationId': cid_clar,
            'status': 'clarification',
            'summary': '请选择元件',
            'candidates': [
                {'candidateId': 'cand-old-1', 'type': 'part', 'id': '32', 'name': 'BCD8'},
                {'candidateId': 'cand-old-2', 'type': 'part', 'id': '33', 'name': 'BCD9'},
            ],
            'sources': [],
            'facts': [],
            'experimentDetails': [],
            'coverage': empty_cov,
            'notices': [],
        })
        db.execute(
            'INSERT INTO conversations VALUES (?, ?, ?, ?, ?, ?)',
            (cid_clar, owner, SCOPE, '查找 BCD', '2026-12-08T00:01:00Z', '2026-12-08T00:01:00Z'),
        )
        db.execute(
            'INSERT INTO turns VALUES (?, ?, ?, ?, ?, ?, ?)',
            (cid_clar, 1, 'old-c1', q2, a2, '2026-12-08T00:01:00Z', len(q2) + len(a2)),
        )

    seen_payloads: list[dict] = []

    def model(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode('utf-8'))
        seen_payloads.append(json.loads(body['messages'][1]['content']))
        return _model_reply({
            'kind': 'part_experiments',
            'target': {'mode': 'reference', 'type': 'part', 'source': 'session', 'referenceBasis': 'explicit_previous'},
            'relationshipKinds': ['direct-records', 'context-records'],
            'resultRange': 'all',
        })

    app = create_app(
        _configured(db_path),
        gpcs_transport=httpx.MockTransport(_upstream),
        model_transport=httpx.MockTransport(model),
    )
    with TestClient(app) as client:
        client.cookies.set('gpcs_assistant_browser', owner)
        resp_detail = client.get(f'/assistant/conversations/{cid_ans}', params={'scopeKey': SCOPE})
        assert resp_detail.status_code == 200, resp_detail.text
        detail = resp_detail.json()
        assert detail['resumable'] is True
        resumed = client.post(
            '/assistant/query',
            json={'requestId': 'new-2', 'scopeKey': SCOPE, 'conversationId': cid_ans, 'message': '它有哪些实验？'},
        )
        assert resumed.status_code == 200
        assert seen_payloads[0]['currentObject'] == {'type': 'part', 'id': '32'}
        assert len(seen_payloads[0]['recentTurns']) == 1

        # Clicking an old pre-upgrade clarification candidate returns 409 candidate_changed
        stale_click = client.post(
            '/assistant/query',
            json={
                'requestId': 'new-c2',
                'scopeKey': SCOPE,
                'conversationId': cid_clar,
                'message': '选择：BCD8',
                'selection': {'candidateId': 'cand-old-1'},
            },
        )
        assert stale_click.status_code == 409
        assert stale_click.json()['code'] == 'candidate_changed'

        # Forged unknown candidateId still returns 422 invalid_request
        forged_click = client.post(
            '/assistant/query',
            json={
                'requestId': 'new-c3',
                'scopeKey': SCOPE,
                'conversationId': cid_clar,
                'message': '选择：forged',
                'selection': {'candidateId': 'forged-unknown'},
            },
        )
        assert forged_click.status_code == 422
        assert forged_click.json()['code'] == 'invalid_request'


def test_v2_revocation_persists_across_restart_isolates_scopes_and_handles_sqlite_locks(tmp_path):
    db_path = tmp_path / 'revoke.sqlite3'
    revoked = [False]

    def controlled(request: httpx.Request) -> httpx.Response:
        if revoked[0] and '/detail/' in request.url.path:
            return httpx.Response(403)
        return _upstream(request)

    def model(request: httpx.Request) -> httpx.Response:
        return _model_reply({
            'kind': 'object_details',
            'target': {'mode': 'id', 'type': 'part', 'source': 'user_text', 'id': '32'},
        })

    # Seed another scope sharing the same SQLite DB
    with TestClient(
        create_app(
            _configured(db_path, scope_key='other-scope'),
            gpcs_transport=httpx.MockTransport(_upstream),
            model_transport=httpx.MockTransport(model),
        )
    ) as other_scope_client:
        other_scope_client.get('/assistant/capabilities')
        other_ans = other_scope_client.post(
            '/assistant/query',
            json={'requestId': 'os1', 'scopeKey': 'other-scope', 'message': '查看元件32'},
        ).json()
        other_cid = other_ans['conversationId']
        other_owner = other_scope_client.cookies.get('gpcs_assistant_browser')

    # Main scope: create conv, lock SQLite exclusively, trigger 403 revocation, unlock, verify durability
    app = create_app(
        _configured(db_path),
        gpcs_transport=httpx.MockTransport(controlled),
        model_transport=httpx.MockTransport(model),
    )
    with TestClient(app) as client:
        client.get('/assistant/capabilities')
        # Create TWO pre-revoke conversations to verify multi-item GET /conversations flushes cleanly
        a1 = client.post('/assistant/query', json={'requestId': 'r1', 'scopeKey': SCOPE, 'message': '查看元件32'}).json()
        cid = a1['conversationId']
        a1_second = client.post('/assistant/query', json={'requestId': 'r1-b', 'scopeKey': SCOPE, 'message': '查看元件32'}).json()
        cid_second = a1_second['conversationId']
        assert cid_second != cid
        owner = client.cookies.get('gpcs_assistant_browser')

        acquired, release = Event(), Event()

        def hold_lock():
            with sqlite3.connect(db_path) as db:
                db.execute('BEGIN EXCLUSIVE')
                acquired.set()
                release.wait(5)
                db.rollback()

        with ThreadPoolExecutor(max_workers=1) as pool:
            lock_future = pool.submit(hold_lock)
            assert acquired.wait(3)
            try:
                revoked[0] = True
                denied = client.post(
                    '/assistant/query',
                    json={'requestId': 'r2', 'scopeKey': SCOPE, 'conversationId': cid, 'message': '查看元件32'},
                )
                assert denied.status_code == 403
                # Even while DB lock prevented immediate SQLite update, in-memory pending revoke blocks resuming
                revoked[0] = False
                blocked = client.post(
                    '/assistant/query',
                    json={'requestId': 'r3', 'scopeKey': SCOPE, 'conversationId': cid, 'message': '查看元件32'},
                )
                assert blocked.status_code == 409
                assert blocked.json()['code'] == 'conversation_expired'
            finally:
                release.set()
                lock_future.result(3)

        # After lock clears, GET /conversations (multi-item) flushes revocation BEFORE listing so EVERY pre-revoke item is False
        listing = client.get('/assistant/conversations', params={'scopeKey': SCOPE}).json()
        by_cid = {item['conversationId']: item['resumable'] for item in listing['items']}
        assert by_cid[cid] is False
        assert by_cid[cid_second] is False
        assert client.get(f'/assistant/conversations/{cid}', params={'scopeKey': SCOPE}).json()['resumable'] is False
        assert client.get(f'/assistant/conversations/{cid_second}', params={'scopeKey': SCOPE}).json()['resumable'] is False
        # Brand-new conversation created after recovery is resumable
        post_recover = client.post(
            '/assistant/query',
            json={'requestId': 'r-new', 'scopeKey': SCOPE, 'message': '查看元件32'},
        ).json()
        new_cid = post_recover['conversationId']
        assert client.get(f'/assistant/conversations/{new_cid}', params={'scopeKey': SCOPE}).json()['resumable'] is True

    # Restart both scopes and verify: revoked cid stays False, new_cid stays True, other_scope stays True
    with TestClient(
        create_app(
            _configured(db_path),
            gpcs_transport=httpx.MockTransport(_upstream),
            model_transport=httpx.MockTransport(model),
        )
    ) as restarted:
        restarted.cookies.set('gpcs_assistant_browser', owner)
        assert restarted.get(f'/assistant/conversations/{cid}', params={'scopeKey': SCOPE}).json()['resumable'] is False
        assert restarted.post(
            '/assistant/query',
            json={'requestId': 'r4', 'scopeKey': SCOPE, 'conversationId': cid, 'message': '查看元件32'},
        ).json()['code'] == 'conversation_expired'
        assert restarted.get(f'/assistant/conversations/{new_cid}', params={'scopeKey': SCOPE}).json()['resumable'] is True

    with TestClient(
        create_app(
            _configured(db_path, scope_key='other-scope'),
            gpcs_transport=httpx.MockTransport(_upstream),
            model_transport=httpx.MockTransport(model),
        )
    ) as other_restarted:
        other_restarted.cookies.set('gpcs_assistant_browser', other_owner)
        assert other_restarted.get(
            f'/assistant/conversations/{other_cid}', params={'scopeKey': 'other-scope'}
        ).json()['resumable'] is True


def test_v2_sqlite_lock_during_restore_returns_503_not_409_and_cross_owner_is_rejected(tmp_path):
    db_path = tmp_path / 'lock_restore.sqlite3'

    def model(request: httpx.Request) -> httpx.Response:
        return _model_reply({
            'kind': 'object_details',
            'target': {'mode': 'id', 'type': 'part', 'source': 'user_text', 'id': '32'},
        })

    with TestClient(
        create_app(
            _configured(db_path),
            gpcs_transport=httpx.MockTransport(_upstream),
            model_transport=httpx.MockTransport(model),
        )
    ) as first:
        first.get('/assistant/capabilities')
        cid = first.post('/assistant/query', json={'requestId': 'l1', 'scopeKey': SCOPE, 'message': '查看元件32'}).json()['conversationId']
        owner = first.cookies.get('gpcs_assistant_browser')

    with TestClient(
        create_app(
            _configured(db_path),
            gpcs_transport=httpx.MockTransport(_upstream),
            model_transport=httpx.MockTransport(model),
        )
    ) as second:
        second.get('/assistant/capabilities')
        # Different browser cookie cannot resume owner's conversation
        foreign = second.post(
            '/assistant/query',
            json={'requestId': 'f1', 'scopeKey': SCOPE, 'conversationId': cid, 'message': '查看元件32'},
        )
        assert foreign.status_code == 409
        assert foreign.json()['code'] == 'conversation_expired'

        second.cookies.set('gpcs_assistant_browser', owner)
        acquired, release = Event(), Event()

        def hold_lock():
            with sqlite3.connect(db_path) as db:
                db.execute('BEGIN EXCLUSIVE')
                acquired.set()
                release.wait(5)
                db.rollback()

        with ThreadPoolExecutor(max_workers=1) as pool:
            lock_future = pool.submit(hold_lock)
            assert acquired.wait(3)
            try:
                locked = second.post(
                    '/assistant/query',
                    json={'requestId': 'l2', 'scopeKey': SCOPE, 'conversationId': cid, 'message': '查看元件32'},
                )
                assert locked.status_code == 503
                assert locked.json()['code'] == 'history_unavailable'
            finally:
                release.set()
                lock_future.result(3)


def test_v2_state_json_utf8_bytes_are_counted_against_history_body_bytes(tmp_path):
    db_path = tmp_path / 'capacity.sqlite3'

    def model(request: httpx.Request) -> httpx.Response:
        return _model_reply({
            'kind': 'object_details',
            'target': {'mode': 'id', 'type': 'part', 'source': 'user_text', 'id': '32'},
        })

    # First measure turn + state sizes in an unbounded store, then set history_body_bytes
    # strictly between body_bytes and (body_bytes + state_bytes) to prove state_bytes is enforced.
    probe_db = tmp_path / 'probe.sqlite3'
    with TestClient(
        create_app(
            _configured(probe_db),
            gpcs_transport=httpx.MockTransport(_upstream),
            model_transport=httpx.MockTransport(model),
        )
    ) as probe:
        probe.get('/assistant/capabilities')
        probe.post('/assistant/query', json={'requestId': 'p1', 'scopeKey': SCOPE, 'message': '查看元件32'})
    with sqlite3.connect(probe_db) as db:
        turn_bytes = db.execute('SELECT body_bytes FROM turns').fetchone()[0]
        state_bytes = db.execute('SELECT state_bytes FROM conversations').fetchone()[0]
    assert state_bytes > 0

    tight_limit = turn_bytes + state_bytes - 1
    with TestClient(
        create_app(
            _configured(db_path, history_body_bytes=tight_limit),
            gpcs_transport=httpx.MockTransport(_upstream),
            model_transport=httpx.MockTransport(model),
        )
    ) as tight:
        tight.get('/assistant/capabilities')
        ans = tight.post('/assistant/query', json={'requestId': 'p1', 'scopeKey': SCOPE, 'message': '查看元件32'}).json()
        assert 'history_not_saved' in {n['code'] for n in ans['notices']}
        assert tight.get('/assistant/conversations', params={'scopeKey': SCOPE}).json()['total'] == 0


def test_v2_session_state_roundtrip_preserves_calibration_experiment_conditions_ids_names_and_steps():
    from assistant.application.conversation.Reply import ReplyOptions
    from assistant.application.conversation.SessionState import (
        ActiveTask,
        CandidateDigest,
        PendingChoice,
        QueryState,
        TurnDigest,
        deserialize_query_state,
        serialize_query_state,
    )
    from assistant.application.query.AgentProtocol import ObjectDetailsCall, GroundedTarget
    from assistant.application.query.QueryPlan import ObjectAction, Presentation, QueryPlan, Target

    call = ObjectDetailsCall(target=GroundedTarget(mode='id', type='calibration', source='user_text', id='12'))
    plan = QueryPlan(
        action=ObjectAction(tool='experiment_method', target=Target(mode='id', type='experiment', id='7')),
        presentation=Presentation(format='default'),
    )
    state = QueryState(
        current={'type': 'calibration', 'id': '12', 'name': 'Cal12'},
        active_task=ActiveTask(
            status='awaiting_candidate',
            base_call=call,
            bound_target={'type': 'calibration', 'id': '12'},
            missing_target='calibration',
            origin_page={'type': 'calibration', 'id': '12'},
            origin_question='查看校准12',
        ),
        recent_turns=[
            TurnDigest(
                turn=1,
                user_message='查看校准12',
                page_object={'type': 'calibration', 'id': '12'},
                status='clarification',
                tool='object_details',
                summary_hint='请选择',
                verified_entities=({'type': 'calibration', 'id': '12'},),
                offered_candidates=(
                    CandidateDigest(candidate_id='cand-cal', entity_type='calibration', entity_id='12', name='Cal12'),
                ),
            ),
        ],
        pending=PendingChoice(
            question='只列实验编号和名称，查看步骤',
            intent='experiment_conditions',
            candidates={'cand-cal': {'type': 'calibration', 'id': '12', 'name': 'Cal12'}},
            reply=ReplyOptions(language='zh', style='ids_names', methodContent='steps'),
            plan=plan,
            terminal_call=call,
        ),
    )
    raw = serialize_query_state(state, max_bytes=65536)
    assert raw is not None
    restored = deserialize_query_state(raw)
    assert restored is not None
    assert restored.current == {'type': 'calibration', 'id': '12', 'name': 'Cal12'}
    assert restored.active_task is not None and restored.active_task.missing_target == 'calibration'
    assert restored.pending is not None
    assert restored.pending.intent == 'experiment_conditions'
    assert restored.pending.reply == ReplyOptions(language='zh', style='ids_names', methodContent='steps')
    assert restored.pending.plan == plan

    # Trimming under tight max_bytes keeps valid JSON and never mutates the live state
    orig_turns = list(state.recent_turns)
    trimmed_raw = serialize_query_state(state, max_bytes=len(raw.encode('utf-8')) - 20)
    assert state.recent_turns == orig_turns
    if trimmed_raw is not None:
        assert len(trimmed_raw.encode('utf-8')) <= len(raw.encode('utf-8')) - 20
        assert deserialize_query_state(trimmed_raw) is not None

    # Corrupted and future-version payloads degrade cleanly to None
    assert deserialize_query_state('{"version": 999}') is None
    assert deserialize_query_state('{broken') is None


def test_v2_delete_scope_mismatch_and_corrupt_snapshot_fallback(tmp_path):
    db_path = tmp_path / 'corrupt_delete.sqlite3'
    seen_payloads: list[dict] = []

    def model(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode('utf-8'))
        seen_payloads.append(json.loads(body['messages'][1]['content']))
        return _model_reply({
            'kind': 'object_details',
            'target': {'mode': 'id', 'type': 'part', 'source': 'user_text', 'id': '32'},
        })

    with TestClient(
        create_app(
            _configured(db_path),
            gpcs_transport=httpx.MockTransport(_upstream),
            model_transport=httpx.MockTransport(model),
        )
    ) as first:
        first.get('/assistant/capabilities')
        cid_corrupt = first.post('/assistant/query', json={'requestId': 'd1', 'scopeKey': SCOPE, 'message': '查看元件32'}).json()['conversationId']
        cid_deleted = first.post('/assistant/query', json={'requestId': 'd2', 'scopeKey': SCOPE, 'message': '查看元件32'}).json()['conversationId']
        owner = first.cookies.get('gpcs_assistant_browser')
        assert first.delete(f'/assistant/conversations/{cid_deleted}', params={'scopeKey': SCOPE}).status_code == 200

    # Corrupt state_json to an unsupported version on disk; resume must safely rebuild from archived turns
    with sqlite3.connect(db_path) as db:
        db.execute('UPDATE conversations SET state_json = ? WHERE id = ?', ('{"version": 99}', cid_corrupt))

    with TestClient(
        create_app(
            _configured(db_path),
            gpcs_transport=httpx.MockTransport(_upstream),
            model_transport=httpx.MockTransport(model),
        )
    ) as second:
        second.cookies.set('gpcs_assistant_browser', owner)
        # Deleted conversation cannot resume
        deleted_resp = second.post(
            '/assistant/query',
            json={'requestId': 'd-after', 'scopeKey': SCOPE, 'conversationId': cid_deleted, 'message': '查看元件32'},
        )
        assert deleted_resp.status_code == 409
        assert deleted_resp.json()['code'] == 'conversation_expired'

        # Corrupted snapshot falls back cleanly to turn rebuild and keeps currentObject
        seen_payloads.clear()
        rebuilt_resp = second.post(
            '/assistant/query',
            json={'requestId': 'c-after', 'scopeKey': SCOPE, 'conversationId': cid_corrupt, 'message': '再看一遍'},
        )
        assert rebuilt_resp.status_code == 200
        assert seen_payloads[0]['currentObject'] == {'type': 'part', 'id': '32'}

    # Wrong scopeKey cannot resume
    with TestClient(
        create_app(
            _configured(db_path, scope_key='different-scope'),
            gpcs_transport=httpx.MockTransport(_upstream),
            model_transport=httpx.MockTransport(model),
        )
    ) as other_scope:
        other_scope.cookies.set('gpcs_assistant_browser', owner)
        wrong_scope = other_scope.post(
            '/assistant/query',
            json={'requestId': 'ws-1', 'scopeKey': 'different-scope', 'conversationId': cid_corrupt, 'message': '查看元件32'},
        )
        assert wrong_scope.status_code == 409
        assert wrong_scope.json()['code'] == 'conversation_expired'
