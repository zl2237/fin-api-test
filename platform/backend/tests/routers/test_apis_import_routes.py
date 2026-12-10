"""接口定义的导入 / 调试端点（routers/apis.py）。

覆盖 POST /api/apis/import（Swagger / OpenAPI 批量导入）、/import-har/preview 与 /import-har、
/import-curl/preview 与 /import-curl、/{api_id}/import-fields（用 Swagger 解析字段）和
/{api_id}/debug（单接口调试）。CRUD / 分组 / 契约模板端点由 test_apis_routes.py 覆盖，这里不重复。

真实 app.main:app 跑在一次性 SQLite 库上，经 TestClient 走完整栈；解析器与落库的 crud 都是
真实实现，断言落到库里的行（编码、字段、分组归属、操作日志），预览类端点则断言不落库。
只有出进程的东西被替换：调试端点发给被测系统的 HTTP 请求——接管 requests.Session.request
（见 sut 夹具），HttpClient 的状态码 / 业务码判定与登录编排保持真实；加密用例的 RSA 密钥现场生成。
"""
import json
import re
from copy import deepcopy

import pytest
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app import crud, models, schemas
from app.crud import apis as crud_apis
from app.services import request_sender
from app.services.cipher_service import decrypt_from_base64
from app.services.token_cache import EnvTokenCache

SUT = "http://sut.local"  # 被测系统的地址：只会出现在发给 sut 夹具的请求里，不解析任何主机


@pytest.fixture(autouse=True)
def _reset_token_cache():
    """登录默认走环境级共享 token 缓存（进程内、按环境 id）。各用例的环境 id 都从 1 起编，
    不清的话会复用别的用例甚至别的测试文件留下的 token，登录请求根本不发。"""
    EnvTokenCache._tokens.clear()
    yield
    EnvTokenCache._tokens.clear()


class _WireResponse:
    """被测系统应答的替身：只用得到 HttpClient 读的 status_code / text / json()。"""

    def __init__(self, payload=None, status_code=200):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        if self._payload is None:
            raise ValueError("不是 JSON")
        return self._payload


class _SystemUnderTest:
    """被测系统替身：记录每次出站请求，按顺序吐出预置应答。"""

    def __init__(self):
        self.calls: list[dict] = []
        self.replies: list = []  # 依序弹出：元素是应答替身，或要当场抛出的异常实例
        self.unexpected: list[str] = []

    def request(self, **kwargs):
        # 作为 bound method 挂到 requests.Session 上，收不到 session 实例；HttpClient 全部按关键字传参。
        # headers / json 传的是它里面的同一个对象，事后还会被改写（登录头、接口头）→ 当场留副本
        call = {"method": kwargs["method"], "url": kwargs["url"]}
        for key in ("headers", "params", "json", "data", "files"):
            if kwargs.get(key) is not None:
                call[key] = deepcopy(kwargs[key])
        call["timeout"] = kwargs.get("timeout")
        self.calls.append(call)
        if not self.replies:
            self.unexpected.append(f"{call['method']} {call['url']}")
            return _WireResponse({"code": 500, "msg": "未预料的请求"}, status_code=500)
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply


@pytest.fixture(autouse=True)
def sut(monkeypatch):
    """接管 requests.Session.request——本模块唯一会出网的调用点，任何用例都拿不到网卡。

    结束时断言「预置应答恰好用完、没有多发的请求」：调试端点多发或少发一次请求都会在这里暴露。
    """
    system = _SystemUnderTest()
    monkeypatch.setattr(requests.Session, "request", system.request)
    yield system
    assert not system.unexpected, f"发出了未预料的被测系统请求：{system.unexpected}"
    assert not system.replies, f"预置的被测系统应答没有用完，剩 {len(system.replies)} 条"


# ==================== arrange：种子数据与读库 ====================
def _add_project(app_client, name="订单系统") -> int:
    with app_client.factory() as db:
        project = models.Project(name=name)
        db.add(project)
        db.commit()
        return project.id


def _add_group(app_client, project_id, name="订单接口") -> int:
    with app_client.factory() as db:
        group = models.ApiGroup(project_id=project_id, name=name)
        db.add(group)
        db.commit()
        return group.id


def _add_api(app_client, project_id, **overrides) -> int:
    """经真实的 crud 落一条接口定义，返回 id。"""
    data = {
        "project_id": project_id, "name": "创建订单", "code": "createOrder",
        "method": "POST", "path": "/api/order/create",
        "fields": [{"key": "bl_no", "field_type": "string", "default_value": "BL001"}],
    }
    data.update(overrides)
    with app_client.factory() as db:
        return crud.create_api(db, schemas.ApiCreate(**data), app_client.user.id).id


def _add_environment(app_client, project_id, **overrides) -> int:
    data = {"project_id": project_id, "name": "测试环境", "base_url": SUT}
    data.update(overrides)
    with app_client.factory() as db:
        return crud.create_environment(db, schemas.EnvironmentCreate(**data), app_client.user.id).id


def _field_rows(api) -> list[tuple]:
    """接口字段的逐行快照：(key, 中文名, 类型, 必填, 默认值, 备注, 排序)。"""
    return [(f.key, f.label, f.field_type, f.required, f.default_value, f.remark, f.sort_order)
            for f in api.fields]


def _audit_trail(app_client) -> list[tuple]:
    """操作日志：(动作, 对象类型, 对象 id, 对象名, 操作人)。批量导入没有单个对象 id，说明文字记在对象名一栏。"""
    with app_client.factory() as db:
        return [(log.action, log.target_type, log.target_id, log.target_name, log.username)
                for log in db.query(models.OperationLog).order_by(models.OperationLog.id)]


# ==================== POST /api/apis/import ====================
ORDER_SCHEMA = {
    "type": "object",
    "required": ["bl_no"],
    "properties": {
        "bl_no": {"type": "string", "default": "BL001", "description": "提单号"},
        "amount": {"type": "number", "example": 100.5},
    },
}

OPENAPI_V3 = {
    "openapi": "3.0.0",
    "paths": {
        "/api/order/create": {
            "post": {
                "summary": "创建订单",
                "operationId": "createOrder",
                "description": "创建一笔订单",
                "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Order"}}}},
            },
        },
        "/api/order/list": {
            "parameters": [{"in": "header", "name": "X-Trace", "schema": {"type": "string", "default": "t"}}],
            "get": {
                "summary": "订单列表",
                "parameters": [
                    {"$ref": "#/components/parameters/PageParam"},
                    {"in": "header", "name": "X-Request-Id", "schema": {"type": "string", "default": "r"}},
                    {"in": "query", "name": "status", "schema": {"type": "string"}},
                ],
            },
        },
        "/api/order/batch": {
            "head": {},
            "post": {
                "requestBody": {"content": {"application/json": {"schema": {
                    "type": "array", "items": {"$ref": "#/components/schemas/Order"}}}}},
            },
        },
    },
    "components": {
        "schemas": {"Order": ORDER_SCHEMA},
        "parameters": {"PageParam": {"in": "query", "name": "page", "description": "页码",
                                     "schema": {"type": "integer", "default": 1}}},
    },
}


def _body(schema):
    """路径 /x 的 post：请求体是 application/json，schema 就是给的那个"""
    return {"/x": {"post": {"requestBody": {"content": {"application/json": {"schema": schema}}}}}}


