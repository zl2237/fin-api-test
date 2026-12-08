"""环境密钥「读取脱敏 / 写入保持不变」单测（安全审计 S3 的回归测试）。

两层：
- 纯函数：五个配置列的脱敏规则、占位符按路径还原
- 路由函数 + 真实 SQLite 内存库：接口下发的是脱敏副本，且库里的原值不会被
  占位符覆盖（脱敏实现一旦改成直接改 ORM 对象，这里会最先红）
"""
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import models, schemas
from app.routers import environments as env_router
from app.services.environment_secrets import (
    MASK,
    mask_environment_config,
    masked_environment,
    restore_environment_update,
    restore_masked,
)


# ==================== 纯函数：脱敏规则 ====================
class TestMaskRules:
    def test_db_password_masked_only_when_non_empty(self):
        cfg = {"host": "10.0.0.1", "user": "root", "password": "p@ss", "database": "biz"}
        out = mask_environment_config("db_config", cfg)
        assert out["password"] == MASK
        assert out["host"] == "10.0.0.1"
        assert out["user"] == "root"
        assert out["database"] == "biz"
        # 空值原样返回：区分「没配」与「配了」
        assert mask_environment_config("db_config", {"password": ""})["password"] == ""

    def test_login_body_secret_keys_masked_recursively(self):
        cfg = {
            "enabled": True,
            "login_path": "/login",
            "login_body": {
                "username": "tester",
                "password": "secret-pwd",
                "profile": {"accessToken": "tok", "nick": "昵称"},
            },
            # 这些键名带 token/auth 但不是密钥，不能被误遮
            "token_jsonpath": "$.data.token",
            "auth_header_name": "Authorization",
            "auth_header_value_template": "${token}",
        }
        out = mask_environment_config("login_config", cfg)
        assert out["login_body"]["password"] == MASK
        assert out["login_body"]["profile"]["accessToken"] == MASK
        assert out["login_body"]["username"] == "tester"
        assert out["login_body"]["profile"]["nick"] == "昵称"
        assert out["token_jsonpath"] == "$.data.token"
        assert out["auth_header_name"] == "Authorization"
        assert out["auth_header_value_template"] == "${token}"

    def test_login_top_level_credential_key_masked(self):
        out = mask_environment_config("login_config", {"client_secret": "s3", "login_path": "/x"})
        assert out["client_secret"] == MASK
        assert out["login_path"] == "/x"

    def test_notify_wecom_webhook_and_mail_auth_code_masked(self):
        cfg = {
            "wecom_webhook": "https://qyapi.example.com/send?key=abc",
            "enable_on_failure": True,
            "email": {"smtp_host": "smtp.example.com", "from_addr": "a@b.c", "auth_code": "code-1"},
        }
        out = mask_environment_config("notify_config", cfg)
        assert out["wecom_webhook"] == MASK
        assert out["email"]["auth_code"] == MASK
        assert out["email"]["smtp_host"] == "smtp.example.com"
        assert out["email"]["from_addr"] == "a@b.c"
        assert out["enable_on_failure"] is True

    def test_cipher_private_key_masked_public_key_kept(self):
        cfg = {"key_pairs": [
            {"name": "customs", "public_key": "PUB1", "private_key": "PRI1"},
            {"name": "empty", "public_key": "PUB2", "private_key": ""},
        ]}
        out = mask_environment_config("cipher_config", cfg)
        assert out["key_pairs"][0]["private_key"] == MASK
        assert out["key_pairs"][0]["public_key"] == "PUB1"
        assert out["key_pairs"][0]["name"] == "customs"
        assert out["key_pairs"][1]["private_key"] == ""

    def test_common_headers_by_header_name(self):
        cfg = {"Content-Type": "application/json", "Authorization": "Bearer t", "X-API-Key": "k", "token": "x", "Accept": "*/*"}
        out = mask_environment_config("common_headers", cfg)
        assert out["Authorization"] == MASK
        assert out["X-API-Key"] == MASK
        assert out["token"] == MASK
        assert out["Content-Type"] == "application/json"
        assert out["Accept"] == "*/*"

    def test_mask_never_mutates_input(self):
        cfg = {"login_body": {"password": "p"}, "key_pairs": [{"name": "a", "private_key": "k"}]}
        db_cfg = {"password": "p"}
        mask_environment_config("login_config", cfg)
        mask_environment_config("cipher_config", cfg)
        mask_environment_config("db_config", db_cfg)
        assert cfg == {"login_body": {"password": "p"}, "key_pairs": [{"name": "a", "private_key": "k"}]}
        assert db_cfg == {"password": "p"}

    def test_none_and_empty_passthrough(self):
        assert mask_environment_config("cipher_config", None) is None
        assert mask_environment_config("db_config", {}) == {}
        assert mask_environment_config("db_config", {"password": None}) == {"password": None}


