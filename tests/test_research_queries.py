import asyncio
import httpx
import pytest
from fastapi.testclient import TestClient

from assistant.App import create_app
from test_query import ask, configured


def method_fixture(request):
    assert request.method == 'GET'
    if request.url.path == '/api/part/view':
        return httpx.Response(200, json={'items': []})
    if request.url.path == '/api/method/detail/3':
        return httpx.Response(200, json={
            'ID': 3, 'name': '酿酒酵母流式检测', 'date': '2026-11-10',
            'operations': [{'name': '记录读数', 'description': '保留原始流式记录。'}],
            'references': [],
        })
    if request.url.path == '/api/method/view':
        term = request.url.params['filter'].removeprefix('name#')
        items = [{'ID': 3, 'name': '酿酒酵母流式检测'}] if term in ('酵母', '流式检测') else []
        return httpx.Response(200, json={'items': items})
    if request.url.path in ('/api/experiment/detail/1', '/api/experiment/detail/2'):
        identity = int(request.url.path.rsplit('/', 1)[-1])
        return httpx.Response(200, json={
            'ID': identity, 'name': f'实验样例 {identity}', 'records': [],
            'methodID': 3 if identity == 1 else None,
        })
    return httpx.Response(404)


def test_method_steps_and_source_can_be_read_from_any_page():
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(method_fixture))) as client:
        response = ask(client, message='方法3的步骤是什么？', pageObject=None)
        assert response.status_code == 200
        answer = response.json()
        assert answer['status'] == 'answer'
        assert '保留原始流式记录。' in answer['summary']
        assert answer['sources'] == [
            {'sourceId': 'method:3', 'entityType': 'method', 'entityId': '3', 'label': '酿酒酵母流式检测'},
        ]


def test_yeast_method_discovery_returns_catalog_sources_without_claiming_recorded_use():
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(method_fixture))) as client:
        answer = ask(client, message='我想知道酵母的一些实验方法', pageObject=None).json()
        assert answer['status'] == 'answer'
        assert '方法标题' in answer['summary']
        assert '酿酒酵母流式检测' in answer['summary']
        assert [source['sourceId'] for source in answer['sources']] == ['method:3']


def test_experiment_method_uses_only_registered_method_and_survives_history_read():
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(method_fixture))) as client:
        answer = ask(client, message='实验1用了什么方法？', pageObject=None).json()
        assert '保留原始流式记录。' in answer['summary']
        assert [source['sourceId'] for source in answer['sources']] == ['experiment:1', 'method:3']
        history = client.get('/assistant/conversations/' + answer['conversationId'], params={'scopeKey': 'fixture-v1'})
        assert history.status_code == 200
        assert history.json()['turns'][0]['answer']['sources'] == answer['sources']
        missing = ask(client, requestId='missing-method', message='实验2用了什么方法？', pageObject=None).json()
        assert missing['status'] == 'empty'
        assert '未登记' in missing['summary']
        assert [source['sourceId'] for source in missing['sources']] == ['experiment:2']


@pytest.mark.parametrize('count,status', [(0, 'empty'), (8, 'answer'), (9, 'partial')])
def test_method_title_limits_and_body_only_match(count, status):
    def upstream(request):
        if request.url.path == '/api/method/view':
            return httpx.Response(200, json={'items': [{'ID': i, 'name': f'酵母 {i}'} for i in range(1, count + 1)]})
        if request.url.path.startswith('/api/method/detail/'):
            identity = int(request.url.path.rsplit('/', 1)[-1])
            return httpx.Response(200, json={'ID': identity, 'name': f'酵母 {identity}', 'operations': []})
        return method_fixture(request)
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(upstream))) as client:
        answer = ask(client, message='我想知道酵母的一些实验方法', pageObject=None).json()
        assert answer['status'] == status
        assert len(answer['sources']) == min(count, 8)
        assert '标题' in answer['summary']
        if count == 0:
            assert '未检索步骤正文' in answer['summary']


def test_long_steps_keep_complete_markdown_and_explicit_target_wins():
    table = '| A | B |\n|---|---|\n| 0 | 1 |\n\n第二段原文。'
    def upstream(request):
        if request.url.path == '/api/method/detail/3':
            return httpx.Response(200, json={'ID': 3, 'name': '酵母方法', 'operations': [
                {'name': '表格', 'description': table}, {'name': '长步骤', 'description': '原文' * 100}]})
        return method_fixture(request)
    with TestClient(create_app(configured(method_text_chars=100), gpcs_transport=httpx.MockTransport(upstream))) as client:
        answer = ask(client, message='方法3的步骤是什么？', pageObject={'type': 'part', 'id': '32'}).json()
        assert answer['status'] == 'partial'
        assert table in answer['summary']
        assert '长步骤' in answer['summary'] and '原文' * 100 not in answer['summary']
        assert [s['sourceId'] for s in answer['sources']] == ['method:3']
        assert any(n['code'] == 'method_text_limit' for n in answer['notices'])


