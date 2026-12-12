"""密钥落库加密（审计 SEC-03）：数据库密码、登录口令、SMTP 授权码、企微 webhook、RSA 私钥此前以明文
JSON 落在 environments 表里——拿到库（或一份备份）就拿到了所有被测系统的凭证。步骤记录里的请求头
（登录后的 Authorization、X-Api-Key、Cookie）也一样。

做法：密钥值在写进库时用 AES-GCM 加密，读出来时解开。哪些值算密钥，和下发脱敏用同一份规则；
存量明文照样能读，下一次保存时自动变成密文。挂在模型的列类型上，所有读写这些列的代码都不用改。

口令 SECRETS_KEY 没配时加密是关着的：新写的还是明文（不会因为换版本把服务卡死）；
库里已经有密文而口令不对时，读出来原样是密文、记错误日志——不能让一条环境读不出来拖垮整个服务，
受影响的环境由启动自查按环境报出来。
"""
import json
import logging

import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app import models
from app.core import secret_box  # noqa: F401  夹具和被测代码共用这一份口令状态
from app.services.environment_secrets import environments_with_unopenable_secrets, masked_environment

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


def _raw_column(engine, table, row_id, column):
    with engine.connect() as connection:
        return connection.execute(text(f"SELECT {column} FROM {table} WHERE id = {row_id}")).scalar_one()


def _sealed_count(node) -> int:
    """一份（已解析的）配置里有几段密文"""
    if secret_box.is_sealed(node):
        return 1
    if isinstance(node, dict):
        return sum(_sealed_count(item) for item in node.values())
    if isinstance(node, list):
        return sum(_sealed_count(item) for item in node)
    return 0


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
            stored = json.loads(raw[column])
            assert secret not in raw[column], column                       # 明文不在库里
            assert secret_box.is_sealed(_at(stored, path)), column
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

        assert _sealed_count(json.loads(raw["db_config"])) == 1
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
            assert _sealed_count(json.loads(raw[column])) == masked_count, column

    @pytest.mark.parametrize("secret", [123456, True])
    def test_a_numeric_or_boolean_secret_is_masked_and_encrypted_too(self, engine, secret):
        """登录体里数字写法的口令很常见：此前脱敏只认字符串，数字口令原样下发、也不加密"""
        project_id = _project(engine)
        with sessionmaker(bind=engine)() as db:
            env = _environment(project_id, name="数字口令",
                               login_config={"login_body": {"username": "u", "password": secret}})
            db.add(env)
            db.commit()
            env_id = env.id
            assert masked_environment(env).login_config["login_body"]["password"] == "******"

        stored = json.loads(_raw(engine, env_id)["login_config"])
        assert secret_box.is_sealed(stored["login_body"]["password"])
        with sessionmaker(bind=engine)() as db:
            opened = db.get(models.Environment, env_id).login_config["login_body"]["password"]
            # 解出来还是原来的类型：发给被测系统的登录体不能因为加密变了样
            assert opened == secret and type(opened) is type(secret)

    def test_a_real_secret_that_happens_to_look_like_a_marker(self, engine, caplog):
        """密文是一个对象而不是带前缀的字符串：真实口令长得像什么都照样加密；
        不带任何标记的普通值也不会被误当成解不开的密文"""
        project_id = _project(engine)
        with sessionmaker(bind=engine)() as db:
            env = _environment(project_id, db_config={"password": "enc:v1:this-is-really-my-password"},
                               login_config={"token_jsonpath": "$.data.token"})
            db.add(env)
            db.commit()
            env_id = env.id

        assert secret_box.is_sealed(json.loads(_raw(engine, env_id)["db_config"])["password"])
        secret_box.box._reported.clear()
        with caplog.at_level(logging.ERROR, logger="app.core.secret_box"), sessionmaker(bind=engine)() as db:
            loaded = db.get(models.Environment, env_id)
            assert loaded.db_config["password"] == "enc:v1:this-is-really-my-password"
            assert loaded.login_config["token_jsonpath"] == "$.data.token"
        assert "解不开" not in caplog.text

    def test_request_headers_of_a_step_are_encrypted_too(self, engine):
        """每执行一步都会把完整的请求头写进步骤记录：登录后的令牌、X-Api-Key 都在里面"""
        with sessionmaker(bind=engine)() as db:
            db.add(models.ExecutionRecord(status="success", summary={}))
            db.commit()
            db.add(models.StepRecord(execution=db.query(models.ExecutionRecord).one(), request_body={}, response_body={},
                                     post_extract=[], extracted_vars={},
                                     request_headers={"X-Api-Key": "header-secret-1", "Accept": "application/json"}))
            db.commit()
            db.expire_all()
            step = db.query(models.StepRecord).one()
            step_id = step.id
            assert step.request_headers == {"X-Api-Key": "header-secret-1", "Accept": "application/json"}

        stored = json.loads(_raw_column(engine, "step_records", step_id, "request_headers"))
        assert secret_box.is_sealed(stored["X-Api-Key"]) and stored["Accept"] == "application/json"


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
            assert secret_box.is_sealed(json.loads(_raw(engine, loaded.id)["db_config"])["password"])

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
                assert secret_box.is_sealed(loaded.db_config["password"])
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

    def test_the_affected_environments_can_be_listed_by_name(self, engine):
        """每个位置只记一条日志，看不出是哪几条环境——所以另有一份按环境的清单（启动自查、脚本 --check 用）"""
        project_id = _project(engine)
        with sessionmaker(bind=engine)() as db:
            for name in ("甲", "乙", "丙"):
                db.add(_environment(project_id, name=name))
            db.commit()
            secret_box.configure(OTHER_KEY)
            broken = environments_with_unopenable_secrets(db)

            assert sorted(name for _env_id, name, _columns in broken) == sorted(["甲", "乙", "丙"])
            assert all(tuple(columns) == tuple(COLUMNS) for _env_id, _name, columns in broken)

            secret_box.configure(KEY)
            assert environments_with_unopenable_secrets(db) == []

    def test_startup_reports_them_by_name(self, app_client):
        from app import main

        with app_client.factory() as db:
            project = models.Project(name="项目")
            db.add(project)
            db.commit()
            db.add(_environment(project.id, name="解不开的"))
            db.commit()
            assert main._unopenable_secrets_report(db) is None          # 口令对：没有解不开的

            secret_box.configure(OTHER_KEY)
            report = main._unopenable_secrets_report(db)

        assert "解不开的" in report and "db_config" in report

    def test_startup_survives_a_database_error(self, app_client, monkeypatch, caplog):
        """自查出错只记一条警告，不能把启动带倒"""
        from app import main

        monkeypatch.setattr(main, "SessionLocal", app_client.factory)

        def boom(_db):
            raise RuntimeError("库连不上")

        monkeypatch.setattr(main, "environments_with_unopenable_secrets", boom)
        with caplog.at_level(logging.WARNING, logger="app.main"):
            main._report_unopenable_secrets()

        assert "库连不上" in caplog.text


