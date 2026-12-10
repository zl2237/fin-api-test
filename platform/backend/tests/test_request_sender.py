"""共享请求发送器单测（debug_api 与 DagExecutor 复用同一实现）。

已知事实独立复述自两处现有平行实现（dag_executor._send_request / apis.debug_api）：
- GET → client.get(path, params=body)
- POST 无文件 → client.post(path, json=body)
- POST 含文件 → multipart：Content-Type 头剥离/恢复、form_data 取 dict
- 异常四分类：HttpStatusError(status) / BusinessError(200+code) / Auth|Timeout|JsonParse(0) / 其他(0)
- multipart 文件句柄用后关闭
"""
from types import SimpleNamespace

import json

import pytest
from app.core.exceptions import (
    AuthError,
    BusinessError,
    CipherError,
    HttpStatusError,
    HttpTimeoutError,
    JsonParseError,
)

from app.services.request_sender import send_request


class StubClient:
    def __init__(self, resp=None, exc=None):
        self.headers = {"Content-Type": "application/json", "X-Token": "t"}
        self._resp = resp if resp is not None else {"code": 200}
        self._exc = exc
        self.calls = []

    def get(self, path, params=None, timeout=None):
        self.calls.append(("get", path, params, timeout))
        if self._exc:
            raise self._exc
        return self._resp

    def post(self, path, json=None, timeout=None):
        self.calls.append(("post", path, json, timeout))
        if self._exc:
            raise self._exc
        return self._resp

    def post_form(self, path, data=None, timeout=None):
        self.calls.append(("post_form", path, data, timeout))
        if self._exc:
            raise self._exc
        return self._resp

    def post_multipart(self, path, data=None, files=None, timeout=None):
        self.calls.append(("multipart", path, data, [f[0] for f in files], timeout))
        if self._exc:
            raise self._exc
        return self._resp


def _api(method="POST"):
    return SimpleNamespace(method=method, path="/order")


