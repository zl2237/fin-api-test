"""日志：统一出口、请求 ID、脱敏（重构路线图批次 1）。

此前平台包里 `print` 60 处、`logging` 0 处：没有级别、没有时间戳之外的字段、
出站 HTTP 的 INFO 日志没有 handler 全部丢失，线上排障无据可查（审计 REL-03）。

- `setup_logging`：根 logger 挂一个 stdout handler（journald、容器日志都从 stdout 收），
  文本或 JSON 格式，带请求 ID；uvicorn 自己的访问日志换成 `RequestContextMiddleware`
  的那一行（带请求 ID，能与其他日志对上）
- `RequestContextMiddleware`：纯 ASGI 中间件。每个请求一个 ID（沿用上游传来的
  `X-Request-ID`，否则生成），写进响应头、`request.state.request_id` 和 contextvar
- `redact`：日志进任何地方之前统一脱敏——密码、令牌、私钥、带 key 的回调地址
"""
import contextvars
import json
import logging
import re
import sys
import time
import uuid
from datetime import datetime, timezone

# 当前请求的 ID。纯 ASGI 中间件与应用代码跑在同一个任务里，下游（路由、异常处理器）读得到；
# 执行线程是新起的任务，读不到（执行日志应该带 execution_id，见批次 3）。
_request_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_id", default=None)

ACCESS_LOGGER = "app.access"
# 请求 ID 的合法形态：字母、数字、连字符、下划线、点；超长或含其它字符的一律换成新生成的
_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

_SENSITIVE_NAME = (
    r"[\w-]*(?:password|passwd|pwd|secret|token|authorization|cookie|api[_-]?key|"
    r"private[_-]?key|auth[_-]?code|access[_-]?key|credential)[\w-]*"
)
# "password": "x" / 'token': 'x' / password=x / Authorization: Bearer x（未加引号的值到逗号、分号、空白为止）
_KV_RE = re.compile(
    rf'(["\']?{ _SENSITIVE_NAME }["\']?\s*[:=]\s*)'
    rf'("[^"]*"|\'[^\']*\'|(?i:Bearer\s+[^\s,;]+)|[^,;\s}}\]]+)',
    re.IGNORECASE,
)
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
# 回调地址里的密钥参数：…/webhook/send?key=xxx
_URL_PARAM_RE = re.compile(r"([?&](?:key|token|access_token|sign|signature)=)[^&\s\"']+", re.IGNORECASE)
_PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL)
MASK = "***"


def _mask_value(match: "re.Match[str]") -> str:
    """只遮值，保留它原来的形态（带引号的仍带引号），日志读起来还是一条合法配置的样子"""
    prefix, value = match.group(1), match.group(2)
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return f"{prefix}{value[0]}{MASK}{value[-1]}"
    if value[:7].lower() == "bearer ":
        return f"{prefix}Bearer {MASK}"
    return f"{prefix}{MASK}"


def redact(message: str) -> str:
    """把日志文案里的凭证换成 ***。保守起见宁可多遮：键名沾到 password / token / key 之类的值都遮。"""
    message = _PRIVATE_KEY_RE.sub(f"-----BEGIN PRIVATE KEY-----{MASK}-----END PRIVATE KEY-----", message)
    message = _BEARER_RE.sub(rf"\g<1>{MASK}", message)
    message = _KV_RE.sub(_mask_value, message)
    return _URL_PARAM_RE.sub(rf"\g<1>{MASK}", message)


def current_request_id() -> str | None:
    return _request_id_var.get()


class RequestContextFilter(logging.Filter):
    """给每条日志补 request_id，并把文案（含异常堆栈之外的参数）先脱敏再格式化。"""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = _request_id_var.get() or "-"
        try:
            message = record.getMessage()
        except Exception:  # 参数与占位符对不上等：交给 logging 自己报，不在这里吞
            return True
        redacted = redact(message)
        if redacted != message:
            record.msg, record.args = redacted, ()
        return True


class _RedactingMixin:
    """两件事：异常堆栈里也可能带参数（例如 IntegrityError 的 SQL 参数里有密码），格式化后再脱敏一遍；
    没经过 RequestContextFilter 的记录（比如测试里直接构造的）补一个默认的请求 ID。"""

    # 方法名是 logging.Formatter 约定的；self 在运行时一定是 Formatter 的实例（与本类混用）
    def formatException(self, ei: object) -> str:
        return redact(logging.Formatter.formatException(self, ei))  # type: ignore[arg-type]

    def format(self, record: logging.LogRecord) -> str:
        if not hasattr(record, "request_id"):
            setattr(record, "request_id", "-")
        return logging.Formatter.format(self, record)  # type: ignore[arg-type]


class TextFormatter(_RedactingMixin, logging.Formatter):
    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)-7s [%(request_id)s] %(name)s: %(message)s")


class JsonFormatter(_RedactingMixin, logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "request_id": getattr(record, "request_id", "-"),
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def setup_logging(*, log_format: str = "text", level: str = "INFO",
                  log_http_traffic: bool = False) -> None:
    """配置进程日志。幂等：重复调用只调整，不叠加 handler。

    - 根 logger：一个 stdout handler。应用、共享的根目录模块（utils.*）、第三方库都经它
    - uvicorn 的 error / startup 日志不动；它的访问日志关掉，由 RequestContextMiddleware
      记一行带请求 ID 的（否则同一个请求两条访问日志，还只有一条能对上其它日志）
    - 出站 HTTP（utils.http_client）默认只留 WARNING 及以上：请求 / 响应体可能含业务数据；
      log_http_traffic=True 时放到 DEBUG
    """
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter() if log_format == "json" else TextFormatter())
    if not any(isinstance(f, RequestContextFilter) for f in handler.filters):
        handler.addFilter(RequestContextFilter())

    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
        existing.close()
    root.addHandler(handler)
    root.setLevel(level.upper())

    uvicorn_access = logging.getLogger("uvicorn.access")
    uvicorn_access.handlers.clear()
    uvicorn_access.propagate = False  # 访问日志改由 app.access 记录

    logging.getLogger("utils.http_client").setLevel(
        logging.DEBUG if log_http_traffic else logging.WARNING)


class RequestContextMiddleware:
    """纯 ASGI 中间件：请求 ID + 访问日志。最外层注册，异常处理器产生的响应也经过它。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = _header(scope, b"x-request-id")
        request_id = incoming if incoming and _REQUEST_ID_PATTERN.match(incoming) else uuid.uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id
        token = _request_id_var.set(request_id)
        started = time.perf_counter()
        status: int | None = None

        async def send_with_request_id(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = message.setdefault("headers", [])
                headers.append((b"x-request-id", request_id.encode("ascii")))
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            # 没拿到状态码 = 异常一路抛到了最外层（Server Error Middleware 兜成 500）
            status = status or 500
            method, path = scope.get("method", "?"), scope.get("path", "?")
            access = logging.getLogger(ACCESS_LOGGER)
            # 健康检查是探针定时打的，不记 INFO，否则刷屏
            try:
                access.log(logging.DEBUG if path == "/api/health" else logging.INFO,
                           "%s %s -> %s %.1fms", method, path, status, (time.perf_counter() - started) * 1000)
            finally:
                _request_id_var.reset(token)


def _header(scope: dict, name: bytes) -> str | None:
    headers: list[tuple[bytes, bytes]] = scope.get("headers") or []
    for key, value in headers:
        if key == name:
            try:
                return value.decode("ascii")
            except UnicodeDecodeError:
                return None
    return None
