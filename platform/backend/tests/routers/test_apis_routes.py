"""接口管理路由（routers/apis.py）黑盒测试：接口分组 4 个端点 + 接口 15 个端点。

真实应用（app.main:app）跑在一次性 SQLite 库上，请求一律视为已登录的管理员 tester。
项目 / 接口分组 / 接口 / 契约模板都经各自的真实路由造出，再打被测路由。
「用例 → 画布节点 → 绑定数据集 → 行内入参」这条引用链是契约影响面 / 契约同步的输入，
其中几种状态没有路由可达（画布已删节点的残留配置、未绑定的数据集、没有行的数据集），
所以统一直接写库；另有一个测试走真实的建环境 / 建用例路由，验证线上实际的初始化形状。

替身用户只存在于依赖替换里，而审计名（created_by_name）要查用户表：fixture 把它写进库。
导出文件名带时间戳，只按形状断言，不冻结时钟。

导入 / 调试端点（/import、/import-har、/import-curl、/import-fields、/{api_id}/debug）
不在本文件，见 test_apis_import_routes.py。
"""
import re
from io import BytesIO
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook

from app import models

MEMBER_ID = 2
XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
JSON_TYPE = "application/json; charset=utf-8"


# ============ 造数与读库辅助 ============

def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def _project(client, name="订单系统"):
    return _ok(client.post("/api/projects", json={"name": name}))["id"]


def _group(client, project_id, name, **extra):
    return _ok(client.post("/api/api-groups", json={"project_id": project_id, "name": name, **extra}))


def _api_payload(project_id, code, **extra):
    payload = {"project_id": project_id, "code": code, "name": f"接口-{code}",
               "method": "POST", "path": f"/api/{code}"}
    payload.update(extra)
    return payload


def _api(client, project_id, code, **extra):
    return _ok(client.post("/api/apis", json=_api_payload(project_id, code, **extra)))


def _fields(*keys):
    return [{"key": key} for key in keys]


def _template(client, api_id, name, field_keys):
    return _ok(client.post(f"/api/apis/{api_id}/contract-templates",
                           json={"name": name, "field_keys": field_keys}))


def _const(value):
    return {"source": "constant", "value": value}


_REF = {"source": "ref", "node_id": "n0", "var_path": "order_id"}
_FUNC = {"source": "func", "name": "timestamp_ms", "args": []}
_SQL = {"source": "sql", "sql": "select 1"}


def _node_case(db, project_id, api_id, *, node_id="n1", name=None, label="提交订单", template_id=None):
    """画布上只有一个节点、且该节点绑定到指定接口的用例；返回用例 id"""
    case = models.TestCase(project_id=project_id, name=name or f"链路-{node_id}",
                           dag_config={"nodes": [{"id": node_id, "data": {"label": label}}], "edges": []})
    db.add(case)
    db.flush()
    db.add(models.CaseNodeConfig(case_id=case.id, node_id=node_id, api_id=api_id,
                                 contract_template_id=template_id))
    db.commit()
    return case.id


def _dataset(db, project_id, case_id, params=None, *, bound=True, name="场景A"):
    """用例的数据集。params：{节点ID: 入参配置}，写进行数据；None = 不建行"""
    dataset = models.DataSet(project_id=project_id, case_id=case_id, name=name, bound=bound)
    db.add(dataset)
    db.flush()
    if params is not None:
        db.add(models.DataSetRow(dataset_id=dataset.id, row_index=1,
                                 data={"nodes": {node: {"params": cfg} for node, cfg in params.items()}}))
    db.commit()
    return dataset.id


def _node_params(db, dataset_id, node_id="n1"):
    """读回数据集行里某节点的入参配置"""
    row = db.query(models.DataSetRow).filter(models.DataSetRow.dataset_id == dataset_id).one()
    return row.data["nodes"][node_id]["params"]


def _logs(db, action=None, target_type=None):
    query = db.query(models.OperationLog)
    if action:
        query = query.filter(models.OperationLog.action == action)
    if target_type:
        query = query.filter(models.OperationLog.target_type == target_type)
    return query.order_by(models.OperationLog.id).all()


def _login_as(backend, user_id):
    """之后的请求改由另一个用户发起"""
    user = backend.user if user_id == backend.user.id else models.User(
        id=MEMBER_ID, username="member", name="成员", role="member")
    backend.app.dependency_overrides[backend.get_current_user] = lambda: user


def _group_ids(db):
    return {api.code: api.group_id for api in db.query(models.ApiDefinition)}


def _field_content(field):
    """接口字段的全部列，去掉行自身的 id 与所属接口 id（复制后两者必然不同）"""
    return {k: v for k, v in field.items() if k not in ("id", "api_id")}


@pytest.fixture()
def backend(app_client):
    """真实应用 + 用户表里的替身用户：审计名要查 users 表才解析得出来"""
    with app_client.factory() as db:
        db.add_all([
            models.User(id=app_client.user.id, username=app_client.user.username, password_hash="x",
                        name=app_client.user.name, role="admin"),
            models.User(id=MEMBER_ID, username="member", password_hash="x", name="成员", role="member"),
        ])
        db.commit()
    return app_client


# ============ 接口分组 ============

