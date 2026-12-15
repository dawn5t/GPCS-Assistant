# 配置与部署

本文件说明 GPCS Assistant 问答服务的安装、配置、生产代理、升级回退与本地联调。接口契约见 [API 文档](api.md)，模块边界见 [架构说明](architecture.md)；如需启用可选的数据录入功能，另见 [数据录入配置](upload-deployment.md)。

## 快速启动（安装与运行）

要求 **Python 3.11 或以上**。以下所有命令均在 `GPCS-Assistant` 仓库根目录执行。

> 说明：`requirements.lock` 已在 Windows x64 + Python 3.11 环境验证；Linux / macOS 可优先使用同一锁文件，若因平台或 Python 次版本差异无法直接安装，可使用 `pip install -e .`（开发测试使用 `pip install -e ".[test]"`）按 [pyproject.toml](../pyproject.toml) 安装依赖。

### Linux / macOS（bash）

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.lock
.venv/bin/pip install --no-deps --no-build-isolation -e .

cp .env.example .env
# 编辑 .env 填写 GPCS 地址、数据范围与模型密钥后启动（单 worker）
.venv/bin/uvicorn assistant.App:create_app --factory --host 127.0.0.1 --port 8012 --workers 1 --no-access-log
```

### Windows（PowerShell）

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.lock
.venv\Scripts\python.exe -m pip install --no-deps --no-build-isolation -e .

Copy-Item .env.example .env
# 编辑 .env 填写 GPCS 地址、数据范围与模型密钥后启动（单 worker）
.venv\Scripts\python.exe -m uvicorn assistant.App:create_app --factory --host 127.0.0.1 --port 8012 --workers 1 --no-access-log
```

启动后可访问：
- `GET http://127.0.0.1:8012/assistant/capabilities`：确认服务状态与当前授权范围；
- `http://127.0.0.1:8012/docs`：查看 OpenAPI 接口文档。

---

## 基础配置

所有配置项统一使用 `GPCS_ASSISTANT_` 前缀。服务启动时读取工作目录下的 `.env`，同名进程环境变量优先于 `.env`。修改配置后需重启服务生效。真实密钥与上游凭据仅保存在服务端私有配置中，`.env` 已由 `.gitignore` 忽略。

| 变量后缀 | 必填 | 说明 |
| --- | :---: | --- |
| `ACCESS_MODE` | 是 | 访问模式：`shared` 为服务端固定共享只读数据集；`authenticated` 待接入可信身份入口，当前保持不可用 |
| `SCOPE_CONFIRMED` | 是 | 管理员确认允许访问范围后设为 `true` |
| `SCOPE_KEY`、`SCOPE_LABEL` | 是 | 非敏感数据范围版本标识与界面展示名称；授权数据集或范围变化时必须更新 `SCOPE_KEY` |
| `GPCS_URL` | 是 | 固定 GPCS API 根地址（客户端自动追加 `/api/`），不可由浏览器请求头或模型改写 |
| `GPCS_AUTHORIZATION` | 否 | 服务端固定上游 `Authorization` 头（不透传浏览器自带鉴权头） |
| `COOKIE_SECURE` | 生产是 | HTTPS 生产环境设为 `true`；用于签发 `HttpOnly; SameSite=Lax` 的浏览器会话隔离 Cookie |

---

## 模型提供方

在 `.env` 中任选一套模型线路并将占位值替换为实际凭据。配置了 `MODEL_PROVIDER` 时，留空 `MODEL_URL` 和 `MODEL_NAME` 将自动使用对应线路的默认端点与模型名。

### 1. DeepSeek 官方（推荐主线路）

```dotenv
GPCS_ASSISTANT_MODEL_PROVIDER=deepseek
GPCS_ASSISTANT_MODEL_DEEPSEEK_API_KEY=your_deepseek_api_key
```

默认端点 `https://api.deepseek.com`（亦接受 `/v1` 后缀），默认模型 `deepseek-flash`。

### 2. OpenRouter

```dotenv
GPCS_ASSISTANT_MODEL_PROVIDER=openrouter
GPCS_ASSISTANT_MODEL_API_KEY=your_openrouter_api_key
```

默认端点 `https://openrouter.ai/api/v1`，默认模型 `deepseek/deepseek-v4.1-flash-1017`。

### 3. OpenCode Go 套餐

```dotenv
GPCS_ASSISTANT_MODEL_PROVIDER=opencode_go
GPCS_ASSISTANT_MODEL_OPENCODE_GO_API_KEY=your_opencode_go_api_key
```

默认端点 `https://opencode.ai/inference/go/openai/v1`（亦接受兼容旧端点 `https://opencode.ai/zen/go/v1`），默认模型 `deepseek-v4.1-flash`。

