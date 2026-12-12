"""2c 首次登录强制改密：单测。

覆盖：
- UserOut / ChangePasswordRequest schema 字段
- change_password 接口核心逻辑（成功改密/验当前密码/强度校验/新旧不同/标记清空/带回新令牌）
- User 模型 must_change_password、token_version 字段

接口函数直接调用（不启 TestClient），跑在内存 SQLite 上：令牌版本是在数据库里加一、
提交后重新读回来再签新令牌的，假的会话演不了这一步。路由层的表现（状态码、限速、
旧令牌作废）在 tests/routers/test_auth_routes.py 和 tests/test_token_revocation.py。
"""
import pytest
from fastapi import HTTPException
from sqlalchemy.orm import sessionmaker

from app import auth, models
from app.models import User
from app.routers.auth import change_password
from app.schemas import ChangePasswordRequest, UserOut


@pytest.fixture()
def db(make_sqlite_engine):
    engine = make_sqlite_engine()
    models.Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as session:
        yield session


def _make_user(db, username="admin", password="admin123", must_change=True):
    """建一个带真实密码哈希的用户"""
    user = User(username=username, password_hash=auth.hash_password(password), name=username,
                role="admin", must_change_password=must_change)
    db.add(user)
    db.commit()
    return user


def _stored(db, user_id):
    """另开一个会话读这一行：看到的是落库后的样子"""
    with sessionmaker(bind=db.get_bind())() as fresh:
        return fresh.get(User, user_id)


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
    def test_success_updates_password_and_clears_flag(self, db):
        user = _make_user(db, password="admin123", must_change=True)
        data = ChangePasswordRequest(new_password="newSecure123")

        result = change_password(data, user, db)

        assert result["message"] == "密码修改成功"
        assert auth.decode_token(result["token"])["uid"] == user.id      # 改完带回新令牌：来时带的那个已经作废
        assert user.must_change_password is False
        # 新密码能验证通过，旧密码不再有效；令牌版本落库了
        stored = _stored(db, user.id)
        assert auth.verify_password("newSecure123", stored.password_hash)
        assert not auth.verify_password("admin123", stored.password_hash)
        assert stored.token_version == 1

    @pytest.mark.parametrize("new_password", ["123", "12345678", "abcdefgh"],
                             ids=["too-short", "no-letters", "no-digits"])
    def test_weak_password_raises_400_and_changes_nothing(self, db, new_password):
        user = _make_user(db)

        with pytest.raises(HTTPException) as exc:
            change_password(ChangePasswordRequest(new_password=new_password), user, db)

        assert exc.value.status_code == 400
        stored = _stored(db, user.id)
        assert stored.must_change_password is True            # 未改
        assert stored.token_version == 0
        assert auth.verify_password("admin123", stored.password_hash)

    def test_same_as_current_password_raises_400(self, db):
        user = _make_user(db, password="samePass123", must_change=True)

        with pytest.raises(HTTPException) as exc:
            change_password(ChangePasswordRequest(new_password="samePass123"), user, db)

        assert exc.value.status_code == 400
        assert "相同" in exc.value.detail
        assert _stored(db, user.id).must_change_password is True

    def test_change_password_then_the_new_one_verifies(self, db):
        """改密后用新密码能验证通过，标记清空"""
        user = _make_user(db, password="oldPass123", must_change=True)

        change_password(ChangePasswordRequest(new_password="brandNew456"), user, db)

        stored = _stored(db, user.id)
        assert auth.verify_password("brandNew456", stored.password_hash)
        assert stored.must_change_password is False

    def test_a_voluntary_change_needs_the_current_password(self, db):
        """不是强制改密的用户要验当前密码：不给、给错都不动密码（此前只填新密码就能改）"""
        user = _make_user(db, username="alice", password="userPass1", must_change=False)
        ok = ChangePasswordRequest(current_password="userPass1", new_password="newUserPass2")

        result = change_password(ok, user, db)

        assert result["message"] == "密码修改成功"
        assert auth.verify_password("newUserPass2", _stored(db, user.id).password_hash)

        other = _make_user(db, username="bob", password="userPass1", must_change=False)
        for wrong in (ChangePasswordRequest(new_password="newUserPass2"),
                      ChangePasswordRequest(current_password="wrong-pass1", new_password="newUserPass2")):
            with pytest.raises(HTTPException) as exc:
                change_password(wrong, other, db)
            assert exc.value.status_code == 400
        stored = _stored(db, other.id)
        assert auth.verify_password("userPass1", stored.password_hash)      # 密码没动
        assert stored.token_version == 0
