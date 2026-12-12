"""请求体大小上限（core/body_limit.py）：读的时候数着字节数，超了就不再往下读，回 413。

应用里对请求体做判断的只有上传接口的大小上限，而表单解析在路由之前就把整个请求体收下了
（审计 SEC-10）：内存和磁盘都可以被一个大请求打满。这里用一个小上限把「超了立刻停」钉住。
"""
import asyncio
import json
from contextlib import asynccontextmanager

from fastapi import FastAPI, File, Request, UploadFile
from fastapi.testclient import TestClient

from app.core.body_limit import BodySizeLimit, describe_limit

MB = 1024 * 1024
LIMIT = 2500
TOO_BIG = {"detail": "请求体过大（上限 2500 字节）"}


def _limited_app(seen):
    """带上限的最小应用：/upload 走 multipart 表单解析，/echo 走 JSON 解析"""
    app = FastAPI()
    app.add_middleware(BodySizeLimit, max_bytes=LIMIT)

    @app.post("/upload")
    async def upload(file: UploadFile = File(...)):
        seen.append("路由执行了")
        return {"size": len(await file.read())}

    @app.post("/echo")
    async def echo(data: dict):
        seen.append("路由执行了")
        return data

    @app.get("/ping")
    async def ping():
        return {"ok": True}

    return TestClient(app)


class TestBodySizeLimit:
    def test_an_oversized_upload_is_stopped_while_the_form_is_being_parsed(self):
        """真实场景：multipart 表单还没解析完就被拦下，路由根本不会执行。
        FastAPI 在解析请求体外面包了一层「其它异常一律回 400」，所以超限必须是 HTTPException"""
        seen = []
        client = _limited_app(seen)

        response = client.post("/upload", files={"file": ("a.bin", b"x" * 3000, "application/octet-stream")})

        assert (response.status_code, response.json()) == (413, TOO_BIG)
        assert seen == []

    def test_an_oversized_json_body_is_refused_too(self):
        seen = []
        client = _limited_app(seen)

        response = client.post("/echo", json={"payload": "x" * 3000})

        assert (response.status_code, response.json()) == (413, TOO_BIG)
        assert seen == []

    def test_a_body_exactly_at_the_limit_goes_through(self):
        seen = []
        client = _limited_app(seen)

        response = client.post("/upload", files={"file": ("a.bin", b"x" * (LIMIT - 227), "application/octet-stream")})

        assert response.status_code == 200, response.text
        assert response.json()["size"] == LIMIT - 227

    def test_small_bodies_are_untouched(self):
        seen = []
        client = _limited_app(seen)

        uploaded = client.post("/upload", files={"file": ("a.bin", b"hello", "application/octet-stream")})
        echoed = client.post("/echo", json={"a": 1})
        pinged = client.get("/ping")

        assert (uploaded.status_code, uploaded.json()) == (200, {"size": 5})
        assert (echoed.status_code, echoed.json()) == (200, {"a": 1})
        assert pinged.json() == {"ok": True}

    def test_lifespan_is_not_subject_to_the_limit(self):
        started = []

        @asynccontextmanager
        async def lifespan(_app):
            started.append(True)
            yield

        app = FastAPI(lifespan=lifespan)
        app.add_middleware(BodySizeLimit, max_bytes=LIMIT)
        with TestClient(app) as client:
            assert started == [True]
            assert client.get("/").status_code == 404


class TestItStopsReading:
    """「超了就不再读」：TestClient 把请求体整块交给应用，看不出来了。这里直接在 ASGI 层
    一块一块地喂，数应用取走了几块"""

    @staticmethod
    def _post(chunks, headers=()):
        pending = [{"type": "http.request", "body": chunk, "more_body": index < len(chunks) - 1}
                   for index, chunk in enumerate(chunks)]
        taken = []
        read = []

        async def receive():
            taken.append(len(pending[0]["body"]))
            return pending.pop(0)

        app = FastAPI()

        @app.post("/sink")
        async def sink(request: Request):
            total = 0
            try:
                async for chunk in request.stream():
                    total += len(chunk)
            finally:
                read.append(total)
            return {"received": total}

        app.add_middleware(BodySizeLimit, max_bytes=LIMIT)
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
                 "scheme": "http", "path": "/sink", "raw_path": b"/sink", "query_string": b"",
                 "root_path": "", "headers": list(headers), "client": ("test", 123), "server": ("test", 80)}
        sent = []

        async def send(message):
            sent.append(message)

        asyncio.run(app(scope, receive, send))
        return {"taken": len(taken), "read": read, "sent": sent}

    def test_a_body_over_the_limit_is_cut_off_as_soon_as_it_crosses_it(self):
        """第 3 块交给应用时就发现超了：后面 7 块没再要（不限的话应用会读到 10000）"""
        outcome = self._post([b"x" * 1000] * 10)

        assert (outcome["sent"][0]["status"], _body(outcome)) == (413, TOO_BIG)
        assert (outcome["taken"], outcome["read"]) == (3, [2000])

    def test_a_declared_length_over_the_limit_is_refused_without_reading_the_body(self):
        outcome = self._post([b"x" * 1000] * 10, headers=[(b"content-length", b"10000")])

        assert (outcome["sent"][0]["status"], _body(outcome)) == (413, TOO_BIG)
        assert (outcome["taken"], outcome["read"]) == (0, [0])

    def test_a_body_exactly_at_the_limit_is_read_to_the_end(self):
        outcome = self._post([b"x" * 500] * 5)

        assert (outcome["sent"][0]["status"], _body(outcome)) == (200, {"received": 2500})
        assert (outcome["taken"], outcome["read"]) == (5, [2500])


def _body(outcome):
    return json.loads(outcome["sent"][1]["body"])


class TestDescribeLimit:
    def test_whole_megabytes_and_raw_bytes(self):
        assert describe_limit(51 * MB) == "51MB"
        assert describe_limit(2500) == "2500 字节"


class TestTheRealApp:
    def test_bodies_are_capped_at_the_file_limit_plus_the_multipart_overhead(self):
        """真实应用：上限 = 单个文件的上限 + 1MB 的表单开销"""
        from app.core.settings import settings
        from app.main import app

        (middleware,) = [item for item in app.user_middleware if item.cls is BodySizeLimit]

        assert middleware.kwargs["max_bytes"] == (settings.max_upload_size_mb + 1) * MB

    def test_an_oversized_body_gets_413_through_the_whole_middleware_stack(self, app_client, monkeypatch):
        """真实应用里叠着好几个中间件，行为要在真实的栈上验：BodySizeLimit 被套在
        BaseHTTPMiddleware 外面时，超限异常穿过它的任务组会被包成 ExceptionGroup，
        FastAPI 只当是「解析请求体出错」回 400，提示是一句英文"""
        app_client.client.get("/api/nothing-here")      # 让中间件栈先建起来（不碰数据库）
        stack = app_client.app.middleware_stack
        while stack is not None and not isinstance(stack, BodySizeLimit):
            stack = getattr(stack, "app", None)
        assert isinstance(stack, BodySizeLimit)
        monkeypatch.setattr(stack, "max_bytes", LIMIT)

        response = app_client.client.post("/api/auth/login", json={"username": "alice", "password": "x" * 3000})

        assert (response.status_code, response.json()) == (413, {"detail": "请求体过大（上限 2500 字节）"})
