# GPCS Assistant 应用结构

首版采用单个 Python 后端应用，由 GPCS-Web 提供聊天面板。应用通过 GPCS-API 读取记录，调用组内模型生成摘要。数据权限、查询和来源由应用控制。

## 责任与调用方向

| 职责 | 计划代码位置 | 需要解决的问题 |
|---|---|---|
| HTTP 入口与组装 | src/gpcs_assistant/app.py | 装配依赖，处理请求、状态码和生命周期 |
| 对外数据结构 | src/gpcs_assistant/contracts.py | 明确范围查询、问答、候选、证据和错误字段 |
| 配置 | src/gpcs_assistant/settings.py | 读取并验证端点、访问模式与具名限额，给出缺省行为 |
| 访问范围 | src/gpcs_assistant/access.py | 得到可信身份及允许读取范围，隔离共享数据中的聊天状态 |
| GPCS 适配 | src/gpcs_assistant/gpcs.py | 固定上游与允许的只读接口，处理分页、超时与响应 |
| 证据组织 | src/gpcs_assistant/retrieval.py | 精确对应实验记录、去重、保留条件和来源、说明覆盖范围 |
| 问答流程 | src/gpcs_assistant/assistant.py | 解释意图、调度查询、执行预算、校验模型答案及降级 |
| 模型适配 | src/gpcs_assistant/model.py | 连接选定的模型协议，解析结构化结果及处理调用失败 |
| 短时会话 | src/gpcs_assistant/conversation.py | 保存对象选择、追问和请求状态，处理过期与重复提交 |

入口调用应用流程，应用流程通过 GPCS 与模型适配执行具体访问。外部配置在应用组装处读取并传入。只有实际职责或已验证需求需要时才增加文件或抽象。提示词初期随模型调用逻辑维护，出现多类稳定模板后再按用途归档。

## 初始化产物

```text
GPCS-Assistant/
  README.md
  .gitignore
  docs/
    architecture.md
  AGENTS.md                     # 本地入口，Git 排除
  .tmp/                         # 本地约束、方案与证据，Git 排除
    AGENTS.md
    README.md
    bootstrap/execution/initialization-plan.md
```

运行骨架已添加 pyproject.toml、requirements.lock、.env.example、src/gpcs_assistant/ 与 tests/。当前源码包含 app.py、contracts.py、settings.py 和包入口，其余模块按后续功能创建。测试通过 HTTP 入口验证状态、配置与日志；真实模型评估在接入阶段记录。

## 第一条可运行路径

先建立无模型依赖的 capabilities 接口。在访问范围尚未核实时返回 available=false，再验证非法输入和不可用状态。随后接入隔离 GPCS 样例，经查询接口得到来源，最后接入模型和网页。服务启动、依赖锁定、公开接口测试及配置缺失行为构成运行骨架验收。

后续录入阶段在应用流程增加原始文件解析、对象匹配和经过写权限验证的上传。数据与领域对象由 GPCS 管理，助手通过其接口执行任务。
