"""强制改密与初始管理员口令的后端约束（安全审计 S5 的回归测试）。

此前 must_change_password 只靠前端路由守卫，拿到初始口令的人直接调 API 畅通无阻；
初始口令还是写在公开仓库里的固定值。本文件锁住两件事：
- 改密之前，除登录 / 取当前用户 / 改密 / 头像外的接口一律 403（JWT 与 API Key 两条通道都拦）
- 初始管理员口令不再固定：随机生成且只在启动日志显示一次，或由 ADMIN_INITIAL_PASSWORD 指定

不使用 TestClient：请求注入用 FastAPI 的依赖分析结果来验证。
"""
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import sessionmaker

from app import auth, models
from app.auth import PASSWORD_CHANGE_REQUIRED_REASON

EXEMPT_PATHS = ("/api/auth/login", "/api/auth/me", "/api/auth/change-password", "/api/auth/avatar", "/api/auth/avatar/1")
BLOCKED_PATHS = ("/api/projects", "/api/environments", "/api/executions/cleanup", "/api/users", "/api/testcases/1/execute")


class _Req:
    """starlette Request 的最小替身：只用到 url.path"""

    def __init__(self, path: str):
        self.url = SimpleNamespace(path=path)


@pytest.fixture()
def db(make_sqlite_engine):
    engine = make_sqlite_engine()
    models.Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def _add_user(db, username="bootstrap", must_change=True, role="admin") -> models.User:
    u = models.User(
        username=username,
        password_hash=auth.hash_password("InitPass123"),
        name=username,
        role=role,
        must_change_password=must_change,
    )
    db.add(u)
    db.commit()
    return u


# ==================== 依赖函数：_require_password_changed ====================
class TestRequirePasswordChanged:
    def test_flag_false_never_blocks(self):
        auth._require_password_changed(SimpleNamespace(must_change_password=False), _Req("/api/projects"))

    @pytest.mark.parametrize("path", EXEMPT_PATHS)
    def test_exempt_paths_allowed(self, path):
        auth._require_password_changed(SimpleNamespace(must_change_password=True), _Req(path))

    @pytest.mark.parametrize("path", BLOCKED_PATHS)
    def test_other_paths_rejected_with_reason_header(self, path):
        user = SimpleNamespace(must_change_password=True)
        with pytest.raises(HTTPException) as exc:
            auth._require_password_changed(user, _Req(path))
        assert exc.value.status_code == 403
        assert exc.value.headers == {"X-Fin-Auth-Reason": PASSWORD_CHANGE_REQUIRED_REASON}
        assert "修改初始密码" in exc.value.detail

    def test_missing_request_fails_closed(self):
        """单测直调拿不到请求对象：按不豁免处理，宁可多拦。"""
        with pytest.raises(HTTPException) as exc:
            auth._require_password_changed(SimpleNamespace(must_change_password=True), None)
        assert exc.value.status_code == 403


# ==================== get_current_user：两条鉴权通道 ====================
class TestGetCurrentUserEnforcement:
    def test_jwt_blocked_until_password_changed(self, db):
        user = _add_user(db)
        cred = HTTPAuthorizationCredentials(scheme="Bearer", credentials=auth.create_token(user.id, user.username, user.role))
        with pytest.raises(HTTPException) as exc:
            auth.get_current_user(cred=cred, x_api_key=None, db=db, request=_Req("/api/projects"))
        assert exc.value.status_code == 403
        # 豁免路径仍可访问：改密页依赖的「取当前用户」
        assert auth.get_current_user(cred=cred, x_api_key=None, db=db, request=_Req("/api/auth/me")).id == user.id

    def test_jwt_passes_after_flag_cleared(self, db):
        user = _add_user(db)
        user.must_change_password = False
        db.commit()
        cred = HTTPAuthorizationCredentials(scheme="Bearer", credentials=auth.create_token(user.id, user.username, user.role))
        assert auth.get_current_user(cred=cred, x_api_key=None, db=db, request=_Req("/api/projects")).id == user.id

    def test_api_key_channel_blocked_too(self, db):
        user = _add_user(db, username="ci_owner")
        project = models.Project(name="P")
        db.add(project)
        db.commit()
        raw = auth.generate_api_key()
        db.add(models.ApiKey(project_id=project.id, name="k", key_hash=auth.hash_api_key(raw), key_prefix=raw[:12], created_by=user.id))
        db.commit()
        with pytest.raises(HTTPException) as exc:
            auth.get_current_user(cred=None, x_api_key=raw, db=db, request=_Req("/api/testcases/1/execute"))
        assert exc.value.status_code == 403
        # 密钥本身有效（不是 401），拦住的是强制改密
        assert exc.value.headers == {"X-Fin-Auth-Reason": PASSWORD_CHANGE_REQUIRED_REASON}

    def test_fastapi_injects_the_request_into_the_dependency(self):
        """get_current_user 的 request 形参带默认值。若 FastAPI 没把它识别为请求对象，
        就会当成请求体字段（标注成 Request | None 时正是如此）——强制改密随即失效。
        这里直接检查 FastAPI 对路由依赖树的分析结果。"""
        probe = FastAPI()

        @probe.get("/api/projects")
        def _protected(current: models.User = Depends(auth.get_current_user)):
            return {"id": current.id}

        dependency = probe.routes[-1].dependant.dependencies[0]
        assert dependency.call is auth.get_current_user
        assert dependency.request_param_name == "request"
        param_names = {p.name for p in dependency.query_params} | {p.name for p in dependency.body_params}
        assert "request" not in param_names


