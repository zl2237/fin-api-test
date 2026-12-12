"""2c 首次登录强制改密：单测。

覆盖：
- UserOut / ChangePasswordRequest schema 字段
- change_password 接口核心逻辑（成功改密/验当前密码/强度校验/新旧不同/标记清空/带回新令牌）
- User 模型 must_change_password 字段默认值
"""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import auth
from app.models import User
from app.routers.auth import change_password
from app.schemas import ChangePasswordRequest, UserOut


class FakeDb:
    """模拟 Session：记录 commit 调用"""

    def __init__(self):
        self.committed = False

    def commit(self):
        self.committed = True


def _make_user(password="admin123", must_change=True):
    """构造带真实密码哈希的 fake user"""
    return SimpleNamespace(
        id=1,
        username="admin",
        password_hash=auth.hash_password(password),
        name="管理员",
        role="admin",
        must_change_password=must_change,
        token_version=0,
    )


# ==================== Schema 层 ====================
class TestSchemaFields:
    def test_userout_has_must_change_password(self):
        fields = UserOut.model_fields
        assert "must_change_password" in fields

    def test_userout_must_change_password_defaults_false(self):
        """UserOut 的 must_change_password 默认 False（兼容旧用户）"""
        schema = UserOut(id=1, username="x")
        assert schema.must_change_password is False

    def test_change_password_request_accepts_new_password(self):
        req = ChangePasswordRequest(new_password="newPass123")
        assert req.new_password == "newPass123"


    def test_change_password_request_takes_the_current_password(self):
        """要不要当前密码看账号状态（强制改密不要），schema 层只管可选"""
        assert ChangePasswordRequest(new_password="newPass123").current_password is None
        assert ChangePasswordRequest(new_password="newPass123", current_password="oldPass123").current_password == "oldPass123"


# ==================== 模型层 ====================
class TestUserModel:
    def test_must_change_password_column_exists(self):
        cols = [c.name for c in User.__table__.columns]
        assert "must_change_password" in cols

    def test_must_change_password_default_false(self):
        """模型层默认值 False（仅默认 admin 创建时显式设 True）"""
        col = User.__table__.c.must_change_password
        # default=False 用于 ORM 层，server_default 在迁移里设为 0
        assert col.default is not None
        # default.arg 可能是 False 或 callable
        if callable(col.default.arg):
            assert col.default.arg(None) is False
        else:
            assert col.default.arg is False


    def test_token_version_column_exists_with_a_default(self):
        assert "token_version" in [c.name for c in User.__table__.columns]
        assert str(User.__table__.c.token_version.server_default.arg) == "0"


# ==================== change_password 接口 ====================
class TestChangePassword:
    def test_success_updates_password_and_clears_flag(self):
        user = _make_user(password="admin123", must_change=True)
        db = FakeDb()
        data = ChangePasswordRequest(new_password="newSecure123")

        result = change_password(data, user, db)

        assert result["message"] == "密码修改成功"
        assert auth.decode_token(result["token"])["uid"] == 1      # 改完带回新令牌：来时带的那个已经作废
        assert db.committed is True
        assert user.must_change_password is False
        # 新密码能验证通过
        assert auth.verify_password("newSecure123", user.password_hash) is True
        # 旧密码不再有效
        assert auth.verify_password("admin123", user.password_hash) is False

    def test_weak_password_raises_400(self):
        user = _make_user(must_change=True)
        db = FakeDb()
        data = ChangePasswordRequest(new_password="123")  # 太短

        with pytest.raises(HTTPException) as exc:
            change_password(data, user, db)
        assert exc.value.status_code == 400
        assert user.must_change_password is True  # 未改
        assert db.committed is False

    def test_password_no_letters_raises_400(self):
        user = _make_user(must_change=True)
        db = FakeDb()
        data = ChangePasswordRequest(new_password="12345678")  # 无字母

        with pytest.raises(HTTPException) as exc:
            change_password(data, user, db)
        assert exc.value.status_code == 400

    def test_password_no_digits_raises_400(self):
        user = _make_user(must_change=True)
        db = FakeDb()
        data = ChangePasswordRequest(new_password="abcdefgh")  # 无数字

        with pytest.raises(HTTPException) as exc:
            change_password(data, user, db)
        assert exc.value.status_code == 400

    def test_same_as_current_password_raises_400(self):
        user = _make_user(password="samePass123", must_change=True)
        db = FakeDb()
        data = ChangePasswordRequest(new_password="samePass123")

        with pytest.raises(HTTPException) as exc:
            change_password(data, user, db)
        assert exc.value.status_code == 400
        assert "相同" in exc.value.detail
        assert user.must_change_password is True
        assert db.committed is False

    def test_change_password_then_can_login_with_new(self):
        """改密后用新密码能验证通过，标记清空"""
        user = _make_user(password="oldPass123", must_change=True)
        db = FakeDb()
        data = ChangePasswordRequest(new_password="brandNew456")

        change_password(data, user, db)

        assert auth.verify_password("brandNew456", user.password_hash) is True
        assert user.must_change_password is False

    def test_a_voluntary_change_needs_the_current_password(self):
        """不是强制改密的用户要验当前密码：不给、给错都不动密码（此前只填新密码就能改）"""
        user = _make_user(password="userPass1", must_change=False)
        data = ChangePasswordRequest(current_password="userPass1", new_password="newUserPass2")

        result = change_password(data, user, FakeDb())

        assert result["message"] == "密码修改成功"
        assert auth.verify_password("newUserPass2", user.password_hash) is True

        user = _make_user(password="userPass1", must_change=False)
        db = FakeDb()
        with pytest.raises(HTTPException) as exc:
            change_password(ChangePasswordRequest(new_password="newUserPass2"), user, db)
        assert (exc.value.status_code, exc.value.detail) == (400, "请输入当前密码")
        assert db.committed is False
        assert auth.verify_password("userPass1", user.password_hash) is True
