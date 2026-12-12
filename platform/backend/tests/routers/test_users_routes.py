"""用户管理路由（routers/users.py，仅管理员可访问）。

真实的 app.main:app 跑在一次性内存 SQLite 上。管理员就是 conftest 的登录替身 tester（id=1，
本身不在库里）；要回填显示名 / 命中「不能删自己」时，再把 tester 作为真实用户行写进库。
普通成员用依赖覆盖（models.User(role="member")）。

用户名唯一 / 最后管理员保护 / 不能删自己这些不变量在 app.crud.users，这里经 HTTP 验证它们
真的生效，且响应里永远不带 password_hash。
"""
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app import auth, models

PASSWORD = "Passw0rd123"
TESTER = 1  # conftest 登录替身 tester 的 id

ADMIN_ROUTES = [
    ("get", "/api/users", None),
    ("post", "/api/users", {"username": "bob", "password": PASSWORD}),
    ("put", "/api/users/2/role", {"role": "admin"}),
    ("put", "/api/users/2", {"username": "bob", "role": "member"}),
    ("put", "/api/users/2/password", {"password": PASSWORD}),
    ("delete", "/api/users/2", None),
]


@pytest.fixture()
def tester(app_client):
    """登录替身 tester（管理员）在库里的用户行。"""
    with app_client.factory() as db:
        db.add(models.User(id=TESTER, username="tester", name="测试员", role="admin",
                           password_hash=auth.hash_password("AdminPass1")))
        db.commit()
    return TESTER


@pytest.fixture()
def member(app_client):
    app_client.app.dependency_overrides[app_client.get_current_user] = lambda: models.User(
        id=99, username="member", name="成员", role="member")
    return app_client


def _add_user(app_client, username, password=PASSWORD, **fields):
    with app_client.factory() as db:
        user = models.User(username=username, password_hash=auth.hash_password(password), **fields)
        db.add(user)
        db.commit()
        user_id = user.id
    return user_id


def _create_user(client, username, **extra):
    response = client.post("/api/users", json={"username": username, "password": PASSWORD, **extra})
    assert response.status_code == 200, response.text
    return response.json()


def _rows(app_client, model, *fields, **where):
    """把一张表的若干列取成列表（按 id 升序，可按列过滤；只取一列时直接给值）。"""
    with app_client.factory() as db:
        query = db.query(model)
        for column, value in where.items():
            query = query.filter(getattr(model, column) == value)
        rows = [[getattr(row, field) for field in fields] for row in query.order_by(model.id).all()]
    return [values[0] for values in rows] if len(fields) == 1 else [tuple(values) for values in rows]


def _stored(app_client, username):
    """库里某个用户行上断言要用的几列。"""
    (row,) = _rows(app_client, models.User, "password_hash", "failed_count", "locked_until", "updated_by",
                   "token_version", username=username)
    return SimpleNamespace(password_hash=row[0], failed_count=row[1], locked_until=row[2], updated_by=row[3],
                           token_version=row[4])


def _logs(app_client):
    """用户管理留下的操作日志：(action, target_name, detail)，按先后。"""
    with app_client.factory() as db:
        return [(log.action, log.target_name, log.detail) for log in db.query(models.OperationLog)
                .filter(models.OperationLog.target_type == "user").order_by(models.OperationLog.id).all()]


class TestAccess:
    @pytest.mark.parametrize("method, path, body", ADMIN_ROUTES)
    def test_members_are_refused_and_change_nothing(self, app_client, member, method, path, body):
        response = app_client.client.request(method.upper(), path, json=body)

        assert response.status_code == 403
        assert response.json() == {"detail": "需要管理员权限"}
        assert _rows(app_client, models.User, "id") == []

    @pytest.mark.parametrize("method, path, body", [*ADMIN_ROUTES, ("get", "/api/users/simple", None)])
    def test_unauthenticated_requests_are_refused(self, app_client, method, path, body):
        app_client.app.dependency_overrides.pop(app_client.get_current_user)

        response = app_client.client.request(method.upper(), path, json=body)

        assert response.status_code == 401
        assert response.json() == {"detail": "未登录或登录已过期"}


