"""
fin-api-test 平台后端入口。

启动方式（在 platform/backend 目录下）：
    # 方式一：使用 .env 文件（推荐，python-dotenv 自动加载）
    #   先复制 .env.example 为 .env，填写真实配置，然后：
    python -m uvicorn app.main:app --port 8001

    # 方式二：通过系统环境变量
    set JWT_SECRET_KEY=你的随机密钥
    python -m uvicorn app.main:app --reload --port 8001

环境变量全部在 core/settings.py 里读取和校验（.env 也在那里加载）。
"""
import re
import logging
import secrets
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import auth as auth_module
from . import crud, models
from .core import APP_VERSION
from .core.errors import register_error_handlers
from .core.settings import settings
from .core import secret_box
from .services.environment_secrets import environments_with_unopenable_secrets
from .crud import executions as exec_domain
from .crud.executions import (
    STOPPED_IN_QUEUE,
    STOPPED_WHILE_RUNNING,
    fail_stale_running_executions,
)
from .database import SessionLocal, check_schema, init_db
from .engine.progress import execution_progress
from .json_safe import BigintSafeJSONResponse
from .routers import (
    api_keys,
    apis,
    auth,
    datasets,
    environments,
    executions,
    field_dictionaries,
    files,
    health,
    home,
    operation_logs,
    plans,
    projects,
    reports,
    schedules,
    testcases,
    users,
    versions,
)
from .core.body_limit import BodySizeLimit
from .core.logging import RequestContextMiddleware, setup_logging
from .runtime.launch import get_supervisor
from .services.scheduler import scheduler_service

logger = logging.getLogger(__name__)



def _docs_urls(docs_enabled: bool) -> dict:
    """交互式文档与 OpenAPI 的地址。它们免登录可达（安全审计 S15）：公开实例用
    DOCS_ENABLED=false 整个关掉，内网保留。"""
    if docs_enabled:
        return {"docs_url": "/docs", "redoc_url": "/redoc", "openapi_url": "/openapi.json"}
    return {"docs_url": None, "redoc_url": None, "openapi_url": None}


app = FastAPI(
    title="fin-api-test 平台",
    description="API 测试平台：DAG 编排 + 可视化断言/提取 + 结构化报告",
    version=APP_VERSION,
    **_docs_urls(settings.docs_enabled),
    # 自定义响应类：把超出 JS 安全整数范围的大整数（如雪花 ID）序列化为字符串，
    # 避免前端 JSON.parse 精度丢失（343557272766513152 → 343557272766513150）
    default_response_class=BigintSafeJSONResponse,
)

# CORS 白名单（CORS_ORIGINS，逗号分隔）：未配置时默认仅允许本地前端开发
# 注意：allow_origins 不能用 "*" 与 allow_credentials=True 同时使用，浏览器会拒绝
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(settings.cors_origins),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 请求体大小上限（core/body_limit.py，审计 SEC-10）：上传接口只管单个文件的大小，而表单解析
# 在路由之前就把整个请求体收下了。这里在读的时候数着字节数，超了立刻停、回 413。
# 上限 = 单个文件的上限 + 1MB 的表单开销；调大 MAX_UPLOAD_SIZE_MB 时，前面 nginx 的
# client_max_body_size 要跟着调。
#
# 必须注册在下面那个 @app.middleware("http") 之前：后注册的在外层，超限异常要能原样送到
# FastAPI 的异常处理。被套在 BaseHTTPMiddleware 外面时，异常穿过它的任务组会被包成
# ExceptionGroup，FastAPI 只当是「解析请求体出错」回 400
# （tests/test_body_limit.py 在真实的中间件栈上守着这一点）
app.add_middleware(BodySizeLimit, max_bytes=(settings.max_upload_size_mb + 1) * 1024 * 1024)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    """基础安全响应头（安全审计 S13）。

    - X-Content-Type-Options: 浏览器不得嗅探类型（下载/预览的文件按声明的类型处理）
    - X-Frame-Options: 管理界面禁止被嵌进 iframe（防点击劫持）
    - Referrer-Policy: 同源即可，不向外站泄露完整地址
    CSP 暂不加：Element Plus 与 Vite 产物大量使用内联样式，需要先梳理再收紧。
    """
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    return response


