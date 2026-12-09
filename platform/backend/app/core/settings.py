"""运行配置：环境变量只在这里读（重构路线图批次 1）。

此前 13 处散在 7 个文件里各自 `os.getenv`：配置项没有清单，`.env.example` 漏了好几个变量，
改一个配置要在全仓库找，也没法对「配置不对」写测试。现在：

- `Settings` 是不可变对象，启动时读一次；换配置就重启
- `from_env` 只负责解析（格式不对直接抛 `ConfigError`，并指明是哪个变量），
  `problems()` 负责启动校验：一次性列全所有问题，而不是改一个报一个
- `.env.example` 里出现的变量名必须和这里一致（`tests/test_settings.py` 守着）
"""
import os
from collections.abc import Mapping
from dataclasses import dataclass

# .env 要在读任何变量之前加载。放在这里而不是 main.py：谁先 import 本模块都一样，
# 不再依赖「main.py 必须最先被导入」。测试进程用 PYTHON_DOTENV_DISABLED=1 关掉它（见 conftest）。
from dotenv import load_dotenv

load_dotenv()


class ConfigError(ValueError):
    """某个配置项的格式不对"""


_TRUTHY = {"1", "true", "yes", "on"}


def _as_str(raw: str) -> str:
    return raw.strip()


def _as_optional_str(raw: str) -> str | None:
    return raw.strip() or None


def _as_bool(raw: str) -> bool:
    return raw.strip().lower() in _TRUTHY


def _as_int(raw: str) -> int:
    try:
        return int(raw.strip())
    except ValueError:
        raise ConfigError("应为整数") from None


def _as_csv(raw: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _as_log_format(raw: str) -> str:
    value = raw.strip().lower()
    if value not in ("text", "json"):
        raise ConfigError("只支持 text / json")
    return value


def _as_log_level(raw: str) -> str:
    value = raw.strip().upper()
    if value not in ("DEBUG", "INFO", "WARNING", "ERROR"):
        raise ConfigError("只支持 DEBUG / INFO / WARNING / ERROR")
    return value


@dataclass(frozen=True)
class Settings:
    """全部运行配置。字段声明顺序与 `_FIELDS` 一致（tests/test_settings.py 守着）。"""

    jwt_secret_key: str                 # JWT 签名密钥（必填）
    db_host: str
    db_port: int
    db_user: str
    db_password: str                    # 必填
    db_name: str
    db_ssl: bool
    cors_origins: tuple[str, ...]
    docs_enabled: bool
    web_concurrency: int
    admin_initial_password: str | None
    register_enabled: bool
    upload_root: str
    max_upload_size_mb: int
    log_format: str
    log_level: str
    log_http_traffic: bool

    # (字段, 环境变量, 解析, 默认值, 说明)。默认值写在这里，不再散落在各处 `getenv(key, default)` 里
    _FIELDS = (
        ("jwt_secret_key", "JWT_SECRET_KEY", _as_str, "",
         "JWT 签名密钥（必填）：python -c \"import secrets; print(secrets.token_hex(32))\""),
        ("db_host", "DB_HOST", _as_str, "127.0.0.1", "MySQL 主机"),
        ("db_port", "DB_PORT", _as_int, 3306, "MySQL 端口"),
        ("db_user", "DB_USER", _as_str, "root", "MySQL 用户名"),
        ("db_password", "DB_PASSWORD", _as_str, "", "MySQL 密码（必填）"),
        ("db_name", "DB_NAME", _as_str, "fin_api_test", "数据库名"),
        ("db_ssl", "DB_SSL", _as_bool, False, "用系统 CA 校验的 TLS 连接（TiDB Cloud 等 TLS-only 库设为 true）"),
        ("cors_origins", "CORS_ORIGINS", _as_csv, ("http://localhost:5173",),
         "允许的前端来源，逗号分隔"),
        ("docs_enabled", "DOCS_ENABLED", _as_bool, False,
         "是否开放 /docs 与 /openapi.json（免登录可达）。默认关：内网与本地开发显式设为 true"),
        ("web_concurrency", "WEB_CONCURRENCY", _as_int, 1,
         "worker 数（uvicorn 多 worker 时由它自己写入）。调度器与启动对账只在单 worker 下工作"),
        ("admin_initial_password", "ADMIN_INITIAL_PASSWORD", _as_optional_str, None,
         "初始管理员 admin 的口令：仅在库中没有任何用户时生效；不设则随机生成并打印一次"),
        ("register_enabled", "REGISTER_ENABLED", _as_bool, False, "是否开放自助注册"),
        ("upload_root", "UPLOAD_ROOT", _as_str, "uploads", "上传文件的根目录（相对 backend 目录或绝对路径）"),
        ("max_upload_size_mb", "MAX_UPLOAD_SIZE_MB", _as_int, 50, "单个上传文件的大小上限（MB）"),
        ("log_format", "LOG_FORMAT", _as_log_format, "text", "日志格式：text / json"),
        ("log_level", "LOG_LEVEL", _as_log_level, "INFO", "应用日志级别"),
        ("log_http_traffic", "LOG_HTTP_TRAFFIC", _as_bool, False, "是否记录被测系统的出站请求与响应（可能含业务数据）"),
    )

    @classmethod
    def env_names(cls) -> tuple[str, ...]:
        return tuple(key for _field, key, _parse, _default, _help in cls._FIELDS)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        """从环境变量读出配置。空字符串按「没设」处理；格式不对的项全部收集后一次抛出。"""
        source = os.environ if env is None else env
        values: dict[str, object] = {}
        problems: list[str] = []
        for field, key, parse, default, _help in cls._FIELDS:
            raw = source.get(key)
            if raw is None or not raw.strip():
                values[field] = default
                continue
            try:
                parsed = parse(raw)
            except ConfigError as e:
                problems.append(f"{key} {e}（实际是 {raw!r}）")
                continue
            # 只有分隔符的列表（" , "）等于没设：否则 CORS 会变成「谁都不许」
            values[field] = default if parsed is None or parsed == () else parsed
        if problems:
            raise ConfigError("；".join(problems))
        return cls(**values)  # type: ignore[arg-type]

    @property
    def single_worker(self) -> bool:
        """单 worker 部署。调度器是进程内的，启动对账会把库里的 running 记录当成自己上一个进程的遗留——
        多 worker 时这两件事都不成立。"""
        return self.web_concurrency == 1

    def problems(self) -> list[str]:
        """启动校验：返回所有不满足的配置项，空列表表示可以启动。"""
        found = []
        if not self.jwt_secret_key:
            found.append(
                "未设置 JWT_SECRET_KEY。请生成一个随机密钥并设置环境变量后重启：\n"
                "        Windows (PowerShell): $env:JWT_SECRET_KEY='你的随机密钥'\n"
                "        Linux/Mac:            export JWT_SECRET_KEY='你的随机密钥'\n"
                "        可用 Python 生成：python -c \"import secrets; print(secrets.token_hex(32))\""
            )
        if not self.db_password:
            found.append("未设置 DB_PASSWORD。请配置数据库密码后重启")
        return found


settings = Settings.from_env()
