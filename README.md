# GPCS Assistant

GPCS 科研助手的独立只读后端，网页入口由 GPCS-Web 承载。提供简单问候与能力说明、访问范围、短时会话与持久历史、元件关联实验及测量查询、来源证据和 Markdown 模型摘要。默认不开放数据；显式确认共享范围后才能检索。

## 安装与运行

要求 Python 3.11 或以上，锁文件在 Windows x64 / Python 3.11 验证。仓库根目录执行：

```powershell
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements.lock
.venv/Scripts/python.exe -m pip install --no-deps --no-build-isolation -e .
.venv/Scripts/python.exe -m uvicorn assistant.App:create_app --factory --host 127.0.0.1 --port 8012 --workers 1 --no-access-log
.venv/Scripts/python.exe -m pytest -q
```

单进程维护活动会话，完整成功回答另存本机 SQLite，默认 `var/history.sqlite3`。重启后历史可读，旧会话不能继续追问；复制旧问题开始新会话。反向代理将 `/assistant` 转给此服务。HTTPS 部署设置 `COOKIE_SECURE=true`。先 GET `/assistant/capabilities` 获取浏览器隔离 Cookie，再 POST `/assistant/query`。GET `/assistant/conversations` 列出本浏览器历史，GET/DELETE `/assistant/conversations/{conversationId}` 读取或删除会话，都携带 scopeKey。公开请求及响应类型可在 `/docs` 核对。

## 文档

- [架构与职责](docs/architecture.md)
- [接口、证据与会话协议](docs/api.md)
- [配置、同源部署与回退](docs/deployment.md)

## 行为与验证

`capabilities` 不调用模型；已确认范围时对固定上游执行有界目录读取探测，不可达时返回 unavailable，401/403 按权限错误处理。未确认共享范围时返回 `available=false`。POST 的 scopeKey 仅用于检测过期；候选必须来自当前会话。requestId 支持在途和已完成请求复用；相同编号但不同内容冲突。新问题的证据每轮重新读取；缓存和在途重试返回前，在本次预算内逐个复核来源实体仍可读取，401/403 清除共享范围的短时会话。摘要只接受本轮 sourceId，可使用自然中文 Markdown。历史读取不调用模型，逐实体复核当前权限后才返回当时的回答，不用新测量覆盖旧值。

测试通过公开 HTTP 入口，使用独立合成 GPCS HTTP 响应、模拟模型和临时真实 SQLite。覆盖身份隔离、候选、并发与重试、过期和容量、重名、缺失 ID、零/null、两类关系去重、分页覆盖、401/403 丢弃证据、模型失败与虚构引用，以及重启持久化、只读过期历史、分页、归档容量、离线删除和取消等待后归档。模拟通过不替代目标环境真实数据、实际模型结论及响应耗时核对。Starlette 测试客户端当前有 httpx 弃用提示，升级依赖时需验证迁移。

归档默认每浏览器 100 个会话、服务共 1000 个、正文 128 MiB，不自动删历史。满额或存储失败仍返回实时回答，并以 `history_not_saved` 明确说明该轮无法从持久历史恢复。历史目录与凭据保持本地，部署时限制目录访问并独立备份。

请求日志只包含请求编号、状态与耗时，不记录实验内容或凭据。返回 `Cache-Control: no-store`。职责说明见 [架构说明](docs/architecture.md)。

列关联实验时，服务端的可选 `partExperiments` 字段只包含已核实且去重的关系身份。网页生成四列表格和实验/测量区域链接，模型只组织简短说明；必要的不完整、数据变化及历史未保存提示仍可见。专门查询测量值使用数据摘要分支；模型失败时保留已验证数据。旧历史缺少新字段仍可读取，SQLite无schema迁移。网页复制图标复制与当前展示一致的Markdown。