class TestImportSpec:
    """POST /api/apis/import：Swagger / OpenAPI 文档 → 接口定义（含字段），编码自动生成。"""

    def _import(self, client, project_id, spec=OPENAPI_V3, **extra):
        return client.post("/api/apis/import", json={"project_id": project_id, "spec": spec, **extra})

    def test_imports_every_operation_with_its_fields_into_the_group(self, app_client):
        project_id = _add_project(app_client)
        group_id = _add_group(app_client, project_id)

        response = self._import(app_client.client, project_id, group_id=group_id)

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["message"] == "已导入 3 个接口"
        assert body["skipped"] == []
        assert [(item["name"], item["method"], item["path"], item["fields"]) for item in body["imported"]] == [
            ("创建订单", "POST", "/api/order/create", 2),
            ("订单列表", "GET", "/api/order/list", 1),
            ("/api/order/batch", "POST", "/api/order/batch", 2),
        ]
        with app_client.factory() as db:
            rows = {api.id: api for api in db.query(models.ApiDefinition)}
            # 响应里的 id 就是库里的行；路径级 parameters、HEAD 都不产出接口
            assert set(rows) == {item["id"] for item in body["imported"]}
            create, listing, batch = (rows[item["id"]] for item in body["imported"])
            # 有 operationId 用它当编码，summary 当接口名，description 落库
            assert (create.code, create.description, create.request_template, create.headers_template) == (
                "createOrder", "创建一笔订单", {}, {})
            assert (create.project_id, create.group_id, create.created_by, create.updated_by) == (
                project_id, group_id, app_client.user.id, app_client.user.id)
            assert _field_rows(create) == [
                ("bl_no", "提单号", "string", True, "BL001", "提单号", 0),
                ("amount", "", "string", False, "100.5", "", 1),
            ]
            # $ref 参数带默认值才导入；header 参数、无默认值的 query 参数都跳过
            assert (listing.code, listing.description) == ("order_list_get", "")
            assert _field_rows(listing) == [("page", "页码", "int", False, "1", "query参数：页码", 0)]
            # 没有 summary / operationId：接口名与编码都从路径取；数组请求体用 [] 标记
            assert (batch.code, batch.name, batch.request_template) == ("order_batch_post", "/api/order/batch", [])
            assert _field_rows(batch) == [
                ("bl_no", "提单号", "string", True, "BL001", "提单号", 0),
                ("amount", "", "string", False, "100.5", "", 1),
            ]
            assert {api.group_id for api in rows.values()} == {group_id}
        assert _audit_trail(app_client) == [("create", "api", None, "批量导入3个接口", "tester")]

    @pytest.mark.parametrize("paths, fragment", [
        ([1], "paths 应是对象（路径 → 方法 → 操作），实际是列表"),
        ({"/a": "x"}, "路径 /a 的内容应是对象（方法 → 操作），实际是字符串"),
        ({"/a": {"post": "x"}}, "路径 /a 的 POST 应是对象，实际是字符串"),
        ({"/c": {"post": {"requestBody": "x"}}}, "路径 /c 的 POST：requestBody 应是对象，实际是字符串"),
        ({"/d": {"post": {"requestBody": {"content": "x"}}}}, "路径 /d 的 POST：requestBody.content 应是对象，实际是字符串"),
        ({"/e": {"post": {"parameters": "oops"}}}, "路径 /e 的 POST：parameters 应是列表，实际是字符串"),
        (_body("x"), "路径 /x 的 POST：requestBody 的 schema 应是对象，实际是字符串"),
        (_body({"properties": "x"}), "路径 /x 的 POST：schema.properties 应是对象，实际是字符串"),
    ])
    def test_a_document_whose_shape_is_wrong_is_rejected_and_nothing_is_imported(self, app_client, paths, fragment):
        """paths、操作、请求体定义不是它该有的形状：400，说清是哪里，整批不导入。
        此前是 500「服务器内部错误」（paths / 操作不是对象直接炸）"""
        project_id = _add_project(app_client)

        response = self._import(app_client.client, project_id, spec={"openapi": "3.0.0", "paths": paths})

        assert response.status_code == 400, response.text
        assert response.json() == {"detail": f"OpenAPI 文档格式不对：{fragment}；没有导入任何接口"}
        with app_client.factory() as db:
            assert db.query(models.ApiDefinition).count() == 0

    def test_text_that_is_not_text_is_stored_as_text(self, app_client):
        """summary 是数字、description 是对象：转成文本照常导入，不炸"""
        project_id = _add_project(app_client)

        response = self._import(app_client.client, project_id, spec={"openapi": "3.0.0", "paths": {"/a": {"post": {
            "summary": 5, "description": {"x": 1}}}}})

        assert response.status_code == 200, response.text
        with app_client.factory() as db:
            api = db.query(models.ApiDefinition).one()
            assert (api.name, api.description) == ("5", '{"x": 1}')

    def test_an_api_that_cannot_be_built_is_reported_and_nothing_is_imported(self, app_client):
        """接口的路径超过列宽（500）：400，说清是哪一个接口；整批不导入（此前是 500）"""
        project_id = _add_project(app_client)
        long_path = "/" + "p" * 500

        response = self._import(app_client.client, project_id, spec={"openapi": "3.0.0", "paths": {
            "/good": {"post": {"summary": "好的"}},
            long_path: {"post": {"summary": "坏的"}}}})

        assert response.status_code == 400, response.text
        detail = response.json()["detail"]
        assert detail.startswith(f"路径 {long_path} 的 POST 导入不了：") and detail.endswith("；这一批都没有导入")
        assert "path String should have at most 500 characters" in detail
        with app_client.factory() as db:
            assert db.query(models.ApiDefinition).count() == 0

    def test_extension_keys_in_paths_are_not_mistaken_for_paths(self, app_client):
        """规范允许在任何位置放 x- 开头的扩展键，值可以是任意类型：它不是路径，跳过。
        其余不是对象的项仍然整份文档 400"""
        project_id = _add_project(app_client)

        response = self._import(app_client.client, project_id, spec={
            "openapi": "3.0.0", "paths": {"x-note": "随便写点什么", "/a": {"post": {"summary": "下单"}}}})

        assert response.status_code == 200, response.text
        with app_client.factory() as db:
            assert [(a.name, a.path) for a in db.query(models.ApiDefinition)] == [("下单", "/a")]

    def test_a_long_summary_becomes_a_name_cut_to_the_column_width(self, app_client):
        """接口名取自 summary / operationId / 路径，这一列只有 100 字符。超了此前整批 400（内存库里照收，
        MySQL 严格模式下更早是 500 加半成品），而用户改不了文档：入库前截到列宽"""
        summary = "下单" * 80

        response = self._import(app_client.client, _add_project(app_client), spec={
            "openapi": "3.0.0", "paths": {"/a": {"post": {"summary": summary}}}})

        assert response.status_code == 200, response.text
        with app_client.factory() as db:
            assert db.query(models.ApiDefinition).one().name == summary[:100]

    def test_a_long_description_becomes_a_label_cut_to_the_column_width(self, app_client):
        """字段的中文名取自文档里的 description，这一列只有 100 字符：截到列宽，全文留在备注里。
        此前原样入库——MySQL 严格模式下整批导入失败，回的还是让用户「缩短后重试」（内存库里测不出来）"""
        description = "说明" * 80

        response = self._import(app_client.client, _add_project(app_client), spec={"openapi": "3.0.0", "paths": _body({
            "type": "object",
            "properties": {"a": {"type": "string", "description": description, "example": "x"}}})})

        assert response.status_code == 200, response.text
        with app_client.factory() as db:
            (field,) = db.query(models.ApiField).all()
            assert (field.label, field.remark) == (description[:100], description)

    @pytest.mark.parametrize("schema_property, label", [
        ({"type": ["string", "null"], "example": "x"}, ""),      # OpenAPI 3.1 的可空类型写法
        (True, ""),                                               # 3.1 的布尔 schema：什么类型都行
        ({"description": 5, "example": "x"}, "5"),                # 描述不是文本
        ({"title": "标题", "example": "x"}, "标题"),               # 没有 description 时用 title
    ], ids=["nullable-type-list", "boolean-schema", "numeric-description", "title"])
    def test_property_shapes_that_used_to_crash_are_imported_as_strings(self, app_client, schema_property, label):
        """此前是 500：类型是列表时拿列表去查映射、布尔 schema 时对 True 判 $ref、描述是数字时拼不出字段"""
        response = self._import(app_client.client, _add_project(app_client), spec={"openapi": "3.0.0", "paths": _body({
            "type": "object", "properties": {"a": schema_property}})})

        assert response.status_code == 200, response.text
        with app_client.factory() as db:
            (field,) = db.query(models.ApiField).all()
            assert (field.key, field.field_type, field.label) == ("a", "string", label)

    def test_a_boolean_false_schema_means_the_property_is_never_sent(self, app_client):
        """OpenAPI 3.1 的布尔 schema false：这个属性不该出现，不导入（接口照常导入）"""
        response = self._import(app_client.client, _add_project(app_client), spec={"openapi": "3.0.0", "paths": _body({
            "type": "object", "properties": {"a": False, "b": {"type": "string", "example": "x"}}})})

        assert response.status_code == 200, response.text
        with app_client.factory() as db:
            assert [f.key for f in db.query(models.ApiField)] == ["b"]

    @pytest.mark.parametrize("schema_property, kind", [("不是对象", "字符串"), ([1, 2], "列表")],
                             ids=["string", "list"])
    def test_a_property_that_is_not_an_object_is_rejected(self, app_client, schema_property, kind):
        response = self._import(app_client.client, _add_project(app_client), spec={"openapi": "3.0.0", "paths": _body({
            "type": "object", "properties": {"a": schema_property}})})

        assert response.status_code == 400
        assert response.json() == {"detail": f"OpenAPI 文档格式不对：路径 /x 的 POST：属性 a 应是对象，实际是{kind}；"
                                             "没有导入任何接口"}

    def test_reimporting_skips_the_endpoint_however_its_method_was_stored(self, app_client):
        """按方法比较不分大小写：库里存着小写的 delete（统一存大写之前的旧数据）时，
        再导入同一个接口是跳过，不是当成不同接口再导入一遍"""
        project_id = _add_project(app_client)
        with app_client.factory() as db:
            db.add(models.ApiDefinition(project_id=project_id, name="删单", code="order_x_delete",
                                       method="delete", path="/api/order/x", request_template={}, headers_template={}))
            db.commit()

        response = self._import(app_client.client, project_id, spec={
            "openapi": "3.0.0", "paths": {"/api/order/x": {"delete": {}}}})

        assert response.status_code == 200, response.text
        assert response.json()["imported"] == [] and len(response.json()["skipped"]) == 1
        with app_client.factory() as db:
            assert db.query(models.ApiDefinition).filter_by(path="/api/order/x").count() == 1

    def test_the_batch_is_saved_whole_or_not_at_all(self, app_client, monkeypatch):
        """整批一次提交：第 2 个接口写库出错，第 1 个也不留下。此前逐个提交——第 2 个出错时
        第 1 个已经入库，接口导入了一半，还不告诉用户"""
        project_id = _add_project(app_client)
        real = crud_apis.add_api
        written = []

        def flaky(db, data, user_id=None):
            if written:                                    # 第 2 个接口写库时数据库出错
                raise RuntimeError("Lost connection to MySQL server")
            written.append(data.code)
            return real(db, data, user_id)

        monkeypatch.setattr(crud_apis, "add_api", flaky)

        response = self._import(app_client.client, project_id)

        assert response.status_code == 500 and written == ["createOrder"]
        with app_client.factory() as db:
            assert db.query(models.ApiDefinition).count() == 0 and db.query(models.ApiField).count() == 0

    def test_swagger_2_definitions_are_imported_the_same_way(self, app_client):
        project_id = _add_project(app_client)
        spec = {
            "swagger": "2.0",
            "paths": {"/api/order/create": {"post": {
                "operationId": "createOrder",
                "parameters": [
                    {"in": "query", "name": "source", "type": "string", "default": "web", "required": True},
                    {"in": "body", "name": "body", "schema": {"$ref": "#/definitions/Order"}},
                ],
            }}},
            "definitions": {"Order": ORDER_SCHEMA},
        }

        response = self._import(app_client.client, project_id, spec)

        assert response.status_code == 200, response.text
        assert response.json() == {
            "message": "已导入 1 个接口", "skipped": [],
            "imported": [{"id": 1, "name": "createOrder", "method": "POST",
                          "path": "/api/order/create", "fields": 3}],
        }
        with app_client.factory() as db:
            api = db.query(models.ApiDefinition).one()
            # 没有 summary 时接口名退到 operationId
            assert (api.code, api.name, api.method, api.path, api.group_id) == (
                "createOrder", "createOrder", "POST", "/api/order/create", None)
            assert _field_rows(api) == [
                ("source", "", "string", True, "web", "query参数", 0),
                ("bl_no", "提单号", "string", True, "BL001", "提单号", 1),
                ("amount", "", "string", False, "100.5", "", 2),
            ]

    def test_reimporting_the_same_spec_skips_every_operation(self, app_client):
        project_id = _add_project(app_client)
        client = app_client.client
        first = self._import(client, project_id).json()

        response = self._import(client, project_id)

        assert response.status_code == 200, response.text
        assert response.json() == {
            "message": "已导入 0 个接口，跳过 3 个",
            "imported": [],
            "skipped": [
                "POST /api/order/create（已导入过，编码 createOrder）",
                "GET /api/order/list（已导入过，编码 order_list_get）",
                "POST /api/order/batch（已导入过，编码 order_batch_post）",
            ],
        }
        with app_client.factory() as db:
            assert {api.id for api in db.query(models.ApiDefinition)} == {item["id"] for item in first["imported"]}
        assert [entry[3] for entry in _audit_trail(app_client)] == ["批量导入3个接口", "批量导入0个接口"]

    def test_operation_id_held_by_another_endpoint_gets_a_numeric_suffix(self, app_client):
        project_id = _add_project(app_client)
        _add_api(app_client, project_id, code="createOrder", path="/other/create", name="别的接口")

        response = self._import(app_client.client, project_id)

        assert response.status_code == 200, response.text
        assert response.json()["skipped"] == []
        assert len(response.json()["imported"]) == 3
        with app_client.factory() as db:
            # 原接口不动；编码被别的接口占着 → 加后缀导入，不是跳过
            assert {api.path: api.code for api in db.query(models.ApiDefinition)} == {
                "/other/create": "createOrder",
                "/api/order/create": "createOrder_2",
                "/api/order/list": "order_list_get",
                "/api/order/batch": "order_batch_post",
            }

    def test_same_path_tail_under_another_prefix_takes_one_more_segment(self, app_client):
        project_id = _add_project(app_client)
        _add_api(app_client, project_id, code="Policy_policyPage_post", path="/api/Customer/Policy/policyPage")
        spec = {"openapi": "3.0.0",
                "paths": {"/api/Home/Policy/policyPage": {"post": {"summary": "首页保单分页"}}}}

        response = self._import(app_client.client, project_id, spec)

        assert response.status_code == 200, response.text
        item = response.json()["imported"][0]
        assert (item["name"], item["method"], item["path"], item["fields"]) == (
            "首页保单分页", "POST", "/api/Home/Policy/policyPage", 0)
        with app_client.factory() as db:
            home = db.get(models.ApiDefinition, item["id"])
            assert (home.code, home.path) == ("Home_Policy_policyPage_post", "/api/Home/Policy/policyPage")

    def test_two_operations_sharing_an_operation_id_are_numbered(self, app_client):
        project_id = _add_project(app_client)
        spec = {"openapi": "3.0.0", "paths": {
            "/api/a": {"post": {"operationId": "policyPage"}},
            "/api/b": {"post": {"operationId": "policyPage"}},
        }}

        response = self._import(app_client.client, project_id, spec)

        assert response.status_code == 200, response.text
        assert response.json()["skipped"] == []
        with app_client.factory() as db:
            assert {api.path: api.code for api in db.query(models.ApiDefinition)} == {
                "/api/a": "policyPage", "/api/b": "policyPage_2"}

    def test_same_path_tail_twice_in_one_import_takes_one_more_segment(self, app_client):
        project_id = _add_project(app_client)
        spec = {"openapi": "3.0.0", "paths": {
            "/api/Customer/Policy/policyPage": {"post": {}},
            "/api/Home/Policy/policyPage": {"post": {}},
        }}

        response = self._import(app_client.client, project_id, spec)

        assert response.status_code == 200, response.text
        assert response.json()["skipped"] == []
        with app_client.factory() as db:
            assert {api.path: api.code for api in db.query(models.ApiDefinition)} == {
                "/api/Customer/Policy/policyPage": "Policy_policyPage_post",
                "/api/Home/Policy/policyPage": "Home_Policy_policyPage_post"}

    def test_empty_spec_imports_nothing_but_is_still_audited(self, app_client):
        project_id = _add_project(app_client)

        response = self._import(app_client.client, project_id, spec={})

        assert response.status_code == 200, response.text
        assert response.json() == {"message": "已导入 0 个接口", "imported": [], "skipped": []}
        with app_client.factory() as db:
            assert db.query(models.ApiDefinition).count() == 0
        assert _audit_trail(app_client) == [("create", "api", None, "批量导入0个接口", "tester")]

    @pytest.mark.parametrize("payload, detail", [
        ({"spec": {"paths": {}}}, "project_id: Field required"),
        ({"project_id": 1}, "spec: Field required"),
        ({"project_id": 1, "spec": None}, "spec: Input should be a valid dictionary"),
    ], ids=["no-project", "no-spec", "null-spec"])
    def test_invalid_request_is_422(self, app_client, payload, detail):
        response = app_client.client.post("/api/apis/import", json=payload)

        assert response.status_code == 422
        assert response.json() == {"code": "validation_error", "detail": detail}


