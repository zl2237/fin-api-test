"""平台后端测试全局配置。

在导入 app 模块前设置必要环境变量，避免 database.py / auth.py 模块加载失败。
"""
import logging
import os
import threading
import time

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool

# auth.py 模块加载时读取 JWT_SECRET_KEY
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-unit-test-only")
# database.py 模块加载时构建 DATABASE_URL 需要 DB_PASSWORD（不会实际连库）
os.environ.setdefault("DB_PASSWORD", "test")
# 测试进程不加载开发机上的 .env：core/settings.py 在导入时读它，不关掉的话
# 本机 .env 里的配置会漏进测试，结果因机器而异
os.environ.setdefault("PYTHON_DOTENV_DISABLED", "1")
# 文档入口默认关闭；测试进程显式打开，用来验证「打开时」的真实应用（关闭时另建最小应用验证）
os.environ.setdefault("DOCS_ENABLED", "true")


def _memory_sqlite_engine() -> Engine:
    """内存 SQLite 引擎，外键约束打开。

    SQLite 默认不检查外键——不开的话，「删除被引用的数据时报错」这一整类缺陷
    （MySQL 上是 1451 / 1452）在测试里永远复现不出来，线上才炸。
    StaticPool 让多线程共用同一个内存库：并发场景的测试需要它。"""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)

    @event.listens_for(engine, "connect")
    def _enforce_foreign_keys(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    return engine


@pytest.fixture(name="make_sqlite_engine")
def make_sqlite_engine_fixture():
    """测试建库一律经它（tests/test_architecture.py 守着不许自己 create_engine）：

        def db(make_sqlite_engine):
            engine = make_sqlite_engine()
            models.Base.metadata.create_all(engine)
            session = sessionmaker(bind=engine)()
            yield session
            session.close()
    """
    return _memory_sqlite_engine


# ---- 测试不得留下还在跑的线程 ----
# 后台线程（执行线程池、定时任务）若在测试结束后还在查库，夹具收尾时 engine.dispose() 会关掉它脚下的
# SQLite 连接：Windows 上多半侥幸无事，Linux 上是整个测试进程段错误（CI 上跑的就是 Linux）。
# 所以在夹具收尾之前先等测试期间新起的线程结束（有上限），之后照常收尾，并把这个测试判为失败。
# （在收尾前直接抛异常拦不住夹具收尾——它只会被挪到下一个测试开始的时候，那时线程可能还活着。）
_THREADS_AT_START = pytest.StashKey[set[int]]()
_THREAD_WAIT_SECONDS = 30.0
_THREAD_LEAK_HINT = ("测试留下了后台线程。会在后台跑的调用（提交执行、重放、续跑、定时任务、通知）"
                     "都要用替身截断，见 tests/routers/test_executions_routes.py 的 launches 夹具")
# 不算泄漏的线程：FastAPI 用线程池跑同步路由函数（anyio 的工作线程），响应发完以后它们还会空闲
# 一小会儿才退出。它们是框架自己的，之后不会再碰测试的库；不排除的话守卫会时不时误报。
# 按名字认——anyio 起这些线程时名字是写死的
_FRAMEWORK_WORKER_THREADS = {"AnyIO worker thread"}


def _new_threads(before: set[int]) -> list[threading.Thread]:
    return [t for t in threading.enumerate()
            if t.is_alive() and t.ident not in before and t.name not in _FRAMEWORK_WORKER_THREADS]


def _wait_for_threads(before: set[int], limit: float) -> list[threading.Thread]:
    """等测试期间新起的线程结束，最多 limit 秒；返回等完还在跑的"""
    deadline = time.monotonic() + limit
    while True:
        alive = _new_threads(before)
        if not alive or time.monotonic() >= deadline:
            return alive
        time.sleep(0.02)


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_setup(item):
    item.stash[_THREADS_AT_START] = {t.ident for t in threading.enumerate()}
    yield


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_teardown(item):
    """在夹具收尾之前检查。还有线程在跑就先等它们结束（免得收尾关引擎时它们正在查库）；
    几秒内自己结束的同样算失败——换个慢一点的机器它就来不及结束。
    声明了 own_threads 夹具的测试除外：它的线程由自己的夹具负责收尾（夹具收尾晚于本检查）。"""
    before = item.stash.get(_THREADS_AT_START, None)
    if before is None or item.stash.get(_THREADS_OWNED_BY_TEST, False):
        yield
        return
    alive = _new_threads(before)
    stuck = _wait_for_threads(before, _THREAD_WAIT_SECONDS) if alive else []
    yield
    if alive:
        pytest.fail(f"{_THREAD_LEAK_HINT}；{'等了 30 秒仍在运行' if stuck else '收尾前已等它结束'}："
                    f"{[t.name for t in alive]}", pytrace=False)


_THREADS_OWNED_BY_TEST = pytest.StashKey[bool]()


@pytest.fixture()
def own_threads(request):
    """给有意起线程的测试用：线程由测试自己的夹具负责收尾，上面的守卫不把它判成泄漏。
    不声明的话，测试一留下线程就会失败（见 tests/test_supervisor.py 的用法）"""
    request.node.stash[_THREADS_OWNED_BY_TEST] = True


@pytest.fixture(autouse=True)
def _fresh_login_throttle():
    """登录限速的状态在进程内存里（core/login_throttle.py），应用又是全进程共用一个：不在每个用例
    前后清零的话，前一个用例的失败次数会算到后一个头上"""
    from app.core import login_throttle

    login_throttle.throttle.reset()
    yield
    login_throttle.throttle.reset()


@pytest.fixture(autouse=True)
def fresh_execution_supervisor():
    """执行主管是进程内单例，停机（测试里进出 TestClient 的 with）之后不再接单。
    每个测试从干净的一个开始，免得前一个测试的停机把后面的提交全拒了。"""
    from app.runtime import launch

    launch.reset_supervisor()
    yield
    launch.reset_supervisor()


@pytest.fixture()
def restore_root_logger():
    """core/logging.setup_logging 会接管根 logger（启动流程里会调用）：测完还原，不影响 pytest 的日志捕获。"""
    root = logging.getLogger()
    access = logging.getLogger("uvicorn.access")
    from app.core.logging import TRAFFIC_LOGGERS

    traffic = {name: logging.getLogger(name).level for name in TRAFFIC_LOGGERS}
    saved = (list(root.handlers), root.level, access.propagate, traffic)
    yield
    for handler in list(root.handlers):
        root.removeHandler(handler)
    for handler in saved[0]:
        root.addHandler(handler)
    root.setLevel(saved[1])
    access.propagate = saved[2]
    for name, level in saved[3].items():
        logging.getLogger(name).setLevel(level)


@pytest.fixture()
def app_client(make_sqlite_engine, monkeypatch):
    """真实应用（app.main:app）跑在一次性 SQLite 库上；请求一律视为已登录的管理员 tester。

    走完整的栈：请求 ID 与访问日志中间件、全局错误处理器、各路由。只有两样被替换：
    数据库（SessionLocal → 内存 SQLite，开外键约束）和登录（get_current_user → 替身用户）。
    不触发 startup；需要启动流程的测试自己 `with client:`（见 tests/test_startup.py）。
    """
    from types import SimpleNamespace

    from fastapi.testclient import TestClient
    from sqlalchemy.orm import sessionmaker

    from app import database, models
    from app.auth import get_current_user
    from app.main import app
    from app.runtime import execution
    from app.services import scheduler

    engine = make_sqlite_engine()
    models.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    # get_db 每次请求从 database.SessionLocal 取会话；后台执行、调度器各自按名导入了它
    for module in (database, execution, scheduler):
        monkeypatch.setattr(module, "SessionLocal", factory)
    monkeypatch.setattr(database, "engine", engine)

    # must_change_password 要显式给：列上的默认值只有入库才有，临时对象上是 None，
    # 回显当前用户的接口（/api/auth/me）会因为校验不过而 500
    user = models.User(id=1, username="tester", name="测试员", role="admin", must_change_password=False)
    app.dependency_overrides[get_current_user] = lambda: user
    try:
        yield SimpleNamespace(app=app, client=TestClient(app, raise_server_exceptions=False),
                              factory=factory, engine=engine, user=user, get_current_user=get_current_user)
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        engine.dispose()
