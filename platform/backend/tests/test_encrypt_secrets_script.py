"""scripts/encrypt_secrets.py：把库里存量的明文密钥转成密文。

新写的密钥会自动加密，存量行要等谁下次保存才轮得到——这个脚本一次性全转掉。默认只试运行（数一数
有几处明文），真动库要显式 --apply；动之前可以 --backup 留一份，--decrypt 解回去，--restore 从备份恢复
（回退到读不懂密文的旧代码之前必须先解回明文）。
"""
import importlib.util
import json
import os
import subprocess
import sys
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


def _sealed_total(world, env_id):
    """一条环境的五个配置列里一共有几段密文"""
    with world.engine.connect() as connection:
        row = connection.execute(text(
            "SELECT db_config, login_config, notify_config, common_headers, cipher_config FROM environments "
            f"WHERE id = {env_id}")).one()

    def count(node):
        if secret_box.is_sealed(node):
            return 1
        if isinstance(node, dict):
            return sum(count(item) for item in node.values())
        if isinstance(node, list):
            return sum(count(item) for item in node)
        return 0

    return sum(count(json.loads(raw)) for raw in row if raw)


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
        assert "db-pass-1" not in raw and "PRIVATE-KEY-1" not in raw and _sealed_total(world, world.target) == 6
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


class TestUnopenable:
    def test_nothing_is_unopenable_while_plaintext_or_with_the_right_key(self, tool, world):
        assert tool.unopenable(world.engine) == {}
        tool.apply(world.engine)
        assert tool.unopenable(world.engine) == {}

    def test_with_another_key_every_sealed_place_is_listed_per_environment(self, tool, world):
        """口令换了：应用照常启动、界面上还是 ******，只有这里看得出是哪几条环境、哪几列"""
        tool.apply(world.engine)
        secret_box.configure(OTHER_KEY)

        assert tool.unopenable(world.engine) == {world.target: EXPECTED}

    def test_check_names_the_environments(self, tool, world, capsys):
        tool.apply(world.engine)
        secret_box.configure(OTHER_KEY)

        assert tool.main(["--check"], engine=world.engine) == 1

        assert f"环境 #{world.target}" in capsys.readouterr().out

    def test_the_dry_run_mentions_them_and_fails(self, tool, world, capsys):
        tool.apply(world.engine)
        secret_box.configure(OTHER_KEY)

        assert tool.main([], engine=world.engine) == 1
        assert "解不开的密文" in capsys.readouterr().out

    def test_the_dry_run_is_quiet_when_everything_opens(self, tool, world, capsys):
        assert tool.main([], engine=world.engine) == 0
        assert "密文都能解开" in capsys.readouterr().out


class TestConcurrentSaves:
    def test_a_row_saved_while_the_script_runs_is_left_alone_and_reported(self, tool, world, monkeypatch, capsys):
        """脚本读出快照之后、写回之前，有人在界面上保存了这条环境：不能拿旧值把人家刚填的密码顶掉"""
        real_seal = tool._seal

        def someone_saves_meanwhile(app, column, config):
            with world.engine.begin() as connection:
                connection.execute(app.text("UPDATE environments SET db_config = :config WHERE id = :id"),
                                   {"config": json.dumps({"host": "10.0.0.1", "password": "brand-new-pass"}),
                                    "id": world.target})
            return real_seal(app, column, config)

        monkeypatch.setattr(tool, "_seal", someone_saves_meanwhile)

        assert tool.apply(world.engine) == {}
        assert str(world.target) in capsys.readouterr().err
        assert "brand-new-pass" in _raw(world)        # 用户刚保存的还在；这一行没加密，等没人在用时重跑


class TestBackup:
    def test_an_existing_backup_is_never_overwritten(self, tool, world, tmp_path):
        """明文备份被一份密文快照悄悄盖掉的话，口令丢了就什么都找不回来"""
        snapshot = tmp_path / "b.json"
        tool.backup(world.engine, snapshot)
        original = snapshot.read_text(encoding="utf-8")
        tool.apply(world.engine)

        with pytest.raises(RuntimeError, match="已经存在"):
            tool.backup(world.engine, snapshot)

        assert snapshot.read_text(encoding="utf-8") == original

    @pytest.mark.skipif(os.name == "nt", reason="Windows 上权限位由系统另管")
    def test_the_backup_is_readable_by_its_owner_only(self, tool, world, tmp_path):
        snapshot = tmp_path / "b.json"
        tool.backup(world.engine, snapshot)

        assert (snapshot.stat().st_mode & 0o777) == 0o600


def _run_in_a_fresh_process(code: str, backend_dir, env_without=()):
    """在另一个进程里按文档的方式加载脚本：没有本进程已经导入过的模块，也没有测试预置的变量"""
    env = {key: value for key, value in os.environ.items() if key not in env_without}
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    return subprocess.run([sys.executable, "-c", code, str(SCRIPT), str(backend_dir)], env=env,
                          capture_output=True, text=True, timeout=180)


LOAD_AND_REPORT = (
    "import importlib.util, pathlib, sys\n"
    "spec = importlib.util.spec_from_file_location('encrypt_secrets', sys.argv[1])\n"
    "module = importlib.util.module_from_spec(spec)\n"
    "spec.loader.exec_module(module)\n"
    "module.BACKEND_DIR = pathlib.Path(sys.argv[2])\n"
    "try:\n"
    "    app = module._load()\n"
    "except RuntimeError as e:\n"
    "    print('REFUSED', e)\n"
    "    sys.exit(3)\n"
    "print(app.app_engine.url.password, app.secret_box.box.enabled)\n")


class TestLoadsTheRealConfiguration:
    def test_it_reads_the_database_password_from_the_env_file(self, tmp_path):
        """口令必须来自仓库里的 platform/backend/.env。此前为了「导入不报错」先把一个占位值塞进了环境变量，
        而 load_dotenv 不覆盖已有的变量——脚本拿着占位值去连库，每一条命令都跑不通"""
        (tmp_path / ".env").write_text(
            f"JWT_SECRET_KEY={'j' * 32}\nDB_PASSWORD=from-dot-env\nSECRETS_KEY={KEY}\n", encoding="utf-8")

        done = _run_in_a_fresh_process(LOAD_AND_REPORT, tmp_path,
                                       env_without=("JWT_SECRET_KEY", "DB_PASSWORD", "SECRETS_KEY",
                                                    "PYTHON_DOTENV_DISABLED"))

        assert done.returncode == 0, done.stderr[-800:]
        assert done.stdout.split() == ["from-dot-env", "True"]

    def test_without_a_config_it_says_what_is_wrong(self, tmp_path):
        done = _run_in_a_fresh_process(LOAD_AND_REPORT, tmp_path,
                                       env_without=("JWT_SECRET_KEY", "DB_PASSWORD", "SECRETS_KEY",
                                                    "PYTHON_DOTENV_DISABLED"))

        assert done.returncode == 3
        assert "读不到运行配置" in done.stdout