class TestList:
    def test_lists_every_user_with_audit_names_and_without_secrets(self, app_client, tester):
        bob = _create_user(app_client.client, "bob", name="鲍勃")
        carol_id = _add_user(app_client, "carol", role="admin", name="卡罗尔")

        response = app_client.client.get("/api/users")

        assert response.status_code == 200
        users = response.json()
        assert [(u["id"], u["username"], u["role"]) for u in users] == [
            (TESTER, "tester", "admin"), (bob["id"], "bob", "member"), (carol_id, "carol", "admin")]
        assert (users[1]["created_by"], users[1]["created_by_name"], users[1]["updated_by_name"]) == (
            TESTER, "测试员", "测试员")
        assert "password_hash" not in users[1] and "avatar" not in users[1]

    def test_the_lightweight_list_is_open_to_members_and_falls_back_to_the_username(
            self, app_client, tester, member):
        bob_id = _add_user(app_client, "bob")
        carol_id = _add_user(app_client, "carol")  # 两人都没填显示名

        response = app_client.client.get("/api/users/simple")

        assert response.status_code == 200
        assert response.json() == [{"id": TESTER, "name": "测试员"}, {"id": bob_id, "name": "bob"},
                                   {"id": carol_id, "name": "carol"}]


class TestCreate:
    def test_creates_a_member_with_a_hashed_password_and_logs_it(self, app_client, tester):
        response = app_client.client.post("/api/users", json={
            "username": "bob", "password": PASSWORD, "name": "鲍勃", "department": " 测试部 "})

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["username"], body["name"], body["role"]) == ("bob", "鲍勃", "member")
        assert body["department"] == "测试部", "部门前后的空白要去掉"
        assert (body["created_by"], body["updated_by"]) == (TESTER, TESTER)
        assert auth.verify_password(PASSWORD, _stored(app_client, "bob").password_hash)
        assert "password_hash" not in body and PASSWORD not in response.text
        assert _logs(app_client) == [("create", "bob", None)]

    def test_display_name_defaults_to_the_username_and_an_unknown_role_to_member(self, app_client, tester):
        response = app_client.client.post("/api/users", json={
            "username": "bob", "password": PASSWORD, "role": "owner"})

        assert response.status_code == 200
        assert (response.json()["name"], response.json()["role"]) == ("bob", "member")

    def test_the_new_account_can_log_in_with_the_given_password(self, app_client, tester):
        _create_user(app_client.client, "bob")

        response = app_client.client.post("/api/auth/login", json={"username": "bob", "password": PASSWORD})

        assert response.status_code == 200
        assert response.json()["user"]["username"] == "bob"

    def test_refuses_a_username_already_taken(self, app_client, tester):
        response = app_client.client.post("/api/users", json={"username": "tester", "password": PASSWORD})

        assert response.status_code == 400
        assert response.json() == {"detail": "用户名已存在"}
        assert _rows(app_client, models.User, "username") == ["tester"]
        assert _logs(app_client) == []

    @pytest.mark.parametrize("password, detail", [
        ("123", "密码长度不能少于 8 位"),
        ("abcdefgh", "密码必须同时包含字母和数字"),
    ], ids=["too-short", "no-digit"])
    def test_refuses_a_weak_password(self, app_client, tester, password, detail):
        response = app_client.client.post("/api/users", json={"username": "bob", "password": password})

        assert response.status_code == 400
        assert response.json() == {"detail": detail}
        assert _rows(app_client, models.User, "username") == ["tester"]

    @pytest.mark.parametrize("username, fragment", [
        ("", "username: Value error, 用户名至少 2 个字符"),
        ("   ", "username: Value error, 用户名至少 2 个字符"),
        ("a", "username: Value error, 用户名至少 2 个字符"),
        ("长" * 51, "username: String should have at most 50 characters"),
    ], ids=["empty", "blank", "one-character", "overlong"])
    def test_refuses_a_username_that_cannot_be_used(self, app_client, tester, username, fragment):
        """与自助注册同一个口径：空串 / 空白 / 单个字符的用户名此前照收"""
        response = app_client.client.post("/api/users", json={"username": username, "password": PASSWORD})

        assert response.status_code == 422
        assert fragment in response.json()["detail"]
        assert _rows(app_client, models.User, "username") == ["tester"]
        assert _logs(app_client) == []

    def test_surrounding_space_of_the_username_is_trimmed(self, app_client, tester):
        response = app_client.client.post("/api/users", json={"username": " bob ", "password": PASSWORD})

        assert response.status_code == 200, response.text
        assert response.json()["username"] == "bob"

    def test_rejects_a_payload_without_a_password(self, app_client, tester):
        response = app_client.client.post("/api/users", json={"username": "bob"})

        assert response.status_code == 422
        assert response.json() == {"code": "validation_error", "detail": "password: Field required"}