class TestProtectItself:
    def test_a_value_that_is_already_sealed_is_not_sealed_again(self):
        """写库时遇到已经是密文的值原样放过：套两层就解不开了"""
        from app.core.encrypted_json import protect

        sealed = secret_box.seal("db-pass-1")

        protected = protect("db_config", {"host": "10.0.0.1", "password": sealed})

        assert protected == {"host": "10.0.0.1", "password": sealed}


class TestTheBoxItself:
    def test_the_same_plaintext_seals_differently_every_time(self):
        first, second = secret_box.seal("same"), secret_box.seal("same")

        assert first != second and secret_box.is_sealed(first)
        assert (secret_box.unseal(first), secret_box.unseal(second)) == ("same", "same")

    @pytest.mark.parametrize("plain", ["", "a", "口令" * 500, "line\\nbreak\\ttab", "emoji 🔑", 0, 3.5])
    def test_round_trips_awkward_values(self, plain):
        opened = secret_box.unseal(secret_box.seal(plain))

        assert opened == plain and type(opened) is type(plain)

    def test_a_tampered_ciphertext_does_not_open(self):
        sealed = secret_box.seal("secret")
        sealed["c"] = sealed["c"][:-2] + ("aa" if sealed["c"][-2:] != "aa" else "bb")

        with pytest.raises(ValueError):
            secret_box.unseal(sealed)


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
        assert "api-pass-1" not in stored and _sealed_count(json.loads(stored)) == 1

        renamed = client.put(f"/api/environments/{env_id}", json={
            "name": "联调（改名）", "db_config": {"host": "10.0.0.1", "password": "******"}})

        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["db_config"]["password"] == "******"
        with app_client.engine.connect() as connection:
            assert connection.execute(text(query)).scalar_one() == stored      # 值没变：没有重写，也没有二次加密
        with app_client.factory() as db:
            assert db.get(models.Environment, env_id).db_config["password"] == "api-pass-1"
