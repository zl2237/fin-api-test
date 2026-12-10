"""启动流程与真实应用栈的冒烟测试。

真实的 app.main:app 跑在一次性 SQLite 库上，走完整的 startup → 请求 → shutdown。
本批改动了启动流程的每一环（日志初始化、配置校验、结构对账、初始管理员、调度器），
也改了请求经过的每一层（请求 ID 中间件、全局错误处理器、鉴权依赖），这里从外面整体验一遍。
"""
import asyncio
import logging
from dataclasses import replace

import pytest
from sqlalchemy.exc import OperationalError

from app import database
from app import main as app_main
from app import models
from app.routers import health as health_module
from app.services.scheduler import scheduler_service


@pytest.fixture()
def boot(app_client, monkeypatch):
    """把启动流程里会碰真实环境的几步换掉：迁移（用建表代替）、调度器（只记录调用）、健康检查用的库。"""
    calls = []
    monkeypatch.setattr(app_main, "SessionLocal", app_client.factory)
    monkeypatch.setattr(app_main, "init_db", lambda: models.Base.metadata.create_all(app_client.engine))
    monkeypatch.setattr(health_module, "engine", app_client.engine)
    # 调度器不真启动：只切换「在运行」的标志并记录调用（健康检查读这个标志）
    monkeypatch.setattr(scheduler_service, "_scheduler", None)
    monkeypatch.setattr(scheduler_service, "start", lambda: calls.append("start") or setattr(scheduler_service, "_scheduler", object()))
    monkeypatch.setattr(scheduler_service, "shutdown", lambda: calls.append("shutdown") or setattr(scheduler_service, "_scheduler", None))
    health_module.last_schema_check.clear()
    health_module.last_schema_check.update(ok=True, missing_tables=[], missing_columns={})
    return calls


@pytest.fixture()
def real_init_db(app_client, monkeypatch):
    """和 boot 一样截掉会碰真实环境的步骤，只有数据库初始化走真实的 init_db()：
    它会在本进程内执行 alembic/env.py，要验证的正是这一步会不会接管日志"""
    monkeypatch.setattr(app_main, "SessionLocal", app_client.factory)
    monkeypatch.setattr(database, "engine", app_client.engine)
    monkeypatch.setattr(health_module, "engine", app_client.engine)
    monkeypatch.setattr(scheduler_service, "_scheduler", None)
    monkeypatch.setattr(scheduler_service, "start", lambda: setattr(scheduler_service, "_scheduler", object()))
    monkeypatch.setattr(scheduler_service, "shutdown", lambda: setattr(scheduler_service, "_scheduler", None))
    health_module.last_schema_check.clear()
    health_module.last_schema_check.update(ok=True, missing_tables=[], missing_columns={})


class TestStartup:
    def test_fresh_database_comes_up_healthy(self, boot, app_client, restore_root_logger):
        with app_client.client as client:
            health = client.get("/api/health")
            assert health.status_code == 200
            assert health.json() == {
                "status": "ok", "version": app_main.APP_VERSION, "db": "ok",
                "scheduler": "running",
            "pool": {"size": None, "checked_out": None},
            "executor": {"mode": "supervisor", "queued": 0, "running": 0, "max_workers": 8, "max_queue": 200},
                "schema": {"ok": True, "missing_tables": 0, "missing_columns": 0},
            }
            assert health.headers["x-request-id"]
            assert client.get("/api/projects").json() == []

        assert boot == ["start", "shutdown"]
        with app_client.factory() as db:
            admin = db.query(models.User).one()
            assert (admin.username, admin.role, admin.must_change_password) == ("admin", "admin", True)

    def test_startup_refuses_to_run_with_missing_secrets(self, boot, app_client, restore_root_logger, monkeypatch):
        bad = replace(app_main.settings, jwt_secret_key="", db_password="")
        monkeypatch.setattr(app_main, "settings", bad)
        with pytest.raises(RuntimeError, match="JWT_SECRET_KEY"), app_client.client:
            pass
        assert boot == []  # 配置不合法就不该往下走：调度器没有启动

    def test_unreachable_database_stops_startup_and_says_why(self, boot, app_client, restore_root_logger, monkeypatch, capsys):
        def cannot_connect():
            raise OperationalError(
                "SELECT 1", {},
                orig=Exception("(2003, \"Can't connect to MySQL server on '10.0.0.9:3306'\")"))

        monkeypatch.setattr(app_main, "init_db", cannot_connect)
        capsys.readouterr()
        with pytest.raises(OperationalError), app_client.client:
            pass
        assert boot == []  # 库都连不上，不往下走到调度器
        lines = [line for line in capsys.readouterr().out.splitlines() if "[启动失败]" in line]
        assert len(lines) == 1
        assert "[启动失败] 数据库初始化失败" in lines[0]
        # 写的是驱动报错的第一行；不带 SQL 和堆栈（那些留在抛出的异常里）
        assert "Can't connect to MySQL server on '10.0.0.9:3306'" in lines[0]
        assert "SELECT 1" not in lines[0]

    def test_schema_drift_is_logged_and_visible_in_health(self, boot, app_client, restore_root_logger, monkeypatch, capsys):
        def init_with_a_missing_column():
            models.Base.metadata.create_all(app_client.engine)
            with app_client.engine.begin() as conn:
                conn.exec_driver_sql("ALTER TABLE projects DROP COLUMN description")

        monkeypatch.setattr(app_main, "init_db", init_with_a_missing_column)
        capsys.readouterr()
        with app_client.client as client:
            body = client.get("/api/health").json()
        out = capsys.readouterr().out
        assert body["status"] == "degraded"
        assert body["schema"] == {"ok": False, "missing_tables": 0, "missing_columns": 1}
        # 表名列名只进日志
        assert "[结构对账]" in out and "projects" in out and "description" in out

    def test_startup_log_goes_to_stdout_with_a_format(self, boot, app_client, restore_root_logger, capsys):
        capsys.readouterr()
        with app_client.client:
            pass
        out = capsys.readouterr().out
        assert "已创建初始管理员 admin" in out  # 初始口令仍是直接打印（不进日志，防脱敏误伤）

    def test_database_initialisation_does_not_take_over_the_logs(self, real_init_db, app_client, restore_root_logger, capsys):
        """init_db 会在本进程内执行 alembic/env.py，那里的 fileConfig 会把根 logger 的 handler 整个
        换成 Alembic 自己的（stderr、不脱敏、WARNING 起步）。不拦住的话，上线之后访问日志一条都不出、
        带凭证的告警原文落盘。启动流程的其它测试把 init_db 换成了建表，所以一直没发现"""
        capsys.readouterr()
        with app_client.client:
            with app_client.engine.connect() as connection:  # 真实的 init_db 确实跑过：库里打了版本标记
                assert connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar()
            logging.getLogger("app.access").info("GET /api/ping -> 200")
            logging.getLogger("app.services.scheduler").warning("job 7 failed password=hunter2")
        out, err = capsys.readouterr()
        assert "GET /api/ping -> 200" in out              # 访问日志（INFO）照常进标准输出
        assert "job 7 failed password=***" in out
        assert "hunter2" not in out + err                  # 任何出口都没有明文凭证


