# 配置与部署

请求与响应约定见 [API 文档](api.md)。

## 安装与启动

要求 Python 3.11 或以上。依赖锁文件已在 Windows x64 和 Python 3.11 环境验证。以下 PowerShell 命令在 GPCS-Assistant 仓库根目录运行。

```powershell
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements.lock
.venv/Scripts/python.exe -m pip install --no-deps --no-build-isolation -e .
```

按[配置](#配置)准备仓库根目录的 `.env`，再从同一目录启动单 worker 服务。

```powershell
.venv/Scripts/python.exe -m uvicorn assistant.App:create_app --factory --host 127.0.0.1 --port 8012 --workers 1 --no-access-log
```

服务启动后可通过 `/docs` 查看请求和响应类型。

### 本地验证

依赖安装后，在仓库根目录运行测试。

```powershell
.venv/Scripts/python.exe -m pytest -q
```

测试通过公开 HTTP 入口使用模拟 GPCS 和模型响应及临时 SQLite。目标环境联调还需核对实际数据范围、模型连接及响应耗时。Starlette TestClient 当前有 httpx 弃用提示，升级依赖时需复查。

## 实验录入 v1 本机预览

配置 `GPCS_ASSISTANT_UPLOAD_PROFILE` 启用录入。将 Web 构建结果、只读 API 和 Assistant 路由放在同一回环地址下。入口代理认证单一操作者，去除传入的 `X-GPCS-Upload-Token`，仅对获认证的上传路由注入服务端令牌。代理维持浏览器 Origin 和 multipart Content-Length，转发报告安全头。Assistant 与可写 GPCS API 各自绑定回环。浏览器访问的 GPCS API 使用只读路由，上游写凭据留在服务端并限于隔离库。

| GPCS_ASSISTANT_ 配置后缀 | 用途 |
| --- | --- |
| UPLOAD_PROFILE | 私有 JSON 路径，每个配置绑定一个实验键和实验名 |
| UPLOAD_URL、UPLOAD_AUTHORIZATION | 固定回环 API 地址（含 /api）及上游服务端授权头 |
| UPLOAD_ORIGIN、UPLOAD_TOKEN | 浏览器同源入口及可信代理注入的随机令牌，至少 32 个字符 |
| UPLOAD_TARGET_KEY、UPLOAD_OPERATOR_KEY | 库和操作者的稳定标识。同库轮换凭据时沿用库标识，更换库或操作者时更新相应标识 |
| UPLOAD_DIRECTORY | 私有可写目录，存放 `receipts.sqlite3` 与 `drafts.sqlite3`。同库重启和重试沿用此目录 |
| UPLOAD_MAX_BYTES、UPLOAD_UNPACKED_BYTES、UPLOAD_ROWS | 文件默认 1 MiB、XLSX 解包默认 16 MiB、默认最多 512 个数据行 |
| UPLOAD_OBJECTS、UPLOAD_CATALOG_PAGES、UPLOAD_DEADLINE | 每类对象默认 32 个、查重最多 50 页、文件传输与各上游阶段各自默认 25 秒 |
| UPLOAD_DRAFT_INSTRUCTION_CHARS | 草稿修订指令默认最多 2000 个字符，超出返回 422 |

草稿路由沿用录入代理的令牌和 Origin。允许 `/assistant/experiment-uploads/drafts/{UUID}` 的 GET、POST，以及其 `/edit`、`/suggest`、`/confirm`、`/recheck`、`/link` POST。对象回填使用独立对象草稿的已核验回执，需要相应对象类型已启用。备份或迁移时一并保留实验与已启用对象的录入数据库。草稿原件和修订均为私有录入状态。未配置模型时可以直接编辑草稿。

方法录入通过 `GPCS_ASSISTANT_UPLOAD_ENTRY_TYPES=["method"]` 单独开启，可与实验配置同时使用。使用相同的目标库、可信代理令牌、Origin、操作者标识与私有目录。可用 `GPCS_ASSISTANT_UPLOAD_TARGET_LABEL` 指定显示名称，缺省取实验配置的名称或目标标识。目标 GPCS 库需启用 Method INPUT 模板并授权方法登记。代理须放行[方法草稿及报告路由](api.md#方法-input-草稿)。备份包含方法草稿及回执存储文件。

元件录入将 `part` 加到 `GPCS_ASSISTANT_UPLOAD_ENTRY_TYPES`。目标需启用单文件 GenBank，并放行[元件草稿及报告路由](api.md#元件-genbank-草稿)。`GPCS_ASSISTANT_UPLOAD_PART_NAME_APPROVALS` 指向部署侧的私有 JSON 数组，元素包含已批准的 `name`、`functionality`、原件 `sha256` 和审批 `reference`。应用启动时读取。元件预检和确认都要求三个字段精确匹配一条审批，审批依据随确认版本保留。配置缺省时仍能预检并查看具体待办原因。

遗传背景录入将 `context` 加到 `GPCS_ASSISTANT_UPLOAD_ENTRY_TYPES`，目标需启用单文件背景 GenBank，并放行[遗传背景草稿及报告路由](api.md#遗传背景-genbank-草稿)。备份保留各已启用类型的私有存储及回执。

以下配置使用合成名称与编号。启用前，在目标库核实对象详情、CSV 模板及元数据规格。`templateFile` 默认要求 `experiment-registration.csv`，可显式配置其他已获准模板。变更 API 地址前先归档待核对回执，并核实迁移后的库和实验身份。

```json
{
  "key": "synthetic-experiment-01",
  "targetLabel": "本地隔离库",
  "name": "合成测量 01",
  "date": "2026-11-30",
  "author": "Preview",
  "method": {"id": 301, "name": "Synthetic Preview Method"},
  "contexts": {"TEST-CONTEXT": {"id": 201, "name": "Synthetic Preview Context"}},
  "parts": {"TEST-PART": {"id": 101, "name": "Synthetic Preview Part"}},
  "partColumns": ["Part"],
  "measures": {"Signal": "AU"},
  "recordConditions": {},
  "globalConditions": {}
}
```

示例表头为 `ID,Sample,Context,Part,Signal,SourceQC`。从面板发起后，按报告中的编号核对测量和关联。任务原件、正式 CSV 与回执存于同一个私有 SQLite，和数据集一起备份。停用时移除上传配置、重启 Assistant，并撤掉代理写凭据。恢复运行时按原请求 UUID 核对待处理状态。

### 整批录入

在已配置可写实验录入的隔离环境启用 `GPCS_ASSISTANT_UPLOAD_BATCH_ENABLED=true`，并在 `GPCS_ASSISTANT_UPLOAD_ENTRY_TYPES` 开启相应的对象登记入口。可信同源代理保留既有身份和请求体限制，另放行 [整批录入接口](api.md#实验资料整批录入)所列路径。浏览器一次选文件，先按单件分开传输，确认后服务端逐项核验并登记。

`GPCS_ASSISTANT_UPLOAD_BATCH_FILES` 默认 64，`GPCS_ASSISTANT_UPLOAD_BATCH_BYTES` 默认 24 MiB，分别约束暂存文件数和合计大小。单件仍受 `GPCS_ASSISTANT_UPLOAD_MAX_BYTES` 和代理限制。`GPCS_ASSISTANT_UPLOAD_OBJECTS` 确定每类可核对的不同引用数，`GPCS_ASSISTANT_UPLOAD_BATCH_PARALLELISM` 控制批次内的上游并发，默认 4。`batches.sqlite3` 在既有写入目录保存批次计划、原件和进度。备份应包括该目录及子对象回执。常规录入和查询使用原来的配置。

采用用户经授权的模型线路并希望使用可选辅助整理时，启用 `GPCS_ASSISTANT_UPLOAD_BATCH_MODEL=true`。合规范围内仅发送必要表头、校验代码和候选槽位，完整表格、图谱、方法原件和上游凭据留在服务器。关闭模型后仍可使用确定性整理和整批登记。

## 配置

首次部署时，在新机的 `GPCS-Assistant` 根目录将 [`.env.example`](../.env.example) 复制为 `.env`，并从该目录启动 Assistant。模型提供方和密钥直接在 `.env` 中填写，见[配置示例](#模型提供方)。

配置变量统一使用 `GPCS_ASSISTANT_` 前缀。服务启动时读取工作目录里的 `.env`，同名进程环境变量优先。真实凭据仅保存在助手服务的私有配置中，`.env` 保持忽略。修改配置后重启助手。地址和模式本身不代表授权。客户端携带错误 scopeKey 仅返回 scope_changed，不撤销其他有效会话。

| 后缀 | 用途 |
|---|---|
| ACCESS_MODE | `shared` 支持服务端固定共享数据；`authenticated` 尚无可信身份适配，保持不可用 |
| SCOPE_CONFIRMED、SCOPE_KEY、SCOPE_LABEL | 管理员核实允许范围后显式确认；scopeKey 为非敏感版本标识，授权范围改变必须更新 |
| GPCS_URL | 固定 GPCS 根地址，客户端追加 `/api/`；浏览器头与模型不能修改数据集 |
| GPCS_AUTHORIZATION | 可选服务端固定上游授权头；不会采用浏览器的 Authorization |
| MODEL_PROVIDER | `deepseek`、`openrouter` 或 `local`，见[下方示例](#模型提供方)。留空时直接使用显式配置的端点、模型名和协议 |
| MODEL_URL、MODEL_NAME | 获准使用的模型端点和实际模型 ID。选择 `deepseek` 或 `openrouter` 时可留空使用默认值 |
| MODEL_DEEPSEEK_API_KEY | `deepseek` 使用的官方密钥 |
| MODEL_API_KEY | `openrouter` 使用的密钥。自部署或自定义端点需要鉴权时也填这一项 |
| MODEL_PROTOCOL | 默认 `openai`，向 MODEL_URL 追加 `/chat/completions`。Ollama 原生协议设为 `ollama`，使用根地址并追加 `/api/chat` |
| LOCAL_MODEL_PLAN_TOKENS、LOCAL_MODEL_SUMMARY_TOKENS | 可选正整数，仅明确选择 local 时使用；分别限制规划和摘要输出，默认省略 |
| COOKIE_SECURE | HTTPS 环境设为 true；浏览器隔离 Cookie 每次 capabilities 常规响应续期一年 |
| HISTORY_PATH | 本机 SQLite 文件，默认 `var/history.sqlite3`，相对路径以工作目录为准；仅服务端管理员配置 |
| HISTORY_OWNER_CONVERSATIONS、HISTORY_SERVICE_CONVERSATIONS | 每浏览器及全服务归档会话数量上限，默认 100 / 1000，不自动删旧记录 |
| HISTORY_BODY_BYTES | 全部归档正文逻辑字节上限，默认 134217728（128 MiB）；按保存的 Query/Answer JSON UTF-8 大小累计 |
| HISTORY_HTTP_LIMIT、HISTORY_TIMEOUT_SECONDS | 单次历史列表/详情独立预算，默认 512 次 GPCS 读取 / 120 秒；共享全服务并发限制 |
| CHAT_REPLY_CHARS | 受控轻量回复文本上限，默认500字符，可设100至4000；普通问候直接使用服务端短句 |
| SUMMARY_NOTE_ITEMS、SUMMARY_NOTE_CHARS | 已废弃；仅兼容读取旧 `.env`，不再限制确定性关联说明。新配置可删除这两项；其他未知配置仍拒绝 |
| NAME_SEARCH_PAGES、NAME_CANDIDATE_LIMIT | 每类名称搜索默认 2 页，最多展示 8 个经核对的候选。页数与候选限制共享普通查询的读取预算 |
| OVERVIEW_NOTE_CHARS | 元件备注摘录默认 240 字符，超长显示省略号 |
| PAGE_SIZE | 上游分页默认 20，允许 1–50；助手原生实验搜索每页使用 `min(20, PAGE_SIZE)`，不受 EXPERIMENT_LIMIT 限制 |
| EXPERIMENT_LIMIT、PAGES_PER_KIND | 元件关联每批默认最多核对 10 个实验详情，默认批次按每类 2 页控制；全部查询及无新结果的重复前缀可在 HTTP 预算内继续，未读完返回续查，不是实验总量上限 |
| ASSOCIATION_PAGE_SIZE、ASSOCIATION_PAGES_PER_TURN、SOURCE_BATCH_SIZE | 汇总每页默认50项、每轮最多3页；来源访问核对每批最多50个。允许调小，仍共享20次HTTP和原截止预算；超出汇总轮次返回续查 |
| CONTINUATION_STATE_BYTES | 每会话待续查状态默认最多 1048576 字节，防止累计身份集合无界增长；超限保留已核实部分并要求缩小范围 |
| HOST_CONTEXT_LIMIT、DISCOVERY_HTTP_LIMIT | 旧版宿主发现默认最多核对 8 个背景、使用 10 次发现请求；仍受每轮总读取预算约束 |
| VISIBLE_TEXT_CHARS | 可见字段每段默认 10000 字符，允许 100–30000；返回当前段值及位置，按钮沿原目标续查，也支持明确段号 |
| METHOD_TEXT_CHARS | 方法检索中单条命中步骤的正文展示上限，默认 10000 字符，允许 100–30000；超长提示按方法编号分段查询步骤原文 |

其余具名限额见 `src/assistant/Settings.py`：输入上限 2000 字、内存缓存最近 6 轮结果、每浏览器 5 个活动会话、服务总计 100 个活动会话、30 分钟闲置、每会话 100 轮；每轮 20 次 GPCS 请求；`legacy` 模式每轮最多 2 次模型调用，`v2` 模式规划最多 3 步、整轮默认最多 4 次模型调用（第 4 次仅可用于 `measurements` 可选摘要）。服务 GPCS 并发上限 3。单请求 15 秒、模型 60 秒、全轮 120 秒，绝对截止控制覆盖响应读取与模型处理；下游预留最多 0.25 秒用于整理已获取证据，短预算下预留不超过其一半；上游响应上限 5 MiB，模型证据上限 24000 字符，`v2` 动态会话上下文默认上限 4096 字符（可通过 `GPCS_ASSISTANT_DYNAMIC_CONTEXT_CHARS` 调整，范围 512–32768）。

RAM 容量满时返回明确错误；闲置活动会话回收；分页未读完标记 partial；模型超时、无效结构或引用越界保留来源并降级。模型采用 temperature=0 并接收服务端已核实的直接/经背景关联说明；这些措施不保证自由文本科学结论正确，真实摘要仍需人工核对。无稳定记录 ID 的行不产生数值事实。0、null、原单位、全局及行条件保持上游含义。旧关系接口与详情没有跨请求事务快照，重读后仍不一致则报告部分覆盖；原生搜索游标绑定 generation，数据变化返回 409，须从第一页重查。

## 查询版本升级与回退

查询接续版本与配套 Web 一起升级。升级前保留一致的 SQLite 历史副本，试运行使用独立副本。表后来源偏好保存为回答顶层的可选归档扩展，HTTP 返回在 `display.sourcePlacement`。上一版会忽略此偏好，仍可按原布局回读同一轮的列和来源。旧历史缺省沿用原布局。回退时切回配套 Web 与 Assistant，保留试运行期间产生的历史副本。

关联汇总需要配套 `GET /part/{ID}/experiments`、`GET /experiment/summaries` 及带 associationSummaryStatus=ready 标记的关系索引。旧索引需在停写/备份后显式重建，GET不会补标记。索引503不代表旧服务；只有明确未注册路由才使用旧记录遍历。升级保留原始历史JSON，旧程序可能无法读取新证据描述，回退保留升级后历史独立副本。

完整宿主/条件查询需要配套的 Core schema 2 关系索引和 API `GET /experiment/search`；方法标题与步骤正文搜索需要同版 API `GET /method/search`。Web 与 Assistant 同步使用支持实验续查、方法翻页、字段分段及校准预览的响应契约，发布时记录四个仓库的实际版本。接口与升级细节见 [Core 实验搜索](../../GPCS/docs/experiment-search.md)、[API 方法搜索](../../GPCS-API/docs/method-search.md)，源数据及协调文件的备份要求见 [Core 部署说明](../../GPCS/docs/deployment.md)。

1. 关闭助手入口并停止数据写入，备份源数据、匹配的关系索引、助手历史及部署配置，记录原代码版本。运行中的 SQLite 使用 backup 接口或停助手后复制。
2. 关系索引格式升级时，使用新版 Core 对每个获准数据集执行 `python -m cli.rebuild_relationships --static-path /path/to/dataset`，确认成功后配套启用新版 Core/API。仅升级助手语言或展示而不改变 Core/API 契约时，无需执行此步。GET 不自动重建旧索引；所有写入进程必须遵守同一协调协议，外部改动源文件后须停写重建。
3. 构建对应 Web 并重启 Assistant，核对同源范围、实验第一页及续页、方法正文命中及翻页、长字段下一段、来源导航和历史回读后再开放入口。当前只支持服务端确认的固定共享范围；实际可信身份入口仍待配置，`authenticated` 保持关闭。
4. 回退时关闭入口并停止相关进程，恢复配套旧代码和匹配索引，或用旧 Core 重建旧索引；schema 1 与 schema 2 写进程不能混用同一数据集。保留升级后的历史副本，旧版本不能读取新增回答类型时使用升级前历史备份，不直接覆盖唯一副本。

双语回答版本可读取旧历史，不改写已归档的 JSON；旧版程序不能读取带 locale 等新增请求字段的历史，可能返回 history_unavailable。升级前使用 SQLite backup 保存一致副本。回退时使用升级前副本，将升级后历史单独保留；返回新版时再恢复新版历史，避免丢弃新会话。恢复前停止访问目标历史库的服务，不能在运行中覆盖数据库或只复制可能遗漏 WAL 事务的主文件。

原生实验搜索按授权数据集筛选后计算总数，每个实验最多提供一条已核对的代表记录；仅整体条件匹配且无测量时，可以没有记录证据。不能把代表记录当作实验的全部测量。旧 API 缺少原生接口或索引暂不可用时，支持的简单查询可退回有界检索并明确 partial；组合条件不以有限扫描冒充全库结果。方法正文搜索直接扫描同一 generation 下的小型方法目录，无额外持久全文索引；助手每页使用 NAME_CANDIDATE_LIMIT（默认 8），并读取详情核对展示的步骤。指定第 N 页时重走前页游标，共享每轮 20 次请求及 120 秒预算，高页码可能超限；旧 API 仅支持有限的首轮正文扫描并提示覆盖不全。

可见字段只投影网页允许读取的内容。长序列和记录集合返回当前片段及偏移；按钮续查固定原目标并重新读取来源，字段内容变化返回 search_changed，避免拼接不同时刻内容。分段减少单次返回及历史正文容量，上游详情仍须在 5 MiB 响应限额内完整读取。校准通过现有 Web 预览入口查看；原件仅返回获准元数据，下载复用 Web 的 PartOriginalFiles 组件及原有授权接口。助手不解析原附件内容、不读取任意 URL，也不返回服务器私有文件路径。


## 模型提供方

在 `GPCS-Assistant/.env` 中选择一套配置，把示例值替换为实际值。模板已列出对应变量，直接填写等号后的值。

### DeepSeek 官方（主线路）

```dotenv
GPCS_ASSISTANT_MODEL_PROVIDER=deepseek
GPCS_ASSISTANT_MODEL_DEEPSEEK_API_KEY=your_deepseek_api_key
```

地址和模型名留空时，使用 `https://api.deepseek.com` 和 `deepseek-flash`。显式填写官方地址时也接受 `/v1` 后缀。

### OpenRouter

```dotenv
GPCS_ASSISTANT_MODEL_PROVIDER=openrouter
GPCS_ASSISTANT_MODEL_API_KEY=your_openrouter_api_key
```

地址和模型名留空时，使用 `https://openrouter.ai/api/v1` 和 `deepseek/deepseek-v4.1-flash-1017`。

### 自部署模型（组内 Qwen 等）

```dotenv
GPCS_ASSISTANT_MODEL_PROVIDER=local
GPCS_ASSISTANT_MODEL_URL=http://127.0.0.1:11434/v1
GPCS_ASSISTANT_MODEL_NAME=your_model_id
GPCS_ASSISTANT_MODEL_PROTOCOL=openai
GPCS_ASSISTANT_MODEL_API_KEY=
```

将地址和模型名换成实际部署值。端点要求鉴权时填写 `GPCS_ASSISTANT_MODEL_API_KEY`。使用 Ollama 原生协议时，把 `GPCS_ASSISTANT_MODEL_PROTOCOL` 设为 `ollama`，地址填写根地址。

DeepSeek 官方和 OpenRouter 均使用模板里的 `GPCS_ASSISTANT_MODEL_PROTOCOL=openai`，模型名可显式覆盖。切换线路时清空旧的 `GPCS_ASSISTANT_MODEL_URL` 和 `GPCS_ASSISTANT_MODEL_NAME` 以使用新默认值，或填入新线路的对应值，然后重启。若同名变量由服务管理器注入，修改对应的进程环境配置。地址或协议与所选提供方冲突，或缺少指定密钥时，启动报错会省略配置值。使用自定义代理时可将 `GPCS_ASSISTANT_MODEL_PROVIDER` 留空，并显式填写地址、协议和模型名。

两种外部线路默认非思考模式、JSON 对象响应，省略输出 token 上限字段。local 有显式输出配置时，OpenAI 兼容协议发送 `max_tokens`，Ollama 原生协议发送 `options.num_predict`；未设置时省略。规划与摘要共享每轮调用次数及绝对截止时间。上下文容量按实际部署核对，输入与预留输出合计须在容量内。

自由数据问句依赖模型规划：`legacy` 模式校验失败可修正一次，共享每轮最多 2 次模型调用；`v2` 模式支持最多 3 步同轮自纠，整轮默认最多 4 次模型调用（第 4 次仅可用于 `measurements` 可选摘要），并给后续 GPCS 读取预留时间。无法得到可信计划时返回澄清或不可用，不执行丢条件的替代查询。可选摘要失败时保留已核实数据。日志记录请求编号、提供方、响应模型、状态、错误类型、耗时及可用的输入输出用量；缺失用量保持未知，不记录密钥和正文。真实模型验收需分别核对规划和摘要，模拟测试不代表外部线路连通。外部联调用合成样例，真实数据是否可发往外部由部署授权决定。

## 本机历史文件

只使用 Python 标准库 sqlite3，无需 ORM 或另建数据库服务。首次归档或历史读取时创建目录与 schema；服务运行账户需要对 HISTORY_PATH 所在目录有读写权限，SQLite 可能在旁边创建 journal。默认 var/、sqlite3 及其 journal/wal/shm 文件已忽略；自定义路径也应放在获准的私有目录，不能放进静态文件服务或 Git。归档含用户问题和完整实验回答，按相应数据范围限制目录及备份访问。

同一数据库配合一个 worker 使用。数据库备份采用 SQLite backup，或停止助手后拷贝文件；避免运行中只复制主文件而遗漏事务状态。备份、恢复和迁移需同时保留历史文件及原浏览器 Cookie，Cookie 丢失后不能凭 conversationId 获取他人会话。更新范围标识后旧范围不再经新范围接口返回。

默认持久容量为每浏览器 100 个归档会话、全局 1000 个和正文 128 MiB，不自动删除。逻辑正文统计不包含 SQLite 页、索引和空闲空间，文件可能大于该限额；删除后逻辑配额恢复，文件大小不保证立即缩小。实时查询先完成证据与 Answer 校验，再原子归档。容量满、路径不可写或磁盘异常时仍返回实时 Answer，加 history_not_saved 明确本轮无法从持久历史恢复；历史读取/删除故障返回 history_unavailable。其他进程占用 SQLite 文件锁时立即按相同失败契约返回，不等待锁释放，以保持其他 HTTP 请求可调度。先清理不再需要的归档或修复私有存储，再重新提问，已失败保存的旧轮次不会在后台自动补写。

历史页默认为 20 个会话或 20 轮，默认 512 次/120 秒读取预算保护当前实体权限，超限整页失败。增加历史读取预算不改变普通查询的 20 次上限。历史不调用模型、不改写当时回答。只读归档不恢复活动会话或长期上下文，删除拒绝忙会话但不依赖上游在线。

历史列表及详情会重新读取来源以核对当前访问范围；大量实验或较大的方法详情会增加请求、响应体和等待成本，精简界面摘要不消除这些读取。512 次/120 秒是保护预算，不保证任意大历史页都能读取成功；权限核对或预算失败时不会回传未经核对的整页旧正文。

## 同源代理与回退




生产环境在现有 HTTPS 虚拟主机内代理助手完整路径，助手仅监听受信任内网或回环地址。下例地址是本机部署占位值，按实际进程端口调整；`proxy_pass` 不附加 URI，保留 `/assistant` 前缀。精确路径与带斜杠子路径分别匹配，避免代理 `/assistant-other`。

```nginx
location = /assistant {
    proxy_pass http://127.0.0.1:8012;
    proxy_connect_timeout 5s;
    proxy_read_timeout 130s;
    proxy_send_timeout 130s;
}
location ^~ /assistant/ {
    proxy_pass http://127.0.0.1:8012;
    proxy_connect_timeout 5s;
    proxy_read_timeout 130s;
    proxy_send_timeout 130s;
}
```

默认服务全轮预算 120 秒，代理读写等待略长于该预算。设置 `GPCS_ASSISTANT_COOKIE_SECURE=true`，使用单个 worker；模型密钥及上游固定授权只注入助手进程，网页和代理配置不保存这些密钥。先核对同源 Cookie、范围状态、失败响应和来源导航，再开放入口。本地联调代理与截图验证不代表正式部署。

回退时先关闭网页助手入口或撤销 `/assistant` 代理，再停止助手进程；主 GPCS 页面及 API 保持原来的路由。重启会清空短时会话，已保存的 SQLite 历史保留并显示为只读；网页应允许复制旧问题开始新会话。

## 本地联调预览

前端、API 与助手分别启动，Core 由 API 导入。先按对应仓库的说明启动 API 和助手。下面用 PowerShell 中的示例端口在 GPCS-Web 配置代理目标。

```powershell
$env:GPCS_PROXY_TARGET='http://127.0.0.1:8020'
$env:ASSISTANT_PROXY_TARGET='http://127.0.0.1:8012'
npm.cmd run dev -- --host 127.0.0.1 --port 5181 --strictPort
```

这里的端口是示例，应与实际后端监听端口一致。通过前端同源路径检查 `/assistant/capabilities` 和 `/api/experiment/detail/{ID}`，确认可用范围后再查询。仅执行 npm dev 不会启动 API 或助手；npm preview 也不会自动提供完整联调代理。构建预览须先 npm.cmd run build，并由同源代理同时提供 dist、/api 和 /assistant。

联调代理需转发 `DELETE /assistant/conversations/{id}`，保留请求的 Cookie 和 scopeKey，并转发响应状态码及响应头。在网页中创建并删除一个隔离测试会话，确认删除在页面刷新和助手重启后仍生效。

查询编排在服务启动时读取 `GPCS_ASSISTANT_QUERY_ORCHESTRATOR_MODE`，可选 `legacy`（默认）或 `v2`。`v2` 规划循环最多使用 `GPCS_ASSISTANT_MAX_AGENT_STEPS` 步（1–3，默认 3），动态会话上下文受 `GPCS_ASSISTANT_DYNAMIC_CONTEXT_CHARS` 约束（512–32768，默认 4096）。`GPCS_ASSISTANT_MAX_MODEL_CALLS` 可设为 1–4；`v2` 留空时默认 4（规划仍不超过 `GPCS_ASSISTANT_MAX_AGENT_STEPS`，第 4 次仅用于 `measurements` 已核实结果的可选摘要），`legacy` 沿用 `GPCS_ASSISTANT_MODEL_CALLS`（默认 2）。整轮共享调用数与原截止时间。对照使用独立进程和历史库。回退时先结束在途请求，切换为 legacy 并重启；新建活动会话，按当前权限读取原历史。
