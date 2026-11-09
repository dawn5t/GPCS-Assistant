# 配置与部署

安装及本机启动见 [README](../README.md)，请求协议见 [API 文档](api.md)。

## 配置


配置统一使用 `GPCS_ASSISTANT_` 前缀，从工作目录 `.env` 读取，进程环境优先。真实凭据仅保存在本地环境，`.env` 保持忽略。地址和模式本身不代表授权。

| 后缀 | 用途 |
|---|---|
| ACCESS_MODE | `shared` 支持服务端固定共享数据；`authenticated` 尚无可信身份适配，保持不可用 |
| SCOPE_CONFIRMED、SCOPE_KEY、SCOPE_LABEL | 管理员核实允许范围后显式确认；scopeKey 为非敏感版本标识，授权范围改变必须更新 |
| GPCS_URL | 固定 GPCS 根地址，客户端追加 `/api/`；浏览器头与模型不能修改数据集 |
| GPCS_AUTHORIZATION | 可选服务端固定上游授权头；不会采用浏览器的 Authorization |
| MODEL_URL、MODEL_NAME、MODEL_API_KEY | 已获准使用的模型端点、实际模型 ID 和可选私有密钥 |
| MODEL_PROTOCOL | 默认 `openai`，MODEL_URL 包含 `/v1`，请求 `/chat/completions`；`ollama` 使用根地址和 `/api/chat` |
| COOKIE_SECURE | HTTPS 环境设为 true |

其余具名限额见 `src/assistant/Settings.py`：输入上限 2000 字、6 轮结果、每浏览器 5 会话、服务总计 100 会话、30 分钟闲置、每会话 100 轮；每轮 20 次 GPCS 请求、两类关系各 2 页、每页 20 条、最多 10 个实验、最多 2 次模型调用。服务 GPCS 并发上限 3。单请求 15 秒、模型 60 秒、全轮 120 秒，绝对截止控制覆盖响应读取与模型处理；下游预留最多 0.25 秒用于整理已获取证据，短预算下预留不超过其一半；上游响应上限 5 MiB，模型证据上限 24000 字符。

容量满时返回明确错误；闲置会话回收；分页未读完标记 partial；模型超时、无效结构或引用越界保留来源并降级。模型采用 temperature=0 并接收服务端已核实的直接/经背景关联说明；这些措施不保证自由文本科学结论正确，真实摘要仍需人工核对。无稳定记录 ID 的行不产生数值事实。0、null、原单位、全局及行条件保持上游含义。关系接口与详情没有跨请求事务快照，重读后仍不一致则报告部分覆盖。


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

回退时先关闭网页助手入口或撤销 `/assistant` 代理，再停止助手进程；主 GPCS 页面及 API 保持原来的路由。重启会清空短时会话，网页应提示重新提问。

## 本地联调预览

前端、API 与助手是独立进程；Core 由 API 导入，不需要单独启动服务。先按相应仓库说明启动当前 API，再启动助手。在 GPCS-Web 的 PowerShell 中把两个代理目标明确指向本机：

```powershell
$env:GPCS_PROXY_TARGET='http://127.0.0.1:8020'
$env:ASSISTANT_PROXY_TARGET='http://127.0.0.1:8012'
npm.cmd run dev -- --host 127.0.0.1 --port 5181 --strictPort
```

这里的端口是示例，应与实际后端监听端口一致。通过前端同源路径检查 `/assistant/capabilities` 和 `/api/experiment/detail/{ID}`，确认可用范围后再查询。仅执行 npm dev 不会启动 API 或助手；npm preview 也不会自动提供完整联调代理。构建预览须先 npm.cmd run build，并由同源代理同时提供 dist、/api 和 /assistant。

已准备隔离样例的本机环境另有 `.tmp/readonly-demo/execution/local-preview.md` 与 `Preview.ps1`，支持 `-Mode Build`、`-Mode Dev`、`-Action Check`、`-Action Stop`。这些本地文件不随 Git 分发，依赖该机器已配置的解释器、数据和模型端点；全新克隆应先准备环境。本机具体地址和凭据只放本地说明及配置。