@pytest.mark.parametrize('failure,status', [(404, 200), (503, 200), (401, 401), (403, 403)])
def test_registered_method_failures_preserve_only_verified_experiment(failure, status):
    def upstream(request):
        if request.url.path == '/api/method/detail/3':
            return httpx.Response(failure)
        return method_fixture(request)
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(upstream))) as client:
        response = ask(client, message='实验1用了什么方法？', pageObject=None)
        assert response.status_code == status
        if status == 200:
            assert response.json()['status'] == 'partial'
            assert [s['sourceId'] for s in response.json()['sources']] == ['experiment:1']
        else:
            assert 'sources' not in response.json()


def test_method_timeout_with_and_without_experiment_evidence():
    def upstream(request):
        if request.url.path == '/api/method/detail/3':
            raise httpx.ReadTimeout('fixture')
        return method_fixture(request)
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(upstream))) as client:
        linked = ask(client, message='实验1用了什么方法？', pageObject=None)
        assert linked.json()['status'] == 'partial'
        direct = ask(client, requestId='direct-timeout', message='方法3的步骤', pageObject=None)
        assert direct.status_code == 504


def test_experiment_method_followup_without_page_or_model():
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(method_fixture))) as client:
        first = ask(client, message='实验1的概览', pageObject=None).json()
        response = ask(client, requestId='follow-method', conversationId=first['conversationId'], message='它用了什么方法？', pageObject=None)
        assert response.status_code == 200
        assert [s['sourceId'] for s in response.json()['sources']] == ['experiment:1', 'method:3']


@pytest.mark.parametrize('revoked', ['method', 'experiment'])
def test_method_history_restart_cache_and_revocation(tmp_path, revoked):
    denied = False
    def upstream(request):
        if denied and request.url.path.startswith(f'/api/{revoked}/detail/'):
            return httpx.Response(403)
        return method_fixture(request)
    config = configured(history_path=tmp_path / 'methods.sqlite3')
    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(upstream))) as client:
        first = ask(client, message='实验1用了什么方法？', pageObject=None).json()
        cached = ask(client, message='实验1用了什么方法？', pageObject=None).json()
        assert first == cached
        cookies = dict(client.cookies)
    with TestClient(create_app(config, gpcs_transport=httpx.MockTransport(upstream))) as restarted:
        restarted.cookies.update(cookies)
        path = '/assistant/conversations/' + first['conversationId']
        history = restarted.get(path, params={'scopeKey': 'fixture-v1'})
        assert history.status_code == 200 and history.json()['resumable'] is False
        assert history.json()['turns'][0]['answer'] == first
        denied = True
        assert restarted.get(path, params={'scopeKey': 'fixture-v1'}).status_code == 403
        listing = restarted.get('/assistant/conversations', params={'scopeKey': 'fixture-v1'})
        assert listing.status_code == 403 and 'items' not in listing.json()


@pytest.mark.parametrize('change', ['rename', 'missing'])
def test_cross_page_same_method_names_recheck_candidate_selection(change):
    changed = False
    def upstream(request):
        if request.url.path == '/api/method/view':
            page = int(request.url.params['pageIndex'])
            return httpx.Response(200, json={'items': [{'ID': page, 'name': '重复方法'}] if page < 3 else []})
        if request.url.path.startswith('/api/method/detail/'):
            if changed and change == 'missing':
                return httpx.Response(404)
            identity = int(request.url.path.rsplit('/', 1)[-1])
            return httpx.Response(200, json={'ID': identity, 'name': '新名称' if changed else '重复方法', 'operations': []})
        return method_fixture(request)
    with TestClient(create_app(configured(page_size=1, name_search_pages=3), gpcs_transport=httpx.MockTransport(upstream))) as client:
        first = ask(client, message='方法「重复方法」', pageObject=None).json()
        assert first['status'] == 'clarification' and len(first['candidates']) == 2
        changed = True
        response = ask(client, message='选择', requestId='select-method', conversationId=first['conversationId'],
                       selection={'candidateId': first['candidates'][0]['candidateId']}, pageObject=None)
        assert response.json()['status'] == 'clarification'
        assert response.json()['sources'] == []


@pytest.mark.parametrize('message', ['酵母有哪些实验方法', '方法「酿酒酵母流式检测」的步骤', 'method 3 steps'])
def test_common_method_phrasings(message):
    def upstream(request):
        if request.url.path == '/api/method/view':
            return httpx.Response(200, json={'items': [{'ID': 3, 'name': '酿酒酵母流式检测'}]})
        return method_fixture(request)
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(upstream))) as client:
        response = ask(client, message=message, pageObject=None)
        assert response.status_code == 200
        assert response.json()['status'] == 'answer'
        assert response.json()['sources'][0]['sourceId'] == 'method:3'


