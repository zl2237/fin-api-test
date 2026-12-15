"""运行配置（core/settings.py）：解析、启动校验、与 .env.example 的一致性。

此前 13 处散在 7 个文件里各自读环境变量：默认值散落、格式错了只在用到时报、
启动校验一次只报一个。这里锁住新的约定。
"""
import os
import re
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from app.core import settings as settings_module
from app.core.settings import ConfigError, Settings

MINIMAL = {"JWT_SECRET_KEY": "k" * 32, "DB_PASSWORD": "secret"}


def _complete(**overrides):
    env = dict(MINIMAL, **overrides)
    return env


class TestDefaults:
    def test_every_field_has_a_default_except_the_two_required_secrets(self):
        s = Settings.from_env({})
        assert (s.jwt_secret_key, s.db_password) == ("", "")
        assert (s.db_host, s.db_port, s.db_user, s.db_name, s.db_ssl) == ("127.0.0.1", 3306, "root", "fin_api_test", False)
        assert s.cors_origins == ("http://localhost:5173",)
        assert (s.docs_enabled, s.web_concurrency, s.single_worker) == (False, 1, True)
        assert (s.admin_initial_password, s.register_enabled) == (None, False)
        assert (s.upload_root, s.max_upload_size_mb) == ("uploads", 50)
        assert s.token_cache_ttl_seconds == 1800
        assert (s.execution_max_concurrency, s.execution_max_run_count) == (16, 9999)
        assert (s.outbound_allowed_targets, s.outbound_allow_loopback) == ((), False)
        assert (s.log_format, s.log_level, s.log_http_traffic) == ("text", "INFO", False)

    def test_blank_value_means_unset(self):
        s = Settings.from_env(_complete(DB_PORT="   ", ADMIN_INITIAL_PASSWORD="", CORS_ORIGINS=" , "))
        assert s.db_port == 3306
        assert s.admin_initial_password is None
        assert s.cors_origins == ("http://localhost:5173",)

    def test_values_are_trimmed(self):
        s = Settings.from_env(_complete(DB_HOST=" 10.0.0.1 ", DB_PORT=" 3307 "))
        assert (s.db_host, s.db_port) == ("10.0.0.1", 3307)

    def test_settings_are_immutable(self):
        s = Settings.from_env(MINIMAL)
        with pytest.raises(FrozenInstanceError):
            s.db_host = "elsewhere"  # type: ignore[misc]


class TestParsing:
    @pytest.mark.parametrize("raw", ["1", "true", "TRUE", "yes", "on", " On "])
    def test_truthy_values(self, raw):
        assert Settings.from_env(_complete(DB_SSL=raw)).db_ssl is True

    @pytest.mark.parametrize("raw", ["0", "false", "no", "off", "anything-else"])
    def test_falsy_values(self, raw):
        assert Settings.from_env(_complete(DB_SSL=raw)).db_ssl is False

    def test_cors_list_keeps_order_and_drops_blanks(self):
        s = Settings.from_env(_complete(CORS_ORIGINS="http://a, , http://b,"))
        assert s.cors_origins == ("http://a", "http://b")

    @pytest.mark.parametrize("name, raw", [
        ("LOG_FORMAT", "text"), ("LOG_FORMAT", "JSON"), ("LOG_LEVEL", "debug"), ("LOG_LEVEL", "Warning"),
    ])
    def test_log_enums_are_case_insensitive(self, name, raw):
        assert Settings.from_env(_complete(**{name: raw})) == Settings.from_env(
            _complete(**{name: {"text": "text", "JSON": "json", "debug": "DEBUG", "Warning": "WARNING"}[raw]}))

    def test_all_bad_values_are_reported_at_once(self):
        """不是改一个、重启、再报下一个：所有格式不对的项一次列全，并带上实际值"""
        with pytest.raises(ConfigError) as exc:
            Settings.from_env(_complete(DB_PORT="abc", LOG_FORMAT="xml", LOG_LEVEL="loud"))
        message = str(exc.value)
        assert "DB_PORT 应为整数（实际是 'abc'）" in message
        assert "LOG_FORMAT 只支持 text / json（实际是 'xml'）" in message
        assert "LOG_LEVEL 只支持 DEBUG / INFO / WARNING / ERROR（实际是 'loud'）" in message

    @pytest.mark.parametrize("raw, expected", [("900", 900), ("0", 0), (" 7200 ", 7200)])
    def test_token_cache_ttl(self, raw, expected):
        """共享登录态的存活秒数；0 表示不过期"""
        assert Settings.from_env(_complete(TOKEN_CACHE_TTL_SECONDS=raw)).token_cache_ttl_seconds == expected

    def test_a_negative_token_cache_ttl_is_refused(self):
        with pytest.raises(ConfigError) as exc:
            Settings.from_env(_complete(TOKEN_CACHE_TTL_SECONDS="-1"))
        assert "TOKEN_CACHE_TTL_SECONDS" in str(exc.value)

    @pytest.mark.parametrize("name", ["MAX_UPLOAD_SIZE_MB"])
    def test_a_non_positive_upload_limit_is_refused_with_a_message(self, name):
        """配成 0 或负数：启动时用中文提示拦下。此前它能通过配置校验，服务在装配请求体上限时
        才因为上限不大于 0 起不来，日志里只有一句英文异常"""
        for raw in ("0", "-5", "abc"):
            with pytest.raises(ConfigError) as exc:
                Settings.from_env(_complete(**{name: raw}))
            assert name in str(exc.value), raw

    @pytest.mark.parametrize("name", ["EXECUTION_MAX_CONCURRENCY", "EXECUTION_MAX_RUN_COUNT"])
    def test_a_non_positive_execution_limit_is_refused_with_a_message(self, name):
        """并发数 / 执行次数的上限配成 0 或负数：所有批次提交都会 400，启动时就拦下"""
        for raw in ("0", "-5", "abc"):
            with pytest.raises(ConfigError) as exc:
                Settings.from_env(_complete(**{name: raw}))
            assert name in str(exc.value), raw

    def test_outbound_policy_settings(self):
        s = Settings.from_env(_complete(OUTBOUND_ALLOWED_TARGETS=" 10.0.0.0/8 , api.example.com, ",
                                        OUTBOUND_ALLOW_LOOPBACK="true"))
        assert s.outbound_allowed_targets == ("10.0.0.0/8", "api.example.com")
        assert s.outbound_allow_loopback is True

    def test_a_short_secrets_key_is_refused(self):
        """太短的口令配了也不让启动：它直接决定库里密钥的安全"""
        with pytest.raises(ConfigError) as exc:
            Settings.from_env(_complete(SECRETS_KEY="too-short"))
        assert "SECRETS_KEY" in str(exc.value)
        assert Settings.from_env(_complete(SECRETS_KEY="x" * 32)).secrets_key == "x" * 32

    @pytest.mark.parametrize("raw", [
        "10.0.0.0/8;192.168.0.0/16",            # 分号分隔：整个是一条「网段」
        "https://qyapi.weixin.qq.com",          # 粘了一个地址
        "api.example.com:443",                   # 带端口
        "10.0.0.0/33",
        "outbound allowed",
    ])
    def test_a_malformed_allowlist_entry_is_refused_at_startup(self, raw):
        """写错的条目留到运行期的话，每一次出站请求都会抛异常——连名单本该放行的地址也一起被拒"""
        with pytest.raises(ConfigError) as exc:
            Settings.from_env(_complete(OUTBOUND_ALLOWED_TARGETS=raw))
        assert "OUTBOUND_ALLOWED_TARGETS" in str(exc.value)

    def test_multi_worker_deployment_is_visible(self):
        assert Settings.from_env(_complete(WEB_CONCURRENCY="4")).single_worker is False


