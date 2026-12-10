# 接口及对话约定

本文件定义查询、会话与实验录入接口，配合 [架构说明](architecture.md) 和 [运行部署](deployment.md) 使用。网页与助手的访问身份由目标部署的可信认证入口确定。

## 1. 数据范围

GET /assistant/capabilities 的成功响应示例使用合成范围标识。

```json
{
  "source": "GPCS",
  "scopeKey": "demo-scope-v1",
  "scopeLabel": "共享演示数据",
  "accessMode": "shared",
  "readOnly": true,
  "recordTypes": ["part", "experiment", "measurement", "method", "context", "calibration"],
  "available": true,
  "reasonCode": null
}
```

scopeKey 为服务端给当前访问范围的非敏感标识，不能包含凭据。它用来检测客户端状态是否过期；每轮查询仍独立验证访问身份。accessMode 取 shared 或 authenticated。服务端尚未确定允许范围时 available 为 false，reasonCode 为 scope_unresolved；上游暂时不可达时为 gpcs_unavailable。此接口无需调用模型。

实验录入权限通过单独的能力接口取得。下面的查询范围和聊天 Cookie 继续用于读取和会话。 [实验录入](#实验录入)

authenticated 尚未接入可信身份适配，当前保持不可用；shared 模式的数据权限固定为获准共享的同一数据集，会话隔离另用服务端签发的随机浏览器 Cookie。Cookie 名为 gpcs_assistant_browser，capabilities 保留既有随机值并续期 Max-Age=31536000（一年），采用 HttpOnly、SameSite=Lax，正式 HTTPS 环境设置 Secure；它只隔离聊天状态。每个浏览器最多 5 个会话，不同浏览器不能凭 conversationId 读取对方对话。身份或授权版本变化时生成新的 scopeKey。共享模式下全服务最多 100 个活动会话，达到上限返回 429 service_busy，会话过期释放名额后可重试。100 为控制单进程总内存的初始上限，须测试到界限处和超限行为。

## 实验录入

请求经本机同源认证代理发起。代理确认操作者后注入上传凭据。POST 另校验配置的 Origin。

| 请求 | 输入与结果 |
| --- | --- |
| GET /assistant/experiment-uploads | 返回 `available`，可用时附 `targetLabel`，可用草稿通过 `draftsAvailable` 公布 |
| POST /assistant/experiment-uploads/{request_id} | 客户端先保存 UUID，再发送 multipart 的单个 `file` 字段 |
| GET /assistant/experiment-uploads/{request_id} | 读取原任务状态，待核对时查询 GPCS |
| GET /assistant/experiment-uploads/{request_id}/report | 在同一操作者范围内返回可保存的 UTF-8 HTML |

任务响应包含 `requestId`、`status`、`experimentId`（适用时）和同源 `reportUrl`。`verified` 表示本次取得登记编号且回读一致。`existing` 表示已有记录一致，若本次写入未证实，报告会说明。`processing` 代表预检或跟随同一实验，`awaiting_readback` 代表已有编号且详情暂不可用，`uncertain` 表示登记结果待核对。其余状态为 `blocked`、`reservation_conflict`、`rejected` 或 `mismatch`，各自在报告中给出原因。相同 UUID 收到不同输入返回 409。

输入为 UTF-8 CSV 或一张 `Measurements` 工作表的 XLSX。第 1 行是字段。使用公式时须保存计算结果。必填列是 `ID`、`Sample`、`Context`、`SourceQC` 和配置指定的测量、Part、条件列。记录与样本使用以字母或下划线开头的稳定文本 ID，避开 Core 保留的 `None` 与 `none`。SourceQC 填 `include` 或 `exclude:原因`。测量使用保真的有限数值，可附配置中指定的单位。源称由固定配置解析为已审核的目标数字编号。 [配置示例](upload-deployment.md)

### 实验草稿

草稿路径以 `/assistant/experiment-uploads/drafts/{draftId}` 开头。客户端在创建前保存 UUID。请求沿用直接上传的操作者、目标库和 Origin 校验。

| 请求 | 输入与效果 |
| --- | --- |
| POST 草稿路径 | multipart 单个 `file`。保存原件并预检，回传默认作者、日期和方法 |
| GET 草稿路径 | 读取当前草稿。已确认时携带原请求和回执 |
| POST 草稿路径 + `/edit` | JSON `{version, author?, date?, methodId?}`。日期为 YYYY-MM-DD，方法为目标库正整数编号 |
| POST 草稿路径 + `/suggest` | JSON `{version, instruction}`。核对模型建议或返回澄清 |
| POST 草稿路径 + `/confirm` | JSON `{version}`。明确确认这一版本，并保存固定提交编号 |
| POST 草稿路径 + `/recheck` | JSON `{version}`。重核待处理的草稿或原提交 |

响应包含 `draftId`、`version`、`status`、`targetLabel`、`experimentName`、`sourceName`、`fields`、`issues`、`changes`、`requestId`、`receipt`、`previousReceipts` 与 `clarification`。`fields` 包含 `author`、`date`、`methodId` 和 `methodName`。问题带位置、代码和说明。变更带字段、旧值、新值及手动或模型来源。当前任务状态和报告在 `receipt`，写前阻断后被新版本替代的报告链接保存在 `previousReceipts`。

`needs_review` 表示有待处理的预检问题，`ready` 表示当前版本可以确认，`confirmed` 表示版本已绑定提交，登记和核对结果由回执给出。过期版本返回 409，浏览器读取当前草稿后再决定操作。已确认版本重试沿用原提交编号。未知写入结果继续按原任务回查。

实验草稿同时返回 `missingReferences`、`linkedReferences` 与可选的 `sampleStatisticsAdvisories`。`sampleStatisticsAdvisories` 为非阻断的样本统计就绪提示列表（每项含 `code`、`missingFields`、`detail`），同样随整批预检的 `preview.sampleStatisticsAdvisories` 返回并在 QC 报告页展示，不阻断常规原始数据确认。缺项包含 `kind`、`alias`、`locations`。方法缺项的 `alias` 为空，元件与遗传背景的别名保留源表字面值。`POST /assistant/experiment-uploads/drafts/{draftId}/link` 接收 `{version, kind, alias, objectDraftId}`。对象草稿必须属于同一可信操作者及目标库，且有已核验的正编号回执。助手回查当前对象身份，再向实验草稿保存新版本和对象报告链接。回填只写草稿，实验登记仍走单独的确认。

### 方法 INPUT 草稿

经认证的录入能力 GET 可以返回 `entryTypes: ["method"]`。单独开启方法时返回 `experimentAvailable: false`。旧部署省略这些可选字段。方法草稿使用 `/assistant/experiment-uploads/methods/drafts/{draftId}`。所有 POST 校验配置的 Origin。

| 请求 | 输入与效果 |
| --- | --- |
| POST 草稿路径 | JSON `{name, author, date, operations}`。每个步骤含 `name` 和 `description`，按输入顺序。返回规范化草稿及预检结果 |
| GET 草稿路径 | 读取草稿与登记状态 |
| POST 草稿路径 + `/edit` | 保存同一组完整字段及 `version` |
| POST 草稿路径 + `/confirm` | JSON `{version}`。冻结当前版本、登记，并按实际编号回读 |
| POST 草稿路径 + `/recheck` | JSON `{version}`。预检或核对当前任务 |
| GET `/assistant/experiment-uploads/methods/receipts/{requestId}/report` | 同一操作者查看方法 QC |

草稿响应包含 `draftId`、`version`、`status`、`targetLabel`、`fields`、`issues`、`receipt` 与 `previousReceipts`。回执包含 `requestId`、`status`、`objectId` 与 `reportUrl`。确认只作用于显示的版本。核验对照标题、日期、作者、步骤及其顺序和空引用。已进入可能写入状态的任务按原回执读取恢复。目标拒绝和名称占用冲突可以重新预检，旧报告连同确认内容继续可查。

### 元件 GenBank 草稿

能力返回 `entryTypes` 中的 `part` 时，使用 `/assistant/experiment-uploads/parts/drafts/{draftId}`。建立草稿用 multipart 的单个 `file` 和 `data`，后者为 JSON 文本 `{name, functionality, note}`。文件接受一个 `.gb` 或 `.gbk`。名称由用户给出，需匹配原件中一个明确的标签以及该名称、类型、原件对应的目标库审批。预检保留文件原始字节。QC 显示审批依据，原核非 CDS 的审批参照项目 V1.0。

GET 恢复草稿，POST `/edit` 接收完整字段和 `version`，POST `/confirm` 或 `/recheck` 接收 `{version}`。报告位于 `/assistant/experiment-uploads/parts/receipts/{requestId}/report`。回执沿用方法的字段，`source` 额外提供文件名、大小、SHA-256 和已经匹配的标签。已取得编号的核验包括名称、类型、说明、原件归档记录和下载内容。

### 遗传背景 GenBank 草稿

能力返回 `entryTypes` 中的 `context` 时，使用 `/assistant/experiment-uploads/contexts/drafts/{draftId}`。multipart 接收单个 `.gb` 或 `.gbk` 文件及 `data`，后者为 JSON 文本 `{name, host, contextType}`。类型可选 `replication`、`transcription`、`translation` 或 `other`。其他字段沿用草稿的版本、确认和回执约定。报告路径为 `/assistant/experiment-uploads/contexts/receipts/{requestId}/report`。

正编号回读核验名称、宿主、类型、引用与单元概要。原始文件由 Assistant 私有保存并记录 SHA-256。报告列出 GPCS 实际提供的回读范围。响应丢失且缺少正编号时，原请求保持待核对，不按同名记录确认。

### 实验资料整批录入

获授权的入口在 `GET /assistant/experiment-uploads` 返回 `batchAvailable`，以及 `batchLimits` 中的 `maxFiles`、`maxFileBytes` 和 `maxTotalBytes`。一场实验可以同时包含多份元件和背景图谱。Web 在同一批次逐件传输，Assistant 按源表位置和依赖关系统一整理及核对。原件、批次状态、预检和回执均归当前操作者及目标库。

下表路径以 `/assistant/experiment-uploads/batches/{batchId}` 为起点，`batchId` 和 `fileId` 使用 UUID。写请求使用同源校验及可信代理授权。

| 请求 | 操作 |
| --- | --- |
| `POST`、`GET` 批次路径 | 创建批次或读当前状态。重复创建返回已有批次。 |
| `POST /files/{fileId}` | 暂存一份 multipart `file`。同一编号和原件重复发送返回原收件，同一编号换件返回 409。 |
| `POST /files/{fileId}/remove` | 以 `{version}` 在首次确认前移除或取消该文件编号，释放对应的收件额度。 |
| `POST /prepare` | 以 `{version, fileIds, note}` 整理指定原件。生成新的计划版本，以及拟登记、复用和待核对项。省略 `note` 或传 null 时沿用批次已保存的说明，空字符串明确清空。 |
| `POST /confirm` | 以 `{version}` 确认已准备的版本并启动登记。重复确认查看原结果。 |
| `POST /resume` | 以 `{version}` 恢复原已确认批次并核对待确认的登记结果。 |
| `GET /report` | 读取受保护的预检或汇总 QC，包括逐条关联、原件摘要和各项回执。 |

批次状态为 `collecting`、`needs_input`、`ready`、`running`、`complete` 或 `partial`。响应包含 `batchId`、`version`、`targetLabel`、`files`、`items` 和 `issues`。`appliedNote` 是当前批次已保存的说明。`preview` 提供实验元数据、测量数和部分记录供页面展示。`reviewUrl` 提供完整预检，登记过程及最终结果使用 `reportUrl`。单个登记项保留来源位置、证据、实际编号和可用回执。结果未知时保留原请求。`canAmend` 标记部分完成的批次可以修订未写操作，已完成对象保留原登记证据。

## 2. 会话与请求

活动对话采用服务端短时内存会话，完整成功回答另存本机 SQLite 历史。会话绑定可信身份和 scopeKey，闲置 30 分钟后内存释放，最近 6 轮结果留在内存，每个身份最多保活 5 个内存会话。默认 `v2` 编排模式下，本机 SQLite 同时持久化版本化会话状态快照（并兼容升级前无快照历史按近期轮次重建），因此闲置超时、内存淘汰或服务重启后，只要未触发授权撤销且未达单会话 100 轮上限，用户仍可用原 conversationId 继续对话；显式回退到 `legacy` 模式时仍仅限当前进程内存续聊，重启后旧 conversationId 返回 conversation_expired。对话状态只存结构化对象编号与任务摘要，证据每轮重新读取。

POST /assistant/query 的请求示例使用合成编号。

```json
{
  "requestId": "client-generated-uuid",
  "scopeKey": "demo-scope-v1",
  "conversationId": null,
  "message": "元件 RBS-A 在哪些实验里用过？",
  "pageObject": null,
  "selection": null,
  "locale": "zh"
}
```

message 为 1–2000 个字符。pageObject 可为 null。提供时类型为 part、experiment、method、context 或 calibration，编号为正整数文本。服务端返回 conversationId。选择候选时，selection 填本会话当前待选的 candidateId。服务复核其实体编号、名称和读取权限，再继续原问题。身份从可信请求上下文取得。

selection 统一为 {"candidateId": "本轮服务生成的随机标识"}。candidates 的每一项含 candidateId、type、id、name，以及可空的 experimentId、recordId、sampleId。type 允许 part、experiment、method、context、calibration、sample。除 sample 外，id 为相应对象编号；sample 的 id 为该实验内的样本原始标识，experimentId 必填。样本可对应多条测量，选择后读取该实验全部匹配 sampleId 的记录并保留每个 recordId。样本标识缺失时只允许选择实验；服务端保存候选映射，浏览器只回传 candidateId。

首页、目录和详情页都可按名称或带类型的编号查询。只提供对象时给出概览。可继续查询元件关联的实验、测量或实验整体条件。明确目标经详情验证后成为会话对象，优先于页面线索。明确说“当前页”时取页面对象。“刚才那个”和“条件呢”等追问使用类型相符的已核实会话对象。页面与会话对象冲突且指代不明确时，先请求用户明确目标。裸编号和没有可用对象的指代返回 clarification。明确目标的详情不存在时返回 empty。

实验编号与记录号各自核对。“实验 12 里的记录 1_1”与 “experiment 12's record 1_1” 都选择实验 12，即使请求来自其他详情页。记录号以完整原文和源记录等值匹配，含空格或标点的编号可加引号。缺少可解析的实验、元件等对象时，澄清提示所需类型及编号或名称。

名称查询先从 GPCS 目录获取候选，再按本次请求的精确或包含语义筛选。精确查询要求等值命中。重名、未读完的搜索和显式“名称包含”查询可返回候选，有限结果提供 name_search_partial。方法目录候选仅展示已获准目录返回的编号和名称，服务端填写 `verification=method-directory`，选定后读取对应详情并复核名称。明确要求先确认时，唯一命中也可供确认。其它候选按各自证据要求复核。改名或消失的候选提示重查，查询重试返回 409 candidate_changed。目标类型不明确时先澄清。

自由数据问句统一由配置模型生成结构化查询计划，服务端校验目标依据、完整条件、字段、匹配方式、权限与结果范围后执行固定只读工具。页面对象只解析指代，不授予权限。输出列、语言和来源要求独立于目标与筛选。“记录保存的测量值”属于读取；写入请求不执行。模型不可用或计划无法核验时明确说明，不能退回到丢条件的宽查询。结构化候选及续查沿用服务端计划，不重新调用模型理解原句。

普通明确的问题一次规划即可执行。遇到条件、范围或接续冲突时，最多再核对一次原问和已确认信息。用户可以用简短回复补上等待的对象或结果粒度，也可以修改最近实际执行的一项条件。例如，助手询问一条记录所属的实验时，在同一会话补上实验编号或名称即可继续查询原记录。已有候选列表时，数字选择对应列表顺位。服务端保留其余已核验参数，并重新核对访问范围及取数结果。

对话接续依据活动会话或 `v2` 持久化会话状态中的最近查询、当前对象与待补信息。换题或改动取数条件后，旧候选与页游标失效。上游分页游标（`pageCursor`）不跨重启保留，服务重启后使用旧游标返回 `409 page_expired`；已撤销授权或达到 100 轮上限的会话只读保留历史，网页可复制旧问题放入新会话重新提问。

元件关联查询按请求的行决定读取方式。实验清单用 `part_experiments` 汇总去重。询问“哪些实验的测量记录直接引用这个元件”仍是实验清单。逐条测量、测量名、原值及单位使用 `measurements`，即使只展示每条记录所属的实验编号。服务端对不符的范围和粒度提供一次修正机会。DOI 等未知展示列单独标记不可提供。

明确的直接或经背景限制保留在 `appliedQuery.relationshipKinds`。遇到需要模型判断的范围表述，模型引用原话并复核范围，修正过程中发生范围冲突时先澄清。无范围限制或要求两类时查询两类。“直接列出”和标明关系类型属于展示要求。实验汇总对同属两类的实验采用直接关联分类，背景实验汇总只包含仅经背景关联的实验。记录查询使用关系记录范围，预算不足时返回部分覆盖。查询仅经背景关联实验中的全部测量时，提示用户选择实验清单、按实验编号查看测量或读取背景关联记录。上游缺少汇总能力且无法核实背景实验集合的排除条件时，返回同样可继续操作的范围提示。

纯问候、感谢和助手能力咨询另走轻量对话出口；可识别常见中英文短句及句尾标点。返回 status=answer、summary为服务端定义的受控短回复，sources/facts为空，不读取当前元件详情，也不使用模型生成无依据的实验事实。保留当前追问对象并清理旧候选。带数据请求的混合句仍走检索；回答语言遵循本轮语言规则。轻量回复仍受既有访问范围、会话、重试和归档约定约束。

等待选择时，活动会话保存候选、原问题、已判定的查询任务和本轮回答偏好。选择后继续原任务。“名称包含”的候选选中后显示概览。选中、换题、过期或撤权时释放待选状态。

每个会话同时只处理一轮。requestId 的重复请求在同一身份、会话和相同请求内容下复用进行中任务或已完成响应；内容不同返回冲突。首次请求尚无 conversationId 时，以可信身份、scopeKey 和 requestId 定位该轮，避免网络重试新建重复会话。处理中的另一个 requestId 返回 turn_in_progress。缓存响应只在重新确认范围及授权有效后返回，已完成响应仅缓存最近 6 轮，随会话过期释放。已淘汰轮次的 requestId 以有界过期标记保留至会话结束，重复提交返回 409 request_expired；每会话最多接受 100 轮，达到上限返回 409 conversation_limit 并提示新建会话，用于同时约束标记集合大小。客户端取消等待后，可用同一个 requestId 查询该轮结果。已经收到明确失败结果后，用户再次尝试使用新的 requestId 发起新一轮。

### 回答语言与展示偏好

`locale` 可选 zh 或 en，省略或 null 时仍接受请求。语言优先级为明确的中英文回答要求、本轮 locale、旧调用方的问题主要语言，最后默认中文。识别到冲突或未支持的语言要求时返回 clarification；无效 locale 返回 422 invalid_request。界面的地区语言由前端归一化为 zh/en。

新回答通过 `answerLanguage` 保存实际语言，`responseStyle` 保存 default、brief 或 ids_names。用户可要求简短回答，或只列实验编号和名称；这些偏好只影响展示，不改变检索目标、来源、权限及覆盖提示。数据库原名、步骤正文、数值和单位保持原记录，不按界面语言重写。

发送前固定本轮语言和页面对象。候选选择、实验/关联续页、字段分段及Methods按钮均继承原计划和展示偏好。网络重试须保留完整请求体，同一个 requestId 改变 locale 等内容返回 request_conflict。已保存回答与 Markdown 复制按该轮 answerLanguage 呈现，按钮等界面操作文字跟随当前界面语言；模型自行输出的语言不能覆盖已确定的用户要求和locale。

### Methods 查询

`pageObject`、来源及候选支持 method 类型，capabilities 的可读类型包含 method。支持任意页面按编号、完整名称查询方法，按标题关键词查找方法，以及读取指定实验登记的方法。询问某主题或物种有哪些「实验方法 / 测量方法 / protocols」时按方法目录检索，区别于筛选实验列表的 `experiment_search`。在 `v2` 默认全量范围（`resultRange="all"`）下，方法标题检索在本轮 HTTP 预算内逐条复核全部匹配方法；若匹配数超出本轮预算，返回 `status="partial"` 与 `methodSearch`（含确定性 `generation` 与 `nextCursor`），支持通过 `pageCursor` 零模型续页（目录内容变动返回 `409 search_changed`）。显式请求首批（`resultRange="batch"`）或 `legacy` 模式继续最多展示 `name_candidate_limit` 个经详情复核的结果（默认 8 个）；目录未查完或超过展示限制返回 partial，完整查完标题但无匹配返回 empty，不推断步骤正文也无匹配。

询问实验使用了哪个方法时，返回 `experimentMethod` 登记结果，包含实验和方法的核实来源；明确请求步骤时才返回方法正文，并令 experimentMethod 为 null。登记结果不依赖模型摘要，不因模型不可用而添加降级提示。

`experimentMethod` 包含 experimentId、可空的 methodId/methodName 和 registrationState：

| registrationState | 字段与来源要求 |
|---|---|
| verified | methodId、methodName 均有值；实验和方法须有对应来源，methodName 与方法来源的原名一致 |
| unregistered | methodId、methodName 均为 null；保留已核实的实验来源 |
| unavailable | 保留实验登记的 methodId，methodName 为 null；保留实验来源，不生成未核实的方法名称或详情链接 |

登记源字段的缺省、null 和空字符串另外通过 display.columnIssues 的 methodId 状态说明。上游旧数据以 0 表示未登记时保留明确提示，不生成方法 0 的链接；registrationState 继续表达登记关系，不能用其归一化后的 null 倒推源值。

方法详情保留操作顺序和正文 Markdown，包括段落、表格；元数据标题按文字转义。步骤正文受 `method_text_chars` 约束（默认10000字符），按完整步骤边界展示，无法容纳的步骤保留标题与详情提示，返回 partial。前端复用安全 Markdown 渲染及链接过滤。来源按经核实的 method 编号链接到 `/method/:ID`。

实验登记 `methodID` 为空时返回 empty 并保留实验来源；已登记方法详情不存在、超时或暂不可用时返回 partial，保留已核实的实验来源。401/403 仍拒绝整轮证据并撤销当前范围的活动会话与持久化续聊状态。直接方法查询在无可核对来源时使用原有错误响应。method 来源和候选进入现有缓存、历史、标题与访问范围复核；重启后归档可读，默认 `v2` 模式下未撤销会话可继续追问，旧历史格式沿用现有默认值。

### 可见字段读取

明确对象后可询问序列、标注、区段、备注、属性、引用、结构、作者、日期、分布、记录原值、原件或结构关联。
`visibleFields` 保存 `entityType/entityId/fields/page/pageCount`及可空queryId/nextCursor；fields中的state区分present、missing和null，value保留API实际JSON值，包含0。按钮通过pageCursor续查，冻结原对象与字段并检查分段内容变化；旧历史缺游标时仍可读取和复制。
显示字段按visible_text_chars分段，可用同一对象与字段加“第2段”读取；结构关系使用“第2页”。英文续问对应 segment 2 和 page 2。响应仅保存当前段值。长字符串representation=text-fragment；长结构为json-fragment，offset/totalCharacters注明原序列化字符范围，可顺序拼接后解析。常规字段representation=value保留原类型。

元件字段来自part/detail，属性包含原测量与条件、校准及参考编号；原件通过part/{ID}/originals取白名单元数据，私有路径不返回。
背景结构及引用来自context/detail，结构关联经relationships读取。实验原测量/分布以记录ID保留，可用“记录原值，记录ID=r1”定位。
校准来源类型为calibration，由现有Web校准预览读取，不能拼接不存在的独立页面。方法长正文可用“步骤原文”分段。

目录显式筛选语法如“查找功能为CDS的元件”、“查找作者包含Lab的方法”，支持现有目录的名称/编号/功能/序列/类型/宿主/日期/作者白名单。
每页使用候选限额，逐项核对实际字段；部分页明确范围，不宣称全库完整。可指定“第2页”，页间变动需重新查询。
方法步骤正文搜索如“查找步骤包含酵母的方法”调用method/search，可指定页码。服务端校验同一generation并复核每个方法详情及命中步骤；methodSearch含page/pageSize/total/hasMore/generation及可空queryId/nextCursor。按钮使用pageCursor，末页保留queryId，409提示重查。正文精确匹配若工具不支持则明确说明，不能替换成包含查询。旧API无此接口时仅适用的第一页有界回读，未完成全部目录则partial。

### 宿主与条件查询

支持按明确宿主字段发现关联实验，以及按整体条件、记录条件或记录覆盖后的有效条件核对实验。询问“实验条件是酵母”时先澄清宿主、菌株或培养基含义。支持多个精确宿主取并集，最多三项条件取交集。宿主与记录条件由 GPCS 在同一记录上核验，数值比较保留原单位。泛称“酵母”返回有界结果并提示指定宿主，“酿酒酵母”对应 Saccharomyces cerevisiae，完整覆盖以选定精确宿主范围为准。

条件计划按原话和已核验的会话参数定位字段、比较方式、对应值、单位及作用范围。筛选用语“培养基”对应 `Medium`。明确指定字面字段名时按给出的名称查询。仅在展示列或格式示例里出现的条件词只影响展示。规划修正继续核对已明确的全部条件和宿主。

`Answer.experimentSearch` 可空，旧历史缺省为 null。非空时包含 `items` 和 `coverage`。每项有 `experimentId`、`name`、可空的登记 `methodId`、`contextIds`、`recordIds` 和 `conditions`。条件包含 `name`、原始 `value`（数值、字符串或null）、`unit`、`scope`（experiment/record/effective/context）和可空 `recordId`；宿主证据用 name=host、scope=context 及已核对的背景host原文。登记方法只有在method来源可核对时提供详情链接；同一方法合并说明，但各实验保留登记映射。

覆盖包含 `complete`、可空 `total`、当前页已核对数量 `verified`、累计 `seenCount`、`hasMore` 和可空 `nextCursor`。原生查询每页使用一个 `GET /experiment/search` 返回的已授权批量证据，核对ID顺序、总数和generation；无需逐个重读实验详情。`queryId`为首轮requestId，Web与历史展示据此合并同查询相邻页；原始各页仍单独归档。seenCount用于显示累计浏览数量，verified对应当前items，不混淆两个范围。只有全部页已读完才complete=true。

`POST /assistant/query` 可提交 `pageCursor`，须同时有活跃conversationId且不能带selection。令牌为随机不透明值，服务端绑定会话、授权范围、原问题、筛选、上游游标、generation与queryId；续查沿原条件，不信任本轮message中的改写。每个会话保存一个待续页状态，令牌不进入长期可恢复状态。重复相同requestId复用缓存页并重新核验来源；数据版本变化返回409 search_changed，令牌无效返回409 page_expired，活动会话过期沿用conversation_expired。续查失败不降级到有界扫描。

`methodsRequested`说明是否查询登记方法，`methodsCoverage`含本响应合并后的唯一登记方法数requested、详情已核对数verified与complete。实验覆盖与方法详情覆盖分开：方法暂不可读不抹去实验结果，方法链接仅依据可核对的method来源。前端可按queryId合并各页items和sources，再按methodId重组方法展示。

精确宿主及组合筛选在原生接口不可用时返回search_unavailable，不改用包含匹配或删掉条件。泛称“酵母”的既有有界发现与精确标签查询分开，必须显示范围有限。缓存与历史回读按当前权限重新核验背景、实验和方法来源。新增分页字段在旧历史中有缺省值。

带条件查询请求 GPCS 的 `checkConditionFields`。字段均确认存在且筛选无匹配时返回 `empty`，保留本次执行条件和零项覆盖。零项且存在字段缺失或未核实时返回 `clarification`，指明原请求字段，来源与事实为空，`experimentSearch`、`appliedQuery` 为 null。旧响应未返回字段核对信息时，有来源的匹配仍可展示。有界旧检索有已核对命中时标注部分覆盖，零项使用字段未核实提示。显式 null 或与请求字段、命中矛盾的核对信息返回 `502 upstream_invalid`。

### 历史列表与详情

首次 query 分配 conversationId，首个成功归档轮次创建历史记录，不需要单独 POST 会话。保存原问题、发送时 pageObject、requestId、请求语言及完整已验证 Answer、所属 Cookie/scopeKey 和 UTC 创建/更新时间。标题只从用户首条成功保存的问题去除格式并截取 80 个字符，不从模型推导实体名称。所有成功保存的轮次独立于 6 轮 RAM 缓存保存；每会话仍最多接受 100 轮。归档失败或容量满不会丢弃实时答案，Answer.notices 增加 history_not_saved，明确该轮无法从持久历史恢复；不自动淘汰原历史。若首次归档失败后沿同一 conversationId 继续提问且存储恢复，标题取首次成功保存的问题；失败轮不自动补写，重复其 requestId 仍复用原来的未保存结果。

`GET /assistant/conversations?scopeKey=demo-scope-v1&offset=0` 返回本 Cookie、本范围的列表。offset 为 0 至 2^63-1 的整数，默认为 0，每页最多 20 个，按 updatedAt 倒序排列。同页每个会话首轮的来源、候选和页面对象须按各自证据方式复核当前权限，才能返回首条成功保存的问题标题。

```json
{
  "scopeKey": "demo-scope-v1",
  "items": [{
    "conversationId": "server-generated-uuid",
    "title": "这个元件在哪些实验里用过？",
    "updatedAt": "2026-01-01T00:00:00Z",
    "turnCount": 2,
    "resumable": true
  }],
  "total": 1,
  "hasMore": false
}
```

`GET /assistant/conversations/{conversationId}?scopeKey=demo-scope-v1&before=21` 读取小于 before 的最近 20 轮；省略 before 时取整个会话的最近 20 轮。turns 始终按 sequence 升序，sequence 为正整数，before 接受 1 至 2^63-1 的整数，越界使用 422 invalid_request。响应为：

```text
{
  conversationId, scopeKey, title, resumable,
  turns: [{sequence, message, pageObject, answer: 完整 Answer}],
  hasMore,
  nextBefore: 最早 sequence（hasMore=true 时），否则 null
}
```

读取前对本页所有轮次的 sources/candidates 与 pageObject 去重，并复核首轮实体以保护标题，空页也复核首轮。方法目录候选通过当前方法目录按编号复核，同一实体同时具有详情证据时采用详情核验。无标记的旧候选和详情来源继续核验详情权限。实验汇总来源按下文的汇总方式复核。任何 401/403 整页拒绝，并清空当前共享范围内存。并发复核期间发生撤权时，迟到的历史返回 forbidden，缓存重试返回 conversation_expired。超预算或上游失败同样整页失败。读取使用当前权限，返回当时保存的 Answer。

旧历史缺少 answerLanguage、responseStyle 或 experimentMethod 时，读取分别使用 zh、default 和 null，不回写原 JSON。升级与回退须按[运行部署](deployment.md#查询版本升级与回退)配套保留历史副本；旧版程序不保证能读取新增请求字段。

在默认 `v2` 模式下，只要会话归属与范围匹配、未被显式 `401`/`403` 授权撤销且未达到单会话 100 轮上限，`resumable` 即为 `true`（即使内存闲置 30 分钟淘汰或服务重启后仍可无缝续聊，并兼容升级前无状态快照的旧历史按近期轮次重建上下文；读取历史本身仍不调用模型，也不延长内存闲置时间）。显式回退至 `legacy` 模式时，`resumable` 仅反映当前进程内存是否有效，闲置 30 分钟、容量回收或服务重启后为 `false`。不可续聊的历史仍可查看，并可通过网页将旧问题放入新会话。Cookie 丢失后无法定位原浏览器历史，Cookie 也不能授予 GPCS 数据权限。

`DELETE /assistant/conversations/{conversationId}?scopeKey=demo-scope-v1` 返回 `{conversationId, deleted:true}`。只删除本 Cookie、本范围的归档及对应 RAM，不访问 GPCS 或模型，因此上游暂时不可达时也能清理本地。正在处理的会话返回 409 turn_in_progress，删除后旧 conversationId 不能继续查询，迟到结果不能重建已删除会话。没有对应归档或属于其他 Cookie 均为 404 conversation_not_found；范围变化为 409 scope_changed。配置尚未授权时仍拒绝删除。

历史列表、详情与删除沿用 `{requestId,code,message}` 错误结构，requestId 可为 null，所有响应带 Cache-Control: no-store。历史读取失败不会静默删归档或改变已保存内容。

## 3. 回答

成功响应固定包含以下字段；空列表和 null 按表中约定返回。

| 字段 | 类型与用途 |
|---|---|
| requestId、conversationId、scopeKey | 字符串，分别对应请求、会话和本次验证的范围 |
| status | answer、clarification、empty、partial、unsupported、sources_only |
| answerLanguage | zh 或 en，实际回答语言；旧历史缺省为 zh |
| responseStyle | default、brief 或 ids_names，展示偏好；旧历史缺省为 default |
| summary | Markdown 字符串或 null。摘要无法可靠生成时为 null |
| candidates | 数组，元素按上文候选结构返回；澄清用，其余为空 |
| sources | 数组，元素含 sourceId、entityType、entityId、label。前端根据 entityType/id 生成本地命名路由 |
| facts | 数组，具体结构见下文，由查询结果生成 |
| experimentDetails | 数组，元素含 experimentId、name、globalEnvironment、sourceIds。来自已获准读取的实验详情，即使测量行为空也返回整体条件 |
| coverage | 包含 direct、context、records，具体按下文场景返回。关系组含 loaded、total、hasMore、indexPartial，total 未知时为 null |
| notices | 数组，元素含 code、text，说明字段缺失、限制或部分失败 |
| partExperiments | 对象或 null；仅列元件关联实验时提供，结构与验证规则见下文。旧JSON缺少时默认为null |
| partOverview | 对象或 null。元件概览含 partId、functionality、sequenceLength、noteExcerpt 和 strength。旧历史缺字段时默认为 null |
| experimentMethod | 对象或 null；实验所用方法的登记结果，结构与来源要求见 Methods 查询。旧历史缺省为 null |
| experimentSearch | 对象或 null；宿主与条件查询的实验列表、方法登记及分页覆盖，见相应查询章节 |
| visibleFields | 对象或 null；当前可读字段或片段、页码及表示方式，见可见字段读取 |
| methodSearch | 对象或 null；方法正文搜索或标题续页的 page、pageSize、total、hasMore、generation、queryId 和 nextCursor |
| display | 对象或 null，含 format、columns、sourcePlacement、unavailableColumns 和 columnIssues。网页和 Markdown 使用同一组列、来源位置和逐单元格缺失原因。 |
| appliedQuery | 对象或 null；实际执行的宿主匹配方式、条件及作用范围、AND/同记录要求和关系类型，用于展示本次筛选说明 |
| presentation | text或measurements，默认为text；只有明确数据回答才能启用无摘要时的事实表回退，旧JSON不从facts猜测意图 |

每条 fact 包含 sourceIds、experimentId、recordId、sampleId、contextId、partIds、relationshipKinds、measureName、value、unit、recordEnvironment。value 保留上游实际类型及精度，空值与 0 分开处理。recordId 缺失或无法唯一匹配时，输出 experimentDetails、实验来源和缺失提示，不生成该行的数值 fact。全局条件集中在 experimentDetails，按 experimentId 关联，首版不做单位换算或自动合并实验条件。

列实验回答的 partExperiments 包含partId、experiments、可空queryId及coverage；每行含experimentId、relationshipKinds和可空methodId。partId必须有对应part来源，每个实验必须有对应experiment来源，实验和关系种类去重。只有通过稳定记录身份和成员核验的关系进入列表；单独获取详情不代表关联已确认。关联列表不复制未请求的测量数值表。

关联coverage中的verified是本响应唯一实验数，seenCount是整次查询已核验的唯一实验数。新汇总total来自ready索引的唯一实验计数，首批即可给出；旧记录回退在遍历完成前total未知，不能拿记录数代替。所有页完成、没有缺口且版本一致时complete才为true。预算用完返回partial及nextCursor，分别保留汇总游标或旧记录页内位置。Web按queryId和实验ID合并。新汇总代次变化返回source_changed，旧记录索引变化返回search_changed，均不能拼接新旧集合。PartExperiments的可选generation保留汇总代次，空列表缓存重试也核对此字段。

display.columns决定所需列与顺序，旧回答缺display时按原格式显示。unavailableColumns表示整个工具不支持的列；columnIssues按entityType/entityId/可空recordId/column标识单元格，state区分missing（源字段缺省）、null、empty（空字符串）、unread（预算未读）、unavailable（读取失败）及unknown（已读但无法判定源态）。未读方法号不能显示成未登记。投影、逐行状态和必要的部分覆盖提示共同用于网页和Markdown复制；字段值及来源均来自工具证据。

partOverview.partId 对应已验证的 part 来源，名称从该来源取得。序列长度以 bp 表示，缺少序列时为 null。备注使用有界摘录。strength 的 selectionOutcome 沿用 GPCS 的默认强度选择结果。display-default 和 first-valid-default 携带原数值与单位，零值有效。no-valid-measurements、default-unavailable 和 default-ambiguous 的数值为 null。缺少强度摘要时 strength 为 null。读取旧会话时，已归档的 strength.reason 在响应中转换为 selectionOutcome，SQLite 原记录保留。

实验概览给出编号、名称、已记录日期和测量记录数。整体条件从 globalEnvironment 提取，保留原值、单位和已有分布，附实验来源。查询记录测量时使用独立的测量回答。

关联列表优先调用 GPCS 按实验汇总接口，每轮程序读取最多3个50项页，不逐页调用模型。105项可在一轮完整返回；超过150项时保留原查询与不透明游标。直接和背景分类互斥，直接存在的实验不重复计入背景。仅标准未注册路由404或明确501允许退回既有记录接口；业务404、权限拒绝、索引503及畸形响应不回退。generation变化返回409 source_changed，不能拼接不同版本。方法编号来自已核验汇总，不额外加载方法正文；0保留并提示旧格式语义，不生成方法0链接。

新列表可选 sourceEvidence 记录每个实验来源的 entityType/entityId、mode、scopeKey及generation，由服务端构造并随Answer归档。association-summary表示实验汇总证据，record-facts表示严格事实证据；旧历史无字段时沿用严格核验。仅汇总来源按最多50个ID批量检查当前访问，混合来源按最严格证据处理；方法正文等独立来源仍按原路径检查。历史当前可访问时可读旧版本结果；同requestId缓存重试遇到generation改变返回409 source_changed，要求新requestId，不覆盖旧答案或追加历史。跨批版本变化、漏回/重复/多回ID及权限失败整条拒绝。

关联实验回答生成“元件关联的实验”和“说明”两节。默认表格包含编号、名称、关联方式及测量链接；ids_names 仅显示编号和名称两列。名称来自 sources，链接由前端命名路由生成，“查看测量”定位到实验详情的 `#experiment-records`。说明由服务端按已核实关系生成，不调用自由模型摘要；只列编号与名称时不追加摘要。关联列表保留所需实验详情、coverage 和 notices，不额外生成全部测量 facts；必要覆盖及历史保存提示保持可见。

专门询问测量使用数据摘要路径，返回presentation=measurements；无可靠摘要时，网页用已验证facts回退展示实验、记录、样本、测量、数值与原单位。模型摘要采用本轮语言，要求保留原数值精度、单位、零值和未知值，且不得从名称或日期推断实验设计。未执行元件关联查询时，不把空的内部关联元数据作为实验“没有关联”的证据。来源校验和提示约束不能证明自由文本的科学正确性，真实模型结果仍须核对原始来源。覆盖有限或读取变化的必要提示以简短说明保留，history_not_saved始终可见。旧历史使用原summary、来源和必要提示，即使summary缺失且有facts，也不自动推断为测量问题；不重新调用模型或改写历史。原summary本身的内容保持当时版本。

状态优先顺序为权限失败的 HTTP 错误、其余无法取得证据的 HTTP 错误、clarification、unsupported、partial、empty、sources_only、answer。需要模型摘要的路径中，partial 与模型失败同时发生时保留 partial、summary=null，并加入 model_unavailable 提示。实验本身已核实但没有测量行时，返回来源和 missing_measurements 提示，使用 answer 或 sources_only；empty 表示本次查询没有匹配对象、关联或登记方法，不代表数据库其他范围没有记录。直读实验时 coverage 的 direct/context 均为 null，并额外返回 records={loaded,total,hasMore}；关系检索时 records 为 null，direct/context 按关系条目数量统计，去重后的测量数由 facts 长度表达。

GET capabilities 失败响应的 requestId 可为 null；POST 的 requestId 使用客户端请求值，格式不合法时由服务生成。首次 query 必须校验 capabilities 是否 available，false 时返回 503 scope_unresolved 或 gpcs_unavailable。

当前活动会话确认本轮因 GPCS、模型暂不可用、超时或规划无法核实而失败时，错误响应额外返回 `retryable: true` 和 `conversationId`。包括首次提问在内，客户端可在该会话使用新 requestId 重试原问题、页面与展示偏好，也可主动修改问题。未收到确定响应时，重发相同 requestId 和完整原请求。权限或范围失效时清理重试上下文。

网页发送前以 `X-Assistant-Request-ID` 传递本次请求的 UUID 给 capabilities。诊断日志可按该编号关联预检、探测错误类别和后续查询 POST。服务器独立核对身份和访问范围。

`display.sourcePlacement` 缺省为 `default`，旧历史沿用原布局。`afterTable` 将可打开的来源列在表后，适用于显式列和默认实验表。表内的编号与名称显示为普通文本，之前的 `source` 列移至表后。页面和复制的 Markdown 使用相同顺序。对象候选的 `referenceScope` 为 `page` 时指发送时页面，为 `previous` 时指前次查询，缺省或 null 表示普通候选。按钮优先显示已核实名称，只有编号时显示对应角色与编号。提交选择时使用 `candidateId`。

重复请求复核当前授权及缓存答案来源。临时无法复核时，错误返回 `recoverRequest: true`，客户端保留原 requestId，待恢复后取回既有结果。缓存的失败请求也须通过当前授权检查才可返回其重试信息。

## 4. 错误和预算

错误响应为 {"requestId": "…", "code": "…", "message": "…"}，不带旧来源。code 和 HTTP 状态不随语言变化；查询错误使用本轮回答语言。capabilities 与历史 GET/DELETE 可带 locale=zh/en，仅控制系统提示，不参与身份、权限或 scopeKey 推导。参数校验失败时优先使用仍可读取的合法语言参数，否则采用缺省语言。历史正文始终保留各自 answerLanguage。

| HTTP 状态 | code 与处理 |
|---|---|
| 401 / 403 | unauthenticated / forbidden，清除网页旧对话，按目标站点登录方式处理 |
| 404 | conversation_not_found，历史不存在或不属于本浏览器 |
| 409 | scope_changed、conversation_expired、turn_in_progress、request_conflict、request_expired、conversation_limit，分别刷新范围、开始新会话、等待当前轮、停止重复提交、提示重新提问、开始新会话。candidate_changed 表示恢复本轮候选时发现实体改名或消失，请重新查询 |
| 422 | invalid_request，显示输入问题，保留用户文本 |
| 429 | session_limit / service_busy，分别提示浏览器会话数或服务容量已达上限，稍后重试 |
| 422 tool_budget | 固定读取次数耗尽，提示本次请求超过调用限额 |
| 502 upstream_invalid | 上游返回内容或身份校验无效，提示本次结果无法核实 |
| 503 / 504 | gpcs_unavailable、model_unavailable、query_timeout 表示 GPCS、规划服务暂不可用或超时，按响应给出的恢复方式操作；本机历史不可读或不可删除返回 503 history_unavailable |
| 500 | plan_unverified 表示核验后仍有查询要求无法确认。本次目标查询尚未执行，服务端不新增成功历史；响应携带 requestId、conversationId 和 retryable=true，供用户重试或修改。 |

下列数值为初始配置，真实联调后按测量调整并记录。每轮执行一个经校验的数据查询，最多20次GPCS HTTP请求、2次模型请求，同一会话串行，GPCS并发最多3。模型第二次调用用于修正规划或可选摘要，不能同时超出总额。关系pageSize=20，默认有限批次；请求全部时在预算内续取，每响应最多核验10个实验详情，余下保留游标。连接超时5秒，GPCS单请求15秒，模型单请求60秒，全轮120秒。规划调用实际超时还需扣除一次GPCS请求和响应预留，避免模型用尽检索时间。网络重试沿用requestId，数据版本变化要求从头查询。

限额按现有维护约定附带以下目的与边界验证。

| 限额组 | 作用范围与目的 | 达到上限后的行为及验证 |
|---|---|---|
| 2000 字输入、6 轮历史、每身份 5 会话、30 分钟闲置 | 限定单次输入与服务内存，控制模型上下文规模 | 超长输入返回 422；历史移除最早轮次；新会话超限时回收最久未使用且无在途请求的会话，全忙则返回 429 session_limit；过期返回 409。分别验证界限内、界限处与超限 |
| 工具、HTTP、模型次数及并发 | 限定单轮工作量和上游负载 | 总预算取最先耗尽者，仍有未查内容时返回 partial；无可用结果时提示限制。验证调用错误及索引重取也计入预算 |
| 两类关系分页与实验详情数量 | 控制元件关联扩展的规模 | 分类别累计 coverage，达到条数上限后停止扩展。验证跨页重复结果、总数未知及超过 10 个实验时的提示 |
| 连接、单请求及全轮截止 | 限定等待时间，及时回收请求资源 | 下游请求使用单请求上限与剩余时间的较小值；规划服务超时返回 model_unavailable，摘要超时可返回 sources_only，检索超时按已完成范围返回 partial 或 query_timeout。使用受控时间验证临界情况 |
| 名称搜索每类默认 2 页，每轮最多展示 8 个候选 | 限定目录读取和候选复核成本 | 满页继续核对，未读完或候选超限提示 name_search_partial。测试覆盖短页、满页、跨页重名和上游故障 |
| 元件备注摘录默认 240 字符 | 限定概览内容 | 长备注截断并显示省略号 |
| 响应体与证据大小 | 限制读取内存和模型输入 | 响应体超限中止读取并返回 upstream_invalid；证据仅按完整记录裁剪，保留来源和覆盖提示。验证首条记录就超限时不会产生空证据结论 |

历史容量另设每浏览器 100 个归档会话、服务总计 1000 个、逻辑正文 128 MiB；逻辑正文按各轮保存的 Query JSON 与 Answer JSON 的 UTF-8 字节合计，不等同 SQLite 文件大小。删除释放逻辑配额，SQLite 可复用空页。所有容量检查与本轮写入同属一个事务，不自动删除已有记录。数量满时已归档会话仍可追加，直至正文或会话轮数达到上限。满额及磁盘错误仍返回实时 Answer，并加入 history_not_saved。

历史读取独立使用 history_http_limit=512 和 history_timeout_seconds=120，继续共享最多 3 个 GPCS 并发。512 覆盖一页 20 轮、每轮 20 个不同候选的 400 个实体，再留首轮标题及探测余量；跨轮重复实体只复核一次。自定义配置或更大证据集合耗尽调用次数时返回整页 tool_budget，达到时间期限时返回 query_timeout，不复用单轮 20 次预算，也不返回半页旧证据。HTTP 预算、超限及截止时间均有公开请求边界测试。

以上初始数值均作为具名配置集中管理，实际配置随运行记录保存，后续调整保留原因与测量依据。

服务端启用 v2 时，元件关联实验清单与逐条关联测量经过有界的提案复核，复用原有读取、列、分页与来源。模型可在同一 Schema 中重提有争议的字段，重复无进展时停止。准备关联上下文时只投影本次获准的目录身份及相关的最近至多六轮操作摘要。开关及预算由部署配置管理，Web 继续使用 `POST /assistant/query` 的原请求和响应。

每个上游响应最多 5 MiB，送入模型的证据 JSON 最多 24000 个字符，按完整记录裁剪并给出覆盖提示。元件长序列已支持按段读取；原件公共元数据与现有授权下载入口已接入，原附件内容解析和全文检索尚未实现。服务日志保留请求编号、范围标识、状态、耗时和读取数量，凭据及完整实验内容不进入默认日志。
