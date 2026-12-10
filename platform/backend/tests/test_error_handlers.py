"""全局错误处理器（core/errors.py）。

对应审计 REL-14（错误模型不统一、没有错误码）、REL-15（内部异常原文写进响应）。
走真实 ASGI 栈（TestClient），确认用户看到的是什么、日志里记了什么。
"""
import logging
import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlalchemy.exc import DataError, IntegrityError, OperationalError

from app.core.errors import (
    AppError,
    ResourceInUseError,
    classify_data_error,
    classify_integrity_error,
    register_error_handlers,
)
from app.core.logging import RequestContextFilter, RequestContextMiddleware, TextFormatter


class _NotFound(AppError):
    status_code = 404
    code = "not_found"


class _Payload(BaseModel):
    name: str
    count: int


def _db_error(cls, message):
    return cls("INSERT INTO environments (db_config) VALUES (%s)", {"db_config": "password=hunter2"},
               Exception(message))


def _client() -> TestClient:
    api = FastAPI()
    api.add_middleware(RequestContextMiddleware)
    register_error_handlers(api)

    @api.post("/api/validate")
    def validate(body: _Payload):
        return {"ok": True}

    @api.get("/api/in-use")
    def in_use():
        raise ResourceInUseError("项目「A」被其它项目的用例引用")

    @api.get("/api/bad-request")
    def bad_request():
        raise AppError("名字不能为空")

    @api.get("/api/with-details")
    def with_details():
        raise AppError("有 2 个成员不可执行", details=[{"member": "提单"}, {"member": "核销"}])

    @api.get("/api/missing")
    def missing():
        raise _NotFound("用例不存在")

    @api.get("/api/mysql-foreign-key")
    def mysql_foreign_key():
        raise _db_error(IntegrityError, "(1451, 'Cannot delete or update a parent row: a foreign key constraint fails')")

    @api.get("/api/mysql-missing-parent")
    def mysql_missing_parent():
        raise _db_error(IntegrityError, "(1452, 'Cannot add or update a child row: a foreign key constraint fails (`fin`.`apis`, CONSTRAINT `apis_ibfk_1`)')")

    @api.get("/api/ok")
    def ok():
        return {"ok": True}

    @api.get("/api/mysql-unique")
    def mysql_unique():
        raise _db_error(IntegrityError, "(1062, \"Duplicate entry 'order_create' for key 'uniq_code'\")")

    @api.get("/api/sqlite-foreign-key")
    def sqlite_foreign_key():
        raise IntegrityError("DELETE FROM projects WHERE id = 1", {}, sqlite3.IntegrityError("FOREIGN KEY constraint failed"))

    @api.get("/api/other-integrity")
    def other_integrity():
        raise _db_error(IntegrityError, "something else went wrong")

    @api.get("/api/mysql-too-long")
    def mysql_too_long():
        raise _db_error(DataError, "(1406, \"Data too long for column 'name' at row 1\")")

    @api.get("/api/mysql-out-of-range")
    def mysql_out_of_range():
        raise _db_error(DataError, "(1264, \"Out of range value for column 'timeout' at row 1\")")

    @api.get("/api/mysql-not-a-number")
    def mysql_not_a_number():
        raise _db_error(DataError, "(1366, \"Incorrect integer value: 'hunter2' for column 'port' at row 1\")")

    @api.get("/api/mysql-truncated")
    def mysql_truncated():
        raise _db_error(DataError, "(1367, \"Illegal value for type 'hunter2' when processing function 'point'\")")

    @api.get("/api/other-data-error")
    def other_data_error():
        raise _db_error(DataError, "(1230, \"Field 'sort_order' doesn't have a default value\")")

    @api.get("/api/db-down")
    def db_down():
        raise _db_error(OperationalError, "(2013, 'Lost connection to MySQL server during query')")

    @api.get("/api/boom")
    def boom():
        raise RuntimeError("pymysql err: password=hunter2 SELECT * FROM users")

    return TestClient(api, raise_server_exceptions=False)


class TestShapeAndCodes:
    def test_validation_error_stays_a_chinese_sentence_and_gets_a_code(self):
        response = _client().post("/api/validate", json={"name": "x", "count": "many"})
        assert response.status_code == 422
        body = response.json()
        assert body["code"] == "validation_error"
        assert body["detail"] == "count: Input should be a valid integer, unable to parse string as an integer"

    def test_business_error_is_its_status_and_message(self):
        response = _client().get("/api/bad-request")
        assert response.status_code == 400
        assert response.json() == {"code": "bad_request", "detail": "名字不能为空"}

    def test_subclasses_carry_their_own_status_and_code(self):
        response = _client().get("/api/missing")
        assert response.status_code == 404
        assert response.json() == {"code": "not_found", "detail": "用例不存在"}

    def test_resource_in_use_is_409_with_the_referrer_named(self):
        response = _client().get("/api/in-use")
        assert response.status_code == 409
        assert response.json() == {"code": "resource_in_use", "detail": "项目「A」被其它项目的用例引用"}

    def test_optional_details_are_included(self):
        body = _client().get("/api/with-details").json()
        assert body["detail"] == "有 2 个成员不可执行"
        assert body["details"] == [{"member": "提单"}, {"member": "核销"}]

    def test_detail_is_a_string_so_the_existing_frontend_keeps_working(self):
        """前端拦截器只读 detail 字符串：这里锁住「它永远是一句话，不是数组、不是对象」"""
        for path in ("/api/validate", "/api/in-use", "/api/missing", "/api/mysql-foreign-key", "/api/boom"):
            response = _client().post(path) if path == "/api/validate" else _client().get(path)
            assert isinstance(response.json()["detail"], str), path