def test_unfinished_method_catalog_is_partial():
    def upstream(request):
        if request.url.path == '/api/method/view':
            return httpx.Response(200, json={'items': [{'ID': 3, 'name': '酿酒酵母流式检测'}]})
        return method_fixture(request)
    with TestClient(create_app(configured(page_size=1, name_search_pages=1), gpcs_transport=httpx.MockTransport(upstream))) as client:
        response = ask(client, message='我想知道酵母的一些实验方法', pageObject=None).json()
        assert response['status'] == 'partial' and len(response['sources']) == 1


@pytest.mark.parametrize('problem', ['missing', 'null', 'invalid'])
def test_method_malformed_steps_are_not_reported_as_empty(problem):
    def upstream(request):
        if request.url.path == '/api/method/detail/3':
            record = {'ID': 3, 'name': '酵母方法'}
            if problem != 'missing':
                record['operations'] = None if problem == 'null' else [{'name': 'title', 'description': 4}]
            return httpx.Response(200, json=record)
        return method_fixture(request)
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(upstream))) as client:
        assert ask(client, message='方法3的步骤', pageObject=None).status_code == 502


def test_cached_method_answer_rechecks_access():
    denied = False
    def upstream(request):
        if denied and request.url.path == '/api/method/detail/3':
            return httpx.Response(403)
        return method_fixture(request)
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(upstream))) as client:
        first = ask(client, message='方法3的步骤', pageObject=None)
        assert first.status_code == 200
        denied = True
        response = ask(client, message='方法3的步骤', pageObject=None)
        assert response.status_code == 403 and 'sources' not in response.json()


@pytest.mark.parametrize('message', ['这个方法的步骤', '这个方法的步骤是什么？', '当前方法的步骤是什么？', 'What are the steps of this method?'])
def test_method_page_context_steps_without_explicit_id(message):
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(method_fixture))) as client:
        response = ask(client, message=message, pageObject={'type': 'method', 'id': '3'})
        assert response.status_code == 200
        assert response.json()['status'] == 'answer'
        assert '保留原始流式记录。' in response.json()['summary']


def test_revocation_blocks_late_method_response_and_history():
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        async def upstream(request):
            if request.url.path == '/api/method/detail/3':
                entered.set()
                await release.wait()
            if request.url.path == '/api/method/detail/4':
                return httpx.Response(403)
            return method_fixture(request)
        app = create_app(configured(), gpcs_transport=httpx.MockTransport(upstream))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://fixture') as client:
            await client.get('/assistant/capabilities')
            delayed = asyncio.create_task(client.post('/assistant/query', json={'requestId':'slow-method', 'scopeKey':'fixture-v1', 'message':'方法3的步骤'}))
            await asyncio.wait_for(entered.wait(), 3)
            denied = await client.post('/assistant/query', json={'requestId':'deny-method', 'scopeKey':'fixture-v1', 'message':'方法4的步骤'})
            assert denied.status_code == 403
            release.set()
            response = await delayed
            assert response.status_code != 200 and 'sources' not in response.json()
            history = await client.get('/assistant/conversations', params={'scopeKey':'fixture-v1'})
            assert history.status_code == 200 and history.json()['items'] == []
    asyncio.run(scenario())


@pytest.mark.parametrize('method_id', [None, 0, '0', ''])
def test_empty_experiment_method_registration(method_id):
    def upstream(request):
        if request.url.path == '/api/experiment/detail/1':
            return httpx.Response(200, json={'ID': 1, 'name': '实验', 'records': [], 'methodID': method_id})
        return method_fixture(request)
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(upstream))) as client:
        answer = ask(client, message='实验1用了什么方法？', pageObject=None).json()
        assert answer['status'] == 'empty' and '未登记' in answer['summary']
        assert [s['sourceId'] for s in answer['sources']] == ['experiment:1']


def test_method_preserves_metadata_and_complete_reference_with_safe_link():
    def upstream(request):
        if request.url.path == '/api/method/detail/3':
            return httpx.Response(200, json={'ID': 3, 'name': '酵母方法', 'date': '2025-01-30', 'author': 'Lab author', 'operations': [],
                'references': [{'type': 'DOI', 'namespace': '10.1038', 'ID': 'paper-id', 'database': 'Nature', 'link': 'https://doi.org/10.1038/paper-id'},
                               {'type': 'URL', 'ID': 'unsafe', 'link': 'javascript:alert(1)'}]})
        return method_fixture(request)
    with TestClient(create_app(configured(), gpcs_transport=httpx.MockTransport(upstream))) as client:
        summary = ask(client, message='方法3的步骤', pageObject=None).json()['summary']
        for text in [r'2025\-01\-30', 'Lab author', 'DOI', r'10\.1038', 'Nature', 'https://doi.org/10.1038/paper-id']:
            assert text in summary
        assert '](' + 'javascript:' not in summary