class TestSendRequestDispatch:
    def test_get_uses_params(self):
        c = StubClient(resp={"ok": 1})
        code, data, err = send_request(None, c, _api("GET"), {"a": 1}, timeout=7)
        assert (code, err) == (200, None)
        assert data == {"ok": 1}
        assert c.calls[0][0] == "get"
        assert c.calls[0][2] == {"a": 1}

    def test_get_array_body_takes_first_dict_as_params(self):
        """数组请求体 GET：params 取首元素，避免 list 传 requests.params 触发解包异常"""
        c = StubClient(resp={"ok": 1})
        code, _, err = send_request(None, c, _api("GET"), [{"a": 1, "b": 2}], timeout=7)
        assert (code, err) == (200, None)
        assert c.calls[0][2] == {"a": 1, "b": 2}

    def test_post_uses_json(self):
        c = StubClient()
        code, data, err = send_request(None, c, _api("POST"), {"a": 1}, timeout=7)
        assert code == 200 and err is None
        assert c.calls[0][0] == "post"

    def test_multipart_strips_and_restores_content_type(self, tmp_path, monkeypatch):
        """含文件字段 → multipart 通道：Content-Type 剥离/恢复、form_data 直传 dict"""
        physical = tmp_path / "upload.bin"
        physical.write_bytes(b"file-content")
        import app.services.request_sender as rs
        monkeypatch.setattr(rs, "resolve_physical_path", lambda p: physical)

        class _Db:
            def query(self, *_a):
                class _Q:
                    def filter(self, *a):
                        return self

                    def first(self):
                        return SimpleNamespace(storage_path="files/ab/abc", name="f.bin", content_type="application/octet-stream")

                return _Q()

        c = StubClient()
        code, data, err = send_request(_Db(), c, _api("POST"), {"k": "v"}, file_fields=[("file1", "3")], timeout=7)
        assert code == 200 and err is None
        kind, _, form, field_names, _ = c.calls[0]
        assert kind == "multipart"
        assert field_names == ["file1"]
        assert form == {"k": "v"}
        # 请求后 Content-Type 恢复
        assert c.headers["Content-Type"] == "application/json"

    def test_multipart_list_body_takes_first_dict(self, tmp_path, monkeypatch):
        """数组请求体时 form_data 取首元素（文件存在的 multipart 场景）"""
        physical = tmp_path / "upload.bin"
        physical.write_bytes(b"file-content")
        import app.services.request_sender as rs
        monkeypatch.setattr(rs, "resolve_physical_path", lambda p: physical)

        class _Db:
            def query(self, *_a):
                class _Q:
                    def filter(self, *a):
                        return self

                    def first(self):
                        return SimpleNamespace(storage_path="files/ab/abc", name="f.bin", content_type="application/octet-stream")

                return _Q()

        c = StubClient()
        code, _, err = send_request(_Db(), c, _api("POST"), [{"a": 1}, {"b": 2}], file_fields=[("file1", "3")])
        assert code == 200 and err is None
        kind, _, form, field_names, _ = c.calls[0]
        assert kind == "multipart"
        assert form == {"a": 1}

    def test_multipart_file_not_in_db_fails_step(self):
        """file 字段值非空但文件中心无记录 → 步骤失败并给出明确原因，
        不再静默跳过退回 json 通道（file 字段无声消失的根源，见执行记录 614）"""
        c = StubClient()

        class _Db:
            def query(self, *_a):
                class _Q:
                    def filter(self, *a):
                        return self

                    def first(self):
                        return None

                return _Q()

        code, data, err = send_request(_Db(), c, _api("POST"), [{"a": 1}], file_fields=[("file1", "9")])
        assert code == 0
        assert "file1" in err and "不存在" in err
        assert c.calls == []  # 未发出任何请求

    def test_multipart_physical_file_missing_fails_step(self, tmp_path, monkeypatch):
        """文件中心有记录但物理文件不在本机磁盘（多机部署目录不共享）→ 步骤失败
        并提示原因（执行记录 614 实际根因：上传发生在另一台机器）"""
        import app.services.request_sender as rs
        monkeypatch.setattr(rs, "resolve_physical_path", lambda p: tmp_path / "gone.bin")

        class _Db:
            def query(self, *_a):
                class _Q:
                    def filter(self, *a):
                        return self

                    def first(self):
                        return SimpleNamespace(storage_path="files/da/da5f", name="报关单.pdf",
                                               content_type="application/pdf")

                return _Q()

        c = StubClient()
        code, _, err = send_request(_Db(), c, _api("POST"), {"order_id": "1"}, file_fields=[("file", "13")])
        assert code == 0
        assert "物理文件丢失" in err and "file" in err
        assert c.calls == []

    def test_multipart_bad_file_id_fails_step(self):
        """file 字段值非数字 → 步骤失败（值非空即视为必须带上文件）"""
        c = StubClient()
        code, _, err = send_request(None, c, _api("POST"), {"a": 1}, file_fields=[("file1", "abc")])
        assert code == 0
        assert "ID 非法" in err
        assert c.calls == []

    def test_multipart_file_content_is_bytes_for_retry_safety(self, tmp_path, monkeypatch):
        """文件内容整体读入 bytes：鉴权失效（异地登录/过期）自动重登重试时，
        HttpClient 会用同一 files 引用重发请求——句柄已被首次请求读空（EOF），
        重试的 file part 为 0 字节，服务端报「请选择文件或者文件内容为空」
        （执行记录 614 根因）；bytes 不可变，重试天然幂等"""
        import app.services.request_sender as rs
        physical = tmp_path / "u.pdf"
        physical.write_bytes(b"%PDF-1.4 full-content")
        monkeypatch.setattr(rs, "resolve_physical_path", lambda p: physical)

        class _Db:
            def query(self, *_a):
                class _Q:
                    def filter(self, *a):
                        return self

                    def first(self):
                        return SimpleNamespace(storage_path="files/da/x", name="报关单.pdf",
                                               content_type="application/pdf")

                return _Q()

        payload = rs.build_multipart_files(_Db(), [("file", "13")])
        field, (fname, content, ctype) = payload[0]
        assert (field, fname, ctype) == ("file", "报关单.pdf", "application/pdf")
        assert isinstance(content, bytes) and content == b"%PDF-1.4 full-content"

    def test_multipart_file_record_can_come_from_a_lookup_callable(self, tmp_path, monkeypatch):
        """执行引擎不持有会话：文件记录由「按 id 取」的回调给（runtime/persistence.py 的
        ExecutionStore.upload_record），按 id 各取各的；回调说没有 → 步骤失败并点名"""
        import app.services.request_sender as rs
        physical = tmp_path / "u.pdf"
        physical.write_bytes(b"%PDF-1.4 full-content")
        monkeypatch.setattr(rs, "resolve_physical_path", lambda p: physical)
        asked = []
        rows = {13: SimpleNamespace(storage_path="files/da/x", name="报关单.pdf", content_type="application/pdf")}

        def lookup(file_id):
            asked.append(file_id)
            return rows.get(file_id)

        payload = rs.build_multipart_files(lookup, [("doc", "13")])

        assert asked == [13]
        assert payload == [("doc", ("报关单.pdf", b"%PDF-1.4 full-content", "application/pdf"))]
        c = StubClient()
        code, _, err = send_request(lookup, c, _api("POST"), {}, file_fields=[("doc", "14")])
        assert code == 0 and "doc" in err and "不存在" in err
        assert c.calls == []


