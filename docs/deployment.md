# 配置与部署

安装及本机启动见 [README](../README.md)，请求协议见 [API 文档](api.md)。

## 配置


配置统一使用 `GPCS_ASSISTANT_` 前缀，从工作目录 `.env` 读取，进程环境优先。真实凭据仅保存在本地环境，`.env` 保持忽略。地址和模式本身不代表授权。配置在启动时读取，真实范围或授权配置变更后须重启助手；客户端携带错误 scopeKey 仅返回 scope_changed，不撤销其他有效会话。

| 后缀 | 用途 |
|---|---|
| ACCESS_MODE | `shared` 支持服务端固定共享数据；`authenticated` 尚无可信身份适配，保持不可用 |
| SCOPE_CONFIRMED、SCOPE_KEY、SCOPE_LABEL | 管理员核实允许范围后显式确认；scopeKey 为非敏感版本标识，授权范围改变必须更新 |
| GPCS_URL | 固定 GPCS 根地址，客户端追加 `/api/`；浏览器头与模型不能修改数据集 |
| GPCS_AUTHORIZATION | 可选服务端固定上游授权头；不会采用浏览器的 Authorization |
| MODEL_URL、MODEL_NAME、MODEL_API_KEY | 已获准使用的模型端点、实际模型 ID 和可选私有密钥 |
| MODEL_PROTOCOL | 默认 `openai`，MODEL_URL 包含 `/v1`，请求 `/chat/completions`；`ollama` 使用根地址和 `/api/chat` |
| MODEL_PROVIDER | 留空沿用原配置；`local` 使用显式地址和模型名；`deepseek`、`openrouter` 采用下表默认值 |
| MODEL_DEEPSEEK_API_KEY | DeepSeek 官方专用密钥；官方线路不会复用 MODEL_API_KEY，防止把其他提供方密钥发送到官方端点 |
| LOCAL_MODEL_PLAN_TOKENS、LOCAL_MODEL_SUMMARY_TOKENS | 可选正整数，仅明确选择 local 时使用；分别限制规划和摘要输出，默认省略 |
| COOKIE_SECURE | HTTPS 环境设为 true；浏览器隔离 Cookie 每次 capabilities 常规响应续期一年 |
| HISTORY_PATH | 本机 SQLite 文件，默认 `var/history.sqlite3`，相对路径以工作目录为准；仅服务端管理员配置 |
| HISTORY_OWNER_CONVERSATIONS、HISTORY_SERVICE_CONVERSATIONS | 每浏览器及全服务归档会话数量上限，默认 100 / 1000，不自动删旧记录 |
| HISTORY_BODY_BYTES | 全部归档正文逻辑字节上限，默认 134217728（128 MiB）；按保存的 Query/Answer JSON UTF-8 大小累计 |
| HISTORY_HTTP_LIMIT、HISTORY_TIMEOUT_SECONDS | 单次历史列表/详情独立预算，默认 512 次 GPCS 读取 / 120 秒；共享全服务并发限制 |
| CHAT_REPLY_CHARS | 受控轻量回复文本上限，默认500字符，可设100至4000；普通问候直接使用服务端短句 |
| SUMMARY_NOTE_ITEMS、SUMMARY_NOTE_CHARS | 关联表说明默认最多4条、每条160字符；超限放弃模型说明，已验证表格仍显示 |
| NAME_SEARCH_PAGES、NAME_CANDIDATE_LIMIT | 每类名称搜索默认 2 页，最多展示 8 个经核对的候选。页数与候选限制共享普通查询的读取预算 |
| OVERVIEW_NOTE_CHARS | 元件备注摘录默认 240 字符，超长显示省略号 |

其余具名限额见 `src/assistant/Settings.py`：输入上限 2000 字、6 轮结果、每浏览器 5 会话、服务总计 100 会话、30 分钟闲置、每会话 100 轮；每轮 20 次 GPCS 请求、两类关系各 2 页、每页 20 条、最多 10 个实验、最多 2 次模型调用。服务 GPCS 并发上限 3。单请求 15 秒、模型 60 秒、全轮 120 秒，绝对截止控制覆盖响应读取与模型处理；下游预留最多 0.25 秒用于整理已获取证据，短预算下预留不超过其一半；上游响应上限 5 MiB，模型证据上限 24000 字符。

RAM 容量满时返回明确错误；闲置活动会话回收；分页未读完标记 partial；模型超时、无效结构或引用越界保留来源并降级。模型采用 temperature=0 并接收服务端已核实的直接/经背景关联说明；这些措施不保证自由文本科学结论正确，真实摘要仍需人工核对。无稳定记录 ID 的行不产生数值事实。0、null、原单位、全局及行条件保持上游含义。关系接口与详情没有跨请求事务快照，重读后仍不一致则报告部分覆盖。


## 模型提供方

| MODEL_PROVIDER | 默认 MODEL_URL | 默认 MODEL_NAME | 密钥配置后缀 |
|---|---|---|---|
| local | 显式填写部署地址 | 显式填写实际模型名 | MODEL_API_KEY（部署需要时） |
| deepseek | `https://api.deepseek.com` | `deepseek-flash` | MODEL_DEEPSEEK_API_KEY |
| openrouter | `https://openrouter.ai/api/v1` | `deepseek/deepseek-v4.1-flash-1017` | MODEL_API_KEY |

