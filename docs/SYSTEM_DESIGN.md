# 系统设计文档

> **2026-12 起本文部分过时**：平台部分与现状有出入（断言清单、端点数、模块划分）。整体重写已列入计划，在那之前以代码为准。

> **文档版本**:v1.3
> **更新日期**:2026-12-10
> **适用代码**:fin-api-test
> **维护说明**:本文档与代码实现同步,架构变更需同步更新本文档。差异以代码为准。

---

## 目录

1. [概述](#1-概述)
2. [整体架构](#2-整体架构)
3. [测试平台 - 后端](#3-测试平台---后端)
4. [测试平台 - 前端](#4-测试平台---前端)
5. [核心机制](#5-核心机制)
6. [数据模型](#6-数据模型)
7. [配置与部署](#7-配置与部署)
8. [安全设计](#8-安全设计)
9. [设计决策与非功能性约束](#9-设计决策与非功能性约束)

---

## 1. 概述

### 1.1 项目定位

fin-api-test 是一个 **API 接口自动化测试平台**,面向接口回归测试、数据驱动测试、流程编排测试场景,提供从接口定义、用例编排、数据集管理、定时调度、执行追踪到报告导出的端到端能力。

### 1.2 设计思路

平台围绕一组彼此对应的概念来组织:接口定义(方法、路径、字段表)、数据访问(SQL 取值、数据库断言)、步骤(一个节点:绑定接口 + 入参 + 后置提取 + 断言)、流程(用例的 DAG 编排,连线就是执行顺序)、用例、数据(数据集按行承载各节点的入参)。数据库模型按这组概念组织,页面上看到的和库里存的是同一套东西。

### 1.3 适用读者

- 后端/前端开发者:理解分层、模块边界、核心机制
- 测试工程师:理解用例编排、执行链路、变量与断言
- 运维:理解部署架构、配置项、CI/CD 流水线

---

## 2. 整体架构

### 2.1 架构总览

```mermaid
flowchart TB
    subgraph Repo["fin-api-test 仓库"]
        subgraph PlatformLayer["测试平台层(platform/)"]
            subgraph Frontend["前端 Vue3+TS"]
                VIEWS[views 20 页面]
                COMP[components 30 组件]
                STORES[stores Pinia]
                COMP2[composables 11]
            end
            subgraph Backend["后端 FastAPI"]
                ROUTERS[routers 16 路由]
                SERVICES[services 16 服务]
                CRUD[crud 数据访问]
                ENGINE[engine 19 引擎]
                MODELS[models 数据模型]
                SCHED[APScheduler 调度]
            end
            DB[(MySQL 数据库)]
        end
    end

    Frontend <-->|REST API| ROUTERS
    ROUTERS --> SERVICES
    SERVICES --> CRUD
    SERVICES --> ENGINE
    CRUD --> MODELS
    MODELS --> DB
    ENGINE --> SERVICES
    SCHED --> SERVICES
```

### 2.2 技术栈

| 层 | 技术选型 |
|---|---|
| 后端框架 | FastAPI + Uvicorn |
| ORM | SQLAlchemy + Alembic(29 个迁移版本) |
| 数据库 | MySQL(PyMySQL 驱动,charset=utf8mb4,连接池) |
| 数据校验 | Pydantic |
| 调度 | APScheduler(BackgroundScheduler) |
| HTTP 客户端 | requests(15s 超时,finally 关闭会话) |
| 认证 | HMAC-SHA256 自签名 token(7 天有效期) |
| 前端框架 | Vue 3 Composition API + `<script setup>` |
| 状态管理 | Pinia |
| UI 库 | Element Plus |
| DAG 可视化 | @vue-flow/core(VueFlow) |
| 构建工具 | Vite |
| 类型检查 | TypeScript 严格模式 + vue-tsc |
| Lint | ruff(后端)、vue-tsc(前端) |
| CI/CD | GitHub Actions + GitLab CI、pre-commit |
| 容器化 | Docker(Python 3.12 slim + Node 构建) |
| 部署 | Render 云 / systemd 自建 |

---

## 3. 测试平台 - 后端

后端位于 `platform/backend/app/`,采用经典四层分层架构。

### 3.1 分层架构

```mermaid
flowchart TB
    ROUTERS[routers 路由层<br/>16 个路由模块] --> SERVICES[services 服务层<br/>16 个服务模块]
    SERVICES --> CRUD[crud 数据访问层<br/>8 个模块]
    SERVICES --> ENGINE[engine 引擎层<br/>20 个模块]
    CRUD --> MODELS[(models.py<br/>数据模型)]
    ENGINE --> SERVICES
```

**层间依赖规则**:
- 路由层只依赖服务层,不直接访问数据库
- 服务层编排 crud 与 engine,封装业务逻辑
- 数据访问层只做单表 CRUD,不含业务规则
- 引擎层是无状态算法模块,被服务层调用

### 3.2 路由层(routers/)

16 个路由模块,统一在 [main.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/main.py) 注册:

| 模块 | 路径前缀 | 职责 |
|---|---|---|
| `auth.py` | `/api/auth` | 登录、登出、改密、当前用户 |
| `users.py` | `/api/users` | 用户 CRUD、头像、重置密码 |
| `projects.py` | `/api/projects` | 项目 CRUD、项目切换 |
| `environments.py` | `/api/environments` | 环境 CRUD、连接测试、token 缓存清理 |
| `apis.py` | `/api/apis` | 接口定义 CRUD、分组、批量移动、复制、导出 |
| `testcases.py` | `/api/testcases` | 用例 CRUD、组合合并/事务拆分、数据集绑定、定时任务清理 |
| `plans.py` | `/api/plans` | 执行方案 CRUD、成员排序/数据集换绑、一键执行(2026-10-28 套件收口承接) |
| `datasets.py` | `/api/datasets` | 数据集 CRUD、行级管理、Excel/CSV 导入导出、合并预览 |
| `executions.py` | `/api/executions` | 单用例执行、批量执行、执行详情查询 |
| `schedules.py` | `/api/schedules` | 定时任务 CRUD、立即执行 |
| `home.py` | `/api`(home) | 首页统计聚合 |
| `reports.py` | `/api/reports` | 报告查询、CSV/HTML 导出 |
| `versions.py` | `/api/versions` | 项目版本快照、对比、回滚 |
| `field_dictionaries.py` | `/api/field-dictionaries` | 字段字典管理 |
| `files.py` | `/api/files` | 文件上传下载中心、批量删除(记录按「项目 + 内容」各一条,删除按引用计数;物理文件按内容全局共用,全库没有记录指向它时才删;类型按扩展名定,网页 / SVG 不收) |
| `operation_logs.py` | `/api/operation-logs` | 操作日志审计 |

### 3.3 引擎层(engine/)

20 个模块,是平台的核心。只做计算:不认识数据库会话(配置读快照,落库经注入的出口),和数据库打交道的编排在 `runtime/`:

| 模块 | 职责 |
|---|---|
| [dag_executor.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/dag_executor.py) | DAG 执行主流程:拓扑排序、逐节点执行(配置读执行快照,文件中心的记录除外)、统计;返回 ExecutionOutcome,写记录和通知不在这里 |
| [snapshot.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/snapshot.py) | 执行快照:开跑前把用例、节点配置、接口定义、环境、契约模板读成不再变化的纯数据;引擎只读它,不持有 ORM 对象 |
| [topo.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/topo.py) | DAG 拓扑排序:入度法,按节点 ID 字典序稳定执行 |
| [prepare_request.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/prepare_request.py) | 请求组装唯一入口:四来源参数模型执行核(骨架→参数解析→通配展开→类型强转→file 剥离→headers) |
| [param_resolver.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/param_resolver.py) | 四来源(constant/func/ref/sql)参数解析唯一定义点;`{{节点.变量}}` 占位渲染被 extractor/assertion_engine 复用 |
| [variables.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/variables.py) | 节点命名空间变量注册表(VariableRegistry)与参数依赖拓扑排序(order_params) |
| [functions.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/functions.py) | 内置函数注册表(参数来源2 执行核,函数集自旧表达式引擎迁出) |
| [context.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/context.py) | 执行上下文:注册表 + 续跑 seed(串行链 `__prev__` 注入已随 2026-11-12 B3 删链废止) |
| [nested_path.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/nested_path.py) | 点号路径嵌套取/设值唯一实现(原名 preprocessor.py) |
| [assertion_engine.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/assertion_engine.py) | 断言引擎:JSONPath、HTTP 状态码、响应时间、DB 查询、DB-vs-JSONPath(17 种) |
| [extractor.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/extractor.py) | 变量提取:响应 JSONPath、数据库 SQL,提取值写入本节点命名空间供下游引用 |
| [type_coercer.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/type_coercer.py) | 类型强转:按 ApiField 声明类型转换最终值,JSON 字符串还原 |
| [events.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/events.py) | 执行事件(StepResult / AssertionResult)与引擎的数据库出口协议 ExecutionIO:引擎不持有会话 |
| [progress.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/progress.py) | 执行被打断时按已落库的步骤补算「跑到哪了」(通过数、未执行的节点) |
| [waits.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/waits.py) | 引擎里的等待(重试间隔、节点间等待):取消信号能把它打断 |
| [report_context.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/report_context.py) | 报告虚拟上下文:从报告步骤拼装节点命名空间 seed(重放/续跑共用口径) |
| [orchestration.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/orchestration.py) | 编排结构指纹:断点续跑的结构级锁定(节点/边/接口绑定,刻意不含参数) |
| [validation.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/validation.py) | 保存时静态校验:四来源完整性、悬空引用/依赖环拒绝保存并定位参数 |
| [curl_parser.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/curl_parser.py) | cURL 命令解析:从 cURL 导入接口定义 |
| [har_parser.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/har_parser.py) | HAR 文件解析:从浏览器录制导入接口定义 |

执行运行时(`runtime/`,认识数据库):

| 模块 | 职责 |
|---|---|
| [execution.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/runtime/execution.py) | 一条执行的编排:排队结束、读快照、续跑准备 → 引擎 → 收尾、通知;每个阶段一个短会话 |
| [snapshot.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/runtime/snapshot.py) | 开跑前把配置读成执行快照 |
| [persistence.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/runtime/persistence.py) | 引擎的数据库出口(ExecutionStore):落步骤、看终止标志、取上传文件记录,各开各的短会话;JSON 字段落库前过上限(请求体 / 响应体 1 MiB,其余 256 KiB,按实际发出的报文算),断言记录的文案 / 实际值 / 期望值按列宽截 |
| [supervisor.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/runtime/supervisor.py) / [launch.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/runtime/launch.py) | 进程内唯一的有界线程池与等待队列;提交入口 |
| [cancel.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/runtime/cancel.py) | 取消信号的登记表(进程内):终止接口往里记,执行线程读 |

核心基础设施(`core/`,不依赖业务模块;与执行链路、登录、上传有关的四个):

| 模块 | 职责 |
|---|---|
| [http_client.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/core/http_client.py) | 出站 HTTP 客户端:鉴权失效重登、业务码校验;2xx 算成功,`last_status_code` 记着真实状态码 |
| [json_budget.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/core/json_budget.py) | 把超大的 JSON 值压到落库上限以内(按数据库实际编码算字节):保留结构和前面的内容,截断处留标记;另有给定宽的文本列用的 clip_text |
| [login_throttle.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/core/login_throttle.py) | 登录限速:按来源地址、按「账号 + 来源地址」分别数最近 15 分钟内的失败,状态在进程内存里 |
| [body_limit.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/core/body_limit.py) | 请求体上限:读的时候数着字节数,超过「单个文件上限 + 1MB」立刻停、回 413 |

### 3.4 服务层(services/)

16 个服务模块,封装业务编排逻辑:

| 模块 | 职责 |
|---|---|
| [execution_launcher.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/execution_launcher.py) | 执行编排核心:数据集行展开、创建执行记录、组装 ExecutionSpec、批量提交线程池、通知聚合 |
| [plan_executor.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/plan_executor.py) | 执行方案执行:并行组合(成员「选中数据集 × run_count」条记录按方案级 concurrency 并行;串行链/轮次/相邻传参已随 2026-11-12 B3 删链废止) |
| [contract_sync.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/contract_sync.py) | 契约同步:接口字段与数据集参数出入比对与同步(见 5.12) |
| [case_combine_service.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/case_combine_service.py) | 组合用例服务 |
| [scheduler.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/scheduler.py) | APScheduler 调度:TestSchedule 转 job、重叠保护、错过不补跑、孤儿清理 |
| [token_cache.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/token_cache.py) | 共享 token 缓存:线程安全 login_shared/refresh_shared/invalidate;token 带存活时间(`TOKEN_CACHE_TTL_SECONDS`,默认 30 分钟),过期视同没有、重新登录 |
| [runtime_service.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/runtime_service.py) | 运行时服务:登录流程、token_share_mode、验证码登录、刷新回调 |
| [body_builder.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/body_builder.py) | 请求体骨架组装:按 ApiField 生成空骨架、模板回退、嵌套路径、file 字段剥离 |
| [request_sender.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/request_sender.py) | 实际 HTTP 调用:按接口自己的方法发(GET/DELETE 入参走查询串,其余走请求体)、multipart/form-urlencoded、异常分类、2xx 成功并交回真实状态码 |
| [dataset_service.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/dataset_service.py) | 数据集服务:展开、行值合并预览 |
| [replay_service.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/replay_service.py) | 报告页重放(replay_step_once:快照定位接口重发 + 同口径提取/断言)与断点续跑(resume_execution_async:指纹校验后交给执行主管续跑) |
| [report_export.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/report_export.py) | 报告导出:CSV/HTML 格式 |
| [export_service.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/export_service.py) | 通用导出服务 |
| [spec_parser.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/spec_parser.py) | OpenAPI/Swagger 解析:跳过 header 参数、query/path/cookie 需默认值、body 全量导入 |
| [file_helpers.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/file_helpers.py) | 文件中心纯函数:存储路径、类型判定(按扩展名;网页 / SVG 不收)、流式读取与原子落盘、预览口径 |
| [notifier.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/notifier.py) | 通知服务:执行完成后聚合通知 |

### 3.5 数据访问层(crud/)

8 个模块,只做单表 CRUD,不含业务规则:`auth.py`、`datasets.py`、`executions.py`、`files_center.py`、`plans.py`、`users.py`、`versions.py`、`legacy.py`。

---

## 4. 测试平台 - 前端

前端位于 `platform/frontend/src/`,Vue 3 Composition API + `<script setup>` + TypeScript 严格模式。

### 4.1 目录结构

```
platform/frontend/src/
├── api/            # axios 封装 + 拦截器
├── components/     # 30 个通用组件
├── composables/    # 11 个组合式函数
├── layouts/        # 布局
├── router/         # 路由 + 守卫
├── stores/         # Pinia(index + tabs)
├── types/          # 类型定义
├── utils/          # 工具函数
└── views/          # 20 个页面
```

### 4.2 路由与页面

完整路由见 [router/index.ts](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/frontend/src/router/index.ts),主要页面:

| 页面 | 文件 | 职责 |
|---|---|---|
| 登录 | `Login.vue` | 账号密码登录 |
| 首页 | `Home.vue` | 仪表盘 |
| 项目管理 | `ProjectManage.vue` | 项目 CRUD |
| 接口管理 | `ApiManage.vue` | 接口列表 |
| 接口编辑 | `ApiEdit.vue` | 接口字段配置 |
| 用例列表 | `CaseList.vue` | 用例 CRUD |
| 用例编排 | `CaseDesigner.vue` | DAG 可视化编排 |
| 执行方案 | `PlanList.vue` / `PlanEdit.vue` | 方案列表 / 成员编排(成员并行 · 多选数据集 × 执行次数 + 内嵌定时) |
| 数据集 | `DatasetManage.vue` | 数据集行级管理 |
| 环境管理 | `EnvManage.vue` / `EnvEdit.vue` | 环境配置 |
| 执行记录 | `Execution.vue` | 执行详情、步骤展开 |
| 报告详情 | `ReportDetail.vue` / `SuiteReportDetail.vue` | 报告、CSV/HTML 导出 |
| 用户管理 | `UserManage.vue` | 用户 CRUD |
| 操作日志 | `OperationLog.vue` | 审计日志 |
| 文件中心 | `FileCenter.vue` | 文件上传下载 |
| 字典管理 | `DictManage.vue` | 字段字典 |

路由守卫:未登录跳转登录页、首次登录强制改密、管理员权限校验、动态页面标题。

### 4.3 状态管理(Pinia)

| Store | 职责 |
|---|---|
| [stores/index.ts](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/frontend/src/stores/index.ts) | 主应用 store:项目、环境、当前项目/环境、用户、字段字典、主题、登录/登出 |
| [stores/tabs.ts](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/frontend/src/stores/tabs.ts) | 标签页管理:已打开页面、激活标签、关闭/左右关闭,配合 keep-alive |

### 4.4 API 封装层

[api/index.ts](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/frontend/src/api/index.ts):
- 基地址 `/api`,60s 超时
- `paramsSerializer`:数组参数序列化为重复 key,适配 FastAPI List Query
- 请求拦截:注入 `Authorization: Bearer <token>`、启动顶部进度条
- 响应拦截:401 清 token 跳登录、blob 错误解析、统一 `ApiError`、支持 silent 轮询

### 4.5 DAG 可视化编辑器

[DagCanvas.vue](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/frontend/src/components/DagCanvas.vue) 基于 `@vue-flow/core` 的 VueFlow:
- 节点/连线交互、连接点、方法色签、配置徽标
- 连线模式、节点选择/删除/打开配置、复制/粘贴、键盘快捷键
- 通过 `v-model:nodes/edges` 与父组件 [CaseDesigner.vue](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/frontend/src/views/CaseDesigner.vue) 双向绑定

### 4.6 组合式函数(composables/)

| 函数 | 职责 |
|---|---|
| `useExecutionRunner.ts` | 执行结果轮询:定时请求直到终态或达最大次数、favicon 三态、结果提示 |
| `useFaviconStatus.ts` | favicon 三态(running/pass/fail) |
| `useClientSort.ts` | 客户端排序 |
| `useFieldDict.ts` | 字段字典 |
| `useGroupedTable.ts` | 分组表格 |
| `useGroupMasterDetail.ts` | 主从分组 |
| `useGroupTree.ts` | 分组树 |
| `useApiFieldOptions.ts` | 接口字段选项(字段类型/来源下拉) |
| `useRefGroups.ts` | 引用参数分组:本节点参数路径、上游节点序与产出,构建引用候选组(RefGraphCtx) |
| `useSqlInsert.ts` | SQL 编辑框光标处插入 `{{节点.变量}}` 占位,SQL 单元格三处共用 |

### 4.7 通用组件(components/)

核心组件:`DagCanvas`(DAG 画布)、`NodeConfigDrawer`(节点配置抽屉)、`NodeParamsTable`/`ParamSourceForm`/`ParamSourceBadge`(四来源参数配置)、`SqlCell`/`SqlRefMenu`(SQL 单元格与引用插入菜单)、`VarRefSelect`(引用选择)、`FieldTable`/`KeyValueTable`/`AssertionTable`/`PostExtractTable`(配置表格)、`BatchRunDialog`/`DataDrivenRunDialog`(执行对话框)、`ReplayDialog`(节点重放)、`ImportJsonDialog`(JSON/表单串/cURL 粘贴导入,utils/importPayload 三格式识别)、`ScheduleDialog`(定时任务)、`ProjectVersionHistory`(版本历史)、`StepTrendChart`(趋势图)、`AvatarCropper`(头像裁剪)、`CommandPalette`(命令面板)。

---

## 5. 核心机制

### 5.1 DAG 执行引擎

```mermaid
flowchart TB
    START([执行触发]) --> LAUNCHER[execution_launcher<br/>数据集行展开]
    LAUNCHER --> SPEC[组装 ExecutionSpec]
    SPEC --> POOL[执行主管<br/>有界线程池 + 等待队列]
    POOL --> RUNNER[runtime/execution.py<br/>排队结束（短会话）]
    RUNNER --> SNAP[runtime/snapshot.py<br/>读执行快照、续跑前的准备（短会话）]
    SNAP --> DAG[dag_executor.execute]
    DAG --> TOPO[topo.topo_order<br/>拓扑排序]
    TOPO --> LOOP{遍历节点}
    LOOP --> LOGIN[初始化 HTTP/DB client<br/>共享登录 token]
    LOGIN --> NODE[单节点执行]
    NODE --> PREP[prepare_request<br/>组装请求]
    PREP --> SEND[request_sender<br/>HTTP 调用]
    SEND --> EXTRACT[extractor<br/>变量提取]
    EXTRACT --> ASSERT[assertion_engine<br/>断言]
    ASSERT --> RECORD[runtime/persistence.py<br/>落 StepRecord（短会话）]
    RECORD --> LOOP
    LOOP -->|完成| STATS[统计成功/失败/未执行]
    STATS --> WRITE[runtime/execution.py<br/>结果带条件地写回记录]
    WRITE --> NOTIFY[notifier 通知]
    NOTIFY --> END([完成])
```

关键实现:[dag_executor.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/dag_executor.py)
- 拓扑排序按节点 ID 字典序稳定执行
- 失败节点后续节点标记为"未执行"
- 每节点写一条 StepRecord,含请求/响应、耗时、前置/后置、提取变量、断言结果
- 引擎不持有数据库会话:落步骤、看库里的终止标志、取上传文件的记录都经注入的出口(`runtime/persistence.py`),每个动作一个短会话;编排(排队结束、读快照、续跑准备、收尾、通知)在 `runtime/execution.py`,每个阶段一个短会话。此前一条执行从头到尾带着同一个会话
- 开跑前 `runtime/snapshot.py` 把配置读成一份执行快照,执行全程只读它:执行途中改接口定义、环境配置,从下一条执行起生效,不影响正在跑的这一条。例外是文件中心的记录——带文件字段的请求在发请求时才去库里取

### 5.2 请求组装(四来源参数模型)

参考 [prepare_request.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/prepare_request.py)(2026-09-30 定案;旧「三层取值优先级 + 前置动作引擎」模型已废止)。

节点入参的全部语义收敛到数据集行 params 的取值来源声明,每个参数单选一种来源(`spec["source"]`):

1. **constant** — 手动常量;容器值(list/dict)内嵌的 ref/func/constant spec 逐个递归解析
2. **func** — 内置函数(注册表下拉选择,入参可引用上游变量)
3. **ref** — 上游引用:`{"node_id": ..., "var_path": ...}`,结构化携带不靠字符串解析
4. **sql** — 参数级标量 SQL,`{{节点.变量}}` 占位引用,结果注册回本节点命名空间

**执行顺序**(prepare_request 单点):
```
骨架(字段定义空骨架 / request_template)
  → 数组字段建空表占位
  → 参数按 order_params 拓扑序逐个解析(SQL 在首个引用它的参数前自然执行)
  → 通配路径参数(列表.*.字段)逐元素独立求值
  → 数组元素未配置字段按示例值结构补空串(2026-10-10)
  → JSON 字符串还原 → 字段类型强转(type_coercer,显式 null 穿透)
  → file 字段剥离 → headers 组装(环境公共头 < 接口模板 < 节点参数)
```

解析结果按本节点命名空间注册(完整路径 + 末段别名,兼容旧引用名);**引用取值失败 = 节点失败并标明引用链**,不再静默放行。

**空值与 null 语义**(2026-10-10 定案,#965/#966 生产 bug 修复随行):

- 未配置字段按类型发空值占位(string/file → `""`,array → `[]`,其余 → `null`),请求不缺失字段;数组内嵌套路径(如 `statement.0.x`)的常量空串照发——仅「参数路径本身就是顶层 array 字段」的空标量参数不落盘(保持发 `[]`)
- 数组元素未配置字段按**示例值首元素结构**(元素契约源)补空串;显式 null 与通配产物不覆盖
- **显式 null**(`constant value=null`)发 JSON null 且穿透类型强转(null 永不做默认值,与「缺失」是两种语义);UI 在常量值为空时提供 `''` / `NULL` 空值语义切换

### 5.3 函数注册表与占位语法

旧 `${}` 表达式引擎(expression.py)已删除,拆为三个单一职责模块:

- **[functions.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/functions.py)** — 内置函数注册表(时间/随机/UUID/单号生成等),函数仅由参数来源2经 UI 下拉调用,禁止手输完整表达式;旧 `${db.query_*}` 数据库函数废止,SQL 取数由来源4承接
- **[variables.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/variables.py)** — `{{node_id.var_path}}` 占位语法(与旧 `${}` 刻意区分:可静态解析依赖、迁移时可精确扫描);取不到值抛 ReferenceError
- **[param_resolver.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/param_resolver.py)** — 四来源解析与 `render_placeholders` 占位渲染的唯一定义点

保存侧由 [validation.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/validation.py) 静态校验:来源合法性、引用节点存在且拓扑在前、悬空变量、依赖环、`${}` 残留扫描——拒绝保存并定位到具体参数。

### 5.4 变量上下文(节点命名空间注册表)

参考 [context.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/context.py) 与 [variables.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/variables.py)(旧「统一变量池 dict.update 覆盖」已废止):

- 变量全名 = `命名空间.变量路径`,存储结构 `{ns: {var_path: value}}`,不同命名空间互不覆盖——同名冲突从根上消除
- 写入方仅三类:参数解析结果(节点.参数路径)/ 后置提取 / SQL 参数结果
- 跨用例传值由**跨系统融合用例**承接:多系统接口编排进同一条用例,下游以 `{{节点.变量}}` 引用上游产出(2026-11-12 B3 删链废止串行链 `__prev__` 相邻传参;配置残留按「引用了不存在的节点」校验拦下)
- 断点续跑 seed(report_context 产出)按原节点命名空间还原前缀步骤产出,下游引用链保持完整

### 5.5 断言引擎

参考 [assertion_engine.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/assertion_engine.py),支持 17 种断言:

| 类别 | 断言类型 |
|---|---|
| JSONPath | equals、not_equals、contains、not_contains、greater_than、less_than、regex_match、type_check 等 |
| HTTP | response_status_equals |
| 性能 | response_time_less_than |
| 数据库 | db_query_equals、db_query_contains |
| 交叉 | db_vs_jsonpath_equals、db_vs_jsonpath_contains |
| 异常 | unknown_assertion_type |

断言引擎按 `type` 路由,统一返回 pass/fail 结果,支持异步落库重试。

### 5.6 变量提取

参考 [extractor.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/extractor.py):

- 支持 **响应 JSONPath 提取** 与 **数据库 SQL 提取** 两种 source
- SQL 中支持 `{{节点.变量}}` 占位引用(param_resolver.render_placeholders 渲染)
- **同一节点内后续规则可引用已提取变量**(提取值写入本节点命名空间)

### 5.7 数据集执行

参考 [execution_launcher.py](file:///d:/CODE/PyCharm/PythonProject/fin-api-test/platform/backend/app/services/execution_launcher.py):

- 数据集(DataSet)由多行(DataSetRow)组成
- 执行时按行展开,每行生成一个独立 ExecutionSpec
- 每行独立创建 ExecutionRecord,独立状态跟踪
- 行数据为 `{"nodes": {节点ID: {params: {...}}}}` 的 per-node 入参配置(dataset_vars),由 DagExecutor 消费作节点入参配置源
- 批量提交线程池并发执行

### 5.8 并发执行与共享登录态

**三级并发架构**:

| 层级 | 实现 | 并发参数 |
|---|---|---|
| 单用例执行 | 后台 ThreadPoolExecutor | 单任务异步 |
| 批量执行 | 可配置 ThreadPoolExecutor | DEFAULT_CONCURRENCY=4,MAX_CONCURRENCY=16 |
| 定时执行 | APScheduler + ThreadPoolExecutor | 默认并发 4 |

**EnvTokenCache 共享登录态**:
参考 [token_cache.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/token_cache.py):
- 同一环境共享同一个登录 token,线程安全
- `login_shared()` / `refresh_shared()` / `invalidate()`
- 防止并发执行时同账号互踢
- 环境更新/删除时主动清理缓存

### 5.9 定时任务调度

参考 [scheduler.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/scheduler.py):

- APScheduler `BackgroundScheduler`
- 调度模式:interval(间隔)、daily(定时)
- **重叠保护**:上一轮未完成不启动新一轮
- **错过不补跑**:misfire_grace_time 控制
- 时区固定
- 应用启动时初始化,清理孤儿 job
- 单进程假设(多 worker 需告警)
- APScheduler 缺失时降级

### 5.10 接口导入

支持三种导入来源:
- **OpenAPI/Swagger**:[spec_parser.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/spec_parser.py) — 跳过 header 参数(由环境配置管理)、query/path/cookie 需默认值才导入、body 字段全量导入
- **cURL 命令**:[curl_parser.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/curl_parser.py)
- **HAR 录制**:[har_parser.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/har_parser.py)

### 5.11 重放与断点续跑

参考 [replay_service.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/replay_service.py)(executions 路由只做参数解析与鉴权,两类动作共用「报告虚拟上下文 + 当前配置」口径):

- **单步重放**(replay_step_once):报告页编辑节点请求参数后按原环境重发——用当前数据集行配置组装请求,前缀成功步骤的产出经 report_context 拼成节点命名空间 seed;同口径提取/断言,结果打 replay_passed_at 点(纯调试口径不写回报告)
- **断点续跑**(resume_execution_async):结构指纹校验([orchestration.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/orchestration.py) 只锁节点/边/接口绑定,刻意不含参数——改参数后续跑正是核心场景)→ 定位首个失败/未执行节点为起点 → 前缀成功步骤产出注入 resume_seed → 交给执行主管排队续跑（计入并发上限，可以被终止）
- report_context 还原两类产出:后置提取值 + 入参解析结果(请求体快照按执行期同口径回放,防下游 `{{节点.入参}}` 断链)

### 5.12 契约同步与数据集初始化(2026-10-10)

参考 [contract_sync.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/contract_sync.py) 与 [dataset_service.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/dataset_service.py)——接口字段契约(ApiField)是参数路径的唯一权威,数据集节点参数与它的出入分两类:missing(接口字段无参数覆盖,执行按空值占位发送)/ extra(参数路径不在契约内)。

- **同步红线**:非 constant 来源(ref/func/sql)参数一律不动——extra 的动态参数只标注跳过,绝不删除
- **同步动作**:missing 补 constant(示例值拆解:object/array 按 JSON 结构拆叶子路径,标量还原原生类型;无示例值按空占位语义);extra 仅删 constant 来源
- **触发点两处**(弹窗预览 + 用户许可后同步所有引用数据集):接口编辑保存后 / 数据集节点保存后;数据集页的手动「添加 body 参数」已封死(参数路径唯一契约源是接口字段,headers 不受约束)
- **执行时只检测不阻断**:DagExecutor 逐节点比对契约,出入聚合进 `record.summary.contract_gaps`,报告页顶部黄条与导出 HTML 契约卡同构展示
- **默认数据集初始化**(保存用例钩子 `ensure_case_dataset`):未绑定 → 自动建「默认数据集」(全部节点按接口示例值初始化)并绑定;已绑定 → 仅补画布新增节点的初始参数,已有节点参数一律不动;初始化失败不阻断保存

### 5.13 执行方案(2026-10-28 套件收口;2026-11-12 B3 删链)

参考 [plan_executor.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/plan_executor.py) 与 [plans.py 路由](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/routers/plans.py)。旧「套件」(`case_type='suite'` + SuiteMember + suite_vars 全局白名单)已收口为执行方案(ExecutionPlan + ExecutionPlanItem);串行链/轮次/相邻传参(`__prev__`)已随 B3 删链废止,跨用例依赖改跨系统融合用例:

- **并行组合**:成员相互独立并行,失败互不影响;每成员「选中数据集 × `run_count` 执行次数」条记录,方案级 `concurrency` 并行提交上限
- 成员可跨项目、可重复添加同一用例配不同数据集(成员级 `dataset_ids` 多选整组覆盖,空 = 用例自身 bound 绑定集合;悬空在执行预检报错);成员用例被删时级联清理并在执行预检报「成员已不存在」
- **内嵌定时**:`schedule_type`(interval/daily)+ 启停 + `enabled` 总开关,调度器双源 reload(用例定时 + 方案定时共用装载链路)
- 执行记录全量预建(cap 9999),`record.plan_id` 溯源方案

### 5.14 数据集访问记忆(v3,2026-10-29)

数据集页的「上次访问」记忆为纯前端 localStorage(`fin_dataset_last`),三层键:`用户|项目` 槽 → 槽内 `caseId`(上次访问用例)→ `cases[caseId]`(各用例各自的数据集 + 节点 tab)。切换用例互不覆盖(2026-10-29 修复:v2 扁平槽整槽一个 datasetId,切用例即被覆盖,切回回落列表首个);v1/v2 旧形状经 `foldSlot` 兼容折叠,写回自动升级 v3;跨项目/跨用户天然隔离。回归测试见 `DatasetManage.restore.test.ts`(7 例)。

### 5.15 版本回滚(原地恢复,2026-12-11)

回滚把项目的接口、用例、分组恢复成某个版本快照里的样子,做法是原地恢复(`crud/versions.py`):还在的行就地改回快照的内容,id 不变;快照里没有的才删,有而现在没有的才建。快照条目和现有的行先按 id 配对(同一行就是同一个东西,哪怕改过名 / 编码),配不上的再按业务键配(接口编码、用例名、模板名、节点 id)——改动前的回滚会换 id,老快照只能靠业务键认。

因为 id 不变,挂在接口 / 用例上的东西不用再删了重建:数据集、定时任务、方案成员、跨项目绑定、执行记录原地不动;画布节点上记的接口 id 按映射指向恢复后的接口;别的项目的用例节点绑着本项目的接口 / 模板时照样回滚,只有被绑的东西不在这个版本里(回滚要删掉它)时才拒绝;跨系统节点绑的对方接口、对方模板原样保留。

接口编码全局唯一:配上的行要先挪到临时编码、再建新的接口,最后一起改回原编码。

开始之前先拒绝三种情况、什么都不动:别的项目的用例绑着版本里没有的接口 / 模板、本项目还有执行没结束、快照里的接口编码被别的项目占用。「回滚前自动快照」和恢复在同一笔事务里。版本之后新增的用例被移除时,连同它的数据集、定时任务、方案成员、执行记录一起删(范围同手动删用例);有定时任务被删时路由才整体重载调度器(重载会让全系统的间隔计时重新开始)。连环回滚(用快照 A 回滚出的库再回滚快照 B)幂等。规则在 `tests/test_rollback_restore.py`、`tests/test_rollback_safety.py` 里逐条验证。

---

## 6. 数据模型

### 6.1 实体关系图

```mermaid
erDiagram
    User ||--o{ Project : creates
    Project ||--o{ Environment : has
    Project ||--o{ ApiGroup : has
    Project ||--o{ CaseGroup : has
    Project ||--o{ TestCase : has
    Project ||--o{ ProjectVersion : has

    ApiGroup ||--o{ ApiDefinition : contains
    ApiDefinition ||--o{ ApiField : has

    CaseGroup ||--o{ TestCase : contains
    TestCase ||--o{ CaseNodeConfig : has
    TestCase ||--o{ DataSet : binds
    TestCase ||--o{ ExecutionRecord : produces
    ExecutionPlan ||--o{ ExecutionPlanItem : has
    ExecutionPlanItem }o--|| TestCase : references

    DataSet ||--o{ DataSetRow : has
    CaseNodeConfig }o--|| ApiDefinition : references
    CaseNodeConfig }o--|| ExecutionRecord : belongs_to

    ExecutionRecord ||--o{ StepRecord : has
    StepRecord ||--o{ AssertionRecord : has
    StepRecord }o--|| CaseNodeConfig : snapshots
    StepRecord }o--|| ApiDefinition : references
```

### 6.2 核心模型清单

参考 [models.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/models.py):

| 模型 | 行号 | 职责 |
|---|---|---|
| `User` | L35-60 | 用户、登录安全、头像、部门 |
| `Project` | L67-85 | 项目、一对多环境/接口/用例/版本 |
| `Environment` | L87-108 | 环境配置 JSON、默认环境、排序 |
| `ApiGroup` / `ApiDefinition` / `ApiField` | L110-167 | 接口分组、接口定义、请求字段 |
| `CaseGroup` / `TestCase` | L169-230 | 用例分组、用例(DAG 配置、严格绑定执行环境 env_id) |
| `ExecutionPlan` / `ExecutionPlanItem` | L456-530 | 执行方案(并行组合、concurrency、内嵌定时)、方案成员(数据集多选 dataset_ids、run_count) |
| `DataSet` / `DataSetRow` / `CaseNodeConfig` | L233-286 | 数据集、数据行、节点配置快照(前置/后置/断言/等待) |
| `ExecutionRecord` / `StepRecord` / `AssertionRecord` | L289-370 | 执行记录、步骤快照、断言结果 |
| `ProjectVersion` | L370+ | 项目版本快照、回滚 |

### 6.3 审计字段

所有核心实体(User/Project/Environment/ApiDefinition/TestCase/ExecutionRecord)统一追踪:
- `created_at` / `created_by` / `created_by_name`
- `updated_at` / `updated_by` / `updated_by_name`

通过 [schemas.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/schemas.py) 的 `AuditMixin` 复用于所有 API 响应模型。

---

## 7. 配置与部署

### 7.1 环境变量

参考 [.env.example](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/.env.example):

| 变量 | 必填 | 说明 |
|---|---|---|
| `JWT_SECRET_KEY` | 是 | JWT 签名密钥,**未设置则启动失败**(无硬编码回退) |
| `DB_HOST` | 是 | MySQL 主机 |
| `DB_PORT` | 否 | MySQL 端口,默认 3306 |
| `DB_USER` | 是 | MySQL 用户 |
| `DB_PASSWORD` | 是 | MySQL 密码 |
| `DB_NAME` | 是 | 数据库名 |
| `DB_SSL` | 否 | 是否启用 TLS,默认 false |
| `CORS_ORIGINS` | 否 | CORS 白名单,默认本地开发地址 |

环境变量通过 `python-dotenv` 从 `.env` 加载,在导入数据库/认证模块前调用 `load_dotenv()`。

### 7.2 数据库连接

参考 [database.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/database.py):
- 驱动:`mysql+pymysql`,charset=utf8mb4
- 连接池:`pool_pre_ping=True`、`pool_recycle=3600`、可配 `pool_size`、`max_overflow`
- TLS:`DB_SSL=true` 时启用系统 CA 校验

### 7.3 应用启动流程

参考 [main.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/main.py):

```mermaid
flowchart TB
    LOAD[load_dotenv 加载 .env] --> APP[创建 FastAPI app]
    APP --> CORS[配置 CORS 中间件]
    CORS --> STARTUP[startup 事件]
    STARTUP --> CHECK[校验 JWT_SECRET_KEY]
    CHECK --> DBINIT[初始化数据库]
    DBINIT --> ADMIN[创建默认管理员]
    ADMIN --> CLEAN[清理旧执行记录]
    CLEAN --> SCHED[启动 APScheduler]
    SCHED --> STATIC[挂载前端静态托管]
    STATIC --> ROUTES[注册 14 个路由模块]
    ROUTES --> READY([服务就绪])
```

前端静态托管:当 `platform/frontend/dist/index.html` 存在时,后端同源托管前端 SPA,并提供 SPA fallback。

### 7.4 Docker 部署

参考 [platform/Dockerfile](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/Dockerfile):
- 多阶段构建:Node 构建前端 → Python 3.12 slim 运行后端
- 嵌入前端 dist 到后端镜像
- 暴露 8000 端口,uvicorn 单 worker 启动

### 7.5 CI/CD 流水线

**GitHub Actions**([.github/workflows/ci.yml](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/.github/workflows/ci.yml)):
- 后端 ruff lint + pytest 测试(fake-db 环境变量)
- 前端 vue-tsc 类型检查 + 构建

**GitLab CI**([.gitlab-ci.yml](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/.gitlab-ci.yml)):
- lint 阶段:backend-lint(ruff)+ frontend-lint(vue-tsc)
- build 阶段:前端构建
- deploy 阶段:SSH 拉代码 → 同步 .env → 安装后端依赖 → Alembic 迁移 → 上传前端 dist → 重启 systemd 服务
- notify 阶段:通知

**pre-commit**([.pre-commit-config.yaml](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/.pre-commit-config.yaml)):通用文件检查 + ruff + vue-tsc,与 CI lint 口径一致。

### 7.6 云部署

参考 [render.yaml](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/render.yaml):
- 使用 `platform/Dockerfile`
- 健康检查路径 `/docs`
- autoDeploy 开启
- 通过 envVars 注入 JWT_SECRET_KEY、DB_SSL、TiDB 连接参数

---

## 8. 安全设计

### 8.1 认证鉴权

参考 [auth.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/auth.py):
- 密码哈希:`pbkdf2_hmac("sha256")` + 随机 salt
- Token:自定义 HMAC-SHA256 签名,包含 `exp` 过期时间(7 天)和签发时的令牌版本 `ver`。改密码 / 重置密码 / 改角色时
  账号的令牌版本加一(`users.token_version`),此前签发的令牌立刻失效(校验在 `get_current_user`);
  发版之前签发、没有版本的令牌按 0 算,发版后不用重新登录
- FastAPI 依赖注入:从 Bearer token 解析用户,缺失/过期/无效统一抛 401
- `JWT_SECRET_KEY` 必须通过环境变量设置,未设置则启动失败

### 8.2 登录安全

参考 [crud/auth.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/crud/auth.py) 与
[core/login_throttle.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/core/login_throttle.py):
- 登录限速按来源地址数,只算最近 15 分钟内的失败:同一个「账号 + 来源地址」失败 5 次,这个地址暂时登不了这个账号(403);
  同一个来源地址失败 10 次,这个地址暂时登不了任何账号(429)。提示和 `Retry-After` 里带还要等多久
- 请求进来时先「记一笔失败」再放行去验密码,验对了再撤(`LoginThrottle.admit` / `cancel`):查和记在同一把锁里。
  分成「查限速 → 验密码 → 记一笔」三步的话,并发的一批请求全都先过查这一关,一波能验几十次密码
- 不锁账号:别的地址照常能登,别人连错多少次都锁不到管理员。此前是账号级的硬锁定(连续失败 5 次锁 15 分钟、计数不衰减),
  任何人对着 admin 连错 5 次就能把管理员反复锁在外面;只有真实存在的账号才会被锁(403),账号名可以被枚举出来
- 登录失败不往库里写;`users` 表的 `failed_count` / `locked_until` 两列不再读写(保留,待后续迁移清理)
- 统一提示"用户名或密码错误",避免泄露用户是否存在;不存在的账号也走一遍同样的密码计算,响应时间上分不出来
- 自己改密码要验当前密码(首次登录的强制改密除外):拿走会话的人改不了密码,也就占不了账号;
  改完的响应里带新令牌。当前密码试错和登录失败记在同一本账上(同样限速)。令牌版本在数据库侧加一,
  两次作废撞在一起也不会丢
- 密码强度:长度 8-64 字符,必须同时包含字母和数字
- 首次登录强制改密

权限分两档,现在做的是第一档:保留 `admin / member` 全局角色,项目记创建人(`projects.owner_id`)。删除项目、删除环境、管理项目的 API 密钥、清理项目的执行记录,只有管理员或项目的创建人能做;其它操作所有成员不变。判断只走 `auth.can_manage_project` / `require_project_manager`:归属为空时看创建人(迁移之后、重启之前旧代码建的项目)。存量项目的归属在迁移 `e1f2a3b4c5d6` 里回填——创建人还在的归创建人,其余归第一个管理员。按项目隔离成员(非成员看不到项目)是第二档,团队确实需要时再做

### 8.3 审计追踪

- 所有核心实体追踪 `created_by` / `updated_by`
- [routers/operation_logs.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/routers/operation_logs.py) 提供操作日志查询
- 执行记录追踪执行人

### 8.4 路由鉴权

所有业务路由(require auth)通过 FastAPI 依赖注入强制鉴权,匿名访问直接 401。

### 8.5 上传与请求体

参考 [core/body_limit.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/core/body_limit.py) 与 [services/file_helpers.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/file_helpers.py):
- 请求体上限:整个请求体在读的时候数着字节数,超过「单个文件上限 + 1MB」立刻停、回 413。此前表单解析在路由之前
  就把整个请求体收下了,更大的请求也照样整个收下,内存和磁盘都能被一个大请求打满(审计 SEC-10)
- 文件类型按扩展名定,不信客户端声明的 Content-Type;网页、SVG 不收(能在浏览器里执行脚本);
  认识的扩展名记标准类型,其余(含没有扩展名的)按二进制流存
- 预览只有位图图片和 PDF(SVG 只下载);下载和预览的响应带 `nosniff`
- 上传内容边读边算哈希、边读边写临时文件再原子替换到位,不把整个文件读进内存;
  写一半失败不留半截文件

### 8.6 被测系统的凭证

- 环境配置里的凭证(数据库密码、登录口令、私钥)下发时脱敏
- 落库加密(`core/secret_box.py`、`core/encrypted_json.py`,审计 SEC-03):环境上承载凭证的五个 JSON 列
  (`db_config` / `login_config` / `notify_config` / `common_headers` / `cipher_config`)和步骤记录的请求头
  写库时把密钥值用 AES-GCM 加密(密文是一个对象 `{"enc": "v1", "n": …, "c": …}`,不靠字符串前缀;
  数字、布尔写法的密钥也加密,解出来还是原来的类型),读出来时解开。哪些值算密钥和下发脱敏是同一份规则
  (`core/secret_fields.py`),挂在列类型上,读写这些列的代码不用改。存量明文照样读得出来,谁下次保存
  这条环境时自动变成密文;`scripts/encrypt_secrets.py` 可以一次性全转(试运行 / 备份 / 解密 / 从备份恢复)。
  口令 `SECRETS_KEY` 没配时加密关着;库里已有密文而口令不对时,读出来原样是密文并记错误日志(下发仍是 ******),
  启动自查按环境列出受影响的有哪些。
- 项目归属可以移交:`PUT /api/projects/{id}` 带 `owner_id`,仅管理员;删除建过项目的成员时,他的项目
  移交给操作的管理员(此前归属一旦定了就改不了,创建人走了项目就没人能转给谁)
- 「测试登录」(`POST /api/environments/{id}/test-login`)只回一句结论:不回显被测系统的 token 或 Cookie 值。
  此前成功响应里带鉴权头的前 20 个字符,任何登录用户都拿得到(审计 SEC-13)

### 8.7 出站访问策略

参考 [core/outbound.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/core/outbound.py):平台本质上是带完整回显的出站探针(审计 SEC-12),拿到账号的人可以拿它去探内网、读云元数据服务。
- 默认拒绝:环回、未指定地址、链路本地(云元数据 169.254.169.254 在这里)、阿里云 100.100.100.200、AWS 的 IPv6 元数据端点 fd00:ec2::254。内网网段和公网照常放行
- 可选白名单 `OUTBOUND_ALLOWED_TARGETS`(网段或域名):配了之后只放行名单里的目标,公开实例应配置
- `OUTBOUND_ALLOW_LOOPBACK` 放开环回(被测服务就在同机的部署用);云元数据地址不在放开范围内
- 域名先解析再判,解析出的地址里有一个不该去就不去;解析不了的域名交给连接自己去报错
- 挂在四个出口上:HTTP 会话的传输层(`core/http_client.py` 的 `GuardedAdapter`,含重定向后的、登录和验证码直发的)、数据库连接、企微机器人、邮件 SMTP
- 边界:发出请求之前按解析结果判断,连接时还会再解析一次——DNS 重绑定挡不住,要把连接钉在第一次解析出的地址上才行;公开实例靠网络隔离补这一环

---

## 9. 设计决策与非功能性约束

### 9.1 硬性约束(不可违背)

| 约束 | 说明 |
|---|---|
| 清华 PyPI 镜像 | 包安装使用 `https://pypi.tuna.tsinghua.edu.cn/simple` |
| Alpine 源替换 | 容器内 apk add 前必须替换为 mirrors.aliyun.com |
| Python 版本 | 3.14.6 可能因缺预编译 wheel 失败,用 3.12 或升级 pydantic≥2.11.3 + uvicorn 最新 |
| HTTP 会话关闭 | sessions 必须在 finally 块关闭,防止连接池耗尽 |
| 业务超时 | 接口响应超时 15 秒 |
| 登录配置 | `env.login_config` 是 token 获取与注入的有效配置 |
| 认证头模板 | 支持 `auth_header_value_template`,占位符 `${token}` `${timestamp}` |
| 路由鉴权 | 所有业务路由 HMAC-SHA256 token 鉴权(7 天有效,改密码 / 重置密码 / 改角色后立即作废) |
| 审计字段 | Project/Environment/ApiDefinition/TestCase/ExecutionRecord 必须追踪 created_by/updated_by |
| 中间件 | 全部 async/await,禁用回调风格 |
| JWT 密钥 | 必须环境变量,无硬编码回退,缺失则启动失败 |
| 数据库 | MySQL only,SQLite 支持已移除 |
| 连接驱动 | PyMySQL,charset=utf8mb4,pool_pre_ping=True,pool_recycle=3600 |
| 执行异步 | execute API 立即返回 running 状态,后台 ThreadPoolExecutor(max_workers=4)执行 |
| 前端轮询 | 每 2s 轮询 GET /executions/{id},最长 5 分钟 |
| 密码强度 | 8-64 字符,字母+数字 |
| 登录限速 | 按来源地址数,不锁账号:同一个「账号 + 来源地址」15 分钟内 5 次、同一个来源地址 10 次;只算窗口内的失败 |
| 环境变量加载 | python-dotenv 从 .env 加载 |
| OpenAPI 导入 | 跳过 header 参数(由环境配置管理) |
| 参数导入规则 | query/path/cookie 需有默认值才导入,body 字段全量导入 |

### 9.2 工程约定

| 约定 | 说明 |
|---|---|
| 参数取值 | 四来源单选(constant/func/ref/sql),按 order_params 拓扑序解析,结果按节点命名空间注册;引用失败即失败不静默 |
| 变量注册表 | 节点命名空间互不覆盖,引用结构化携带 node_id/var_path;旧 `${}` 表达式与「变量池」模型已废止(2026-09-30 定案) |
| 并发可配 | 测试用例并发 1-16,默认 4,ThreadPoolExecutor |
| 共享 token | 同环境共享登录 token via EnvTokenCache,防并发互踢 |

### 9.3 关键设计取舍

| 决策 | 取舍 |
|---|---|
| 自定义 token vs JWT 库 | 自定义 HMAC-SHA256,轻量但增加安全审查负担 |
| pbkdf2 vs argon2/bcrypt | pbkdf2_hmac 可接受,但非最优 |
| 前端轮询 vs WebSocket | 用 2s 轮询而非 WS,实现简单但实时性略低 |
| MySQL only | 移除 SQLite,统一 MySQL,简化迁移维护 |
| APScheduler 单进程 | 简单可靠,多 worker 需告警或换分布式调度 |

---

## 附录:关键文件索引

| 类别 | 文件 |
|---|---|
| 后端入口 | [platform/backend/app/main.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/main.py) |
| 数据模型 | [platform/backend/app/models.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/models.py) |
| API Schema | [platform/backend/app/schemas.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/schemas.py) |
| 认证 | [platform/backend/app/auth.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/auth.py) |
| 数据库 | [platform/backend/app/database.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/database.py) |
| DAG 执行 | [platform/backend/app/engine/dag_executor.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/dag_executor.py) |
| 执行编排 | [platform/backend/app/services/execution_launcher.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/execution_launcher.py) |
| 执行方案 | [platform/backend/app/services/plan_executor.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/plan_executor.py) |
| 重放/续跑 | [platform/backend/app/services/replay_service.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/replay_service.py) |
| 参数解析 | [platform/backend/app/engine/param_resolver.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/engine/param_resolver.py) |
| 调度 | [platform/backend/app/services/scheduler.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/scheduler.py) |
| Token 缓存 | [platform/backend/app/services/token_cache.py](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/backend/app/services/token_cache.py) |
| 前端入口 | [platform/frontend/src/main.ts](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/frontend/src/main.ts) |
| 前端路由 | [platform/frontend/src/router/index.ts](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/frontend/src/router/index.ts) |
| DAG 画布 | [platform/frontend/src/components/DagCanvas.vue](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/frontend/src/components/DagCanvas.vue) |
| 用例编排 | [platform/frontend/src/views/CaseDesigner.vue](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/frontend/src/views/CaseDesigner.vue) |
| Dockerfile | [platform/Dockerfile](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/platform/Dockerfile) |
| CI/CD | [.gitlab-ci.yml](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/.gitlab-ci.yml) / [.github/workflows/ci.yml](file:///d:/CODE/PyCharm/pythonProject/fin-api-test/.github/workflows/ci.yml) |
