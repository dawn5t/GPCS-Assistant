"""Per-request reply preferences and user-facing system messages."""
import re
from dataclasses import dataclass
from typing import Literal

from assistant.application.agent.Request import QUOTES, OUTPUT_INSTRUCTION

Language = Literal['zh', 'en']
ResponseStyle = Literal['default', 'brief', 'ids_names']


@dataclass(frozen=True)
class ReplyOptions:
    language: Language = 'zh'
    style: ResponseStyle = 'default'
    methodContent: Literal['registration', 'steps'] = 'registration'
    clarification: Literal['language_conflict', 'language_unsupported'] | None = None


def reply_options(message: str, locale: Language | None = None) -> ReplyOptions:
    masked = QUOTES.sub(lambda match: ' ' * len(match[0]), message)
    masked = re.sub(r'[,，]\s*(?:(?:page|segment)\s+[1-9][0-9]*|第\s*[1-9][0-9]*\s*[页段])\s*[.!?。！？]*$', '', masked, flags=re.I)
    instructions = ' '.join(match[0] for match in OUTPUT_INSTRUCTION.finditer(masked))
    languages: set[Language] = set()
    unsupported = False
    for match in re.finditer(r'\bin\s+(?:both\s+)?([A-Za-z]+(?:\s+and\s+(?!include\b)[A-Za-z]+)?)|(?:用|以)([\u4e00-\u9fff]+?)(?:简短|简要)?(?:回答|回复)', instructions, re.I):
        words = re.split(r'\s+and\s+|和|与|及|、', match[1] or match[2], flags=re.I)
        for word in words:
            if word.casefold() in ('english', '英文', '英语'):
                languages.add('en')
            elif word.casefold() in ('chinese', '中文', '汉语'):
                languages.add('zh')
            else:
                unsupported = True
    fallback = locale or ('zh' if re.search(r'[\u4e00-\u9fff]', masked) else 'en' if re.search(r'[A-Za-z]', masked) else 'zh')
    clarification = 'language_unsupported' if unsupported else 'language_conflict' if len(languages) > 1 else None
    language = next(iter(languages)) if len(languages) == 1 and not clarification else fallback
    style = 'ids_names' if re.search(r'IDs?\s+and\s+names?|只列.*(?:编号|名称)', instructions, re.I) else 'brief' if re.search(r'briefly|concisely|简短|简要', instructions, re.I) else 'default'
    content = 'steps' if re.search(r'\bsteps?\b|步骤', masked, re.I) else 'registration'
    return ReplyOptions(language, style, content, clarification)


