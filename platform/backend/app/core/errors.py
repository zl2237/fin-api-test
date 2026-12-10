"""业务错误与统一的 HTTP 错误响应。

各处直接 `raise HTTPException(400, "字符串")` 时，「请求有误」「状态冲突」「前置条件不满足」
混在同一个 400 里，没有错误码；未捕获的异常把堆栈和 SQL 原文回传给前端（审计 REL-14、REL-15）。

响应结构：`{"code": "...", "detail": "给用户看的一句话", "details": 可选}`。
字段名沿用 `detail` 而不是 `message`：前端拦截器和现有全部调用方只读 `detail`，
换名字会让 129 个端点的报错提示一起失效。新增的 `code` 供前端按类型分支。
各处的 `HTTPException(400, ...)` 随后续批次逐步换成带码的 `AppError`。
"""
import logging
import re
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DataError, IntegrityError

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


class DuplicateError(AppError):
    """和现有记录重复（名称这类业务唯一键）。拦的是数据库唯一约束管不到的重复——比如上级为空时
    唯一约束不生效。状态码、错误码和约束冲突保持一致"""
    status_code = 409
    code = "duplicate"


class TriggerSkipped(AppError):
    """「立即执行」这类触发动作没有真的执行：对象当前的状态不允许（已停用、上一轮还没结束）。

    与「队列已满」（429，等一会儿再试）和参数错误（400）区分开。"""
    status_code = 409
    code = "trigger_skipped"


# ---- 数据库约束错误 → (状态码, 错误码, 文案) ----
# MySQL / TiDB 的错误号出现在驱动报错的开头「(1451, '…' )」，只认这个形态——子串匹配的话，
# 「Duplicate entry 'ORDER_1452'」会被当成外键错误。SQLite 没有错误号，按文案认。
_FK_CHILD_EXISTS = re.compile(r"\(\s*1451\s*,")
_FK_PARENT_MISSING = re.compile(r"\(\s*1452\s*,")
_FK_TEXT = "foreign key constraint"
_UNIQUE = re.compile(r"\(\s*1062\s*,|unique constraint|duplicate entry", re.IGNORECASE)
_CHECK_TEXT = "check constraint"
# 非空约束：MySQL 1048「... column 'x' cannot be null」，SQLite「NOT NULL constraint failed」
_NOT_NULL = re.compile(r"\(\s*1048\s*,|cannot be null|null constraint", re.IGNORECASE)


def classify_integrity_error(error: BaseException | None) -> tuple[int, str, str] | None:
    """数据库约束错误里，哪些是「数据状态冲突」（应回 409）。不是约束冲突返回 None。

    两种外键错误给的话不一样：1451 是「它正被别的数据引用，删不得」，1452 是「它引用的父对象不存在」
    （最常见的是项目 / 分组 / 分类的 id 不对）。混成一句话会把人引去查根本不存在的引用方。"""
    text = str(error or "")
    if _FK_PARENT_MISSING.search(text):
        return 409, "referenced_not_found", "引用的对象不存在（比如所属的项目、分组、分类的 id 不对）。请刷新后确认再试"
    if _FK_CHILD_EXISTS.search(text) or _FK_TEXT in text.lower():
        return 409, "data_conflict", "数据被其它数据引用，操作被拒绝。请刷新后重试；仍然出现说明有别的数据依赖它，需要先处理那些数据"
    if _UNIQUE.search(text):
        return 409, "duplicate", "数据已存在（与现有记录重复）。请刷新后确认再试"
    if _CHECK_TEXT in text.lower():
        return 409, "data_conflict", "数据不满足约束条件。请检查后重试"
    if _NOT_NULL.search(text):
        return 400, "null_not_allowed", "必填的字段传了空值，请检查后重试"
    return None