- 可通过 `GPCS_ASSISTANT_MODEL_NAME` 切换为 Go 套餐内的其他对话模型 ID（直接填模型 ID，不加 `opencode-go/` 前缀）；套餐中的 decision、embedding 模型以及仅限 OpenCode 客户端内调用的免费聊天模型不适用于当前 `/chat/completions` 问答链路。
- 该线路使用独立密钥 `MODEL_OPENCODE_GO_API_KEY`（与 DeepSeek / OpenRouter 密钥隔离），自动附加稳定的 `x-opencode-session` 请求头，并默认下发 `reasoning_effort=none` 以关闭思考输出。

### 4. 自部署模型（OpenAI 兼容或 Ollama）

```dotenv
GPCS_ASSISTANT_MODEL_PROVIDER=local
GPCS_ASSISTANT_MODEL_URL=http://127.0.0.1:11434/v1
GPCS_ASSISTANT_MODEL_NAME=your_model_id
GPCS_ASSISTANT_MODEL_PROTOCOL=openai
GPCS_ASSISTANT_MODEL_API_KEY=
```

- 使用 OpenAI 兼容端点时保持 `MODEL_PROTOCOL=openai`（向 `MODEL_URL` 追加 `/chat/completions`）；使用 Ollama 原生协议时设为 `ollama` 并填写根地址（追加 `/api/chat`）。
- 仅 `local` 线路支持通过 `LOCAL_MODEL_PLAN_TOKENS`、`LOCAL_MODEL_SUMMARY_TOKENS` 显式限制输出 token；外部线路默认省略该字段。
- 切换模型提供方时，若此前手填过 `MODEL_URL` 或 `MODEL_NAME`，请清空或同步替换后再重启；使用自定义兼容代理时可将 `MODEL_PROVIDER` 留空并显式填写 `MODEL_URL`、`MODEL_NAME` 和 `MODEL_PROTOCOL`。

---

## 常用运行参数与编排模式

多数场景沿用默认值即可。完整具名限额与边界校验见 [Settings.py](../src/assistant/Settings.py)。

| 变量后缀 | 默认值 | 用途与边界 |
| --- | --- | --- |
| `QUERY_ORCHESTRATOR_MODE` | `v2` | 查询编排模式，可选 `v2`（默认）或 `legacy`（回退通道） |
| `MAX_AGENT_STEPS` | `3` | `v2` 单轮规划自纠最大步数（1–3） |
| `MAX_MODEL_CALLS` | 留空（`v2` 为 `4`） | 整轮模型调用硬上限（1–4）；`v2` 第 4 次仅用于 `measurements` 可选摘要；`legacy` 沿用 `MODEL_CALLS`（默认 `2`） |
| `DYNAMIC_CONTEXT_CHARS` | `4096` | `v2` 动态会话上下文字符预算（512–32768） |
| `TURN_TIMEOUT_SECONDS` | `120` | 单轮绝对截止时间（秒）；单次上游请求默认 `15s`、单次模型调用默认 `60s` |
| `HTTP_LIMIT`、`GPCS_CONCURRENCY` | `20` / `3` | 单轮最大 GPCS 上游读取次数 / 全服务上游并发上限 |
| `PAGE_SIZE` | `20` | 实验搜索单页条数（1–50，原生搜索每页上限 `min(20, PAGE_SIZE)`） |
| `ASSOCIATION_PAGE_SIZE`、`ASSOCIATION_PAGES_PER_TURN` | `50` / `3` | 元件关联汇总单页条数与单轮最大翻页数 |
| `NAME_SEARCH_PAGES`、`NAME_CANDIDATE_LIMIT` | `2` / `8` | 名称查找最多扫描页数与展示候选数上限（1–20） |
| `VISIBLE_TEXT_CHARS`、`METHOD_TEXT_CHARS` | `10000` / `10000` | 可见字段与方法步骤单段展示字符上限（100–30000） |
| `HISTORY_PATH` | `var/history.sqlite3` | 本机 SQLite 历史文件路径（相对工作目录） |
| `HISTORY_OWNER_CONVERSATIONS`、`HISTORY_SERVICE_CONVERSATIONS` | `100` / `1000` | 单浏览器 / 全服务归档会话上限（满额后拒绝新归档，不自动删旧记录） |
| `HISTORY_BODY_BYTES` | `134217728` | 全部归档正文与持久化会话快照总字节上限（128 MiB） |
| `HISTORY_STATE_BYTES` | `65536` | 单会话持久化 `v2` 状态快照 UTF-8 字节上限（>= 4096；超限时按优先级裁剪近期轮次后再回退重建） |
| `HISTORY_HTTP_LIMIT`、`HISTORY_TIMEOUT_SECONDS` | `512` / `120` | 单次历史列表/详情权限复核独立预算 |
| `CHAT_REPLY_CHARS` | `500` | 受控轻量回复字符上限（100–4000） |

> 兼容提示：`SUMMARY_NOTE_ITEMS`、`SUMMARY_NOTE_CHARS` 已废弃，仅保留向后兼容读取，新 `.env` 可直接删除；其他未知配置项会在启动时被拒绝。

---

## 生产反向代理与存储运维

### Nginx 同源代理示例