MESSAGES: dict[str, tuple[str, str]] = {
    'target_failed_ambiguous': (
        '你指的是当前页的对象（#{page_id}），还是刚才提到的对象？如果是后者，请指定名称或编号。',
        'Do you mean the object on this page (#{page_id}), or an object from your earlier request? If earlier, give its name or ID.',
    ),
    'target_failed_or_page': (
        '你指的是当前页的对象（#{page_id}），还是刚才提到的 {previous}？',
        'Do you mean the object on this page (#{page_id}), or {previous} from your earlier request?',
    ),
    'display_limited': ('已按核实的范围查询，部分列或来源布局未能按要求显示。', 'The verified results are shown. Some columns or source placement could not be formatted as requested.'),
    'greeting': ('你好！你可以直接发 GPCS 元件或实验的名称、编号，查询概览、关联实验和测量数据。', 'Hello! Give me a GPCS part or experiment name or ID to query its overview, associated experiments or measurements.'),
    'thanks': ('不客气！需要时可以继续询问 GPCS 中的元件、实验和测量数据。', 'You are welcome! You can ask about GPCS parts, experiments and measurements.'),
    'query_paused': ('已暂停查询。你可以随时继续。', 'The lookup is paused. You can continue whenever you are ready.'),
    'help': ('我是 GPCS 科研助手，可以按名称或编号检索元件、实验和测量数据，并整理已核实的查询结果。', 'I am the GPCS research assistant. I can look up parts, experiments and measurements by name or ID and organize verified results.'),
    'language_conflict': ('请指定使用中文还是英文回答。', 'Please choose either Chinese or English for this reply.'),
    'language_unsupported': ('目前支持中文和英文回答，请选择其中一种。', 'Replies currently support Chinese and English. Please choose one.'),
    'history_full': ('历史容量已满，请删除不再需要的历史后重试。', 'History is full. Delete unneeded conversations and try again.'),
    'history_not_saved': ('本轮回答未保存到历史，刷新或关闭后无法从持久历史恢复。', 'This reply was not saved to history and cannot be restored after a refresh or restart.'),
    'choose': ('请选择要查询的对象。', 'Please select an object to query.'),
    'choice_range': ('请从刚才的候选中选一项，输入 1 到 {count} 的序号。', 'Choose one of the previous matches by entering a number from 1 to {count}.'),
    'readonly': ('当前支持 GPCS 只读查询，包括元件概览、关联实验、测量值和条件。', 'I support read-only GPCS queries for part overviews, associated experiments, measurements and conditions.'),
    'target': ('你想查哪个 GPCS 元件或实验？可以发名称或带类型的编号。', 'Which GPCS part or experiment would you like to query? Give its name or a typed ID.'),
    'target_experiment': ('你指的是哪个实验？请提供实验编号或名称。', 'Which experiment do you mean? Please provide its experiment ID or name.'),
    'record_experiment_id': ('请提供实验编号，以确认这条记录属于哪个实验。', 'Please provide the experiment ID that owns this record.'),
    'target_page_or_previous': (
        '你指的是当前页面的对象（编号 {page_id}），还是刚才查过的对象（编号 {previous_id}）？',
        'Do you mean the object on this page (ID {page_id}) or the one we just queried (ID {previous_id})?',
    ),
    'target_part': ('你指的是哪个元件？请提供元件编号或名称。', 'Which part do you mean? Please provide its part ID or name.'),
    'target_method': ('你指的是哪个方法？请提供方法编号或名称。', 'Which method do you mean? Please provide its method ID or name.'),
    'target_context': ('你指的是哪个背景？请提供背景编号或名称。', 'Which genetic context do you mean? Please provide its context ID or name.'),
    'target_calibration': ('你指的是哪个校准？请提供校准编号或名称。', 'Which calibration do you mean? Please provide its calibration ID or name.'),
    'part_target': ('你想查哪个元件用在了实验里？请发元件名称或编号。', 'Which part do you want to find experiments for? Give its name or ID.'),
    'name_partial': ('只显示本轮已核对的匹配。可输入完整名称或带类型的编号缩小范围。', 'Only verified matches are shown. Use a full name or typed ID to narrow the search.'),
    'name_empty': ('当前查找范围内未找到匹配名称。', 'No matching name was found within the searched scope.'),
    'related_first': ('请先按名称或编号查询包含该样本或实验的记录。', 'First query the record containing that sample or experiment by name or ID.'),
    'query_target': ('请说明要查的元件或实验名称，以及想看哪些数据。', 'Specify a part or experiment name and the data you want to see.'),
    'plan_unverified': ('这次没能核实完整的查询要求，请重试。', 'I could not verify the full request. Please try again.'),
    'plan_unavailable': ('这次未能完成查询，请稍后重试。', 'The query could not be completed. Please try again shortly.'),
    'condition_combination': (
        '一次查询可以匹配同一条记录上同时满足的条件。备选值可以分开查。你想先查哪个值？',
        'I can match conditions that all hold on the same record. Alternatives can be checked separately. Which value should I check first?',
    ),
    'method_body_exact': ('方法正文支持按包含词语查询。你想查找哪个词语？', 'I can find terms contained in method text. Which term should I look for?'),
    'association_grain': ('你要实验清单，还是逐条测量记录？', 'Would you like an experiment list or individual measurement records?'),
    'record_ambiguous': ('有多个可能的记录，请用引号给出完整记录编号。', 'Several record IDs could match. Please give the complete ID in quotes.'),
    'name_limit': ('请提供 200 字符以内的名称，或带类型的对象编号。', 'Provide a name of at most 200 characters or a typed object ID.'),
    'related_changed': ('相关对象已有变化，请重新查询。', 'Related objects changed. Please query again.'),
    'match_changed': ('匹配对象已有变化，请重新按名称或编号查询。', 'The matched object changed. Query again by name or ID.'),
    'model_unavailable': ('摘要不可用或引用未通过校验，请核对原始来源。', 'The summary is unavailable or its references could not be verified. Check the original sources.'),
    'snapshot_limit': ('关系页与实验详情没有跨接口事务快照；请回到来源核对。', 'Relationship and experiment details were read separately. Check the sources for updates.'),
    'no_conditions': ('GPCS 暂无记录该实验的整体条件。', 'GPCS has no recorded global conditions for this experiment.'),
    'missing_measurements': ('实验未记录测量行。', 'No measurement rows are recorded for this experiment.'),
    'partial_coverage': ('仅展示本轮预算内已核实记录。', "Only records verified within this query's limits are shown."),
    'relationship_reread': ('关系或记录发生变化，已在本轮预算内重新读取一次。', "Relationships or records changed and were read again within this query's limits."),
    'condition_limit': ('仅显示本轮能展示的整体条件，完整记录可在实验详情查看。', 'Only the global conditions fitting this reply are shown. Open the experiment for the full record.'),
    'record_identity_missing': ('记录编号缺失或重复，仅显示实验来源。', 'Record IDs are missing or duplicated; only the experiment source is shown.'),
    'missing_value': ('测量值字段缺失，未生成该行数值。', 'A measurement value field is missing; no value was generated for that row.'),
    'inconsistent_records': ('关系或记录在重读后仍无法一致核对，仅展示已验证的关联与实验来源。', 'Relationships or records remained inconsistent after rereading. Only verified associations and experiment sources are shown.'),
    'field_empty': ('当前页没有可核实的匹配。', 'No verifiable matches were found on this page.'),
    'steps_empty': ('已检查的方法步骤中未找到匹配。', 'No matches were found in the method steps examined.'),
    'method_body_empty': ('当前方法标题与正文中没有匹配。', 'No matches were found in the current method titles or text.'),
    'method_body_partial': ('仅搜索本轮读取的方法正文，尚未覆盖全部方法。', 'Only the method text read during this query was searched; coverage is incomplete.'),
    'relationship_fields_partial': ('关系列表尚未完整，可指定下一页继续查看。', 'The relationship list is incomplete. Request the next page to continue.'),
    'method_title_hit': ('关键词出现在方法标题中。', 'The keyword occurs in the method title.'),
    'long_step': ('该命中步骤较长，请按方法编号查询“步骤原文”并指定段数。', "This matching step is long. Query the method's operations by ID and specify a segment."),
    'long_step_short': ('命中步骤较长，可按方法编号查询步骤原文并指定段数。', "The matching steps are long. Query the method's operations by ID and specify a segment."),
    'last_page': ('已到最后一页，请指定有效页码。', 'The last page has been reached. Specify a valid page number.'),
    'method_paging_missing': ('当前GPCS未提供方法正文翻页接口，请从第一页或明确方法编号查询。', 'Method text paging is unavailable. Start from the first page or specify a method ID.'),
    'method_step_limit': ('本步骤正文超出本轮展示范围，请打开方法详情查看完整内容。', 'This step exceeds the display limit. Open the method for its full text.'),
    'no_steps': ('GPCS 未记录操作步骤。', 'GPCS has no recorded operation steps.'),
    'references': ('### 参考资料', '### References'),
    'method_text_limit': ('仅展示完整步骤；完整方法原文可从来源详情查看。', 'Only complete steps are shown. Open the source for the full method text.'),
    'method_title_heading': ('## 方法标题匹配', '## Method title matches'),
    'method_title_empty': ('当前方法标题查找范围内未找到匹配；本次未检索步骤正文。', 'No matching method titles were found; operation text was not searched.'),
    'method_title_match': ('按 GPCS 方法标题匹配，可打开详情查看步骤。', 'Matched against GPCS method titles. Open a method to view its steps.'),
    'method_unregistered': ('GPCS 未登记该实验所用的方法。', 'GPCS has no registered method for this experiment.'),
    'method_unavailable': ('已核实实验登记的方法，但方法详情当前不可用。', "The experiment's method registration was verified, but the method details are currently unavailable."),
    'method_retry': ('可稍后重试或打开实验来源核对登记。', 'Try again later or open the experiment source to check its registration.'),
    'host_specific': ('请先指定具体酵母宿主，例如 Saccharomyces cerevisiae，再组合条件查询。', 'Specify a yeast host, such as Saccharomyces cerevisiae, before combining conditions.'),
    'host_scope': ('酵母包含多种宿主，请指定例如 Saccharomyces cerevisiae，再完整浏览该宿主的实验。', 'Yeast covers multiple hosts. Specify a host such as Saccharomyces cerevisiae to browse its experiments completely.'),
    'search_unavailable': ('当前服务未提供完整分页，仅显示已核对的有限结果。', 'Complete paging is unavailable; only the limited verified results are shown.'),
    'method_partial': ('部分登记方法详情暂不可读，实验匹配结果仍可核对。', 'Some registered method details are unavailable; matched experiments remain verifiable.'),
    'experiment_empty': ('当前筛选范围内没有匹配实验。', 'No experiments match the current filters.'),
    'condition_fields_absent': ('当前可见数据中未找到条件字段 {fields}。请核对字段名称。', 'Condition fields {fields} were not found in the visible data. Check the field names.'),
    'condition_fields_unverified': ('尚无法核实条件字段 {fields} 是否登记。请提供确切字段名或一条登记该字段的实验。', 'Could not verify whether condition fields {fields} are recorded. Provide the exact field names or an experiment that records them.'),
    'experiment_methods': ('实验已登记的方法：', 'Methods registered for these experiments:'),
    'discovery_empty': ('已核对范围内未找到匹配实验。', 'No matching experiments were found within the verified scope.'),
    'experiment_search_partial': ('仅展示本轮核对结果，可缩小范围或重新查询；当前不能确认完整数量。', "Only this query's verified results are shown. Narrow the filters or query again; the full count is unknown."),
    'experiment_search_complete': ('已核对本次目录范围内全部候选。', 'All candidates in this catalog scope have been checked.'),
    'not_recorded': ('未记录', 'Not recorded'),
    'field_missing': ('未记录字段', 'Field not recorded'),
    'unknown': ('未知（null）', 'Unknown (null)'),
    'evidence_limit': ('模型输入超出预算，按完整记录裁剪；原始证据表保持可核对。', 'Model input was limited to complete records; the original evidence remains available.'),
    'number_invalid': ('编号必须是 1 至 20 位的正整数。', 'An ID must be a positive integer of 1 to 20 digits.'),
    'one_target': ('请先选一个要查询的元件或实验。', 'Choose one part or experiment to query first.'),
    'number_type': ('这是元件还是实验的编号？', 'Is this a part ID or an experiment ID?'),
    'sample_parent': ('请给出该样本或记录所属实验的名称或编号。', 'Give the name or ID of the experiment containing that sample or record.'),
    'filter_invalid': ('该字段或筛选值不适用于此类对象。', 'That field or filter value does not apply to this object type.'),
    'filter_numeric': ('此处数值范围筛选仅适用于编号。', 'Numeric range filters here apply only to IDs.'),
    'conditions_limit': ('一次最多组合三项实验条件。', 'Combine at most three experiment conditions per query.'),
    'condition_required': ('请先给出一项要筛选的实验条件。', 'Specify an experiment condition to filter by.'),
    'condition_unit': ('请给出该数值条件的记录单位，例如温度 30 C 或时间 5 h。', 'Give the recorded unit, for example temperature 30 C or time 5 h.'),
    'condition_value': ('数值条件需要给出具体数值和适用单位。', 'A numeric condition requires a value and its unit.'),
    'condition_kind': ('请说明要查的是宿主、菌株、培养基，还是其他具体实验条件。', 'Specify the host, strain, medium or other experiment condition to query.'),
    'filter_length': ('请给出 100 字以内的筛选值。', 'Use a filter value of at most 100 characters.'),
    'method_heading': ('## 实验方法 {name}（编号 {identity}）', '## Method {name} (ID {identity})'),
    'date': ('日期：{date}', 'Date: {date}'),
    'author': ('作者：{author}', 'Author: {author}'),
    'method_link': ('- [{name}](/method/{identity})（编号 {identity2}）', '- [{name}](/method/{identity}) (ID {identity2})'),
    'methods_partial': ('本轮已核对 {count} 个方法，目录未查完或结果超出展示上限。', 'Verified {count} methods; catalog or display coverage is incomplete.'),
    'original_link': ('（原链接：{url}）', ' (original link: {url})'),
    'experiment_heading': ('## 实验 {name}（实验 {identity}）', '## Experiment {name} (ID {identity})'),
    'record_count': ('- 测量记录数：{count}', '- Measurement records: {count}'),
    'experiment_date': ('- 实验日期：{date}', '- Experiment date: {date}'),
    'segments': ('\n\n第 {page}/{pages} 段。可询问同一对象及字段的“第 {next_page} 段”。结构内容过长时按JSON原文分段。', '\n\nSegment {page}/{pages}. Ask for segment {next_page} of the same object and field. Long structured content is split as original JSON.'),
    'characters': ('（字符 {start}–{end} / {total}）', ' (characters {start}–{end} / {total})'),
    'segment_invalid': ('该字段共有 {count} 段，请指定有效段数。', 'This field has {count} segments. Specify a valid segment.'),
    'field_page': ('当前仅显示第{page}页内已核对结果。可在相同问题后指定第{next_page}页；数据变化时请重查。', 'Only verified results on page {page} are shown. Append page {next_page} to the question; restart if data changes.'),
    'discovery_method': ('- [{name}](/method/{identity})：实验 ', '- [{name}](/method/{identity}): experiments '),
    'registered_unavailable': ('- 实验 {experiments} 登记的方法详情暂不可用。', '- Registered method details for experiments {experiments} are unavailable.'),
    'context_overview': ('背景 {identity}：{name}；宿主：{host}', 'Context {identity}: {name}; host: {host}'),
    'object_empty': ('当前范围内未找到{kind} {identity}。', 'No {kind} {identity} was found in the current scope.'),
    'context_label': ('背景 {identity}', 'Context {identity}'),
    'registered_method_brief': ('实验 [{experiment}](/experiment/{experiment}) 登记的方法：[{name}](/method/{method})（方法 {method}）。', 'Experiment [{experiment}](/experiment/{experiment}) registers [{name}](/method/{method}) (method {method}).'),
    'direct_association': ('直接关联来自已核实的测量记录。', 'Direct associations come from verified measurement records.'),
    'context_association': ('经背景关联来自已核实的遗传背景关系，无需元件出现在测量行的元件列表中。', 'Context associations come from verified genetic-context relationships; the part need not appear in the measurement row’s part list.'),
    'association_scope': ('请说明关联范围。可以查直接关联、经背景关联，或两类都查。', 'Choose an association scope. I can query direct associations, genetic-context associations, or both.'),
    'association_context_measurements': ('可以按你指定的关联范围列实验清单，按实验编号查看该实验的全部测量，或只查直接关联或经背景关联记录。你想查哪一种？', 'I can list experiments with the specified association, show all measurements of one experiment by ID, or show only the records matching the association. Which would you like?'),
    'legacy_context_association': ('当前服务无法核实排除直接关联后的实验集合。可以查询直接关联实验、两类关联实验或经背景关联的测量记录。', 'The current service cannot verify the experiment set after excluding direct associations. You can query direct associations, both kinds of associated experiments, or measurement records associated through genetic context.'),

}


