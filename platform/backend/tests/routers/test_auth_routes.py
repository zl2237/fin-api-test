"""鉴权路由（routers/auth.py）：登录 / 注册 / 当前用户 / 自助改密 / 头像。

真实的 app.main:app 跑在一次性内存 SQLite 上，经 TestClient 调真实路由。登录与注册是公开接口；
其余接口在这里不用 conftest 的登录替身，而是走真实通道——先用 /api/auth/login 换 token，再带
Authorization 头调用。这样 get_current_user 与路由拿到的是同一个请求会话里的用户行（与线上一致），
改密 / 头像的落库才验得出来。用户行用 app.auth.hash_password 现场造。

自助注册开关 REGISTER_ENABLED 默认关闭。配置是进程级的、启动时读一次：用例里用 dataclasses.replace
换掉路由模块持有的 settings 对象，不动环境变量。头像存在用户表的 base64 列里，不落文件。
"""
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app import auth, models
from app.auth import PASSWORD_CHANGE_REQUIRED_REASON
from app.routers import auth as auth_router

PASSWORD = "Passw0rd123"
PNG_DATA_URL = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"
    "AAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")


@pytest.fixture()
def anon(app_client):
    """去掉登录替身：本文件的请求一律不带登录态，需要登录的用例自己拿 token。"""
    app_client.app.dependency_overrides.pop(app_client.get_current_user)
    return app_client


def _set_register(monkeypatch, enabled):
    monkeypatch.setattr(auth_router, "settings", replace(auth_router.settings, register_enabled=enabled))


@pytest.fixture()
def register_open(anon, monkeypatch):
    _set_register(monkeypatch, True)
    return anon


@pytest.fixture()
def register_closed(anon, monkeypatch):
    _set_register(monkeypatch, False)
    return anon


def _add_user(app_client, username, password=PASSWORD, **fields):
    with app_client.factory() as db:
        user = models.User(username=username, password_hash=auth.hash_password(password), **fields)
        db.add(user)
        db.commit()
        user_id = user.id
    return user_id


def _login(client, username, password=PASSWORD):
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return response.json()


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _stored_user(app_client, username):
    with app_client.factory() as db:
        user = db.query(models.User).filter(models.User.username == username).one()
        return SimpleNamespace(role=user.role, failed_count=user.failed_count, locked_until=user.locked_until,
                               must_change_password=user.must_change_password, avatar=user.avatar,
                               password_hash=user.password_hash)


def _usernames(app_client):
    with app_client.factory() as db:
        return [name for (name,) in db.query(models.User.username).order_by(models.User.id).all()]


