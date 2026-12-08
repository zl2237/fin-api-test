"""平台后端测试全局配置。

在导入 app 模块前设置必要环境变量，避免 database.py / auth.py 模块加载失败。
"""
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
