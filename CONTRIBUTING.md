# 贡献指南 / Contributing

感谢关注 fin-api-test！欢迎通过 Issue、Discussion 与 Pull Request 参与共建。

## 开发环境

```bash
git clone https://github.com/zl2237/fin-api-test.git
cd fin-api-test

# 后端（Python 3.12+）
python -m venv .venv && .venv\Scripts\activate      # Linux/macOS: source .venv/bin/activate
pip install --require-hashes -r platform/backend/requirements.lock  # 平台生产依赖：与部署装的是同一份
pip install -r platform/backend/requirements-dev.txt               # 测试与类型检查工具
pre-commit install                                                 # 本地提交前检查（可选）
cd platform/backend
cp .env.example .env        # 填写本机 MySQL 与 JWT_SECRET_KEY；本地要看 /docs 需 DOCS_ENABLED=true
python -m uvicorn app.main:app --port 8001

# 前端（Node 22+，与 CI / Dockerfile 对齐；nvm 用户见 platform/frontend/.nvmrc）
cd ../frontend
npm install && npm run dev   # http://localhost:5173
```

## 提交前自查（与 CI 同口径）

```bash
# 仓库根
python scripts/check_lock.py                    # 改过依赖？requirements.lock / requirements-dev.lock 要覆盖对应清单且带哈希

# platform/backend 下
python -m ruff check --select F .
python -m mypy app
python ../../scripts/export_openapi.py --check   # 接口有变动：去掉 --check 重新导出并提交 openapi.json
python -m pytest tests -q --cov=app --cov-report=   # 全量 fake-db 单测 + 覆盖率数据（下面两条卡门槛，与 CI 同值）
python -m coverage report --skip-covered --fail-under=93                         # 整体覆盖率，只升不降
python -m coverage report --include="*/routers/*" --skip-covered --fail-under=99  # 路由层覆盖率，只升不降

# platform/frontend 下
npx vue-tsc --noEmit
npm run test
```

装了 pre-commit 的话，提交时会自动跑其中的类型检查、ruff、前端单测和密钥指纹扫描。

## 界面冒烟（改前端后跑一次）

`scripts/ui_smoke.py` 是仓库自己的端到端冒烟：起一个 Vite 开发服务器、拦截全部 `/api` 请求返回固定数据，
逐条断言「界面在给定接口行为下应该长什么样」。不连后端、不碰真实数据，也不进 CI（浏览器依赖太重）；
改了前端某处行为，它守的规则被破坏时这里会红。

```bash
pip install -r platform/backend/requirements-dev.txt   # 里面有 playwright
python -m playwright install chromium

cd platform/frontend && npx vite --host 127.0.0.1 --port 5199 --strictPort   # 终端 1
python scripts/ui_smoke.py http://127.0.0.1:5199                             # 终端 2，结尾给 N/N passed
```

冒烟项随批次增加（界面新行为要在这里补一条守着）；拦截的假数据与断言都在脚本里，改接口形状时同步。

## 排障入口

- 健康检查：`GET /api/health`（免登录）——数据库不可用返回 503；模型与库结构有出入时状态为 `degraded`；`executor` 是执行队列的排队 / 在跑条数
- 日志：统一进标准输出；每个请求带 `X-Request-ID`（响应头里能拿到），报错时提供给管理员即可在日志里对上——
  同一个 ID 能找到访问日志、带完整堆栈（已脱敏）的错误日志
- 出站请求 / 响应体、业务库 SQL 默认**不进日志**（里面有被测系统的口令和业务数据）：`LOG_HTTP_TRAFFIC=true` 才记，排障时临时打开
- 写日志一律用 `logging`，每个模块 `logging.getLogger(__name__)`；`core/logging.py` 的 `TRAFFIC_LOGGERS` 是出站流量
  那几个模块的名单，`setup_logging` 按它压级别——别在名单之外的模块里重复记这些内容
- 配置：全部环境变量只在 `platform/backend/app/core/settings.py` 里读取与校验，清单见 `.env.example`

## 架构约定（由测试守卫，提交前请确认未破坏）

精简版（给 AI 辅助开发用的同一套规矩）在仓库根的 `AGENTS.md`。

- 分层：`routers`（薄）→ `crud`（域模块）→ `services`（业务编排）→ `engine`（DAG 执行引擎）；执行线程与队列只在 `runtime/`（执行主管）——业务代码经 `services/execution_launcher.py` 提交执行，不自己建线程池
- 单点实现：HTTP 请求发送（`services/request_sender.py`）、执行编排（`services/execution_launcher.py`）、
  请求组装（`engine/prepare_request.py`）、参数四来源解析（`engine/param_resolver.py`）、
  拓扑排序（`engine/topo.py`）各只有一份实现
- 引擎不持有数据库会话，也不反向 import 路由层；`StepResult` 事件经注入的出口（`ExecutionIO`）落库，引擎可脱离 DB 测试
- 现有违规按文件登记基线、只许减少（`tests/test_architecture.py`）：`print`、函数内延迟 import、
  路由直接写库、`engine` 依赖 `services` / `crud`、`crud` 依赖 `services`。新增会让测试失败，变少了按提示调低基线
- `app/` 直接 import 的第三方包必须写进 `platform/backend/requirements.txt`（`tests/test_lock_file.py` 守着）
- 路由层测试放 `tests/routers/`，用 `app_client` 夹具走真实应用。会在后台跑的调用（提交执行、重放、续跑、
  定时任务）必须用替身截断：`conftest.py` 不许测试留下还在跑的线程（Linux 上那是整个测试进程段错误）。测试自己起线程、自己收尾的，声明 `own_threads` 夹具
- 涉及数据库结构变更：新增 Alembic 迁移，并保证全新库可直接初始化；`tests/test_migrations.py` 守着
  「把上一个版本的库升到最新之后，结构等于模型」——新迁移缺一列、少一个索引会在那里失败
  （整条历史迁移链不能从空库跑通，全新库走的是建表 + 标记最新）

## 提交规范

使用 Conventional Commits（类型 + 中文描述均可）：

```
feat: 测试套件串行执行与共享变量白名单
fix(frontend): 数据集行编辑对象字段显示 [object Object]
docs: README 同步数据驱动能力
```

## PR 流程

1. Fork 或建分支，完成开发与自查
2. 提交 PR 并填写模板中的 Checklist
3. CI（后端单测 / ruff / vue-tsc / 前端构建）全部通过后合并

## 报告问题

- 可复现 Bug：[Issue](https://github.com/zl2237/fin-api-test/issues/new?template=bug_report.md)
- 安全漏洞：见 [SECURITY.md](SECURITY.md)
- 使用问题与想法：[Discussions](https://github.com/zl2237/fin-api-test/discussions)
