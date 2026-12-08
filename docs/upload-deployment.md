# 数据录入配置（可选）

GPCS Assistant 默认以**纯只读问答**模式运行。只有在管理员显式配置 `GPCS_ASSISTANT_UPLOAD_PROFILE` 及配套隔离可写目标后，数据录入能力才会开启。核心问答服务安装与启动请先阅读 [配置与部署](deployment.md)，录入接口契约见 [API 文档](api.md#实验录入)。

## 为什么录入需要独立配置

数据录入涉及上游写库与原件归档，与只读问答在权限和状态上严格隔离：
- **读写目标分离**：录入使用独立的固定 GPCS API 地址与写凭据（`UPLOAD_URL` / `UPLOAD_AUTHORIZATION`），与问答只读客户端各自装配，避免只读配置意外获得写权限。
- **操作者认证边界独立**：录入路由必须经由受信任的同源反向代理完成操作者身份认证，并由代理剥离客户端传入的 `X-GPCS-Upload-Token`、仅对已认证请求注入服务端令牌，同时校验 `Origin`。
- **写状态目录独立**：草稿版本、原件字节、键占用与登记回执保存在专用的 `UPLOAD_DIRECTORY`（`drafts.sqlite3`、`receipts.sqlite3`、`batches.sqlite3`），与问答历史库分开备份和清理。

---

## 配置项

所有变量均使用 `GPCS_ASSISTANT_` 前缀，填写在服务工作目录的 `.env` 或进程环境变量中：

| 变量后缀 | 必填 | 默认值 | 用途 |
| --- | :---: | --- | --- |
| `UPLOAD_PROFILE` | 是 | 无 | 服务端私有 JSON 配置文件路径，定义实验键、列映射与目标对象编号 |
| `UPLOAD_URL` | 是 | 无 | 隔离可写 GPCS API 地址（含 `/api`） |
| `UPLOAD_AUTHORIZATION` | 按目标 | 无 | 上游可写 API 服务端授权头（不透传浏览器鉴权） |
| `UPLOAD_ORIGIN` | 是 | 无 | 允许发起写入请求的同源浏览器 `Origin` |
| `UPLOAD_TOKEN` | 是 | 无 | 可信代理注入的随机令牌，长度至少 32 字符 |
| `UPLOAD_DIRECTORY` | 是 | 无 | 私有可写状态目录，存放 `receipts.sqlite3`、`drafts.sqlite3` 与 `batches.sqlite3` |
| `UPLOAD_TARGET_KEY` | 否 | `isolated-preview` | 目标库稳定标识；同库轮换凭据时保持不变，切换库时必须更新 |
| `UPLOAD_TARGET_LABEL` | 否 | 取 profile 名称 | 界面展示的目标库名称 |
| `UPLOAD_OPERATOR_KEY` | 否 | `operator` | 当前单一操作者稳定标识；更换操作者时更新 |
| `UPLOAD_ENTRY_TYPES` | 否 | `[]` | 按需开启对象登记类型，JSON 数组，支持 `["method","part","context"]` |
| `UPLOAD_PART_NAME_APPROVALS` | 启 `part` 时推荐 | 无 | 私有 JSON 数组路径，存放已审批元件名称清单（含 `name`、`functionality`、原件 `sha256`、`reference`） |
| `UPLOAD_MAX_BYTES`、`UPLOAD_UNPACKED_BYTES`、`UPLOAD_ROWS` | 否 | `1 MiB` / `16 MiB` / `512` | 单文件大小、XLSX 解包大小与最大数据行数上限 |
| `UPLOAD_OBJECTS`、`UPLOAD_CATALOG_PAGES`、`UPLOAD_DEADLINE` | 否 | `32` / `50` / `25s` | 每类引用对象上限、查重最大翻页数与单阶段超时 |
| `UPLOAD_DRAFT_INSTRUCTION_CHARS` | 否 | `2000` | 草稿自然语言修订指令最大字符数（1–4000，超限返回 422） |

### 启用对象登记入口（方法 / 元件 / 遗传背景）

在 `GPCS_ASSISTANT_UPLOAD_ENTRY_TYPES` 中按需加入对应类型（可与实验录入同时使用，共用同一可写目标、令牌、`Origin` 与私有目录）：

- **`method`**：目标 GPCS 库需启用 Method INPUT 模板并授权方法登记；代理放行 [方法草稿及报告路由](api.md#方法-input-草稿)。
- **`part`**：目标需启用单文件 GenBank 并放行 [元件草稿及报告路由](api.md#元件-genbank-草稿)。配置 `UPLOAD_PART_NAME_APPROVALS` 时，预检与确认均校验 `name`、`functionality` 与原件 `sha256` 精确匹配一条审批记录；缺省时仍可预检并列出待办项。
- **`context`**：目标需启用单文件背景 GenBank 并放行 [遗传背景草稿及报告路由](api.md#遗传背景-genbank-草稿)。

---

## 实验映射配置（`UPLOAD_PROFILE`）示例

以下为合成示例结构。正式启用前请在目标库核实对象详情、CSV 模板与元数据规格（`templateFile` 默认为 `experiment-registration.csv`，可按需指定其他获准模板）：

```json
{
  "key": "synthetic-experiment-01",
  "targetLabel": "本地隔离库",
  "name": "合成测量 01",
  "date": "2026-11-30",
  "author": "Operator",
  "method": {"id": 301, "name": "Synthetic Method"},
  "contexts": {"TEST-CONTEXT": {"id": 201, "name": "Synthetic Context"}},
  "parts": {"TEST-PART": {"id": 101, "name": "Synthetic Part"}},
  "partColumns": ["Part"],
  "measures": {"Signal": "AU"},
  "recordConditions": {},
  "globalConditions": {}
}
```

对应输入表格（UTF-8 CSV 或含 `Measurements` 工作表的 XLSX）的示例表头为：`ID,Sample,Context,Part,Signal,SourceQC`。

---

## 整批录入（可选）

在已启用实验录入的环境中，可额外开启整批录入：

| 变量后缀 | 默认值 | 说明 |
| --- | --- | --- |
| `UPLOAD_BATCH_ENABLED` | `false` | 设为 `true` 启用整批录入（并配合 `UPLOAD_ENTRY_TYPES` 开启对应对象入口） |
| `UPLOAD_BATCH_FILES`、`UPLOAD_BATCH_BYTES` | `64` / `24 MiB` | 单批暂存文件数与总大小上限 |
| `UPLOAD_BATCH_PARALLELISM` | `4` | 批次内上游并发上限（1–8） |
| `UPLOAD_BATCH_MODEL` | `false` | 设为 `true` 允许模型仅基于必要表头、校验码与候选槽位辅助整理草稿（完整表格、原件与凭据不出服务端） |

---

## 代理路由、备份与停用

- **同源代理放行**：除常规 `/assistant` 问答路由外，可信认证代理需保留 `Origin` 与 `Content-Length`，移除外部传入的 `X-GPCS-Upload-Token` 并注入服务端 `UPLOAD_TOKEN`，按需放行 `/assistant/experiment-uploads`、`/assistant/experiment-uploads/drafts/{UUID}`（及 `/edit`、`/suggest`、`/confirm`、`/recheck`、`/link`）、各启用对象的草稿/报告路由以及 [整批录入接口](api.md#实验资料整批录入) 所列路径。
- **备份与迁移**：将 `UPLOAD_DIRECTORY` 下的 `receipts.sqlite3`、`drafts.sqlite3`、`batches.sqlite3` 与对应 GPCS 数据集一并备份（停服复制或使用 SQLite `backup`）。变更 `UPLOAD_URL` 前先归档待核对回执并核实新目标库编号。
- **停用录入**：移除 `.env` 中的 `GPCS_ASSISTANT_UPLOAD_*` 配置并重启 Assistant，同时撤销代理侧写入凭据与路由；服务即恢复为纯只读问答模式，既有录入状态目录保留供审计或人工清理。