class TestDatabaseConstraintErrors:
    @pytest.mark.parametrize("path, code", [
        ("/api/mysql-foreign-key", "data_conflict"),
        ("/api/mysql-missing-parent", "referenced_not_found"),
        ("/api/mysql-unique", "duplicate"),
        ("/api/sqlite-foreign-key", "data_conflict"),
    ])
    def test_constraint_conflicts_become_409_with_a_plain_explanation(self, path, code):
        response = _client().get(path)
        assert response.status_code == 409
        body = response.json()
        assert body["code"] == code
        assert "hunter2" not in body["detail"] and "INSERT" not in body["detail"]

    def test_a_missing_parent_is_not_explained_as_being_referenced(self):
        """1452 是「引用的父对象不存在」——最常见的成因是项目 / 分组 / 分类的 id 不对，
        按老办法一律回「数据被其它数据引用」会把人引去查根本不存在的引用方"""
        detail = _client().get("/api/mysql-missing-parent").json()["detail"]
        assert "被其它数据引用" not in detail and "不存在" in detail

    @pytest.mark.parametrize("path", ["/api/other-integrity", "/api/db-down", "/api/other-data-error"])
    def test_other_database_errors_are_not_disguised_as_conflicts(self, path):
        """不是约束冲突的数据库错误（连接断开、其它完整性问题）不能说成「数据被引用」——那是 500"""
        response = _client().get(path)
        assert response.status_code == 500
        assert response.json()["code"] == "internal_error"


class TestDataValueErrors:
    """值放不进列（MySQL 严格模式）。驱动把这几类归为 DataError，不是 IntegrityError——
    此前没有处理器接，一律 500「服务器内部错误」"""

    @pytest.mark.parametrize("path, code, detail", [
        ("/api/mysql-too-long", "value_too_long", "「name」太长了，超过允许的长度，请缩短后重试"),
        ("/api/mysql-out-of-range", "value_out_of_range",
         "「timeout」的值不对：超出了允许的范围，或不是它要求的格式，请检查后重试"),
        ("/api/mysql-not-a-number", "value_out_of_range",
         "「port」的值不对：超出了允许的范围，或不是它要求的格式，请检查后重试"),
    ])
    def test_a_value_that_does_not_fit_its_column_is_400_and_names_the_column(self, path, code, detail):
        response = _client().get(path)

        assert response.status_code == 400
        assert response.json() == {"code": code, "detail": detail}

    def test_a_value_error_without_a_column_name_stays_generic_and_quotes_nothing(self):
        """报文里没有列名（「Illegal value for type …」）就说不清是哪一列；报文里夹带的值不回传"""
        response = _client().get("/api/mysql-truncated")

        assert response.status_code == 400
        assert response.json() == {
            "code": "value_out_of_range", "detail": "有字段的值不对：超出了允许的范围，或不是它要求的格式，请检查后重试"}
        assert "hunter2" not in response.text

    @pytest.mark.parametrize("message, expected", [
        ("(1451, 'Cannot delete or update a parent row: a foreign key constraint fails')", "data_conflict"),
        ("(1452, 'Cannot add or update a child row: a foreign key constraint fails')", "referenced_not_found"),
        ("(3819, 'Check constraint is violated.')", "data_conflict"),
        # 非空约束是请求数据的问题（必填列传了空值），不是服务器内部错误
        ("(1048, \"Column 'name' cannot be null\")", "null_not_allowed"),
        ("NOT NULL constraint failed: api_definitions.name", "null_not_allowed"),
        # 错误号只在驱动报错的开头形态「(号,」里才算数：值里恰好出现的数字会被当成错误号
        ("(1062, \"Duplicate entry 'ORDER_1452' for key 'apis.code'\")", "duplicate"),
        ("(1062, \"Duplicate entry '11451' for key 'users.username'\")", "duplicate"),
        ("", None),
    ])
    def test_classification(self, message, expected):
        outcome = classify_integrity_error(Exception(message))
        assert (outcome[1] if outcome else None) == expected

    @pytest.mark.parametrize("message, expected", [
        ("(1406, \"Data too long for column 'description' at row 1\")", "value_too_long"),
        ("(1406, \"Data too long for column 'x' at row 1\")", "value_too_long"),
        ("(1265, \"Data truncated for column 'enabled' at row 1\")", "value_out_of_range"),
        ("(1367, \"Illegal value for type when processing function 'point' of table 't'\")", "value_out_of_range"),
        ("(1263, \"Column 'name' cannot be null\")", "null_not_allowed"),
        # 认不出的 DataError 不是「值不对」：照旧是 500
        ("(1230, \"Field 'x' doesn't have a default value\")", None),
        ("(1171, \"Primary key can't be NULL\")", None),
        ("", None),
        # 错误号只在开头的形态「(号,」里才算数：值里恰好出现的「(1406,」不会被当成错误号
        ("(1366, \"Incorrect integer value: '(1406,' for column 'sort_order' at row 1\")", "value_out_of_range"),
        ("(1292, \"Truncated incorrect DOUBLE value: '(1406, blah'\")", None),
        ("(1406x, \"nothing here\" )", None),
        # 整个异常对象转成字符串时前面带一层驱动的类名
        ("(pymysql.err.DataError) (1406, \"Data too long for column 'name' at row 1\")", "value_too_long"),
    ])
    def test_classification_of_value_errors(self, message, expected):
        outcome = classify_data_error(Exception(message))
        assert (outcome[1] if outcome else None) == expected