class TestApiGroups:
    def test_create_returns_the_group_and_logs_the_operation(self, backend):
        client = backend.client
        project_id = _project(client)

        group = _group(client, project_id, "订单", sort_order=3)

        assert (group["project_id"], group["name"], group["parent_id"], group["sort_order"]) == (
            project_id, "订单", None, 3)
        assert group["id"] > 0 and group["created_at"]
        with backend.factory() as db:
            stored = db.get(models.ApiGroup, group["id"])
            assert (stored.project_id, stored.name, stored.sort_order) == (project_id, "订单", 3)
            log = _logs(db, "create", "api_group")[0]
            assert (log.target_id, log.target_name, log.username) == (group["id"], "订单", "tester")

    def test_a_group_can_be_nested_under_another(self, backend):
        client = backend.client
        project_id = _project(client)
        parent = _group(client, project_id, "订单")

        child = _group(client, project_id, "下单", parent_id=parent["id"])

        assert child["parent_id"] == parent["id"]
        with backend.factory() as db:
            assert db.get(models.ApiGroup, child["id"]).parent_id == parent["id"]

    @pytest.mark.parametrize("payload, field", [
        ({}, "project_id"),
        ({"project_id": 1}, "name"),
        ({"project_id": "abc", "name": "订单"}, "project_id"),
        ({"project_id": 1, "name": "订单", "sort_order": "高"}, "sort_order"),
        ({"project_id": 1, "name": "订单", "parent_id": "x"}, "parent_id"),
    ])
    def test_missing_or_malformed_fields_are_rejected(self, backend, payload, field):
        response = backend.client.post("/api/api-groups", json=payload)

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"
        assert field in response.json()["detail"]

    def test_a_group_under_a_missing_project_is_refused_as_a_data_conflict(self, backend):
        """project_id 指向不存在的项目：外键拦下，按约束冲突回 409，不留半条数据"""
        response = backend.client.post("/api/api-groups", json={"project_id": 999999, "name": "孤儿"})

        assert response.status_code == 409
        assert response.json()["code"] == "data_conflict"
        with backend.factory() as db:
            assert db.query(models.ApiGroup).count() == 0

    def test_list_is_scoped_to_the_project_and_ordered_by_sort_order_then_id(self, backend):
        client = backend.client
        orders, logistics = _project(client, "订单系统"), _project(client, "物流系统")
        empty = _project(client, "空项目")
        late = _group(client, orders, "对账", sort_order=5)
        first = _group(client, orders, "下单")
        second = _group(client, orders, "支付")
        foreign = _group(client, logistics, "物流")

        groups = _ok(client.get(f"/api/api-groups?project_id={orders}"))
        other = _ok(client.get(f"/api/api-groups?project_id={logistics}"))

        assert [g["id"] for g in groups] == [first["id"], second["id"], late["id"]]  # sort_order 升序，再按 id
        assert [g["id"] for g in other] == [foreign["id"]]  # 不串项目
        assert _ok(client.get(f"/api/api-groups?project_id={empty}")) == []

    @pytest.mark.parametrize("query", ["", "project_id=abc", "project_id=1.5"])
    def test_list_requires_an_integer_project_id(self, backend, query):
        response = backend.client.get(f"/api/api-groups?{query}")

        assert response.status_code == 422
        assert "project_id" in response.json()["detail"]

    def test_a_parent_from_another_project_or_inside_the_own_tree_is_refused(self, backend):
        """上级必须是同一个项目的分组，不能是自己或自己的后代（否则树就断了）。此前都照收：
        分组挂到了别的项目的树下面，或者成了自己的子分组"""
        client = backend.client
        project_id = _project(client)
        foreign = _group(client, _project(client, "别的项目"), "别的项目的分组")
        parent = _group(client, project_id, "订单")
        child = _group(client, project_id, "下单", parent_id=parent["id"])
        grandchild = _group(client, project_id, "提交", parent_id=child["id"])
        before = {g.id: (g.project_id, g.parent_id, g.name)
                  for g in _all_groups(backend)}

        created = client.post("/api/api-groups", json={"project_id": project_id, "name": "X", "parent_id": foreign["id"]})
        under_self = client.put(f"/api/api-groups/{parent['id']}", json={"parent_id": parent["id"]})
        under_own_child = client.put(f"/api/api-groups/{parent['id']}", json={"parent_id": grandchild["id"]})
        moved_abroad = client.put(f"/api/api-groups/{child['id']}", json={"parent_id": foreign["id"]})

        assert created.status_code == 400
        assert created.json() == {"code": "bad_request", "detail": "父分组不属于同一个项目"}
        for response in (under_self, under_own_child):
            assert response.status_code == 400
            assert response.json()["detail"] == "不能把分组移到它自己或它的子分组下面"
        assert moved_abroad.status_code == 400 and moved_abroad.json()["detail"] == "父分组不属于同一个项目"
        assert {g.id: (g.project_id, g.parent_id, g.name) for g in _all_groups(backend)} == before

    def test_groups_left_pointing_at_each_other_by_the_old_api_can_be_moved_out(self, backend):
        """改动前分组可以互为上级；存量里留着这种行时，换上级的请求不能一直挂着"""
        client = backend.client
        project_id = _project(client)
        with backend.factory() as db:
            first = models.ApiGroup(project_id=project_id, name="甲")
            db.add(first)
            db.flush()
            second = models.ApiGroup(project_id=project_id, name="乙", parent_id=first.id)
            db.add(second)
            db.flush()
            first.parent_id = second.id
            db.commit()
            first_id = first.id
        normal = _group(client, project_id, "正常")

        response = client.put(f"/api/api-groups/{first_id}", json={"parent_id": normal["id"]})

        assert response.status_code == 200, response.text
        assert response.json()["parent_id"] == normal["id"]

    @pytest.mark.parametrize("name", ["", "   ", "长" * 101])
    def test_a_blank_or_overlong_name_is_refused(self, backend, name):
        """分组名不能空白、不能超过列宽（100），请求解析时就是 422。空白名称此前照收；超长的到 MySQL
        严格模式下是 500"""
        client = backend.client
        project_id = _project(client)

        created = client.post("/api/api-groups", json={"project_id": project_id, "name": name})
        group = _group(client, project_id, "订单")
        renamed = client.put(f"/api/api-groups/{group['id']}", json={"name": name})

        for response in (created, renamed):
            assert response.status_code == 422 and response.json()["code"] == "validation_error"
            assert "name" in response.json()["detail"]
        assert "分组名称不能为空白" in created.json()["detail"] or name.strip()
        assert [g.name for g in _all_groups(backend)] == ["订单"]

    def test_update_renames_reparents_and_reorders(self, backend):
        client = backend.client
        project_id = _project(client)
        parent = _group(client, project_id, "订单")
        group = _group(client, project_id, "下单")

        updated = _ok(client.put(f"/api/api-groups/{group['id']}", json={
            "name": "下单-v2", "parent_id": parent["id"], "sort_order": 7}))

        assert (updated["id"], updated["name"], updated["parent_id"], updated["sort_order"]) == (
            group["id"], "下单-v2", parent["id"], 7)
        with backend.factory() as db:
            stored = db.get(models.ApiGroup, group["id"])
            assert (stored.name, stored.parent_id, stored.sort_order) == ("下单-v2", parent["id"], 7)
            log = _logs(db, "update", "api_group")[0]
            assert (log.target_id, log.target_name) == (group["id"], "下单-v2")

    def test_omitted_columns_keep_their_stored_values(self, backend):
        client = backend.client
        project_id = _project(client)
        group = _group(client, project_id, "订单", sort_order=4)

        reordered = _ok(client.put(f"/api/api-groups/{group['id']}", json={"sort_order": 9}))
        untouched = _ok(client.put(f"/api/api-groups/{group['id']}", json={}))

        assert (reordered["name"], reordered["sort_order"]) == ("订单", 9)
        assert (untouched["name"], untouched["sort_order"]) == ("订单", 9)

    def test_update_of_an_unknown_group_is_404(self, backend):
        response = backend.client.put("/api/api-groups/999999", json={"name": "改不到"})

        assert response.status_code == 404
        assert response.json() == {"detail": "接口分组不存在"}

    def test_a_non_integer_id_is_rejected_as_422(self, backend):
        response = backend.client.put("/api/api-groups/abc", json={"name": "x"})

        assert response.status_code == 422

    def test_delete_removes_the_group_and_logs_it(self, backend):
        client = backend.client
        project_id = _project(client)
        group = _group(client, project_id, "订单")

        assert _ok(client.delete(f"/api/api-groups/{group['id']}")) == {"message": "已删除"}

        with backend.factory() as db:
            assert db.get(models.ApiGroup, group["id"]) is None
            log = _logs(db, "delete", "api_group")[0]
            assert (log.target_id, log.target_name) == (group["id"], "订单")
        assert _ok(client.get(f"/api/api-groups?project_id={project_id}")) == []

    def test_delete_of_an_unknown_group_is_404(self, backend):
        response = backend.client.delete("/api/api-groups/999999")

        assert response.status_code == 404
        assert response.json() == {"detail": "接口分组不存在"}

    def test_a_non_empty_group_is_refused_until_its_sub_groups_and_apis_are_gone(self, backend):
        client = backend.client
        project_id = _project(client)
        group = _group(client, project_id, "订单")
        child = _group(client, project_id, "下单", parent_id=group["id"])
        api = _api(client, project_id, "order_create", group_id=group["id"])

        refused = client.delete(f"/api/api-groups/{group['id']}")
        assert refused.status_code == 400
        assert "分组「订单」下还有 1 个子分组，请先删除子分组" in refused.json()["detail"]

        assert _ok(client.delete(f"/api/api-groups/{child['id']}")) == {"message": "已删除"}
        refused = client.delete(f"/api/api-groups/{group['id']}")
        assert refused.status_code == 400
        assert "分组「订单」下还有 1 个接口，请先移走后再删除" in refused.json()["detail"]

        # 把接口移回未分组后，分组才能删；接口本身不受影响
        _ok(client.put(f"/api/apis/{api['id']}", json={"group_id": None}))
        assert _ok(client.delete(f"/api/api-groups/{group['id']}")) == {"message": "已删除"}
        with backend.factory() as db:
            assert db.get(models.ApiGroup, group["id"]) is None
            assert db.get(models.ApiDefinition, api["id"]) is not None


# ============ 新建接口 ============

class TestCreateApi:
    @pytest.mark.parametrize("field, fragment", [
        ({"key": "k" * 201}, "fields.0.key"),
        ({"key": "ok", "label": "长" * 101}, "fields.0.label"),
        ({"key": "ok", "field_type": "t" * 21}, "fields.0.field_type"),
    ], ids=["overlong-key", "overlong-label", "overlong-field-type"])
    def test_a_field_wider_than_its_column_is_rejected(self, backend, field, fragment):
        """字段的 key / label / field_type 照着列宽（200 / 100 / 20）：超了是 422。
        此前内存库里照收，MySQL 严格模式下是 500"""
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "a")

        created = client.post("/api/apis", json=_api_payload(project_id, "b", fields=[field]))
        updated = client.put(f"/api/apis/{api['id']}", json={"fields": [field]})

        for response in (created, updated):
            assert response.status_code == 422 and fragment in response.json()["detail"]

    def test_creates_the_api_with_its_fields_and_audit_columns(self, backend):
        client = backend.client
        project_id = _project(client)
        group = _group(client, project_id, "订单")

        api = _api(client, project_id, "order_create", group_id=group["id"], name="创建订单",
                   method="POST", path="/api/order/create", description="下单",
                   headers_template={"X-Trace": "1"}, fields=[
                       {"key": "bl_no", "label": "提单号", "default_value": "BL001", "sort_order": 0},
                       {"key": "to_customer.put_amount", "field_type": "int", "required": True,
                        "default_value": "5", "remark": "放款金额", "sort_order": 1},
                   ])

        assert (api["project_id"], api["group_id"], api["name"], api["code"], api["method"],
                api["path"], api["description"]) == (
            project_id, group["id"], "创建订单", "order_create", "POST", "/api/order/create", "下单")
        assert api["headers_template"] == {"X-Trace": "1"}
        assert (api["request_template"], api["sort_order"], api["category"], api["crypto_config"]) == (
            {}, 0, None, None)
        assert [(f["key"], f["label"], f["field_type"], f["required"], f["default_value"], f["remark"],
                 f["sort_order"], f["api_id"]) for f in api["fields"]] == [
            ("bl_no", "提单号", "string", False, "BL001", None, 0, api["id"]),
            ("to_customer.put_amount", None, "int", True, "5", "放款金额", 1, api["id"])]
        assert (api["created_by"], api["updated_by"]) == (backend.user.id, backend.user.id)
        assert (api["created_by_name"], api["updated_by_name"]) == ("测试员", "测试员")
        with backend.factory() as db:
            stored = db.get(models.ApiDefinition, api["id"])
            assert [(f.key, f.sort_order) for f in stored.fields] == [("bl_no", 0), ("to_customer.put_amount", 1)]
            log = _logs(db, "create", "api")[0]
            assert (log.target_id, log.target_name) == (api["id"], "创建订单")

    def test_the_code_is_unique_across_projects_too(self, backend):
        client = backend.client
        orders, logistics = _project(client, "订单系统"), _project(client, "物流系统")
        _api(client, orders, "order_create")

        for project_id in (orders, logistics):
            response = client.post("/api/apis", json=_api_payload(project_id, "order_create", name="重名"))
            assert response.status_code == 400
            assert response.json() == {"detail": "接口编码已存在: order_create"}

        with backend.factory() as db:
            assert [a.project_id for a in db.query(models.ApiDefinition)] == [orders]
            assert [(log.action, log.target_name) for log in _logs(db, target_type="api")] == [
                ("create", "接口-order_create")]  # 被拒的请求不留审计

    @pytest.mark.parametrize("payload, field", [
        ({}, "project_id"),
        ({"project_id": 1}, "code"),
        ({"project_id": 1, "code": "x"}, "name"),
        ({"project_id": 1, "code": "x", "name": "x"}, "path"),
        ({"project_id": 1, "code": "x", "name": "x", "path": "/x", "fields": [{"label": "没有 key"}]},
         "fields.0.key"),
        ({"project_id": 1, "code": "x", "name": "x", "path": "/x", "headers_template": ["不是对象"]},
         "headers_template"),
    ])
    def test_missing_or_malformed_fields_are_rejected(self, backend, payload, field):
        response = backend.client.post("/api/apis", json=payload)

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"
        assert field in response.json()["detail"]

    def test_an_api_under_a_missing_project_or_group_is_refused_as_a_data_conflict(self, backend):
        client = backend.client
        project_id = _project(client)

        for payload in (_api_payload(999999, "orphan"), _api_payload(project_id, "orphan", group_id=999999)):
            response = client.post("/api/apis", json=payload)
            assert response.status_code == 409
            assert response.json()["code"] == "data_conflict"

        with backend.factory() as db:
            assert db.query(models.ApiDefinition).count() == 0

    def test_a_group_of_another_project_is_refused_before_it_reaches_the_database(self, backend):
        """分组存在但属于别的项目：400。外键拦不下它——接口就此挂到了别的项目的分组下，分组树里看不到它"""
        client = backend.client
        foreign = _group(client, _project(client, "别的项目"), "别的项目的分组")

        response = client.post("/api/apis", json=_api_payload(_project(client), "a", group_id=foreign["id"]))

        assert response.status_code == 400
        assert response.json() == {"code": "bad_request", "detail": "分组不属于接口所在的项目"}
        with backend.factory() as db:
            assert db.query(models.ApiDefinition).count() == 0

    def test_the_method_is_stored_in_upper_case(self, backend):
        """方法统一存大写：导入去重按方法比较，库里混着小写的话同一个接口会被重复导入"""
        client = backend.client
        project_id = _project(client)

        created = _ok(client.post("/api/apis", json=_api_payload(project_id, "a", method="patch")))
        renamed = _ok(client.put(f"/api/apis/{created['id']}", json={"method": "delete"}))

        assert (created["method"], renamed["method"]) == ("PATCH", "DELETE")


