"""auth 域函数单测（router 内联 ORM 收敛后的接缝）。

已知事实独立复述自 auth.py 路由现行为：
- 用户名或密码错误 → 401（不存在的账号也算一遍密码，响应时间上分不出来）；不往库里写任何东西
- 旧机制留在库里的锁定（failed_count / locked_until）不再拦登录——限速改按来源地址数，
  在 core/login_throttle.py
- 注册：重名 400；首个用户 admin，其余 member
- 改密：要验当前密码（强制改密除外）；与当前密码相同 400；成功清除 must_change_password、令牌版本加一
- 头像：非法格式 400；超过 200KB 400
"""
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.auth import hash_password
from app.crud import auth as auth_domain

PWD = "abc12345"


class FakeDb:
    def __init__(self, first_results=(), count=0):
        self._queue = list(first_results)
        self._count = count
        self.added = []
        self.committed = 0
        self.refreshed = []

    def query(self, *_a, **_kw):
        db = self

        class _Q:
            def filter(self, *a, **kw):
                return self

            def first(self):
                return db._queue.pop(0) if db._queue else None

            def count(self):
                return db._count

        return _Q()

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        self.committed += 1

    def refresh(self, obj):
        self.refreshed.append(obj)


def _user(**over):
    base = dict(id=1, username="u1", password_hash=hash_password(PWD),
                role="member", failed_count=0, locked_until=None,
                must_change_password=False, avatar=None, name="U1", token_version=0)
    base.update(over)
    return SimpleNamespace(**base)


class TestAuthenticateUser:
    def test_a_lock_left_by_the_old_mechanism_no_longer_blocks_login(self):
        """旧实现是账号级的硬锁定（连续错 5 次锁 15 分钟）：库里的 locked_until 还在也不再拦。
        那套锁定任何人都触发得了——对着 admin 连错 5 次，管理员就被锁在外面（审计 SEC-08）"""
        u = _user(failed_count=5, locked_until=datetime.now() + timedelta(minutes=10))
        db = FakeDb(first_results=[u])
        assert auth_domain.authenticate_user(db, "u1", PWD) is u

    def test_wrong_password_is_401_and_touches_nothing(self):
        """失败不再往库里写计数：限速改在 core/login_throttle.py，按来源地址数"""
        u = _user(failed_count=2)
        db = FakeDb(first_results=[u])

        with pytest.raises(HTTPException) as e:
            auth_domain.authenticate_user(db, "u1", "wrong-password")

        assert (e.value.status_code, e.value.detail) == (401, "用户名或密码错误")
        assert u.failed_count == 2 and db.committed == 0

    def test_unknown_user_is_401_and_costs_the_same_as_a_wrong_password(self, monkeypatch):
        """不存在的账号也走一遍同样的密码计算：不然从响应时间上就看得出账号存不存在"""
        verified_against = []
        real_verify = auth_domain.verify_password

        def spy(password, stored):
            verified_against.append(stored)
            return real_verify(password, stored)

        monkeypatch.setattr(auth_domain, "verify_password", spy)
        db = FakeDb(first_results=[None])

        with pytest.raises(HTTPException) as e:
            auth_domain.authenticate_user(db, "ghost", PWD)

        assert (e.value.status_code, e.value.detail) == (401, "用户名或密码错误")
        assert verified_against == [auth_domain.DUMMY_PASSWORD_HASH]
        assert db.committed == 0

    def test_success_writes_nothing(self):
        u = _user(failed_count=3)
        db = FakeDb(first_results=[u])

        assert auth_domain.authenticate_user(db, "u1", PWD) is u
        assert db.committed == 0


class TestRegisterUser:
    def test_duplicate_username_400(self):
        db = FakeDb(first_results=[_user()])
        req = SimpleNamespace(username="u1", password=PWD, name=None)
        with pytest.raises(HTTPException) as e:
            auth_domain.register_user(db, req)
        assert e.value.status_code == 400

    def test_first_user_becomes_admin(self):
        db = FakeDb(first_results=[None], count=0)
        req = SimpleNamespace(username="root", password=PWD, name=None)
        u = auth_domain.register_user(db, req)
        assert u.role == "admin"

    def test_later_user_becomes_member(self):
        db = FakeDb(first_results=[None], count=3)
        req = SimpleNamespace(username="u2", password=PWD, name=None)
        u = auth_domain.register_user(db, req)
        assert u.role == "member"


class TestChangePassword:
    def test_same_as_current_400(self):
        u = _user()
        with pytest.raises(HTTPException) as e:
            auth_domain.change_password(FakeDb(), u, PWD, current_password=PWD)
        assert e.value.status_code == 400
        assert "相同" in e.value.detail

    def test_the_current_password_must_be_right(self):
        """不是强制改密的用户要验当前密码（审计 SEC-07）：此前只填新密码就能改，
        拿走会话的人改掉密码就把账号占了"""
        u = _user()
        db = FakeDb()
        before = u.password_hash
        with pytest.raises(HTTPException) as e:
            auth_domain.change_password(db, u, "xyz67890", current_password="wrong-pass1")
        assert (e.value.status_code, e.value.detail) == (400, "当前密码不正确")
        assert (u.password_hash, u.token_version, db.committed) == (before, 0, 0)

    def test_the_current_password_is_required(self):
        u = _user()
        with pytest.raises(HTTPException) as e:
            auth_domain.change_password(FakeDb(), u, "xyz67890")
        assert (e.value.status_code, e.value.detail) == (400, "请输入当前密码")
        assert auth_domain.verify_password(PWD, u.password_hash)      # 密码没动

    def test_success_updates_hash_and_flag(self):
        u = _user(must_change_password=True)
        db = FakeDb()
        auth_domain.change_password(db, u, "xyz67890")
        assert u.must_change_password is False
        assert u.password_hash != hash_password(PWD)
        assert db.committed >= 1

    def test_a_change_bumps_the_token_version_and_reloads_it(self):
        """每改一次密码令牌版本涨一格（在数据库里加一，提交后重新读回来给调用方签新令牌）；
        涨了多少、旧令牌作废在 tests/test_token_revocation.py 用真的库验"""
        u = _user(must_change_password=True, token_version=4)
        db = FakeDb()
        auth_domain.change_password(db, u, "xyz67890")
        assert db.committed == 1 and db.refreshed == [u]


class TestAvatar:
    def test_invalid_format_400(self):
        with pytest.raises(HTTPException) as e:
            auth_domain.validate_avatar("data:image/gif;base64,AAAA")
        assert e.value.status_code == 400

    def test_oversize_400(self):
        big = "data:image/png;base64," + "A" * (300 * 1024)
        with pytest.raises(HTTPException) as e:
            auth_domain.validate_avatar(big)
        assert e.value.status_code == 400

    def test_valid_avatar_passes(self):
        auth_domain.validate_avatar("data:image/png;base64,iVBORw0KGgo=")
