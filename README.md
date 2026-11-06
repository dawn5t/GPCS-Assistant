# GPCS Assistant

GPCS 科研助手的独立后端应用，网页入口由 GPCS-Web 承载。当前完成 Python 环境与最小服务，提供访问范围状态接口。GPCS 检索、模型问答和网页接入按后续计划实现。

## 安装

要求 Python 3.11 或更高版本。当前锁文件在 Windows x64、Python 3.11 环境验证，包含运行、测试及本地构建依赖。其他系统或解释器版本需验证后单独更新锁文件。

在仓库根目录使用 PowerShell 执行。已有 .venv 时从安装依赖步骤开始。

```powershell
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements.lock
.venv/Scripts/python.exe -m pip install --no-deps --no-build-isolation -e .
```

pyproject.toml 声明直接依赖的兼容范围，requirements.lock 固定当前验证的完整版本。升级依赖时在独立环境解析并测试，再用 `python -m pip freeze --all --exclude gpcs-assistant` 更新锁文件，并验证一次干净重装。

## 运行和验证

从仓库根目录运行应用工厂。端口可按本机占用情况调整。

```powershell
.venv/Scripts/python.exe -m uvicorn gpcs_assistant.app:create_app --factory --host 127.0.0.1 --port 8012 --no-access-log
```

另开终端检查服务。

```powershell
Invoke-RestMethod http://127.0.0.1:8012/assistant/capabilities
.venv/Scripts/python.exe -m pytest -q
.venv/Scripts/python.exe -m pip check
```

当前响应为 `available=false`、`reasonCode=scope_unresolved`，可读记录类型为空。配置尚未指定访问模式时，accessMode 和 scopeKey 为 null。服务返回这一状态只说明进程和 HTTP 路由可用；实际读取授权将在后续 access 实现中核实。

每次响应带 X-Request-ID 和 Cache-Control: no-store。请求日志通过 Uvicorn 日志输出请求编号、状态和耗时。启动命令关闭默认访问日志，应用日志省略 URL、查询内容、请求体和凭据。

## 配置

可复制 .env.example 为本地 .env。配置从工作目录下 .env 和进程环境读取，环境变量优先，空值采用缺省值。配置在应用创建时验证，非法值阻止启动。生产环境可直接注入环境变量。

| 环境变量（统一前缀 GPCS_ASSISTANT_） | 缺省与含义 | 当前消费者 |
|---|---|---|
| ACCESS_MODE | 空值表示未指定；可选 shared、authenticated | capabilities 展示配置意向，实际授权仍待核实 |
| GPCS_URL | 可空的 HTTP(S) 地址 | 启动配置校验，后续 GPCS 客户端使用 |
| MODEL_URL、MODEL_NAME | 可空模型端点及模型名 | 启动配置校验，后续模型适配使用 |
| MODEL_API_KEY | 可空私有密钥，以 SecretStr 保存 | 后续模型适配使用，响应和默认日志均省略 |
| TURN_TIMEOUT_SECONDS | 有限正数，缺省 120 秒 | 预先校验后续问答预算；当前状态接口没有长任务 |

真实数据和模型接入前核实允许范围。配置地址或模式不会授予访问权限。.env 由 Git 忽略，.env.example 仅包含空值和缺省预算。

## 结构与维护

源码位于 src/gpcs_assistant，app.py 装配配置和 HTTP 入口，contracts.py 声明响应，settings.py 验证配置。当前应用没有需要关闭的数据库或模型客户端；创建这些资源时在应用生命周期统一初始化和释放。后续职责见 [架构说明](docs/architecture.md)。本地开发先读根目录 AGENTS.md 及其引用资料。

当前 Starlette 测试客户端对 httpx 发出弃用提示，测试行为仍通过。依赖升级时需一并验证其测试客户端迁移。

配置加载、HTTP 测试和精确版本安装分别参考官方资料。[Pydantic Settings](https://docs.pydantic.dev/latest/concepts/pydantic_settings/)、[FastAPI 测试](https://fastapi.tiangolo.com/tutorial/testing/)、[pip 可重复安装](https://pip.pypa.io/en/stable/topics/repeatable-installs/)。