class TestFormUrlencoded:
    """表单接口（headers 声明 x-www-form-urlencoded）按表单编码发送。

    回归场景：curl 导入声明 form 的接口（如 precheckSyncFiles.html）此前统一走
    json= 且 headers 已有 Content-Type 时 requests 不改写，形成「form 声明 +
    JSON 文本」的错配请求，服务端按表单解析取不到任何字段。
    """

    def test_form_headers_uses_post_form(self):
        c = StubClient()
        c.headers["Content-Type"] = "application/x-www-form-urlencoded"
        code, _, err = send_request(None, c, _api("POST"), {"order_no": "YHL1"}, timeout=7)
        assert (code, err) == (200, None)
        assert c.calls[0][0] == "post_form"
        assert c.calls[0][2] == {"order_no": "YHL1"}

    def test_form_array_body_takes_first_dict(self):
        c = StubClient()
        c.headers["Content-Type"] = "application/x-www-form-urlencoded"
        send_request(None, c, _api("POST"), [{"a": 1}, {"b": 2}])
        assert c.calls[0][2] == {"a": 1}

    def test_per_request_headers_used_and_restored(self):
        """headers 参数（prepare_request 组装产物）：发送期间生效，结束恢复 client.headers"""
        c = StubClient()
        req_headers = {"Content-Type": "application/x-www-form-urlencoded",
                       "Authorization": "Bearer t"}
        send_request(None, c, _api("POST"), {"order_no": "YHL1"}, headers=req_headers)
        assert c.calls[0][0] == "post_form"
        # 恢复：接口级 form 头不泄漏到 client 会话头（不影响后续 JSON 接口节点）
        assert c.headers["Content-Type"] == "application/json"

    def test_json_headers_still_uses_json(self):
        c = StubClient()
        send_request(None, c, _api("POST"), {"a": 1}, headers={"Content-Type": "application/json"})
        assert c.calls[0][0] == "post"


class TestSendRequestErrorTaxonomy:
    def test_http_status_error_keeps_status(self):
        c = StubClient(exc=HttpStatusError(502, "/order", "bad gateway"))
        code, data, err = send_request(None, c, _api(), {})
        assert code == 502
        assert "error" in data and err

    def test_business_error_returns_200_with_real_body(self):
        # 业务码异常：HTTP 200，响应体返回真实原文（调试展示/断言取值），error 保留说明
        real = {"code": 40001, "msg": "余额不足", "data": {"id": 7}}
        c = StubClient(exc=BusinessError(40001, "余额不足", "/order", json.dumps(real)))
        code, data, err = send_request(None, c, _api(), {})
        assert code == 200
        assert data == real
        assert "40001" in err

    def test_business_error_prefers_parsed_resp_json(self):
        # resp_text 被截断时优先用已解析的完整 resp_json（如超 2000 字符的大响应）
        real = {"code": None, "auth": {"c1": {"search_btn": True}}}
        c = StubClient(exc=BusinessError(None, "", "/order", "截断的半截 JSON", resp_json=real))
        code, data, err = send_request(None, c, _api(), {})
        assert code == 200
        assert data == real

    def test_business_error_non_json_body_falls_back_to_text(self):
        c = StubClient(exc=BusinessError(40001, "x", "/order", "not json"))
        code, data, err = send_request(None, c, _api(), {})
        assert code == 200
        assert data == {"text": "not json"}

    @pytest.mark.parametrize("exc", [
        AuthError("/order", "未登录"),
        HttpTimeoutError("/order", 15),
    ])
    def test_auth_timeout_returns_zero(self, exc):
        c = StubClient(exc=exc)
        code, data, err = send_request(None, c, _api(), {})
        assert code == 0 and err

    def test_json_parse_error_keeps_200_and_text(self):
        """非 JSON 响应（HTML/纯文本）：HTTP 已成功，状态码保留 200，原文进 text，err 为空"""
        exc = __import__("app.core.exceptions", fromlist=["JsonParseError"]).JsonParseError("/order", "<html>x</html>")
        c = StubClient(exc=exc)
        code, data, err = send_request(None, c, _api(), {})
        assert code == 200 and err is None and data == {"text": "<html>x</html>"}

    def test_unexpected_error_returns_zero(self):
        c = StubClient(exc=RuntimeError("conn refused"))
        code, data, err = send_request(None, c, _api(), {})
        assert code == 0 and "conn refused" in str(data["error"])