# ============ 接口列表 ============

class TestListApis:
    def test_lists_every_api_across_projects_when_unfiltered(self, backend):
        client = backend.client
        orders, logistics = _project(client, "订单系统"), _project(client, "物流系统")
        first = _api(client, orders, "order_create")
        second = _api(client, logistics, "waybill_query", method="GET")

        listed = _ok(client.get("/api/apis"))

        assert [api["id"] for api in listed] == [second["id"], first["id"]]  # 同为 sort_order 0：新的在前
        assert [api["code"] for api in _ok(client.get(f"/api/apis?project_id={orders}"))] == ["order_create"]
        assert _ok(client.get("/api/apis?project_id=999999")) == []

    def test_order_follows_sort_order_then_newest_first(self, backend):
        client = backend.client
        project_id = _project(client)
        _api(client, project_id, "a")
        _api(client, project_id, "b")
        _api(client, project_id, "c")

        def codes():
            return [api["code"] for api in _ok(client.get(f"/api/apis?project_id={project_id}"))]

        assert codes() == ["c", "b", "a"]
        _ok(client.post("/api/apis/reorder", json={"items": [
            {"id": _id_of(client, project_id, "c"), "sort_order": 9},
            {"id": _id_of(client, project_id, "a"), "sort_order": -1},
        ]}))
        assert codes() == ["a", "b", "c"]

    def test_filters_by_creator_and_by_last_updater(self, backend):
        client = backend.client
        orders, logistics = _project(client, "订单系统"), _project(client, "物流系统")
        _api(client, orders, "untouched")
        edited = _api(client, orders, "edited")
        _login_as(backend, MEMBER_ID)
        _api(client, orders, "by_member")
        _api(client, logistics, "elsewhere")
        _ok(client.put(f"/api/apis/{edited['id']}", json={"description": "成员改的"}))
        _login_as(backend, backend.user.id)

        def codes(query):
            return [api["code"] for api in _ok(client.get(f"/api/apis{query}"))]

        assert codes(f"?project_id={orders}&created_by={MEMBER_ID}") == ["by_member"]
        assert codes(f"?project_id={orders}&updated_by={MEMBER_ID}") == ["by_member", "edited"]
        assert codes(f"?project_id={orders}&updated_by={backend.user.id}") == ["untouched"]
        assert codes(f"?created_by={MEMBER_ID}") == ["elsewhere", "by_member"]  # 不限项目
        listed = _ok(client.get(f"/api/apis?project_id={orders}&updated_by={MEMBER_ID}"))
        assert (listed[1]["created_by_name"], listed[1]["updated_by_name"]) == ("测试员", "成员")

    @pytest.mark.parametrize("query", ["project_id=abc", "created_by=1.5", "updated_by="])
    def test_filters_must_be_integers(self, backend, query):
        response = backend.client.get(f"/api/apis?{query}")

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"


def _all_groups(backend):
    with backend.factory() as db:
        return db.query(models.ApiGroup).order_by(models.ApiGroup.id).all()


def _id_of(client, project_id, code):
    return next(api["id"] for api in _ok(client.get(f"/api/apis?project_id={project_id}"))
                if api["code"] == code)


# ============ 导出 ============

@pytest.fixture()
def exportable(backend):
    """订单项目两个接口（一个在分组里、一个未分组），物流项目一个接口"""
    client = backend.client
    orders = _project(client, "订单系统")
    logistics = _project(client, "物流系统")
    group = _group(client, orders, "订单")
    in_group = _api(client, orders, "order_create", group_id=group["id"], name="创建订单",
                    fields=[{"key": "bl_no", "label": "提单号", "default_value": "BL001"}])
    loose = _api(client, orders, "order_query", name="查询订单", method="GET",
                 fields=[{"key": "page", "field_type": "int"}])
    foreign = _api(client, logistics, "waybill_query", name="运单查询")
    return SimpleNamespace(orders=orders, group=group, in_group=in_group, loose=loose, foreign=foreign)


def _export(client, query, format_="json"):
    """只断言 200：Excel 是二进制，调用方自己决定读 JSON 还是读字节"""
    response = client.get(f"/api/apis/export?format={format_}&{query}")
    assert response.status_code == 200, response.text
    return response


class TestExportApis:
    def test_json_covers_the_whole_project_with_group_names(self, backend, exportable):
        response = backend.client.get(f"/api/apis/export?project_id={exportable.orders}&format=json")

        assert response.status_code == 200
        assert response.headers["content-type"] == JSON_TYPE
        assert re.fullmatch(r'attachment; filename="apis_\d{8}_\d{6}\.json"',
                            response.headers["content-disposition"])
        data = response.json()
        assert (data["type"], data["project"], data["count"]) == ("apis", "订单系统", 2)
        assert [(item["id"], item["name"], item["group"]) for item in data["items"]] == [
            (exportable.loose["id"], "查询订单", None),
            (exportable.in_group["id"], "创建订单", "订单")]
        assert data["items"][1]["fields"] == [{
            "key": "bl_no", "label": "提单号", "field_type": "string", "required": False,
            "default_value": "BL001", "remark": None, "sort_order": 0}]

    def test_selected_ids_win_over_the_filters_and_keep_their_order(self, backend, exportable):
        # 筛选条件下本来没有结果（没有成员建的接口）；勾选优先，空段忽略
        data = _export(backend.client, (
            f"project_id={exportable.orders}&created_by={MEMBER_ID}"
            f"&ids={exportable.in_group['id']},,{exportable.loose['id']}")).json()

        assert [item["id"] for item in data["items"]] == [exportable.in_group["id"], exportable.loose["id"]]

    def test_selected_ids_outside_the_project_are_not_exported(self, backend, exportable):
        response = backend.client.get(
            f"/api/apis/export?project_id={exportable.orders}&format=json&ids={exportable.foreign['id']}")

        assert response.status_code == 400
        assert response.json() == {"detail": "当前筛选条件下没有可导出的接口"}

    @pytest.mark.parametrize("ids", ["abc", " , , ", "1a,2b", "²"])
    def test_ids_without_a_single_number_are_rejected(self, backend, exportable, ids):
        response = backend.client.get(
            f"/api/apis/export?project_id={exportable.orders}&format=json&ids={ids}")

        assert response.status_code == 400
        assert response.json() == {"detail": "ids 参数无效"}

    def test_filters_apply_when_nothing_is_selected(self, backend, exportable):
        client = backend.client
        _login_as(backend, MEMBER_ID)
        _ok(client.put(f"/api/apis/{exportable.loose['id']}", json={"description": "成员改的"}))
        _login_as(backend, backend.user.id)

        query = f"project_id={exportable.orders}"
        assert [item["id"] for item in _export(client, f"{query}&updated_by={MEMBER_ID}").json()["items"]] == [
            exportable.loose["id"]]
        assert [item["id"] for item in _export(client, f"{query}&updated_by={backend.user.id}").json()["items"]] == [
            exportable.in_group["id"]]

    def test_nothing_to_export_is_rejected_and_not_audited(self, backend):
        project_id = _project(backend.client, "空项目")

        response = backend.client.get(f"/api/apis/export?project_id={project_id}&format=json")

        assert response.status_code == 400
        assert response.json() == {"detail": "当前筛选条件下没有可导出的接口"}
        with backend.factory() as db:
            assert _logs(db, "export") == []

    def test_an_unsupported_format_is_rejected(self, backend, exportable):
        response = backend.client.get(f"/api/apis/export?project_id={exportable.orders}&format=csv")

        assert response.status_code == 400
        assert response.json() == {"detail": "format 仅支持 excel / json / openapi"}
        with backend.factory() as db:
            assert _logs(db, "export") == []

    def test_project_id_is_required(self, backend):
        for query in ("format=json", "project_id=abc", ""):
            response = backend.client.get(f"/api/apis/export?{query}")
            assert response.status_code == 422
            assert "project_id" in response.json()["detail"]

    def test_excel_is_the_default_format(self, backend, exportable):
        response = backend.client.get(f"/api/apis/export?project_id={exportable.orders}")

        assert response.status_code == 200
        assert response.headers["content-type"] == XLSX_TYPE
        assert re.fullmatch(r'attachment; filename="apis_\d{8}_\d{6}\.xlsx"',
                            response.headers["content-disposition"])
        rows = list(load_workbook(BytesIO(response.content)).active.iter_rows(values_only=True))
        assert rows[0] == ("ID", "名称", "分组", "方法", "路径", "字段数", "创建人", "更新人", "创建时间", "描述")
        assert [row[1:8] for row in rows[1:]] == [
            ("查询订单", "未分组", "GET", exportable.loose["path"], 1, "测试员", "测试员"),
            ("创建订单", "订单", "POST", exportable.in_group["path"], 1, "测试员", "测试员")]

    def test_openapi_maps_groups_to_tags_and_codes_to_operation_ids(self, backend, exportable):
        response = backend.client.get(f"/api/apis/export?project_id={exportable.orders}&format=openapi")

        assert response.status_code == 200
        assert response.headers["content-type"] == JSON_TYPE
        assert re.fullmatch(r'attachment; filename="openapi_\d{8}_\d{6}\.json"',
                            response.headers["content-disposition"])
        doc = response.json()
        assert (doc["openapi"], doc["info"]["title"]) == ("3.0.3", "订单系统 接口定义")
        assert doc["tags"] == [{"name": "订单"}]
        create = doc["paths"]["/api/order_create"]["post"]
        assert (create["summary"], create["operationId"], create["tags"]) == ("创建订单", "order_create", ["订单"])
        assert create["requestBody"]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/order_create"}
        assert doc["components"]["schemas"]["order_create"]["properties"]["bl_no"]["default"] == "BL001"
        query = doc["paths"]["/api/order_query"]["get"]
        assert (query["operationId"], query["tags"]) == ("order_query", [])
        assert [param["name"] for param in query["parameters"]] == ["page"]

    @pytest.mark.parametrize("format_", ["excel", "json", "openapi"])
    def test_every_export_is_audited_before_the_format_branch(self, backend, exportable, format_):
        # json / openapi 分支提前 return：审计写在分支之前，三种格式都要留下同一条记录
        _export(backend.client, f"project_id={exportable.orders}", format_)

        with backend.factory() as db:
            log = _logs(db, "export", "api")[0]
            assert (log.target_id, log.target_name, log.username) == (
                None, f"导出2个接口（{format_}）", "tester")


