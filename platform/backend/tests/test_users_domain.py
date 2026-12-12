"""users 域函数单测（router→crud 收敛后的新接缝）。

接缝：app.crud.users 模块的域函数（create_user / update_user_info / update_role / reset_password / delete_user）。
router 保留 HTTP 语义（状态码/权限），不变量（唯一性/最后管理员保护/审计）全部收进域函数。
令牌版本（token_version）每涨一格，此前签发的登录令牌全部作废——校验在 app/auth.py，
这里的域函数只管「什么时候涨」。
"""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import sessionmaker

from app import models
from app.crud import users as users_domain


class FakeDb:
    """first() 按队列消费；all() 返回空列表；count() 返回 admin_count"""

    def __init__(self, first_results=(), admin_count=2):
        self._queue = list(first_results)
        self.admin_count = admin_count
        self.added = []
        self.committed = 0
        self.updated = 0

    def query(self, *_a, **_kw):
        db = self

        class _Q:
            def filter(self, *a, **kw):
                return self

            def first(self):
                return db._queue.pop(0) if db._queue else None

            def count(self):
                return db.admin_count

            def all(self):
                return []

            def update(self, *a, **kw):
                db.updated += 1
                return 0

            def in_(self, *a):
                return self

        return _Q()

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        self.committed += 1

    def refresh(self, _obj):
        pass


def _admin():
    return SimpleNamespace(id=9, username="boss", role="admin")


def _make_user(uid=1, username="u1", role="member"):
    return SimpleNamespace(
        id=uid, username=username, name=username, role=role,
        phone=None, email=None, department=None, created_by=None, updated_by=None, token_version=0,
    )


class TestCreateUser:
    def test_duplicate_username_raises_400(self):
        db = FakeDb(first_results=[_make_user(username="taken")])
        req = SimpleNamespace(username="taken", password="abc12345", name="", role="member")
        with pytest.raises(HTTPException) as e:
            users_domain.create_user(db, req, operator=_admin())
        assert e.value.status_code == 400
        assert "已存在" in e.value.detail

    def test_create_hashes_password_and_defaults_role(self):
        db = FakeDb(first_results=[None])
        req = SimpleNamespace(username="newbie", password="abc12345", name="", role="hacker", department=" 测试部 ")
        user = users_domain.create_user(db, req, operator=_admin())
        assert user.username == "newbie"
        # 密码哈希而非明文
        assert user.password_hash != "abc12345"
        # 非法角色回退 member
        assert user.role == "member"
        # 部门随创建写入并去空白
        assert user.department == "测试部"
        assert db.added and db.committed >= 1


class TestUpdateUserInfo:
    def test_last_admin_demote_raises_400(self):
        """目标用户是唯一 admin 且要降级 → 400（username/phone/email 查重先通过）"""
        user = _make_user(uid=9, username="boss", role="admin")
        # first() 队列：username 查重 → None（无重复）；phone/email 为空跳过查重；count=1 触发保护
        db = FakeDb(first_results=[None], admin_count=1)
        req = SimpleNamespace(username="boss", name="b", phone="", email="", role="member")
        with pytest.raises(HTTPException) as e:
            users_domain.update_user_info(db, user, req, operator=_admin())
        assert e.value.status_code == 400
        assert "管理员" in e.value.detail

    def test_success_applies_fields_and_returns_changes(self):
        user = _make_user(uid=2, username="old", role="member")
        db = FakeDb(first_results=[None, None, None], admin_count=2)
        req = SimpleNamespace(username="new", name="新名", phone="13800138000", email="a@b.com", department=None, role="member")
        users_domain.update_user_info(db, user, req, operator=_admin())
        assert user.username == "new"
        assert user.phone == "13800138000"
        assert user.email == "a@b.com"
        assert db.committed >= 1