class TestNoParallelImplementations:
    """架构守卫：请求发送只允许一份实现（services.request_sender）"""

    def test_debug_api_reuses_shared_sender(self):
        import inspect

        from app.routers import apis

        src = inspect.getsource(apis)
        assert "post_multipart" not in src, "debug_api 内联了 multipart 组装，应复用 services.request_sender"
        assert "from ..services.request_sender import send_request" in src

    def test_dag_executor_delegates_to_shared_sender(self):
        import inspect

        from app.engine import dag_executor

        src = inspect.getsource(dag_executor)
        assert "from ..services.request_sender import send_request" in src
        assert "_build_multipart_files" not in src, "DagExecutor 仍持有私有 multipart 组装，应删除并委托"


class MethodClient(StubClient):
    """在 StubClient 之上补通用入口 request（PUT / DELETE / PATCH 等走它），并像真的 HttpClient
    那样记着最近一次响应的状态码"""

    def __init__(self, resp=None, status=200, exc=None):
        super().__init__(resp=resp, exc=exc)
        self.last_status_code = status

    def request(self, method, path, params=None, json=None, data=None, files=None, timeout=None):
        self.calls.append(("request", method, path, params, json, data, [f[0] for f in files] if files else None, timeout))
        if self._exc:
            raise self._exc
        return self._resp