class TestRequestsThroughTheRealStack:
    def test_logged_in_stub_can_use_the_routes_on_sqlite(self, boot, app_client):
        client = app_client.client
        created = client.post("/api/projects", json={"name": "订单系统", "description": "d"})
        assert created.status_code == 200, created.text
        project = created.json()
        assert (project["name"], project["created_by"]) == ("订单系统", app_client.user.id)
        assert client.get("/api/projects").json()[0]["id"] == project["id"]

    def test_without_the_login_stub_requests_are_rejected_except_health(self, boot, app_client):
        app_client.app.dependency_overrides.pop(app_client.get_current_user)
        client = app_client.client
        assert client.get("/api/projects").status_code == 401
        assert client.get("/api/health").status_code == 200

    def test_the_login_stand_in_is_a_complete_user_record(self, app_client):
        """替身用户要能被当成真实用户序列化（列有默认值，但没入库的临时对象拿不到默认值）：
        否则凡是回显当前用户的接口，在所有用 app_client 的测试里都是 500"""
        me = app_client.client.get("/api/auth/me")
        assert me.status_code == 200, me.text
        assert (me.json()["username"], me.json()["must_change_password"]) == ("tester", False)

    def test_unhandled_exception_on_a_real_route(self, boot, app_client, monkeypatch):
        def boom(*_args, **_kwargs):
            raise RuntimeError("pymysql err: password=hunter2 SELECT secret FROM users")

        monkeypatch.setattr("app.crud.list_projects", boom)
        response = app_client.client.get("/api/projects")
        assert response.status_code == 500
        body = response.json()
        assert body["code"] == "internal_error"
        assert response.headers["x-request-id"] in body["detail"]
        for leak in ("hunter2", "pymysql", "SELECT", "Traceback"):
            assert leak not in response.text

    def test_validation_error_shape(self, boot, app_client):
        response = app_client.client.post("/api/projects", json={"description": "没有名字"})
        assert response.status_code == 422
        assert response.json() == {"code": "validation_error", "detail": "name: Field required"}

    def test_every_response_carries_security_headers_and_a_request_id(self, boot, app_client):
        response = app_client.client.get("/api/projects")
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["x-request-id"]


def test_health_state_is_reset_between_tests():
    assert health_module.last_schema_check["ok"] is True


def test_startup_and_shutdown_run_through_lifespan_not_the_deprecated_on_event(monkeypatch):
    """启动 / 停机走 lifespan（FastAPI 推荐的写法）；on_event 已弃用，框架一升级就会出警告甚至失效"""
    from app import main as app_main
    from app.main import app

    assert app.router.on_startup == [] and app.router.on_shutdown == []
    calls = []
    monkeypatch.setattr(app_main, "on_startup", lambda: calls.append("start"))
    monkeypatch.setattr(app_main, "on_shutdown", lambda: calls.append("stop"))

    async def serve():
        async with app.router.lifespan_context(app):
            calls.append("serving")

    asyncio.run(serve())
    assert calls == ["start", "serving", "stop"]      # 启动在前、停机在后，中间是服务期


@pytest.mark.parametrize("ending", [RuntimeError("服务期间出异常"), asyncio.CancelledError()],
                         ids=["exception", "cancelled"])
def test_shutdown_still_runs_when_serving_ends_badly(monkeypatch, ending):
    """服务期间出了异常，或者进程被强制退出（事件循环在 yield 处取消这个任务）：停机流程照样走一遍，
    和 on_event 的默认行为一致。不走的话在途的执行没人收尾，只能等下次启动对账"""
    from app import main as app_main
    from app.main import app

    calls = []
    monkeypatch.setattr(app_main, "on_startup", lambda: calls.append("start"))
    monkeypatch.setattr(app_main, "on_shutdown", lambda: calls.append("stop"))

    async def serve():
        async with app.router.lifespan_context(app):
            raise ending

    with pytest.raises((RuntimeError, asyncio.CancelledError)):
        asyncio.run(serve())
    assert calls == ["start", "stop"]
