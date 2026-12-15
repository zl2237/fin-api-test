# AGENTS.md

写给所有开发者——包括用 AI 辅助开发的人——的仓库约定。只收「不知道就会做错」的事；
完整的开发环境、自查命令和贡献流程见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 这个仓库是什么

`fin-api-test`：API 测试平台（FastAPI + Vue 3），团队内部使用。

```
platform/backend     后端：app/（api 服务）、tests/、alembic/、requirements.lock
platform/frontend    前端：Vue 3 + Element Plus + Vue Flow
scripts/             仓库级脚本：锁文件体检、OpenAPI 导出、提交前钩子的入口
docs/                部署手册、用户手册
```

本仓库自包含：代码、文档、注释、提交信息里不提别的仓库。

## 动代码之前

- 修 bug：先写一个能复现问题的失败测试，再修。
- 核心逻辑没有测试覆盖就不改；每个变更都要带测试。
- 只做手头这一件事。顺手发现的问题单独记到团队的待办里，不要在同一个变更里一起修。

## 提交之前（与 CI 同口径）

```bash
python scripts/check_lock.py                       # 仓库根：改过依赖就重新生成锁文件
cd platform/backend
python -m pytest tests -q --cov=app --cov-report=  # 全量测试 + 覆盖率数据
python -m coverage report --skip-covered --fail-under=93           # 整体覆盖率，只升不降
python -m coverage report --include="*/routers/*" --skip-covered --fail-under=99   # 路由层
python -m ruff check --select F .
python -m mypy app
python ../../scripts/export_openapi.py --check     # 接口变了要重新导出 openapi.json
cd ../frontend && npx vue-tsc --noEmit && npm run check:api && npm run test
```

CI 在 Linux + Python 3.12 上跑；本机是 Windows + 3.14 时全绿不代表 CI 全绿，合并前做一次 Linux 彩排。

## 架构约定（`tests/test_architecture.py` 守着，违反即测试失败）

- **依赖方向**：`routers` → `services` → `crud` → `models`；`core` 是基础设施，不依赖任何业务模块；
  `engine` 不反向依赖 `services` / `crud`。已有的违规按文件登记了基线，只许减少。
- **执行线程**：提交执行只走 `services/execution_launcher.py`（整批建记录 → 问队列 → 交给 `runtime/` 的执行主管）；别处不自己建线程池——线程总数有上限，绕过去就不受管。
- **执行配置**：引擎只读执行快照（数据类型在 `engine/snapshot.py`，`runtime/snapshot.py` 在开跑前加载），不在执行期查库读接口定义、环境、节点配置、用例——改了配置从下一条执行起生效，不影响正在跑的（文件中心的记录除外：带文件字段的请求发请求时才去库里取）。执行要用到新的配置字段，先加进快照；`dag_executor.py` 里出现配置表的模型，架构守卫会报错。
- **引擎与数据库**：`engine/` 只做计算，不 import sqlalchemy、模型、会话工厂和运行时（架构守卫守着）。它读写库只经注入的出口（`engine/events.py` 的 `ExecutionIO`；生产实现是 `runtime/persistence.py`，每个动作一个短会话）。一条执行的编排（排队结束、读快照、续跑准备、收尾、通知）在 `runtime/execution.py`，每个阶段一个短会话，别在一个会话里跨越整个执行；状态流转的写入在 `crud/executions.py`（`begin_execution`、`mark_execution_started`、`write_outcome`），都是带条件的 UPDATE。步骤的 JSON 字段落库前过上限（上限在 `runtime/persistence.py`，裁剪函数是 `core/json_budget.py`）；被截过的值只有前半截，不能拿来续跑重放、不能当续跑 / 重放的上下文——用 `is_truncated` 认顶层标记。
- **发请求**：只有 `services/request_sender.py` 一份实现，按接口自己的方法发（GET / DELETE 的入参走查询串，其余走请求体）。`HttpClient` 成功即 HTTP 2xx；要真实状态码读它的 `last_status_code`，别写死 200。
- **路由不写库**：路由只解析入参、调服务、返回响应；`db.add` / `db.commit` 留在 service / crud。
- **取消与等待**：引擎里的等待（重试间隔、节点间等待）一律写 `waits.pause()`，不写 `time.sleep`——这样「终止」能打断等待。执行只经执行主管提交，不自己起线程（断点续跑也是）；
记录的状态要落库时用带条件的 UPDATE（只改状态没变的行），终止、中断、收尾都是这么写的。
- **配置**：环境变量只在 `app/core/settings.py` 里读，新增配置同步 `.env.example` 和部署脚本的可选清单
  （`.gitlab-ci.yml` 的 `OPTIONAL_ENV_KEYS`；部署每次都重写 `.env`，漏掉的只配在服务器上会被抹掉——
  `tests/test_settings.py` 对账）。