class TestUpdateRole:
    def test_promotes_a_member_and_logs_the_change(self, app_client, tester):
        bob_id = _add_user(app_client, "bob")

        response = app_client.client.put(f"/api/users/{bob_id}/role", json={"role": "admin"})

        assert response.status_code == 200, response.text
        assert response.json()["role"] == "admin"
        assert _rows(app_client, models.User, "username", "role", "updated_by") == [
            ("tester", "admin", None), ("bob", "admin", TESTER)]
        assert _logs(app_client) == [("update", "bob", "修改角色为admin")]

    def test_an_administrator_may_be_demoted_while_another_one_remains(self, app_client, tester):
        bob_id = _add_user(app_client, "bob", role="admin")

        response = app_client.client.put(f"/api/users/{bob_id}/role", json={"role": "member"})

        assert response.status_code == 200
        assert response.json()["role"] == "member"
        assert _rows(app_client, models.User, "username", "role") == [("tester", "admin"), ("bob", "member")]

    def test_the_last_administrator_cannot_be_demoted(self, app_client, tester):
        _add_user(app_client, "bob")

        response = app_client.client.put(f"/api/users/{TESTER}/role", json={"role": "member"})

        assert response.status_code == 400
        assert response.json() == {"detail": "至少保留一个管理员"}
        assert _rows(app_client, models.User, "username", "role") == [("tester", "admin"), ("bob", "member")]
        assert _logs(app_client) == []

    @pytest.mark.parametrize("role", ["owner", ""], ids=["unknown", "empty"])
    def test_rejects_a_role_outside_the_whitelist(self, app_client, tester, role):
        bob_id = _add_user(app_client, "bob")

        response = app_client.client.put(f"/api/users/{bob_id}/role", json={"role": role})

        assert response.status_code == 400
        assert response.json() == {"detail": "角色无效"}
        assert _rows(app_client, models.User, "username", "role") == [("tester", "admin"), ("bob", "member")]

    def test_unknown_user_is_404(self, app_client, tester):
        response = app_client.client.put("/api/users/999/role", json={"role": "admin"})

        assert response.status_code == 404
        assert response.json() == {"detail": "用户不存在"}