class TestLogin:
    def test_issues_a_token_that_identifies_the_user_on_protected_routes(self, anon):
        user_id = _add_user(anon, "alice", name="爱丽丝", role="admin")

        body = _login(anon.client, "alice")

        assert (body["user"]["id"], body["user"]["username"], body["user"]["name"], body["user"]["role"]) == (
            user_id, "alice", "爱丽丝", "admin")
        assert (body["user"]["must_change_password"], body["user"]["has_avatar"]) == (False, False)
        claims = auth.decode_token(body["token"])
        assert (claims["uid"], claims["username"], claims["role"]) == (user_id, "alice", "admin")
        me = anon.client.get("/api/auth/me", headers=_bearer(body["token"]))
        assert (me.status_code, me.json()) == (200, body["user"])
        assert anon.client.get("/api/projects", headers=_bearer(body["token"])).status_code == 200

    def test_success_clears_the_failure_counter_and_an_expired_lock(self, anon):
        _add_user(anon, "alice", failed_count=3, locked_until=datetime.now() - timedelta(minutes=1))

        response = anon.client.post("/api/auth/login", json={"username": "alice", "password": PASSWORD})

        assert response.status_code == 200
        stored = _stored_user(anon, "alice")
        assert (stored.failed_count, stored.locked_until) == (0, None)

    @pytest.mark.parametrize("username, password, failures_after", [
        ("alice", "wrong-pass1", 3), ("ghost", PASSWORD, 2)],
        ids=["wrong-password", "unknown-user"])
    def test_bad_credentials_share_one_message_and_do_not_reveal_which_part_was_wrong(
            self, anon, username, password, failures_after):
        _add_user(anon, "alice", failed_count=2)

        response = anon.client.post("/api/auth/login", json={"username": username, "password": password})

        assert response.status_code == 401
        assert response.json() == {"detail": "用户名或密码错误"}
        # 已有账号：失败计数 +1；不存在的账号：什么都不写
        assert _stored_user(anon, "alice").failed_count == failures_after

    def test_the_fifth_consecutive_failure_locks_the_account_for_fifteen_minutes(self, anon):
        _add_user(anon, "alice", failed_count=4)
        just_before = datetime.now()

        response = anon.client.post("/api/auth/login", json={"username": "alice", "password": "wrong-pass1"})

        assert response.status_code == 403
        assert response.json() == {"detail": "连续登录失败 5 次，账号已锁定 15 分钟"}
        assert _stored_user(anon, "alice").failed_count == 5
        assert timedelta(minutes=14) < _stored_user(anon, "alice").locked_until - just_before < timedelta(minutes=16)

    def test_a_locked_account_is_refused_before_the_password_is_checked(self, anon):
        _add_user(anon, "alice", failed_count=5, locked_until=datetime.now() + timedelta(minutes=10, seconds=30))

        response = anon.client.post("/api/auth/login", json={"username": "alice", "password": PASSWORD})

        assert response.status_code == 403
        assert response.json() == {"detail": "账号已锁定，请 11 分钟后重试"}
        assert _stored_user(anon, "alice").failed_count == 5, "锁定期间的尝试不再累加"

    def test_a_pending_password_change_is_flagged_and_limits_the_token(self, anon):
        _add_user(anon, "bootstrap", must_change_password=True)

        body = _login(anon.client, "bootstrap")

        assert body["user"]["must_change_password"] is True
        headers = _bearer(body["token"])
        blocked = anon.client.get("/api/projects", headers=headers)
        assert blocked.status_code == 403
        assert blocked.headers["X-Fin-Auth-Reason"] == PASSWORD_CHANGE_REQUIRED_REASON
        assert anon.client.get("/api/auth/me", headers=headers).status_code == 200

    def test_rejects_a_payload_without_a_password(self, anon):
        response = anon.client.post("/api/auth/login", json={"username": "alice"})

        assert response.status_code == 422
        assert response.json() == {"code": "validation_error", "detail": "password: Field required"}


class TestRegister:
    def test_is_refused_while_the_switch_is_off(self, register_closed):
        response = register_closed.client.post("/api/auth/register", json={"username": "bob", "password": PASSWORD})

        assert response.status_code == 403
        assert response.json() == {"detail": "自助注册已关闭，请联系管理员开通账号"}
        assert _usernames(register_closed) == []

    def test_the_first_account_becomes_an_administrator(self, register_open):
        response = register_open.client.post("/api/auth/register", json={"username": "root", "password": PASSWORD})

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["user"]["username"], body["user"]["name"], body["user"]["role"]) == ("root", "root", "admin")
        stored = _stored_user(register_open, "root")
        assert (stored.role, auth.verify_password(PASSWORD, stored.password_hash)) == ("admin", True)
        # 注册响应里的 token 直接可用，而且是管理员权限
        assert register_open.client.get("/api/users", headers=_bearer(body["token"])).status_code == 200

    def test_later_accounts_are_members(self, register_open):
        _add_user(register_open, "root", role="admin")

        response = register_open.client.post(
            "/api/auth/register", json={"username": "bob", "password": PASSWORD, "name": "鲍勃"})

        assert response.status_code == 200, response.text
        assert (response.json()["user"]["role"], response.json()["user"]["name"]) == ("member", "鲍勃")
        assert _stored_user(register_open, "bob").role == "member"
        assert register_open.client.get("/api/users", headers=_bearer(response.json()["token"])).status_code == 403

    def test_refuses_a_username_already_taken(self, register_open):
        _add_user(register_open, "root")

        response = register_open.client.post("/api/auth/register", json={"username": "root", "password": PASSWORD})

        assert response.status_code == 400
        assert response.json() == {"detail": "用户名已存在"}
        assert _usernames(register_open) == ["root"]

    @pytest.mark.parametrize("username, fragment", [
        ("", "username: Value error, 用户名至少 2 个字符"),
        ("   ", "username: Value error, 用户名至少 2 个字符"),
        ("a", "username: Value error, 用户名至少 2 个字符"),
        ("长" * 51, "username: String should have at most 50 characters"),
    ], ids=["empty", "blank", "one-character", "overlong"])
    def test_refuses_a_username_that_cannot_be_used(self, register_open, username, fragment):
        """空串 / 空白 / 单个字符 / 超过列宽的用户名此前照收（SEC-16）：账号名叫空白，登录页没法输入；
        「编辑用户」又要求 2~50 个字符——注册进来就改不了资料"""
        response = register_open.client.post(
            "/api/auth/register", json={"username": username, "password": PASSWORD})

        assert response.status_code == 422
        assert fragment in response.json()["detail"]
        assert _usernames(register_open) == []

    def test_surrounding_space_of_the_username_is_trimmed(self, register_open):
        response = register_open.client.post(
            "/api/auth/register", json={"username": " bob ", "password": PASSWORD})

        assert response.status_code == 200, response.text
        assert response.json()["user"]["username"] == "bob"
        assert _usernames(register_open) == ["bob"]

    def test_refuses_a_weak_password(self, register_open):
        response = register_open.client.post("/api/auth/register", json={"username": "bob", "password": "123"})

        assert response.status_code == 400
        assert response.json() == {"detail": "密码长度不能少于 8 位"}
        assert _usernames(register_open) == []


