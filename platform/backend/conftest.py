"""平台后端测试全局配置。

在导入 app 模块前设置必要环境变量，避免 database.py / auth.py 模块加载失败。
"""
import logging
import os
import sys
from pathlib import Path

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

# 仓库根加入 sys.path（与 app/path_setup.py 同法）：app.services.notifier 等模块
# 延迟 import 的 utils.wecom_util 依赖根目录在路径上；不注入的话测试环境下
# `utils` 可能解析到其他项目的同名包（命名空间包），patch 目标解析会失败
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))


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


@pytest.fixture()
def restore_root_logger():
    """core/logging.setup_logging 会接管根 logger（启动流程里会调用）：测完还原，不影响 pytest 的日志捕获。"""
    root = logging.getLogger()
    access = logging.getLogger("uvicorn.access")
    saved = (list(root.handlers), root.level, access.propagate, logging.getLogger("utils.http_client").level)
    yield
    for handler in list(root.handlers):
        root.removeHandler(handler)
    for handler in saved[0]:
        root.addHandler(handler)
    root.setLevel(saved[1])
    access.propagate = saved[2]
    logging.getLogger("utils.http_client").setLevel(saved[3])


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
    from app.engine import runner
    from app.main import app
    from app.services import replay_service, scheduler

    engine = make_sqlite_engine()
    models.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    # get_db 每次请求从 database.SessionLocal 取会话；后台执行、重放、调度器各自按名导入了它
    for module in (database, runner, replay_service, scheduler):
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
