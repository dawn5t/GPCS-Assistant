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
        model=Model(self.config,self.model_transport,gpcs.deadline)
        name=None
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
                plan=await model.plan(body.message,obj)
                if plan:
                    if plan.intent in ('unsupported','clarification'):
                        result['status']=plan.intent
                        result['summary']='请明确要查询的 GPCS 元件、实验或测量；当前仅支持只读查询。'
                        if plan.intent=='clarification' and page==session.page:
                            result['candidates']=[dict(candidateId=key,type=value['type'],id=value['id'],name=value.get('name',value['id']),experimentId=value.get('experimentId'),recordId=None,sampleId=value.get('sampleId')) for key,value in session.candidates.items()]
                        return result
                    if plan.intent=='find_part': name=plan.name; obj=None
                    elif plan.id:
                        keep_sample = (obj and obj['type']=='sample' and page==session.page
                                       and plan.intent=='experiment_details' and plan.id==obj['experimentId'])
                        if not keep_sample:
                            obj={'type':'part' if plan.intent=='part_experiments' else 'experiment','id':plan.id}
        if name:
            if any(c in name for c in ',#=<>!&|;'):
                result['status']='clarification'; result['summary']='请提供编号或不含筛选符号的简化名称。'; return result
            data=await gpcs.read('part/view',{'pageIndex':1,'pageSize':self.config.page_size,'filter':'name#'+name})
            items=data.get('items')
            if not isinstance(items,list): raise Failure(502,'upstream_invalid','元件列表格式无效。')
            session.candidates={}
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
        session.current=obj; session.page=page; session.candidates={}
        if obj['type'] in ('experiment','sample'):
            experiment(result,data)
            if obj['type']=='sample':
                result['facts']=[fact for fact in result['facts'] if fact['sampleId']==obj['sampleId']]
            for sample in dict.fromkeys(fact['sampleId'] for fact in result['facts'] if fact['sampleId']):
                session.candidates[str(uuid4())]={'type':'sample','id':sample,'name':sample,'experimentId':str(data['ID']),'sampleId':sample}
        else:
            await part_experiments(gpcs,result,data)
            for item in result['experimentDetails']:
                candidate=str(uuid4())
                session.candidates[candidate]={'type':'experiment','id':item['experimentId'],'name':item['name']}
        if result['status']=='empty': return result
        result['summary']=await model.summarize(body.message,result)
        if result['summary']:
            if result['status']!='partial': result['status']='answer'
        else:
            notice(result,'model_unavailable','摘要不可用或引用未通过校验，请核对原始来源。')
        return result
