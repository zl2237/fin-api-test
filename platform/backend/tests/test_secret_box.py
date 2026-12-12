"""环境密钥落库加密（审计 SEC-03）：数据库密码、登录口令、SMTP 授权码、企微 webhook、RSA 私钥
此前以明文 JSON 落在 environments 表里——拿到库（或一份备份）就拿到了所有被测系统的凭证。

做法：密钥值在写进库时用 AES-GCM 加密（密文形如 enc:v1:<nonce>:<密文>），读出来时解开。
哪些字段算密钥，和下发脱敏用同一份规则；存量明文照样能读，下一次保存时自动变成密文。
挂在模型的列类型上，所有读写这些列的代码都不用改。

口令 SECRETS_KEY 没配时加密是关着的：新写的还是明文（不会因为换版本把服务卡死）；
库里已经有密文而口令不对时，读出来原样是密文、记错误日志——不能让一条环境读不出来拖垮整个服务。
"""
import logging

import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app import models
from app.core import secret_box
from app.services.environment_secrets import masked_environment

KEY = "k" * 43
OTHER_KEY = "o" * 43
COLUMNS = ("db_config", "login_config", "notify_config", "common_headers", "cipher_config")
SECRETS = {
    "db_config": (["password"], "db-pass-1"),
    "login_config": (["login_body", "password"], "login-pass-1"),
    "notify_config": (["email", "auth_code"], "smtp-code-1"),
    "common_headers": (["X-Api-Key"], "header-secret-1"),
    "cipher_config": (["key_pairs", 0, "private_key"], "PRIVATE-KEY-1"),
}


@pytest.fixture(autouse=True)
def _key():
    secret_box.configure(KEY)
    yield
    secret_box.configure("")


@pytest.fixture()
def engine(make_sqlite_engine):
    engine = make_sqlite_engine()
    models.Base.metadata.create_all(engine)
    return engine


def _project(engine) -> int:
    """下发用的 EnvironmentOut 要求环境归属一个项目"""
    with sessionmaker(bind=engine)() as db:
        project = models.Project(name="项目")
        db.add(project)
        db.commit()
        project_id = project.id
    return project_id


def _environment(project_id=None, **overrides):
    config = dict(
        name="测试环境", base_url="http://sut", project_id=project_id,
        db_config={"host": "10.0.0.1", "user": "u", "password": "db-pass-1"},
        login_config={"login_path": "/login", "token_jsonpath": "$.token",
                      "login_body": {"username": "u", "password": "login-pass-1"}},
        notify_config={"wecom_webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc",
                       "email": {"smtp_host": "smtp.example.com", "auth_code": "smtp-code-1"}},
        common_headers={"X-Api-Key": "header-secret-1", "Accept": "application/json"},
        cipher_config={"key_pairs": [{"name": "k1", "public_key": "PUBLIC-KEY", "private_key": "PRIVATE-KEY-1"}]},
    )
    config.update(overrides)
    return models.Environment(**config)


def _raw(engine, env_id):
    """库里实际存着的文本（没经过模型这一层）"""
    columns = ", ".join(COLUMNS)
    with engine.connect() as connection:
        row = connection.execute(text(f"SELECT {columns} FROM environments WHERE id = {env_id}")).one()
    return dict(zip(COLUMNS, row))


def _at(value, path):
    for step in path:
        value = value[step]
    return value