# ==================== HAR ====================
CREATE_BODY = {"bl_no": "BL001", "amount": 100, "enabled": True, "ids": [1, 2], "meta": {"k": "v"}}


def _request(method, url, query=None, mime=None, text=None) -> dict:
    """HAR entry.request 的最小结构。"""
    request = {"method": method, "url": url}
    if query:
        request["queryString"] = [{"name": name, "value": value} for name, value in query.items()]
    if mime:
        request["postData"] = {"mimeType": mime, "text": text}
    return {"request": request}


CAPTURE = {"log": {"entries": [
    _request("POST", f"{SUT}/api/order/create?source=web", query={"source": "web"},
             mime="application/json", text=json.dumps(CREATE_BODY)),
    _request("GET", f"{SUT}/api/order/list?page=1&size=10", query={"page": "1", "size": "10"}),
    _request("GET", f"{SUT}/static/app.js"),
    _request("OPTIONS", f"{SUT}/api/order/create"),
    _request("POST", f"{SUT}/api/order/create?source=web",
             mime="application/json", text=json.dumps(CREATE_BODY)),
    _request("POST", f"{SUT}/api/order/batch", mime="application/json", text='[{"a": 1}]'),
]}}

CREATE_PREVIEW = {
    "method": "POST", "path": "/api/order/create", "url": f"{SUT}/api/order/create?source=web",
    "name": "/api/order/create", "field_count": 6, "is_array_body": False, "content_type": "application/json",
    "fields": [
        {"key": "source", "field_type": "string", "default_value": "web", "in": "query", "required": False},
        {"key": "bl_no", "field_type": "string", "default_value": "BL001", "in": "body", "required": False},
        {"key": "amount", "field_type": "int", "default_value": "100", "in": "body", "required": False},
        {"key": "enabled", "field_type": "bool", "default_value": "True", "in": "body", "required": False},
        {"key": "ids", "field_type": "array", "default_value": "[1, 2]", "in": "body", "required": False},
        {"key": "meta", "field_type": "object", "default_value": '{"k": "v"}', "in": "body", "required": False},
    ],
}
LIST_PREVIEW = {
    "method": "GET", "path": "/api/order/list", "url": f"{SUT}/api/order/list?page=1&size=10",
    "name": "/api/order/list", "field_count": 2, "is_array_body": False, "content_type": "",
    "fields": [
        {"key": "page", "field_type": "string", "default_value": "1", "in": "query", "required": False},
        {"key": "size", "field_type": "string", "default_value": "10", "in": "query", "required": False},
    ],
}
BATCH_PREVIEW = {
    "method": "POST", "path": "/api/order/batch", "url": f"{SUT}/api/order/batch",
    "name": "/api/order/batch", "field_count": 1, "is_array_body": True, "content_type": "application/json",
    "fields": [{"key": "a", "field_type": "int", "default_value": "1", "in": "body", "required": False}],
}
PREVIEWS = [CREATE_PREVIEW, LIST_PREVIEW, BATCH_PREVIEW]


def _upload(client, content, filename="capture.har"):
    return client.post("/api/apis/import-har/preview",
                       files={"file": (filename, content, "application/json")})


class TestHarPreview:
    """POST /api/apis/import-har/preview：上传 HAR，返回可勾选的接口预览，不落库。"""

    def test_previews_the_business_requests_and_skips_static_options_and_duplicates(self, app_client):
        response = _upload(app_client.client, json.dumps(CAPTURE).encode("utf-8"), filename="抓包.HAR")

        assert response.status_code == 200, response.text
        assert response.json() == {"total": 3, "previews": PREVIEWS}
        with app_client.factory() as db:
            assert db.query(models.ApiDefinition).count() == 0

    @pytest.mark.parametrize("filename, content, fragments", [
        ("notes.txt", b"{}", ["请上传 .har 文件"]),
        # 解析失败的原因原样透传；措辞随 Python 版本变，只认前缀和出错位置
        ("capture.har", b"{not json", ["HAR 文件解析失败：", "line 1"]),
        ("capture.har", b"\xff\xfe\xfa", ["HAR 文件解析失败：", "'utf-8' codec can't decode byte 0xff"]),
    ], ids=["wrong-extension", "not-json", "not-utf8"])
    def test_unusable_files_are_rejected(self, app_client, filename, content, fragments):
        response = _upload(app_client.client, content, filename)

        assert response.status_code == 400
        assert set(response.json()) == {"detail"}
        detail = response.json()["detail"]
        for fragment in fragments:
            assert fragment in detail

    def test_a_file_part_without_a_name_is_rejected(self, app_client):
        response = app_client.client.post("/api/apis/import-har/preview", files={"file": b"{}"})

        assert response.status_code == 400
        assert response.json() == {"detail": "请上传 .har 文件"}

    def test_files_over_50mb_are_rejected(self, app_client):
        # 上限只能靠真实大小卡边界：真传 50MB + 1 字节走一遍 multipart（约 0.2 秒）
        response = _upload(app_client.client, b" " * (50 * 1024 * 1024 + 1))

        assert response.status_code == 400
        assert response.json() == {"detail": "HAR 文件过大（超过 50MB）"}

    def test_file_part_is_required(self, app_client):
        response = app_client.client.post("/api/apis/import-har/preview")

        assert response.status_code == 422
        assert response.json() == {"code": "validation_error", "detail": "file: Field required"}


    @pytest.mark.parametrize("content, detail", [
        (b"[]", "HAR 文件格式不对：最外层应是一个对象（log.entries），实际是 列表"),
        (b'{"log": 5}', "HAR 文件格式不对：log 应是一个对象，实际是 int"),
        (b'"abc"', "HAR 文件格式不对：最外层应是一个对象（log.entries），实际是 字符串"),
        (b'{"log": {"entries": 5}}', "HAR 文件格式不对：log.entries 应是列表，实际是 int"),
    ], ids=["list", "log-not-object", "string", "entries-not-list"])
    def test_a_file_that_is_not_shaped_like_a_har_is_rejected(self, app_client, content, detail):
        """能解析成 JSON、但不是 HAR 的形状：400，说清是哪里。此前是 500"""
        response = _upload(app_client.client, content)

        assert response.status_code == 400
        assert response.json() == {"detail": detail}


    def test_a_long_url_path_becomes_a_name_cut_to_the_column_width(self, app_client):
        """HAR 的接口名默认取 URL 路径，真实抓包里路径超过 100 字符并不少见：预览里的名称截到列宽，
        原样回传就能导入（此前名称超长整批 400，还不说是哪一条）"""
        path = "/api/" + "order/" * 30
        client = app_client.client

        preview = _upload(client, json.dumps({"log": {"entries": [_request("POST", f"{SUT}{path}") ]}}).encode()).json()["previews"][0]
        assert (preview["path"], preview["name"]) == (path, path[:100])

        response = client.post("/api/apis/import-har",
                               json={"project_id": _add_project(app_client), "previews": [preview]})
        assert response.status_code == 200, response.text
        with app_client.factory() as db:
            api = db.query(models.ApiDefinition).one()
            assert (api.name, api.path) == (path[:100], path)

    def test_entries_whose_items_are_not_text_are_skipped_or_treated_as_empty(self, app_client):
        """条目里的方法 / 地址 / 请求体类型不是文本：跳过这一条或当没有（此前是 500）"""
        entries = [
            {"request": {"method": 7, "url": f"{SUT}/api/a"}},                       # 方法是数字：跳过
            {"request": {"method": "POST", "url": 42}},                              # 地址是数字：跳过
            {"request": {"method": "POST", "url": f"{SUT}/api/b", "postData": {"mimeType": None, "text": 5}}},
            {"request": {"method": "POST", "url": f"{SUT}/api/c",
                         "postData": {"mimeType": "application/json", "text": 5}}},
        ]

        previews = _upload(app_client.client, json.dumps({"log": {"entries": entries}}).encode("utf-8")).json()["previews"]

        assert [(p["path"], p["field_count"], p["content_type"]) for p in previews] == [
            ("/api/b", 0, ""), ("/api/c", 0, "application/json")]


