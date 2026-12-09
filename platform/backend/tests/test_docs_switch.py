"""`/docs`、`/redoc`、`/openapi.json` 的开关（安全审计 S15：交互式文档免登录可达）。

默认关闭（不依赖谁记得去公开实例的后台关）：内网与本地开发在环境里显式设 DOCS_ENABLED=true。
"""
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.settings import Settings
from app.main import _docs_urls, app, settings


class TestDocsUrls:
    def test_enabled_keeps_the_default_addresses(self):
        assert _docs_urls(True) == {"docs_url": "/docs", "redoc_url": "/redoc", "openapi_url": "/openapi.json"}

    def test_disabled_removes_every_entry_point(self):
        assert _docs_urls(False) == {"docs_url": None, "redoc_url": None, "openapi_url": None}

    def test_disabled_app_serves_none_of_them(self):
        client = TestClient(FastAPI(**_docs_urls(False)))
        for path in ("/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"):
            assert client.get(path).status_code == 404, path

    def test_enabled_app_serves_all_of_them(self):
        client = TestClient(FastAPI(**_docs_urls(True)))
        assert client.get("/docs").status_code == 200
        assert client.get("/redoc").status_code == 200
        assert client.get("/openapi.json").json()["openapi"]


class TestRealApp:
    def test_defaults_to_disabled(self):
        assert Settings.from_env({}).docs_enabled is False

    def test_the_running_configuration_is_applied_when_importing_the_app(self):
        """conftest 给测试进程设了 DOCS_ENABLED=true：真实应用导入时就读到它"""
        assert settings.docs_enabled is True
        client = TestClient(app)  # 不用 with：不触发 startup（会去连真实的库）
        assert client.get("/docs").status_code == 200
        assert client.get("/openapi.json").json()["info"]["version"]

    def test_flag_reads_usual_truthy_and_falsy_values(self):
        assert Settings.from_env({"DOCS_ENABLED": "false"}).docs_enabled is False
        assert Settings.from_env({"DOCS_ENABLED": "0"}).docs_enabled is False
        assert Settings.from_env({"DOCS_ENABLED": "yes"}).docs_enabled is True