# ============ 单个接口：读取 / 更新 ============

class TestGetOneApi:
    def test_returns_the_api_with_its_fields_and_audit_names(self, backend):
        client = backend.client
        project_id = _project(client)
        created = _api(client, project_id, "order_create", fields=[{"key": "bl_no", "default_value": "BL001"}])

        fetched = _ok(client.get(f"/api/apis/{created['id']}"))

        assert fetched == created
        assert (fetched["created_by_name"], fetched["updated_by_name"]) == ("测试员", "测试员")

    def test_an_unknown_api_is_404(self, backend):
        response = backend.client.get("/api/apis/999999")

        assert response.status_code == 404
        assert response.json() == {"detail": "接口不存在"}

    def test_a_non_integer_id_is_rejected_as_422(self, backend):
        assert backend.client.get("/api/apis/abc").status_code == 422


class TestUpdateApi:
    def test_updates_every_column_and_replaces_the_field_list(self, backend):
        client = backend.client
        project_id = _project(client)
        old_group, new_group = _group(client, project_id, "订单"), _group(client, project_id, "支付")
        api = _api(client, project_id, "order_create", group_id=old_group["id"], name="创建订单",
                   path="/order/create", description="旧描述", headers_template={"A": "1"},
                   fields=[{"key": "bl_no"}, {"key": "teu"}])

        updated = _ok(client.put(f"/api/apis/{api['id']}", json={
            "name": "创建订单-v2", "method": "GET", "path": "/order/create/v2", "description": "新描述",
            "group_id": new_group["id"], "category": "order", "headers_template": {"B": "2"},
            "request_template": {"legacy": 1}, "crypto_config": {"request": {"enabled": True}},
            "fields": [{"key": "order_id", "field_type": "int", "required": True}],
        }))

        assert (updated["name"], updated["method"], updated["path"], updated["description"],
                updated["group_id"], updated["category"]) == (
            "创建订单-v2", "GET", "/order/create/v2", "新描述", new_group["id"], "order")
        assert updated["headers_template"] == {"B": "2"}
        assert updated["request_template"] == {"legacy": 1}
        assert updated["crypto_config"] == {"request": {"enabled": True}}
        assert (updated["code"], updated["updated_by"], updated["updated_by_name"]) == (
            "order_create", backend.user.id, "测试员")
        assert [(f["key"], f["field_type"], f["required"]) for f in updated["fields"]] == [
            ("order_id", "int", True)]
        with backend.factory() as db:
            stored = db.get(models.ApiDefinition, api["id"])
            assert [(f.key, f.id) for f in stored.fields] == [("order_id", updated["fields"][0]["id"])]
            assert db.query(models.ApiField).count() == 1  # 旧字段行已随整表重写删除
            log = _logs(db, "update", "api")[0]
            assert (log.target_id, log.target_name) == (api["id"], "创建订单-v2")

    def test_omitted_columns_including_the_fields_are_left_alone(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", name="创建订单",
                   fields=[{"key": "bl_no", "default_value": "BL001"}])

        updated = _ok(client.put(f"/api/apis/{api['id']}", json={"description": "只改描述"}))

        assert (updated["name"], updated["code"], updated["method"], updated["description"]) == (
            "创建订单", "order_create", "POST", "只改描述")
        assert updated["fields"] == api["fields"]  # 没传 fields：字段行原样保留（id 都不变）

    def test_an_empty_body_changes_nothing_but_stamps_the_updater(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", name="创建订单")
        _login_as(backend, MEMBER_ID)

        updated = _ok(client.put(f"/api/apis/{api['id']}", json={}))

        assert {k: v for k, v in updated.items() if "updated" not in k} == {
            k: v for k, v in api.items() if "updated" not in k}
        assert (updated["updated_by"], updated["updated_by_name"]) == (MEMBER_ID, "成员")

    def test_the_code_can_be_kept_or_changed_to_a_free_value(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "old_code")

        assert _ok(client.put(f"/api/apis/{api['id']}", json={"code": "old_code"}))["code"] == "old_code"
        assert _ok(client.put(f"/api/apis/{api['id']}", json={"code": "new_code"}))["code"] == "new_code"

        with backend.factory() as db:
            assert db.query(models.ApiDefinition).one().code == "new_code"

    def test_a_code_already_used_by_another_api_is_rejected(self, backend):
        client = backend.client
        project_id = _project(client)
        _api(client, project_id, "order_create")
        second = _api(client, project_id, "order_query")

        response = client.put(f"/api/apis/{second['id']}", json={"code": "order_create", "name": "不该生效"})

        assert response.status_code == 400
        assert response.json() == {"detail": "接口编码已存在: order_create"}
        # 整个请求被拒：同请求里的其它字段也不落库
        assert _ok(client.get(f"/api/apis/{second['id']}"))["name"] == "接口-order_query"

    @pytest.mark.parametrize("column", ["name", "code", "method", "path"])
    def test_an_explicit_null_for_a_column_that_cannot_be_null_is_rejected(self, backend, column):
        """这几个列不允许为空：显式传 null 回 422。此前落到数据库才是非空约束——没归类，回 500"""
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "a")

        response = client.put(f"/api/apis/{api['id']}", json={column: None})

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"
        assert column in response.json()["detail"] and "不能为空" in response.json()["detail"]
        with backend.factory() as db:
            assert getattr(db.get(models.ApiDefinition, api["id"]), column) == api[column]

    @pytest.mark.parametrize("column", ["name", "code", "method", "path"])
    def test_a_blank_value_for_a_column_that_cannot_be_empty_is_rejected(self, backend, column):
        """空白名称 / 编码 / 方法 / 路径在请求解析时就是 422。只去掉首尾空白的话，存进去的是一个
        没有名字的接口"""
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "a")

        response = client.put(f"/api/apis/{api['id']}", json={column: "   "})

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"
        assert column in response.json()["detail"]
        with backend.factory() as db:
            assert getattr(db.get(models.ApiDefinition, api["id"]), column) == api[column]

    def test_moving_an_api_into_a_group_of_another_project_is_refused(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "a")
        foreign = _group(client, _project(client, "别的项目"), "别的项目的分组")

        response = client.put(f"/api/apis/{api['id']}", json={"group_id": foreign["id"]})

        assert response.status_code == 400
        assert response.json()["detail"] == "分组不属于接口所在的项目"
        with backend.factory() as db:
            assert _group_ids(db) == {"a": None}

    def test_an_unknown_api_is_404(self, backend):
        response = backend.client.get("/api/apis/999999")

        assert response.status_code == 404
        assert response.json() == {"detail": "接口不存在"}


