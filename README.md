# GPCS Assistant

GPCS 科研助手的独立只读后端，网页入口由 GPCS-Web 承载。支持自然语言查找元件、实验、测量和方法，组合筛选、指定结果列、来源链接及分页续查，并提供问候、短时会话和持久历史。默认不开放数据；显式确认共享范围后才能检索。

## 安装与运行

要求 Python 3.11 或以上，锁文件在 Windows x64 / Python 3.11 验证。首次部署时，在仓库根目录把 `.env.example` 复制为 `.env`，按[模型提供方](docs/deployment.md#模型提供方)填写配置。安装与启动命令也在该目录执行。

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

自由数据问句先由模型提出结构化计划，再由服务端核验对象、完整条件及工具能力；输出格式与检索条件分别处理。无法核验的要求先澄清。候选和续查按钮沿用已保存的计划，不重新解释原句。

关联列表按实验去重并区分直接与背景关联，未读完时可继续查询。网页按请求列展示已核实数据，保留缺失值、未读取和不支持列的说明，链接由核验过的身份生成。可选摘要失败仍保留已获取证据。旧历史缺少新字段仍可读取，无需迁移 SQLite 表；复制图标复制与当前展示一致的 Markdown。