class TestUpdateInfo:
    @staticmethod
    def _payload(**overrides):
        payload = {"username": "bob", "name": "鲍勃", "phone": "13800138000", "email": "bob@example.com",
                   "department": "测试部", "role": "member"}
        payload.update(overrides)
        return payload

    def test_saves_every_field_and_logs_what_changed(self, app_client, tester):
        bob_id = _add_user(app_client, "bob")

        response = app_client.client.put(f"/api/users/{bob_id}", json=self._payload())

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["username"], body["name"], body["phone"], body["email"]) == (
            "bob", "鲍勃", "13800138000", "bob@example.com")
        assert (body["department"], body["role"]) == ("测试部", "member")
        assert _rows(app_client, models.User, "name", "phone", "email", "department", "role", "updated_by",
                     username="bob") == [("鲍勃", "13800138000", "bob@example.com", "测试部", "member", TESTER)]
        assert _logs(app_client) == [("update", "bob", ("显示名 -> 鲍勃；手机号 -> 13800138000；"
                                                        "邮箱 -> bob@example.com；部门 -> 测试部"))]

        again = app_client.client.put(f"/api/users/{bob_id}", json=self._payload())

        assert again.status_code == 200
        assert _logs(app_client)[1] == ("update", "bob", "无变更")

    def test_may_keep_its_own_username_and_role(self, app_client, tester):
        """用户名没变不算「已被占用」：原样提交的用户名不会出现在变更记录里。"""
        bob_id = _add_user(app_client, "bob", name="鲍勃")

        response = app_client.client.put(f"/api/users/{bob_id}", json=self._payload())

        assert response.status_code == 200
        assert _rows(app_client, models.User, "username", "role") == [("tester", "admin"), ("bob", "member")]
        assert _logs(app_client) == [("update", "bob", "手机号 -> 13800138000；邮箱 -> bob@example.com；部门 -> 测试部")]

    def test_refuses_a_username_taken_by_another_user(self, app_client, tester):
        _add_user(app_client, "carol")
        bob_id = _add_user(app_client, "bob")

        response = app_client.client.put(f"/api/users/{bob_id}", json=self._payload(username="carol"))

        assert response.status_code == 400
        assert response.json() == {"detail": "用户名已存在"}
        assert _rows(app_client, models.User, "username") == ["tester", "carol", "bob"]
        assert _logs(app_client) == []

    @pytest.mark.parametrize("overrides, detail", [
        ({"phone": "12345"}, "手机号格式不正确"),
        ({"email": "not-an-email"}, "邮箱格式不正确"),
        ({"role": "owner"}, "角色无效"),
    ], ids=["bad-phone", "bad-email", "bad-role"])
    def test_rejects_malformed_values(self, app_client, tester, overrides, detail):
        bob_id = _add_user(app_client, "bob")

        response = app_client.client.put(f"/api/users/{bob_id}", json=self._payload(**overrides))

        assert response.status_code == 400
        assert response.json() == {"detail": detail}
        assert _rows(app_client, models.User, "phone", "email", "role", username="bob") == [(None, None, "member")]

    def test_refuses_contact_details_already_used_by_another_user(self, app_client, tester):
        _add_user(app_client, "carol", phone="13800138000", email="carol@example.com")
        bob_id = _add_user(app_client, "bob")

        phone = app_client.client.put(f"/api/users/{bob_id}", json=self._payload())
        # 手机号查重在邮箱之前：这里不填手机号，才会走到邮箱查重
        email = app_client.client.put(f"/api/users/{bob_id}",
                                      json=self._payload(phone=None, email="CAROL@example.com"))

        assert (phone.status_code, phone.json()) == (400, {"detail": "手机号已被其他用户使用"})
        assert (email.status_code, email.json()) == (400, {"detail": "邮箱已被其他用户使用"})
        assert _rows(app_client, models.User, "phone", "email", username="bob") == [(None, None)]

    def test_the_last_administrator_cannot_be_edited_down_to_a_member(self, app_client, tester):
        response = app_client.client.put(f"/api/users/{TESTER}", json=self._payload(
            username="tester", role="member"))

        assert response.status_code == 400
        assert response.json() == {"detail": "至少保留一个管理员"}
        assert _rows(app_client, models.User, "username", "role") == [("tester", "admin")]

    def test_a_one_character_username_is_rejected_by_validation(self, app_client, tester):
        bob_id = _add_user(app_client, "bob")

        response = app_client.client.put(f"/api/users/{bob_id}", json=self._payload(username="b"))

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"
        assert _rows(app_client, models.User, "username") == ["tester", "bob"]

    def test_unknown_user_is_404(self, app_client, tester):
        response = app_client.client.put("/api/users/999", json=self._payload())

        assert response.status_code == 404
        assert response.json() == {"detail": "用户不存在"}


