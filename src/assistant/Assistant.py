"""Read-only query orchestration with validated model proposals."""
import re
import asyncio
from uuid import uuid4
from assistant.Access import Failure
from assistant.GPCSClient import GPCS
from assistant.ModelClient import Model
from assistant.Retrieval import empty_result, experiment, notice, part_experiments

class Assistant:
    def __init__(self,config,gpcs_transport=None,model_transport=None):
        self.config,self.gpcs_transport,self.model_transport=config,gpcs_transport,model_transport
        self.gpcs_semaphore=asyncio.Semaphore(config.gpcs_concurrency)

    async def execute(self,body,cid,session,*,gpcs=None):
        result=empty_result(body,cid)
        # This guard states supported operations before any explicit-ID shortcut.
        # It grants no tool permissions; all downstream operations remain GET-only.
        if re.search(r'修改|删除|上传|保存|写入|新增|调用其他\s*API|外部\s*API|https?://|\b(?:write|update|delete|upload|save|insert|modify|create|remove|PubMed|UniProt|NCBI)\b',body.message,re.I):
            result['status']='unsupported'
            result['summary']='当前只支持 GPCS 只读查询，可查看元件关联实验、测量值和条件；写入或外部数据源查询尚不支持。'
            return result
        page=body.pageObject.model_dump() if body.pageObject else None
        obj=page if page!=session.page else session.current or page
        gpcs=gpcs or GPCS(self.config,self.gpcs_transport,self.gpcs_semaphore)
        greeting = body.message.strip().lower().rstrip('!?！？。.,，;；').strip()
        dialogue = {
            '你好': 'greeting', '您好': 'greeting', '你好呀': 'greeting',
            '早上好': 'greeting', '晚上好': 'greeting', 'hi': 'greeting',
            'hello': 'greeting', 'hey': 'greeting',
            '谢谢': 'thanks', '谢谢你': 'thanks', 'thanks': 'thanks', 'thank you': 'thanks',
            '你是谁': 'help', '你能做什么': 'help', 'what can you do': 'help',
        }.get(greeting)
        if dialogue and body.selection is None:
            fallback = {
                'greeting': '你好！我可以帮你检索 GPCS 中的元件、关联实验和测量数据。你也可以直接询问当前页面的元件。',
                'thanks': '不客气！需要时可以继续询问 GPCS 中的元件、实验和测量数据。',
                'help': '我是 GPCS 科研助手，可以检索元件、关联实验和测量数据，并整理已核实的查询结果。',
            }[dialogue]
            result['status'] = 'answer'
            result['summary'] = fallback[:self.config.chat_reply_chars]
            session.candidates = {}
            session.candidate_question = None
            return result
        model=Model(self.config,self.model_transport,gpcs.deadline)
        name=None
        plan=None
        question = session.candidate_question if body.selection and session.candidate_question else body.message
        measurements = bool(re.search(r'测量值|测量数据|数值|读数|\b(?:measurements?|values?|readings?)\b', question, re.I))
        if body.selection:
            obj=session.candidates.get(body.selection.candidateId)
            if obj is None:
                raise Failure(422,'invalid_request','候选不属于本会话上一轮。')
        else:
            explicit=re.search(r'(?:实验|experiment)\s*#?\s*([1-9][0-9]*)',body.message,re.I)
            part=re.search(r'(?:元件|part)\s*#?\s*([1-9][0-9]*)',body.message,re.I)
            if explicit or part:
                obj={'type':'experiment' if explicit else 'part','id':(explicit or part).group(1)}
            else:
                plan=await model.plan(question,obj)
                if plan:
                    if plan.intent == 'conversation':
                        result['status'] = 'clarification'
                        result['summary'] = '我可以帮你检索 GPCS 中的元件、实验和测量数据。请说明需要查询的内容。'
                        return result
                    if plan.intent in ('unsupported','clarification'):
                        result['status']=plan.intent
                        result['summary']='请明确要查询的 GPCS 元件、实验或测量；当前仅支持只读查询。'
                        if plan.intent=='clarification' and page==session.page:
                            result['candidates']=[dict(candidateId=key,type=value['type'],id=value['id'],name=value.get('name',value['id']),experimentId=value.get('experimentId'),recordId=None,sampleId=value.get('sampleId')) for key,value in session.candidates.items()]
                            if result['candidates']:
                                session.candidate_question = question
                        return result
                    if plan.intent=='find_part': name=plan.name; obj=None
                    elif plan.id:
                        keep_sample = (obj and obj['type']=='sample' and page==session.page
                                       and plan.intent=='experiment_details' and plan.id==obj['experimentId'])
                        if not keep_sample:
                            obj={'type':'part' if plan.intent in ('part_experiments','part_measurements') else 'experiment','id':plan.id}
                    if plan.intent in ('part_experiments', 'part_measurements'):
                        measurements = plan.intent == 'part_measurements'
        if name:
            if any(c in name for c in ',#=<>!&|;'):
                result['status']='clarification'; result['summary']='请提供编号或不含筛选符号的简化名称。'; return result
            data=await gpcs.read('part/view',{'pageIndex':1,'pageSize':self.config.page_size,'filter':'name#'+name})
            items=data.get('items')
            if not isinstance(items,list): raise Failure(502,'upstream_invalid','元件列表格式无效。')
            session.candidates={}
            session.candidate_question = question
            for item in items:
                identity=str(item.get('ID',''))
                if not identity.isdigit() or int(identity)<1 or not isinstance(item.get('name'),str):
                    raise Failure(502,'upstream_invalid','候选身份无效。')
                candidate=str(uuid4())
                session.candidates[candidate]={'type':'part','id':identity}
                result['candidates'].append(dict(candidateId=candidate,type='part',id=identity,name=item['name'],experimentId=None,recordId=None,sampleId=None))
            result['status']='clarification' if items else 'empty'
            result['summary']='请选择要查询的元件。' if items else '未找到匹配元件。'
            return result
        if not obj:
            result['status']='clarification'; result['summary']='请提供元件或实验编号，或打开对应详情页。'; return result
        data=await gpcs.detail('experiment' if obj['type']=='sample' else obj['type'],obj['experimentId'] if obj['type']=='sample' else obj['id'])
        session.current=obj; session.page=page; session.candidates={}; session.candidate_question=None
        if obj['type'] in ('experiment','sample'):
            experiment(result,data)
            if obj['type']=='sample':
                result['facts']=[fact for fact in result['facts'] if fact['sampleId']==obj['sampleId']]
            for sample in dict.fromkeys(fact['sampleId'] for fact in result['facts'] if fact['sampleId']):
                session.candidates[str(uuid4())]={'type':'sample','id':sample,'name':sample,'experimentId':str(data['ID']),'sampleId':sample}
        else:
            await part_experiments(gpcs,result,data)
            verified_ids = {row['experimentId'] for row in result['partExperiments']['experiments']}
            for item in result['experimentDetails']:
                if item['experimentId'] not in verified_ids:
                    continue
                candidate=str(uuid4())
                session.candidates[candidate]={'type':'experiment','id':item['experimentId'],'name':item['name']}
            if plan is None and result['status'] != 'empty':
                plan = await model.plan(question, obj)
                if plan and plan.intent in ('part_experiments', 'part_measurements'):
                    measurements = plan.intent == 'part_measurements'
        associations_only = obj['type'] == 'part' and not measurements
        if not associations_only:
            result['presentation'] = 'measurements'
        if result['status']=='empty':
            if not associations_only:
                result['partExperiments'] = None
            return result
        result['summary']=await model.summarize(question,result,associations_only=associations_only)
        if not associations_only:
            result['partExperiments'] = None
        if result['summary']:
            if result['status']!='partial': result['status']='answer'
        else:
            notice(result,'model_unavailable','摘要不可用或引用未通过校验，请核对原始来源。')
        return result