外部提供方的模型名可显式覆盖。官方地址同时接受 `/v1` 后缀；OpenRouter 使用表中地址。地址、协议与具名提供方冲突或缺少该提供方密钥时启动报错，错误信息省略配置值。需要自定义代理时，provider 留空并使用原有地址、协议与模型名配置。切换提供方时清空旧 MODEL_URL 和 MODEL_NAME，或填写新提供方对应值，重启后生效。

两种外部线路默认非思考模式、JSON 对象响应，省略输出 token 上限字段。local 有显式输出配置时，OpenAI 兼容协议发送 `max_tokens`，Ollama 原生协议发送 `options.num_predict`；未设置时省略。规划与摘要共享每轮调用次数及绝对截止时间。上下文容量按实际部署核对，输入与预留输出合计须在容量内。

响应截断、空内容、非法结构、错误来源和上游错误会回退到已核实的数据或澄清，不自动重试。日志记录请求编号、提供方、响应模型、状态、错误类型、耗时及可用的输入输出用量；用量缺失记为未知，不记录密钥和正文。真实模型验收需分别核对规划和摘要；配置及模拟测试通过不代表外部线路已连通。外部联调用合成样例，真实数据是否可以发往外部由部署授权决定。

## 本机历史文件

只使用 Python 标准库 sqlite3，无需 ORM 或另建数据库服务。首次归档或历史读取时创建目录与 schema；服务运行账户需要对 HISTORY_PATH 所在目录有读写权限，SQLite 可能在旁边创建 journal。默认 var/、sqlite3 及其 journal/wal/shm 文件已忽略；自定义路径也应放在获准的私有目录，不能放进静态文件服务或 Git。归档含用户问题和完整实验回答，按相应数据范围限制目录及备份访问。

同一数据库配合一个 worker 使用。数据库备份采用 SQLite backup，或停止助手后拷贝文件；避免运行中只复制主文件而遗漏事务状态。备份、恢复和迁移需同时保留历史文件及原浏览器 Cookie，Cookie 丢失后不能凭 conversationId 获取他人会话。更新范围标识后旧范围不再经新范围接口返回。

默认持久容量为每浏览器 100 个归档会话、全局 1000 个和正文 128 MiB，不自动删除。逻辑正文统计不包含 SQLite 页、索引和空闲空间，文件可能大于该限额；删除后逻辑配额恢复，文件大小不保证立即缩小。实时查询先完成证据与 Answer 校验，再原子归档。容量满、路径不可写或磁盘异常时仍返回实时 Answer，加 history_not_saved 明确本轮无法从持久历史恢复；历史读取/删除故障返回 history_unavailable。其他进程占用 SQLite 文件锁时立即按相同失败契约返回，不等待锁释放，以保持其他 HTTP 请求可调度。先清理不再需要的归档或修复私有存储，再重新提问，已失败保存的旧轮次不会在后台自动补写。

历史页默认为 20 个会话或 20 轮，默认 512 次/120 秒读取预算保护当前实体权限，超限整页失败。增加历史读取预算不改变普通查询的 20 次上限。历史不调用模型、不改写当时回答。只读归档不恢复活动会话或长期上下文，删除拒绝忙会话但不依赖上游在线。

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

前端、API 与助手是独立进程；Core 由 API 导入，不需要单独启动服务。先按相应仓库说明启动当前 API，再启动助手。在 GPCS-Web 的 PowerShell 中把两个代理目标明确指向本机：

```powershell
$env:GPCS_PROXY_TARGET='http://127.0.0.1:8020'
$env:ASSISTANT_PROXY_TARGET='http://127.0.0.1:8012'
npm.cmd run dev -- --host 127.0.0.1 --port 5181 --strictPort
```

这里的端口是示例，应与实际后端监听端口一致。通过前端同源路径检查 `/assistant/capabilities` 和 `/api/experiment/detail/{ID}`，确认可用范围后再查询。仅执行 npm dev 不会启动 API 或助手；npm preview 也不会自动提供完整联调代理。构建预览须先 npm.cmd run build，并由同源代理同时提供 dist、/api 和 /assistant。

已准备隔离样例的本机环境另有 `.tmp/readonly-demo/execution/local-preview.md` 与 `Preview.ps1`，支持 `-Mode Build`、`-Mode Dev`、`-Action Check`、`-Action Stop`。这些本地文件不随 Git 分发，依赖该机器已配置的解释器、数据和模型端点；全新克隆应先准备环境。本机具体地址和凭据只放本地说明及配置。

联调代理必须转发 `DELETE /assistant/conversations/{id}`，连同Cookie、scopeKey、状态和响应头一起保留；只测试直连助手或拦截浏览器fetch不能证明这条链路正常。当前本地构建代理为这条路径显式注册DELETE，不因此扩展GPCS API或静态资源的方法。Web与Assistant配套升级后重新构建并重启预览代理；无需迁移已有历史库。用隔离测试会话验证创建、删除、刷新及重启后不再出现，保持用户原有历史。
