# 首版接口及对话约定

本文件定义首版只读接口与会话行为，配合 [架构说明](architecture.md) 和 [运行部署](deployment.md) 使用。唯一数据源为 GPCS。这里定义网页与助手的交互；实际访问身份由目标部署的可信认证入口确定。

## 1. 数据范围

GET /assistant/capabilities 的成功响应示例使用合成范围标识。

```json
{
  "source": "GPCS",
  "scopeKey": "demo-scope-v1",
  "scopeLabel": "共享演示数据",
  "accessMode": "shared",
  "readOnly": true,
  "recordTypes": ["part", "experiment", "measurement"],
  "available": true,
  "reasonCode": null
}
```

scopeKey 为服务端给当前访问范围的非敏感标识，不能包含凭据。它用来检测客户端状态是否过期；每轮查询仍独立验证访问身份。accessMode 取 shared 或 authenticated。服务端尚未确定允许范围时 available 为 false，reasonCode 为 scope_unresolved；上游暂时不可达时为 gpcs_unavailable。此接口无需调用模型。

authenticated 模式以认证入口验证的用户主体绑定会话；shared 模式的数据权限固定为获准共享的同一数据集，会话隔离另用服务端签发的随机浏览器 Cookie。Cookie 采用 HttpOnly、SameSite=Lax，正式 HTTPS 环境设置 Secure；它只隔离聊天状态。每个浏览器最多 5 个会话，不同浏览器不能凭 conversationId 读取对方对话。身份或授权版本变化时生成新的 scopeKey。共享模式下全服务最多 100 个活动会话，达到上限返回 429 service_busy，会话过期释放名额后可重试。100 为控制单进程总内存的初始上限，须测试到界限处和超限行为。

## 2. 会话与请求

首版采用服务端短时内存会话。会话绑定可信身份和 scopeKey，闲置 30 分钟失效，最多保留 6 轮文本及对象选择，每个身份最多 5 个会话。初版部署单进程。进程重启后返回 conversation_expired，网页提示开始新会话。对话状态存对象编号和简短问句，证据每轮重新读取。

POST /assistant/query 的请求示例使用合成编号。

```json
{
  "requestId": "client-generated-uuid",
  "scopeKey": "demo-scope-v1",
  "conversationId": null,
  "message": "这个元件在哪些实验里用过？",
  "pageObject": {"type": "part", "id": "12"},
  "selection": null
}
```

message 为 1–2000 个字符，pageObject 可为 null，类型只允许 part、experiment，编号须为正整数文本。服务端返回 conversationId。随后选择候选时，selection 填本会话上轮返回的 candidateId；服务验证其属于候选集合，并重新读取。请求体仅携带对象提示，身份从可信请求上下文取得。

selection 统一为 {"candidateId": "本轮服务生成的随机标识"}。candidates 的每一项含 candidateId、type、id、name，以及可空的 experimentId、recordId、sampleId。type 允许 part、experiment、sample。part/experiment 的 id 为对象编号；sample 的 id 为该实验内的样本原始标识，experimentId 必填。样本可对应多条测量，选择后读取该实验全部匹配 sampleId 的记录并保留每个 recordId。样本标识缺失时只允许选择实验；服务端保存候选映射，浏览器只回传 candidateId。

指代处理按以下规则实现。

1. 明确给出的编号或候选选择优先，经服务端查询验证后成为当前对象。
2. 页面对象与该会话上一轮页面对象不同，下一次“这个/它”优先指向新页面对象，提问气泡标注发送时对象。
3. 页面对象未变化时，明确选择的实验或样本沿用为追问对象。“其中哪个”的候选不唯一时返回澄清选项。
4. 消息既没明确对象，也没有可用页面或会话对象时，返回 clarification。

每个会话同时只处理一轮。requestId 的重复请求在同一身份、会话和相同请求内容下复用进行中任务或已完成响应；内容不同返回冲突。首次请求尚无 conversationId 时，以可信身份、scopeKey 和 requestId 定位该轮，避免网络重试新建重复会话。处理中的另一个 requestId 返回 turn_in_progress。缓存响应只在重新确认范围及授权有效后返回，已完成响应仅缓存最近 6 轮，随会话过期释放。已淘汰轮次的 requestId 以有界过期标记保留至会话结束，重复提交返回 409 request_expired；每会话最多接受 100 轮，达到上限返回 409 conversation_limit 并提示新建会话，用于同时约束标记集合大小。客户端取消等待后，可用同一个 requestId 查询该轮结果。已经收到明确失败结果后，用户再次尝试使用新的 requestId 发起新一轮。

## 3. 回答

成功响应固定包含以下字段；空列表和 null 按表中约定返回。

| 字段 | 类型与用途 |
|---|---|
| requestId、conversationId、scopeKey | 字符串，分别对应请求、会话和本次验证的范围 |
| status | answer、clarification、empty、partial、unsupported、sources_only |
| summary | 字符串或 null。摘要无法可靠生成时为 null |
| candidates | 数组，元素按上文候选结构返回；澄清用，其余为空 |
| sources | 数组，元素含 sourceId、entityType、entityId、label。前端根据 entityType/id 生成本地命名路由 |
| facts | 数组，具体结构见下文，由查询结果生成 |
| experimentDetails | 数组，元素含 experimentId、name、globalEnvironment、sourceIds。来自已获准读取的实验详情，即使测量行为空也返回整体条件 |
| coverage | 包含 direct、context、records，具体按下文场景返回。关系组含 loaded、total、hasMore、indexPartial，total 未知时为 null |
| notices | 数组，元素含 code、text，说明字段缺失、限制或部分失败 |

