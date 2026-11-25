"""Read an exact experiment record without interpreting its opaque identifier."""
from assistant.application.query.Retrieval import experiment
from assistant.contracts.Failure import Failure

async def record_measurements(gpcs,result,obj,record_id,*,operand_texts: tuple[str, ...] = ()):
    data=await gpcs.detail('experiment',obj['id'],target_detail=True,expected_name=obj.get('name'))
    for row in data['records']:
        other = row.get('ID')
        if (isinstance(other, str) and other != record_id and other.startswith(record_id)
                and any(operand.startswith(other) for operand in operand_texts)):
            result.update(status='clarification', summary=(
                '有多个可能的记录，请用引号给出完整记录编号。' if result['answerLanguage']=='zh'
                else 'Several record IDs could match. Please give the complete ID in quotes.'))
            return
    rows=[row for row in data['records'] if row.get('ID')==record_id]
    if not rows:
        result.update(status='empty',summary='未找到指定记录。' if result['answerLanguage']=='zh' else 'The specified record was not found.')
        result['sources'].append(dict(sourceId='experiment:'+obj['id'],entityType='experiment',entityId=obj['id'],label=data['name']))
        return
    if len(rows)!=1: raise Failure(502,'upstream_invalid','记录编号不唯一，无法核验。')
    # Restrict the owned detail result before constructing facts; no other record may leak into this answer.
    # Fact.value is required; its null placeholder remains distinct from source null
    # through the columnIssues entry derived from the original row below.
    selected=dict(data,records=[dict(rows[0], value=rows[0].get('value'))])
    experiment(result,selected)
    result.update(status='answer',presentation='measurements',summary=None)
    columns=result['display']['columns'] or ['measurementName','value','unit','source']
    result['display']['columns']=columns
    for column,key in [('measurementName','name'),('value','value'),('unit','unit')]:
        if column not in columns: continue
        row=rows[0]
        state='missing' if key not in row else 'null' if row[key] is None else 'empty' if row[key]=='' else None
        if state:
            result['display']['columnIssues'].append(dict(entityType='experiment',entityId=obj['id'],recordId=record_id,column=column,state=state))