class TestDeleteUser:
    def test_cannot_delete_self(self):
        admin = _admin()
        db = FakeDb(first_results=[admin])
        with pytest.raises(HTTPException) as e:
            users_domain.delete_user(db, admin, operator=admin)
        assert e.value.status_code == 400

    def test_last_admin_delete_raises_400(self):
        user = _make_user(uid=5, username="last", role="admin")
        db = FakeDb(first_results=[user], admin_count=1)
        with pytest.raises(HTTPException) as e:
            users_domain.delete_user(db, user, operator=_admin())
        assert e.value.status_code == 400
        assert "管理员" in e.value.detail

    def test_deleting_a_member_hands_their_projects_to_the_admin(self, make_sqlite_engine):
        """建过项目的成员被删：项目移交给操作的管理员，回话里要说移交了几个"""
        engine = make_sqlite_engine()
        models.Base.metadata.create_all(engine)
        db = sessionmaker(bind=engine)()
        alice = models.User(id=2, username="alice", password_hash="x", name="A", role="member")
        bob = models.User(id=3, username="bob", password_hash="x", name="B", role="member")
        admin = models.User(id=9, username="boss", password_hash="x", name="Boss", role="admin")
        db.add_all([alice, bob, admin])
        db.commit()
        for name, owner, created_by in (("甲", 2, 2), ("乙", None, 2), ("丙", 3, 3)):   # 乙：归属为空、按创建人算
            db.add(models.Project(name=name, owner_id=owner, created_by=created_by))
        db.commit()

        handed_over = users_domain.delete_user(db, alice, operator=admin)

        assert handed_over == 2
        db.expire_all()
        db.close()
        assert {p.name: p.owner_id for p in db.query(models.Project).all()} == {"甲": 9, "乙": 9, "丙": 3}
        assert db.get(models.User, 2) is None


class TestTokenVersion:
    """重置密码、改角色要涨令牌版本（审计 SEC-07）：此前重置密码之后，对方手里的会话还能用 7 天。
    版本是在数据库里加一的，所以这几条用真的会话看"""

    @pytest.fixture()
    def db(self, make_sqlite_engine):
        engine = make_sqlite_engine()
        models.Base.metadata.create_all(engine)
        with sessionmaker(bind=engine)() as session:
            yield session

    @pytest.fixture()
    def world(self, db):
        admin = models.User(id=9, username="boss", password_hash="x", name="Boss", role="admin")
        user = models.User(id=1, username="u1", password_hash="x", name="U1", role="member")
        db.add_all([admin, user])
        db.commit()
        return db, user, admin

    @staticmethod
    def _version(db, user_id=1):
        db.expire_all()
        return db.get(models.User, user_id).token_version

    def test_resetting_a_password_bumps_it(self, world):
        db, user, admin = world
        users_domain.reset_password(db, user, "newPass456", operator=admin)
        assert self._version(db) == 1

    def test_a_rejected_reset_leaves_it_alone(self, world):
        db, user, admin = world
        with pytest.raises(HTTPException):
            users_domain.reset_password(db, user, "123", operator=admin)
        assert self._version(db) == 0

    def test_changing_a_role_bumps_it(self, world):
        db, user, admin = world
        users_domain.update_role(db, user, "admin", operator=admin)
        assert self._version(db) == 1

    def test_saving_the_same_role_leaves_it_alone(self, world):
        db, user, admin = world
        user.role = "admin"
        db.commit()
        users_domain.update_role(db, user, "admin", operator=admin)
        assert self._version(db) == 0

    def test_editing_with_a_new_role_bumps_it(self, world):
        db, user, admin = world
        req = SimpleNamespace(username="old", name=None, phone="", email="", department=None, role="admin")
        users_domain.update_user_info(db, user, req, operator=admin)
        assert self._version(db) == 1

    def test_editing_without_a_role_change_leaves_it_alone(self, world):
        db, user, admin = world
        req = SimpleNamespace(username="new", name="新名", phone="13800138000", email="a@b.com", department=None,
                              role="member")
        users_domain.update_user_info(db, user, req, operator=admin)
        assert self._version(db) == 0

    def test_two_retirements_that_read_the_same_old_version_both_count(self, db):
        """本人改密和管理员重置撞在一起：两个请求都读到旧版本 4。读出来加一再写回的话，
        后写的会把先写的盖掉，中间签出的令牌本该作废却还活着"""
        db.add(models.User(id=1, username="u1", password_hash="x", name="U1", role="member", token_version=4))
        db.commit()
        factory = sessionmaker(bind=db.get_bind())

        with factory() as first, factory() as second:
            seen_by_first = first.get(models.User, 1)
            seen_by_second = second.get(models.User, 1)        # 两个请求都读到 4
            users_domain._retire_tokens(seen_by_first)
            first.commit()
            users_domain._retire_tokens(seen_by_second)
            second.commit()

        assert self._version(db) == 6
