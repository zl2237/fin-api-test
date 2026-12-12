"""令牌作废（审计 SEC-07）：改密码、管理员重置密码、改角色之后，此前签发的登录令牌立刻失效。

此前令牌一经签发 7 天内一直有效，没有任何办法让它提前失效：密码改了、被人拿走的会话还在；
管理员给账号重置了密码，也踢不掉已经登录的那个人。现在 users 表记着一个「令牌版本」，
令牌里带着签发时的版本，和账号上的对不上就当没登录。

真实的 app.main:app 跑在一次性内存 SQLite 上，经 TestClient 走真实通道：先用 /api/auth/login
换令牌，再带着它调接口；管理员接口也用真实登录的管理员账号调，不用 conftest 的登录替身。
"""
import base64
import hashlib
import hmac
import json
import time

import pytest
from fastapi.security import HTTPAuthorizationCredentials

from app import auth, models

PASSWORD = "Passw0rd123"
NEW_PASSWORD = "NewPass456"


@pytest.fixture()
def real(app_client):
    """去掉登录替身：这个文件里的每个请求都带着真实登录换来的令牌"""
    app_client.app.dependency_overrides.pop(app_client.get_current_user)
    return app_client


def _add_user(app_client, username, password=PASSWORD, role="member") -> int:
    with app_client.factory() as db:
        user = models.User(username=username, password_hash=auth.hash_password(password), role=role)
        db.add(user)
        db.commit()
        user_id = user.id
    return user_id


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _login(client, username, password=PASSWORD) -> str:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return response.json()["token"]


def _login_status(client, username, password=PASSWORD) -> int:
    return client.post("/api/auth/login", json={"username": username, "password": password}).status_code


def _me(client, token) -> int:
    """带着这个令牌取当前用户：令牌还有效就是 200"""
    return client.get("/api/auth/me", headers=_bearer(token)).status_code


def _change_own_password(client, token):
    return client.post("/api/auth/change-password", headers=_bearer(token),
                       json={"current_password": PASSWORD, "new_password": NEW_PASSWORD})


def _legacy_token(user_id: int, username: str, role: str) -> str:
    """发版之前签发的令牌：签名有效，但没有版本号"""
    payload = {"uid": user_id, "username": username, "role": role, "exp": int(time.time()) + 3600}
    body = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode()
    digest = hmac.new(auth._SECRET_KEY.encode(), body.encode(), hashlib.sha256).digest()
    return f"{body}.{base64.urlsafe_b64encode(digest).decode()}"


class TestChangingYourOwnPassword:
    def test_the_token_you_came_with_is_retired_and_the_response_brings_a_new_one(self, real):
        """改完密码，这个会话之前用的令牌作废（别处拿走的也一样）；响应里带一个新的，接着用"""
        _add_user(real, "alice")
        old = _login(real.client, "alice")

        response = _change_own_password(real.client, old)

        assert response.status_code == 200, response.text
        assert response.json()["message"] == "密码修改成功"
        assert (_me(real.client, old), _me(real.client, response.json()["token"])) == (401, 200)

    def test_the_new_token_carries_the_next_version(self, real):
        _add_user(real, "alice")
        old = _login(real.client, "alice")

        new = _change_own_password(real.client, old).json()["token"]

        assert (auth.decode_token(old)["ver"], auth.decode_token(new)["ver"]) == (0, 1)

    def test_the_new_token_carries_whatever_version_the_account_is_at(self, real):
        alice_id = _add_user(real, "alice")
        with real.factory() as db:
            db.get(models.User, alice_id).token_version = 4
            db.commit()

        new = _change_own_password(real.client, _login(real.client, "alice")).json()["token"]

        assert auth.decode_token(new)["ver"] == 5

    def test_every_device_is_signed_out(self, real):
        """在手机上改了密码，电脑上那个会话也失效——此前两边都能用到 7 天期满"""
        _add_user(real, "alice")
        phone = _login(real.client, "alice")
        laptop = _login(real.client, "alice")

        assert _change_own_password(real.client, laptop).status_code == 200

        assert (_me(real.client, phone), _me(real.client, laptop)) == (401, 401)

    def test_the_old_password_stops_working_at_once(self, real):
        _add_user(real, "alice")
        _change_own_password(real.client, _login(real.client, "alice"))

        assert _login_status(real.client, "alice") == 401
        assert _me(real.client, _login(real.client, "alice", NEW_PASSWORD)) == 200


