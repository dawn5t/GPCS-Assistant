# GPCS Assistant 应用结构

入口 `assistant.App.create_app` 装配配置、HTTP 客户端依赖、全服务读取并发、内存会话及本机历史存储。代码目录使用小写单词，业务模块采用大驼峰；框架约定文件名保持不变。

| 模块 | 职责 |
|---|---|
| App、Settings | 装配应用和显式依赖、读取并验证启动配置 |
| service/Routes | 注册 HTTP 路由、中间件和异常转换；响应校验后进入会话归档 |
| contracts/Contracts、Failure | 公开输入输出类型、共享实体类型及受控失败 |
| application/Access | 服务端固定共享访问范围；authenticated 在可信身份源实现前不可用 |
| application/Conversation | 浏览器 Cookie 所有者、短时会话、在途任务、最近结果及有界过期标记；完成任务内归档与同步删除 |
| infrastructure/History | 标准库 sqlite3 的参数化 SQL、原子归档、归属查询、20 项分页、容量检查及删除 |
| application/agent/QueryIntent、Planning | 从文字分别识别查询任务、明确目标和指代；声明结构化计划并通过模型补充意图 |
| application/agent/Discovery | 识别宿主或明确字段的实验筛选，声明条件值、单位和作用层级；歧义问题先澄清 |
| infrastructure/GPCSClient | 固定地址的 GET、目录名称分页、详情身份及字段验证、授权与读取预算 |
| application/query/Retrieval | 从已核对字段整理概览和条件。维护关联分页、记录身份与来源 |
| application/query/Methods | 方法标题查找、步骤与引用展示，以及实验登记的方法；执行 method_search、experiment_method 和方法详情查询，保留范围与缺失提示 |
| application/query/Discovery | 从宿主背景关联或实验目录发现候选，回读真实记录核对条件并整理匹配证据、登记方法及覆盖状态 |
| application/query/Pagination | 调用原生实验分页查询、校验批量证据与累计数量，核实登记方法；不可用时按适用条件回退有界检索 |
| application/agent/Assistant、Summary | 目标优先级、候选续查、任务调度、模型降级；组织摘要证据并核验引用 |
| infrastructure/ModelClient | OpenAI 兼容或 Ollama 协议，按传入 schema 校验结构化响应，管理调用次数和截止时间 |

App 调用 `register_routes(app, config, assistant, conversations, history, *, gpcs_transport=None)` 注册 HTTP 行为。应用层通过 `plan(model, message, current)` 和 `summarize(model, message, result, *, associations_only=False)` 组织业务提示；ModelClient 仅接收指令、数据和 schema。基础设施依赖共享契约与配置，应用层承担业务含义及失败回退。

候选绑定原问题和任务。可确定的对象与任务直接查 GPCS，模型补充复杂问法的计划并整理已核实证据。服务端保留已解析的目标，模型提出的名称须出现在问题中。GPCSClient 根据实体类型构造固定目录请求，按过滤后的实际页长判断是否读完。查询、候选复核和关联取证共享同轮读取预算。

浏览器 Cookie 只隔离对话，不授予数据权限。共享范围由服务端配置固定。内存会话保存短期对象和最近请求结果；History 独立保存完整的已验证 Answer、原问题/pageObject、requestId、随机浏览器所有者、scopeKey、首条成功保存的问题的纯文本标题及 UTC 创建/更新时间。数据库路径只取 Settings，不从 Cookie 或模型输入构造。完成响应最多保留配置历史轮数，过期请求编号最多随该会话100轮上限保留。应用重启使活动会话过期，SQLite 归档继续存在，历史返回 resumable=false；读取不会创建或复活内存会话，也不恢复长期模型记忆。

GPCS 与模型通过构造参数提供 HTTP transport，测试替换的是外部 HTTP 协议，验收仍从公开助手接口观察。证据由检索结果显式组装；模型不写数值表。来源 ID 由实体类型和编号组成，只在当前响应用于引用，不作为认证凭据。候选和会话随机编号用于隔离与选择；不引入内容哈希。SessionObject 明确声明页面与候选字段；会话保存带类型的 Answer 任务及请求规范 JSON 指纹，指纹只用于相同 requestId 的内容冲突判定。缓存重试须重新读取各来源确认权限，目录可读不能替代实体授权。历史使用独立的 512 次/120 秒读取预算，继续共享服务 3 并发限制；按页去重来源、候选及页面对象后逐实体读取详情，全部通过才输出历史。列表首轮实体保护首条成功保存的问题标题；详情额外核对首轮，避免空页或其他分页泄露标题。任何 401/403 清空共享范围内存并递增进程内授权代次。capabilities 探测、query 创建 Session 前的探测与历史读取在跨 await 前后比较该代次，阻止另一请求撤权后仍返回迟到证据；缓存重试在复核完成后再次确认原 Session 仍有效。该计数只用于并发撤权判定，不进入归档或浏览器协议。原归档仅在后续权限重新允许时可读。

