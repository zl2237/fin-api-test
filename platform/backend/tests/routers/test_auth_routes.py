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

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app import auth, models
from app.auth import PASSWORD_CHANGE_REQUIRED_REASON
from app.core import login_throttle
from app.crud import auth as auth_domain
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


def _wrong(client, username, password="wrong-pass1"):
    return client.post("/api/auth/login", json={"username": username, "password": password})


def _guess_current_password(client, token, new_password="NewPass456"):
    """带着会话改密、当前密码故意填错"""
    return client.post("/api/auth/change-password", headers=_bearer(token),
                       json={"current_password": "wrong-pass1", "new_password": new_password})


def _elsewhere(app_client, ip="203.0.113.9"):
    """同一个应用的另一个来源地址（限速按来源地址数）"""
    return TestClient(app_client.app, client=(ip, 50000))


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

    def test_a_lock_left_by_the_old_mechanism_no_longer_blocks_login(self, anon):
        """旧实现是账号级的硬锁定（连续错 5 次锁 15 分钟）：库里的锁定还没到期也不再拦，
        这两列不再读、也不再写。那套锁定任何人都触发得了——对着 admin 连错 5 次，
        管理员就被锁在外面（审计 SEC-08）"""
        _add_user(anon, "alice", failed_count=9, locked_until=datetime.now() + timedelta(minutes=14))

        response = anon.client.post("/api/auth/login", json={"username": "alice", "password": PASSWORD})

        assert response.status_code == 200, response.text
        stored = _stored_user(anon, "alice")
        assert stored.failed_count == 9 and stored.locked_until is not None

    @pytest.mark.parametrize("username, password", [
        ("alice", "wrong-pass1"), ("ghost", PASSWORD)],
        ids=["wrong-password", "unknown-user"])
    def test_bad_credentials_share_one_message(self, anon, username, password):
        _add_user(anon, "alice")

        response = anon.client.post("/api/auth/login", json={"username": username, "password": password})

        assert response.status_code == 401
        assert response.json() == {"detail": "用户名或密码错误"}

    def test_five_failures_from_one_address_lock_that_address_out_of_that_account_only(self, anon):
        """同一个来源连错 5 次：这个来源暂时登不了这个账号（密码对了也不行）——别的地址照常能登。
        此前是账号级的硬锁定，任何人对着 admin 连错 5 次就能把管理员锁 15 分钟"""
        _add_user(anon, "alice")
        for _ in range(4):
            assert _wrong(anon.client, "alice").status_code == 401

        fifth = _wrong(anon.client, "alice")

        assert fifth.status_code == 403
        assert fifth.json() == {"detail": "连续登录失败 5 次，请 15 分钟后再试"}
        assert fifth.headers["retry-after"] == "900"
        # 这个来源即使密码对了也登不上；被挡的尝试不记作新的失败
        blocked = anon.client.post("/api/auth/login", json={"username": "alice", "password": PASSWORD})
        assert (blocked.status_code, blocked.json()["detail"]) == (403, "连续登录失败 5 次，请 15 分钟后再试")
        # 大小写、首尾空白不同也算同一个账号
        assert _wrong(anon.client, " Alice ").status_code == 403
        # 别的地址照常能登
        assert _login(_elsewhere(anon), "alice")["user"]["username"] == "alice"

    def test_successful_logins_do_not_use_up_the_quota(self, anon):
        """登录成功的那几次不算失败：同一个人连续登多少次都不该被限速（超过来源地址那条线的 10 次也不该）"""
        _add_user(anon, "alice")
        for _ in range(12):
            assert _login(anon.client, "alice")["user"]["username"] == "alice"

    def test_a_burst_of_parallel_attempts_cannot_get_past_the_limit(self, anon, monkeypatch, own_threads):
        """同时发 40 个错误口令的登录请求：真正拿去验密码的不能超过 5 个。
        此前「查限速 → 验密码 → 记一笔」是分开的三步，并发的一批请求全都先过了查这一关，
        一波能验几十次——15 分钟 5 次的限制只在慢速尝试面前成立。

        用户行不查库、直接给替身：内存 SQLite 只有一条共享连接，几十个线程同时查它会报错，
        那是测试环境的限制，和限速无关（线上每个请求各自有连接）"""
        stored = SimpleNamespace(id=1, username="alice", password_hash=auth.hash_password(PASSWORD), role="member")
        monkeypatch.setattr(auth_domain, "get_user_by_username", lambda db, username: stored)
        verified = []
        real_verify = auth_domain.verify_password

        def spy(password, stored_hash):
            verified.append(stored_hash)
            return real_verify(password, stored_hash)

        monkeypatch.setattr(auth_domain, "verify_password", spy)
        gate = threading.Barrier(40)

        def attempt(_index):
            gate.wait()                         # 40 个请求尽量同时到达
            return _wrong(anon.client, "alice").status_code

        with ThreadPoolExecutor(40) as pool:
            statuses = list(pool.map(attempt, range(40)))

        assert len(verified) == 5               # 只有放进来的 5 个验了密码，拿的都是真实账号的哈希
        assert set(verified) == {stored.password_hash}
        # 放进来的那 5 个各自验完时名额已经满了，所以也可能拿到 403；其余的一律 403
        assert statuses.count(403) >= 35 and set(statuses) <= {401, 403}

    @pytest.mark.parametrize("username, password, status", [
        ("a" * 5000, PASSWORD, 422),                # 账号名不可能是这么长：不进限速表（每个来源能留 10 条、各留 15 分钟）
        ("alice", "x" * 10_000, 401),               # 密码错了照常 401
    ], ids=["huge-username", "huge-password"])
    def test_absurdly_long_input(self, anon, username, password, status):
        _add_user(anon, "alice")

        response = anon.client.post("/api/auth/login", json={"username": username, "password": password})

        assert response.status_code == status
        if status == 422:
            assert login_throttle.throttle.tracked == 0

    def test_an_unknown_username_is_refused_exactly_like_an_existing_one(self, anon):
        """连错 5 次之后，不存在的账号也回同样的 403：看不出账号存不存在。
        此前只有真实存在的账号才会被锁（403），不存在的永远 401——账号名可以被枚举出来"""
        _add_user(anon, "alice")
        for _ in range(4):
            assert _wrong(anon.client, "ghost").status_code == 401

        fifth = _wrong(anon.client, "ghost")

        assert fifth.status_code == 403
        assert fifth.json() == {"detail": "连续登录失败 5 次，请 15 分钟后再试"}

    def test_ten_failures_from_one_address_stop_it_for_every_account(self, anon):
        """同一个地址 15 分钟内失败 10 次（分散在不同账号上也算）：这个地址暂时登不了任何账号"""
        _add_user(anon, "alice")
        for index in range(9):
            assert _wrong(anon.client, f"ghost-{index}").status_code == 401

        tenth = _wrong(anon.client, "ghost-9")

        assert tenth.status_code == 429
        assert tenth.json() == {"detail": "登录尝试过于频繁，请 15 分钟后再试"}
        assert tenth.headers["retry-after"] == "900"
        limited = anon.client.post("/api/auth/login", json={"username": "alice", "password": PASSWORD})
        assert (limited.status_code, limited.json()["detail"]) == (429, "登录尝试过于频繁，请 15 分钟后再试")
        assert _login(_elsewhere(anon), "alice")["user"]["username"] == "alice"

    def test_limits_are_counted_per_address(self, anon):
        _add_user(anon, "alice")
        elsewhere = _elsewhere(anon)
        for _ in range(5):
            assert _wrong(anon.client, "alice").status_code in (401, 403)

        for _ in range(4):
            assert _wrong(elsewhere, "alice").status_code == 401
        assert _wrong(elsewhere, "alice").status_code == 403
        assert _wrong(_elsewhere(anon, "203.0.113.10"), "alice").status_code == 401

    def test_retry_after_shrinks_as_the_window_passes(self, anon, monkeypatch):
        _add_user(anon, "alice")
        now = [5000.0]
        monkeypatch.setattr(login_throttle.throttle, "_clock", lambda: now[0])
        for index in range(5):
            now[0] = 5000.0 + index * 60          # 每 60 秒错一次
            _wrong(anon.client, "alice")
        now[0] = 5240.0                            # 最早那次失败是 240 秒前：再过 660 秒出窗口

        blocked = anon.client.post("/api/auth/login", json={"username": "alice", "password": PASSWORD})

        assert (blocked.status_code, blocked.headers["retry-after"]) == (403, "660")
        assert blocked.json() == {"detail": "连续登录失败 5 次，请 11 分钟后再试"}

    def test_failures_age_out_without_a_successful_login(self, anon, monkeypatch):
        """只算最近 15 分钟的失败：过了窗口自动放行（此前计数不衰减，错满 5 次之后每错一次就再锁 15 分钟）"""
        _add_user(anon, "alice")
        now = [5000.0]
        monkeypatch.setattr(login_throttle.throttle, "_clock", lambda: now[0])
        for _ in range(5):
            _wrong(anon.client, "alice")
        assert _wrong(anon.client, "alice").status_code == 403

        now[0] += 901

        assert _login(anon.client, "alice")["user"]["username"] == "alice"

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
        old_token = _login(anon.client, "bootstrap", "InitPass123")["token"]

        response = anon.client.post("/api/auth/change-password", headers=_bearer(old_token),
                                    json={"new_password": "NewPass456"})

        assert response.status_code == 200, response.text
        assert response.json()["message"] == "密码修改成功"
        headers = _bearer(response.json()["token"])
        stored = _stored_user(anon, "bootstrap")
        assert auth.verify_password("NewPass456", stored.password_hash)
        assert not auth.verify_password("InitPass123", stored.password_hash)
        profile = anon.client.get("/api/auth/me", headers=headers).json()
        assert (stored.must_change_password, profile["must_change_password"]) == (False, False)
        # 改密前被拦的 token 现在放行；来时带的那个旧令牌已经作废
        assert anon.client.get("/api/projects", headers=headers).status_code == 200
        assert anon.client.get("/api/auth/me", headers=_bearer(old_token)).status_code == 401
        assert anon.client.post(
            "/api/auth/login", json={"username": "bootstrap", "password": "NewPass456"}).status_code == 200
        assert anon.client.post(
            "/api/auth/login", json={"username": "bootstrap", "password": "InitPass123"}).status_code == 401

    def test_guessing_the_current_password_is_limited_too(self, anon):
        """拿着会话的人不能在这里无限次试当前密码（试出来就能改密占号）：试错和登录失败记在
        同一本账上——同「账号 + 来源」15 分钟 5 次。别的来源照常能改"""
        _add_user(anon, "alice")
        token = _login(anon.client, "alice")["token"]
        for _ in range(4):
            assert _guess_current_password(anon.client, token).status_code == 400

        fifth = _guess_current_password(anon.client, token)

        assert (fifth.status_code, fifth.json()) == (403, {"detail": "连续登录失败 5 次，请 15 分钟后再试"})
        assert fifth.headers["retry-after"] == "900"
        assert auth.verify_password(PASSWORD, _stored_user(anon, "alice").password_hash)     # 密码没动
        elsewhere = _elsewhere(anon)
        fixed = {"current_password": PASSWORD, "new_password": "NewPass456"}
        fixed_token = _login(elsewhere, "alice")["token"]
        assert elsewhere.post("/api/auth/change-password", headers=_bearer(fixed_token),
                              json=fixed).status_code == 200

    def test_successful_changes_do_not_use_up_the_quota(self, anon):
        """改密成功的那一次不算失败：连着改几次密码不该被限速"""
        _add_user(anon, "alice")
        password = PASSWORD
        for index in range(6):
            following = "NewPass456" if index % 2 == 0 else "OtherPass789"
            token = _login(anon.client, "alice", password)["token"]

            response = anon.client.post("/api/auth/change-password", headers=_bearer(token),
                                        json={"current_password": password, "new_password": following})

            assert response.status_code == 200, response.text
            password = following

    def test_a_rejected_new_password_is_not_counted_as_a_wrong_current_password(self, anon):
        """新密码不够强：不是在试密码，试多少次都不该被限速"""
        _add_user(anon, "alice")
        token = _login(anon.client, "alice")["token"]

        for _ in range(8):
            response = _guess_current_password(anon.client, token, new_password="123")
            assert (response.status_code, response.json()) == (400, {"detail": "密码长度不能少于 8 位"})

    @pytest.mark.parametrize("current_password, detail", [
        (None, "请输入当前密码"), ("wrong-pass1", "当前密码不正确")],
        ids=["missing", "wrong"])
    def test_a_voluntary_change_must_confirm_the_current_password(self, anon, current_password, detail):
        """不是强制改密时要验当前密码：拿走会话的人改不了密码，也就没法把账号占为己有（审计 SEC-07）"""
        _add_user(anon, "alice")
        token = _login(anon.client, "alice")["token"]
        body = {"new_password": "NewPass456"}
        if current_password is not None:
            body["current_password"] = current_password

        response = anon.client.post("/api/auth/change-password", headers=_bearer(token), json=body)

        assert response.status_code == 400
        assert response.json() == {"detail": detail}
        stored = _stored_user(anon, "alice")
        assert auth.verify_password(PASSWORD, stored.password_hash)      # 密码没动
        assert anon.client.get("/api/auth/me", headers=_bearer(token)).status_code == 200    # 令牌也没作废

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