class TestHarImport:
    """POST /api/apis/import-har：把勾选的预览项落库。"""

    def test_imports_the_checked_previews_with_their_declared_content_type(self, app_client):
        project_id = _add_project(app_client)
        group_id = _add_group(app_client, project_id, "抓包导入")
        client = app_client.client
        previews = _upload(client, json.dumps(CAPTURE).encode("utf-8")).json()["previews"]
        previews[0]["name"] = "创建订单（抓包）"  # 预览里的接口名可改

        response = client.post("/api/apis/import-har", json={
            "project_id": project_id, "group_id": group_id, "previews": previews})

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["message"] == "已导入 3 个接口"
        assert body["skipped"] == []
        assert [(item["name"], item["method"], item["path"], item["fields"]) for item in body["imported"]] == [
            ("创建订单（抓包）", "POST", "/api/order/create", 6),
            ("/api/order/list", "GET", "/api/order/list", 2),
            ("/api/order/batch", "POST", "/api/order/batch", 1),
        ]
        with app_client.factory() as db:
            rows = {api.path: api for api in db.query(models.ApiDefinition)}
            # 响应里的 id 就是库里的行
            assert {item["id"] for item in body["imported"]} == {api.id for api in rows.values()}
            create = rows["/api/order/create"]
            # 编码 = 路径末两段 + 方法；接口名取预览里（可编辑）的名字
            assert (create.code, create.name, create.method) == ("order_create_post", "创建订单（抓包）", "POST")
            assert (create.project_id, create.group_id, create.created_by, create.updated_by) == (
                project_id, group_id, app_client.user.id, app_client.user.id)
            # 抓包声明的请求体类型进 headers_template，执行 / 调试据此分流表单与 JSON
            assert (create.request_template, create.headers_template, create.description) == (
                {}, {"Content-Type": "application/json"}, "")
            assert _field_rows(create) == [
                ("source", "", "string", False, "web", "query参数", 0),
                ("bl_no", "", "string", False, "BL001", "body参数", 1),
                ("amount", "", "int", False, "100", "body参数", 2),
                ("enabled", "", "bool", False, "True", "body参数", 3),
                ("ids", "", "array", False, "[1, 2]", "body参数", 4),
                ("meta", "", "object", False, '{"k": "v"}', "body参数", 5),
            ]
            # 没有请求体的 GET：没有 Content-Type 可记
            assert (rows["/api/order/list"].code, rows["/api/order/list"].headers_template) == ("order_list_get", {})
            # 数组请求体用 [] 标记
            assert (rows["/api/order/batch"].code, rows["/api/order/batch"].request_template) == (
                "order_batch_post", [])
            group = db.get(models.ApiGroup, group_id)
            assert {api.id for api in group.apis} == {api.id for api in rows.values()}
        assert _audit_trail(app_client) == [("create", "api", None, "HAR 导入3个接口", "tester")]

    def test_the_checked_previews_are_written_in_one_batch(self, app_client, monkeypatch):
        """勾选的几条整批一次提交，不是一条提交一次：中途出错时不会只导入一半"""
        project_id = _add_project(app_client)
        client = app_client.client
        previews = _upload(client, json.dumps(CAPTURE).encode("utf-8")).json()["previews"]
        batches, real = [], crud.create_apis
        monkeypatch.setattr(crud, "create_apis",
                            lambda db, datas, user_id=None: (batches.append(len(datas)), real(db, datas, user_id))[1])

        response = client.post("/api/apis/import-har", json={"project_id": project_id, "previews": previews})

        assert (response.status_code, batches) == (200, [3])

    @pytest.mark.parametrize("preview, field", [
        ({"path": "/x", "fields": []}, "previews.0.method"),
        ({"method": "POST", "fields": []}, "previews.0.path"),
        ({"method": "POST", "path": "/x", "fields": [{}]}, "previews.0.fields.0.key"),
    ], ids=["no-method", "no-path", "field-without-key"])
    def test_a_preview_that_lacks_a_required_item_is_a_validation_error(self, app_client, preview, field):
        """勾选的预览项缺 method / path、字段缺 key：422。此前到解析时才炸，回 500"""
        response = app_client.client.post("/api/apis/import-har",
                                         json={"project_id": _add_project(app_client), "previews": [preview]})

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error" and field in response.json()["detail"]

    def test_an_api_that_cannot_be_built_is_reported_and_nothing_is_imported(self, app_client):
        """预览里的接口名超过列宽：400；整批不导入（此前是 500）"""
        client = app_client.client
        previews = _upload(client, json.dumps(CAPTURE).encode("utf-8")).json()["previews"]
        previews[0]["name"] = "长" * 101

        response = client.post("/api/apis/import-har", json={"project_id": _add_project(app_client), "previews": previews})

        assert response.status_code == 400, response.text
        assert response.json()["detail"] == ("POST /api/order/create 的名称超过 100 个字符（「" + "长" * 20 + "…」），"
                                             "在预览表里改短后再导入；这一批都没有导入")
        with app_client.factory() as db:
            assert db.query(models.ApiDefinition).count() == 0

    def test_a_preview_whose_path_is_too_long_is_reported_and_nothing_is_imported(self, app_client):
        """路径超过列宽（500）：400；整批不导入（此前是 500）"""
        preview = {"method": "POST", "path": "/" + "p" * 500, "fields": []}

        response = app_client.client.post("/api/apis/import-har",
                                          json={"project_id": _add_project(app_client), "previews": [preview]})

        assert response.status_code == 400, response.text
        detail = response.json()["detail"]
        assert detail.startswith("导入不了：") and "path String should have at most 500 characters" in detail
        assert detail.endswith("；这一批都没有导入")
        with app_client.factory() as db:
            assert db.query(models.ApiDefinition).count() == 0

    def test_a_cleared_name_falls_back_to_the_path_cut_to_the_column_width(self, app_client):
        """名称留空：退到路径，同样截到列宽"""
        path = "/api/" + "order/" * 30
        preview = _upload(app_client.client, json.dumps({"log": {"entries": [_request("POST", f"{SUT}{path}")]}}).encode()
                          ).json()["previews"][0]
        preview["name"] = ""

        response = app_client.client.post("/api/apis/import-har",
                                          json={"project_id": _add_project(app_client), "previews": [preview]})

        assert response.status_code == 200, response.text
        with app_client.factory() as db:
            assert db.query(models.ApiDefinition).one().name == path[:100]

    def test_reimporting_the_same_endpoints_skips_them_regardless_of_method_case(self, app_client):
        project_id = _add_project(app_client)
        client = app_client.client
        first = client.post("/api/apis/import-har", json={"project_id": project_id, "previews": PREVIEWS}).json()
        with app_client.factory() as db:
            # 手工维护过的数据：方法名存成了小写
            db.get(models.ApiDefinition, first["imported"][0]["id"]).method = "post"
            db.commit()

        response = client.post("/api/apis/import-har", json={"project_id": project_id, "previews": PREVIEWS})

        assert response.status_code == 200, response.text
        assert response.json() == {
            "message": "已导入 0 个接口，跳过 3 个",
            "imported": [],
            "skipped": [
                "POST /api/order/create（已导入过，编码 order_create_post）",
                "GET /api/order/list（已导入过，编码 order_list_get）",
                "POST /api/order/batch（已导入过，编码 order_batch_post）",
            ],
        }
        with app_client.factory() as db:
            assert {api.id for api in db.query(models.ApiDefinition)} == {item["id"] for item in first["imported"]}
        assert [entry[3] for entry in _audit_trail(app_client)] == ["HAR 导入3个接口", "HAR 导入0个接口"]

    def test_same_path_tail_under_another_prefix_is_renamed(self, app_client):
        project_id = _add_project(app_client)
        _add_api(app_client, project_id, code="Policy_policyPage_post", path="/api/Customer/Policy/policyPage")
        home = {"method": "POST", "path": "/api/Home/Policy/policyPage", "name": "首页保单分页", "fields": []}

        response = app_client.client.post("/api/apis/import-har", json={
            "project_id": project_id, "previews": [home]})

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["message"], body["skipped"]) == ("已导入 1 个接口", [])
        with app_client.factory() as db:
            imported = db.get(models.ApiDefinition, body["imported"][0]["id"])
            assert (imported.code, imported.path, imported.name) == (
                "Home_Policy_policyPage_post", "/api/Home/Policy/policyPage", "首页保单分页")

    def test_nothing_checked_is_rejected(self, app_client):
        response = app_client.client.post("/api/apis/import-har", json={"project_id": 1, "previews": []})

        assert response.status_code == 400
        assert response.json() == {"detail": "请至少勾选一个接口"}

    @pytest.mark.parametrize("payload, detail", [
        ({"project_id": 1}, "previews: Field required"),
        ({"previews": []}, "project_id: Field required"),
        ({"project_id": 1, "previews": {}}, "previews: Input should be a valid list"),
    ], ids=["no-previews", "no-project", "previews-not-a-list"])
    def test_invalid_request_is_422(self, app_client, payload, detail):
        response = app_client.client.post("/api/apis/import-har", json=payload)

        assert response.status_code == 422
        assert response.json() == {"code": "validation_error", "detail": detail}


