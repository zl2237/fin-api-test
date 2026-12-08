"""业务错误与统一的 HTTP 错误响应。

各处直接 `raise HTTPException(400, "字符串")` 时，「请求有误」「状态冲突」「前置条件不满足」
混在同一个 400 里，没有错误码；未捕获的异常把堆栈和 SQL 原文回传给前端（审计 REL-14、REL-15）。

响应结构：`{"code": "...", "detail": "给用户看的一句话", "details": 可选}`。
字段名沿用 `detail` 而不是 `message`：前端拦截器和现有全部调用方只读 `detail`，
换名字会让 129 个端点的报错提示一起失效。新增的 `code` 供前端按类型分支。
各处的 `HTTPException(400, ...)` 随后续批次逐步换成带码的 `AppError`。
"""
import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError

logger = logging.getLogger(__name__)


class AppError(Exception):
    """业务规则不满足。message 面向用户，直接作为响应里的 detail。"""

    status_code: int = 400
    code: str = "bad_request"

    def __init__(self, message: str, *, details: Any = None):
        super().__init__(message)
        self.details = details

    @property
    def message(self) -> str:
        return str(self.args[0]) if self.args else ""


class ResourceInUseError(AppError):
    """要删除的对象仍被其它数据引用：先移走引用再删。

    与参数校验失败（400）区分开——调用方（前端、脚本）需要知道「东西被占用」
    而不是「请求写错了」。"""
    status_code = 409
    code = "resource_in_use"


# ---- 数据库约束错误 → (状态码, 错误码, 文案) ----
# MySQL / TiDB 的错误号与 SQLite 的文案都认：线上是前者，测试是后者
_FK_MARKERS = ("1451", "1452", "foreign key constraint")
_UNIQUE_MARKERS = ("1062", "unique constraint", "duplicate entry")
_CHECK_MARKER = "check constraint"


def classify_integrity_error(error: BaseException | None) -> tuple[int, str, str] | None:
    """数据库约束错误里，哪些是「数据状态冲突」（应回 409）。不是约束冲突返回 None。"""
    text = str(error or "").lower()
    if any(marker in text for marker in _FK_MARKERS):
        return 409, "data_conflict", "数据被其它数据引用，操作被拒绝。请刷新后重试；仍然出现说明有别的数据依赖它，需要先处理那些数据"
    if any(marker in text for marker in _UNIQUE_MARKERS):
        return 409, "duplicate", "数据已存在（与现有记录重复）。请刷新后确认再试"
    if _CHECK_MARKER in text:
        return 409, "data_conflict", "数据不满足约束条件。请检查后重试"
    return None


def fold_validation_errors(exc: RequestValidationError) -> str:
    """422 的 pydantic errors 折叠成一句中文：前端拦截器只读 detail 字符串，
    默认的 errors 数组在它那里会退化成英文逗号串。"""
    parts = []
    for error in exc.errors():
        loc = ".".join(str(x) for x in error.get("loc", []) if x != "body")
        msg = error.get("msg", "参数校验失败")
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "；".join(parts) or "请求参数校验失败"


def error_response(status_code: int, code: str, detail: str, *,
                   request: Request | None = None, details: Any = None) -> JSONResponse:
    content: dict[str, Any] = {"code": code, "detail": detail}
    if details is not None:
        content["details"] = details
    # 兜底的 500 由最外层的 ServerErrorMiddleware 直接发出，不经过请求 ID 中间件，所以这里自己带
    request_id = getattr(getattr(request, "state", None), "request_id", None)
    headers = {"X-Request-ID": request_id} if request_id else None
    return JSONResponse(status_code=status_code, content=content, headers=headers)


def register_error_handlers(app: FastAPI) -> None:
    """给应用挂上全局错误处理器（main.py 在创建 app 后调用一次）。"""

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError):
        return error_response(422, "validation_error", fold_validation_errors(exc), request=request)

    @app.exception_handler(AppError)
    async def _app_error(request: Request, exc: AppError):
        return error_response(exc.status_code, exc.code, exc.message, request=request, details=exc.details)

    @app.exception_handler(IntegrityError)
    async def _integrity_error(request: Request, exc: IntegrityError):
        outcome = classify_integrity_error(getattr(exc, "orig", None))
        if outcome is None:
            return await _unhandled(request, exc)
        status_code, code, detail = outcome
        logger.warning("%s %s -> %s %s：数据库约束冲突 %s", request.method, request.url.path,
                       status_code, code, type(getattr(exc, "orig", None)).__name__)
        return error_response(status_code, code, detail, request=request)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        """未预期到的错误：只告诉用户「内部错误」和请求 ID。堆栈不回传，由服务端日志记录
        （Starlette 在处理器返回后仍会把异常抛给服务器，uvicorn 会记下完整堆栈；
        这里另记一行带请求 ID 的摘要，两行日志靠请求 ID 对上）。"""
        request_id = getattr(getattr(request, "state", None), "request_id", None)
        logger.error("未处理异常 %s %s request_id=%s：%s: %s", request.method, request.url.path,
                     request_id, type(exc).__name__, exc)
        return error_response(500, "internal_error", "服务器内部错误，请稍后重试。"
                               "如持续出现，请联系管理员并提供请求 ID：" + (request_id or "（无）"),
                               request=request)
