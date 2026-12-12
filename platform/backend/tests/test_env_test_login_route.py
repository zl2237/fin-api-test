"""环境「测试登录」路由单测：登录编排的结论必须如实上报。

真实 SQLite 内存库 + 直接调用路由函数（沿用 test_api_keys.py 的做法，不启 TestClient）；
网络层用 HttpClient 替身（monkeypatch build_http_client），不触真实接口。

2026-12-04 线上案例：环境的 token_jsonpath 与登录响应结构不匹配，login() 取不到 token
却静默放行，本接口回「登录成功，token 已注入到 Authorization 头」——实际注入的是占位值
skip-captcha-placeholder，执行时被测系统回 401，排查十分绕。
"""
import pytest
from sqlalchemy.orm import sessionmaker
from types import SimpleNamespace

from app import models
from app.routers import environments as env_router
from app.services import runtime_service
from app.services.token_cache import EnvTokenCache

LOGIN_CFG = {
    "login_path": "/api/auth/login",
    "login_body": {"username": "u", "password": "p"},
    "token_jsonpath": "$.data.token",
    "auth_header_name": "Authorization",
    "auth_header_value_template": "Bearer ${token}",
}


@pytest.fixture()
def db(make_sqlite_engine):
    engine = make_sqlite_engine()
    models.Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


@pytest.fixture(autouse=True)
def _reset_token_cache():
    """每个用例前后清空共享 token 缓存（SQLite 自增 id 跨用例重复，避免串用）。"""
    EnvTokenCache._tokens.clear()
    yield
    EnvTokenCache._tokens.clear()


class FakeClient:
    """HttpClient 替身：只实现 runtime_service.login 用到的接口。"""

    def __init__(self, resp):
        self.headers = {"Content-Type": "application/json"}
        self._resp = resp
        self.session = None

    def set_header(self, name, value):
        self.headers[name] = value

    def set_auth_expire_codes(self, codes):
        pass

    def post(self, path, json=None):
        return self._resp

    def set_token_refresh_callback(self, cb):
        pass


def _env(db, login_config):
    env = models.Environment(name="test", base_url="http://sut", login_config=login_config)
    db.add(env)
    db.commit()
    return env


def _test_login(monkeypatch, db, env, login_resp):
    monkeypatch.setattr(runtime_service, "build_http_client", lambda e: FakeClient(login_resp))
    return env_router.test_login(env_id=env.id, db=db, user=None)


class TestTestLogin:
    def test_token_not_extracted_reports_failure(self, monkeypatch, db):
        # 登录接口返回顶层 token，$.data.token 取不到 → 必须报失败并点名取值路径
        env = _env(db, dict(LOGIN_CFG))
        r = _test_login(monkeypatch, db, env, {"token": "T" * 40, "user": {"id": 1}})
        assert r["ok"] is False
        assert r["message"].startswith("登录失败：")
        assert "未从登录响应提取到 token" in r["message"]
        assert "$.data.token" in r["message"]
        assert "登录成功" not in r["message"]
        assert set(r) == {"ok", "message"}      # 失败时只有结论

    @pytest.mark.parametrize("token", ["T" * 40, "abc123"], ids=["long-token", "short-token"])
    def test_success_reports_the_conclusion_without_the_token(self, monkeypatch, db, token):
        """审计 SEC-13：此前成功响应里带鉴权头的前 20 个字符——不到 20 个的 token 整个原样回显——
        任何登录用户点一下「测试登录」就能拿到被测系统的 token。现在只回一句结论"""
        env = _env(db, {**LOGIN_CFG, "token_jsonpath": "$.token"})

        r = _test_login(monkeypatch, db, env, {"token": token, "user": {"id": 1}})

        assert r == {"ok": True, "message": "登录成功，token 已注入到 Authorization 头", "base_url": "http://sut"}

    def test_session_mode_lists_the_cookie_names_not_their_values(self, monkeypatch, db):
        """session 模式只回「保持了哪几个 Cookie」（名字），不回 Cookie 的值"""
        env = _env(db, {**LOGIN_CFG, "login_mode": "session"})
        client = FakeClient({"code": 200})
        client.base_url = "http://sut"
        client.session = SimpleNamespace(cookies=[SimpleNamespace(name="JSESSIONID", value="s3cret-session")],
                                         request=lambda *args, **kwargs: SimpleNamespace(status_code=200),
                                         close=lambda: None)
        monkeypatch.setattr(runtime_service, "build_http_client", lambda e: client)

        r = env_router.test_login(env_id=env.id, db=db, user=None)

        assert r == {"ok": True, "message": "登录成功（session 模式），已保持 1 个 Cookie：JSESSIONID",
                     "base_url": "http://sut"}
        assert "s3cret-session" not in str(r)