# ==================== cURL ====================
_CURL_FORM_LOGIN = (
    "curl -X POST 'http://sut.local/api/login' \\\n"
    "  -H 'Content-Type: application/x-www-form-urlencoded' \\\n"
    "  --data-raw 'username=demo&remember=1'"
)
_CURL_UPLOAD = "curl 'http://sut.local/api/order/upload' -F 'order_id=123' -F 'file=@报关单.pdf'"
_CURL_LIST = "curl 'http://sut.local/api/list?page=1'"
_CURL_OPTIONS = "curl -X OPTIONS 'http://sut.local/api/x'"
# 续行符、空行分隔、一条坏命令、一条重复：浏览器「Copy as cURL」原样粘贴的形态
CURL_TEXT = "\n\n".join([_CURL_FORM_LOGIN, _CURL_UPLOAD, _CURL_OPTIONS, _CURL_LIST, _CURL_LIST])

CURL_PREVIEWS = [
    {
        "method": "POST", "path": "/api/login", "url": f"{SUT}/api/login", "name": "/api/login",
        "field_count": 2, "is_array_body": False, "content_type": "application/x-www-form-urlencoded",
        "fields": [
            {"key": "username", "field_type": "string", "default_value": "demo", "in": "body", "required": False},
            {"key": "remember", "field_type": "string", "default_value": "1", "in": "body", "required": False},
        ],
    },
    {
        "method": "POST", "path": "/api/order/upload", "url": f"{SUT}/api/order/upload", "name": "/api/order/upload",
        "field_count": 2, "is_array_body": False, "content_type": "multipart/form-data",
        "fields": [
            {"key": "order_id", "field_type": "string", "default_value": "123", "in": "body", "required": False},
            {"key": "file", "field_type": "file", "default_value": "", "in": "body", "required": False},
        ],
    },
    {
        "method": "GET", "path": "/api/list", "url": f"{SUT}/api/list?page=1", "name": "/api/list",
        "field_count": 1, "is_array_body": False, "content_type": "",
        "fields": [{"key": "page", "field_type": "string", "default_value": "1", "in": "query", "required": False}],
    },
]


class TestCurlPreview:
    """POST /api/apis/import-curl/preview：粘贴 cURL 文本，返回预览与解析不了的命令，不落库。"""

    def test_a_long_url_path_becomes_a_name_cut_to_the_column_width(self, app_client):
        """和 HAR 一样：预览里的名称截到列宽"""
        path = "/api/" + "order/" * 30

        preview = app_client.client.post("/api/apis/import-curl/preview",
                                         json={"text": f"curl -X POST '{SUT}{path}'"}).json()["previews"][0]

        assert (preview["path"], preview["name"]) == (path, path[:100])

    def test_previews_each_command_and_reports_the_broken_ones(self, app_client):
        response = app_client.client.post("/api/apis/import-curl/preview", json={"text": CURL_TEXT})

        assert response.status_code == 200, response.text
        assert response.json() == {
            "total": 3,
            "previews": CURL_PREVIEWS,
            "errors": ["第 3 条：跳过非业务方法 OPTIONS", "第 5 条：GET /api/list 重复，已跳过"],
        }
        with app_client.factory() as db:
            assert db.query(models.ApiDefinition).count() == 0

    @pytest.mark.parametrize("text", ["", "   "], ids=["empty", "blank"])
    def test_blank_text_is_rejected(self, app_client, text):
        response = app_client.client.post("/api/apis/import-curl/preview", json={"text": text})

        assert response.status_code == 400
        assert response.json() == {"detail": "请粘贴 cURL 命令"}

    @pytest.mark.parametrize("payload, detail", [
        ({}, "text: Field required"),
        ({"text": None}, "text: Input should be a valid string"),
    ], ids=["no-text", "null-text"])
    def test_invalid_request_is_422(self, app_client, payload, detail):
        response = app_client.client.post("/api/apis/import-curl/preview", json=payload)

        assert response.status_code == 422
        assert response.json() == {"code": "validation_error", "detail": detail}


class TestCurlImport:
    """POST /api/apis/import-curl：把勾选的预览项落库（结构与 HAR 一致）。"""

    def test_imports_checked_previews_with_content_type_and_file_fields(self, app_client):
        project_id = _add_project(app_client)
        group_id = _add_group(app_client, project_id, "cURL 导入")
        client = app_client.client
        previews = client.post("/api/apis/import-curl/preview", json={"text": CURL_TEXT}).json()["previews"]
        previews.append({  # 预览项结构与 HAR 一致：数组请求体
            "method": "POST", "path": "/api/order/batch", "url": f"{SUT}/api/order/batch",
            "name": "批量建单", "field_count": 1, "is_array_body": True, "content_type": "application/json",
            "fields": [{"key": "bl_no", "field_type": "string", "default_value": "BL001", "in": "body"}],
        })

        response = client.post("/api/apis/import-curl", json={
            "project_id": project_id, "group_id": group_id, "previews": previews})

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["message"] == "已导入 4 个接口"
        assert body["skipped"] == []
        assert [(item["method"], item["path"], item["fields"]) for item in body["imported"]] == [
            ("POST", "/api/login", 2), ("POST", "/api/order/upload", 2),
            ("GET", "/api/list", 1), ("POST", "/api/order/batch", 1),
        ]
        with app_client.factory() as db:
            rows = {api.path: api for api in db.query(models.ApiDefinition)}
            assert {item["id"] for item in body["imported"]} == {api.id for api in rows.values()}
            assert {path: api.code for path, api in rows.items()} == {
                "/api/login": "api_login_post", "/api/order/upload": "order_upload_post",
                "/api/list": "api_list_get", "/api/order/batch": "order_batch_post"}
            # cURL 声明的请求体类型落库到 headers_template；没有请求体的 GET 为空
            assert {path: api.headers_template for path, api in rows.items()} == {
                "/api/login": {"Content-Type": "application/x-www-form-urlencoded"},
                "/api/order/upload": {"Content-Type": "multipart/form-data"},
                "/api/list": {}, "/api/order/batch": {"Content-Type": "application/json"},
            }
            assert (rows["/api/order/batch"].request_template, rows["/api/order/upload"].request_template) == ([], {})
            # -F 'file=@…' 是文件字段：类型 file、默认值留空
            assert _field_rows(rows["/api/order/upload"]) == [
                ("order_id", "", "string", False, "123", "body参数", 0),
                ("file", "", "file", False, "", "body参数", 1),
            ]
            assert _field_rows(rows["/api/login"]) == [
                ("username", "", "string", False, "demo", "body参数", 0),
                ("remember", "", "string", False, "1", "body参数", 1),
            ]
            assert {(api.project_id, api.group_id, api.created_by) for api in rows.values()} == {
                (project_id, group_id, app_client.user.id)}
        assert _audit_trail(app_client) == [("create", "api", None, "cURL 导入4个接口", "tester")]

    def test_the_checked_previews_are_written_in_one_batch(self, app_client, monkeypatch):
        project_id = _add_project(app_client)
        client = app_client.client
        previews = client.post("/api/apis/import-curl/preview", json={"text": CURL_TEXT}).json()["previews"]
        batches, real = [], crud.create_apis
        monkeypatch.setattr(crud, "create_apis",
                            lambda db, datas, user_id=None: (batches.append(len(datas)), real(db, datas, user_id))[1])

        response = client.post("/api/apis/import-curl", json={"project_id": project_id, "previews": previews})

        assert (response.status_code, batches) == (200, [len(previews)])

    @pytest.mark.parametrize("preview, field", [
        ({"path": "/x", "fields": []}, "previews.0.method"),
        ({"method": "POST", "path": "/x", "fields": [{"field_type": "string"}]}, "previews.0.fields.0.key"),
    ], ids=["no-method", "field-without-key"])
    def test_a_preview_that_lacks_a_required_item_is_a_validation_error(self, app_client, preview, field):
        """与 HAR 导入同构：缺 method / path、字段缺 key 是 422，不是 500"""
        response = app_client.client.post("/api/apis/import-curl",
                                         json={"project_id": _add_project(app_client), "previews": [preview]})

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error" and field in response.json()["detail"]

    def test_an_overlong_edited_name_is_reported_with_the_preview_it_belongs_to(self, app_client):
        """预览表里把名称改长了：400，点名是哪一条（和 HAR 导入同一处）"""
        client = app_client.client
        preview = client.post("/api/apis/import-curl/preview",
                              json={"text": f"curl -X POST '{SUT}/api/order/create'"}).json()["previews"][0]
        preview["name"] = "长" * 101

        response = client.post("/api/apis/import-curl",
                               json={"project_id": _add_project(app_client), "previews": [preview]})

        assert response.status_code == 400
        assert response.json()["detail"] == ("POST /api/order/create 的名称超过 100 个字符（「" + "长" * 20 + "…」），"
                                             "在预览表里改短后再导入；这一批都没有导入")
        with app_client.factory() as db:
            assert db.query(models.ApiDefinition).count() == 0

    def test_selecting_the_same_preview_twice_imports_it_once(self, app_client):
        project_id = _add_project(app_client)
        create = {"method": "POST", "path": "/api/order/create", "name": "创建订单", "fields": []}

        response = app_client.client.post("/api/apis/import-curl", json={
            "project_id": project_id, "previews": [create, deepcopy(create)]})

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["message"] == "已导入 1 个接口，跳过 1 个"
        assert body["skipped"] == ["POST /api/order/create（本次导入重复勾选）"]
        assert [(item["path"], item["fields"]) for item in body["imported"]] == [("/api/order/create", 0)]
        with app_client.factory() as db:
            api = db.query(models.ApiDefinition).one()
            assert (api.id, api.code, api.project_id, api.group_id) == (
                body["imported"][0]["id"], "order_create_post", project_id, None)

    def test_codes_already_taken_are_skipped_or_renamed_as_in_har_import(self, app_client):
        """编码占用查询对 cURL 导入同样生效：同一个接口再导一次跳过；编码被别的接口占了就换名"""
        project_id = _add_project(app_client)
        _add_api(app_client, project_id, code="Policy_policyPage_post", path="/api/Customer/Policy/policyPage")
        create = {"method": "POST", "path": "/api/order/create", "name": "创建订单", "fields": []}
        home = {"method": "POST", "path": "/api/Home/Policy/policyPage", "name": "首页保单分页", "fields": []}
        client = app_client.client

        first = client.post("/api/apis/import-curl", json={"project_id": project_id, "previews": [create, home]})
        again = client.post("/api/apis/import-curl", json={"project_id": project_id, "previews": [create]})

        assert first.status_code == 200, first.text
        assert (first.json()["message"], first.json()["skipped"]) == ("已导入 2 个接口", [])
        assert again.status_code == 200, again.text
        assert again.json() == {
            "message": "已导入 0 个接口，跳过 1 个", "imported": [],
            "skipped": ["POST /api/order/create（已导入过，编码 order_create_post）"]}
        with app_client.factory() as db:
            assert {api.path: api.code for api in db.query(models.ApiDefinition)} == {
                "/api/Customer/Policy/policyPage": "Policy_policyPage_post",
                "/api/order/create": "order_create_post",
                "/api/Home/Policy/policyPage": "Home_Policy_policyPage_post"}

    def test_nothing_checked_is_rejected(self, app_client):
        response = app_client.client.post("/api/apis/import-curl", json={"project_id": 1, "previews": []})

        assert response.status_code == 400
        assert response.json() == {"detail": "请至少勾选一个接口"}

    def test_invalid_request_is_422(self, app_client):
        response = app_client.client.post("/api/apis/import-curl", json={"previews": []})

        assert response.status_code == 422
        assert response.json() == {"code": "validation_error", "detail": "project_id: Field required"}


