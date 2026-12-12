"""scripts/encrypt_secrets.py：把库里存量的明文密钥转成密文。

新写的密钥会自动加密，存量行要等谁下次保存才轮得到——这个脚本一次性全转掉。默认只试运行（数一数
有几处明文），真动库要显式 --apply；动之前可以 --backup 留一份，--decrypt 解回去，--restore 从备份恢复
（回退到读不懂密文的旧代码之前必须先解回明文）。
"""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app import models
from app.core import secret_box

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "encrypt_secrets.py"
KEY = "k" * 43
OTHER_KEY = "o" * 43
EXPECTED = {"db_config": 1, "login_config": 1, "notify_config": 2, "common_headers": 1, "cipher_config": 1}


@pytest.fixture(scope="module")
def tool():
    spec = importlib.util.spec_from_file_location("encrypt_secrets", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def _key():
    secret_box.configure(KEY)
    yield
    secret_box.configure("")


@pytest.fixture()
def world(make_sqlite_engine):
    """两条存量行，都是加密上线之前写进去的明文：一条五个列里都有密钥，一条没有"""
    engine = make_sqlite_engine()
    models.Base.metadata.create_all(engine)
    secret_box.configure("")
    with sessionmaker(bind=engine)() as db:
        db.add_all([
            models.Environment(
                name="有密钥", base_url="http://sut",
                db_config={"host": "10.0.0.1", "password": "db-pass-1"},
                login_config={"login_body": {"password": "login-pass-1"}},
                notify_config={"wecom_webhook": "https://qyapi.weixin.qq.com/hook?key=z",
                               "email": {"auth_code": "smtp-code-1"}},
                common_headers={"X-Api-Key": "header-secret-1"},
                cipher_config={"key_pairs": [{"private_key": "PRIVATE-KEY-1"}]}),
            models.Environment(name="没有密钥", base_url="http://sut2", db_config={"host": "10.0.0.2"}),
        ])
        db.commit()
        names = {env.id: env.name for env in db.query(models.Environment).all()}
    secret_box.configure(KEY)
    return SimpleNamespace(engine=engine, names=names, target=_with_secrets(names))


def _with_secrets(names):
    return next(env_id for env_id, name in names.items() if name == "有密钥")


def _raw(world, env_id=None):
    """库里实际存着的文本（没经过模型这一层）"""
    with world.engine.connect() as connection:
        row = connection.execute(text(
            "SELECT db_config, login_config, notify_config, common_headers, cipher_config FROM environments "
            f"WHERE id = {env_id or world.target}")).one()
    return "".join(row)


class TestScan:
    def test_it_counts_plaintext_secrets_per_environment_and_changes_nothing(self, tool, world):
        before = _raw(world)

        found = tool.scan(world.engine)

        assert found == {world.target: EXPECTED}
        assert _raw(world) == before                                        # 试运行不动库


class TestApply:
    def test_every_plaintext_secret_becomes_ciphertext(self, tool, world):
        changed = tool.apply(world.engine)

        assert changed == {world.target: EXPECTED}
        assert tool.scan(world.engine) == {}
        raw = _raw(world)
        assert "db-pass-1" not in raw and "PRIVATE-KEY-1" not in raw and raw.count("enc:v1:") == 6
        with sessionmaker(bind=world.engine)() as db:                       # 应用读出来还是原来的值
            loaded = db.get(models.Environment, world.target)
            assert loaded.db_config["password"] == "db-pass-1"
            assert loaded.cipher_config["key_pairs"][0]["private_key"] == "PRIVATE-KEY-1"

    def test_it_is_idempotent(self, tool, world):
        tool.apply(world.engine)
        first = _raw(world)

        assert tool.apply(world.engine) == {}
        assert _raw(world) == first


class TestDecryptAndRestore:
    def test_decrypt_puts_the_plaintext_back(self, tool, world):
        tool.apply(world.engine)

        tool.decrypt(world.engine)

        assert "db-pass-1" in _raw(world)
        assert tool.scan(world.engine) == {world.target: EXPECTED}

    def test_backup_then_restore(self, tool, world, tmp_path):
        snapshot = tmp_path / "environments-secrets.json"
        before = _raw(world)

        saved = tool.backup(world.engine, snapshot)
        tool.apply(world.engine)
        tool.restore(world.engine, snapshot)

        assert saved == 2
        assert _raw(world) == before


class TestTheKeyMustBeRight:
    def test_apply_and_decrypt_refuse_when_it_is_missing_or_wrong_and_change_nothing(self, tool, world):
        """库里已经有密文时用了别的口令继续加密，两套密文会混在一起：先对一对已有密文再动手"""
        tool.apply(world.engine)
        before = _raw(world)

        for wrong in ("", OTHER_KEY):
            secret_box.configure(wrong)
            with pytest.raises(RuntimeError, match="SECRETS_KEY"):
                tool.apply(world.engine)
            with pytest.raises(RuntimeError, match="SECRETS_KEY"):
                tool.decrypt(world.engine)
            assert _raw(world) == before

    def test_scan_and_backup_work_without_the_key(self, tool, world, tmp_path):
        """数一数、留备份都不需要口令：先看清楚、留好退路，再去配口令"""
        secret_box.configure("")

        assert tool.scan(world.engine) == {world.target: EXPECTED}
        assert tool.backup(world.engine, tmp_path / "b.json") == 2


class TestCommandLine:
    def test_the_default_is_a_dry_run(self, tool, world, capsys):
        before = _raw(world)

        code = tool.main([], engine=world.engine)                # 不带参数就是试运行

        assert code == 0
        assert _raw(world) == before
        assert str(world.target) in capsys.readouterr().out

    def test_backup_is_json_with_every_column(self, tool, world, tmp_path):
        tool.backup(world.engine, tmp_path / "b.json")

        saved = json.loads((tmp_path / "b.json").read_text(encoding="utf-8"))["environments"]

        assert set(saved[str(world.target)]) == set(EXPECTED)
        assert saved[str(world.target)]["db_config"]["password"] == "db-pass-1"