class TestRoundTrip:
    def test_secrets_are_ciphertext_in_the_database(self, engine):
        with sessionmaker(bind=engine)() as db:
            env = _environment()
            db.add(env)
            db.commit()
            env_id = env.id

        raw = _raw(engine, env_id)

        for column, (path, secret) in SECRETS.items():
            assert secret not in raw[column], column                       # 明文不在库里
            assert "enc:v1:" in raw[column], column
        # 不是密钥的部分照旧明文：排错、按它们查询都不受影响
        for needle in ("10.0.0.1", "/login", "$.token", "smtp.example.com", "application/json", "PUBLIC-KEY"):
            assert any(needle in raw[column] for column in COLUMNS), needle

    def test_loading_gives_the_original_values_back(self, engine):
        with sessionmaker(bind=engine)() as db:
            env = _environment()
            db.add(env)
            db.commit()
            db.expire_all()
            loaded = db.get(models.Environment, env.id)

            for column, (path, secret) in SECRETS.items():
                assert _at(getattr(loaded, column), path) == secret, column
            assert loaded.db_config["host"] == "10.0.0.1"
            assert loaded.login_config["login_body"]["username"] == "u"

    def test_saving_twice_does_not_wrap_the_ciphertext_twice(self, engine):
        with sessionmaker(bind=engine)() as db:
            env = _environment()
            db.add(env)
            db.commit()
            db.expire_all()
            loaded = db.get(models.Environment, env.id)
            loaded.db_config = {**loaded.db_config, "port": 3306}      # 读出来的是明文，改一改再存
            db.commit()
            env_id = env.id

        raw = _raw(engine, env_id)

        assert raw["db_config"].count("enc:v1:") == 1
        with sessionmaker(bind=engine)() as db:
            assert db.get(models.Environment, env_id).db_config["password"] == "db-pass-1"

    def test_masking_on_the_way_out_still_hides_every_secret(self, engine):
        """下发脱敏读的是解开后的值：解开了也只下发 ******"""
        project_id = _project(engine)
        with sessionmaker(bind=engine)() as db:
            env = _environment(project_id)
            db.add(env)
            db.commit()

            out = masked_environment(env).model_dump()

        for secret in ("db-pass-1", "login-pass-1", "smtp-code-1", "header-secret-1", "PRIVATE-KEY-1"):
            assert secret not in str(out), secret
        assert out["db_config"]["password"] == "******"

    def test_an_empty_config_and_a_null_column_are_fine(self, engine):
        with sessionmaker(bind=engine)() as db:
            env = _environment(name="空", cipher_config=None, common_headers={})
            db.add(env)
            db.commit()
            db.expire_all()
            loaded = db.get(models.Environment, env.id)

            assert loaded.cipher_config is None and loaded.common_headers == {}

    def test_what_counts_as_a_secret_is_what_masking_hides(self, engine):
        """两份规则必须一致：被遮的都加密、加密的都被遮。拿脱敏结果对着库里的密文逐个路径比"""
        project_id = _project(engine)
        with sessionmaker(bind=engine)() as db:
            env = _environment(project_id)
            db.add(env)
            db.commit()
            env_id = env.id
            masked = masked_environment(env).model_dump()

        raw = _raw(engine, env_id)

        def masked_paths(node, path=()):
            if isinstance(node, dict):
                return [p for key, value in node.items() for p in masked_paths(value, (*path, key))]
            if isinstance(node, list):
                return [p for index, value in enumerate(node) for p in masked_paths(value, (*path, index))]
            return [path] if node == "******" else []

        for column in COLUMNS:
            masked_count = len(masked_paths(masked[column]))
            assert masked_count >= 1, column
            assert raw[column].count("enc:v1:") == masked_count, column


class TestExistingPlaintext:
    def test_plaintext_rows_read_as_before_and_are_encrypted_on_the_next_save(self, engine):
        """存量的明文行：照常读得出来；谁下次保存这条环境，密钥就顺手变成密文"""
        with engine.connect() as connection:
            connection.execute(text(
                "INSERT INTO environments (name, base_url, db_config, login_config, notify_config, common_headers, "
                "variables, timeout, node_retry_interval, success_codes, is_default, sort_order) VALUES "
                "('存量', 'http://old', :db, :login, :notify, :headers, '{}', 15, 1, '200', 0, 0)"), {
                "db": '{"host": "10.0.0.9", "password": "old-pass-1"}',
                "login": '{"login_body": {"password": "old-login-1"}}',
                "notify": '{"wecom_webhook": "https://qyapi.weixin.qq.com/hook?key=z"}',
                "headers": '{"Accept": "application/json"}',
            })
            connection.commit()
        with sessionmaker(bind=engine)() as db:
            loaded = db.query(models.Environment).filter(models.Environment.name == "存量").one()
            assert loaded.db_config["password"] == "old-pass-1"
            assert loaded.notify_config["wecom_webhook"].endswith("key=z")

            loaded.name = "存量（改了名）"                      # 只改名字：配置列没动，库里还是明文
            db.commit()
            assert "old-pass-1" in _raw(engine, loaded.id)["db_config"]

            loaded.db_config = {**loaded.db_config, "user": "u"}    # 动了配置列：整列重写，密钥加密
            db.commit()
            assert "enc:v1:" in _raw(engine, loaded.id)["db_config"]

    def test_rows_written_by_the_old_code_while_the_key_was_missing_still_read(self, engine):
        """迁移之后、重启之前旧代码写的行是明文"""
        secret_box.configure("")
        with sessionmaker(bind=engine)() as db:
            env = _environment()
            db.add(env)
            db.commit()
            env_id = env.id
        assert "db-pass-1" in _raw(engine, env_id)["db_config"]

        secret_box.configure(KEY)
        with sessionmaker(bind=engine)() as db:
            assert db.get(models.Environment, env_id).db_config["password"] == "db-pass-1"