每条 fact 包含 sourceIds、experimentId、recordId、sampleId、contextId、partIds、relationshipKinds、measureName、value、unit、recordEnvironment。value 保留上游实际类型及精度，空值与 0 分开处理。recordId 缺失或无法唯一匹配时，输出 experimentDetails、实验来源和缺失提示，不生成该行的数值 fact。全局条件集中在 experimentDetails，按 experimentId 关联，首版不做单位换算或自动合并实验条件。

模型输出只负责摘要及引用 sourceId。服务核对引用是否属于本轮，网页数值表使用 facts。自由文本引用合规仍不能证明科学结论正确，实测样例必须人工核对结论；引用不合规或模型失败时按下文状态规则处理。仅获取部分记录时写清覆盖情况，允许用户通过来源页继续查看。

状态优先顺序为权限失败的 HTTP 错误、其余无法取得证据的 HTTP 错误、clarification、unsupported、partial、empty、sources_only、answer。partial 与模型失败同时发生时保留 partial、summary=null，并加入 model_unavailable 提示。实验本身已核实但没有测量行时，返回来源和 missing_measurements 提示，使用 answer 或 sources_only；empty 仅表示本次查询无匹配对象或关联。直读实验时 coverage 的 direct/context 均为 null，并额外返回 records={loaded,total,hasMore}；关系检索时 records 为 null，direct/context 按关系条目数量统计，去重后的测量数由 facts 长度表达。

GET capabilities 失败响应的 requestId 可为 null；POST 的 requestId 使用客户端请求值，格式不合法时由服务生成。首次 query 必须校验 capabilities 是否 available，false 时返回 503 scope_unresolved 或 gpcs_unavailable。

## 4. 错误和预算

错误响应为 {"requestId": "…", "code": "…", "message": "…"}，不带旧来源。

| HTTP 状态 | code 与处理 |
|---|---|
| 401 / 403 | unauthenticated / forbidden，清除网页旧对话，按目标站点登录方式处理 |
| 409 | scope_changed、conversation_expired、turn_in_progress、request_conflict、request_expired、conversation_limit，分别刷新范围、开始新会话、等待当前轮、停止重复提交、提示重新提问、开始新会话 |
| 422 | invalid_request，显示输入问题，保留用户文本 |
| 429 | session_limit / service_busy，分别提示浏览器会话数或服务容量已达上限，稍后重试 |
| 502 / 503 / 504 | upstream_invalid / gpcs_unavailable / query_timeout，提示本次检索未完成，提供重试 |

下列数值为建议初始配置，真实模型联调后按测量调整并记录。每轮最多 6 次工具选择、20 次 GPCS HTTP 请求、2 次模型请求；同一会话串行，GPCS 并发最多 3。关系查询 pageSize=20，每类最多 2 页，最多读取 10 个实验详情。连接超时 5 秒，GPCS 单请求 15 秒，模型单请求 60 秒，全轮截止 120 秒，所有调用服从剩余时间。首版关闭隐式自动重试，未收到明确结果的网络重试沿用 requestId，明确失败后的重新尝试使用新 requestId；版本变化只允许重取一次并计入预算。

限额按现有维护约定附带以下目的与边界验证。

| 限额组 | 作用范围与目的 | 达到上限后的行为及验证 |
|---|---|---|
| 2000 字输入、6 轮历史、每身份 5 会话、30 分钟闲置 | 限定单次输入与服务内存，控制模型上下文规模 | 超长输入返回 422；历史移除最早轮次；新会话超限时回收最久未使用且无在途请求的会话，全忙则返回 429 session_limit；过期返回 409。分别验证界限内、界限处与超限 |
| 工具、HTTP、模型次数及并发 | 限定单轮工作量和上游负载 | 总预算取最先耗尽者，仍有未查内容时返回 partial；无可用结果时提示限制。验证调用错误及索引重取也计入预算 |
| 两类关系分页与实验详情数量 | 控制元件关联扩展的规模 | 分类别累计 coverage，达到条数上限后停止扩展。验证跨页重复结果、总数未知及超过 10 个实验时的提示 |
| 连接、单请求及全轮截止 | 限定等待时间，及时回收请求资源 | 下游请求使用单请求上限与剩余时间的较小值；模型超时可返回 sources_only，检索超时按已完成范围返回 partial 或 query_timeout。使用受控时间验证临界情况 |
| 响应体与证据大小 | 限制读取内存和模型输入 | 响应体超限中止读取并返回 upstream_invalid；证据仅按完整记录裁剪，保留来源和覆盖提示。验证首条记录就超限时不会产生空证据结论 |

以上初始数值均作为具名配置集中管理，实际配置随运行记录保存，后续调整保留原因与测量依据。

每个上游响应最多 5 MiB，送入模型的证据 JSON 最多 24000 个字符，按完整记录裁剪并给出覆盖提示。元件整段序列和原始附件按需另行设计。服务日志保留请求编号、范围标识、状态、耗时和读取数量，凭据及完整实验内容不进入默认日志。