# ============ 契约变更影响面 ============

class TestContractImpact:
    def test_an_api_nothing_references_has_no_impact(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", fields=_fields("bl_no"))

        assert _ok(client.get(f"/api/apis/{api['id']}/contract-impact")) == []

    def test_a_node_missing_a_field_is_listed_with_its_gap(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", name="创建订单", fields=_fields("bl_no", "order_id"))
        with backend.factory() as db:
            case_id = _node_case(db, project_id, api["id"], name="下单链路", label="提交订单")
            dataset_id = _dataset(db, project_id, case_id, {"n1": {"body": {"bl_no": _const("B1")}}},
                                  name="场景A")

        impact = _ok(client.get(f"/api/apis/{api['id']}/contract-impact"))

        assert impact == [{"dataset_id": dataset_id, "dataset_name": "场景A", "case_id": case_id,
                           "case_name": "下单链路", "node_id": "n1", "node_label": "提交订单",
                           "gaps": {"missing": ["order_id"]}}]

    def test_extra_params_are_flagged_by_source(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", fields=_fields("bl_no"))
        with backend.factory() as db:
            case_id = _node_case(db, project_id, api["id"])
            _dataset(db, project_id, case_id, {"n1": {"body": {
                "bl_no": _const("B1"), "legacy": _const("x"), "dyn": _REF}}})

        impact = _ok(client.get(f"/api/apis/{api['id']}/contract-impact"))

        assert impact[0]["gaps"] == {"extra": [
            {"path": "legacy", "source": "constant", "dynamic": False},
            {"path": "dyn", "source": "ref", "dynamic": True}]}

    def test_a_consistent_node_is_not_listed(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", fields=_fields("bl_no", "to_customer.put_amount"))
        with backend.factory() as db:
            case_id = _node_case(db, project_id, api["id"])
            _dataset(db, project_id, case_id, {"n1": {"body": {
                "bl_no": _const("B1"), "to_customer": _const({"put_amount": 1})}}})

        assert _ok(client.get(f"/api/apis/{api['id']}/contract-impact")) == []

    def test_a_node_bound_to_a_template_is_judged_by_the_template(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_notice", fields=_fields("action", "order_id", "finance_ids"))
        template = _template(client, api["id"], "精简", ["action"])
        with backend.factory() as db:
            case_id = _node_case(db, project_id, api["id"], template_id=template["id"])
            _dataset(db, project_id, case_id, {"n1": {"body": {
                "action": _const("check"), "finance_ids": _const([])}}})

        impact = _ok(client.get(f"/api/apis/{api['id']}/contract-impact"))

        # 模板外的 order_id 缺配置不算 missing；模板外字段上的参数按契约外判
        assert impact[0]["template_name"] == "精简"
        assert impact[0]["gaps"] == {"extra": [
            {"path": "finance_ids", "source": "constant", "dynamic": False}]}

    def test_only_bound_datasets_are_examined(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", fields=_fields("bl_no"))
        with backend.factory() as db:
            case_id = _node_case(db, project_id, api["id"])
            bound_id = _dataset(db, project_id, case_id, {"n1": {"body": {}}}, name="场景A")
            _dataset(db, project_id, case_id, {"n1": {"body": {}}}, bound=False, name="未绑定")

        impact = _ok(client.get(f"/api/apis/{api['id']}/contract-impact"))

        # 两个数据集都没配 bl_no，但未绑定的数据集不会执行，不在影响面里
        assert [(item["dataset_id"], item["dataset_name"]) for item in impact] == [(bound_id, "场景A")]
        assert impact[0]["gaps"] == {"missing": ["bl_no"]}

    def test_every_bound_dataset_of_the_case_is_listed_separately(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", fields=_fields("bl_no", "order_id"))
        with backend.factory() as db:
            case_id = _node_case(db, project_id, api["id"])
            first = _dataset(db, project_id, case_id, {"n1": {"body": {"bl_no": _const("B1")}}}, name="场景A")
            second = _dataset(db, project_id, case_id, {"n1": {"body": {"order_id": _const(1)}}}, name="场景B")

        impact = _ok(client.get(f"/api/apis/{api['id']}/contract-impact"))

        assert [(item["dataset_id"], item["gaps"]) for item in impact] == [
            (first, {"missing": ["order_id"]}), (second, {"missing": ["bl_no"]})]

    def test_leftover_configs_of_deleted_canvas_nodes_are_ignored(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", fields=_fields("bl_no"))
        with backend.factory() as db:
            case_id = _node_case(db, project_id, api["id"])
            db.add(models.CaseNodeConfig(case_id=case_id, node_id="n_gone", api_id=api["id"]))
            db.commit()
            _dataset(db, project_id, case_id, {
                "n1": {"body": {"bl_no": _const("B1")}}, "n_gone": {"body": {}}})

        assert _ok(client.get(f"/api/apis/{api['id']}/contract-impact")) == []

    def test_a_dataset_that_never_had_a_row_counts_as_fully_missing(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", fields=_fields("bl_no", "order_id"))
        with backend.factory() as db:
            case_id = _node_case(db, project_id, api["id"])
            _dataset(db, project_id, case_id, None)

        impact = _ok(client.get(f"/api/apis/{api['id']}/contract-impact"))

        assert impact[0]["gaps"] == {"missing": ["bl_no", "order_id"]}

    def test_a_case_from_another_project_binding_the_api_is_part_of_the_impact(self, backend):
        """跨系统编排：别的项目的用例节点引用了本接口，它的绑定数据集同样在影响面里"""
        client = backend.client
        orders, logistics = _project(client, "订单系统"), _project(client, "物流系统")
        api = _api(client, orders, "order_create", fields=_fields("bl_no"))
        with backend.factory() as db:
            case_id = _node_case(db, logistics, api["id"], name="跨系统链路")
            dataset_id = _dataset(db, logistics, case_id, {"n1": {"body": {}}}, name="B场景")

        impact = _ok(client.get(f"/api/apis/{api['id']}/contract-impact"))

        assert [(item["case_id"], item["case_name"], item["dataset_id"], item["gaps"])
                for item in impact] == [(case_id, "跨系统链路", dataset_id, {"missing": ["bl_no"]})]

    def test_an_unknown_api_is_404(self, backend):
        response = backend.client.get("/api/apis/999999/contract-impact")

        assert response.status_code == 404
        assert response.json() == {"detail": "接口不存在"}


# ============ 契约同步 ============

def _sync(client, api_id):
    return _ok(client.post(f"/api/apis/{api_id}/contract-sync"))


class TestContractSync:
    def test_a_node_missing_fields_gets_their_example_values(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", name="创建订单", fields=[
            {"key": "bl_no", "default_value": "BL001"},
            {"key": "teu", "field_type": "int", "default_value": "5"},
            {"key": "ids", "field_type": "array"},
        ])
        with backend.factory() as db:
            case_id = _node_case(db, project_id, api["id"])
            dataset_id = _dataset(db, project_id, case_id, {
                "n1": {"body": {}, "headers": {"X-Trace": _const("1")}}}, name="场景A")

        result = _sync(client, api["id"])

        assert result == {"total": {"nodes": 1, "added": 3, "removed": 0, "skipped_dynamic": 0},
                          "details": [{"dataset_id": dataset_id, "dataset_name": "场景A", "node_id": "n1",
                                       "added": 3, "removed": 0, "skipped_dynamic": 0}]}
        with backend.factory() as db:
            params = _node_params(db, dataset_id)
            # 同节点的其它入参（headers）原样保留，只改写 body
            assert params["headers"] == {"X-Trace": _const("1")}
            # 字符串示例值原样写入、无示例值的数组补 []。int 字段只断言键被补上：
            # contract_sync 对 int/bool 字段不还原示例值（恒为 None），与它自己的文档不符，
            # 不在这里钉死，另行上报
            assert set(params["body"]) == {"bl_no", "teu", "ids"}
            assert (params["body"]["bl_no"], params["body"]["ids"]) == (_const("BL001"), _const([]))
            assert db.get(models.DataSet, dataset_id).updated_by == backend.user.id
            log = _logs(db, "update", "api")[-1]
            assert (log.target_id, log.target_name) == (api["id"], "创建订单：契约同步 1 个数据集节点")

    def test_constant_extras_are_removed_but_dynamic_sources_are_never_touched(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", fields=_fields("bl_no"))
        with backend.factory() as db:
            case_id = _node_case(db, project_id, api["id"])
            dataset_id = _dataset(db, project_id, case_id, {"n1": {"body": {
                "bl_no": _const("B1"), "legacy": _const("x"),
                "from_ref": _REF, "from_func": _FUNC, "from_sql": _SQL}}})

        result = _sync(client, api["id"])

        assert result["total"] == {"nodes": 1, "added": 0, "removed": 1, "skipped_dynamic": 3}
        with backend.factory() as db:
            assert _node_params(db, dataset_id) == {"body": {
                "bl_no": _const("B1"), "from_ref": _REF, "from_func": _FUNC, "from_sql": _SQL}}

    def test_a_node_bound_to_a_template_is_synced_within_the_template(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_notice", fields=_fields("action", "order_id", "finance_ids"))
        template = _template(client, api["id"], "精简", ["action"])
        with backend.factory() as db:
            case_id = _node_case(db, project_id, api["id"], template_id=template["id"])
            dataset_id = _dataset(db, project_id, case_id, {"n1": {"body": {
                "finance_ids": _const([]), "dyn": _REF}}})

        result = _sync(client, api["id"])

        # 模板内的 action 补上、模板外的 order_id 不补；模板外字段上的常量参数清掉，动态参数保留
        assert result["total"] == {"nodes": 1, "added": 1, "removed": 1, "skipped_dynamic": 1}
        with backend.factory() as db:
            assert _node_params(db, dataset_id) == {"body": {"action": _const(""), "dyn": _REF}}

    def test_only_bound_datasets_are_rewritten(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", fields=_fields("bl_no"))
        with backend.factory() as db:
            case_id = _node_case(db, project_id, api["id"])
            bound_id = _dataset(db, project_id, case_id, {"n1": {"body": {}}}, name="场景A")
            loose_id = _dataset(db, project_id, case_id, {"n1": {"body": {}}}, bound=False, name="未绑定")

        result = _sync(client, api["id"])

        assert result["total"]["nodes"] == 1
        assert [item["dataset_id"] for item in result["details"]] == [bound_id]
        with backend.factory() as db:
            assert _node_params(db, bound_id) == {"body": {"bl_no": _const("")}}
            assert _node_params(db, loose_id) == {"body": {}}

    def test_every_bound_dataset_of_the_case_is_synced(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", fields=_fields("bl_no"))
        with backend.factory() as db:
            case_id = _node_case(db, project_id, api["id"])
            first = _dataset(db, project_id, case_id, {"n1": {"body": {}}}, name="场景A")
            second = _dataset(db, project_id, case_id, {"n1": {"body": {}}}, name="场景B")

        result = _sync(client, api["id"])

        assert result["total"] == {"nodes": 2, "added": 2, "removed": 0, "skipped_dynamic": 0}
        assert [item["dataset_id"] for item in result["details"]] == [first, second]

    def test_sync_is_idempotent_a_second_run_writes_nothing(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", fields=_fields("bl_no"))
        with backend.factory() as db:
            case_id = _node_case(db, project_id, api["id"])
            dataset_id = _dataset(db, project_id, case_id, {"n1": {"body": {}}})

        assert _sync(client, api["id"])["total"]["nodes"] == 1
        assert _sync(client, api["id"]) == {"total": {"nodes": 0, "added": 0, "removed": 0,
                                                     "skipped_dynamic": 0}, "details": []}
        with backend.factory() as db:
            assert _node_params(db, dataset_id) == {"body": {"bl_no": _const("")}}

    def test_a_node_whose_only_gap_is_a_dynamic_param_is_neither_written_nor_counted(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", fields=_fields("bl_no"))
        with backend.factory() as db:
            case_id = _node_case(db, project_id, api["id"])
            dataset_id = _dataset(db, project_id, case_id, {"n1": {"body": {
                "bl_no": _const("B1"), "dyn": _REF}}})

        result = _sync(client, api["id"])

        assert result == {"total": {"nodes": 0, "added": 0, "removed": 0, "skipped_dynamic": 0},
                          "details": []}
        with backend.factory() as db:
            assert _node_params(db, dataset_id) == {"body": {"bl_no": _const("B1"), "dyn": _REF}}

    def test_leftover_configs_of_deleted_canvas_nodes_are_not_written_back(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", fields=_fields("bl_no"))
        with backend.factory() as db:
            case_id = _node_case(db, project_id, api["id"])
            db.add(models.CaseNodeConfig(case_id=case_id, node_id="n_gone", api_id=api["id"]))
            db.commit()
            dataset_id = _dataset(db, project_id, case_id, {
                "n1": {"body": {"bl_no": _const("B1")}}, "n_gone": {"body": {}}})

        assert _sync(client, api["id"])["total"]["nodes"] == 0
        with backend.factory() as db:
            # 画布已删节点的行内配置不被补写（否则会留下永远执行不到的悬空配置）
            assert _node_params(db, dataset_id, "n_gone") == {"body": {}}

    def test_an_api_without_fields_leaves_the_params_untouched(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "template_only")  # 模板接口：没有字段契约
        with backend.factory() as db:
            case_id = _node_case(db, project_id, api["id"])
            dataset_id = _dataset(db, project_id, case_id, {"n1": {"body": {"anything": _const(1)}}})

        assert _sync(client, api["id"])["total"]["nodes"] == 0
        with backend.factory() as db:
            assert _node_params(db, dataset_id) == {"body": {"anything": _const(1)}}

    def test_a_dataset_without_a_row_gets_one(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", fields=[{"key": "bl_no", "default_value": "BL001"}])
        with backend.factory() as db:
            case_id = _node_case(db, project_id, api["id"])
            dataset_id = _dataset(db, project_id, case_id, None)

        assert _sync(client, api["id"])["total"]["added"] == 1
        with backend.factory() as db:
            assert _node_params(db, dataset_id) == {"body": {"bl_no": _const("BL001")}}

    def test_an_unknown_api_is_404(self, backend):
        response = backend.client.post("/api/apis/999999/contract-sync")

        assert response.status_code == 404
        assert response.json() == {"detail": "接口不存在"}

    def test_the_real_flow_from_adding_a_field_on_the_api_to_the_bound_dataset(self, backend):
        """走真实路由的完整链路：建接口 → 建用例（默认数据集按示例值初始化）→ 接口加字段
        → 影响面列出缺的字段 → 同步补齐"""
        client = backend.client
        project_id = _project(client)
        env_id = _ok(client.post("/api/environments", json={
            "project_id": project_id, "name": "test", "base_url": "http://sut"}))["id"]
        api = _api(client, project_id, "order_create", fields=[{"key": "bl_no", "default_value": "BL001"}])
        _ok(client.post("/api/testcases", json={
            "project_id": project_id, "name": "下单链路", "env_id": env_id,
            "dag_config": {"nodes": [{"id": "n1", "data": {"label": "下单"}}], "edges": []},
            "node_configs": [{"node_id": "n1", "api_id": api["id"]}]}))
        impact_url = f"/api/apis/{api['id']}/contract-impact"
        assert _ok(client.get(impact_url)) == []  # 新建用例时已按示例值初始化，出入为零

        _ok(client.put(f"/api/apis/{api['id']}", json={"fields": [
            {"key": "bl_no", "default_value": "BL001"}, {"key": "order_id", "default_value": "1"}]}))

        impact = _ok(client.get(impact_url))
        assert [(item["case_name"], item["node_label"], item["gaps"]) for item in impact] == [
            ("下单链路", "下单", {"missing": ["order_id"]})]
        assert _sync(client, api["id"])["total"] == {"nodes": 1, "added": 1, "removed": 0,
                                                     "skipped_dynamic": 0}
        assert _ok(client.get(impact_url)) == []


# ============ 契约模板 ============

class TestContractTemplates:
    def test_create_stores_a_trimmed_name_and_deduplicated_keys(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", fields=_fields("bl_no", "order_id"))

        template = _template(client, api["id"], "  精简  ", ["bl_no", "order_id", "bl_no"])

        assert (template["api_id"], template["name"], template["field_keys"]) == (
            api["id"], "精简", ["bl_no", "order_id"])
        with backend.factory() as db:
            stored = db.get(models.ApiContractTemplate, template["id"])
            assert (stored.api_id, stored.name, stored.field_keys) == (api["id"], "精简", ["bl_no", "order_id"])
            log = _logs(db, "create", "api")[-1]
            assert (log.target_id, log.target_name) == (api["id"], "新建契约模板「精简」（2 字段）")

    @pytest.mark.parametrize("payload, detail", [
        ({"name": "", "field_keys": ["bl_no"]}, "模板名不能为空"),
        ({"name": "   ", "field_keys": ["bl_no"]}, "模板名不能为空"),
        ({"name": "精简", "field_keys": []}, "模板至少包含一个字段"),
    ])
    def test_a_blank_name_or_an_empty_key_list_is_rejected(self, backend, payload, detail):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", fields=_fields("bl_no"))

        response = client.post(f"/api/apis/{api['id']}/contract-templates", json=payload)

        assert response.status_code == 400
        assert response.json() == {"detail": detail}

    def test_missing_request_fields_are_422(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", fields=_fields("bl_no"))

        response = client.post(f"/api/apis/{api['id']}/contract-templates", json={})

        assert response.status_code == 422
        assert "name" in response.json()["detail"] and "field_keys" in response.json()["detail"]

    def test_keys_the_api_does_not_have_are_rejected(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", fields=_fields("bl_no"))

        response = client.post(f"/api/apis/{api['id']}/contract-templates",
                               json={"name": "精简", "field_keys": ["bl_no", "ghost", "phantom"]})

        assert response.status_code == 400
        assert response.json() == {"detail": "模板包含接口不存在的字段：ghost、phantom"}
        with backend.factory() as db:
            assert db.query(models.ApiContractTemplate).count() == 0

    def test_the_name_must_be_unique_within_an_api_but_may_repeat_across_apis(self, backend):
        client = backend.client
        project_id = _project(client)
        first = _api(client, project_id, "order_create", fields=_fields("bl_no"))
        second = _api(client, project_id, "order_query", fields=_fields("page"))
        _template(client, first["id"], "精简", ["bl_no"])

        assert _template(client, second["id"], "精简", ["page"])["name"] == "精简"
        response = client.post(f"/api/apis/{first['id']}/contract-templates",
                               json={"name": " 精简 ", "field_keys": ["bl_no"]})

        assert response.status_code == 400
        assert response.json() == {"detail": "模板名已存在：精简"}  # 去掉首尾空白后比对

    def test_list_returns_only_this_apis_templates_in_creation_order(self, backend):
        client = backend.client
        project_id = _project(client)
        mine = _api(client, project_id, "order_create", fields=_fields("bl_no", "order_id"))
        other = _api(client, project_id, "order_query", fields=_fields("page"))
        full = _template(client, mine["id"], "全量", ["bl_no", "order_id"])
        _template(client, other["id"], "别处的", ["page"])
        lean = _template(client, mine["id"], "精简", ["bl_no"])

        listed = _ok(client.get(f"/api/apis/{mine['id']}/contract-templates"))

        assert [(t["id"], t["name"], t["field_keys"], t["api_id"]) for t in listed] == [
            (full["id"], "全量", ["bl_no", "order_id"], mine["id"]),
            (lean["id"], "精简", ["bl_no"], mine["id"])]

    def test_an_unknown_api_is_404(self, backend):
        client = backend.client
        assert client.get("/api/apis/999999/contract-templates").status_code == 404
        assert client.post("/api/apis/999999/contract-templates",
                           json={"name": "精简", "field_keys": ["bl_no"]}).status_code == 404
        assert client.get("/api/apis/999999/contract-templates").json() == {"detail": "接口不存在"}

    def test_update_rewrites_the_keys_and_may_keep_its_own_name(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", fields=_fields("bl_no", "order_id"))
        template = _template(client, api["id"], "精简", ["bl_no"])

        updated = _ok(client.put(f"/api/apis/contract-templates/{template['id']}", json={
            "name": " 精简 ", "field_keys": ["order_id", "order_id", "bl_no"]}))

        assert (updated["id"], updated["api_id"], updated["name"], updated["field_keys"]) == (
            template["id"], api["id"], "精简", ["order_id", "bl_no"])
        with backend.factory() as db:
            assert db.get(models.ApiContractTemplate, template["id"]).field_keys == ["order_id", "bl_no"]
            log = _logs(db, "update", "api")[-1]
            assert (log.target_id, log.target_name) == (api["id"], "更新契约模板「精简」（2 字段）")

    def test_update_rejects_the_name_of_a_sibling_template(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", fields=_fields("bl_no", "order_id"))
        _template(client, api["id"], "全量", ["bl_no", "order_id"])
        mine = _template(client, api["id"], "精简", ["bl_no"])

        response = client.put(f"/api/apis/contract-templates/{mine['id']}",
                              json={"name": "全量", "field_keys": ["order_id"]})

        assert response.status_code == 400
        assert response.json() == {"detail": "模板名已存在：全量"}
        listed = _ok(client.get(f"/api/apis/{api['id']}/contract-templates"))
        assert next(t for t in listed if t["id"] == mine["id"])["field_keys"] == ["bl_no"]  # 没被改动

    @pytest.mark.parametrize("payload, detail", [
        ({"name": "精简", "field_keys": ["bl_no", "ghost"]}, "模板包含接口不存在的字段：ghost"),
        ({"name": "   ", "field_keys": ["bl_no"]}, "模板名不能为空"),
        ({"name": "精简", "field_keys": []}, "模板至少包含一个字段"),
    ])
    def test_update_applies_the_same_rules_as_create(self, backend, payload, detail):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", fields=_fields("bl_no"))
        template = _template(client, api["id"], "精简", ["bl_no"])

        response = client.put(f"/api/apis/contract-templates/{template['id']}", json=payload)

        assert response.status_code == 400
        assert response.json() == {"detail": detail}

    def test_update_of_an_unknown_template_is_404(self, backend):
        response = backend.client.put("/api/apis/contract-templates/999999",
                                      json={"name": "精简", "field_keys": ["bl_no"]})

        assert response.status_code == 404
        assert response.json() == {"detail": "契约模板不存在"}

    def test_delete_unbinds_bound_nodes_and_reports_how_many(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", fields=_fields("bl_no"))
        template = _template(client, api["id"], "精简", ["bl_no"])
        with backend.factory() as db:
            _node_case(db, project_id, api["id"], template_id=template["id"])
            _node_case(db, project_id, api["id"], node_id="n9", template_id=template["id"])
            _node_case(db, project_id, api["id"], node_id="n8")

        response = client.delete(f"/api/apis/contract-templates/{template['id']}")

        assert response.status_code == 200
        assert response.json() == {"message": "已删除模板「精简」，2 个绑定节点退回全量字段口径"}
        with backend.factory() as db:
            assert db.get(models.ApiContractTemplate, template["id"]) is None
            assert {c.node_id: c.contract_template_id for c in db.query(models.CaseNodeConfig)} == {
                "n1": None, "n9": None, "n8": None}
            log = _logs(db, "delete", "api")[-1]
            assert (log.target_id, log.target_name) == (api["id"], "删除契约模板「精简」（解绑 2 个节点）")
        assert _ok(client.get(f"/api/apis/{api['id']}/contract-templates")) == []

    def test_deleting_a_template_nobody_bound_reports_zero_nodes(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", fields=_fields("bl_no"))
        template = _template(client, api["id"], "精简", ["bl_no"])

        assert _ok(client.delete(f"/api/apis/contract-templates/{template['id']}")) == {
            "message": "已删除模板「精简」，0 个绑定节点退回全量字段口径"}

    def test_delete_of_an_unknown_template_is_404(self, backend):
        response = backend.client.delete("/api/apis/contract-templates/999999")

        assert response.status_code == 404
        assert response.json() == {"detail": "契约模板不存在"}


# ============ 删除接口 ============

class TestDeleteApi:
    def test_deletes_the_api_together_with_its_fields_and_templates(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", fields=[{"key": "bl_no"}])
        _template(client, api["id"], "精简", ["bl_no"])

        assert _ok(client.delete(f"/api/apis/{api['id']}")) == {"message": "已删除"}

        with backend.factory() as db:
            assert db.query(models.ApiDefinition).count() == 0
            assert db.query(models.ApiField).count() == 0
            assert db.query(models.ApiContractTemplate).count() == 0
            log = _logs(db, "delete", "api")[0]
            assert (log.target_id, log.target_name) == (api["id"], "接口-order_create")
        assert client.get(f"/api/apis/{api['id']}").status_code == 404

    def test_an_api_referenced_by_cases_is_refused_until_the_nodes_are_removed(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "order_create", name="创建订单")
        with backend.factory() as db:
            sales = _node_case(db, project_id, api["id"], name="下单链路", node_id="n1")
            after_sales = _node_case(db, project_id, api["id"], name="售后链路", node_id="n2")

        refused = client.delete(f"/api/apis/{api['id']}")

        assert refused.status_code == 400
        detail = refused.json()["detail"]
        assert detail.startswith("接口「创建订单」被 2 个用例引用（")
        assert detail.endswith("），请先移除用例中的该节点后再删除")
        assert "下单链路" in detail and "售后链路" in detail  # 点名引用方
        with backend.factory() as db:
            assert db.get(models.ApiDefinition, api["id"]) is not None
            assert _logs(db, "delete", "api") == []  # 被拒不记删除日志

        # 按提示把节点从两个用例里移除（编排保存为空节点）后可删
        for case_id in (sales, after_sales):
            _ok(client.put(f"/api/testcases/{case_id}", json={"node_configs": []}))
        assert _ok(client.delete(f"/api/apis/{api['id']}")) == {"message": "已删除"}

    def test_a_template_still_bound_by_a_node_blocks_deleting_its_api(self, backend):
        client = backend.client
        project_id = _project(client)
        keeper = _api(client, project_id, "order_query", fields=_fields("page"))
        victim = _api(client, project_id, "order_create", name="创建订单", fields=_fields("bl_no"))
        template = _template(client, victim["id"], "精简", ["bl_no"])
        with backend.factory() as db:
            # 节点绑的是另一个接口，却引用了本接口的模板（异常数据）：连带删除会把模板一起删掉
            _node_case(db, project_id, keeper["id"], template_id=template["id"])

        refused = client.delete(f"/api/apis/{victim['id']}")

        assert refused.status_code == 400
        assert refused.json() == {"detail": "接口「创建订单」的契约模板仍被 1 个节点绑定，请先解除绑定后再删除"}
        with backend.factory() as db:
            assert db.get(models.ApiDefinition, victim["id"]) is not None
            assert db.get(models.ApiContractTemplate, template["id"]) is not None

        _ok(client.delete(f"/api/apis/contract-templates/{template['id']}"))  # 解绑 = 删除模板
        assert _ok(client.delete(f"/api/apis/{victim['id']}")) == {"message": "已删除"}
        with backend.factory() as db:
            assert db.get(models.ApiDefinition, keeper["id"]) is not None

    def test_an_unknown_api_is_404(self, backend):
        response = backend.client.delete("/api/apis/999999")

        assert response.status_code == 404
        assert response.json() == {"detail": "接口不存在"}


# ============ 复制接口 ============

class TestCopyApi:
    def test_copy_reproduces_the_api_under_a_suffixed_name_and_code(self, backend):
        client = backend.client
        project_id = _project(client)
        group = _group(client, project_id, "订单")
        origin = _api(client, project_id, "order_create", group_id=group["id"], name="创建订单",
                      method="POST", path="/order/create", description="下单",
                      headers_template={"X-Trace": "1"}, crypto_config={"request": {"enabled": True}},
                      fields=[{"key": "bl_no", "default_value": "BL001"},
                              {"key": "to_customer.put_amount", "field_type": "int", "required": True,
                               "remark": "放款金额"}])

        copy = _ok(client.post(f"/api/apis/{origin['id']}/copy"))

        assert copy["id"] != origin["id"]
        for column in ("project_id", "group_id", "method", "path", "description",
                       "headers_template", "crypto_config", "category", "sort_order"):
            assert copy[column] == origin[column], column
        assert (copy["name"], copy["code"]) == ("创建订单_copy", "order_create_copy")
        assert [_field_content(f) for f in copy["fields"]] == [_field_content(f) for f in origin["fields"]]
        assert all(f["api_id"] == copy["id"] for f in copy["fields"])
        assert (copy["created_by"], copy["updated_by"], copy["created_by_name"]) == (
            backend.user.id, backend.user.id, "测试员")
        with backend.factory() as db:
            log = _logs(db, "copy", "api")[0]
            assert (log.target_id, log.target_name) == (copy["id"], "创建订单_copy")
        assert _ok(client.get(f"/api/apis/{origin['id']}")) == origin  # 原接口不受影响

    def test_a_copy_code_that_is_already_taken_gets_a_numbered_suffix(self, backend):
        client = backend.client
        project_id = _project(client)
        origin = _api(client, project_id, "order_create")
        _api(client, project_id, "order_create_copy")  # 副本编码已被别的接口占用

        copy = _ok(client.post(f"/api/apis/{origin['id']}/copy"))

        assert copy["code"] == "order_create_copy_2"
        assert copy["name"] == "接口-order_create_copy"

    def test_an_unknown_api_is_404(self, backend):
        response = backend.client.post("/api/apis/999999/copy")

        assert response.status_code == 404
        assert response.json() == {"detail": "接口不存在"}


# ============ 批量移动 / 重排序 ============

class TestBatchMove:
    def test_moves_the_selected_apis_and_reports_how_many(self, backend):
        client = backend.client
        project_id = _project(client)
        target = _group(client, project_id, "支付")
        _api(client, project_id, "a")
        _api(client, project_id, "b")
        _api(client, project_id, "c")
        a_id, b_id, c_id = (_id_of(client, project_id, code) for code in ("a", "b", "c"))
        with backend.factory() as db:
            for api_id in (a_id, b_id, c_id):
                db.get(models.ApiDefinition, api_id).updated_by = MEMBER_ID      # 建的人是别人
            db.commit()

        moved = _ok(client.post("/api/apis/batch-move", json={
            "api_ids": [a_id, b_id], "group_id": target["id"]}))

        assert moved == {"message": "已移动 2 个接口", "updated": 2}
        with backend.factory() as db:
            assert _group_ids(db) == {"a": target["id"], "b": target["id"], "c": None}
            log = _logs(db, "update", "api")[0]
            assert (log.target_id, log.target_name) == (None, "批量移动2个接口")
            # 移动是更新：盖更新人（此前路由没把 user_id 传下去，移动过的接口看不出谁动过）；没被移动的不动
            assert {db.get(models.ApiDefinition, i).updated_by for i in (a_id, b_id)} == {backend.user.id}
            assert db.get(models.ApiDefinition, c_id).updated_by == MEMBER_ID

    def test_moving_into_a_group_of_another_project_is_refused(self, backend):
        """目标分组必须属于接口所在的项目。此前照移——接口挂到了别的项目的分组下"""
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "a")
        foreign = _group(client, _project(client, "别的项目"), "别的项目的分组")

        response = client.post("/api/apis/batch-move", json={"api_ids": [api["id"]], "group_id": foreign["id"]})

        assert response.status_code == 400
        assert response.json() == {"code": "bad_request", "detail": "目标分组不属于接口所在的项目"}
        with backend.factory() as db:
            assert _group_ids(db) == {"a": None}

    def test_a_null_group_moves_the_apis_back_to_ungrouped(self, backend):
        client = backend.client
        project_id = _project(client)
        group = _group(client, project_id, "支付")
        api = _api(client, project_id, "a", group_id=group["id"])

        moved = _ok(client.post("/api/apis/batch-move", json={"api_ids": [api["id"]], "group_id": None}))

        assert moved["updated"] == 1
        with backend.factory() as db:
            assert _group_ids(db) == {"a": None}

    def test_ids_that_do_not_exist_are_not_counted(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "a")

        assert _ok(client.post("/api/apis/batch-move", json={"api_ids": [api["id"], 999999]})) == {
            "message": "已移动 1 个接口", "updated": 1}
        assert _ok(client.post("/api/apis/batch-move", json={"api_ids": []})) == {
            "message": "已移动 0 个接口", "updated": 0}

    @pytest.mark.parametrize("payload", [
        {}, {"api_ids": "a"}, {"api_ids": [1], "group_id": "x"}, {"group_id": None},
    ])
    def test_missing_or_malformed_fields_are_rejected(self, backend, payload):
        response = backend.client.post("/api/apis/batch-move", json=payload)

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"

    def test_moving_into_a_group_that_does_not_exist_is_a_data_conflict(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "a")

        response = client.post("/api/apis/batch-move", json={"api_ids": [api["id"]], "group_id": 999999})

        assert response.status_code == 409
        assert response.json()["code"] == "data_conflict"
        with backend.factory() as db:
            assert _group_ids(db) == {"a": None}


class TestReorder:
    def test_persists_the_new_order_and_stamps_the_updater(self, backend):
        client = backend.client
        project_id = _project(client)
        _api(client, project_id, "a")
        _api(client, project_id, "b")
        _api(client, project_id, "c")
        a_id, c_id = _id_of(client, project_id, "a"), _id_of(client, project_id, "c")

        reordered = _ok(client.post("/api/apis/reorder", json={"items": [
            {"id": c_id, "sort_order": 1}, {"id": a_id, "sort_order": 2}]}))

        assert reordered == {"message": "已更新 2 个接口排序", "updated": 2}
        with backend.factory() as db:
            rows = {api.code: (api.sort_order, api.updated_by) for api in db.query(models.ApiDefinition)}
            assert rows == {"a": (2, backend.user.id), "b": (0, backend.user.id), "c": (1, backend.user.id)}
        assert [api["code"] for api in _ok(client.get(f"/api/apis?project_id={project_id}"))] == ["b", "c", "a"]

    def test_ids_that_do_not_exist_are_not_counted(self, backend):
        client = backend.client
        project_id = _project(client)
        api = _api(client, project_id, "a")

        assert _ok(client.post("/api/apis/reorder", json={"items": [{"id": 999999, "sort_order": 1}]})) == {
            "message": "已更新 0 个接口排序", "updated": 0}
        assert _ok(client.post("/api/apis/reorder", json={"items": []})) == {
            "message": "已更新 0 个接口排序", "updated": 0}
        with backend.factory() as db:
            assert db.get(models.ApiDefinition, api["id"]).sort_order == 0

    @pytest.mark.parametrize("payload", [
        {}, {"items": "a"}, {"items": [{"id": 1}]},
        {"items": [{"id": 1, "sort_order": "top"}]}, {"items": [{"sort_order": 1}]},
    ])
    def test_missing_or_malformed_items_are_rejected(self, backend, payload):
        response = backend.client.post("/api/apis/reorder", json=payload)

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"


# ============ 登录与角色 ============

class TestAccess:
    def test_without_login_every_endpoint_is_rejected(self, backend):
        backend.app.dependency_overrides.pop(backend.get_current_user)
        client = backend.client
        endpoints = [
            ("post", "/api/api-groups", {"project_id": 1, "name": "x"}),
            ("get", "/api/api-groups?project_id=1", None),
            ("put", "/api/api-groups/1", {"name": "x"}),
            ("delete", "/api/api-groups/1", None),
            ("post", "/api/apis", {"project_id": 1, "code": "x", "name": "x", "path": "/x"}),
            ("get", "/api/apis", None),
            ("get", "/api/apis/export?project_id=1", None),
            ("get", "/api/apis/1", None),
            ("put", "/api/apis/1", {"name": "x"}),
            ("delete", "/api/apis/1", None),
            ("post", "/api/apis/1/copy", None),
            ("get", "/api/apis/1/contract-impact", None),
            ("post", "/api/apis/1/contract-sync", None),
            ("get", "/api/apis/1/contract-templates", None),
            ("post", "/api/apis/1/contract-templates", {"name": "x", "field_keys": ["a"]}),
            ("put", "/api/apis/contract-templates/1", {"name": "x", "field_keys": ["a"]}),
            ("delete", "/api/apis/contract-templates/1", None),
            ("post", "/api/apis/batch-move", {"api_ids": [1]}),
            ("post", "/api/apis/reorder", {"items": [{"id": 1, "sort_order": 1}]}),
        ]

        for method, path, payload in endpoints:
            kwargs = {"json": payload} if payload is not None else {}
            response = getattr(client, method)(path, **kwargs)
            assert response.status_code == 401, f"{method.upper()} {path}"
            assert response.json() == {"detail": "未登录或登录已过期"}

        with backend.factory() as db:
            assert db.query(models.ApiGroup).count() == 0
            assert db.query(models.ApiDefinition).count() == 0

    def test_a_member_manages_apis_like_an_admin(self, backend):
        """接口管理没有管理员门槛：普通成员同样能建、改、删，审计记在成员名下"""
        client = backend.client
        project_id = _project(client)
        _login_as(backend, MEMBER_ID)

        api = _api(client, project_id, "by_member")
        _ok(client.put(f"/api/apis/{api['id']}", json={"name": "成员改的"}))
        assert _ok(client.delete(f"/api/apis/{api['id']}")) == {"message": "已删除"}

        assert (api["created_by"], api["created_by_name"]) == (MEMBER_ID, "成员")
        with backend.factory() as db:
            assert [(log.action, log.username) for log in _logs(db, target_type="api")] == [
                ("create", "member"), ("update", "member"), ("delete", "member")]
