"""健康检查 GET /api/health（routers/health.py）与启动时的结构对账（database.check_schema）。

部署脚本在重启后请求 /api/health，失败即判定部署失败——所以它的三种状态、状态码、
以及「不泄露库结构」都要锁住。
"""
import json
import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app import database, models
from app.core import APP_VERSION
from app.routers import health as health_module
from app.routers.health import health


def _body(response) -> dict:
    return json.loads(response.body)


class _DeadEngine:
    """连不上的库"""

    pool = None

    def connect(self):
        raise OperationalError("SELECT 1", {}, Exception("(2003, \"Can't connect to MySQL server"))


class _Scheduler:
    def __init__(self, available, running):
        self.available, self.running = available, running


@pytest.fixture()
def sqlite_backend(make_sqlite_engine, monkeypatch):
    engine = make_sqlite_engine()
    models.Base.metadata.create_all(engine)
    monkeypatch.setattr(health_module, "engine", engine)
    monkeypatch.setattr(health_module, "last_schema_check",
                        {"ok": True, "missing_tables": [], "missing_columns": {}})
    yield engine
    engine.dispose()


class TestStates:
    def test_ok(self, sqlite_backend, monkeypatch):
        monkeypatch.setattr(health_module, "scheduler_service", _Scheduler(True, True))
        response = health()
        assert response.status_code == 200
        assert _body(response) == {
            "status": "ok", "version": APP_VERSION, "db": "ok", "scheduler": "running",
            "pool": {"size": None, "checked_out": None},  # 内存 SQLite 没有连接池计数
            "executor": {"mode": "supervisor", "queued": 0, "running": 0, "max_workers": 8, "max_queue": 200},
            "schema": {"ok": True, "missing_tables": 0, "missing_columns": 0},
        }

    def test_executor_counts_come_from_the_supervisor(self, sqlite_backend, monkeypatch):
        """排队 / 在跑条数是实时的：一眼看出是不是排满了（只给数字，健康检查免登录）"""
        from app.runtime import launch
        supervisor = launch.get_supervisor()
        monkeypatch.setattr(supervisor, "_queued", 3)

        assert _body(health())["executor"] == {
            "mode": "supervisor", "queued": 3, "running": 0, "max_workers": 8, "max_queue": 200}

    def test_legacy_mode_is_reported(self, sqlite_backend, monkeypatch):
        """执行主管关着（退路）：没有队列可报"""
        from dataclasses import replace
        monkeypatch.setattr(health_module, "settings", replace(health_module.settings, execution_supervisor=False))
        assert _body(health())["executor"] == {"mode": "legacy"}

    def test_schema_drift_is_degraded_but_still_200(self, sqlite_backend, monkeypatch):
        """迁移没跑到最新：部署不算失败（服务是可用的），但状态与计数要看得见"""
        monkeypatch.setattr(health_module, "last_schema_check", {
            "ok": False, "missing_tables": ["api_keys"],
            "missing_columns": {"projects": ["description", "owner_id"]}})
        response = health()
        assert response.status_code == 200
        assert _body(response)["status"] == "degraded"
        assert _body(response)["schema"] == {"ok": False, "missing_tables": 1, "missing_columns": 2}

    def test_database_down_is_503(self, monkeypatch):
        monkeypatch.setattr(health_module, "engine", _DeadEngine())
        response = health()
        assert response.status_code == 503
        assert _body(response)["status"] == "down"
        assert _body(response)["db"] == "error"

    def test_database_down_wins_over_drift(self, monkeypatch):
        monkeypatch.setattr(health_module, "engine", _DeadEngine())
        monkeypatch.setattr(health_module, "last_schema_check",
                            {"ok": False, "missing_tables": ["x"], "missing_columns": {}})
        assert health().status_code == 503

    @pytest.mark.parametrize("available, running, expected", [
        (True, True, "running"), (True, False, "stopped"), (False, False, "unavailable"),
    ])
    def test_scheduler_variants(self, monkeypatch, available, running, expected):
        monkeypatch.setattr(health_module, "scheduler_service", _Scheduler(available, running))
        assert health_module._scheduler_state() == expected


