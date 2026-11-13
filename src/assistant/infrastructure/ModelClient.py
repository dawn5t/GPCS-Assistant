"""Bounded structured requests to one configured model origin."""
import json
import asyncio
from time import perf_counter

import httpx

class Model:
    def __init__(self,config,transport=None,deadline=None):
        self.config,self.transport=config,transport
        self.calls=0
        self.deadline=deadline or perf_counter()+config.turn_timeout_seconds

    async def structured(self, instruction, payload, schema):
        if not self.config.model_url or not self.config.model_name or self.calls>=self.config.model_calls:
            return None
        self.calls+=1
        messages=[{'role':'system','content':instruction+' Return only a JSON object matching this schema: '+json.dumps(schema.model_json_schema())},
                  {'role':'user','content':json.dumps(payload,ensure_ascii=False)}]
        body={'model':self.config.model_name,'messages':messages,'stream':False}
        if self.config.model_protocol=='openai':
            path='/chat/completions'; body['response_format']={'type':'json_object'}; body['temperature']=0
        else:
            path='/api/chat'; body['format']=schema.model_json_schema(); body['options']={'temperature':0}
        headers={}
        if self.config.model_api_key:
            headers['Authorization']='Bearer '+self.config.model_api_key.get_secret_value()
        try:
            remaining = min(self.config.model_timeout, self.deadline-perf_counter()-min(self.config.response_reserve_seconds,self.config.turn_timeout_seconds/2))
            if remaining <= 0: return None
            async with asyncio.timeout(remaining):
                async with httpx.AsyncClient(transport=self.transport,trust_env=False,follow_redirects=False) as client:
                    async with client.stream('POST',str(self.config.model_url).rstrip('/')+path,json=body,headers=headers,timeout=max(0.01,min(self.config.model_timeout,self.deadline-perf_counter()-0.1))) as response:
                        response.raise_for_status()
                        chunks,size=[],0
                        async for chunk in response.aiter_bytes():
                            size+=len(chunk)
                            if size>self.config.response_bytes: return None
                            chunks.append(chunk)
                        data=json.loads(b''.join(chunks))
            text=data['choices'][0]['message']['content'] if self.config.model_protocol=='openai' else data['message']['content']
            return schema.model_validate_json(text)
        except (TimeoutError,httpx.HTTPError,ValueError,KeyError,IndexError,TypeError):
            return None
