"""请求体大小上限：读的时候数着字节数，超了就不再往下读，回 413（审计 SEC-10）。

应用里对请求体做判断的只有上传接口的大小上限，而表单解析在路由之前就把整个请求体收下了：
更大的请求照样先整个收下（多出来的部分落进临时文件），内存和磁盘都可以被一个大请求打满。
内网有 nginx 的 client_max_body_size 兜底，直连应用或别的部署方式前面没有它。

纯 ASGI（不走 BaseHTTPMiddleware）：请求体在交给应用的 receive 里数着字节数，超限就从
receive 里抛 BodyTooLarge——从读它的地方（表单解析、路由）一路冒上来。它是 HTTPException，
所以和别的 HTTP 错误走同一条出口。Content-Length 已经超限的请求一个字节都不读。
"""
from fastapi import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_MB = 1024 * 1024


def describe_limit(limit: int) -> str:
    return f"{limit // _MB}MB" if limit >= _MB and limit % _MB == 0 else f"{limit} 字节"


class BodyTooLarge(HTTPException):
    """请求体超过了上限（limit 是那个上限，字节）"""

    def __init__(self, limit: int):
        super().__init__(status_code=413, detail=f"请求体过大（上限 {describe_limit(limit)}）")
        self.limit = limit


def _declared_length(scope: Scope) -> int | None:
    for name, value in scope.get("headers") or []:
        if name == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None
    return None


class BodySizeLimit:
    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        declared = _declared_length(scope)
        received = 0

        async def limited_receive() -> Message:
            nonlocal received
            if declared is not None and declared > self.max_bytes:
                raise BodyTooLarge(self.max_bytes)
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b"") or b"")
                if received > self.max_bytes:
                    raise BodyTooLarge(self.max_bytes)
            return message

        await self.app(scope, limited_receive, send)
