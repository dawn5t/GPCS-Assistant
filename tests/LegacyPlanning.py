"""Frozen model proposals for legacy retrieval tests, not language-understanding evidence.

The static questions preserve the older retrieval, permission and history scenarios.
Unknown questions fail explicitly; planner acceptance tests supply their own transport.
"""
import json
from copy import deepcopy
from pathlib import Path

import httpx
from pydantic import HttpUrl

PLANS = json.loads(Path(__file__).with_name('LegacyPlans.json').read_text(encoding='utf-8'))


def planned_app(factory, config, **kwargs):
    summary_transport = kwargs.pop('model_transport', None)
    legacy_transport = kwargs.get('gpcs_transport')
    if legacy_transport is not None:
        async def legacy_service(request):
            # Existing fixture servers predate the optional experiment summary route.
            # Their generic detail handler is not an implementation of this new API.
            if request.url.path.startswith('/api/part/') and request.url.path.endswith('/experiments'):
                return httpx.Response(404, json={'detail': 'Not Found'})
            return await legacy_transport.handle_async_request(request)
        kwargs['gpcs_transport'] = httpx.MockTransport(legacy_service)
    async def respond(request):
        body = json.loads(request.content)
        if 'QueryPlan' not in body['messages'][0]['content']:
            if summary_transport is None:
                return httpx.Response(503)
            return await summary_transport.handle_async_request(request)
        payload = json.loads(body['messages'][1]['content'])
        message = payload['message']
        if message not in PLANS:
            raise AssertionError(f'Legacy fixture needs an explicit plan for {message!r}')
        # Context substitution belongs to this request and cannot mutate the shared fixture.
        plan = deepcopy(PLANS[message])
        target = plan['action'].get('target')
        if target and target['type'] == '$context':
            obj = payload.get('pageObject') or payload.get('previousObject')
            if obj:
                target['type'] = obj['type']
            else:
                plan['action'] = {'tool': 'clarification', 'reason': 'target'}
        if config.model_protocol == 'ollama':
            return httpx.Response(200, json={'message':{'content':json.dumps(plan)},'done':True})
        return httpx.Response(200, json={'choices':[{'finish_reason':'stop','message':{'content':json.dumps(plan)}}]})
    # Preserve the caller-owned settings object: some tests change budgets after startup.
    config.model_url = config.model_url or HttpUrl('http://fixture-model/v1')
    config.model_name = config.model_name or 'frozen-plan'
    config.query_orchestrator_mode = 'legacy'
    return factory(config, model_transport=httpx.MockTransport(respond), **kwargs)


def association_identities(result):
    if result is None:
        return None
    return {'partId': result['partId'], 'experiments': [
        {'experimentId': item['experimentId'], 'relationshipKinds': item['relationshipKinds']}
        for item in result['experiments']]}