class TestStartupProblems:
    def test_complete_config_has_no_problems(self):
        assert Settings.from_env(_complete()).problems() == []

    def test_missing_jwt_secret_is_explained(self):
        s = Settings.from_env({"DB_PASSWORD": "x"})
        [problem] = s.problems()
        assert "JWT_SECRET_KEY" in problem and "token_hex" in problem

    def test_missing_db_password_is_reported(self):
        s = Settings.from_env({"JWT_SECRET_KEY": "k"})
        assert s.problems() == ["未设置 DB_PASSWORD。请配置数据库密码后重启"]

    def test_every_problem_is_listed_together(self):
        problems = Settings.from_env({}).problems()
        assert len(problems) == 2
        assert any("JWT_SECRET_KEY" in p for p in problems)
        assert any("DB_PASSWORD" in p for p in problems)


class TestEnvExampleStaysInSync:
    """配置项没有清单的话，.env.example 会一直漏变量（审计时漏了 5 个）。这里让它和代码互相校验。"""

    @staticmethod
    def _documented() -> set[str]:
        text = (settings_module.__file__.replace("\\", "/").rsplit("/app/core/", 1)[0]) + "/.env.example"
        names = re.findall(r"^(?:#\s*)?([A-Z][A-Z0-9_]+)=", Path(text).read_text(encoding="utf-8"), re.MULTILINE)
        return set(names)

    def test_every_setting_is_documented(self):
        assert set(Settings.env_names()) - self._documented() == set()

    def test_the_deploy_job_puts_every_setting_in_the_env_file(self):
        """部署每次都会重写服务器上的 .env：每个配置项要么由部署脚本固定写入，要么在可选清单里
        （CI 变量配了才写）。漏掉的只配在服务器上，下一次部署就被抹掉——SECRETS_KEY 被抹掉的话，
        库里已经加密的密钥就解不开"""
        import re

        repo_root = Path(settings_module.__file__).resolve().parents[4]
        text = (repo_root / ".gitlab-ci.yml").read_text(encoding="utf-8")
        written = set(re.findall(r'echo "([A-Z_]+)=', text))
        optional_line = re.search(r'OPTIONAL_ENV_KEYS="([^"]+)"', text)
        assert optional_line, "部署脚本里的可选配置清单不见了"
        optional = set(optional_line.group(1).split())
        assert optional <= set(Settings.env_names()), "可选清单里有已经不读的变量"
        assert set(Settings.env_names()) <= written | optional, set(Settings.env_names()) - written - optional
        assert "SECRETS_KEY" in optional

    def test_documentation_lists_no_unknown_variables(self):
        assert self._documented() - set(Settings.env_names()) == set(), "有变量已经不读了，或者还没接进 Settings"


class TestProcessWideSettings:
    def test_singleton_mirrors_the_process_environment(self):
        assert isinstance(settings_module.settings, Settings)
        assert settings_module.settings == Settings.from_env(os.environ)

    def test_field_order_matches_the_documented_order(self):
        assert tuple(f.name for f in Settings.__dataclass_fields__.values()) \
            == tuple(field for field, *_rest in Settings._FIELDS)