# ---- 值放不进列（MySQL 严格模式）→ (状态码, 错误码, 文案) ----
# 驱动把「超长、越界、不是要求的格式」归为 DataError，不是 IntegrityError——没有处理器接，
# 一律是 500「服务器内部错误」。入口校验（字段上的列宽约束）管得到的列在入口就拦了；
# 这里是兜底：还没加约束的文本列、数值列，超长 / 越界时点名列名。只认开头的「(号,」形态。
# 1406 超长；1264 / 1265 / 1366 / 1367 / 1441 越界或格式不对；1263 给非空列传了空值
# 错误号只认报文开头的形态「(号,」——值里恰好出现的「(1406,」不算数；前面允许带一层驱动的类名
#（整个异常对象转成字符串时是「(pymysql.err.DataError) (1406, …」）
_DATA_ERROR_START = r"^\s*(?:\(\s*[\w.]+\s*\)\s*)?\(\s*"
_DATA_TOO_LONG = re.compile(_DATA_ERROR_START + r"1406\s*,")
_DATA_OUT_OF_RANGE = re.compile(_DATA_ERROR_START + r"(?:1264|1265|1366|1367|1441)\s*,")
_DATA_NULL = re.compile(_DATA_ERROR_START + r"1263\s*,")
_COLUMN = re.compile(r"column '([^']+)'", re.IGNORECASE)


def classify_data_error(error: BaseException | None) -> tuple[int, str, str] | None:
    """值放不进列：是请求数据的问题，回 400 并点名是哪一列（报文里带列名时）。
    不是这几类返回 None。报文里夹带的值不回传。"""
    text = str(error or "")
    column = _COLUMN.search(text)
    named = f"「{column.group(1)}」" if column else ""
    if _DATA_TOO_LONG.search(text):
        return 400, "value_too_long", f"{named}太长了，超过允许的长度，请缩短后重试"
    if _DATA_OUT_OF_RANGE.search(text):
        if column:
            return 400, "value_out_of_range", f"{named}的值不对：超出了允许的范围，或不是它要求的格式，请检查后重试"
        return 400, "value_out_of_range", "有字段的值不对：超出了允许的范围，或不是它要求的格式，请检查后重试"
    if _DATA_NULL.search(text):
        return 400, "null_not_allowed", "必填的字段传了空值，请检查后重试"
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

    def _database_rejection(request: Request, exc: Exception, classify) -> JSONResponse | None:
        """数据库拒绝了这次写入：认得出的（约束冲突、值放不进列）给出对应的响应；
        认不出的返回 None，调用方按未处理异常走。只记异常的类型，不记原文（里面夹着 SQL 和参数）"""
        outcome = classify(getattr(exc, "orig", None))
        if outcome is None:
            return None
        status_code, code, detail = outcome
        logger.warning("%s %s -> %s %s：数据库拒绝 %s", request.method, request.url.path,
                       status_code, code, type(getattr(exc, "orig", None)).__name__)
        return error_response(status_code, code, detail, request=request)

    @app.exception_handler(IntegrityError)
    async def _integrity_error(request: Request, exc: IntegrityError):
        return _database_rejection(request, exc, classify_integrity_error) or await _unhandled(request, exc)

    @app.exception_handler(DataError)
    async def _data_error(request: Request, exc: DataError):
        return _database_rejection(request, exc, classify_data_error) or await _unhandled(request, exc)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        """未预期到的错误：只告诉用户「内部错误」和请求 ID。堆栈不回传，完整堆栈记在这里——
        带请求 ID、已脱敏，拿请求 ID 在日志里一次就能找齐（访问日志、这一条、堆栈）。
        Starlette 在处理器返回后仍会把异常抛给服务器，uvicorn 那边还会再记一份堆栈
        （那份经 setup_logging 挂的过滤器脱敏，但不带请求 ID）。"""
        request_id = getattr(getattr(request, "state", None), "request_id", None)
        logger.error("未处理异常 %s %s request_id=%s：%s: %s", request.method, request.url.path,
                     request_id, type(exc).__name__, exc, exc_info=True)
        return error_response(500, "internal_error", "服务器内部错误，请稍后重试。"
                               "如持续出现，请联系管理员并提供请求 ID：" + (request_id or "（无）"),
                               request=request)