class TestMe:
    def test_returns_the_callers_profile(self, anon):
        _add_user(anon, "alice", name="爱丽丝", phone="13800138000", email="alice@example.com", department="测试部")
        token = _login(anon.client, "alice")["token"]

        response = anon.client.get("/api/auth/me", headers=_bearer(token))

        assert response.status_code == 200
        profile = response.json()
        assert (profile["username"], profile["name"], profile["role"]) == ("alice", "爱丽丝", "member")
        assert (profile["phone"], profile["email"], profile["department"]) == (
            "13800138000", "alice@example.com", "测试部")
        assert "password_hash" not in profile and "avatar" not in profile

    @pytest.mark.parametrize("credentials, detail", [
        (None, "未登录或登录已过期"),
        ("Bearer not.a.token", "登录已过期，请重新登录"),
    ], ids=["no-header", "garbage-token"])
    def test_needs_a_valid_login(self, anon, credentials, detail):
        headers = {} if credentials is None else {"Authorization": credentials}

        response = anon.client.get("/api/auth/me", headers=headers)

        assert response.status_code == 401
        assert response.json() == {"detail": detail}

    def test_a_token_whose_user_is_gone_is_rejected(self, anon):
        _add_user(anon, "alice")
        token = _login(anon.client, "alice")["token"]
        with anon.factory() as db:
            db.query(models.User).delete()
            db.commit()

        response = anon.client.get("/api/auth/me", headers=_bearer(token))

        assert response.status_code == 401
        assert response.json() == {"detail": "用户不存在"}


class TestChangePassword:
    def test_replaces_the_password_and_lifts_the_forced_change(self, anon):
        _add_user(anon, "bootstrap", password="InitPass123", must_change_password=True)
        token = _login(anon.client, "bootstrap", "InitPass123")["token"]
        headers = _bearer(token)

        response = anon.client.post("/api/auth/change-password", headers=headers,
                                    json={"new_password": "NewPass456"})

        assert response.status_code == 200
        assert response.json() == {"message": "密码修改成功"}
        stored = _stored_user(anon, "bootstrap")
        assert auth.verify_password("NewPass456", stored.password_hash)
        assert not auth.verify_password("InitPass123", stored.password_hash)
        profile = anon.client.get("/api/auth/me", headers=headers).json()
        assert (stored.must_change_password, profile["must_change_password"]) == (False, False)
        # 改密前被拦的 token 现在放行
        assert anon.client.get("/api/projects", headers=headers).status_code == 200
        assert anon.client.post(
            "/api/auth/login", json={"username": "bootstrap", "password": "NewPass456"}).status_code == 200
        assert anon.client.post(
            "/api/auth/login", json={"username": "bootstrap", "password": "InitPass123"}).status_code == 401

    @pytest.mark.parametrize("new_password, detail", [
        ("123", "密码长度不能少于 8 位"),
        ("abcdefgh", "密码必须同时包含字母和数字"),
        (PASSWORD, "新密码不能与当前密码相同"),
    ], ids=["too-short", "no-digit", "unchanged"])
    def test_rejects_a_weak_or_unchanged_password(self, anon, new_password, detail):
        _add_user(anon, "alice", must_change_password=True)
        token = _login(anon.client, "alice")["token"]

        response = anon.client.post("/api/auth/change-password", headers=_bearer(token),
                                    json={"new_password": new_password})

        assert response.status_code == 400
        assert response.json() == {"detail": detail}
        stored = _stored_user(anon, "alice")
        assert auth.verify_password(PASSWORD, stored.password_hash)
        assert stored.must_change_password is True

    def test_needs_a_login(self, anon):
        response = anon.client.post("/api/auth/change-password", json={"new_password": "NewPass456"})

        assert response.status_code == 401
        assert response.json() == {"detail": "未登录或登录已过期"}