class TestOtherMethods:
    """PUT / PATCH / DELETE 等按接口自己的方法发。此前非 GET 一律按 POST 发：接口编辑里选了 PUT、
    或从 Swagger / HAR / cURL 导入了 PUT / DELETE / PATCH，执行、调试、重放时方法都是错的"""

    @pytest.mark.parametrize("method", ["PUT", "PATCH", "put", "patch"])
    def test_put_and_patch_send_the_json_body_with_their_own_method(self, method):
        c = MethodClient()

        code, data, err = send_request(None, c, _api(method), {"a": 1}, timeout=7)

        assert (code, data, err) == (200, {"code": 200}, None)
        assert c.calls == [("request", method.upper(), "/order", None, {"a": 1}, None, None, 7)]

    def test_delete_sends_its_parameters_in_the_url_like_get(self):
        """DELETE 的入参和 GET 一样走查询串（Swagger 里 DELETE 的参数就在查询串上，平台的
        OpenAPI 导出也这么写）"""
        c = MethodClient()

        code, _, err = send_request(None, c, _api("delete"), {"id": 7}, timeout=7)

        assert (code, err) == (200, None)
        assert c.calls == [("request", "DELETE", "/order", {"id": 7}, None, None, None, 7)]

    def test_an_array_body_on_delete_takes_the_first_element(self):
        c = MethodClient()

        send_request(None, c, _api("DELETE"), [{"id": 7, "n": 1}], timeout=7)

        assert c.calls[0][3] == {"id": 7, "n": 1}

    def test_a_form_encoded_put_keeps_its_method(self):
        c = MethodClient()
        c.headers["Content-Type"] = "application/x-www-form-urlencoded"

        send_request(None, c, _api("PUT"), {"a": "1"}, timeout=7)

        assert c.calls == [("request", "PUT", "/order", None, None, {"a": "1"}, None, 7)]

    def test_a_delete_that_declares_a_form_body_keeps_it_in_the_body(self):
        """导入时带了表单请求体的 DELETE（curl -X DELETE -d 'a=1'）：照原样放回请求体，
        不是挪到查询串上、留着一个没有请求体的表单 Content-Type"""
        c = MethodClient()
        c.headers["Content-Type"] = "application/x-www-form-urlencoded"

        send_request(None, c, _api("DELETE"), {"a": "1"}, timeout=7)

        assert c.calls == [("request", "DELETE", "/order", None, None, {"a": "1"}, None, 7)]

    def test_the_status_reported_is_the_one_that_came_back(self):
        """201 / 204 也是成功，报告里记真实的状态码，不再一律写 200"""
        c = MethodClient(status=204)

        code, _, err = send_request(None, c, _api("DELETE"), {"id": 7}, timeout=7)

        assert (code, err) == (204, None)

    def test_a_success_without_a_json_body_keeps_its_real_status(self):
        c = MethodClient(status=204, exc=JsonParseError("/order", ""))

        code, data, err = send_request(None, c, _api("DELETE"), {"id": 7}, timeout=7)

        assert (code, data, err) == (204, {"text": ""}, None)

    def test_failures_after_a_2xx_report_the_real_status_too(self):
        """201 之后的业务码失败、解密失败：记的也是真实状态码（此前写死 200）"""
        c = MethodClient(status=201, exc=BusinessError(40001, "余额不足", "/order", '{"code": 40001}', {"code": 40001}))

        code, data, err = send_request(None, c, _api("PUT"), {"a": 1}, timeout=7)

        assert (code, data["code"]) == (201, 40001) and "余额不足" in err
        c = MethodClient(status=201, exc=CipherError("解密失败", stage="response"))
        assert send_request(None, c, _api("PUT"), {"a": 1}, timeout=7)[0] == 201

    def test_a_client_without_a_status_memory_still_reports_200(self):
        """GET / POST 走的还是 HttpClient 原来的专用方法：不带状态记忆的替身和调用方照旧拿到 200"""
        c = StubClient()

        code, _, err = send_request(None, c, _api("POST"), {"a": 1}, timeout=7)

        assert (code, err) == (200, None) and c.calls[0][0] == "post"

    def test_encryption_is_refused_for_delete_as_it_is_for_get(self):
        """加密 / 签名要放进请求体，DELETE 的入参在 URL 上，放不下：和 GET 一样不发请求、直接说清"""
        api = SimpleNamespace(method="DELETE", path="/order", name="删单",
                              crypto_config={"request": {"enabled": True}})
        c = MethodClient()

        code, _, err = send_request(None, c, api, {"id": 7}, timeout=7)

        assert code == 0 and c.calls == [] and "DELETE 请求的参数" in err and "无法承载" in err

    @staticmethod
    def _file_center(tmp_path, monkeypatch):
        """文件中心的替身：按 id 能取到一条记录，物理文件落在临时目录"""
        import app.services.request_sender as rs
        physical = tmp_path / "upload.bin"
        physical.write_bytes(b"file-content")
        monkeypatch.setattr(rs, "resolve_physical_path", lambda p: physical)

        class _Db:
            def query(self, *_a):
                class _Q:
                    def filter(self, *a):
                        return self

                    def first(self):
                        return SimpleNamespace(storage_path="files/ab/abc", name="f.bin",
                                               content_type="application/octet-stream")

                return _Q()

        return _Db()

    @pytest.mark.parametrize("method", ["PUT", "DELETE"])
    def test_a_file_upload_is_sent_with_the_methods_own_name_and_the_file_is_never_dropped(
            self, tmp_path, monkeypatch, method):
        """带文件字段的请求也按接口自己的方法发（此前写死 POST）。DELETE 带文件字段时同样走
        multipart：不能把入参挪到查询串上、把文件悄悄丢掉"""
        c = MethodClient()

        code, _, err = send_request(self._file_center(tmp_path, monkeypatch), c, _api(method),
                                    {"k": "v"}, file_fields=[("file1", "3")], timeout=7)

        assert (code, err) == (200, None)
        assert c.calls == [("request", method, "/order", None, None, {"k": "v"}, ["file1"], 7)]
        assert c.headers["Content-Type"] == "application/json"        # 请求后恢复

    def test_a_declared_file_that_cannot_be_found_fails_the_request_instead_of_silently_sending_without_it(
            self, tmp_path, monkeypatch):
        """声明了文件字段就必须带上文件：文件中心里取不到，这一步直接失败（原因可见），
        没有丢掉文件照发请求的回落"""
        import app.services.request_sender as rs
        monkeypatch.setattr(rs, "resolve_physical_path", lambda p: tmp_path / "upload.bin")

        class _EmptyCenter:
            def query(self, *_a):
                class _Q:
                    def filter(self, *a):
                        return self

                    def first(self):
                        return None

                return _Q()

        c = MethodClient()
        code, _, err = send_request(_EmptyCenter(), c, _api("PUT"), {"k": "v"}, file_fields=[("file1", "3")], timeout=7)

        assert code == 0 and "文件不存在" in err        # 请求没发出去，原因可见
        assert c.calls == []