# ==================== POST /{api_id}/import-fields ====================
FIELDS_SPEC = {
    "openapi": "3.0.0",
    "paths": {
        "/api/other": {"post": {"summary": "别的接口"}},
        "api/order/create": {  # 与库里接口的路径只差一个前导斜杠
            "get": {"summary": "同路径的查询"},
            "POST": {
                "summary": "创建订单",
                "parameters": [{"$ref": "#/components/parameters/Channel"}],
                "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Order"}}}},
            },
        },
    },
    "components": {
        "schemas": {"Order": ORDER_SCHEMA},
        "parameters": {"Channel": {"in": "query", "name": "channel", "description": "渠道",
                                   "schema": {"type": "string", "default": "web"}}},
    },
}
SPEC_FIELDS = [
    {"key": "channel", "label": "渠道", "field_type": "string", "required": False,
     "default_value": "web", "remark": "query参数：渠道", "sort_order": 0},
    {"key": "bl_no", "label": "提单号", "field_type": "string", "required": True,
     "default_value": "BL001", "remark": "提单号", "sort_order": 1},
    {"key": "amount", "label": "", "field_type": "string", "required": False,
     "default_value": "100.5", "remark": "", "sort_order": 2},
]
STORED_FIELDS = [{"key": "old", "field_type": "string", "default_value": "x"}]
STORED_ROWS = [("old", None, "string", False, "x", None, 0)]


class TestImportFields:
    """POST /api/apis/{api_id}/import-fields：按 method + path 在文档里找 operation，返回字段清单，不落库。"""

    def _import_fields(self, client, api_id, method, path, spec=FIELDS_SPEC):
        return client.post(f"/api/apis/{api_id}/import-fields",
                           json={"method": method, "path": path, "spec": spec})

    def test_locates_the_operation_by_the_apis_own_method_and_path(self, app_client):
        project_id = _add_project(app_client)
        api_id = _add_api(app_client, project_id, method="post", fields=STORED_FIELDS)

        response = self._import_fields(app_client.client, api_id, method="", path="")

        assert response.status_code == 200, response.text
        # 方法不分大小写、路径不分前导斜杠；同路径下的其它方法不算
        assert response.json() == {"matched": True, "method": "POST", "path": "api/order/create",
                                   "operation_summary": "创建订单", "fields": SPEC_FIELDS}
        with app_client.factory() as db:
            assert _field_rows(db.get(models.ApiDefinition, api_id)) == STORED_ROWS  # 只解析，不落库

    def test_request_method_and_path_decide_which_operation_to_read(self, app_client):
        project_id = _add_project(app_client)
        api_id = _add_api(app_client, project_id, method="GET", path="/api/somewhere-else", fields=STORED_FIELDS)

        response = self._import_fields(app_client.client, api_id, method="post", path="/api/order/create")

        assert response.status_code == 200, response.text
        # 回显的是文档里的路径写法（前导斜杠可有可无）
        assert response.json() == {"matched": True, "method": "POST", "path": "api/order/create",
                                   "operation_summary": "创建订单", "fields": SPEC_FIELDS}

    def test_swagger_2_body_parameters_are_extracted(self, app_client):
        project_id = _add_project(app_client)
        api_id = _add_api(app_client, project_id)
        spec = {"swagger": "2.0", "definitions": {"Order": ORDER_SCHEMA}, "paths": {"/api/order/create": {"post": {
            "parameters": [{"in": "body", "name": "body", "schema": {"$ref": "#/definitions/Order"}}],
        }}}}

        response = self._import_fields(app_client.client, api_id, "POST", "/api/order/create", spec)

        assert response.status_code == 200, response.text
        # Swagger 2.0 的 body 参数走 definitions；没有 summary / operationId 时接口名退到路径
        assert response.json() == {"matched": True, "method": "POST", "path": "/api/order/create",
                                   "operation_summary": "/api/order/create", "fields": [
              {"key": "bl_no", "label": "提单号", "field_type": "string", "required": True,
               "default_value": "BL001", "remark": "提单号", "sort_order": 0},
              {"key": "amount", "label": "", "field_type": "string", "required": False,
               "default_value": "100.5", "remark": "", "sort_order": 1}]}

    @pytest.mark.parametrize("operation, summary", [
        ({"summary": "创建订单", "operationId": "createOrder"}, "创建订单"),
        ({"operationId": "createOrder"}, "createOrder"),
        ({"description": "只有描述"}, "/api/order/create"),
    ], ids=["summary", "operation-id", "path"])
    def test_summary_falls_back_from_summary_to_operation_id_to_path(self, app_client, operation, summary):
        project_id = _add_project(app_client)
        api_id = _add_api(app_client, project_id)
        spec = {"openapi": "3.0.0", "paths": {"/api/order/create": {"post": operation}}}

        response = self._import_fields(app_client.client, api_id, "POST", "/api/order/create", spec)

        assert response.status_code == 200, response.text
        assert response.json() == {"matched": True, "method": "POST", "path": "/api/order/create",
                                   "operation_summary": summary, "fields": []}

    @pytest.mark.parametrize("method, spec", [
        ("delete", {"openapi": "3.0.0", "paths": None}),
        ("delete", {"openapi": "3.0.0"}),
        ("delete", {"openapi": "3.0.0", "paths": {
            "/api/order/create": "不是对象的路径项",
            "/api/wrong": {"post": {"summary": "路径不同"}},
        }}),
        # 方法对上了但 operation 不是对象：同样按没找到处理
        ("post", {"openapi": "3.0.0", "paths": {"/api/order/create": {"post": "不是对象的 operation"}}}),
    ], ids=["null-paths", "no-paths", "nothing-matches", "operation-not-an-object"])
    def test_nothing_usable_in_the_document_reports_unmatched(self, app_client, method, spec):
        project_id = _add_project(app_client)
        api_id = _add_api(app_client, project_id)

        response = self._import_fields(app_client.client, api_id, method, path="", spec=spec)

        assert response.status_code == 200, response.text
        # 没找到：回显解析出的目标（路径退到接口自己的），字段为空
        assert response.json() == {"matched": False, "method": method.upper(), "path": "/api/order/create",
                                   "operation_summary": None, "fields": []}

    @pytest.mark.parametrize("operation, fragment", [
        ({"parameters": {"p": {"name": "p"}}}, "parameters 应是列表，实际是对象"),
        ({"parameters": "oops"}, "parameters 应是列表，实际是字符串"),
        ({"requestBody": False}, "requestBody 应是对象，实际是bool"),
        ({"requestBody": {"content": []}}, "requestBody.content 应是对象，实际是列表"),
        ({"requestBody": {"content": {"application/json": []}}}, "requestBody 的内容定义应是对象，实际是列表"),
        ({"requestBody": {"content": {"application/json": {"schema": False}}}},
         "requestBody 的 schema 应是对象，实际是bool"),
        ({"requestBody": {"content": {"application/json": {"schema": {"properties": "x"}}}}},
         "schema.properties 应是对象，实际是字符串"),
    ], ids=["parameters-object", "parameters-string", "request-body-false", "content-list",
            "media-type-list", "schema-false", "properties-string"])
    def test_an_operation_whose_shape_is_wrong_is_rejected(self, app_client, operation, fragment):
        """定位到的操作形状不对：400 并说清是哪里，和 /import 同口径。此前这里没接住：有的回
        「匹配成功、0 个字段」（用户确认覆盖，接口的字段就被清空了），有的 500"""
        project_id = _add_project(app_client)
        api_id = _add_api(app_client, project_id, fields=STORED_FIELDS)

        response = self._import_fields(app_client.client, api_id, "POST", "/api/order/create",
                                       spec={"openapi": "3.0.0", "paths": {"/api/order/create": {"post": operation}}})

        assert response.status_code == 400
        assert response.json() == {"detail": f"OpenAPI 文档格式不对：路径 /api/order/create 的 POST：{fragment}；"
                                             "没有导入任何接口"}

    @pytest.mark.parametrize("paths", [[1, 2], "不是对象"], ids=["list", "string"])
    def test_paths_that_are_not_an_object_are_rejected(self, app_client, paths):
        api_id = _add_api(app_client, _add_project(app_client))

        response = self._import_fields(app_client.client, api_id, "POST", "", spec={"openapi": "3.0.0", "paths": paths})

        assert response.status_code == 400
        assert response.json()["detail"].startswith("OpenAPI 文档格式不对：paths 应是对象")

    def test_text_that_is_not_text_is_returned_as_text(self, app_client):
        """summary 是数字：回显成文本（此前响应校验不过，500）"""
        api_id = _add_api(app_client, _add_project(app_client))
        spec = {"openapi": "3.0.0", "paths": {"/api/order/create": {"post": {"summary": 5}}}}

        response = self._import_fields(app_client.client, api_id, "POST", "/api/order/create", spec)

        assert response.status_code == 200
        assert response.json()["operation_summary"] == "5"

    def test_unknown_api_is_404(self, app_client):
        response = self._import_fields(app_client.client, 999, "POST", "/api/order/create")

        assert response.status_code == 404
        assert response.json() == {"detail": "接口不存在"}

    @pytest.mark.parametrize("payload, detail", [
        ({"path": "/x", "spec": {}}, "method: Field required"),
        ({"method": "GET", "spec": {}}, "path: Field required"),
        ({"method": "GET", "path": "/x"}, "spec: Field required"),
    ], ids=["no-method", "no-path", "no-spec"])
    def test_invalid_request_is_422(self, app_client, payload, detail):
        response = app_client.client.post("/api/apis/1/import-fields", json=payload)

        assert response.status_code == 422
        assert response.json() == {"code": "validation_error", "detail": detail}


