"""运行配置：环境变量只在这里读（重构路线图批次 1）。

此前 13 处散在 7 个文件里各自 `os.getenv`：配置项没有清单，`.env.example` 漏了好几个变量，
改一个配置要在全仓库找，也没法对「配置不对」写测试。现在：

- `Settings` 是不可变对象，启动时读一次；换配置就重启
- `from_env` 只负责解析（格式不对直接抛 `ConfigError`，并指明是哪个变量），
  `problems()` 负责启动校验：一次性列全所有问题，而不是改一个报一个
- `.env.example` 里出现的变量名必须和这里一致（`tests/test_settings.py` 守着）
"""
import ipaddress
import os
import re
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


def _as_secrets_key(raw: str) -> str:
    value = raw.strip()
    if len(value) < 16:
        raise ConfigError("SECRETS_KEY 至少 16 个字符（建议用 python -c \"import secrets; print(secrets.token_urlsafe(32))\" 生成）")
    return value


def _as_bool(raw: str) -> bool:
    return raw.strip().lower() in _TRUTHY


def _as_int(raw: str) -> int:
    try:
        return int(raw.strip())
    except ValueError:
        raise ConfigError("应为整数") from None


def _as_positive_int(raw: str) -> int:
    value = _as_int(raw)
    if value < 1:
        raise ConfigError("须为不小于 1 的整数")
    return value


def _as_non_negative_int(raw: str) -> int:
    value = _as_int(raw)
    if value < 0:
        raise ConfigError("须为不小于 0 的整数")
    return value


def _as_csv(raw: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in raw.split(",") if item.strip())


_HOSTNAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")


def _as_outbound_targets(raw: str) -> tuple[str, ...]:
    """出站白名单：逗号分隔的网段或域名 / IP。写错了在这里就报出来——留到运行期的话，每一次出站请求
    都会抛异常，连名单本该放行的地址也一起被拒"""
    entries = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        if "/" in item:
            try:
                ipaddress.ip_network(item, strict=False)
            except ValueError:
                raise ConfigError(f"OUTBOUND_ALLOWED_TARGETS 里「{item}」不是合法的网段（形如 10.0.0.0/8）") from None
        elif not _HOSTNAME_RE.fullmatch(item):
            try:
                ipaddress.ip_address(item)
            except ValueError:
                raise ConfigError(f"OUTBOUND_ALLOWED_TARGETS 里「{item}」不是合法的域名、IP 或网段"
                                  "（逗号分隔，不带协议和端口）") from None
        entries.append(item)
    return tuple(entries)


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
    token_cache_ttl_seconds: int
    log_format: str
    log_level: str
    log_http_traffic: bool
    execution_supervisor: bool
    max_concurrent_executions: int
    max_execution_queue: int
    execution_max_concurrency: int
    execution_max_run_count: int
    shutdown_grace_seconds: int
    allow_multi_worker_unsafe: bool
    outbound_allowed_targets: tuple[str, ...]
    outbound_allow_loopback: bool
    secrets_key: str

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
         "worker 数。调度器与启动对账只在单 worker 下工作。uvicorn 以这个变量决定 worker 数；"
         "用 --workers N 启动时应用读不到它，多 worker 部署请用环境变量指定"),
        ("admin_initial_password", "ADMIN_INITIAL_PASSWORD", _as_optional_str, None,
         "初始管理员 admin 的口令：仅在库中没有任何用户时生效；不设则随机生成并打印一次"),
        ("register_enabled", "REGISTER_ENABLED", _as_bool, False, "是否开放自助注册"),
        ("upload_root", "UPLOAD_ROOT", _as_str, "uploads", "上传文件的根目录（相对 backend 目录或绝对路径）"),
        ("max_upload_size_mb", "MAX_UPLOAD_SIZE_MB", _as_positive_int, 50, "单个上传文件的大小上限（MB，须 ≥ 1）"),
        ("token_cache_ttl_seconds", "TOKEN_CACHE_TTL_SECONDS", _as_non_negative_int, 1800,
         "环境共享登录态（被测系统的 token）在平台内的存活秒数，过了重新登录；0 表示不过期"),
        ("log_format", "LOG_FORMAT", _as_log_format, "text", "日志格式：text / json"),
        ("log_level", "LOG_LEVEL", _as_log_level, "INFO", "应用日志级别"),
        ("log_http_traffic", "LOG_HTTP_TRAFFIC", _as_bool, False, "是否记录被测系统的出站请求与响应（可能含业务数据）"),
        ("execution_supervisor", "EXECUTION_SUPERVISOR", _as_bool, True,
         "执行是否交给执行主管（进程内唯一的有界线程池 + 等待队列）。关掉则退回「每批一个线程池」的旧做法，仅作退路"),
        ("max_concurrent_executions", "MAX_CONCURRENT_EXECUTIONS", _as_positive_int, 8,
         "整个进程同时执行的用例数上限；多出来的排队（须 ≥ 1）"),
        ("max_execution_queue", "MAX_EXECUTION_QUEUE", _as_non_negative_int, 200,
         "等待执行的队列长度上限，放不下时提交被拒（HTTP 429）；0 表示不排队（须 ≥ 0）"),
        ("execution_max_concurrency", "EXECUTION_MAX_CONCURRENCY", _as_positive_int, 16,
         "单批执行（手动 / 批量 / 方案）允许配置的并发数上限，防止打爆线程与目标系统（1~此值，须 ≥ 1）"),
        ("execution_max_run_count", "EXECUTION_MAX_RUN_COUNT", _as_positive_int, 9999,
         "单个用例在一次执行里的次数上限（批量执行与方案成员共用口径，须 ≥ 1）"),
        ("shutdown_grace_seconds", "SHUTDOWN_GRACE_SECONDS", _as_non_negative_int, 30,
         "服务停止时等待在途执行结束的秒数，到点仍在跑的标成已中断（须 ≥ 0）"),
        ("allow_multi_worker_unsafe", "ALLOW_MULTI_WORKER_UNSAFE", _as_bool, False,
         "多 worker 部署时仍然启动。不推荐：调度器、启动对账、执行主管都假设只有一个进程"),
        ("outbound_allowed_targets", "OUTBOUND_ALLOWED_TARGETS", _as_outbound_targets, (),
         "出站白名单（可选）：逗号分隔的网段或域名，配了之后平台只连这些目标，其余一律拒绝。公开实例应配置"),
        ("outbound_allow_loopback", "OUTBOUND_ALLOW_LOOPBACK", _as_bool, False,
         "被测服务就跑在同一台机器上时放开环回地址（云元数据地址仍然拒绝）"),
        ("secrets_key", "SECRETS_KEY", _as_secrets_key, "",
         "环境里密钥落库加密的口令（AES-GCM，至少 16 个字符），生成：python -c \"import secrets; "
         "print(secrets.token_urlsafe(32))\"。不配则密钥照旧明文落库；配了要保管好——丢了或换了，"
         "库里已加密的密钥就解不开"),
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
        if not self.single_worker and not self.allow_multi_worker_unsafe:
            found.append(
                f"检测到多 worker 部署（WEB_CONCURRENCY={self.web_concurrency}），拒绝启动。\n"
                "        调度器、启动对账和执行主管都假设整个服务只有一个进程：多 worker 会重复触发定时任务、\n"
                "        把别的进程正在跑的执行标成已中断、线程总数也失去上限。\n"
                "        请去掉 worker 参数（或把 WEB_CONCURRENCY 设为 1）；确实要在多 worker 下运行，\n"
                "        设置 ALLOW_MULTI_WORKER_UNSAFE=yes（以上问题自担）")
        return found


settings = Settings.from_env()