class TestNoInformationLeak:
    """接口免登录：表名、列名、驱动报错都不能出现在响应里"""

    def test_table_and_column_names_stay_out_of_the_response(self, sqlite_backend, monkeypatch):
        monkeypatch.setattr(health_module, "last_schema_check", {
            "ok": False, "missing_tables": ["secret_table_name"],
            "missing_columns": {"users": ["password_hash_column"]}})
        text = health().body.decode("utf-8")
        assert "secret_table_name" not in text and "password_hash_column" not in text
        assert '"missing_columns":1' in text

    def test_driver_error_stays_out_of_the_response(self, monkeypatch):
        monkeypatch.setattr(health_module, "engine", _DeadEngine())
        assert "Can't connect" not in health().body.decode("utf-8")


class TestPoolFigures:
    def test_pool_size_and_checked_out_are_reported(self, monkeypatch):
        pool = type("P", (), {"size": lambda self: 10, "checkedout": lambda self: 3})()
        monkeypatch.setattr(health_module, "engine", type("E", (), {"pool": pool})())
        assert health_module._pool_state() == {"size": 10, "checked_out": 3}


class TestRoute:
    def test_registered_on_the_real_app_and_needs_no_login(self):
        from app.main import app

        # fastapi 0.165 把 include_router 进来的路由器记成单个 _IncludedRouter，按名字解析最稳
        assert app.url_path_for("health") == "/api/health"
        (route,) = health_module.router.routes
        assert route.methods == {"GET"}
        assert route.dependant.dependencies == [], "健康检查不能挂鉴权依赖：部署脚本拿不到 token"

    def test_through_http(self, sqlite_backend):
        api = FastAPI()
        api.include_router(health_module.router)
        response = TestClient(api).get("/api/health")
        assert response.status_code == 200
        assert response.json()["status"] == "ok"


class TestStartupSchemaCheck:
    def test_startup_logs_table_and_column_names_when_drifting(self, monkeypatch, caplog):
        from app import main as app_main

        result = {"ok": False, "missing_tables": ["api_keys"], "missing_columns": {"projects": ["owner_id"]}}
        monkeypatch.setattr(app_main, "check_schema", lambda: result)
        with caplog.at_level(logging.WARNING, logger="app.main"):
            app_main._check_schema()
        line = next(r for r in caplog.records if r.name == "app.main")
        assert "[结构对账]" in line.getMessage()
        assert "api_keys" in line.getMessage() and "owner_id" in line.getMessage()

    def test_startup_is_quiet_when_in_sync(self, monkeypatch, caplog):
        from app import main as app_main

        monkeypatch.setattr(app_main, "check_schema",
                            lambda: {"ok": True, "missing_tables": [], "missing_columns": {}})
        with caplog.at_level(logging.INFO, logger="app.main"):
            app_main._check_schema()
        assert caplog.records == []

    def test_health_reads_the_same_state_the_startup_check_writes(self):
        assert health_module.last_schema_check is database.last_schema_check


@pytest.fixture()
def sqlite_models_db(make_sqlite_engine, monkeypatch):
    engine = make_sqlite_engine()
    models.Base.metadata.create_all(engine)
    monkeypatch.setattr(database, "engine", engine)
    database.last_schema_check.clear()
    database.last_schema_check.update(ok=True, missing_tables=[], missing_columns={})
    yield engine
    engine.dispose()


class TestCheckSchema:
    def test_fresh_database_matches_the_models(self, sqlite_models_db):
        result = database.check_schema()
        assert result == {"ok": True, "missing_tables": [], "missing_columns": {}}
        assert database.last_schema_check == result

    def test_missing_table_is_reported(self, sqlite_models_db):
        with sqlite_models_db.begin() as conn:
            conn.exec_driver_sql("DROP TABLE api_keys")
        assert database.check_schema() == {
            "ok": False, "missing_tables": ["api_keys"], "missing_columns": {}}

    def test_missing_column_is_reported(self, sqlite_models_db):
        with sqlite_models_db.begin() as conn:
            conn.exec_driver_sql("ALTER TABLE projects DROP COLUMN description")
        assert database.check_schema() == {
            "ok": False, "missing_tables": [], "missing_columns": {"projects": ["description"]}}

    def test_columns_and_tables_only_in_the_database_are_fine(self, sqlite_models_db):
        """退役列、遗留表：库里有、模型里没有，不算问题"""
        with sqlite_models_db.begin() as conn:
            conn.exec_driver_sql("ALTER TABLE projects ADD COLUMN legacy_flag INTEGER")
            conn.exec_driver_sql("CREATE TABLE legacy_stuff (id INTEGER PRIMARY KEY)")
        assert database.check_schema()["ok"] is True