class TestAdminReset:
    def test_resetting_a_password_signs_the_user_out_and_retires_the_old_password(self, real):
        """管理员重置密码之后，那个人已经登录的会话全部失效，旧密码也登不了"""
        _add_user(real, "boss", role="admin")
        alice_id = _add_user(real, "alice")
        alice = _login(real.client, "alice")

        response = real.client.put(f"/api/users/{alice_id}/password", headers=_bearer(_login(real.client, "boss")),
                                   json={"password": NEW_PASSWORD})

        assert (response.status_code, response.json()) == (200, {"message": "密码已重置"})
        assert _me(real.client, alice) == 401
        assert _login_status(real.client, "alice") == 401
        assert _me(real.client, _login(real.client, "alice", NEW_PASSWORD)) == 200

    def test_an_admin_who_resets_their_own_password_has_to_sign_in_again(self, real):
        boss_id = _add_user(real, "boss", role="admin")
        boss = _login(real.client, "boss")

        response = real.client.put(f"/api/users/{boss_id}/password", headers=_bearer(boss),
                                   json={"password": NEW_PASSWORD})

        assert response.status_code == 200
        assert _me(real.client, boss) == 401


class TestRoleChanges:
    def test_a_promotion_signs_out_the_old_sessions(self, real):
        _add_user(real, "boss", role="admin")
        alice_id = _add_user(real, "alice")
        alice = _login(real.client, "alice")

        response = real.client.put(f"/api/users/{alice_id}/role", headers=_bearer(_login(real.client, "boss")),
                                   json={"role": "admin"})

        assert response.status_code == 200
        assert _me(real.client, alice) == 401
        again = real.client.get("/api/auth/me", headers=_bearer(_login(real.client, "alice"))).json()
        assert again["role"] == "admin"

    def test_a_demotion_signs_out_the_old_sessions(self, real):
        """把一个人降成普通成员：他手里那个「还是管理员」的会话跟着作废"""
        _add_user(real, "boss", role="admin")
        alice_id = _add_user(real, "alice", role="admin")
        alice = _login(real.client, "alice")

        response = real.client.put(f"/api/users/{alice_id}/role", headers=_bearer(_login(real.client, "boss")),
                                   json={"role": "member"})

        assert response.status_code == 200
        assert _me(real.client, alice) == 401
        again = real.client.get("/api/auth/me", headers=_bearer(_login(real.client, "alice"))).json()
        assert again["role"] == "member"

    def test_saving_the_same_role_keeps_the_session(self, real):
        _add_user(real, "boss", role="admin")
        alice_id = _add_user(real, "alice")
        alice = _login(real.client, "alice")

        response = real.client.put(f"/api/users/{alice_id}/role", headers=_bearer(_login(real.client, "boss")),
                                   json={"role": "member"})

        assert response.status_code == 200
        assert _me(real.client, alice) == 200

    @pytest.mark.parametrize("role, expected", [("admin", 401), ("member", 200)], ids=["role-changed", "same-role"])
    def test_editing_a_user(self, real, role, expected):
        """编辑用户时顺带改了角色，同样作废；只改资料不动角色，会话照旧"""
        _add_user(real, "boss", role="admin")
        alice_id = _add_user(real, "alice")
        alice = _login(real.client, "alice")

        response = real.client.put(f"/api/users/{alice_id}", headers=_bearer(_login(real.client, "boss")),
                                   json={"username": "alice", "name": "爱丽丝", "phone": None, "email": None,
                                         "department": "测试部", "role": role})

        assert response.status_code == 200, response.text
        assert _me(real.client, alice) == expected


class TestTokensFromBeforeThisVersion:
    def test_a_token_without_a_version_keeps_working_until_the_first_change(self, real):
        """发版那一刻大家都带着旧格式的令牌（没有版本号）：按版本 0 算，谁都不用重新登录；
        账号的版本第一次涨上去之后它们才作废"""
        alice_id = _add_user(real, "alice")
        legacy = _legacy_token(alice_id, "alice", "member")
        assert _me(real.client, legacy) == 200

        assert _change_own_password(real.client, legacy).status_code == 200

        assert _me(real.client, legacy) == 401


class TestOptionalAuth:
    def test_a_retired_token_resolves_to_nobody(self, real):
        alice_id = _add_user(real, "alice")
        token = _login(real.client, "alice")
        cred = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        with real.factory() as db:
            before = auth.get_optional_user(cred, db)
            db.get(models.User, alice_id).token_version += 1
            db.commit()
            after = auth.get_optional_user(cred, db)

        assert (before.id, after) == (alice_id, None)