# ==================== 纯函数：占位符还原 ====================
class TestRestoreMasked:
    def test_mask_restored_from_same_path(self):
        cur = {"login_body": {"username": "u", "password": "real"}}
        inc = {"login_body": {"username": "u2", "password": MASK}}
        assert restore_masked(cur, inc) == {"login_body": {"username": "u2", "password": "real"}}

    def test_key_pairs_matched_by_name_after_reorder_and_append(self):
        cur = {"key_pairs": [
            {"name": "a", "public_key": "PA", "private_key": "ka"},
            {"name": "b", "public_key": "PB", "private_key": "kb"},
        ]}
        inc = {"key_pairs": [
            {"name": "b", "public_key": "PB", "private_key": MASK},
            {"name": "a", "public_key": "PA-new", "private_key": MASK},
            {"name": "c", "public_key": "PC", "private_key": "kc"},
        ]}
        out = restore_masked(cur, inc)
        assert [p["private_key"] for p in out["key_pairs"]] == ["kb", "ka", "kc"]
        assert out["key_pairs"][1]["public_key"] == "PA-new"

    def test_plain_list_aligned_by_position(self):
        assert restore_masked(["x", "y"], [MASK, "z"]) == ["x", "z"]

    def test_new_value_replaces_and_empty_clears(self):
        assert restore_masked({"password": "old"}, {"password": "new"}) == {"password": "new"}
        assert restore_masked({"password": "old"}, {"password": ""}) == {"password": ""}

    def test_literal_mask_kept_when_nothing_stored(self):
        assert restore_masked({"password": ""}, {"password": MASK}) == {"password": MASK}
        assert restore_masked(None, {"password": MASK}) == {"password": MASK}

    def test_restore_environment_update_only_touched_columns(self):
        env = SimpleNamespace(
            db_config={"password": "db-pw"},
            login_config={"login_body": {"password": "lg-pw"}},
            notify_config={}, common_headers={}, cipher_config=None,
        )
        out = restore_environment_update(env, {"name": "新名字", "db_config": {"host": "h", "password": MASK}})
        assert out == {"name": "新名字", "db_config": {"host": "h", "password": "db-pw"}}


# ==================== 路由层：真实 SQLite ====================
@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    models.Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


@pytest.fixture()
def user(db):
    u = models.User(username="alice", password_hash="x", name="Alice", role="member")
    db.add(u)
    db.commit()
    return u


@pytest.fixture()
def project(db):
    p = models.Project(name="订单系统")
    db.add(p)
    db.commit()
    return p


def _seed_env(db, project, name="test") -> models.Environment:
    env = models.Environment(
        project_id=project.id, name=name, base_url="http://sut",
        db_config={"host": "db", "port": 3306, "user": "ro", "password": "db-secret", "database": "biz"},
        login_config={"enabled": True, "login_path": "/login", "login_body": {"username": "u", "password": "login-secret"}},
        notify_config={"wecom_webhook": "http://wecom?key=abc", "email": {"auth_code": "mail-secret"}},
        common_headers={"Content-Type": "application/json", "Authorization": "Bearer static-token"},
        cipher_config={"key_pairs": [{"name": "k1", "public_key": "PUB", "private_key": "PRI-SECRET"}]},
    )
    db.add(env)
    db.commit()
    return env