class TestResetPassword:
    def test_sets_the_new_password_and_signs_the_user_out(self, app_client, tester):
        """重置之后对方已经登录的会话失效；旧机制留在库里的锁定两列不再动（账号级锁定已停用）"""
        bob_id = _add_user(app_client, "bob", password="OldPass123", failed_count=4,
                           locked_until=datetime.now() + timedelta(minutes=5))
        with app_client.factory() as db:
            bob_token = auth.create_token(db.get(models.User, bob_id))

        response = app_client.client.put(f"/api/users/{bob_id}/password", json={"password": "NewPass456"})

        assert response.status_code == 200
        assert response.json() == {"message": "密码已重置"}
        stored = _stored(app_client, "bob")
        assert auth.verify_password("NewPass456", stored.password_hash)
        assert not auth.verify_password("OldPass123", stored.password_hash)
        assert (stored.failed_count, stored.updated_by, stored.token_version) == (4, TESTER, 1)
        assert stored.locked_until is not None
        assert _logs(app_client) == [("update", "bob", "重置密码")]
        # bob 来时带的令牌已作废
        app_client.app.dependency_overrides.pop(app_client.get_current_user)
        me = app_client.client.get("/api/auth/me", headers={"Authorization": f"Bearer {bob_token}"})
        assert (me.status_code, me.json()) == (401, {"detail": "登录已失效，请重新登录"})
        login = app_client.client.post("/api/auth/login", json={"username": "bob", "password": "NewPass456"})
        assert login.status_code == 200

    @pytest.mark.parametrize("password, detail", [
        ("123", "密码长度不能少于 8 位"),
        ("abcdefgh", "密码必须同时包含字母和数字"),
    ], ids=["too-short", "no-digit"])
    def test_refuses_a_weak_password_and_keeps_the_old_one(self, app_client, tester, password, detail):
        bob_id = _add_user(app_client, "bob")

        response = app_client.client.put(f"/api/users/{bob_id}/password", json={"password": password})

        assert response.status_code == 400
        assert response.json() == {"detail": detail}
        assert auth.verify_password(PASSWORD, _stored(app_client, "bob").password_hash)
        assert _logs(app_client) == []

    def test_unknown_user_is_404(self, app_client, tester):
        response = app_client.client.put("/api/users/999/password", json={"password": "NewPass456"})

        assert response.status_code == 404
        assert response.json() == {"detail": "用户不存在"}


class TestDelete:
    def test_deletes_another_user_and_logs_it(self, app_client, tester):
        bob_id = _add_user(app_client, "bob")

        response = app_client.client.delete(f"/api/users/{bob_id}")

        assert response.status_code == 200
        assert response.json() == {"message": "已删除"}
        assert _rows(app_client, models.User, "username") == ["tester"]
        assert _logs(app_client) == [("delete", "bob", None)]

    def test_an_administrator_cannot_delete_themself(self, app_client, tester):
        response = app_client.client.delete(f"/api/users/{TESTER}")

        assert response.status_code == 400
        assert response.json() == {"detail": "不能删除自己"}
        assert _rows(app_client, models.User, "username") == ["tester"]
        assert _logs(app_client) == []

    def test_another_administrator_can_be_deleted_while_one_remains(self, app_client, tester):
        bob_id = _add_user(app_client, "bob", role="admin")

        response = app_client.client.delete(f"/api/users/{bob_id}")

        assert response.status_code == 200
        assert _rows(app_client, models.User, "username", "role") == [("tester", "admin")]

    def test_the_only_administrator_row_cannot_be_deleted(self, app_client):
        """这条保护只有操作人不是库里的 admin 行时才走得到（登录替身正是如此）：
        先造一个成员占住 id=1，让库里唯一的 admin 不是操作人自己的 id。"""
        _add_user(app_client, "carol")
        admin_id = _add_user(app_client, "root", role="admin")

        response = app_client.client.delete(f"/api/users/{admin_id}")

        assert response.status_code == 400
        assert response.json() == {"detail": "至少保留一个管理员"}
        assert _rows(app_client, models.User, "username", "role") == [("carol", "member"), ("root", "admin")]

    def test_unknown_user_is_404(self, app_client, tester):
        response = app_client.client.delete("/api/users/999")

        assert response.status_code == 404
        assert response.json() == {"detail": "用户不存在"}
