# 系统设计文档

> **文档版本**：v2.0
> **更新日期**：2026-12-15
> **适用代码**：fin-api-test
> **维护说明**：本文档与代码实现同步，架构变更需同步更新本文档。差异以代码为准。

---

## 目录

1. [概述](#1-概述)
2. [整体架构](#2-整体架构)
3. [后端](#3-后端)
4. [前端](#4-前端)
5. [核心机制](#5-核心机制)
6. [数据模型](#6-数据模型)
7. [配置与部署](#7-配置与部署)
8. [安全设计](#8-安全设计)
9. [设计决策与非功能性约束](#9-设计决策与非功能性约束)
- [附录：关键文件索引](#附录关键文件索引)

---

## 1. 概述

### 1.1 项目定位

fin-api-test 是一个 **API 接口自动化测试平台**，面向接口回归测试、数据驱动测试、跨系统流程编排测试场景，提供从接口定义、用例编排、数据集管理、定时调度、执行追踪到报告导出的端到端能力。

### 1.2 设计思路

平台围绕一组彼此对应的概念来组织：接口定义（方法、路径、字段契约）、数据访问（SQL 取值、数据库断言）、步骤（一个节点：绑定接口 + 入参 + 后置提取 + 断言）、流程（用例的 DAG 编排，连线就是执行顺序）、用例、数据（数据集按套承载各节点的入参）。数据库模型按这组概念组织，页面上看到的和库里存的是同一套东西。

执行侧有一条清晰的主线：**提交 → 执行主管（有界线程池 + 队列）→ 执行快照（开跑前读齐配置）→ 引擎纯计算 → 短会话落库**。引擎不做 I/O、不认识数据库；配置在开跑前一次性读成快照，执行途中改配置从下一条执行起生效。

### 1.3 适用读者

后端/前端开发者（理解分层、模块边界、核心机制）、测试工程师（理解用例编排、执行链路、变量与断言）、运维（理解部署架构、配置项、CI/CD 流水线）。

### 1.4 规模一览（2026-12 口径）

| 维度 | 数值 |
|---|---|
| 对外端点 | 102 个路径 / 140 个操作（openapi.json 导出随代码提交） |
| 后端模块 | routers 18、services 21、engine 20、runtime 6、crud 12、core 14（不含 `__init__.py`） |
| 前端模块 | views 41（21 顶层 + 10 工具箱 + 10 测试）、components 44（38 组件 + 6 测试）、composables 26（13 实现 + 13 测试）、stores 2、utils 25、constants 2 |
| 数据库迁移 | 39 个，单链，head `e1f2a3b4c5d6`（projects.owner_id） |
| 测试 | 后端 117 个测试文件（tests/ 下另有 1 个辅助脚本 rollback_world.py）、2700+ 个测试函数（运行口径 3262 通过）；前端 54 个测试文件（vitest 485 通过） |
| 覆盖率 | 整体 96%、路由层 99%（门槛 93% / 99%，只升不降） |

---

## 2. 整体架构

### 2.1 架构总览

```mermaid
flowchart TB
    subgraph Backend["后端 FastAPI"]
        ROUTERS[routers 18 路由] --> SERVICES[services 21 服务]
        SERVICES --> LAUNCHER[execution_launcher 执行提交]
        LAUNCHER --> SUPERVISOR[runtime/supervisor 有界线程池+队列]
        SUPERVISOR --> RUNTIME[runtime 6 执行编排/快照/持久化]
        RUNTIME --> ENGINE[engine 20 纯计算,不认识数据库]
        ENGINE -.->|ExecutionIO 注入出口| RUNTIME
        SERVICES --> CRUD[crud 12] --> MODELS[(models 26 实体)]
        RUNTIME --> CRUD
        SCHED[scheduler APScheduler] --> SERVICES
        CORE[core 14 基础设施]
    end
    Frontend[前端 Vue3+TS] <-->|REST API| ROUTERS
    MODELS --> DB[(MySQL)]
```

### 2.2 技术栈

| 层 | 技术选型 |
|---|---|
| 后端框架 | FastAPI + Uvicorn（WEB_CONCURRENCY 默认 1，多 worker 默认拒绝启动） |
| ORM / 迁移 | SQLAlchemy + Alembic（39 个迁移版本，单链，head `e1f2a3b4c5d6`） |
| 数据库 | MySQL（PyMySQL，utf8mb4，连接池；测试环境用内存 SQLite） |
| 数据校验 | Pydantic |
| 调度 | APScheduler（进程内 BackgroundScheduler，未安装时优雅降级） |
| HTTP 客户端 | requests（显式超时；出站一律过策略，重定向逐跳检查） |
| 认证 | HMAC-SHA256 自签 token + API 密钥双通道；密钥落库 AES-GCM（core/secret_box） |
| 前端 | Vue 3 Composition API + `<script setup>` + TypeScript 严格模式、Pinia、Element Plus、@vue-flow/core（VueFlow）、Vite |
| CI/CD | GitLab CI（仅 main）+ GitHub Actions + pre-commit（12 钩子全部 blocking） |
| 部署 | GitLab CI 到自建服务器；platform/Dockerfile 多阶段容器（node：22-alpine 构建前端）；render.yaml 云部署可选 |

### 2.3 对外通用约定

| 约定 | 内容 |
|---|---|
| 鉴权 | 137 处端点强制登录（= 140 个操作 − 3 个匿名；129 处直接依赖登录态、8 处经管理员依赖：users 6 处、operation-logs 查询与清理 2 处）。匿名仅 `/api/health`、`/api/auth/login`、`/api/auth/register`。`/docs` `/redoc` `/openapi.json` 仅 `DOCS_ENABLED=true`（默认 false）可达 |
| API 密钥 | `X-API-Key` 头或 `Bearer fin_*`，双通道（app/auth.py）；密钥身份 = 创建人身份 |
| 错误格式 | `{code, detail, details?}` + 响应头 `X-Request-ID`；`detail` 永远是一句给用户看的话。code 清单：bad_request、validation_error（422）、409 系（resource_in_use / duplicate / trigger_skipped / data_conflict / referenced_not_found）、400 系（value_too_long / value_out_of_range / null_not_allowed）、rollback_failed（500）、queue_full（429）、internal_error（500）。注意：走 FastAPI `HTTPException` 的路径返回 `{"detail": ...}`，**没有 code 字段**（前端拦截器只读 detail） |
| 分页 | 只有 `GET /api/executions`（limit/offset，默认 50/0）与 `GET /api/operation-logs`（limit 默认 100）分页；其余列表全量，没有 page/page_size 参数 |
| 强制改密期 | 只豁免 login / me / change-password / avatar*，其余一律 403 + 响应头 `X-Fin-Auth-Reason: password_change_required` |
| 环境变量 | 只在 `app/core/settings.py` 读；`.env.example` 与 settings 字段名对账（tests/test_settings.py 守） |

---

## 3. 后端

后端位于 `platform/backend/app/`。

### 3.1 分层与依赖方向

```mermaid
flowchart TB
    ROUTERS[routers 路由层 18<br/>薄:解析入参/调服务/返回响应] --> SERVICES[services 服务层 21<br/>业务编排]
    SERVICES --> CRUD[crud 数据访问层 12] --> MODELS[(models.py 26 个实体)]
    SERVICES --> LAUNCHER[execution_launcher 执行提交<br/>整批事务]
    LAUNCHER --> RUNTIME[runtime 6<br/>执行线程与队列唯一归属]
    RUNTIME --> ENGINE[engine 20 纯计算]
    ENGINE -.->|ExecutionIO 注入出口| RUNTIME
```

**层间依赖规则**（架构守卫 `tests/test_architecture.py` 守着，违反即测试失败）：

- **依赖方向**：routers → services → crud → models；core 是基础设施，不依赖任何业务模块；engine 不反向依赖 services / crud。已有的违规按文件登记了基线，只许减少
- **路由薄**：路由只解析入参、调服务、返回响应；`db.add` / `db.commit` 留在 service / crud，路由不写库
- **线程归属**：提交执行只走 `services/execution_launcher.py`，别处不自己建线程池——线程总数有上限，绕过去就不受管
- **快照纪律**：引擎只读执行快照，不在执行期查库读接口定义、环境、节点配置、用例（见 5.3）；`dag_executor.py` 里出现配置表的模型，架构守卫会报错
- **引擎与库**：engine/ 只做计算，不 import sqlalchemy、模型、会话工厂和运行时；读写库只经注入的出口（`engine/events.py` 的 `ExecutionIO`，生产实现 `runtime/persistence.py`）
- **发请求**：只有 `services/request_sender.py` 一份实现，按接口自己的方法发（GET / DELETE 入参走查询串，其余走请求体）；`HttpClient` 成功即 HTTP 2xx，真实状态码读 `last_status_code`
- **取消与等待**：引擎里的等待一律写 `engine/waits.py` 的 `pause()`，不写 `time.sleep`——这样「终止」能打断等待；状态落库用带条件的 UPDATE，只改状态没变的行
- **测试纪律**：路由层测试放 tests/routers/，用 conftest 的 app_client（真实应用 + 内存 SQLite）；会在后台跑的调用必须用替身截断，测试不许留下还在跑的线程（线程守卫；自起线程的测试须声明 `own_threads` 夹具）

### 3.2 路由层（routers/，18 个）

统一在 `app/main.py` 注册；`apis.py` / `testcases.py` / `files.py` 内各带一个分组/分类子 router。

| 模块 | 路径前缀 | 职责 |
|---|---|---|
| `health.py` | `/api/health` | 健康检查（免登录）：db / scheduler / executor / pool / schema 状态 |
| `auth.py` | `/api/auth` | login、register（REGISTER_ENABLED 默认 false，关时 403）、me、change-password（响应带回新 token）、头像 |
| `api_keys.py` | `/api/api-keys` | 项目 API 密钥：创建（明文只显示一次，`fin_`+43 位）、列表、删除 |
| `users.py` | `/api/users` | 用户 CRUD（管理员）、simple 列表、改角色/改密；删除建过项目的成员时其项目移交操作的管理员 |
| `operation_logs.py` | `/api/operation-logs` | 操作日志查询（limit 默认 100）与清理（均仅管理员） |
| `projects.py` | `/api/projects` | 项目 CRUD、排序 |
| `environments.py` | `/api/environments` | 环境 CRUD、排序、复制、test-db / test-login / test-cipher / verify-callback；保存响应带 config_warnings（类型校验只警告不拦截） |
| `apis.py` | `/api/apis` | 接口 CRUD、分组（/api/api-groups）、导出、契约模板 CRUD、契约影响查询与同步、复制、批量移动、排序、导入（JSON/OpenAPI）、import-har（预览/导入）、import-curl（预览/导入）、字段导入、单接口 debug |
| `testcases.py` | `/api/testcases` | 用例 CRUD、分组（/api/case-groups）、导出/导入、组合合并、数据集绑定、项目环境绑定、节点契约模板、复制、扫描拆分/拆分、批量移动、排序、执行（单用例/批量） |
| `schedules.py` | `/api/schedules` | 用例定时任务 CRUD、立即执行 |
| `plans.py` | `/api/plans` | 执行方案 CRUD、成员排序/数据集换绑、一键执行 |
| `datasets.py` | `/api/datasets` | 数据集 CRUD、复制、params-view、节点参数管理（node-config） |
| `versions.py` | 无 prefix（路径自带 `/api`） | 项目版本快照：创建、列表、diff、rollback、删除 |
| `executions.py` | `/api/executions` | 执行记录查询（筛选/统计/清理）、单步重放、断点续跑、终止 |
| `home.py` | `/api/home` | 首页统计聚合 |
| `reports.py` | `/api/reports` | 报告查询、导出（format=csv\|html，默认 csv） |
| `field_dictionaries.py` | `/api/field-dictionaries` | 字段字典 CRUD、/map、批量 |
| `files.py` | `/api/files` | 文件上传下载中心、分类（/api/file-categories）、预览、批量删除 |

### 3.3 服务层（services/，21 个）

| 模块 | 职责 |
|---|---|
| `execution_launcher.py` | 执行提交唯一入口：数据集行展开、整批建记录 + 建前粗问/建后细问容量 + 整批事务（失败整批回滚）、组装 ExecutionSpec 交给执行主管 |
| `plan_executor.py` | 执行方案：并行组合——每成员「选中数据集 × run_count」条记录按方案级 concurrency 并行（串行链/轮次/相邻传参已随 2026-11-12 B3 删链废止） |
| `replay_service.py` | 单步重放（replay_step_once）与断点续跑（resume_execution_async）：结构指纹校验后交给执行主管（见 5.7） |
| `request_sender.py` | 实际 HTTP 调用唯一实现：按接口自己的方法发、multipart/form-urlencoded、异常分类、2xx 成功并交回真实状态码 |
| `body_builder.py` | 请求体骨架组装：按 ApiField 生成空骨架、模板回退、嵌套路径、file 字段剥离 |
| `scheduler.py` | APScheduler 调度：双源 reload、重叠保护、错过不补跑（见 5.14） |
| `notifier.py` | 通知服务：企微 webhook + SMTP 双通道，方案聚合一条（见 5.15） |
| `token_cache.py` | EnvTokenCache 共享登录态：同环境共享 token 防并发互踢，TTL 默认 30 分钟（见 5.13） |
| `runtime_service.py` | 被测系统登录流程：token_share_mode、验证码登录、刷新回调 |
| `contract_sync.py` | 契约同步：接口字段契约与数据集参数的出入比对与同步（见 5.16） |
| `dataset_service.py` | 数据集服务：展开、行值合并预览、契约同步的数据集侧动作 |
| `case_combine_service.py` | 用例组合合并 |
| `case_import_service.py` | 用例导入（整批事务） |
| `spec_parser.py` | OpenAPI/Swagger 解析：跳过 header 参数、query/path/cookie 需默认值、body 全量导入 |
| `deletion_service.py` | 删除前置检查：执行未结束不能删等删除拦截 |
| `environment_config.py` | 环境配置类型校验：只警告不拦截，警告随 EnvironmentOut.config_warnings 返回 |
| `environment_secrets.py` | 环境密钥的应用：下发脱敏、保存时 `******` 表示不变 |
| `cipher_service.py` | 接口加密传输（requestCipher 协议）：明文参数执行期按接口加密配置自动加密为密文字段发送 |
| `report_export.py` | 报告导出：CSV / HTML |
| `export_service.py` | 接口/用例导出（JSON、Excel、OpenAPI） |
| `file_helpers.py` | 文件中心纯函数：存储路径、类型判定（按扩展名）、流式读取与原子落盘、预览口径 |

### 3.4 数据访问层（crud/，12 个）

只做单表 CRUD，不含业务规则：

| 模块 | 职责 |
|---|---|
| `apis.py` | 接口、字段、契约模板 |
| `auth.py` | 用户查询与密码校验 |
| `cases.py` | 用例与用例分组 |
| `datasets.py` | 数据集与行 |
| `executions.py` | 执行记录与**状态流转**：`begin_execution`（queued→running，改 0 行不跑）、`mark_execution_started`（started_at + 编排结构指纹）、`write_outcome`（只在仍未结束时写）——都是带条件的 UPDATE |
| `field_dictionaries.py` | 字段字典 |
| `files_center.py` | 文件中心记录与引用计数 |
| `plans.py` | 执行方案与成员 |
| `tree.py` | 树形结构公共规则（文件分类、接口分组）：后代 id 查询防环、上级归属校验 |
| `users.py` | 用户管理；令牌作废 `_retire_tokens`（改密/重置/改角色时涨 token_version） |
| `versions.py` | 版本快照与**原地恢复**（见 5.17） |
| `legacy.py` | 遗留平铺实现，逐步迁移至各域子模块，勿在此新增内容 |

### 3.5 引擎层（engine/，20 个）

只做计算：不认识数据库会话（配置读快照，落库经注入的出口），和数据库打交道的编排在 `runtime/`：

| 模块 | 职责 |
|---|---|
| `dag_executor.py` | DAG 执行主流程：拓扑排序、逐节点执行（配置读执行快照，文件中心的记录除外）、统计；返回 ExecutionOutcome，写记录和通知不在这里 |
| `snapshot.py` | 执行快照**数据类型**：冻结映射，开跑前把配置读成不再变化的纯数据；引擎只读它，不持有 ORM 对象 |
| `topo.py` | DAG 拓扑排序：入度法，按节点 ID 字典序稳定执行 |
| `prepare_request.py` | 请求组装唯一入口：四来源参数模型执行核（骨架→参数解析→通配展开→类型强转→file 剥离→headers） |
| `param_resolver.py` | 四来源（constant/func/ref/sql）参数解析唯一定义点；`{{节点.变量}}` 占位渲染被 extractor / assertion_engine 复用 |
| `variables.py` | 节点命名空间变量注册表（VariableRegistry）与参数依赖拓扑排序（order_params） |
| `functions.py` | 内置函数注册表（14 个，见 5.9；`get_random_str` 是内部 helper 未注册） |
| `context.py` | 执行上下文：注册表 + 续跑 seed |
| `nested_path.py` | 点号路径嵌套取/设值唯一实现 |
| `assertion_engine.py` | 断言引擎：18 种断言（见 5.11） |
| `extractor.py` | 变量提取：响应 JSONPath、数据库 SQL，提取值写入本节点命名空间供下游引用 |
| `type_coercer.py` | 类型强转：按 ApiField 声明类型转换最终值，JSON 字符串还原 |
| `events.py` | 执行事件（StepResult / AssertionResult）与引擎的数据库出口协议 ExecutionIO：引擎不持有会话 |
| `progress.py` | 执行被打断时按已落库的步骤补算「跑到哪了」（通过数、未执行的节点） |
| `waits.py` | 引擎里的等待（重试间隔、节点间等待）：取消信号能把它打断 |
| `report_context.py` | 报告虚拟上下文：从报告步骤拼装节点命名空间 seed（重放/续跑共用口径） |
| `orchestration.py` | 编排结构指纹：断点续跑的结构级锁定（节点/边/接口绑定，刻意不含参数） |
| `validation.py` | 保存时静态校验：四来源完整性、悬空引用/依赖环拒绝保存并定位参数 |
| `curl_parser.py` | cURL 命令解析：从 cURL 导入接口定义 |
| `har_parser.py` | HAR 文件解析：从浏览器录制导入接口定义 |

### 3.6 执行运行时（runtime/，6 个）

**执行线程与队列的唯一归属**——别处不自己建线程池：

| 模块 | 职责 |
|---|---|
| `supervisor.py` | 执行主管：进程内有界线程池（max_workers=MAX_CONCURRENT_EXECUTIONS，默认 8）+ 等待队列（max_queue=MAX_EXECUTION_QUEUE，默认 200），放不下提交被拒（HTTP 429 queue_full）；每批保留自己的并发上限 |
| `launch.py` | 提交装配与 CancelRegistry（进程内取消信号的登记表）：终止接口往里记，执行线程读 |
| `execution.py` | 一条执行的编排：排队结束、读快照、续跑准备 → 引擎 → 收尾、通知；**每个阶段一个短会话**，不在一个会话里跨越整个执行 |
| `snapshot.py` | 开跑前把配置读成执行快照（一个事务只读读齐，见 5.3） |
| `persistence.py` | 引擎的数据库出口（ExecutionStore 的生产实现）：落步骤、看终止标志、取上传文件记录，各开各的短会话；JSON 字段落库前过上限（见 5.6） |
| `cancel.py` | 取消信号对象（Cancellation）与等待桥接 |

### 3.7 基础设施（core/，14 个）

不依赖业务模块：

| 模块 | 职责 |
|---|---|
| `settings.py` | 全部环境变量在这里读：不可变 Settings 对象，启动读一次；`problems()` 一次性列全启动校验问题 |
| `http_client.py` | 出站 HTTP 客户端：鉴权失效重登、业务码校验；2xx 算成功，`last_status_code` 记真实状态码；`guarded_session()` 重定向之后每一跳都过出站策略 |
| `db_client.py` / `wecom.py` | 被测系统数据库访问、企微机器人 webhook（都过出站策略） |
| `outbound.py` | 出站访问策略：默认拒绝环回/链路本地/云元数据，可选白名单（见 8.5） |
| `login_throttle.py` | 登录限速：按来源地址、按「账号 + 来源地址」两个窗口，进程内存态（见 8.2） |
| `body_limit.py` | 请求体上限：读的时候数字节数，超过「单个文件上限 + 1MB」立刻停、回 413 |
| `json_budget.py` | 把超大的 JSON 值压到落库上限以内（按数据库实际编码算字节）：保留结构和前面的内容，截断处留标记；另有给定宽的文本列用的 clip_text |
| `encrypted_json.py` / `secret_box.py` / `secret_fields.py` | EncryptedJSON 列类型（写库加密、读库解密）；AES-GCM 密封（口令 = SECRETS_KEY 的 SHA-256，密文 `{"enc":"v1","n":…,"c":…}`）；哪些键算密钥的唯一规则（见 8.4） |
| `errors.py` / `exceptions.py` | AppError 系与 {code, detail} 错误模型 |
| `logging.py` | 统一日志出口：级别、格式（text/json）、RequestContextMiddleware（X-Request-ID 进响应头与 contextvar）、凭证脱敏过滤器 |

---

## 4. 前端

前端位于 `platform/frontend/src/`，Vue 3 Composition API + `<script setup>` + TypeScript 严格模式。

### 4.1 目录结构与规模

```
platform/frontend/src/
├── api/            # axios 封装 + 拦截器
├── components/     # 44 个文件(38 组件 + 6 测试)
├── composables/    # 26 个文件(13 实现 + 13 测试)
├── constants/      # 2 个(工具箱清单等)
├── layouts/        # 布局
├── router/         # 路由 + 守卫
├── stores/         # Pinia(index + tabs)
├── types/          # api.gen.ts 由 openapi.json 生成
├── utils/          # 25 个工具(另有 24 个测试)
└── views/          # 41 个文件(21 顶层页面 + 10 工具箱 + 10 测试)
```

### 4.2 路由与页面

路由全量动态 import 分包。守卫：未登录跳登录、强制改密期只能进 `/change-password`、requireAdmin 非管理员回落 `/home`。

| 分组 | 页面 |
|---|---|
| 公开 | `/login`、NotFound；强制改密期唯一可达 `/change-password` |
| 侧栏·测试工作台 | `/apis`（+ `/apis/edit/:id?`）、`/cases`（+ `/cases/designer/:id?`）、`/datasets`、`/plans`（+ `/plans/edit/:id`）、`/executions` |
| 侧栏·系统管理 | `/projects`、`/envs`（+ `/envs/edit/:id?`）、`/dictionary`、`/tools`、`/files`、`/api-keys`、`/users`（admin）、`/operation-logs`（admin） |
| 不在侧栏 | `/home`（工作台仪表盘）、`/reports/:id`（从执行记录进入）、`/tools` 下的 8 个工具子页 |

侧栏两组与 MainLayout.vue 一致：**测试工作台** = 接口管理、用例管理、数据集、执行方案、执行记录；**系统管理** = 项目管理、环境配置、字段字典、工具箱、文件中心、API 密钥、用户管理（admin）、操作日志（admin）。`/home` 与报告页不在菜单里。

主要页面文件：`Login.vue`、`Home.vue`（工作台仪表盘）、`ProjectManage.vue`、`ApiManage.vue` / `ApiEdit.vue`、`CaseList.vue` / `CaseDesigner.vue`（DAG 编排）、`PlanList.vue` / `PlanEdit.vue`（成员并行编排 + 内嵌定时）、`DatasetManage.vue`、`EnvManage.vue` / `EnvEdit.vue`、`Execution.vue`（执行详情）、`ReportDetail.vue`（报告 + CSV/HTML 导出）、`UserManage.vue`、`OperationLog.vue`、`FileCenter.vue`、`DictManage.vue`、`ApiKeys.vue`、`ChangePassword.vue`。

### 4.3 状态管理与 API 封装

| Store | 职责 |
|---|---|
| `stores/index.ts` | 主应用 store：项目、环境、当前项目/环境、用户、字段字典、主题三态（light/dark/auto）、登录 |
| `stores/tabs.ts` | 标签页管理：已打开页面、激活标签、dirtyTabs 登记未保存（编辑页 watch 上报，关闭标签时确认、切换不弹），配合 keep-alive |

`api/index.ts`：基地址 `/api`、60s 超时；`paramsSerializer` 数组参数序列化为重复 key（适配 FastAPI List Query）；请求拦截注入 `Authorization: Bearer <token>`、启动顶部进度条；响应拦截 401 清 token 跳登录、blob 错误解析、统一 `ApiError`（只读 `detail`）、支持 silent 轮询；错误响应带 `X-Request-ID`。

### 4.4 DAG 可视化编辑器

`components/DagCanvas.vue` 基于 `@vue-flow/core`：节点/连线交互、连接点、方法色签、配置徽标；连线模式、节点选择/删除/打开配置、复制/粘贴、键盘快捷键；通过 `v-model:nodes/edges` 与父组件 `views/CaseDesigner.vue` 双向绑定。

### 4.5 组合式函数（composables/，13 个）

| 函数 | 职责 |
|---|---|
| `useExecutionRunner.ts` | 执行结果轮询（见 4.7） |
| `useFaviconStatus.ts` | favicon 三态（running/pass/fail） |
| `useClientSort.ts` | 客户端排序 |
| `useFieldDict.ts` | 字段字典 |
| `useGroupedTable.ts` / `useGroupMasterDetail.ts` / `useGroupTree.ts` | 分组表格 / 主从分组 / 分组树 |
| `useApiFieldOptions.ts` | 接口字段选项（字段类型/来源下拉） |
| `useRefGroups.ts` | 引用参数分组：本节点参数路径、上游节点序与产出，构建引用候选组（RefGraphCtx） |
| `useSqlInsert.ts` | SQL 编辑框光标处插入 `{{节点.变量}}` 占位，SQL 单元格三处共用 |

### 4.6 通用组件（components/，38 个）

核心组件：`DagCanvas`（DAG 画布）、`NodeConfigDrawer`（节点配置抽屉）、`NodeParamsTable` / `ParamSourceForm` / `ParamSourceBadge`（四来源参数配置）、`SqlCell` / `SqlRefMenu`（SQL 单元格与引用插入菜单）、`VarRefSelect`（引用选择）、`FieldTable` / `KeyValueTable` / `AssertionTable` / `PostExtractTable`（配置表格）、`BatchRunDialog` / `DataDrivenRunDialog`（执行对话框）、`ReplayDialog`（节点重放）、`ImportJsonDialog`（JSON/表单串/cURL 粘贴导入，utils/importPayload 三格式识别）、`ScheduleDialog`（定时任务）、`ProjectVersionHistory`（版本历史）、`StepTrendChart`（趋势图）、`AvatarCropper`（头像裁剪）、`CommandPalette`（命令面板）。

### 4.7 前端机制

| 机制 | 内容 |
|---|---|
| 执行轮询 | `useExecutionRunner.ts`：默认 2000ms，maxPolls=300（约 10 分钟）；running 状态自刷新失败容忍 5 次（3000ms）；favicon 三态 |
| 命令面板 | `Ctrl+K` CommandPalette.vue：当前项目下用例 + 接口（全量）+ 数据集/环境/文件/字段字典（catch 降级空）+ 项目列表 + 固定导航 + 工具箱；模糊匹配含拼音首字母。无「报告」项 |
| 上手指南 | `HomeGuideDrawer.vue`：首登自动展示一次（localStorage `fin_home_guide_seen`）；六步 + 核心能力（可跳转帮助弹窗） |
| 工具箱 | 8 个工具（constants/tools.ts）：工具箱入口 `/tools` 在侧栏「系统管理」组，8 个工具子页本身不加侧边栏条目：callback-verify / timestamp / json / codec / hash / uuid / jwt / unique-code |
| 主题 | 三态 light / dark / auto |
| 数据集访问记忆 | 数据集页「上次访问」为纯前端 localStorage（`fin_dataset_last`，v3 结构按用例分层，切换用例互不覆盖） |

---

## 5. 核心机制

### 5.1 执行链路总览

```mermaid
flowchart TB
    START([执行触发]) --> LAUNCHER[execution_launcher<br/>数据集行展开、整批建记录(整批事务)]
    LAUNCHER --> POOL[执行主管 runtime/supervisor<br/>有界线程池 + 等待队列]
    POOL -->|放不下 429 queue_full| REJECT([提交被拒])
    POOL --> RUNNER[runtime/execution.py<br/>排队结束(短会话)]
    RUNNER --> SNAP[runtime/snapshot.py<br/>开跑前一个事务读齐配置、续跑准备(短会话)]
    SNAP --> DAG[dag_executor.execute<br/>拓扑序逐节点]
    DAG --> NODE[单节点:prepare_request 组装<br/>→ request_sender 发请求<br/>→ extractor 提取 → assertion_engine 断言]
    NODE --> RECORD[runtime/persistence.py<br/>落 StepResult(短会话)]
    RECORD -->|下一个节点| DAG
    DAG -->|完成/失败即停| WRITE[runtime/execution.py<br/>收尾:带条件 UPDATE 写终态(短会话)]
    WRITE --> NOTIFY[notifier 通知] --> END([完成])
```

关键实现 `app/engine/dag_executor.py`：拓扑排序按节点 ID 字典序稳定执行；失败节点后续节点标记为「未执行」；每节点产出 StepResult（请求/响应、耗时、提取变量、断言结果）经注入的出口落库；引擎不持有数据库会话，执行全程只读快照。

### 5.2 执行提交与执行主管（launcher + supervisor）

`services/execution_launcher.py` 是**提交唯一入口**（手动 / 批量 / 方案 / 定时都汇到这里）：

1. 数据集行展开：每条 = 「选中数据集 × run_count」
2. **整批建记录 + 整批事务**：一次执行的所有记录要么全建、要么全不建，失败整批回滚——不留半批孤儿记录
3. 容量检查两道：建记录前按「每个成员至少 run_count 条」粗问一次、建完按真实条数再细问一次——同一判定（`has_room_for` 同时计入线程池位与等待队列），哪一次说放不下都一样；放不下抛 QueueFull → HTTP 429 `queue_full`，整批回滚、一条记录不留
4. 组装 ExecutionSpec 交给执行主管

`runtime/supervisor.py`：进程内**唯一**的有界线程池 + 等待队列：

| 参数 | 环境变量 | 默认 |
|---|---|---|
| 进程同时执行上限（线程数） | MAX_CONCURRENT_EXECUTIONS | 8 |
| 等待队列长度 | MAX_EXECUTION_QUEUE | 200（0 = 不排队） |
| 单批并发上限 | EXECUTION_MAX_CONCURRENCY | 16 |
| 单用例次数上限 | EXECUTION_MAX_RUN_COUNT | 9999 |
| 方案默认并发 | plan.concurrency 列 | 4 |

- 排队的执行从队列摘除时（终止、清场）不留脏条目；`EXECUTION_SUPERVISOR=false` 时退回「每批一个线程池」的旧做法，仅作退路（线程总数不再受管）

### 5.3 执行快照

`runtime/snapshot.py` 开跑前**一个事务只读读齐**，执行期不再查库：

- 读齐内容：用例、节点配置、接口（含字段）、环境（用例环境 + 节点绑定环境 + 跨项目解析：节点显式绑定 > case_project_envs > 该项目默认环境）、契约模板 key 集
- JSON 深拷贝；数据类型在 `engine/snapshot.py`（冻结映射），引擎只读它，不持有 ORM 对象；执行要用到新的配置字段，先加进快照数据类型
- **改配置从下一条执行起生效**，不影响正在跑的这一条——执行期一致性靠快照，不靠加锁
- 唯一例外：**文件中心的记录**——带文件字段的请求发请求时才按 id 去库里取（request_sender 经 ExecutionStore.upload_record），因为文件内容可能刚传完就要用

### 5.4 会话纪律与状态流转

**会话纪律**：一条执行不再从头到尾带着同一个会话。引擎不认识 Session，只经 `engine/events.py` 的 ExecutionIO 做三件事：落步骤、读终止标志、取上传文件记录——**每个动作一个短会话**（生产实现 `runtime/persistence.py`）；编排分三段短会话（`runtime/execution.py`）：排队结束 + 读快照 + 续跑准备 / 每步落库 / 收尾、通知。好处：连接占用少，任何一段崩了不影响已落库的部分，架构守卫禁止 engine 直接 import 会话工厂。

**状态流转**：写入集中在 `crud/executions.py`，全部是**带条件的 UPDATE**（只改状态没变的行，并发下不会互相覆盖）：

| 函数 | 动作 |
|---|---|
| `begin_execution` | queued→running；改 0 行说明记录已不在排队态，不跑 |
| `mark_execution_started` | 写 started_at + 编排结构指纹（续跑用） |
| `write_outcome` | 只在记录仍未结束时写终态；已结束的（被终止/中断）不覆盖 |

- 终态四值：**success / failed / terminated / interrupted**
- 启动对账与优雅停机把残留的 queued/running 收尾成 interrupted：单 worker 部署下，库里残留的「排队中/执行中」只可能属于上一个进程（线程已随进程消失），按已落库步骤补算「跑到哪了」（engine/progress.py）再收尾；停机等在途执行最多 SHUTDOWN_GRACE_SECONDS=30 秒

### 5.5 取消与等待

- 引擎里的等待（重试间隔、节点间等待）一律写 `engine/waits.py` 的 `pause()`——取消信号能把等待打断，不写 `time.sleep`
- 取消登记：`runtime/launch.py` 的 CancelRegistry（进程内）；终止接口往里记，执行线程读
- 终止动作：写库终止标志 + 发信号双管齐下；还在排队没开跑的记录直接从队列摘除、标 terminated；同一次方案运行（plan_run_id）的成员记录可连带终止

### 5.6 落库上限与截断

步骤的 JSON 字段落库前过上限（`runtime/persistence.py` 的 STEP_FIELD_LIMITS，裁剪函数在 `core/json_budget.py`）：request_body / response_body 各 1 MiB（按实际发出的报文算），其余 JSON 字段默认 256 KiB；断言 message 截 500 字符，actual / expected 截 65000 字节。裁剪保留结构和前面的内容，截断处顶层标记 `__truncated__`（用 `is_truncated` 认标记，不看内容）。**被截的值只有前半截**：被截的 request_body 不能重放（replay 返回 400）；被截的 extracted_vars / request_body 不进续跑上下文——半截数据重放或续跑会得出错误结论。

### 5.7 重放与断点续跑

`services/replay_service.py`（executions 路由只做参数解析与鉴权）：

- **单步重放**（replay_step_once）：按步骤快照定位接口（path+method+项目）、原环境重发；上下文 = 报告虚拟上下文（engine/report_context.py，前缀成功步骤的提取值 + 入参解析结果按执行期同口径还原）；同口径提取/断言，断言全过打 `replay_passed_at` 点（报告页显示「已重放通过」徽标，纯调试口径不写回报告）
- **断点续跑**（resume_execution_async）：仅 failed / interrupted 可续；须带编排结构指纹且与当前重算一致（engine/orchestration.py，只锁节点/边/接口绑定——参数与数据集允许变，改参数后续跑正是核心场景）；`claim_for_resume` 原子抢占（两个续跑请求只有一个成功）；起点 = 首个非成功步骤；ResumingStore 在新第一步落库时才清旧失败步骤；前缀成功步骤产出经 report_context 注入 resume_seed；续跑也经执行主管排队（计入并发上限，可以被终止）；**续跑完成不发通知**

### 5.8 请求组装（四来源参数模型）

参考 `app/engine/prepare_request.py`。节点入参的全部语义收敛到数据集行 params 的取值来源声明，每个参数单选一种来源（`spec["source"]`）：

1. **constant** — 手动常量；容器值（list/dict）内嵌的 ref/func/constant spec 逐个递归解析
2. **func** — 内置函数（注册表下拉选择，入参可引用上游变量）
3. **ref** — 上游引用：`{"node_id": ..., "var_path": ...}`，结构化携带不靠字符串解析
4. **sql** — 参数级标量 SQL，`{{节点.变量}}` 占位引用，结果注册回本节点命名空间

**执行顺序**（prepare_request 单点）：

```
骨架(字段定义空骨架 / request_template)
  → 数组字段建空表占位
  → 参数按 order_params 拓扑序逐个解析(SQL 在首个引用它的参数前自然执行)
  → 通配路径参数(列表.*.字段)逐元素独立求值
  → 数组元素未配置字段按示例值结构补空串
  → JSON 字符串还原 → 字段类型强转(type_coercer,显式 null 穿透)
  → file 字段剥离 → headers 组装(环境公共头 < 接口模板 < 节点参数)
```

- 解析结果按本节点命名空间注册（完整路径 + 末段别名）；**引用取值失败 = 节点失败并标明引用链**，不静默放行
- 未配置字段按类型发空值占位（string/file → `""`，array → `[]`，其余 → null），请求不缺失字段
- **显式 null**（`constant value=null`）发 JSON null 且穿透类型强转（null 永不做默认值，与「缺失」是两种语义）；UI 提供空串 / NULL 空值语义切换

### 5.9 函数注册表

`app/engine/functions.py`，14 个内置函数（仅由参数来源 func 经 UI 下拉调用，禁止手输表达式）：

`generate_bl_no(prefix)`、`generate_unique_id()`、`generate_invoice_number(prefix)`、`now(format)`、`timestamp(offset秒)`、`timestamp_ms(offset秒)`、`random_int(min,max)`、`random_string(length)`、`uuid()`、`upper(s)`、`lower(s)`、`md5(s)`、`concat(a,b,sep)`、`date_add(base,days,format)`

占位语法 `{{node_id.var_path}}`（`variables.py`，与旧 `${}` 刻意区分：可静态解析依赖）；保存侧 `engine/validation.py` 静态校验：来源合法性、引用节点存在且拓扑在前、悬空变量、依赖环——拒绝保存并定位到具体参数。

### 5.10 变量上下文与提取

参考 `app/engine/context.py`、`variables.py`、`extractor.py`：

- 变量全名 = `命名空间.变量路径`，存储结构 `{ns: {var_path: value}}`，不同命名空间互不覆盖——同名冲突从根上消除
- 写入方仅三类：参数解析结果（节点.参数路径）/ 后置提取 / SQL 参数结果；提取支持**响应 JSONPath** 与**数据库 SQL** 两种 source，SQL 中支持 `{{节点.变量}}` 占位渲染，同一节点内后续规则可引用已提取变量
- 跨用例传值由**跨系统融合用例**承接：多系统接口编排进同一条用例，下游以 `{{节点.变量}}` 引用上游产出（串行链 `__prev__` 相邻传参已废止；配置残留按「引用了不存在的节点」校验拦下）
- 断点续跑 seed（report_context 产出）按原节点命名空间还原前缀步骤产出，下游引用链保持完整

### 5.11 断言引擎

参考 `app/engine/assertion_engine.py`，**18 种断言**：

| 类别 | 断言类型 |
|---|---|
| JSONPath（7） | json_path_equals、json_path_not_equals、json_path_contains、json_path_exists、json_path_not_empty、json_path_match_regex、json_path_type_equals（string/int/bool/array/object/null，float 归 number） |
| HTTP（2） | response_status_equals、response_time_less_than（毫秒） |
| 数据库（6） | db_query_equals、db_query_not_equals、db_query_not_empty、db_query_count_equals、db_query_count_greater_than、db_query_count_less_than |
| 交叉（2） | db_vs_jsonpath_equals、db_vs_jsonpath_not_equals |
| 签名（1） | response_sign_verify（Fastjson2 重建待签串 + RSA2 公钥验签；密钥解析顺序：断言 key > 接口加密配置 > 环境第一对） |

- 按 `type` 路由；未知类型记 unknown_assertion_type 失败，不静默
- **message 留空自动生成默认文案**（「期望 X， 实际 Y」）；**期望值四来源**（constant/func/ref/sql），与入参同一套解析
- DB 系断言支持 retry_count / retry_interval（默认 2 秒，等待走 waits.pause，可被终止打断）；db_vs_jsonpath 系同口径带重试

### 5.12 数据集与执行

- 数据集（DataSet）用例私有 1：N，跨用例复用靠复制；每个数据集 = 各节点入参配置的一套完整取值（DataSetRow 单套语义恒一行，行数据 `{"nodes": {节点ID: {params: {...}}}}`）
- **bound 绑定标志**：用例执行 = 全部 bound 数据集各展开一次（多选）；执行方案成员再按成员级 `dataset_ids` 多选覆盖
- 执行时按行展开，每行生成一个独立 ExecutionSpec、独立 ExecutionRecord、独立状态跟踪；行数据快照进 `record.dataset_row`（不回写不更新）
- 默认数据集初始化（保存用例钩子 `ensure_case_dataset`）：未绑定 → 自动建「默认数据集」并绑定；已绑定 → 仅补画布新增节点的初始参数；初始化失败不阻断保存

### 5.13 并发与共享登录态

**EnvTokenCache 共享登录态**（`services/token_cache.py`）：同一环境共享同一个登录 token，线程安全（`login_shared()` / `refresh_shared()` / `invalidate()`），消除同环境并发登录互踢；TTL = TOKEN_CACHE_TTL_SECONDS（默认 1800 秒），过期视同没有、重新登录（0 不过期）；环境更新/删除时主动清理缓存。并发层级见 5.2 的参数表：进程级（执行主管线程池）→ 单批（方案/批量并发上限）→ 记录级（数据集行展开）。

### 5.14 定时任务调度

参考 `services/scheduler.py`：APScheduler `BackgroundScheduler`，进程内，jobstore 内存；**双源 reload**（用例定时 test_schedules → job `schedule-{id}` + 方案内嵌定时 plan → job `plan-{id}`，共用装载链路、全量重建）；调度模式两档 interval（间隔分钟）/ daily（每日固定时刻），不暴露原生 cron；时区 Asia/Shanghai；**错过不补跑**（misfire_grace_time=60s）；**防重叠三层**（max_instances=1 + coalesce、用例级「未结束执行不发射」检查、发射锁）；未安装 APScheduler 时优雅降级（available=False，功能关闭不报错）；启动时初始化并清理孤儿 job；单 worker 假设（多 worker 默认拒绝启动）。

### 5.15 通知

参考 `services/notifier.py`：**双通道**（企微 webhook + SMTP 邮件）；开关默认值 `enable_on_success` 默认关、`enable_on_failure` 默认开（企微 / 邮件各一份）；**方案聚合一条**（一次方案执行发一条汇总，不逐成员刷屏）；失败区块有预算（1800 字节，最多 5 步 / 3 断言，防超长消息被企微拒收）；续跑、数据驱动批量执行 suppress_notify（不逐条发）。

### 5.16 契约模板与同步

接口字段契约（ApiField）是参数路径的唯一权威，数据集节点参数与它的出入分两类：missing（接口字段无参数覆盖，执行按空值占位发送）/ extra（参数路径不在契约内）。

- **契约模板**（ApiContractTemplate）：接口字段 key 清单的命名视图——api_fields 仍是唯一字段权威，模板只是 key 子集的命名收藏，供画布节点绑定；未绑定 = 隐式全量字段契约
- **同步红线**：非 constant 来源（ref/func/sql）参数一律不动——extra 的动态参数只标注跳过，绝不删除；**同步动作**：missing 补 constant（示例值拆解：object/array 按 JSON 结构拆叶子路径，标量还原原生类型）；extra 仅删 constant 来源
- **触发点两处**（弹窗预览 + 用户许可后同步所有引用数据集）：接口编辑保存后 / 数据集节点保存后；数据集页的手动「添加 body 参数」已封死（参数路径唯一契约源是接口字段，headers 不受约束）
- **执行时只检测不阻断**：DagExecutor 逐节点比对契约，出入聚合进 `record.summary.contract_gaps`；环境配置类型校验同理**先警告不拦截**（警告随 config_warnings 返回，不挡保存）

### 5.17 版本回滚（原地恢复）

回滚把项目的接口、用例、分组恢复成某个版本快照里的样子，做法是**原地恢复**（`crud/versions.py`）：还在的行就地改回快照的内容，id 不变；快照里没有的才删，有而现在没有的才建。快照条目和现有的行先按 id 配对（同一行就是同一个东西，哪怕改过名/编码），配不上的再按业务键配（接口编码、用例名、模板名、节点 id）。

- **为什么原地恢复**：接口/用例的 id 被画布、别的项目的节点、执行记录引用着，换了就对不上——id 不变，数据集、定时任务、方案成员、跨项目绑定、执行记录原地不动；画布节点上记的接口 id 按映射指向恢复后的接口
- 别的项目的用例绑着本项目的接口/模板时照样回滚，只有被绑的东西不在这个版本里（回滚要删掉它）时才拒绝；跨系统节点绑的对方接口、对方模板原样保留
- 接口编码全局唯一：配上的行要先挪到临时编码、再建新的接口，最后一起改回原编码
- **开始之前先拒绝三种情况**、什么都不动：别的项目的用例绑着版本里没有的接口/模板、本项目还有执行没结束、快照里的接口编码被别的项目占用
- **「回滚前自动快照」和恢复在同一笔事务里**——回滚错了能立刻回回去
- 版本之后新增的用例被移除时，连同它的数据集、定时任务、方案成员、执行记录一起删（范围同手动删用例）；有定时任务被删时路由才整体重载调度器（重载会让全系统的间隔计时重新开始）
- 连环回滚（用快照 A 回滚出的库再回滚快照 B）幂等；规则在 `tests/test_rollback_restore.py`、`tests/test_rollback_safety.py` 里逐条验证

### 5.18 接口导入

| 来源 | 实现 | 规则 |
|---|---|---|
| OpenAPI/Swagger | `services/spec_parser.py` | 跳过 header 参数（由环境配置管理）、query/path/cookie 需默认值才导入、body 字段全量导入 |
| cURL 命令 | `engine/curl_parser.py` | import-curl 有预览与导入两步 |
| HAR 录制 | `engine/har_parser.py` | 浏览器录制导入；import-har 有预览与导入两步 |
| JSON/表单串粘贴 | 前端 utils/importPayload 三格式识别 + `ImportJsonDialog` | 接口编辑页直接粘贴 |

用例导入（`POST /api/testcases/import`，case_import_service）为整批事务；接口/用例导出支持 JSON、Excel、OpenAPI（接口）。

---

## 6. 数据模型

### 6.1 实体关系图（26 个实体）

```mermaid
erDiagram
    User ||--o{ Project : "创建/归属(owner_id)"
    User ||--o{ OperationLog : 操作
    Project ||--o{ Environment : has
    Project ||--o{ ApiGroup : has
    Project ||--o{ CaseGroup : has
    Project ||--o{ TestCase : has
    Project ||--o{ ProjectVersion : has
    Project ||--o{ FieldDictionary : has
    Project ||--o{ FileCategory : has
    Project ||--o{ ApiKey : has

    ApiGroup ||--o{ ApiDefinition : contains
    ApiDefinition ||--o{ ApiField : has
    ApiDefinition ||--o{ ApiContractTemplate : has

    CaseGroup ||--o{ TestCase : contains
    TestCase ||--o{ CaseGroupOverride : "非原生项目分组覆写"
    TestCase ||--o{ CaseProjectEnv : "非原生项目环境绑定"
    TestCase ||--o{ CaseNodeConfig : has
    TestCase ||--o{ DataSet : binds
    TestCase ||--o{ TestSchedule : has
    TestCase ||--o{ ExecutionPlanItem : references
    TestCase ||--o{ ExecutionRecord : produces

    DataSet ||--o{ DataSetRow : has
    CaseNodeConfig }o--|| ApiDefinition : references
    CaseNodeConfig }o--o| ApiContractTemplate : contract_template_id
    CaseNodeConfig }o--o| Environment : "节点级环境绑定"

    ExecutionPlan ||--o{ ExecutionPlanItem : has
    ExecutionRecord ||--o{ StepRecord : has
    StepRecord ||--o{ AssertionRecord : has
    FileCategory ||--o{ TestFile : contains
```

### 6.2 实体清单

参考 `app/models.py`（26 个实体，按域分组）：

| 域 | 实体 | 职责 |
|---|---|---|
| 用户与项目 | `User` | 用户、登录安全（must_change_password、token_version）、头像 |
| | `Project` | 项目；`owner_id` 归属（迁移 e1f2a3b4c5d6，归属为空看 created_by） |
| | `Environment` | 环境配置：db/login/notify/headers/cipher 五个 JSON 列（承载凭证）、默认环境、排序 |
| | `ProjectVersion` | 项目版本快照：回滚为原地恢复（见 5.17） |
| | `OperationLog` | 操作日志审计（全局） |
| 接口契约 | `ApiGroup` / `ApiDefinition` / `ApiField` | 接口分组、接口定义（含接口级加密配置）、请求字段（唯一契约权威） |
| | `ApiContractTemplate` | 契约模板：字段 key 子集的命名收藏（api_id + name + field_keys） |
| 用例编排 | `CaseGroup` / `TestCase` | 用例分组（多级）、用例（dag_config、严格绑定执行环境 env_id；case_type 恒 normal，套件概念已收口到方案） |
| | `CaseGroupOverride` | 跨系统用例「按项目分组」覆写（case_id + project_id 唯一） |
| | `CaseProjectEnv` | 跨系统用例「按项目环境绑定」（解析优先级：节点显式绑定 > 本表 > 项目默认） |
| | `CaseNodeConfig` | 节点结构配置：api_id、后置提取、断言、节点等待、契约模板绑定、节点级环境绑定 |
| 数据 | `DataSet` / `DataSetRow` | 数据集（用例私有，bound 多选绑定；行数据 = 各节点四来源入参配置） |
| 执行 | `ExecutionRecord` | 执行记录：status、trigger_type（manual/schedule/plan/plan_schedule）、summary、数据行快照、plan_id / plan_run_id 溯源、orchestration_fingerprint 续跑指纹 |
| | `StepRecord` | 步骤快照：实际请求头（EncryptedJSON 加密）、请求/响应体、耗时、重试历史、密文快照、resumed / replay_passed_at 标记 |
| | `AssertionRecord` | 断言结果 |
| 方案与调度 | `ExecutionPlan` / `ExecutionPlanItem` | 执行方案（并行组合、concurrency、内嵌定时）、方案成员（可跨项目、dataset_ids 多选、run_count） |
| | `TestSchedule` | 用例定时任务（interval/daily 两档） |
| 文件与字典 | `FileCategory` / `TestFile` | 文件分类（多级树）、文件记录（sha256 内容去重、ref_count 引用计数） |
| | `FieldDictionary` | 字段英文名 → 中文含义的显示映射 |
| 密钥 | `ApiKey` | 项目 API 密钥：只存 sha256（key_hash），明文创建时返回一次；密钥身份 = 创建人 |

### 6.3 审计字段的真实覆盖面

**不是所有实体**都带审计字段，分两层：

- **库列层**：12 个模型带审计列，分三档——6 个带全部四列（`created_at / created_by / updated_at / updated_by`）：TestCase、DataSet、FieldDictionary、TestFile、ExecutionPlan、TestSchedule；User、Project、Environment、ApiDefinition 没有 updated_at，只有 created_at/created_by/updated_by；FileCategory 只有 created_at/created_by；执行记录（ExecutionRecord）以 `created_by` 记执行人
- **响应层**：`schemas.py` 的 `AuditMixin`（补 created_by_name 等展示名）只混入 6 个响应模型——ProjectOut、EnvironmentOut、FieldDictionaryOut、FileCategoryOut、FileOut、DataSetOut

---

## 7. 配置与部署

### 7.1 环境变量（28 个）

全部只在 `app/core/settings.py` 读取；`.env.example` 同名对账（tests/test_settings.py 守）。部署脚本每次重写 `.env`，漏配的可选项会被抹掉——新增配置要同步 `.gitlab-ci.yml` 的 OPTIONAL_ENV_KEYS（20 个）。

| 变量 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `JWT_SECRET_KEY` | 是 | — | JWT 签名密钥，未设启动失败 |
| `DB_PASSWORD` | 是 | — | MySQL 密码，未设启动失败 |
| `DB_HOST` | 否 | 127.0.0.1 | MySQL 主机 |
| `DB_PORT` | 否 | 3306 | MySQL 端口 |
| `DB_USER` | 否 | root | MySQL 用户名 |
| `DB_NAME` | 否 | fin_api_test | 数据库名 |
| `DB_SSL` | 否 | false | 系统 CA 校验的 TLS 连接（TiDB Cloud 等 TLS-only 库设 true） |
| `CORS_ORIGINS` | 否 | http://localhost:5173 | 允许的前端来源，逗号分隔 |
| `DOCS_ENABLED` | 否 | false | 是否开放 /docs 与 /openapi.json（免登录可达） |
| `WEB_CONCURRENCY` | 否 | 1 | worker 数；调度器/启动对账/执行主管都假设单进程 |
| `ADMIN_INITIAL_PASSWORD` | 否 | 未设则随机生成打印一次 | 初始管理员口令（仅库中无用户时生效） |
| `REGISTER_ENABLED` | 否 | false | 是否开放自助注册 |
| `UPLOAD_ROOT` | 否 | uploads | 上传根目录 |
| `MAX_UPLOAD_SIZE_MB` | 否 | 50 | 单个上传文件上限（请求体整体 = 此值 + 1MB） |
| `TOKEN_CACHE_TTL_SECONDS` | 否 | 1800 | 环境共享登录态存活秒数；0 不过期 |
| `LOG_FORMAT` | 否 | text | 日志格式 text / json |
| `LOG_LEVEL` | 否 | INFO | 应用日志级别 |
| `LOG_HTTP_TRAFFIC` | 否 | false | 是否记录被测系统出站请求/响应（默认不记，含业务数据） |
| `EXECUTION_SUPERVISOR` | 否 | true | 执行是否交执行主管；false 退回每批一个线程池（仅退路） |
| `MAX_CONCURRENT_EXECUTIONS` | 否 | 8 | 进程同时执行用例数上限，多出排队 |
| `MAX_EXECUTION_QUEUE` | 否 | 200 | 等待队列长度，放不下提交 429；0 不排队 |
| `EXECUTION_MAX_CONCURRENCY` | 否 | 16 | 单批执行允许配置的并发数上限 |
| `EXECUTION_MAX_RUN_COUNT` | 否 | 9999 | 单个用例一次执行的次数上限 |
| `SHUTDOWN_GRACE_SECONDS` | 否 | 30 | 停机等在途执行的秒数，到点标 interrupted |
| `ALLOW_MULTI_WORKER_UNSAFE` | 否 | false | 多 worker 时仍启动（调度器/对账/主管都假设单进程，自担） |
| `OUTBOUND_ALLOWED_TARGETS` | 否 | 空 | 出站白名单（网段或域名，逗号分隔）；配了只连名单内，公开实例应配置 |
| `OUTBOUND_ALLOW_LOOPBACK` | 否 | false | 放开环回地址（被测服务同机部署用；云元数据仍拒绝） |
| `SECRETS_KEY` | 否 | 空 | 密钥落库加密口令（AES-GCM，≥16 字符）；不配则明文落库 |

启动校验（problems()）：JWT / DB_PASSWORD 必填；多 worker（WEB_CONCURRENCY>1）默认拒绝启动，除非 ALLOW_MULTI_WORKER_UNSAFE。

### 7.2 数据库连接

参考 `app/database.py`：驱动 `mysql+pymysql`（charset=utf8mb4）；连接池 `pool_pre_ping=True`、`pool_recycle=3600`；`DB_SSL=true` 时启用系统 CA 校验；测试环境用内存 SQLite（conftest 的 app_client，真实应用 + 建表），不依赖本机 MySQL。

### 7.3 应用启动与停机流程

参考 `app/main.py`（lifespan + on_startup）：

```mermaid
flowchart TB
    LOAD[load_dotenv(.env)] --> LOG[setup_logging 统一日志出口]
    LOG --> CHECK[settings.problems() 启动校验]
    CHECK --> DBINIT[init_db 建表/迁移<br/>失败即启动中断]
    DBINIT --> SCHEMA[check_schema 结构对账<br/>缺表缺列只警告,/api/health 可见]
    SCHEMA --> ADMIN[初始管理员<br/>ADMIN_INITIAL_PASSWORD 或随机生成打印一次]
    ADMIN --> SECRETS[解不开的密钥逐环境自查报告]
    SECRETS --> CLEAN[清理 30 天前执行记录]
    CLEAN --> RECONCILE[启动对账(单 worker)<br/>残留 queued/running 补算进度后收尾 interrupted]
    RECONCILE --> SCHED[启动 APScheduler] --> READY([服务就绪])
    READY --> STOP([停机信号]) --> GRACE[等在途执行最多 30s<br/>到点标 interrupted] --> HALT[停调度器、收尾]
```

- 前端静态托管：`platform/frontend/dist/index.html` 存在时同源托管 SPA（SPA fallback）；根路由不进 OpenAPI（避免「本机有没有 dist」影响导出产物）
- 请求上下文：RequestContextMiddleware 给每个请求发 `X-Request-ID`（取请求头或生成），进响应头与日志 contextvar；BodySizeLimit 中间件限请求体

### 7.4 CI/CD 流水线

**GitLab CI**（`.gitlab-ci.yml`，仅 main）：五个 stage：`lint → build → deploy → notify → audit`，共 9 个 job。

| stage | job | 内容 |
|---|---|---|
| lint | backend-lint | ruff --select F + scripts/check_lock.py（锁文件体检） |
| lint | backend-check | 锁文件安装 + mypy + pytest 全量 + coverage（整体 93% / 路由层 99% 门槛）+ export_openapi --check（openapi.json 漂移即失败） |
| lint | frontend-lint | vue-tsc + check:api（前端类型与 openapi.json 对账）+ vitest |
| build | frontend-build | 前端构建产物 |
| deploy | deploy | 本地准备 .env / 产物上传 → 远端 git reset → 解压 dist → pip --require-hashes（失败降级警告）→ alembic upgrade head（失败降级警告）→ trap EXIT 重启 + 健康检查 30s |
| notify | notify-success / notify-failure | 企微通知部署结果 |
| audit | backend-audit / frontend-audit | 安全审计（allow_failure） |

部署注意：`.env` 每次部署重写（可选项只配在服务器上会被抹掉）；`SECRETS_KEY` 未配时保留服务器现值。

**GitHub Actions**（`.github/workflows/ci.yml`，master），7 个 job：backend-lint、backend-test、backend-mypy、backend-audit（continue-on-error）、frontend-check、frontend-test、frontend-audit（continue-on-error）。

**pre-commit**（`.pre-commit-config.yaml`，**12 个钩子全部 blocking**）：trailing-whitespace、end-of-file-fixer、check-yaml、check-json、check-merge-conflict、check-added-large-files（500KB）、ruff（--select F）、backend-mypy（scripts/backend_typecheck.py）、frontend-typecheck（vue-tsc）、frontend-vitest、frontend-api-drift（check-api-gen.mjs）、secrets-guard（已知泄漏凭据指纹扫描）。

**scripts/** 仓库级脚本：backend_typecheck.py、check_lock.py、encrypt_secrets.py（密钥存量转换，支持试运行/--check/备份/加密/解密/恢复）、export_openapi.py、frontend_test.py、frontend_typecheck.py、secrets_guard.py、ui_smoke.py；check:api 在 platform/frontend/package.json。

### 7.5 部署形态

- **常规**：GitLab CI deploy 到自建服务器（systemd），见 7.4
- **容器**：`platform/Dockerfile` 多阶段构建——node：22-alpine 构建前端 → Python 运行后端；前端 dist 嵌入后端镜像同源托管
- **云（可选）**：`render.yaml` Render Blueprint——健康检查 `/api/health`、FORWARDED_ALLOW_IPS 只信私有网段（限速按来源地址，代理不在同机时必须配）、TiDB Serverless 需 DB_SSL=true

---

## 8. 安全设计

### 8.1 认证与令牌

参考 `app/auth.py`：

- 密码哈希：`pbkdf2_hmac("sha256")` + 随机 salt；强度 8-64 字符、必须同时含字母和数字
- Token：自定义 HMAC-SHA256 签名，含 `exp`（7 天）与签发时的**令牌版本 `ver`**。签发只走 `auth.create_token(user)`；改密码 / 重置密码 / 改角色时账号的 `token_version` 加一（`crud/users._retire_tokens`），此前签发的令牌立刻失效（校验在 get_current_user）；改密响应带新 token，用户无感
- **API 密钥双通道**：`X-API-Key` 头或 `Bearer fin_*`；明文不落库（库存 sha256），创建时明文只返回一次；密钥身份 = 创建人身份（member 建的 key 只有 member 权限）
- 匿名面：仅 /api/health、login、register；docs 三件套默认关闭
- 强制改密期：must_change_password 只豁免 login / me / change-password / avatar*，其余 403 + `X-Fin-Auth-Reason: password_change_required`（后端强制，不只靠前端）
- 自助改密验当前密码：拿走会话的人改不了密码，占不了账号

### 8.2 登录限速

参考 `core/login_throttle.py`：

- 两个窗口，只算最近 15 分钟内的失败：同一个「账号 + 来源地址」失败 5 次 → 这个地址暂时登不了这个账号（403）；同一个来源地址失败 10 次 → 这个地址暂时登不了任何账号（429）。提示和 `Retry-After` 带还要等多久
- **顺序是关键**：请求进来先 `throttle.admit(...)` 记一笔再验密码，验对了 `cancel` 撤掉——查和记在同一把锁里。写成「先查限速 → 验密码 → 记一笔」的话，并发的一批请求全都先过查这一关，一波能验几十次密码
- **不锁账号**：别的地址照常能登，别人连错多少次都锁不到管理员；只算窗口内的失败，过窗自动恢复；登录失败不写库（users 的 failed_count / locked_until 已废弃不读写）
- 统一提示「用户名或密码错误」，不存在的账号也走一遍同样的密码计算，响应时间分不出来；账号名归一（大小写/全角/重音）；进程内存态；login 与 change-password 同一本账
- 反向代理后限速按来源地址取值受 FORWARDED_ALLOW_IPS 控制（见 7.5）

### 8.3 权限（项目归属）

迁移 `e1f2a3b4c5d6` 给 projects 加 `owner_id`（当前 head）：

- 归属：`auth.project_owner_id = owner_id or created_by`；存量项目在迁移里回填（创建人还在的归创建人，其余归第一个管理员）
- **判断只走 `auth.can_manage_project` / `require_project_manager`**（admin 或 owner；归属为空看创建人），不各写一份 `role == "admin"`；403 文案「只有管理员或项目的创建人能{action}」
- 适用：删除项目/环境、管理项目 API 密钥、清理项目执行记录——「会伤到整个项目」的操作都接在这两个函数上
- 归属移交：`PUT /api/projects/{id}` 带 owner_id 仅管理员；删除建过项目的成员时，他的项目移交操作的管理员
- 前端同口径：`utils/permissions.ts` 的同名函数决定给不给入口
- 按项目隔离成员（非成员看不到项目）是第二档，团队需要时再做

### 8.4 被测系统的密钥安全

参考 `core/secret_fields.py`、`core/encrypted_json.py`、`core/secret_box.py`：

- **一份规则两处用**：哪些键算密钥只在 secret_fields.py 定义，下发脱敏与落库加密共用，两边不走样。键名正则：db_config 匹配 `pass|pwd`；login_config 顶层匹配 `pass|pwd|secret|credential|private[_-]?key|access[_-]?key|api[_-]?key`（login_body 内再加 token）；notify_config 顶层匹配 `webhook|pass|pwd|secret|credential|token|auth[_-]?code`（email 内再加 key）；headers 匹配 `auth|cookie|token|secret|credential|sign|key`；cipher_config 只遮 key_pairs[].private_key
- **承载凭证的列用 EncryptedJSON**：环境的五个配置列（db_config / login_config / notify_config / common_headers / cipher_config）+ 步骤记录的 request_headers；写库时把密钥值 AES-GCM 加密（密文对象 `{"enc":"v1","n":…,"c":…}`，数字、布尔写法的密钥也加密，解出来还是原类型），读出来解开
- **SECRETS_KEY 不配即关**：加密关闭、明文落库，启动时打警告；配了要保管好——丢了或换了，库里已加密的密钥解不开；解不开时原样交回（仍是密文）并记错误日志，下发仍是 ******，启动逐环境自查列出受影响的
- **下发脱敏约定**：密钥下发统一 ******；空值 / 0 / False 算「没配」不遮；保存时 `******` 表示不变
- 存量明文照样读得出，谁下次保存这条环境时自动变密文；`scripts/encrypt_secrets.py` 可一次性全转（试运行 / 备份 / 解密 / 从备份恢复）
- 「测试登录」（POST /api/environments/{id}/test-login）只回一句结论，不回显被测系统的 token 或 Cookie 值

### 8.5 出站访问策略

参考 `core/outbound.py`——平台本质上是带完整回显的出站探针，拿到账号的人可以拿它去探内网、读云元数据服务：

- **默认拒绝**：环回 127/8、::1；未指定 0.0.0.0/8、::/128；链路本地 169.254/16、fe80::/10（云元数据 169.254.169.254 在这里）；阿里云元数据 100.100.100.200；AWS IPv6 元数据 fd00:ec2::254。**内网与公网放行**
- 可选白名单 `OUTBOUND_ALLOWED_TARGETS`（网段或域名）：配了之后只连名单内目标，公开实例应配置；`OUTBOUND_ALLOW_LOOPBACK` 放开环回（被测服务同机部署），云元数据不在放开范围
- **域名先解析再判**：解析出的地址里有一个不该去就不去；解析不了的域名交给连接自己去报错
- **四个出口**全挂在策略上：HTTP 会话传输层（core/http_client.py 的 guarded_session，重定向之后每一跳都查）、数据库连接（core/db_client.py）、企微机器人（core/wecom.py）、邮件 SMTP。新加出口必须先过策略，不直接 requests.get / 建连接
- 边界：发出请求前按解析结果判断，连接时还会再解析一次——DNS 重绑定挡不住，要把连接钉在第一次解析出的地址上才行；公开实例靠网络隔离补这一环

### 8.6 文件上传加固

参考 `core/body_limit.py` 与 `services/file_helpers.py`：

- **请求体上限**：整个请求体边读边数字节，超过「单个文件上限 + 1MB」立刻停、回 413——表单解析在路由之前，不限的话一个大请求就能打满内存/磁盘
- **类型只按扩展名定**（file_helpers.content_type_for），不信客户端声明的 Content-Type；**拒收网页类扩展名**：.html / .htm / .xhtml / .shtml / .svg / .svgz / .mht / .mhtml（能在浏览器里执行脚本）
- **预览口径**：只有位图图片（jpeg/png/gif/webp/bmp）和 PDF；其余按二进制流（octet-stream）只能下载；下载与预览响应带 `nosniff`
- **内容寻址去重**：物理文件按内容全局共用 `uploads/files/{sha256 前两位}/{sha256}`；边读边算哈希、边读边写临时文件再原子替换，不把整个文件读进内存，写一半失败不留半截文件
- **引用计数语义**：记录按「项目 + 内容」一条——同项目重复上传同内容不新建记录、ref_count+1；不同项目各有各的记录。删除删的是一份引用：ref_count>1 只减计数；最后一份删记录；物理文件全库无记录指向才删。批量删除整批一个事务；删除分类时子分类连带，分类里还有文件则拒绝

### 8.7 日志与审计纪律

- 统一走 `logging`，每个模块一个 logger，禁止 `print`；格式 text / json 可配
- **出站请求 / 响应体默认不进日志**（LOG_HTTP_TRAFFIC=false，里面有被测系统的口令和业务数据）；业务库 SQL 不进日志；其他模块不重复记这些内容
- 日志里的凭证统一脱敏（logging.py 的 RedactingFilter）；X-Request-ID 串起一个请求的全部日志
- 对外错误是 `{code, detail}`，`detail` 永远是一句给用户看的话；不把异常原文、SQL、堆栈回给前端
- 审计字段覆盖面见 6.3（12 个模型带审计列，6 个响应模型混 AuditMixin）；`routers/operation_logs.py` 提供操作日志查询与清理（均仅管理员）；执行记录追踪执行人

---

## 9. 设计决策与非功能性约束

### 9.1 架构红线（测试守着，违反即失败）

| 红线 | 守护 |
|---|---|
| 依赖方向 routers→services→crud→models；core 不依赖业务；engine 不反向依赖 services/crud | tests/test_architecture.py（违规按文件登记基线，只许减少） |
| 执行线程只在执行主管（别处不建线程池） | tests/test_architecture.py |
| 引擎不 import sqlalchemy/模型/会话工厂/运行时；dag_executor 里出现配置表的模型即报错 | tests/test_architecture.py |
| 环境变量只在 settings.py 读，与 .env.example 对账 | tests/test_settings.py |
| 迁移能把上一版本库升到最新且与模型一致 | tests/test_migrations.py |
| 路由层覆盖率 ≥99%，整体 ≥93%，只升不降 | CI coverage 门槛 |
| openapi.json / api.gen.ts 与代码一致，一起提交 | export_openapi --check + check:api |
| 密钥规则单点（core/secret_fields.py），下发脱敏与落库加密共用 | 代码约定 |
| 出站只走四个出口，新出口先过策略 | core/outbound.py |
| 测试不留还在跑的线程（自起线程须声明 own_threads 夹具） | conftest 线程守卫 |

### 9.2 关键设计取舍（为什么这么设计）

| 决策 | 为什么 |
|---|---|
| **快照读配置，不在执行期查库** | 一条执行跑几分钟，期间配置可能被改。读齐成快照，执行期一致性问题就不存在——不靠锁、不靠事务隔离级别；代价是配置变更只对下一条执行生效（文件中心记录例外，因为文件内容必须发请求时取） |
| **引擎不认识数据库** | engine 只做计算，依赖方向干净、可以纯函数级测试；落库与终止检查经注入的 ExecutionIO 出口，测试里换成替身即可，不用连库 |
| **每动作一个短会话** | 一条执行从头到尾占一个会话的话，连接池被长事务占满、崩一段全丢；短会话把每步落库变成独立小事务，崩了不影响已落库部分 |
| **状态流转用带条件 UPDATE** | 只改「状态还是 X」的行：并发终止/收尾/中断互不覆盖，改 0 行就知道记录已被别人处理 |
| **提交整批事务** | 批量/方案一次生成几十上百条记录；建一半失败会留下孤儿记录，续跑、报告、清理都被它干扰——要么全建要么全不建 |
| **有界线程池 + 队列（429 反压）** | 线程总数有上限，绕过主管起线程就不受管；队列满直接 429 让调用方退避，而不是无限堆积拖垮进程 |
| **落库上限 + 截断标记** | 大响应体写库会撑爆行与连接；截断处留 `__truncated__` 顶层标记，被截的值禁止重放/进续跑上下文——半截数据会得出错误结论 |
| **引用计数按「项目 + 内容」** | 物理文件按内容全局共用省空间；但删除权限与可见性按项目隔离，所以记录按项目各一份，计数归零才删物理文件 |
| **版本回滚原地恢复** | 接口/用例 id 被画布、跨项目节点、执行记录引用着，删了重建 id 全变、引用全断；原地恢复保 id 稳定，三道前置检查拦住会造成悬空引用的回滚，回滚前自动快照同事务保证可逆 |
| **环境配置类型校验先警告不拦截** | 校验规则可能误伤存量合法配置；警告随 config_warnings 返回，用户自行决定，不挡保存 |
| **登录限速先 admit 后验证** | 「先查后记」在并发下全部先过查这一关，限速形同虚设；先记账再撤，窗口计数在锁内原子完成 |
| **令牌版本作废** | 改密/重置/改角色后旧会话必须失效；版本号随 token 签发，校验一次比对即可，不用维护黑名单 |
| **密钥规则单点（secret_fields.py）** | 下发脱敏和落库加密各自维护一份键名清单必然走样；单点规则挂在列类型上，读写这些列的代码不用改 |
| **四来源参数模型** | 旧「三层取值优先级 + ${} 表达式」不可静态解析依赖、迁移扫不准；四来源结构化携带（node_id/var_path），保存时能完整校验悬空引用与依赖环 |
| **APScheduler 单进程 + 多 worker 拒绝启动** | 进程内调度器最简单可靠；多 worker 会重复触发定时、把别的进程在跑的执行标中断——宁可拒绝启动也不留隐患（ALLOW_MULTI_WORKER_UNSAFE 显式兜底） |

### 9.3 非功能性约束

| 约束 | 说明 |
|---|---|
| MySQL only | 业务库 MySQL（PyMySQL，utf8mb4，pool_pre_ping/pool_recycle）；测试环境内存 SQLite |
| HTTP 超时 | 会话请求显式超时（按调用点 10–20 秒），不无限等 |
| 路由鉴权 | 业务路由 HMAC token（7 天，令牌版本作废）或 API 密钥；匿名面固定三家 |
| 前端轮询 | 2s 一次，最长约 10 分钟（maxPolls=300）——实现简单、与 HTTP 鉴权/代理兼容，实时性略低但内部系统可接受 |
| 密码强度 | 8-64 字符，字母+数字 |
| 环境变量加载 | python-dotenv 在 settings.py 顶部读；测试用 PYTHON_DOTENV_DISABLED 关闭 |
| OpenAPI 导入 | 跳过 header 参数（由环境配置管理）；query/path/cookie 需默认值才导入 |
| 部署 | 部署每次重写 .env（OPTIONAL_ENV_KEYS 对账）；迁移失败降级警告 + 健康检查兜底 |

---

## 附录：关键文件索引

| 类别 | 文件 |
|---|---|
| 后端入口 | `platform/backend/app/main.py` |
| 配置 | `platform/backend/app/core/settings.py`、`platform/backend/.env.example` |
| 数据模型 | `platform/backend/app/models.py`、`platform/backend/app/schemas.py` |
| 认证与权限 | `platform/backend/app/auth.py`、`platform/backend/app/crud/users.py` |
| 架构守卫 | `platform/backend/tests/test_architecture.py`、`tests/test_settings.py`、`tests/test_migrations.py` |
| 执行提交 | `platform/backend/app/services/execution_launcher.py` |
| 执行主管 | `platform/backend/app/runtime/supervisor.py`、`runtime/launch.py` |
| 执行运行时 | `platform/backend/app/runtime/execution.py`、`runtime/snapshot.py`、`runtime/persistence.py` |
| DAG 引擎 | `platform/backend/app/engine/dag_executor.py`、`engine/snapshot.py`、`engine/prepare_request.py`、`engine/param_resolver.py` |
| 断言 | `platform/backend/app/engine/assertion_engine.py` |
| 重放/续跑 | `platform/backend/app/services/replay_service.py`、`engine/orchestration.py`、`engine/report_context.py` |
| 版本回滚 | `platform/backend/app/crud/versions.py` |
| 调度与通知 | `platform/backend/app/services/scheduler.py`、`services/notifier.py` |
| 出站与密钥 | `platform/backend/app/core/outbound.py`、`core/http_client.py`、`core/secret_fields.py`、`core/encrypted_json.py`、`core/secret_box.py` |
| 登录限速与上传 | `platform/backend/app/core/login_throttle.py`、`core/body_limit.py`、`services/file_helpers.py` |
| API 契约 | `platform/backend/openapi.json`（导出产物）→ `platform/frontend/src/types/api.gen.ts`（`npm run gen:api`） |
| 前端入口 | `platform/frontend/src/main.ts`、`router/index.ts`、`stores/index.ts`、`stores/tabs.ts` |
| DAG 画布 | `platform/frontend/src/components/DagCanvas.vue`、`views/CaseDesigner.vue` |
| CI/CD | `.gitlab-ci.yml`、`.github/workflows/ci.yml`、`.pre-commit-config.yaml`、`scripts/` |
| 容器与云 | `platform/Dockerfile`、`render.yaml` |