# ==================== 初始管理员口令 ====================
def _auth_main():
    """延迟导入 app.main：它在导入时读取 .env，放在夹具之后再做。"""
    from app import main

    return main


def _auth_main_with(admin_password, monkeypatch):
    """app.main 持有进程级的 settings 单例：配置在启动时读一次，换配置靠重启。
    测试里用 dataclasses.replace 换一份新的，不去动环境变量。"""
    main = _auth_main()
    monkeypatch.setattr(main, "settings", replace(main.settings, admin_initial_password=admin_password))
    return main


class TestInitialAdminPassword:
    def test_generated_password_meets_strength_and_is_random(self, monkeypatch):
        main = _auth_main_with(None, monkeypatch)
        pw1, generated1 = main._initial_admin_password()
        pw2, _ = main._initial_admin_password()
        assert generated1 is True
        assert pw1 != pw2
        assert auth.validate_password_strength(pw1) == (True, "")

    def test_configured_password_wins(self, monkeypatch):
        main = _auth_main_with("OpsChosen123", monkeypatch)
        assert main._initial_admin_password() == ("OpsChosen123", False)

    @pytest.fixture(name="session_factory")
    def session_factory_fixture(self, make_sqlite_engine):
        engine = make_sqlite_engine()
        models.Base.metadata.create_all(engine)
        return sessionmaker(bind=engine)

    def test_first_start_creates_admin_with_printed_random_password(self, monkeypatch, capsys, session_factory):
        main = _auth_main_with(None, monkeypatch)
        monkeypatch.setattr(main, "SessionLocal", session_factory)
        main._ensure_default_admin()
        printed = capsys.readouterr().out
        password = printed.strip().splitlines()[-1].strip()
        db = main.SessionLocal()
        try:
            admin = db.query(models.User).filter(models.User.username == "admin").one()
            assert admin.role == "admin"
            assert admin.must_change_password is True
            assert auth.verify_password(password, admin.password_hash) is True
            assert password != "admin123"
        finally:
            db.close()

    def test_weak_configured_password_aborts_startup(self, monkeypatch, session_factory):
        main = _auth_main_with("123", monkeypatch)
        monkeypatch.setattr(main, "SessionLocal", session_factory)
        with pytest.raises(RuntimeError, match="口令规则"):
            main._ensure_default_admin()
        db = main.SessionLocal()
        try:
            assert db.query(models.User).count() == 0
        finally:
            db.close()

    def test_existing_users_left_untouched(self, monkeypatch, session_factory):
        main = _auth_main()
        monkeypatch.setattr(main, "SessionLocal", session_factory)
        db = session_factory()
        try:
            db.add(models.User(username="someone", password_hash="x", name="s", role="admin"))
            db.commit()
        finally:
            db.close()
        main._ensure_default_admin()
        db = session_factory()
        try:
            assert [u.username for u in db.query(models.User).all()] == ["someone"]
        finally:
            db.close()