# ==================== POST /{api_id}/debug ====================
LOGIN_CONFIG = {
    "login_path": "/api/login",
    "login_body": {"username": "u", "password": "p"},
    "token_jsonpath": "$.data.token",
    "auth_header_name": "Authorization",
    "auth_header_value_template": "Bearer ${token}",
}
LOGIN_OK = {"code": 200, "data": {"token": "TKN"}}


def _debug(client, api_id, env_id, **extra):
    return client.post(f"/api/apis/{api_id}/debug", json={"env_id": env_id, **extra})


@pytest.fixture(scope="module")
def rsa_pair():
    """现场生成一对 2048 位 RSA 密钥（与海关 requestCipher 协议同规格）；仓库里没有可用的测试密钥。"""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_pem = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    private_pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    return public_pem, private_pem


class TestDebug:
    """POST /api/apis/{api_id}/debug：在指定环境上发一次请求，回显请求 / 响应详情。"""

    def test_unknown_api_is_404(self, app_client):
        response = _debug(app_client.client, 999, env_id=1)

        assert response.status_code == 404
        assert response.json() == {"detail": "接口不存在"}

    def test_unknown_environment_is_404(self, app_client):
        project_id = _add_project(app_client)
        api_id = _add_api(app_client, project_id)

        response = _debug(app_client.client, api_id, env_id=999)

        assert response.status_code == 404
        assert response.json() == {"detail": "环境不存在"}

    @pytest.mark.parametrize("method, wire", [
        ("PUT", {"json": {"bl_no": "BL001"}}),
        ("patch", {"json": {"bl_no": "BL001"}}),
        ("delete", {"params": {"bl_no": "BL001"}}),          # DELETE 的入参走查询串，和 GET 一样
    ])
    def test_other_methods_are_sent_as_defined(self, app_client, sut, method, wire):
        """接口编辑里选的、Swagger / HAR / cURL 导入进来的 PUT / DELETE / PATCH：按它自己的方法发。
        此前调试直接拒绝（执行时则一律按 POST 发）"""
        project_id = _add_project(app_client)
        api_id = _add_api(app_client, project_id, method=method)
        env_id = _add_environment(app_client, project_id)
        sut.replies = [_WireResponse({"code": 200, "data": {"id": 9}})]

        response = _debug(app_client.client, api_id, env_id)

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["method"], body["ok"]) == (method.upper(), True)
        assert sut.calls == [{"method": method.upper(), "url": f"{SUT}/api/order/create",
                              "headers": {"Content-Type": "application/json"}, "timeout": 15, **wire}]

    def test_a_201_is_a_success_and_is_reported_as_201(self, app_client, sut):
        """此前只认 HTTP 200：PUT / POST 常回的 201 被当成请求失败，拿到手的状态码还一律写成 200"""
        project_id = _add_project(app_client)
        api_id = _add_api(app_client, project_id, method="PUT")
        env_id = _add_environment(app_client, project_id)
        sut.replies = [_WireResponse({"id": 9}, status_code=201)]

        response = _debug(app_client.client, api_id, env_id)

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["response_status"], body["response_body"], body["ok"], body["error"]) == (
            201, {"id": 9}, True, None)

    def test_an_empty_204_is_a_success(self, app_client, sut):
        """DELETE 常回 204、没有响应体：也算成功，原文放 text"""
        project_id = _add_project(app_client)
        api_id = _add_api(app_client, project_id, method="DELETE")
        env_id = _add_environment(app_client, project_id)
        reply = _WireResponse(None, status_code=204)
        reply.text = ""
        sut.replies = [reply]

        response = _debug(app_client.client, api_id, env_id)

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["response_status"], body["response_body"], body["ok"]) == (204, {"text": ""}, True)

    def test_env_id_is_required(self, app_client):
        response = app_client.client.post("/api/apis/1/debug", json={})

        assert response.status_code == 422
        assert response.json() == {"code": "validation_error", "detail": "env_id: Field required"}

    def test_post_logs_in_then_sends_the_body_built_from_fields(self, app_client, sut):
        project_id = _add_project(app_client)
        api_id = _add_api(app_client, project_id, fields=[
            {"key": "bl_no", "field_type": "string", "default_value": "BL001"},
            {"key": "amount", "field_type": "int", "default_value": "100"},
        ], headers_template={"X-Api": "2", "X-Tenant": "api"})
        env_id = _add_environment(app_client, project_id, login_config=LOGIN_CONFIG,
                                  common_headers={"X-Env": "1", "X-Tenant": "env"}, timeout=7)
        sut.replies = [_WireResponse(LOGIN_OK), _WireResponse({"code": 200, "data": {"id": 9}})]

        response = _debug(app_client.client, api_id, env_id)

        assert response.status_code == 200, response.text
        body = response.json()
        assert {key: value for key, value in body.items() if key not in ("response_time_ms", "started_at")} == {
            "api_id": api_id, "api_name": "创建订单", "method": "POST", "path": "/api/order/create",
            # 环境公共头 + 登录 token + 接口自己的头；同名的以接口为准
            "request_headers": {"X-Env": "1", "X-Tenant": "api", "Authorization": "Bearer TKN", "X-Api": "2"},
            "request_body": {"bl_no": "BL001", "amount": 100},
            "response_status": 200, "response_body": {"code": 200, "data": {"id": 9}},
            "ok": True, "login_failed": False, "error": None, "cipher": None,
        }
        assert isinstance(body["response_time_ms"], int) and body["response_time_ms"] >= 0
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", body["started_at"])
        # 先登录（带占位鉴权头跳过验证码），再带着 token、按环境超时发业务请求
        assert sut.calls == [
            {"method": "POST", "url": f"{SUT}/api/login", "timeout": 10,
             "headers": {"X-Env": "1", "X-Tenant": "env", "Authorization": "skip-captcha-placeholder"},
             "json": {"username": "u", "password": "p"}},
            {"method": "POST", "url": f"{SUT}/api/order/create", "timeout": 7,
             "headers": {"X-Env": "1", "X-Tenant": "api", "Authorization": "Bearer TKN", "X-Api": "2"},
             "json": {"bl_no": "BL001", "amount": 100}},
        ]
        with app_client.factory() as db:
            # 调试是一次性请求：不产生执行记录，也不记操作日志
            assert db.query(models.ExecutionRecord).count() == 0
            assert db.query(models.OperationLog).count() == 0

    def test_get_sends_the_field_values_as_query_parameters(self, app_client, sut):
        project_id = _add_project(app_client)
        api_id = _add_api(app_client, project_id, method="GET", path="/api/order/list", code="order_list", fields=[
            {"key": "page", "field_type": "int", "default_value": "2"},
            {"key": "keyword", "field_type": "string", "default_value": ""},
            {"key": "trace", "field_type": "string", "default_value": 'upper(s="abc")'},
        ])
        env_id = _add_environment(app_client, project_id)  # 未配登录：不发登录请求
        sut.replies = [_WireResponse({"code": 200, "data": []})]

        response = _debug(app_client.client, api_id, env_id)

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["ok"] is True
        # 字段默认值里的内置函数在发送前求值
        assert body["request_body"] == {"page": 2, "keyword": "", "trace": "ABC"}
        assert sut.calls == [{"method": "GET", "url": f"{SUT}/api/order/list", "timeout": 15,
                              "headers": {"Content-Type": "application/json"},
                              "params": {"page": 2, "keyword": "", "trace": "ABC"}}]

    def test_form_api_is_sent_url_encoded(self, app_client, sut):
        project_id = _add_project(app_client)
        api_id = _add_api(app_client, project_id, path="/api/precheck", code="precheck_post",
                          headers_template={"Content-Type": "application/x-www-form-urlencoded"},
                          fields=[{"key": "order_no", "field_type": "string", "default_value": "YHL1"}])
        env_id = _add_environment(app_client, project_id)
        sut.replies = [_WireResponse({"code": 200, "data": "ok"})]

        response = _debug(app_client.client, api_id, env_id)

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["ok"] is True
        # 接口声明的表单编码盖掉环境默认的 JSON 头，请求体按表单编码发送
        assert body["request_headers"] == {"Content-Type": "application/x-www-form-urlencoded"}
        assert sut.calls == [{"method": "POST", "url": f"{SUT}/api/precheck", "timeout": 15,
                              "headers": {"Content-Type": "application/x-www-form-urlencoded"},
                              "data": {"order_no": "YHL1"}}]

    def test_body_override_replaces_the_fields_and_evaluates_functions(self, app_client, sut):
        project_id = _add_project(app_client)
        api_id = _add_api(app_client, project_id, fields=[
            {"key": "bl_no", "field_type": "string", "default_value": "BL001"},
            {"key": "count", "field_type": "int", "default_value": "1"},
            {"key": "enabled", "field_type": "bool", "default_value": "false"},
        ])
        env_id = _add_environment(app_client, project_id)
        sut.replies = [_WireResponse({"code": 200})]
        expected = {"bl_no": "BL999", "count": 12, "enabled": True, "stamp": "900150983cd24fb0d6963f7d28e17f72"}

        response = _debug(app_client.client, api_id, env_id, body_override={
            "bl_no": "BL999", "count": "12", "enabled": "true", "stamp": 'md5(s="abc")'})

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["ok"] is True
        # 覆盖值按字段类型还原（int / bool），内置函数已求值
        assert body["request_body"] == expected
        assert sut.calls[0]["json"] == expected
        with app_client.factory() as db:
            # 覆写只作用于这一次请求，接口上的字段不变
            assert [field.default_value for field in db.get(models.ApiDefinition, api_id).fields] == [
                "BL001", "1", "false"]

    @pytest.mark.parametrize("where", ["override", "field_default"])
    def test_a_function_that_cannot_be_evaluated_is_reported_and_nothing_is_sent(self, app_client, sut, where):
        project_id = _add_project(app_client)
        broken = 'random_int(min="x", max="y")'
        api_id = _add_api(app_client, project_id, fields=[{
            "key": "n", "field_type": "int",
            "default_value": broken if where == "field_default" else "1"}])
        env_id = _add_environment(app_client, project_id, login_config=LOGIN_CONFIG)
        sut.replies = [_WireResponse(LOGIN_OK)]  # 登录成功；业务请求不应发出
        extra = {"body_override": {"n": broken}} if where == "override" else {}

        response = _debug(app_client.client, api_id, env_id, **extra)

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["ok"], body["login_failed"]) == (False, False)
        assert body["error"].startswith("示例值函数 random_int() 求值失败")
        assert (body["request_headers"], body["request_body"], body["response_status"], body["response_body"]) == (
            {}, {}, 0, None)
        assert [call["url"] for call in sut.calls] == [f"{SUT}/api/login"]

    def test_login_failure_is_reported_and_the_api_request_is_not_sent(self, app_client, sut):
        project_id = _add_project(app_client)
        api_id = _add_api(app_client, project_id)
        env_id = _add_environment(app_client, project_id, login_config=LOGIN_CONFIG)
        # token 在顶层，$.data.token 取不到（2026-12-04 线上案例）
        sut.replies = [_WireResponse({"token": "T" * 40, "user": {"id": 1}})]

        response = _debug(app_client.client, api_id, env_id)

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["ok"], body["login_failed"]) == (False, True)
        assert body["error"].startswith("登录失败：") and "token_jsonpath=$.data.token" in body["error"]
        assert (body["request_headers"], body["request_body"], body["response_status"], body["response_body"]) == (
            {}, {}, 0, None)
        assert len(sut.calls) == 1

    def test_non_2xx_response_is_shown_with_its_status(self, app_client, sut):
        project_id = _add_project(app_client)
        api_id = _add_api(app_client, project_id)
        env_id = _add_environment(app_client, project_id, timeout=0)  # 0 / 空 → 默认 15 秒
        sut.replies = [_WireResponse({"code": 500, "msg": "下游超时"}, status_code=502)]

        response = _debug(app_client.client, api_id, env_id)

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["ok"], body["login_failed"], body["response_status"]) == (False, False, 502)
        assert body["response_body"] == {"error": body["error"]}
        assert "状态码:502" in body["error"] and "下游超时" in body["error"]
        assert body["request_body"] == {"bl_no": "BL001"}  # 发出去的请求照常回显，便于对照
        assert sut.calls[0]["timeout"] == 15

    def test_business_error_keeps_the_real_response_body(self, app_client, sut):
        project_id = _add_project(app_client)
        api_id = _add_api(app_client, project_id)
        env_id = _add_environment(app_client, project_id)
        real = {"code": 40001, "msg": "余额不足", "data": {"id": 7}}
        sut.replies = [_WireResponse(real)]

        response = _debug(app_client.client, api_id, env_id)

        assert response.status_code == 200, response.text
        body = response.json()
        # HTTP 200 但业务码不是成功码：响应体原样带回，原因进 error
        assert (body["response_status"], body["response_body"], body["ok"]) == (200, real, False)
        assert "40001" in body["error"] and "余额不足" in body["error"]

    def test_timeout_is_reported_as_status_zero(self, app_client, sut):
        project_id = _add_project(app_client)
        api_id = _add_api(app_client, project_id)
        env_id = _add_environment(app_client, project_id)
        sut.replies = [requests.exceptions.ReadTimeout("read timed out")]

        response = _debug(app_client.client, api_id, env_id)

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["response_status"], body["ok"], body["login_failed"]) == (0, False, False)
        assert "接口请求超时" in body["error"]
        assert body["response_body"] == {"error": body["error"]}

    def test_file_fields_are_uploaded_from_the_file_center_and_left_out_of_the_json_body(
            self, app_client, sut, tmp_path, monkeypatch):
        project_id = _add_project(app_client)
        physical = tmp_path / "files" / "ab" / "abc123"
        physical.parent.mkdir(parents=True)
        content = b"%PDF-1.4 fake"
        physical.write_bytes(content)
        with app_client.factory() as db:
            stored = models.TestFile(project_id=project_id, name="报关单.pdf", original_name="报关单.pdf",
                                     content_type="application/pdf", size=len(content),
                                     sha256="ab" + "0" * 62, storage_path="files/ab/abc123", ref_count=1)
            db.add(stored)
            db.commit()
            file_id = stored.id
        # 文件中心的物理目录指到临时目录，不碰仓库里的 uploads/
        monkeypatch.setattr(request_sender, "resolve_physical_path", lambda storage_path: tmp_path / storage_path)
        api_id = _add_api(app_client, project_id, path="/api/order/upload", code="order_upload",
                          headers_template={"Content-Type": "multipart/form-data"}, fields=[
                              {"key": "order_id", "field_type": "string", "default_value": "351258043645689856"},
                              {"key": "file", "field_type": "file", "default_value": str(file_id)}])
        env_id = _add_environment(app_client, project_id, common_headers={"X-Env": "1"})
        sut.replies = [_WireResponse({"code": 200, "data": "上传成功"})]

        response = _debug(app_client.client, api_id, env_id)

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["ok"] is True
        # file 字段不进 JSON 体，单独按 file_id 从文件中心取文件走 multipart
        assert body["request_body"] == {"order_id": "351258043645689856"}
        assert body["request_headers"] == {"X-Env": "1", "Content-Type": "multipart/form-data"}
        assert sut.calls == [{"method": "POST", "url": f"{SUT}/api/order/upload", "timeout": 15,
                              "headers": {"X-Env": "1"},  # multipart 期间摘掉 Content-Type，boundary 由 requests 生成
                              "data": {"order_id": "351258043645689856"},
                              "files": [("file", ("报关单.pdf", content, "application/pdf"))]}]

    def test_encrypted_api_reports_the_ciphertext_that_was_sent(self, app_client, sut, rsa_pair):
        public_pem, private_pem = rsa_pair
        project_id = _add_project(app_client)
        api_id = _add_api(app_client, project_id, path="/api/v1/customs/batchSubmit", code="batchSubmit",
                          crypto_config={"request": {"enabled": True, "key": "customs"}},
                          fields=[{"key": "bizNo", "field_type": "string", "default_value": "BIZ-1"}])
        env_id = _add_environment(app_client, project_id, cipher_config={
            "key_pairs": [{"name": "customs", "public_key": public_pem, "private_key": private_pem}]})
        sut.replies = [_WireResponse({"code": 200})]

        response = _debug(app_client.client, api_id, env_id)

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["ok"] is True
        assert body["request_body"] == {"bizNo": "BIZ-1"}  # 回显的是明文
        assert set(body["cipher"]) == {"request"}
        ciphertext = body["cipher"]["request"]
        assert sut.calls[0]["json"] == {"requestCipher": ciphertext}  # 线上发的是信封
        assert json.loads(decrypt_from_base64(ciphertext, private_pem)) == {"bizNo": "BIZ-1"}

    def test_a_failing_session_close_does_not_lose_the_debug_result(self, app_client, sut, monkeypatch):
        def broken_close(_session):
            raise RuntimeError("close failed")

        monkeypatch.setattr(requests.Session, "close", broken_close)
        project_id = _add_project(app_client)
        api_id = _add_api(app_client, project_id)
        env_id = _add_environment(app_client, project_id)
        sut.replies = [_WireResponse({"code": 200})]

        response = _debug(app_client.client, api_id, env_id)

        assert response.status_code == 200, response.text
        assert response.json()["ok"] is True


class TestLoginRequired:
    """导入与调试都要登录：拿掉登录替身后，本文件的每个端点一律 401。"""

    @pytest.mark.parametrize("send", [
        lambda client: client.post("/api/apis/import", json={"project_id": 1, "spec": {}}),
        lambda client: _upload(client, b"{}"),
        lambda client: client.post("/api/apis/import-har", json={"project_id": 1, "previews": []}),
        lambda client: client.post("/api/apis/import-curl/preview", json={"text": "curl x"}),
        lambda client: client.post("/api/apis/import-curl", json={"project_id": 1, "previews": []}),
        lambda client: client.post("/api/apis/1/import-fields",
                                   json={"method": "GET", "path": "/x", "spec": {}}),
        lambda client: client.post("/api/apis/1/debug", json={"env_id": 1}),
    ], ids=["import", "har-preview", "har-import", "curl-preview", "curl-import", "import-fields", "debug"])
    def test_requests_without_a_login_are_rejected(self, app_client, send):
        app_client.app.dependency_overrides.pop(app_client.get_current_user)

        response = send(app_client.client)

        assert response.status_code == 401
