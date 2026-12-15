<p align="center">
  <img src="platform/banner.svg" alt="Fin API Test Platform" width="100%" />
</p>

# Fin API Test Platform

> 把用例从"一段代码"变成"一张可复用、可 diff 的 DAG 图"。

[![FastAPI](https://img.shields.io/badge/FastAPI-0.165.2-009688.svg)](https://fastapi.tiangolo.com/)
[![CI](https://github.com/zl2237/fin-api-test/actions/workflows/ci.yml/badge.svg)](https://github.com/zl2237/fin-api-test/actions/workflows/ci.yml)
[![Vue](https://img.shields.io/badge/Vue-3.5-42b883.svg)](https://vuejs.org/)
[![Element Plus](https://img.shields.io/badge/Element_Plus-2.9-409EFF.svg)](https://element-plus.org/)
[![Vue Flow](https://img.shields.io/badge/Vue_Flow-DAG-ff6b6b.svg)](https://vueflow.dev/)
[![Tests](https://img.shields.io/badge/pytest-2949_passed-brightgreen.svg)](#testing)
[![License](https://img.shields.io/badge/license-MIT-orange.svg)](LICENSE)

## 平台演示（真实执行录屏）

![DAG 用例编排与执行报告](docs/gifs/demo-dag-run.gif)

一条 33 节点的真实业务链路「应收关联应付核销」：画布编排 → 双击节点看配置 → 一键执行 → 报告页步骤逐个变绿（每步请求/响应/断言全量留档、支持重放）。

## Features

- **DAG 可视化编排** — 拖拽节点 + 连线描述执行顺序，自动布局 / 新节点防重叠 / minimap
- **字段级接口配置** — 字段表维护请求体（字段路径、中文名、类型、示例值），告别手写 JSON
- **多格式导入** — cURL / HAR / Swagger 2.0 / OpenAPI 3.0 一键导入接口与字段
- **参数四来源模型** — 每个入参单选取值来源：常量（容器内嵌来源递归解析）/ 内置函数（14 个注册表函数，入参可引用上游变量）/ 上游引用（结构化 `node_id + var_path`）/ 参数级标量 SQL（`{{节点.变量}}` 占位）；保存时静态校验悬空引用并定位到参数，运行期引用失败即节点失败
- **执行方案** — 跨系统用例编排：成员并行组合（各成员「多选数据集 × 执行次数」条记录独立并行，方案级并发上限）、成员级数据集整组覆盖、方案内嵌定时（interval/daily 双档，调度器双源 reload）、执行记录 plan_id 溯源（串行链/`__prev__` 相邻传参已随 2026-11-12 B3 删链废止，跨用例依赖改跨系统融合用例）
- **数据集行入参** — 数据集行承载各节点入参配置（`{"nodes": {...}}`），多行即多场景；支持粘贴 JSON / 表单串 / cURL 预览导入（引用型参数不覆盖）；节点入参可导出 JSON，到另一个用例的同名节点「导入」还原（函数 / SQL / 引用连来源一起搬，指向本用例没有的节点的引用跳过）；复用靠复制数据集；访问记忆按「用户|项目」分槽、槽内按用例嵌套（切走再切回各恢复各的）
- **18 种断言** — JSONPath / 状态码 / 耗时 / DB 查询 / DB 与响应交叉校验 / 响应验签，DB 断言支持重试应对异步落库；失败时自带「期望什么、实际什么」的说明
- **结构化报告** — 每步请求/响应/断言落库（超过 1 MiB 的只存前面一部分并留标记），响应体 JSON 可展开收起；支持编辑节点请求参数后按原环境重放（纯调试口径不写回报告）；后端导出 CSV（Excel 兼容）/ HTML（可打印 PDF）+ 耗时趋势图
- **文件中心** — 分类树 + 标签 + multipart 上传，`file` 字段直接引用文件中心资源；批量删除按分类/类型/大小/时间组合筛选、先预览后删；同一份内容重复上传的按引用计数逐份删除，别的项目还在用的物理文件不删
- **工程化** — JWT 鉴权 + admin/member 角色 + 操作审计 + Alembic 迁移 + 亮暗主题 + 标签页 + 命令面板（Ctrl+K）

## Quick Start

```bash
# 1. 建库
mysql -u root -p -e "CREATE DATABASE fin_api_test DEFAULT CHARSET utf8mb4"

# 2. 配置后端
cd platform/backend
cp .env.example .env   # 填写 DB_PASSWORD 与 JWT_SECRET_KEY
pip install --require-hashes -r requirements.lock   # 与部署、CI 装的是同一份依赖（带哈希校验）
python -m uvicorn app.main:app --port 8001   # 自动迁移建表 + 创建 admin 账号

# 3. 启动前端（上一段停在 platform/backend）
cd ../frontend
npm install && npm run dev
```

访问 http://localhost:5173 · 初始管理员 `admin` 的口令在首次启动时随机生成（见后端启动日志，只显示一次；可用环境变量 `ADMIN_INITIAL_PASSWORD` 预先指定），首次登录强制改密 · 交互式文档默认关闭，本地开发在 `.env` 里设 `DOCS_ENABLED=true` 后访问 http://127.0.0.1:8001/docs · 健康检查 `GET /api/health`（免登录）
全部环境变量只有一个出处：[`app/core/settings.py`](platform/backend/app/core/settings.py)，清单与说明见 [`.env.example`](platform/backend/.env.example)。

## Architecture

```
┌─────────────────────────────────────────────────┐
│        前端 Vue3 + Element Plus + Vue Flow        │
│  views (20 页) ← composables                      │
│  useGroupedTable / useGroupMasterDetail           │
│  useExecutionRunner / useGroupTree                │
│       │                    ↑ 复用分组/拖拽/轮询    │
│       │ api/index.ts ← types/api.gen.ts (OpenAPI) │
└──────────────────────────┬──────────────────────┘
                           │ /api
┌──────────────────────────▼──────────────────────┐
│                 路由层 routers/                   │
│  HTTP 语义 + 鉴权 + 审计日志（薄层，无业务逻辑）      │
├─────────────────────────────────────────────────┤
│       数据访问层 crud/（按域拆分，显式 re-export）   │
│  users · auth · executions · datasets            │
│  plans · files_center · versions · legacy        │
├─────────────────────────────────────────────────┤
│                 服务层 services/                   │
│  execution_launcher · runtime · request_sender   │
│  body_builder · dataset_service · scheduler      │
│  plan_executor · contract_sync · spec_parser     │
│  report_export · replay_service · notifier       │
└──────────────────────────┬──────────────────────┘
                           │ 执行主管调度（有界线程池 + 等待队列）
┌──────────────────────────▼──────────────────────┐
│              DAG 执行引擎 engine/                  │
│  topo_order 唯一实现 → prepare_request 统一组装    │
│  → 前置处理 → 请求 → 提取 → 断言                   │
│  events.py: StepResult → ExecutionIO 出口（引擎不持有会话）│
│  （事件产出与落库解耦，主链路可脱离 DB 测试）          │
└──────────────────────────┬──────────────────────┘
                ┌─────────┴─────────┐
                ▼                   ▼
          HTTP Client          MySQL Client
          401 自动重登          落库数据校验
```

**分层规约**（由测试守卫）：

- 路由层不内联 ORM，业务不变量下沉 `crud/` 域模块（如首管理员规则、改密不变量在 `crud/auth.py`）；与业务无关的基础设施放 `core/`（如登录限速 `core/login_throttle.py`）
- 单次 HTTP 请求（按接口自己的方法发、multipart、异常四分类）只有一份实现 `services/request_sender.py`，
  执行引擎与单接口调试共用
- 执行编排（数据集展开→建记录→提交→聚合通知）只有一份实现 `services/execution_launcher.py`，
  单次/批量/定时三入口共用。建记录只有 `build_launch_plans` 一个入口（整批一个事务，队列放得下才提交）；提交交给进程内唯一的执行主管 `runtime/`（线程数与队列长度有上限，放不下回 429；`EXECUTION_SUPERVISOR=false` 退回「每批一个线程池」）
- 请求组装四来源参数模型（constant/func/ref/sql 单选，按 order_params 拓扑序解析，
  结果按节点命名空间注册，引用失败即失败）单点 `engine/prepare_request.py`；
  参数解析唯一定义点 `engine/param_resolver.py`；
  Kahn 拓扑排序单点 `engine/topo.py`（执行序与数据集列序共用）；企微通知门控单点 `services/notifier.py`
- 执行引擎不持有数据库会话：`StepResult` 事件、库里的终止标志、上传文件的记录都经注入的出口（`ExecutionIO`，生产实现是 `runtime/persistence.py`，每个动作一个短会话）；一条执行的编排（排队结束、读快照、续跑准备、收尾、通知）在 `runtime/execution.py`，每个阶段一个短会话 —— `tests/test_architecture.py` 守着「引擎不认识数据库」
- 报告导出为后端纯函数 `services/report_export.py`，`GET /reports/executions/{id}/export?format=csv|html`

## 前后端类型单一事实来源

后端 Pydantic schema 经 `python scripts/export_openapi.py` 导出为 `platform/backend/openapi.json`（入库，CI 查漂移），`npm run gen:api` 再由它生成 `src/types/api.gen.ts` 供前端消费，字段漂移在 vue-tsc 编译期暴露；两份生成物一起提交。
审计字段由 `schemas.AuditMixin` 单一声明，7 个 Out schema 继承；生成物退化为 unknown 的嵌套结构仍手写，原因见 `api/index.ts` 类型段头注释。
错误契约显式化：拦截器把一切失败规整为 `ApiError`（message 必为后端 detail），视图 catch 只读 `e.message`。

## Testing

```bash
# 依赖：生产依赖按锁文件安装，开发 / 测试工具另有一份清单
pip install --require-hashes -r platform/backend/requirements.lock
pip install -r platform/backend/requirements-dev.txt

cd platform/backend
python -m pytest tests/ -q          # 3263 passed, 1 skipped
python -m ruff check --select F .   # 与 CI backend-lint 同口径
python -m mypy app                  # 与 CI backend-check 同口径（0 错误基线）
python ../../scripts/export_openapi.py --check   # 接口变了要重新导出 openapi.json
cd ../frontend && npx vue-tsc --noEmit   # 与 CI frontend-lint 同口径
cd ../frontend && npm run test            # vitest 485 passed
```

提交时本地钩子会自动跑类型检查、ruff 与前端单测（`.pre-commit-config.yaml`）。
改了 `requirements*.txt` 之后要重新生成对应锁文件，方法见 [`scripts/check_lock.py`](scripts/check_lock.py) 的文件头。

测试布局（fake-db 单测，不依赖真实 MySQL）：

| 域 | 文件 | 覆盖 |
|---|---|---|
| 执行编排 | `test_execution_launcher.py` | 展开→提交→聚合编排 + ExecutionSpec 组装 |
| 执行引擎 | `test_execute_node.py` | 单节点管线 + 分层守卫 |
| 请求组装 | `test_prepare_request.py` | 骨架/四来源解析/SQL 参数注册/通配与类型强转/file 剥离与 headers 组装 |
| 请求发送 | `test_request_sender.py` | 分发/multipart/异常分类 + 防平行实现守卫 |
| 通知 | `test_notifier.py` | 门控开关/单条与聚合通知/环境查无 |
| 拓扑排序 | `test_dag_executor_topo.py` | Kahn 排序唯一实现（执行/数据集共用） |
| 测试套件 → 执行方案 | `test_plans.py` | 方案 CRUD/成员保存校验/combo 并行提交/chain 轮次传参与失败阻断/内嵌定时 |
| 参数解析 | `test_param_resolver.py` | 四来源取值（constant 容器/ref 跨节点/func 引用入参/SQL 列选取与注册）+ `{{}}` 占位渲染转义 |
| 变量注册表 | `test_variables.py` | 命名空间隔离/引用取不到即失败/旧语法不匹配/order_params 参数拓扑与环检测 |
| 保存校验 | `test_validation.py` | 悬空引用/未知节点与函数/依赖环/旧语法残留拒绝保存并定位参数 |
| 续跑与重放 | `test_{resume_executor,orchestration_fingerprint,report_context}.py` | 结构指纹锁定/续跑起点定位/报告虚拟上下文 seed 还原 |
| crud 域 | `test_{users,auth,executions}_domain.py` | 首管理员/最后管理员保护/登录失败不写库等 |
| 登录限速 | `test_login_throttle.py` | 按「账号 + 来源地址」和按来源地址分别计数/窗口衰减/Retry-After 倒数/内存上限（路由层的状态码与「别的地址照常能登」在 `tests/routers/test_auth_routes.py`） |
| 令牌作废 | `test_token_revocation.py` | 自己改密 / 强制改密 / 重置密码 / 升降角色 / 编辑用户后旧令牌失效；发版前签发的旧令牌 |
| 请求体上限 | `test_body_limit.py` | 超了不再往下读、回 413（含 ASGI 层的读停在哪一块，和真实中间件栈上的状态码） |
| 项目归属 | `test_ownership_routes.py` | 删除项目 / 环境、吊销密钥、清理执行记录只有管理员或项目创建人能做；移交归属（迁移回填在 `test_migrations.py`） |
| 出站访问策略 | `test_outbound.py` | 环回 / 云元数据地址默认不连、可选白名单、域名先解析再判；HTTP（含重定向）/ 数据库 / 企微 / 邮件四个出口 |
| 密钥落库加密 | `test_secret_box.py`、`test_encrypt_secrets_script.py` | 写库时加密、读出来解开、存量明文、口令不对时按环境列出；转换脚本的试运行 / 加密 / 解密 / 备份 / 恢复 |
| 数据驱动 | `test_{dataset_copy_merge,dataset_service,param_semantics,execution_expand}.py` | 复制与覆盖合并/单套语义/参数语义/行展开 |
| 报告导出 | `test_report_export.py` | CSV/HTML 契约 |
| schema | `test_audit_mixin.py` | 审计字段继承 + Out 契约 |

## Tech Stack

FastAPI · SQLAlchemy 2.0 · Pydantic 2 · Alembic · PyMySQL ｜ Vue 3.5 · Element Plus · Vue Flow · Pinia · Vite · openapi-typescript

## FAQ

- **uvicorn 无 access log** — `alembic/env.py` 的 `fileConfig()` 需设 `disable_existing_loggers=False`
- **路由切换后页面空白** — 顶层 `<router-view>` 不可加 `:key="route.path"`，会触发 MainLayout 重挂载丢状态

## License

[MIT](LICENSE)