class TestAvatar:
    def test_upload_serve_and_delete(self, anon):
        user_id = _add_user(anon, "alice", name="爱丽丝")
        headers = _bearer(_login(anon.client, "alice")["token"])

        uploaded = anon.client.put("/api/auth/avatar", headers=headers, json={"avatar": PNG_DATA_URL})

        assert uploaded.status_code == 200
        assert uploaded.json() == {"message": "头像已更新"}
        assert _stored_user(anon, "alice").avatar == PNG_DATA_URL
        assert anon.client.get("/api/auth/me", headers=headers).json()["has_avatar"] is True
        served = anon.client.get(f"/api/auth/avatar/{user_id}", headers=headers)
        assert (served.status_code, served.json()) == (200, {"avatar": PNG_DATA_URL, "name": "爱丽丝"})

        removed = anon.client.delete("/api/auth/avatar", headers=headers)

        assert removed.status_code == 200
        assert removed.json() == {"message": "头像已删除"}
        assert _stored_user(anon, "alice").avatar is None
        assert anon.client.get(f"/api/auth/avatar/{user_id}", headers=headers).json() == {
            "avatar": None, "name": "爱丽丝"}

    def test_a_user_without_a_display_name_is_served_under_the_username(self, anon):
        user_id = _add_user(anon, "alice")
        headers = _bearer(_login(anon.client, "alice")["token"])

        response = anon.client.get(f"/api/auth/avatar/{user_id}", headers=headers)

        assert response.status_code == 200
        assert response.json() == {"avatar": None, "name": "alice"}

    def test_another_users_avatar_can_be_fetched(self, anon):
        alice_id = _add_user(anon, "alice", avatar=PNG_DATA_URL)
        _add_user(anon, "bob")
        headers = _bearer(_login(anon.client, "bob")["token"])

        response = anon.client.get(f"/api/auth/avatar/{alice_id}", headers=headers)

        assert response.status_code == 200
        assert response.json() == {"avatar": PNG_DATA_URL, "name": "alice"}

    def test_unknown_user_is_404(self, anon):
        _add_user(anon, "alice")
        headers = _bearer(_login(anon.client, "alice")["token"])

        response = anon.client.get("/api/auth/avatar/999", headers=headers)

        assert response.status_code == 404
        assert response.json() == {"detail": "用户不存在"}

    @pytest.mark.parametrize("avatar, detail", [
        ("data:image/gif;base64,AAAA", "头像格式不正确，需为 jpeg/png/webp 的 base64 data URL"),
        ("https://example.com/a.png", "头像格式不正确，需为 jpeg/png/webp 的 base64 data URL"),
        ("data:image/png;base64," + "A" * (300 * 1024), "头像过大（超过 200KB），请先压缩"),
    ], ids=["gif", "not-a-data-url", "oversize"])
    def test_rejects_an_avatar_that_is_not_an_acceptable_data_url(self, anon, avatar, detail):
        _add_user(anon, "alice")
        headers = _bearer(_login(anon.client, "alice")["token"])

        response = anon.client.put("/api/auth/avatar", headers=headers, json={"avatar": avatar})

        assert response.status_code == 400
        assert response.json() == {"detail": detail}
        assert _stored_user(anon, "alice").avatar is None

    def test_deleting_when_no_avatar_is_set_still_succeeds(self, anon):
        _add_user(anon, "alice")
        headers = _bearer(_login(anon.client, "alice")["token"])

        response = anon.client.delete("/api/auth/avatar", headers=headers)

        assert response.status_code == 200
        assert response.json() == {"message": "头像已删除"}

    def test_stays_usable_while_a_password_change_is_pending(self, anon):
        _add_user(anon, "bootstrap", must_change_password=True)
        headers = _bearer(_login(anon.client, "bootstrap")["token"])

        response = anon.client.put("/api/auth/avatar", headers=headers, json={"avatar": PNG_DATA_URL})

        assert response.status_code == 200
        assert _stored_user(anon, "bootstrap").avatar == PNG_DATA_URL

    @pytest.mark.parametrize("method, path", [
        ("put", "/api/auth/avatar"), ("delete", "/api/auth/avatar"), ("get", "/api/auth/avatar/1")])
    def test_needs_a_login(self, anon, method, path):
        response = anon.client.request(method.upper(), path, json={"avatar": PNG_DATA_URL})

        assert response.status_code == 401
        assert response.json() == {"detail": "未登录或登录已过期"}