# 请求 ID + 访问日志（core/logging.py）。最后注册 = 最外层：异常处理器产生的响应也经过它
app.add_middleware(RequestContextMiddleware)


# 全局错误处理器（core/errors.py）：422 折叠成中文一句话；业务错误带错误码；
# 数据库约束冲突回 409 通用文案，值放不进列（超长、越界）回 400 并点名哪一列；
# 未捕获异常只回「内部错误 + 请求 ID」，堆栈和 SQL 留在服务端日志
register_error_handlers(app)


def _check_config():
    """启动前校验配置：有问题就中断启动（例如没设 JWT 密钥，不能拿空密钥跑起来）。
    所有问题一次列全——改一个、重启、再报下一个，是最折磨人的失败方式。"""
    problems = settings.problems()
    if problems:
        msg = "\n[启动失败] 配置不正确：\n" + "\n".join(f"  - {p}" for p in problems) + "\n"
        sys.stderr.write(msg)
        raise RuntimeError(msg)


def _unopenable_secrets_report(db) -> str | None:
    """库里有密文、口令却解不开的环境清单；没有就返回 None"""
    broken = environments_with_unopenable_secrets(db)
    if not broken:
        return None
    return "；".join(f"#{env_id} {name}（{', '.join(columns)}）" for env_id, name, columns in broken)


def _report_unopenable_secrets():
    """口令没配 SECRETS_KEY、换了、或库里换进了别人的库：这些环境上的执行会失败（拿密文当口令去用），
    界面上却只看到 ******。启动时按环境报出来，不然无从判断范围"""
    db = SessionLocal()
    try:
        listed = _unopenable_secrets_report(db)
    except Exception as e:  # noqa: BLE001  自查失败不影响启动
        logger.warning("[安全] 检查库里的密文时出错（忽略）: %s", e)
        return
    finally:
        db.close()
    if listed:
        logger.error("[安全] 库里有解不开的密文（SECRETS_KEY 没配或不对）。这些环境上的执行会失败，"
                     "需要找回口令或重新填密钥：%s", listed)


def on_startup():
    # 最先做：后面每一步的日志都要经过统一出口（级别、格式、请求 ID、脱敏）
    setup_logging(log_format=settings.log_format, level=settings.log_level,
                  log_http_traffic=settings.log_http_traffic)
    _check_config()
    _init_database()
    _check_schema()
    _ensure_default_admin()
    _report_unopenable_secrets()
    _cleanup_old_executions()
    # 启动对账：单 worker 部署下，库里残留的「排队中 / 执行中」记录只可能属于上一个进程
    # （执行线程已随进程消失）。多 worker 时不做——别的进程可能真有执行在跑
    if settings.single_worker:
        _reconcile_running_executions()
    # 定时任务调度器：未安装 APScheduler 时优雅降级（available=False，功能关闭不报错）
    scheduler_service.start()


def _init_database():
    """建表 / 迁移。连不上库、账号没权限、迁移出错时服务必须起不来——半可用的服务比不可用更危险
    （接口全 500，而人以为什么都好）；部署脚本重启后会请求健康检查，当场判失败。
    异常照旧抛出（启动中断），但先用一句话写明原因：SQLAlchemy 的异常带 orig（驱动原始报错），
    它才是原因所在；只取第一行，驱动报错里不会带密码"""
    try:
        init_db()
    except Exception as e:
        reason = getattr(e, "orig", None) or e
        logger.error("[启动失败] 数据库初始化失败（连不上、账号无权限或迁移出错）：%s",
                     str(reason).splitlines()[0][:300])
        raise


def _check_schema():
    """迁移跑完之后对一次账：模型里有、库里没有的表和列说明迁移没写到最新。
    不中断启动（那会让一次发版直接下线），但必须留下带表名列名的警告，/api/health 里也能看出来。"""
    result = check_schema()
    if not result["ok"]:
        logger.warning("[结构对账] 模型与库结构不一致（迁移没写到最新？）。缺表：%s；缺列：%s",
                       result["missing_tables"], result["missing_columns"])
    return result