生产环境在现有 HTTPS 虚拟主机内同源代理 `/assistant`，助手进程仅监听回环或受信任内网地址，且**仅启动单 worker**（`--workers 1`）。代理读写超时应略大于 `TURN_TIMEOUT_SECONDS`（默认 120s）：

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

安全检查清单：
- 仅在助手进程侧注入模型密钥与 `GPCS_AUTHORIZATION`，网页与代理不持有密钥；
- HTTPS 部署开启 `GPCS_ASSISTANT_COOKIE_SECURE=true`；
- 反向代理须放行 `DELETE /assistant/conversations/{id}` 并保留 Cookie 与 `scopeKey`。

### SQLite 历史存储与备份

- 历史库基于 Python 标准库 `sqlite3`，与单 worker 进程配合使用；服务运行账户需对 `HISTORY_PATH` 所在目录有读写权限（SQLite 会产生 journal/WAL 伴随文件），该目录必须置于私有存储且禁止挂入静态文件服务。
- 备份请使用 SQLite `backup` 接口，或先停止助手进程再拷贝主文件及伴随文件，避免运行中只拷贝主文件导致事务不一致。
- 默认 `v2` 模式下，已归档历史与轻量化会话状态快照共同保存在 SQLite 中，闲置淘汰或服务重启后仍可继续追问（上游分页游标不跨重启保留，触发 `401`/`403` 授权撤销的会话会标记为不可续聊）；显式回退至 `legacy` 模式时仅保留当前内存会话。所有历史读取均实时复核当前上游权限。

---

## 查询版本升级与回退

完整问答能力依赖配套版本的 GPCS Core（schema 2 关系索引）、GPCS API（`/experiment/search`、`/method/search`、`/part/{ID}/experiments`、`/experiment/summaries`）与 GPCS-Web。相关上游索引与接口文档见 [Core 部署说明](../../GPCS/docs/deployment.md)、[Core 实验搜索](../../GPCS/docs/experiment-search.md) 与 [API 方法搜索](../../GPCS-API/docs/method-search.md)。

### 升级步骤

1. **停写并备份**：暂停入口访问与上游数据写入，备份 GPCS 数据集、关系索引、助手 `.env` 与 SQLite 历史库（使用 SQLite `backup` 或停服复制），记录各仓库当前提交版本。
2. **核对上游索引**：若本次涉及关系索引格式升级，在每个获准数据集上运行：
   ```bash
   python -m cli.rebuild_relationships --static-path /path/to/dataset
   ```
   仅升级助手或前端展示而不改变 Core/API 契约时，无需重建索引。
3. **部署并重启**：同步更新配套的 GPCS API、GPCS-Web 与 GPCS Assistant，重启单 worker 服务。
4. **上线前冒烟**：通过前端同源入口检查 `/assistant/capabilities`、单轮检索与续页、来源链接跳转及历史回读，确认正常后开放访问。

### 回退策略

- **仅回退查询编排引擎（不停服降级外无需回滚代码）**：待在途请求结束后，将环境变量调整为 `GPCS_ASSISTANT_QUERY_ORCHESTRATOR_MODE=legacy` 并重启助手；新建活动会话，历史归档仍按当前权限正常只读查看。
- **整版回退**：关闭网页助手入口或撤掉 `/assistant` 代理后停止助手，恢复配套旧版代码与对应索引；切回旧版程序时使用升级前保留的历史库备份，并将升级后产生的新历史单独留存，避免新旧 schema 混写同一副本。

---

## 可选能力：数据录入

默认部署仅提供**纯只读问答**。数据录入（实验、方法、元件、遗传背景的草稿预检、写库登记、回读核验及整批录入）涉及写权限、独立操作者代理鉴权和独立写状态存储，因此作为可选模块按需启用。具体配置、目标库映射模板与代理要求见 [数据录入配置](upload-deployment.md)。

---

## 本地联调与测试

### 前后端本地联调

分别启动 GPCS API、GPCS Assistant 与 GPCS-Web（将下面端口替换为本机实际监听端口）：

**Linux / macOS（bash）**

```bash
export GPCS_PROXY_TARGET='http://127.0.0.1:8020'
export ASSISTANT_PROXY_TARGET='http://127.0.0.1:8012'
npm run dev -- --host 127.0.0.1 --port 5181 --strictPort
```

**Windows（PowerShell）**

```powershell
$env:GPCS_PROXY_TARGET='http://127.0.0.1:8020'
$env:ASSISTANT_PROXY_TARGET='http://127.0.0.1:8012'
npm.cmd run dev -- --host 127.0.0.1 --port 5181 --strictPort
```

> 仅运行 `npm run dev` 不会自动拉起 API 或 Assistant；如需验证生产构建产物，请先执行 `npm run build`，再由同源代理同时托管 `dist`、`/api` 与 `/assistant`。

### 运行自动化测试

在 `GPCS-Assistant` 仓库根目录执行（使用模拟上游与临时 SQLite，不访问真实数据或外部模型）：

**Linux / macOS（bash）**

```bash
.venv/bin/pytest -q
```

**Windows（PowerShell）**

```powershell
.venv\Scripts\python.exe -m pytest -q
```