class TestWithoutAKey:
    def test_nothing_is_encrypted_and_plaintext_reads_normally(self, engine):
        secret_box.configure("")
        with sessionmaker(bind=engine)() as db:
            env = _environment()
            db.add(env)
            db.commit()
            db.expire_all()

            assert db.get(models.Environment, env.id).db_config["password"] == "db-pass-1"

    def test_a_sealed_value_that_cannot_be_opened_is_left_as_is_and_reported(self, engine, caplog):
        """口令换了 / 没配：解不开的值原样交回（下发时照样是 ******），记一条错误——不能让整条环境读不出来"""
        project_id = _project(engine)
        with sessionmaker(bind=engine)() as db:
            env = _environment(project_id)
            db.add(env)
            db.commit()
            env_id = env.id

        for wrong in (OTHER_KEY, ""):
            secret_box.configure(wrong)
            with caplog.at_level(logging.ERROR, logger="app.core.secret_box"), sessionmaker(bind=engine)() as db:
                loaded = db.get(models.Environment, env_id)
                assert loaded.db_config["password"].startswith("enc:v1:")
                assert masked_environment(loaded).db_config["password"] == "******"
        assert "SECRETS_KEY" in caplog.text

    def test_it_is_reported_once_per_place_not_on_every_row(self, engine, caplog):
        with sessionmaker(bind=engine)() as db:
            db.add_all([_environment(name="一"), _environment(name="二")])
            db.commit()
        secret_box.configure(OTHER_KEY)
        with caplog.at_level(logging.ERROR, logger="app.core.secret_box"), sessionmaker(bind=engine)() as db:
            for env in db.query(models.Environment).all():
                env.db_config["password"]

        assert caplog.text.count("db_config.password") == 1


class TestProtectItself:
    def test_a_value_that_is_already_sealed_is_not_sealed_again(self):
        """写库时遇到已经是密文的值原样放过：套两层就解不开了"""
        from app.core import encrypted_json

        sealed = secret_box.seal("db-pass-1")

        protected = encrypted_json.protect("db_config", {"host": "10.0.0.1", "password": sealed})

        assert protected == {"host": "10.0.0.1", "password": sealed}


class TestTheBoxItself:
    def test_the_same_plaintext_seals_differently_every_time(self):
        first, second = secret_box.seal("same"), secret_box.seal("same")

        assert first != second and first.startswith("enc:v1:")
        assert (secret_box.unseal(first), secret_box.unseal(second)) == ("same", "same")

    @pytest.mark.parametrize("text", ["", "a", "口令" * 500, "line\nbreak\ttab", "emoji 🔑"])
    def test_round_trips_awkward_values(self, text):
        assert secret_box.unseal(secret_box.seal(text)) == text

    def test_a_tampered_ciphertext_does_not_open(self):
        sealed = secret_box.seal("secret")

        with pytest.raises(Exception):
            secret_box.unseal(sealed[:-2] + ("aa" if sealed[-2:] != "aa" else "bb"))


class TestThroughTheApi:
    def test_saving_an_environment_stores_ciphertext_and_the_screen_stays_masked(self, app_client):
        """走一遍真实的接口：建环境、带着占位符改环境。界面上自始至终只看到 ******，库里只有密文"""
        with app_client.factory() as db:
            project = models.Project(name="项目")
            db.add(project)
            db.commit()
            project_id = project.id
        client = app_client.client

        created = client.post("/api/environments", json={
            "project_id": project_id, "name": "联调", "base_url": "http://sut",
            "db_config": {"host": "10.0.0.1", "password": "api-pass-1"}})

        assert created.status_code == 200, created.text
        assert created.json()["db_config"] == {"host": "10.0.0.1", "password": "******"}
        env_id = created.json()["id"]
        query = f"SELECT db_config FROM environments WHERE id = {env_id}"
        with app_client.engine.connect() as connection:
            stored = connection.execute(text(query)).scalar_one()
        assert "api-pass-1" not in stored and "enc:v1:" in stored

        renamed = client.put(f"/api/environments/{env_id}", json={
            "name": "联调（改名）", "db_config": {"host": "10.0.0.1", "password": "******"}})

        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["db_config"]["password"] == "******"
        with app_client.engine.connect() as connection:
            assert connection.execute(text(query)).scalar_one() == stored      # 值没变：没有重写，也没有二次加密
        with app_client.factory() as db:
            assert db.get(models.Environment, env_id).db_config["password"] == "api-pass-1"
