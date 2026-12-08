"""基础安全响应头（安全审计 S13 的回归测试）。

不使用 TestClient（starlette 1.10 起 TestClient 依赖 httpx2，它不在后端依赖里）：
- 注册：应用的用户中间件列表里挂着 add_security_headers
- 行为：直接调用中间件函数，检查响应头
"""
import asyncio
from types import SimpleNamespace

from fastapi.responses import JSONResponse

from app.main import add_security_headers, app


def _invoke(call_next):
    request = SimpleNamespace(url=SimpleNamespace(path="/api/projects"), headers={})
    return asyncio.run(add_security_headers(request, call_next))


def test_middleware_is_registered_on_the_app():
    assert any(
        getattr(m, "kwargs", {}).get("dispatch") is add_security_headers
        for m in app.user_middleware
    )


def test_security_headers_added_to_responses():
    async def call_next(request):
        return JSONResponse({"ok": True})

    resp = _invoke(call_next)
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["x-frame-options"] == "DENY"
    assert resp.headers["referrer-policy"] == "same-origin"
    # 业务响应体原样透传
    assert resp.body == b'{"ok":true}'


def test_headers_set_downstream_are_not_overridden():
    async def call_next(request):
        return JSONResponse({"ok": True}, headers={"X-Frame-Options": "SAMEORIGIN"})

    resp = _invoke(call_next)
    assert resp.headers["x-frame-options"] == "SAMEORIGIN"
    assert resp.headers["x-content-type-options"] == "nosniff"