def text(language: Language, key: str, **values: object) -> str:
    return MESSAGES[key][language == 'en'].format(**values)


ERRORS: dict[str, str] = {
    'plan_unverified': 'The query requirements could not be verified. No query was run. Retry or revise your question.',
    'invalid_request': 'The request fields are invalid.',
    'scope_changed': 'The readable scope has changed. Refresh and ask again.',
    'scope_unresolved': 'The server has not confirmed the readable scope.',
    'forbidden': 'Access to the requested data is not permitted.',
    'unauthenticated': 'Access authorization is missing or no longer valid.',
    'conversation_expired': 'This conversation has expired. Please start a new question.',
    'conversation_not_found': 'No conversation was found for this browser.',
    'request_conflict': 'This request ID was already used for different content.',
    'request_expired': 'This request result has expired. Please ask again.',
    'turn_in_progress': 'The previous turn is still being processed.',
    'conversation_limit': 'Please start a new conversation.',
    'session_limit': 'This browser has reached the active conversation limit.',
    'service_busy': 'The service is busy. Please try again later.',
    'query_timeout': 'The query timed out. Please try again.',
    'tool_budget': 'This request exceeds the allowed number of reads.',
    'gpcs_unavailable': 'GPCS is currently unavailable. Please try again later.',
    'model_unavailable': 'The query could not be planned. Retry this query.',
    'upstream_invalid': 'The upstream response could not be verified.',
    'candidate_changed': 'The matched object has changed. Query its name or ID again.',
    'page_expired': 'This continuation has expired. Please query again.',
    'search_changed': 'Experiment data changed. Start again from the first page.',
    'source_changed': 'The data changed. Start a new query; the previous answer remains saved.',
    'index_changed': 'The indexed data changed. Start again from the first page.',
    'search_unavailable': 'This search is currently unavailable.',
    'invalid_search': 'The search conditions are invalid.',
    'object_not_found': 'The requested object was not found in the readable scope.',
    'history_unavailable': 'Conversation history is temporarily unavailable.',
    'history_full': 'Conversation history is full. Delete unneeded conversations and try again.',
    'invalid_search_name': 'Use a name without filter symbols, or use a typed object ID. For numeric names, use a typed object ID.',
}


def error_message(code: str, original: str, language: Language) -> str:
    return ERRORS.get(code, 'The request could not be completed. Please try again.') if language == 'en' else original


class QueryError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(text('zh', code))
