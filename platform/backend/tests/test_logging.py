"""日志基础设施（core/logging.py）：脱敏、格式、请求 ID 中间件。

对应审计 REL-03：此前平台包里 print 60 处、logging 0 处，线上排障无据可查；
凭证一旦进了日志又成了新的泄露面，所以脱敏和「开始记日志」必须同时到位。
"""
import json
import logging

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.core import logging as app_logging
from app.core.logging import (
    JsonFormatter,
    RequestContextFilter,
    RequestContextMiddleware,
    TextFormatter,
    current_request_id,
    redact,
    setup_logging,
)


@pytest.fixture()
def restore_root_logger():
    """setup_logging 会接管根 logger：测完还原，不影响 pytest 自己的日志捕获。"""
    root = logging.getLogger()
    saved = (list(root.handlers), root.level, logging.getLogger("uvicorn.access").propagate,
             logging.getLogger("utils.http_client").level)
    yield
    for handler in list(root.handlers):
        root.removeHandler(handler)
    for handler, level, access_propagate, traffic_level in [saved]:
        for h in handler:
            root.addHandler(h)
        root.setLevel(level)
        logging.getLogger("uvicorn.access").propagate = access_propagate
        logging.getLogger("utils.http_client").setLevel(traffic_level)


class TestRedact:
    @pytest.mark.parametrize("raw, expected", [
        ('{"password": "p@ss w0rd", "user": "bob"}', '{"password": "***", "user": "bob"}'),
        ("db_password=hunter2", "db_password=***"),
        ("Authorization: Bearer abcdef123456", "Authorization: Bearer ***"),
        (" Cookie: session=abc123", " Cookie: ***"),
        ("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abcd-123&x=1",
         "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=***&x=1"),
        ("login_body={'username': 'u', 'password': 'x'}", "login_body={'username': 'u', 'password': '***'}"),
        ("private_key='-----BEGIN PRIVATE KEY-----'", "private_key='***'"),
        ("用例「下单」执行完成：通过 3，失败 0", "用例「下单」执行完成：通过 3，失败 0"),
        ('[{"key": "bl_no", "value": "ABC123"}]', '[{"key": "bl_no", "value": "ABC123"}]'),
    ])
    def test_credentials_are_masked_and_ordinary_text_is_untouched(self, raw, expected):
        assert redact(raw) == expected

    def test_private_key_block_is_masked(self):
        raw = "cert:\n-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKC\n-----END RSA PRIVATE KEY-----\n"
        assert "MIIEowIBAAKC" not in redact(raw)

    def test_multiline_json_body(self):
        raw = '{\n  "username": "tester",\n  "password": "S3cret!",\n  "token_path": "$.data.token"\n}'
        assert redact(raw) == '{\n  "username": "tester",\n  "password": "***",\n  "token_path": "***"\n}'


class TestRequestContextFilter:
    def test_adds_request_id_from_the_context(self):
        token = app_logging._request_id_var.set("req-42")
        try:
            record = logging.LogRecord("app.x", logging.INFO, __file__, 1, "hello %s", ("world",), None)
            assert RequestContextFilter().filter(record) is True
            assert record.request_id == "req-42"
        finally:
            app_logging._request_id_var.reset(token)

    def test_dash_when_outside_a_request(self):
        record = logging.LogRecord("app.x", logging.INFO, __file__, 1, "hello", None, None)
        RequestContextFilter().filter(record)
        assert record.request_id == "-"

    def test_message_arguments_are_redacted_before_formatting(self):
        record = logging.LogRecord("app.x", logging.INFO, __file__, 1, "login %s", ({"password": "x"},), None)
        RequestContextFilter().filter(record)
        assert TextFormatter().format(record).endswith("login {'password': '***'}")

    def test_traceback_is_redacted(self):
        try:
            raise ValueError("bad password=hunter2")
        except ValueError:
            import sys
            record = logging.LogRecord("app.x", logging.ERROR, __file__, 1, "boom", None, sys.exc_info())
        out = TextFormatter().format(record)
        assert "hunter2" not in out and "password=***" in out


class TestFormatters:
    def _record(self):
        record = logging.LogRecord("app.services.scheduler", logging.WARNING, __file__, 1, "job %s skipped", ("7",), None)
        record.request_id = "req-7"
        return record

    def test_text_format_has_level_request_id_logger_and_message(self):
        line = TextFormatter().format(self._record())
        assert "WARNING" in line and "[req-7]" in line and "app.services.scheduler" in line and line.endswith("job 7 skipped")

    def test_json_format_is_one_parseable_object(self):
        payload = json.loads(JsonFormatter().format(self._record()))
        assert payload["level"] == "WARNING"
        assert payload["request_id"] == "req-7"
        assert payload["logger"] == "app.services.scheduler"
        assert payload["message"] == "job 7 skipped"
        assert payload["ts"].endswith("+00:00")

    def test_json_format_carries_the_exception(self):
        try:
            raise RuntimeError("x=1")
        except RuntimeError:
            import sys
            record = logging.LogRecord("app.x", logging.ERROR, __file__, 1, "boom", None, sys.exc_info())
        assert "RuntimeError: x=1" in json.loads(JsonFormatter().format(record))["exception"]