- **日志**：用 `logging`，每个模块一个 logger，禁止 `print`。出站请求 / 响应体、业务库 SQL 默认不进日志
  （里面有被测系统的口令和业务数据），别在别的模块里重复记这些内容。日志里的凭证统一脱敏。
- **错误**：对外错误是 `{code, detail}`，`detail` 永远是一句给用户看的话；不把异常原文、SQL、堆栈回给前端。
- **测试**：路由层测试放 `tests/routers/`，用 conftest 的 `app_client`（真实应用 + 内存 SQLite）。会在后台跑的
  调用（提交执行、重放、续跑、定时任务）必须用替身截断——测试不许留下还在跑的线程。测试自己起线程、自己收尾的，声明 `own_threads` 夹具，否则线程守卫会把它判成泄漏。vitest 环境里 `el-form` 的校验从不判失败（真实浏览器里正常），行内校验要用真实浏览器验。
- **数据库**：结构变更走 Alembic，向前兼容。新迁移要能在 `tests/test_migrations.py` 里
  把上一个版本的库升到最新之后与模型一致。
- **验密码的接口**（登录、自助改密）：先 `throttle.admit(...)` 记一笔再去验，验对了 `cancel`；别写成「先查限速、
  验完再记」——并发的一批请求会全都先过查这一关。
- **密钥落库**：承载凭证的 JSON 列（环境的五个配置列、步骤记录的 `request_headers`）用 `EncryptedJSON("列名")`
  （`core/encrypted_json.py`），哪些键算密钥只在 `core/secret_fields.py` 改——下发脱敏和落库加密共用这一份规则，两边才不会走样。新承载凭证的列要同时加进 `SECRET_FIELDS`
- **出站请求**：平台对外只走四个出口（HTTP 会话的传输层 `core/http_client.py`——自己发请求一律用
  `guarded_session()`，重定向之后的每一跳也会被查；`core/db_client.py`、`core/wecom.py`、邮件 SMTP），都过 `core/outbound.policy`（环回 / 云元数据地址默认不连，可选白名单）。新加出口必须先过策略，不要直接 `requests.get` / 建连接
- **项目归属**：判断「谁能管这个项目」只走 `auth.can_manage_project` / `require_project_manager`（归属为空时看创建人），界面用 `utils/permissions.ts` 的同名函数决定给不给入口。新加「会伤到整个项目」的操作接在这两个函数上，别再各写一份 `role == "admin"`，也不要不判
- **登录令牌**：签发只走 `auth.create_token(user)`（令牌里带着账号的令牌版本）。改密码、重置密码、改角色这类「旧会话不该再有效」的地方要涨 `users.token_version`（`crud/users._retire_tokens`）；别在新接口里自己解析令牌内容。
- **上传文件**：类型只由 `services/file_helpers.content_type_for` 按扩展名定，别信客户端声明的 Content-Type；能预览的只有位图图片和 PDF，往 `IMAGE_TYPES` / `CONTENT_TYPES` 里加类型前先想清楚它能不能带脚本。
- **依赖**：`app/` 直接 import 的第三方包必须写进 `requirements.txt`；不 import 仓库外的任何本地模块。
- **接口文档**：`platform/backend/openapi.json` 是导出产物，跟着代码一起提交；前端类型 `platform/frontend/src/types/api.gen.ts` 由它生成（`npm run gen:api`），两份一起提交。
- **版本回滚**：原地恢复（`crud/versions.py`），不删了重建——接口 / 用例的 id 被画布、别的项目的节点、执行记录引用着，换了就对不上。回滚先过三道检查（别的项目的绑定、未结束的执行、被占用的编码），再和「回滚前自动快照」放进同一笔事务。

## 不要提交

`.env`、`platform/backend/backups/`、`docs/` 下的协议文档（`*说明.txt`）、任何真实密钥。
`scripts/secrets_guard.py` 是已知泄漏凭据的指纹扫描，提交前钩子会跑。

## 界面约定

- 知识点写进代码注释、tooltip、帮助弹窗和手册，不在页面上加常驻说明小字；保留后果确认、动态反馈和空状态。
- 破坏性操作的确认文案要列全连带删除的范围。