def _all_secrets() -> tuple:
    return ("db-secret", "login-secret", "http://wecom?key=abc", "mail-secret", "Bearer static-token", "PRI-SECRET")


class TestEnvironmentRouter:
    def test_get_one_masks_every_secret(self, db, user, project):
        env = _seed_env(db, project)
        out = env_router.get_one(env.id, db, user)
        dumped = out.model_dump()
        assert dumped["db_config"]["password"] == MASK
        assert dumped["login_config"]["login_body"]["password"] == MASK
        assert dumped["notify_config"]["wecom_webhook"] == MASK
        assert dumped["notify_config"]["email"]["auth_code"] == MASK
        assert dumped["common_headers"]["Authorization"] == MASK
        assert dumped["cipher_config"]["key_pairs"][0]["private_key"] == MASK
        assert dumped["cipher_config"]["key_pairs"][0]["public_key"] == "PUB"
        for secret in _all_secrets():
            assert secret not in out.model_dump_json()

    def test_list_and_copy_are_masked(self, db, user, project):
        _seed_env(db, project)
        for out in env_router.list_all(project.id, None, None, db, user):
            for secret in _all_secrets():
                assert secret not in out.model_dump_json()
        first = db.query(models.Environment).first()
        copied = env_router.copy(first.id, db, user)
        assert copied.cipher_config["key_pairs"][0]["private_key"] == MASK
        for secret in _all_secrets():
            assert secret not in copied.model_dump_json()

    @pytest.mark.parametrize("field", ["db_config", "login_config", "notify_config", "common_headers", "cipher_config"])
    def test_echoing_masked_config_back_keeps_stored_secret(self, db, user, project, field):
        """前端编辑页的保存就是「把下发的配置原样回传」：占位符必须被还原，
        库里的原值不能被占位符覆盖。"""
        env = _seed_env(db, project)
        before = getattr(env, field)
        masked_out = env_router.get_one(env.id, db, user).model_dump()
        env_router.update(env.id, schemas.EnvironmentUpdate(**{field: masked_out[field]}), db, user)
        stored = db.query(models.Environment).filter(models.Environment.id == env.id).first()
        assert getattr(stored, field) == before

    def test_update_with_new_value_replaces_secret(self, db, user, project):
        env = _seed_env(db, project)
        out = env_router.update(
            env.id,
            schemas.EnvironmentUpdate(db_config={"host": "db2", "port": 3306, "user": "ro", "password": "new-pw", "database": "biz"}),
            db, user,
        )
        stored = db.query(models.Environment).filter(models.Environment.id == env.id).first()
        assert stored.db_config["password"] == "new-pw"
        assert out.db_config["password"] == MASK

    def test_update_other_field_leaves_config_untouched(self, db, user, project):
        env = _seed_env(db, project)
        env_router.update(env.id, schemas.EnvironmentUpdate(name="renamed"), db, user)
        stored = db.query(models.Environment).filter(models.Environment.id == env.id).first()
        assert stored.name == "renamed"
        assert stored.db_config["password"] == "db-secret"

    def test_masked_response_does_not_write_back_via_orm(self, db, user, project):
        """脱敏结果只能是副本：随后会话再 commit（log_operation 就会）也不能把占位符落库。"""
        env = _seed_env(db, project)
        masked_environment(env)
        db.commit()
        db.expire_all()
        stored = db.query(models.Environment).filter(models.Environment.id == env.id).first()
        assert stored.login_config["login_body"]["password"] == "login-secret"
        assert stored.cipher_config["key_pairs"][0]["private_key"] == "PRI-SECRET"

    def test_create_response_is_masked(self, db, user, project):
        out = env_router.create(
            schemas.EnvironmentCreate(
                project_id=project.id, name="new", base_url="http://sut",
                db_config={"host": "h", "password": "created-secret"},
            ),
            db, user,
        )
        assert out.db_config["password"] == MASK
        stored = db.query(models.Environment).filter(models.Environment.name == "new").first()
        assert stored.db_config["password"] == "created-secret"