def _progress_of(db, record):
    """在跑过的那几条：按已落库的步骤补算「跑到哪了」（通过数、未执行的节点），写进摘要。

    执行线程自己收尾时才写这份统计；被重启 / 停机打断时线程来不及写——没有它，续跑找不到起点
    （已落库的步骤都是成功的，看起来「没有可续跑的节点」），首页卡片也只能显示 0/0。
    算不出来（用例已删、编排读不了）就返回 None，摘要只写原因。"""
    case = crud.get_testcase(db, record.case_id) if record.case_id else None
    if not case:
        return None
    succeeded = {node_id for (node_id,) in db.query(models.StepRecord.node_id)
                 .filter(models.StepRecord.execution_id == record.id,
                         models.StepRecord.status == "success")}
    try:
        return execution_progress(case.dag_config, succeeded)
    except Exception:
        logger.warning("[执行中断] 执行 #%s 的进度补算失败（摘要只写原因）", record.id, exc_info=True)
        return None


def _reconcile_running_executions():
    """启动时把上一个进程遗留的「排队中 / 执行中」记录收尾成 interrupted（否则永远停在那里）；
    在跑过的记录补上进度，编排指纹仍在的可以续跑"""
    db = SessionLocal()
    try:
        count = fail_stale_running_executions(db, summarize=_progress_of)
        if count:
            logger.info("[启动对账] 上次运行遗留 %s 条未结束的执行记录，已标记为已中断（可续跑）", count)
    except Exception as e:
        logger.warning("[启动对账] 处理遗留执行记录失败（忽略）: %s", e)
        db.rollback()
    finally:
        db.close()


def _drain_executions():
    """优雅停机时收尾在途执行（执行主管关着时无事可做：旧做法的线程池关掉就不管了）。
    systemd 的 TimeoutStopSec 要大于宽限期（见 fin-api-test.service），否则进程会在等待中被硬杀。"""
    if not settings.execution_supervisor:
        return

    def interrupt(execution_ids, _phase):
        # 「阶段」只是主管那一眼的判断：原因按每条记录当时的状态写（见 interrupt_executions）
        db = SessionLocal()
        try:
            exec_domain.interrupt_executions(
                db, execution_ids, running=STOPPED_WHILE_RUNNING, queued=STOPPED_IN_QUEUE,
                summarize=_progress_of)
        except Exception as e:
            logger.warning("[优雅停机] 标记未结束的执行时出错（忽略）: %s", e)
        finally:
            db.close()

    outcome = get_supervisor().shutdown(grace_seconds=settings.shutdown_grace_seconds, interrupt=interrupt)
    logger.info("[优雅停机] 执行收尾：排队中被中断 %s 条，等满 %s 秒仍未结束 %s 条",
                outcome["queued"], settings.shutdown_grace_seconds, outcome["running"])


def on_shutdown():
    # 先停调度器（不再产生新的触发），再让执行主管收尾：停止接单 → 排队中的标成已中断
    # → 等在途的跑完（最多 SHUTDOWN_GRACE_SECONDS 秒）→ 到点仍在跑的标成已中断
    scheduler_service.shutdown()
    _drain_executions()


@asynccontextmanager
async def lifespan(_: FastAPI):
    """启动 / 停机流程（取代已弃用的 on_event）。两段都是同步函数，放进线程池跑；
    停机时在这里等在途执行跑完（最多宽限期那么久）。

    停机放进 finally：服务期间出异常、或者进程被强制退出（事件循环收尾时取消这个任务），
    也照样停调度器、收尾在途执行——和 on_event 的默认行为一致。不这样做的话，这些场景下
    在途的执行没人收尾，只能等下次启动对账"""
    if not secret_box.box.enabled:
        logger.warning("[安全] 没有配置 SECRETS_KEY：环境里的数据库密码、登录口令等仍以明文落库"
                        "（配置方法见 docs/DEPLOYMENT.md「密钥落库加密」）")
    await run_in_threadpool(on_startup)
    try:
        yield
    finally:
        await run_in_threadpool(on_shutdown)


app.router.lifespan_context = lifespan


def _cleanup_old_executions(days: int = 30):
    """启动时自动清理指定天数前的执行记录（含步骤和断言），避免数据库无限膨胀"""
    from datetime import datetime, timedelta
    cutoff = datetime.now() - timedelta(days=days)
    db = SessionLocal()
    try:
        old_execs = db.query(models.ExecutionRecord).filter(
            models.ExecutionRecord.started_at < cutoff
        ).all()
        count = len(old_execs)
        for exec_obj in old_execs:
            db.delete(exec_obj)
        if count > 0:
            db.commit()
            logger.info("[启动清理] 已自动清理 %s 条 %s 天前的执行记录", count, days)
    except Exception as e:
        logger.warning("[启动清理] 清理执行记录失败（忽略）: %s", e)
        db.rollback()
    finally:
        db.close()