模型证据超限时复制事实列表以裁剪完整记录，保留调用者拥有的原证据表；其余读取对象仅由单轮流程拥有。GPCS 请求与模型请求都使用受控生命周期，失败关闭客户端。服务不调用写接口；现行 GPCS 关系 GET 不自动重建索引，索引维护通过上游显式管理流程执行。

真实接入需独立确认授权数据集、关系分页部署版本、实际模型名与允许发送范围，并人工核对摘要科学结论。当前只读实现不承担原始文件解析或上传。

列实验与查测量按意图区分，明确编号只决定实体。纯短句问候在数据读取前返回，无来源的数据回复只承担问候、感谢与能力说明；混合问题继续检索。显式编号的元件问题先收集证据，再在剩余模型预算内选择展示意图并生成说明，避免模型等待耗尽全部可读证据预算。

轻量回复由服务端受控短句生成，模型不控制未检索的实验陈述。Session仅在等待候选时暂存原问题，以免选择消息丢失查询意图；该有界字符串与候选一起清理。Answer的presentation显式标注数据回退，旧JSON默认text；前端不从已有facts或partExperiments=null猜测旧问题意图。

Retrieval从核验后的关系组装partExperiments，Contracts核对所引实体属于sources并拒绝重复身份。网页复用来源名称，以已核验身份生成表格和路由；模型不能控制行或链接。列实验的模型输入只含来源、关联身份与覆盖情况，短说明转义后写入summary；测量问题保留原数据摘要与事实回退。新字段可空，存储仍为同一Answer JSON，无schema迁移。前端仅减少展示与复制内容，服务端保留原证据和权限复核所需信息。

接口字段与会话协议见 [API 文档](api.md)，配置与上线步骤见 [部署说明](deployment.md)。

## 本机历史的写入与容量

History 直接使用标准库 sqlite3，不引入 ORM 或外部缓存。SQLite 文件锁冲突立即失败，不在单 worker 的事件循环内等待锁；读取/删除沿用 history_unavailable，实时查询沿用 history_not_saved 并保留答案。conversations 保存归属和标题时间，turns 保存规范 JSON 与正文 UTF-8 字节数。`BEGIN IMMEDIATE` 覆盖数量/正文容量检查、会话首次插入、轮次插入及更新时间；`(conversation_id, request_id)` 唯一约束防止重复归档。失败回滚不会留下半个会话；删除通过外键级联一次清除其轮次。读取在同一事务内取得分页与计数。

归档在 shield 保护的查询任务内进行，Answer 完成结构验证且会话仍持有效授权后写入；取消 HTTP 等待不会中止该任务；其内部处理 401/403 并立即撤销 RAM，不依赖仍有浏览器等待响应。明确失败不生成历史回答。归档不可用或容量满时，实时 Answer 保留并追加 history_not_saved；原记录不被静默覆盖或淘汰。默认只保留最近 6 轮 RAM 响应，所有成功保存的轮次独立留在 SQLite。删除拒绝忙会话，先完成本地事务，再移除对应内存和初始请求映射；此流程不访问 GPCS。

新字段在 Contracts 中声明，SQLite 读取显式构造分页 DTO，JSON 反序列化重新验证 Query/Answer。模型裁剪复制的事实列表与归档的序列化值各自承担隔离用途；历史返回使用新构造对象，不与活动会话共享可变答案。数据库不保存模型密钥或浏览器 Authorization。

原生实验查询支持明确宿主并集及最多三项组合条件，使用 API 批量证据逐页浏览；条件保留原始单位和各自的作用层级。Pagination 校验 generation、总数、顺序及累计数量，登记方法的读取覆盖独立记录。Conversation 中 PendingPage 保存最新随机续页令牌及原问题、筛选条件、上游游标、generation、累计数量和首轮 requestId（queryId），绑定活动会话的所有者及共享范围。过期、重启或撤权使令牌失效；续页版本变化要求重新查询，不静默降级。

旧 API 首轮返回 404/503 时，仅适用的单项查询回退有界发现；组合查询不可用时明确报错。泛称宿主先有界查找并提示具体范围。旧接口发现最多10次GET、最多8个背景，核对详情及方法与发现共享每轮20次GET；回退返回部分覆盖，数量未知保持null。每页 Answer 独立归档并按来源重核权限；Web 仅按 queryId 合并展示与去重，不改写原始归档轮次。


可见字段由agent/Fields识别明确元数据筛选、query/Fields读取和组织字段展示；Assistant只调度。GPCSClient负责目录/结构关系/原件响应校验，originals使用明确公共字段白名单。
visibleFields仅持有当前分段的结构值或明确标记的文本/JSON原文片段，结构分段可按offset重建；已知record/property/sourceFile嵌套字段由infrastructure/VisibleData声明类型并剔除内部扩展，公开feature qualifiers开放字段保留；不增加持久缓存或哈希。新的calibration来源进入既有逐对象历史和缓存授权核验。