class TestRequestIdHeader:
    @pytest.mark.parametrize("path", ["/api/ok", "/api/bad-request", "/api/in-use", "/api/missing",
                                      "/api/mysql-foreign-key", "/api/mysql-too-long", "/api/other-data-error",
                                      "/api/boom"])
    def test_every_response_carries_exactly_one(self, path):
        """中间件会补这个头，异常处理器兜底的 500 也自己带一个（那份响应不经过中间件）。
        两个地方都往列表里追加的话，422 / 409 之类的响应头里会出现两个相同的值"""
        response = _client().get(path)
        assert response.headers.get_list("x-request-id") == [response.headers["x-request-id"]]


class TestUnhandledExceptions:
    def test_user_sees_a_generic_message_with_the_request_id(self):
        response = _client().get("/api/boom")
        assert response.status_code == 500
        body = response.json()
        assert body["code"] == "internal_error"
        assert response.headers["x-request-id"] in body["detail"]
        # 堆栈、SQL、参数一律不回传
        for secret in ("pymysql", "hunter2", "SELECT", "Traceback", "RuntimeError"):
            assert secret not in response.text

    def test_upstream_request_id_is_echoed_on_the_error_response(self):
        response = _client().get("/api/boom", headers={"X-Request-ID": "edge-9"})
        assert response.headers["x-request-id"] == "edge-9"
        assert "edge-9" in response.json()["detail"]

    def test_server_log_has_the_redacted_traceback_with_the_request_id(self, caplog):
        """排障要的是完整堆栈：记在服务端日志里、带请求 ID；异常信息里夹带的凭证照样脱敏"""
        caplog.handler.addFilter(RequestContextFilter())  # 线上根 logger 的 handler 就是这样挂的
        with caplog.at_level(logging.ERROR, logger="app.core.errors"):
            _client().get("/api/boom", headers={"X-Request-ID": "corr-5"})
        record = next(r for r in caplog.records if r.name == "app.core.errors")
        assert "corr-5" in record.getMessage() and record.exc_info is not None
        formatted = TextFormatter().format(record)
        assert "Traceback (most recent call last)" in formatted and "RuntimeError: pymysql err" in formatted
        assert "hunter2" not in formatted and "password=***" in formatted

    def test_constraint_conflicts_are_logged_as_warnings_not_errors(self, caplog):
        with caplog.at_level(logging.INFO, logger="app.core.errors"):
            _client().get("/api/mysql-foreign-key")
        records = [r for r in caplog.records if r.name == "app.core.errors"]
        assert [r.levelno for r in records] == [logging.WARNING]


class TestRealApp:
    def test_handlers_are_registered_on_the_real_app(self):
        from fastapi.exceptions import RequestValidationError
        from sqlalchemy.exc import IntegrityError

        from app.main import app

        assert app.exception_handlers[RequestValidationError] is not None
        assert app.exception_handlers[AppError] is not None
        assert app.exception_handlers[IntegrityError] is not None
        assert app.exception_handlers[Exception] is not None

    def test_unknown_route_and_unauthenticated_request_carry_a_request_id(self):
        from app.main import app

        client = TestClient(app)  # 不用 with：不触发 startup（会去连真实的库）
        response = client.get("/api/auth/me")
        assert response.status_code == 401
        assert response.headers["x-request-id"]
        assert client.get("/api/does-not-exist").headers["x-request-id"]
