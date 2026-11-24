# GPCS Assistant 架构

## 系统边界

GPCS Assistant 是独立运行的只读查询服务。GPCS-Web 通过同源代理访问 `/assistant`。助手从固定的 GPCS API 取证，按需要调用模型服务，并将会话历史保存在 SQLite。

```mermaid
graph LR
    Web["GPCS-Web"] -->|同源 /assistant| Assistant["GPCS Assistant"]
    Assistant -->|只读 HTTP| API["GPCS API"]
    Assistant -->|计划与可选摘要| Model["模型服务"]
    Assistant -->|读写历史| History[(SQLite)]
```

## 模块职责

源码入口是 [`App.create_app`](../src/assistant/App.py)。下表路径相对 `src/assistant/`。

| 路径 | 职责 |
| --- | --- |
| `App.py`、`Settings.py` | 读取配置并装配应用及其依赖。 |
| `service/`、`contracts/` | 处理 HTTP 请求与响应，定义输入、输出和错误类型。 |
| `application/agent/` | 编排一次查询，校验计划，组织回答与来源。 |
| `application/query/` | 执行各类只读查询，整理记录及来源证据。 |
| `application/Access.py`、`application/Conversation.py`、`application/SourceAccess.py` | 管理访问范围与会话，并复核已有回答的来源权限。 |
| `infrastructure/` | 封装 GPCS 和模型的请求协议，以及 SQLite 历史读写。 |

## 一次查询的流程

1. HTTP 层校验请求，核对当前访问范围与会话。
2. 对需要检索的问句，模型提出结构化计划，服务端按原问题校验目标、筛选条件和展示要求。候选选择与续查沿用会话中已校验的状态。
3. 查询层通过获准的 GPCS 接口取证。实验清单读取按实验去重的汇总，要求具体测量值时读取对应记录。
4. 服务端生成结构化回答。表格数据和来源链接来自已核实记录，可选摘要使用本轮证据。会话层归档通过校验的成功轮次。

## 权限与状态

- GPCS 数据范围由服务端配置及上游权限决定。浏览器 Cookie 用于隔离会话。
- 回传缓存回答或历史前，服务端按当前权限复核来源。上游拒绝访问会撤销活动会话的授权状态，并阻止并发请求回传基于旧授权的结果。
- 活动会话保存在进程内，重启后过期。SQLite 按轮原子保存历史，重启后可只读查看。归档失败时保留实时回答并报告保存状态。

接口字段、错误和分页约定见 [API 文档](api.md)。运行配置、代理及备份见 [部署说明](deployment.md)。