def _initial_admin_password() -> tuple[str, bool]:
    """初始管理员口令：优先取环境变量 ADMIN_INITIAL_PASSWORD，未配置则随机生成。

    返回 (口令, 是否随机生成)。随机口令保证同时含字母与数字（满足强度规则）。
    不再使用固定默认值 admin123——它写在公开仓库里，且强制改密过去只靠前端
    （安全审计 S5）。"""
    configured = settings.admin_initial_password
    if configured:
        return configured, False
    for _ in range(64):
        candidate = secrets.token_urlsafe(12)
        if re.search(r"[A-Za-z]", candidate) and re.search(r"[0-9]", candidate):
            return candidate, True
    return "Fin" + secrets.token_hex(6), True  # 理论上走不到的兜底


def _ensure_default_admin():
    """首次启动且无用户时，创建初始管理员 admin。

    口令见 _initial_admin_password；随机生成的口令只在启动日志里显示这一次。
    该账号 must_change_password=True，且后端强制改密（auth._require_password_changed）：
    改密之前，除登录、取当前用户、改密、头像外的接口一律 403。"""
    db = SessionLocal()
    try:
        if db.query(models.User).count() == 0:
            password, generated = _initial_admin_password()
            ok, msg = auth_module.validate_password_strength(password)
            if not ok:
                raise RuntimeError(f"[启动失败] ADMIN_INITIAL_PASSWORD 不符合口令规则：{msg}")
            admin = models.User(
                username="admin",
                password_hash=auth_module.hash_password(password),
                name="管理员",
                role="admin",
                must_change_password=True,
            )
            db.add(admin)
            db.commit()
            if generated:
                print("[启动] 已创建初始管理员 admin，初始密码（只显示这一次，请登录后立即修改）：")
                print(f"       {password}")
    finally:
        db.close()


# 前端构建产物（platform/frontend/dist）：存在则由本服务同源托管，前端 /api 相对路径直接生效，无需 CORS
_FRONTEND_DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"
_HAS_FRONTEND = (_FRONTEND_DIST / "index.html").is_file()


# 根路由不进 OpenAPI：否则接口文档会随「本机有没有前端构建产物」而变——开发机上有 dist（不注册根路由），
# CI 的干净检出里没有（注册），同一个提交的漂移检查结果就不一样
@app.get("/", include_in_schema=False)
def root():
    if _HAS_FRONTEND:
        return FileResponse(_FRONTEND_DIST / "index.html")
    return {"name": "fin-api-test 平台", "version": APP_VERSION,
            "health": "/api/health", "docs": "/docs" if settings.docs_enabled else None}


app.include_router(health.router)
app.include_router(auth.router)
app.include_router(api_keys.router)
app.include_router(users.router)
app.include_router(operation_logs.router)
app.include_router(projects.router)
app.include_router(environments.router)
app.include_router(apis.router)
app.include_router(apis.group_router)
app.include_router(testcases.router)
app.include_router(testcases.group_router)
app.include_router(schedules.router)
app.include_router(plans.router)
app.include_router(datasets.router)
app.include_router(versions.router)
app.include_router(executions.router)
app.include_router(home.router)
app.include_router(reports.router)
app.include_router(field_dictionaries.router)
app.include_router(files.router)
app.include_router(files.category_router)


if _HAS_FRONTEND:
    # 静态资源（vite 产物默认在 dist/assets）用 StaticFiles 获得 ETag/304
    _assets_dir = _FRONTEND_DIST / "assets"
    if _assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=_assets_dir), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    def spa_fallback(full_path: str):
        """前端 history 路由兜底：命中的静态文件直接返回，其余一律回 index.html"""
        if full_path:
            candidate = _FRONTEND_DIST / full_path
            # 防路径穿越：解析后必须仍在 dist 目录内
            if candidate.is_file() and _FRONTEND_DIST in candidate.resolve().parents:
                return FileResponse(candidate)
        return FileResponse(_FRONTEND_DIST / "index.html")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host="0.0.0.0", port=8001, reload=True)  # 8001：前端开发服务器代理的目标
