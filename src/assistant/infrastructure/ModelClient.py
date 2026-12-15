"""Bounded structured requests to one configured model origin."""
import asyncio
from collections.abc import Sequence
import json
import logging
from time import perf_counter
from uuid import uuid4

import httpx
from pydantic import ValidationError

logger = logging.getLogger('uvicorn.error')

# Cap raw response text retained for same-turn Schema ValidationError feedback;
# never logged and strictly bounded to protect follow-up prompt budgets.
MAX_RAW_TEXT_CHARS = 2000
_ALLOWED_TURN_ROLES = frozenset(('user', 'assistant'))
_OPENCODE_GO_USER_AGENT = 'gpcs-assistant/0.1'
_STRICT_FINISH_PROVIDERS = frozenset(('deepseek', 'openrouter', 'opencode_go'))


class Model:
    def __init__(self,config,transport=None,deadline=None,*,request_id=None,call_limit=None,session_id=None):
        self.config,self.transport=config,transport
        self.calls=0
        self.call_limit = config.model_calls if call_limit is None else call_limit
        self.deadline=deadline or perf_counter()+config.turn_timeout_seconds
        self.request_id = request_id
        self.session_id = (
            session_id.strip() if isinstance(session_id, str) and session_id.strip()
            else (request_id.strip() if isinstance(request_id, str) and request_id.strip() else f'gpcs-{uuid4().hex}')
        )
        self.last_failure = None
        self.last_raw_text: str | None = None
        self.validation_errors: list[str] = []

    async def structured(self, instruction, payload, schema, *, max_output_tokens: int | None = None, timeout_seconds: float | None = None):
        return await self.structured_messages(
            instruction,
            [{'role': 'user', 'content': json.dumps(payload, ensure_ascii=False)}],
            schema,
            max_output_tokens=max_output_tokens,
            timeout_seconds=timeout_seconds,
        )

    async def structured_messages(
        self,
        instruction: str,
        messages: Sequence[dict[str, str]],
        schema,
        *,
        max_output_tokens: int | None = None,
        timeout_seconds: float | None = None,
    ):
        """
        Send a bounded multi-turn structured JSON request without mutating caller messages.

        Caller messages may use only 'user' or 'assistant' roles with nonempty strings.
        """
        self.last_failure = None
        self.last_raw_text = None
        self.validation_errors = []
        if not messages:
            raise ValueError('structured_messages requires at least one turn message.')
        copied_turns: list[dict[str, str]] = []
        for item in messages:
            role = item.get('role') if isinstance(item, dict) else None
            content = item.get('content') if isinstance(item, dict) else None
            if role not in _ALLOWED_TURN_ROLES or not isinstance(content, str) or not content:
                raise ValueError('Each message must have role in (user, assistant) and nonempty string content.')
            copied_turns.append({'role': role, 'content': content})
        if not self.config.model_url or not self.config.model_name or self.calls>=self.call_limit:
            return None
        self.calls+=1
        started = perf_counter()
        status, failure, response_model = None, None, None
        input_tokens, output_tokens = None, None
        wire_messages=[
            {'role':'system','content':instruction+' Return only a JSON object matching this schema: '+json.dumps(schema.model_json_schema())},
            *copied_turns,
        ]
        body={'model':self.config.model_name,'messages':wire_messages,'stream':False}
        if self.config.model_protocol=='openai':
            path='/chat/completions'; body['response_format']={'type':'json_object'}; body['temperature']=0
        else:
            path='/api/chat'; body['format']=schema.model_json_schema(); body['options']={'temperature':0}
        if self.config.model_provider == 'deepseek':
            body['thinking'] = {'type': 'disabled'}
        elif self.config.model_provider == 'openrouter':
            body['reasoning'] = {'enabled': False}
            body['provider'] = {'require_parameters': True}
        elif self.config.model_provider == 'opencode_go':
            body['reasoning_effort'] = 'none'
        if self.config.model_provider == 'local' and max_output_tokens is not None:
            if self.config.model_protocol == 'openai':
                body['max_tokens'] = max_output_tokens
            else:
                body['options']['num_predict'] = max_output_tokens
        headers={}
        if self.config.model_provider == 'deepseek':
            credential = self.config.model_deepseek_api_key
        elif self.config.model_provider == 'opencode_go':
            credential = self.config.model_opencode_go_api_key
            headers['User-Agent'] = _OPENCODE_GO_USER_AGENT
            headers['x-opencode-session'] = self.session_id
        else:
            credential = self.config.model_api_key
        if credential:
            headers['Authorization']='Bearer '+credential.get_secret_value()
        try:
            remaining = min(timeout_seconds if timeout_seconds is not None else self.config.model_timeout, self.config.model_timeout, self.deadline-perf_counter()-min(self.config.response_reserve_seconds,self.config.turn_timeout_seconds/2))
            if remaining <= 0:
                failure = 'deadline'
                return None
            async with asyncio.timeout(remaining):
                async with httpx.AsyncClient(transport=self.transport,trust_env=False,follow_redirects=False) as client:
                    async with client.stream('POST',str(self.config.model_url).rstrip('/')+path,json=body,headers=headers,timeout=max(0.01,min(self.config.model_timeout,self.deadline-perf_counter()-0.1))) as response:
                        status = response.status_code
                        response.raise_for_status()
                        chunks,size=[],0
                        async for chunk in response.aiter_bytes():
                            size+=len(chunk)
                            if size>self.config.response_bytes:
                                failure = 'response_size'
                                return None
                            chunks.append(chunk)
                        data=json.loads(b''.join(chunks))
            response_model = data.get('model')
            usage = data.get('usage') or {}
            if self.config.model_protocol == 'openai':
                input_tokens, output_tokens = usage.get('prompt_tokens'), usage.get('completion_tokens')
                choice = data['choices'][0]
                finish = choice.get('finish_reason')
                if finish not in (None, 'stop') or (self.config.model_provider in _STRICT_FINISH_PROVIDERS and finish != 'stop'):
                    failure = 'incomplete_output'
                    return None
                text = choice['message']['content']
            else:
                input_tokens, output_tokens = data.get('prompt_eval_count'), data.get('eval_count')
                if data.get('done') is False or data.get('done_reason') not in (None, 'stop'):
                    failure = 'incomplete_output'
                    return None
                text = data['message']['content']
            if not isinstance(text, str):
                failure = 'TypeError'
                return None
            self.last_raw_text = text[:MAX_RAW_TEXT_CHARS]
            return schema.model_validate_json(text)
        except ValidationError as exc:
            failure = 'ValidationError'
            # Repair needs the constraint explanation, but never the rejected
            # input object or exception context alongside it.
            self.validation_errors = ['.'.join(str(part) for part in entry['loc']) + ': ' + entry['msg']
                                      for entry in exc.errors(include_input=False, include_context=False, include_url=False)]
            return None
        except (TimeoutError,httpx.HTTPError,ValueError,KeyError,IndexError,TypeError,AttributeError) as exc:
            failure = type(exc).__name__
            return None
        finally:
            self.last_failure = failure
            logger.info('model_completed request_id=%s provider=%s model=%s status=%s error=%s duration_ms=%.3f input_tokens=%s output_tokens=%s',
                        self.request_id, self.config.model_provider or 'legacy',
                        response_model if isinstance(response_model, str) else None, status, failure,
                        (perf_counter()-started)*1000,
                        input_tokens if type(input_tokens) is int and input_tokens >= 0 else None,
                        output_tokens if type(output_tokens) is int and output_tokens >= 0 else None)