class TestSetupLogging:
    def test_one_stdout_handler_on_the_root_logger(self, restore_root_logger):
        setup_logging(log_format="json", level="debug")
        setup_logging(log_format="json", level="debug")  # 幂等：不叠加
        root = logging.getLogger()
        assert len(root.handlers) == 1
        assert root.handlers[0].stream is app_logging.sys.stdout
        assert isinstance(root.handlers[0].formatter, JsonFormatter)
        assert root.level == logging.DEBUG
        assert isinstance(root.handlers[0].filters[0], RequestContextFilter)

    def test_uvicorn_access_log_is_replaced_by_our_own(self, restore_root_logger):
        setup_logging()
        assert logging.getLogger("uvicorn.access").handlers == []
        assert logging.getLogger("uvicorn.access").propagate is False

    @pytest.mark.parametrize("traffic, expected", [(False, logging.WARNING), (True, logging.DEBUG)])
    def test_outbound_http_traffic_is_off_by_default(self, restore_root_logger, traffic, expected):
        """出站请求 / 响应体可能含业务数据：默认不记，打开后才记"""
        setup_logging(log_http_traffic=traffic)
        assert logging.getLogger("utils.http_client").level == expected


def _api() -> TestClient:
    api = FastAPI()
    api.add_middleware(RequestContextMiddleware)

    @api.get("/api/ping")
    def ping(request: Request):
        return {"request_id": request.state.request_id, "in_context": current_request_id()}

    @api.get("/api/boom")
    def boom():
        raise RuntimeError("unexpected")

    return TestClient(api, raise_server_exceptions=False)


class TestRequestContextMiddleware:
    def test_generates_an_id_and_exposes_it_everywhere(self):
        response = _api().get("/api/ping")
        request_id = response.headers["x-request-id"]
        assert 8 <= len(request_id) <= 64 and " " not in request_id
        assert response.json() == {"request_id": request_id, "in_context": request_id}

    def test_upstream_id_is_reused(self):
        response = _api().get("/api/ping", headers={"X-Request-ID": "edge-7f3a"})
        assert response.headers["x-request-id"] == "edge-7f3a"
        assert response.json()["request_id"] == "edge-7f3a"

    @pytest.mark.parametrize("bad", ["has space", "x" * 65, "a;b", "req/id", ""])
    def test_unusable_upstream_id_is_replaced(self, bad):
        response = _api().get("/api/ping", headers={"X-Request-ID": bad})
        assert response.headers["x-request-id"] != bad

    def test_each_request_gets_its_own_id(self):
        client = _api()
        assert client.get("/api/ping").headers["x-request-id"] != client.get("/api/ping").headers["x-request-id"]

    def test_access_log_line_carries_method_path_status_and_request_id(self, caplog):
        caplog.handler.addFilter(RequestContextFilter())
        with caplog.at_level(logging.INFO, logger="app.access"):
            response = _api().get("/api/ping")
        line = next(r for r in caplog.records if r.name == "app.access")
        assert line.request_id == response.headers["x-request-id"]
        assert "GET /api/ping -> 200" in line.getMessage()

    def test_unhandled_exception_is_logged_as_500(self, caplog):
        """异常一路抛到最外层：访问日志照记（状态 500）。兜底的 500 响应由 Starlette 最外层的
        ServerErrorMiddleware 直接发出，不经过本中间件——所以带请求 ID 的 500 响应由
        main.py 的全局异常处理器负责（见 tests/test_error_handlers.py）。"""
        with caplog.at_level(logging.INFO, logger="app.access"):
            response = _api().get("/api/boom")
        assert response.status_code == 500
        assert any("GET /api/boom -> 500" in r.getMessage() for r in caplog.records if r.name == "app.access")

    def test_health_checks_do_not_spam_the_log(self, caplog):
        api = FastAPI()
        api.add_middleware(RequestContextMiddleware)

        @api.get("/api/health")
        def health():
            return {"status": "ok"}

        with caplog.at_level(logging.INFO, logger="app.access"):
            TestClient(api).get("/api/health")
        assert [r for r in caplog.records if r.name == "app.access"] == []


class TestEndToEndThroughTheRealStack:
    """真实栈：中间件 → 异常处理器 → 日志出口。凭证在任何一条路径上都不能落盘。"""

    def test_logged_request_reaches_stdout_json_with_its_request_id(self, restore_root_logger, capsys):
        setup_logging(log_format="json", level="INFO")
        client = _api()
        response = client.get("/api/ping", headers={"X-Request-ID": "corr-1"})
        lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        access = next(entry for entry in lines if entry["logger"] == "app.access")
        assert access["request_id"] == "corr-1" == response.headers["x-request-id"]
        assert access["message"].startswith("GET /api/ping -> 200")
