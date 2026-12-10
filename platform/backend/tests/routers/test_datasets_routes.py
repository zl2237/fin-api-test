"""数据集路由（routers/datasets.py）：数据集增删改查 / 复制，参数视图，单节点入参配置的保存与清理。

真实的 app.main:app 跑在内存 SQLite 上。前置数据（项目、用例编排、接口字段、节点配置）用 ORM 直接写进库，
只经由 HTTP 走被测路由。保存节点入参配置会做静态校验（引用拓扑 / 悬空引用 / 来源合法性），错误文案原样
回给前端：这里锁住几条代表性文案与「最多列 20 条」的上限。执行中拦截按 started_at 判僵尸（6 小时），
用例里直接写死开始时间，不依赖时钟。
"""
from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app import models

BASE = "/api/datasets"

# 数据集行内的节点入参配置：n1 两个常量参数，n2 引用 n1 的后置提取，ghost 是画布上已删的节点
N1_PARAMS = {"body": {"order_no": {"source": "constant", "value": "ON1"},
                      "to_customer.put_amount": {"source": "constant", "value": 100}}}
N2_PARAMS = {"body": {"amount": {"source": "ref", "node_id": "n1", "var_path": "order_id"}}}
GHOST_PARAMS = {"body": {"stale": {"source": "constant", "value": 1}}}
ROW = {"nodes": {"n1": {"params": N1_PARAMS}, "n2": {"params": N2_PARAMS},
                 "ghost": {"params": GHOST_PARAMS}}}


def _node(node_id, label=None, *, x=None, y=None):
    node = {"id": node_id, "data": {"label": label or node_id}}
    if x is not None or y is not None:
        node["position"] = {"x": x, "y": y}
    return node


def _const(value):
    return {"source": "constant", "value": value}


def _ref(node_id, var_path):
    return {"source": "ref", "node_id": node_id, "var_path": var_path}


def _create(client, project_id, case_id, name, description=None):
    payload = {"project_id": project_id, "case_id": case_id, "name": name}
    if description is not None:
        payload["description"] = description
    response = client.post(BASE, json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def _save_node(client, dataset_id, node_id, params):
    return client.put(f"{BASE}/{dataset_id}/node-config", json={"node_id": node_id, "params": params})


def _rows(app_client, dataset_id):
    """数据集的行 → [(id, row_index, data)]"""
    with app_client.factory() as db:
        return [(r.id, r.row_index, r.data) for r in db.query(models.DataSetRow)
                .filter(models.DataSetRow.dataset_id == dataset_id)
                .order_by(models.DataSetRow.row_index)]


def _dataset(app_client, dataset_id):
    with app_client.factory() as db:
        d = db.get(models.DataSet, dataset_id)
        if d is None:
            return None
        return {"id": d.id, "project_id": d.project_id, "case_id": d.case_id, "name": d.name,
                "description": d.description, "bound": d.bound, "created_by": d.created_by,
                "updated_by": d.updated_by, "updated_at": d.updated_at}


def _op_logs(app_client):
    with app_client.factory() as db:
        return [(log.action, log.target_id, log.target_name, log.detail, log.username)
                for log in db.query(models.OperationLog)
                .filter(models.OperationLog.target_type == "dataset")
                .order_by(models.OperationLog.id).all()]


def _add_case(db, project_id, name, nodes, edges=()):
    case = models.TestCase(project_id=project_id, name=name,
                           dag_config={"nodes": nodes, "edges": list(edges)})
    db.add(case)
    db.flush()
    return case.id


def _start_execution(app_client, case_id, started_at):
    with app_client.factory() as db:
        record = models.ExecutionRecord(case_id=case_id, status="running", started_at=started_at, created_by=1)
        db.add(record)
        db.commit()
        return record.id


def _without_timestamps(body):
    return {k: v for k, v in body.items() if k not in ("created_at", "updated_at")}


@pytest.fixture()
def world(app_client):
    """一个带编排的项目：n1「创建订单」→ n2「付款」。n1 绑了接口（两个字段）、后置提取 order_id、
    契约模板；n2 没有节点配置。数据集「场景A」已绑定，行里三个节点的配置（含悬空的 ghost）。"""
    with app_client.factory() as db:
        project, other = models.Project(name="订单系统"), models.Project(name="结算系统")
        db.add_all([project, other])
        db.flush()
        api = models.ApiDefinition(project_id=project.id, name="创建订单", code="order_create",
                                   method="POST", path="/order")
        db.add(api)
        db.flush()
        fields = [models.ApiField(api_id=api.id, key="order_no", label="订单号", field_type="string", required=True),
                  models.ApiField(api_id=api.id, key="to_customer.put_amount", label="放入金额",
                                  field_type="int", sort_order=1)]
        template = models.ApiContractTemplate(api_id=api.id, name="精简提交", field_keys=["order_no"])
        db.add_all([*fields, template])
        db.flush()
        case_id = _add_case(db, project.id, "下单链路",
                            [_node("n1", "创建订单", x=100, y=300), _node("n2", "付款", x=400, y=300)],
                            edges=[{"id": "e1", "source": "n1", "target": "n2"}])
        db.add(models.CaseNodeConfig(
            case_id=case_id, node_id="n1", api_id=api.id,
            post_extract=[{"name": "order_id", "source": "response", "json_path": "$.data.id"}],
            contract_template_id=template.id))
        db.flush()
        dataset = models.DataSet(project_id=project.id, case_id=case_id, name="场景A", description="首套",
                                 bound=True, created_by=1, updated_by=1)
        db.add(dataset)
        db.flush()
        row = models.DataSetRow(dataset_id=dataset.id, row_index=1, data=deepcopy(ROW))
        db.add(row)
        db.commit()
        return SimpleNamespace(project_id=project.id, other_project_id=other.id, api_id=api.id,
                               field_ids=[f.id for f in fields], template_id=template.id,
                               case_id=case_id, dataset_id=dataset.id, row_id=row.id)


@pytest.fixture()
def tester(app_client):
    """把替身登录用户（id=1 tester）写进库：审计名 created_by_name / updated_by_name 靠用户表回填"""
    with app_client.factory() as db:
        db.add(models.User(id=1, username="tester", password_hash="x", name="测试员", role="admin"))
        db.commit()


class TestListAndGet:
    def test_list_returns_every_dataset_newest_first_without_rows(self, app_client, world, tester):
        client = app_client.client
        second = _create(client, world.project_id, world.case_id, "场景B")

        response = client.get(BASE)

        assert response.status_code == 200, response.text
        assert [d["id"] for d in response.json()] == [second["id"], world.dataset_id]
        assert [d["rows"] for d in response.json()] == [[], []]
        first = response.json()[1]
        assert (first["name"], first["description"], first["bound"]) == ("场景A", "首套", True)
        assert (first["created_by"], first["created_by_name"], first["updated_by_name"]) == (1, "测试员", "测试员")

    def test_rows_come_back_only_when_asked_and_survive_the_plain_listing(self, app_client, world):
        client = app_client.client

        plain = client.get(BASE).json()[0]
        with_rows = client.get(BASE, params={"with_rows": True}).json()[0]

        assert plain["rows"] == []
        assert [(r["id"], r["row_index"], r["data"]) for r in with_rows["rows"]] == [(world.row_id, 1, ROW)]
        # 不带行的列表是把 ORM 关系临时置空实现的：不能因此把行删掉
        assert client.get(f"{BASE}/{world.dataset_id}").json()["rows"][0]["data"] == ROW
        assert _rows(app_client, world.dataset_id) == [(world.row_id, 1, ROW)]

    def test_list_by_case_and_by_project_follows_case_visibility(self, app_client, world):
        """project_id 过滤 = 原生数据集 ∪ 该项目可见的用例（跨系统用例）名下的数据集"""
        with app_client.factory() as db:
            third = models.Project(name="清关系统")
            db.add(third)
            db.flush()
            cross_case = _add_case(db, world.other_project_id, "跨系统对账", [_node("x1", "查订单")])
            native_case = _add_case(db, third.id, "清关用例", [])
            db.add(models.CaseNodeConfig(case_id=cross_case, node_id="x1", api_id=world.api_id))
            cross = models.DataSet(project_id=world.other_project_id, case_id=cross_case, name="对账场景")
            native = models.DataSet(project_id=third.id, case_id=native_case, name="清关场景")
            db.add_all([cross, native])
            db.commit()
            ids = SimpleNamespace(cross=cross.id, native=native.id, third=third.id, cross_case=cross_case)

        def listed(**query):
            response = app_client.client.get(BASE, params=query)
            assert response.status_code == 200, response.text
            return {d["id"] for d in response.json()}

        assert listed() == {world.dataset_id, ids.cross, ids.native}
        assert listed(case_id=world.case_id) == {world.dataset_id}
        # 对账用例引用了订单系统的接口，所以在订单系统下可见，它的数据集也跟着可见
        assert listed(project_id=world.project_id) == {world.dataset_id, ids.cross}
        assert listed(project_id=world.other_project_id) == {ids.cross}
        assert listed(project_id=ids.third) == {ids.native}
        assert listed(project_id=world.project_id, case_id=ids.cross_case) == {ids.cross}
        assert listed(case_id=999999) == set()

    def test_a_case_created_through_the_api_comes_with_a_bound_default_dataset(self, app_client, world):
        """用例保存钩子会自动建一个已绑定的「默认数据集」：数据集页一打开看到的就是它"""
        created = app_client.client.post("/api/testcases", json={
            "project_id": world.project_id, "name": "新用例",
            "dag_config": {"nodes": [_node("k1", "节点k1")], "edges": []}})

        assert created.status_code == 200, created.text
        listed = app_client.client.get(BASE, params={"case_id": created.json()["id"]}).json()

        assert [(d["name"], d["bound"], d["case_id"]) for d in listed] == [("默认数据集", True, created.json()["id"])]

    def test_get_returns_the_dataset_with_its_rows_and_audit_names(self, app_client, world, tester):
        response = app_client.client.get(f"{BASE}/{world.dataset_id}")

        assert response.status_code == 200, response.text
        assert _without_timestamps(response.json()) == {
            "id": world.dataset_id, "project_id": world.project_id, "case_id": world.case_id,
            "name": "场景A", "description": "首套", "bound": True,
            "rows": [{"id": world.row_id, "dataset_id": world.dataset_id, "row_index": 1, "data": ROW}],
            "created_by": 1, "created_by_name": "测试员",
            "updated_by": 1, "updated_by_name": "测试员",
        }

    @pytest.mark.parametrize("method, suffix, body", [
        ("GET", "", None),
        ("GET", "/params-view", None),
        ("PUT", "", {"name": "x"}),
        ("PUT", "/node-config", {"node_id": "n1", "params": {}}),
        ("DELETE", "", None),
        ("DELETE", "/node-config/n1", None),
    ])
    def test_an_unknown_dataset_is_404(self, app_client, method, suffix, body):
        response = app_client.client.request(method, f"{BASE}/999999{suffix}", json=body)

        assert response.status_code == 404
        assert response.json() == {"detail": "数据集不存在: 999999"}


class TestCreate:
    def test_create_stores_the_dataset_for_its_case(self, app_client, world, tester):
        response = app_client.client.post(BASE, json={
            "project_id": world.project_id, "case_id": world.case_id,
            "name": "场景B", "description": "第二套"})

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["project_id"], body["case_id"], body["name"], body["description"], body["bound"]) == \
            (world.project_id, world.case_id, "场景B", "第二套", False)
        assert (body["created_by"], body["updated_by"], body["created_by_name"]) == (1, 1, "测试员")
        stored = _dataset(app_client, body["id"])
        assert (stored["project_id"], stored["case_id"], stored["name"], stored["description"]) == \
            (world.project_id, world.case_id, "场景B", "第二套")
        assert (stored["bound"], stored["created_by"], stored["updated_by"]) == (False, 1, 1)
        assert _rows(app_client, body["id"]) == []  # 新数据集没有行，首次保存节点配置时才建
        assert _op_logs(app_client) == [("create", body["id"], "场景B", None, "tester")]

    def test_create_for_a_case_that_does_not_exist_is_404(self, app_client, world):
        response = app_client.client.post(BASE, json={
            "project_id": world.project_id, "case_id": 999999, "name": "场景B"})

        assert response.status_code == 404
        assert response.json() == {"detail": "用例不存在: 999999"}

    def test_create_with_a_project_that_is_not_the_cases_is_rejected(self, app_client, world):
        response = app_client.client.post(BASE, json={
            "project_id": world.other_project_id, "case_id": world.case_id, "name": "场景B"})

        assert response.status_code == 400
        assert response.json() == {"detail": "project_id 与用例所属项目不一致"}
        assert _op_logs(app_client) == []

    @pytest.mark.parametrize("name, detail", [
        ("   ", "数据集名称不能为空"),
        ("长" * 101, "名称最多 100 字符"),
    ])
    def test_blank_or_overlong_names_are_rejected(self, app_client, world, name, detail):
        response = app_client.client.post(BASE, json={
            "project_id": world.project_id, "case_id": world.case_id, "name": name})

        assert response.status_code == 400
        assert response.json() == {"detail": detail}

    def test_a_name_of_exactly_100_characters_is_accepted(self, app_client, world):
        body = _create(app_client.client, world.project_id, world.case_id, "长" * 100)

        assert body["name"] == "长" * 100

    def test_missing_fields_are_validation_errors(self, app_client):
        response = app_client.client.post(BASE, json={"project_id": 1, "case_id": 1})

        assert response.status_code == 422
        assert response.json() == {"code": "validation_error", "detail": "name: Field required"}


class TestCopy:
    def test_copy_duplicates_the_rows_under_an_automatic_name(self, app_client, world, tester):
        response = app_client.client.post(f"{BASE}/{world.dataset_id}/copy")

        assert response.status_code == 200, response.text
        copy = response.json()
        assert copy["id"] != world.dataset_id
        assert (copy["name"], copy["case_id"], copy["project_id"], copy["description"], copy["bound"]) == \
            ("场景A-副本", world.case_id, world.project_id, "首套", False)
        assert copy["created_by"] == 1 and copy["created_by_name"] == "测试员"
        assert _rows(app_client, copy["id"]) == [(copy["rows"][0]["id"], 1, ROW)]
        assert copy["rows"][0]["id"] != world.row_id
        assert _op_logs(app_client)[-1] == ("create", copy["id"], f"copy from #{world.dataset_id}", None, "tester")

    def test_the_copy_is_independent_of_its_source(self, app_client, world):
        client = app_client.client
        copy = client.post(f"{BASE}/{world.dataset_id}/copy").json()

        assert _save_node(client, copy["id"], "n2", {"body": {"amount": _const(5)}}).status_code == 200

        assert _rows(app_client, copy["id"])[0][2]["nodes"]["n2"] == {"params": {"body": {"amount": _const(5)}}}
        assert _rows(app_client, world.dataset_id) == [(world.row_id, 1, ROW)]

    def test_copies_get_numbered_names(self, app_client, world):
        client = app_client.client
        first = client.post(f"{BASE}/{world.dataset_id}/copy").json()
        second = client.post(f"{BASE}/{world.dataset_id}/copy").json()

        assert (first["name"], second["name"]) == ("场景A-副本", "场景A-副本2")
        assert {d["id"] for d in client.get(BASE, params={"case_id": world.case_id}).json()} == \
            {world.dataset_id, first["id"], second["id"]}

    def test_copying_an_unknown_dataset_is_rejected(self, app_client):
        response = app_client.client.post(f"{BASE}/999999/copy")

        assert response.status_code == 400
        assert response.json() == {"detail": "数据集不存在: 999999"}
        assert _op_logs(app_client) == []


class TestUpdateAndDelete:
    def test_update_renames_and_redescribes(self, app_client, world, tester):
        response = app_client.client.put(f"{BASE}/{world.dataset_id}",
                                         json={"name": "场景A2", "description": "改过的"})

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["name"], body["description"], body["bound"]) == ("场景A2", "改过的", True)
        assert (body["updated_by"], body["updated_by_name"]) == (1, "测试员")
        stored = _dataset(app_client, world.dataset_id)
        assert (stored["name"], stored["description"], stored["updated_by"]) == ("场景A2", "改过的", 1)
        assert _rows(app_client, world.dataset_id) == [(world.row_id, 1, ROW)]  # 行不动
        assert _op_logs(app_client) == [("update", world.dataset_id, "场景A2", None, "tester")]

    def test_update_with_only_a_description_keeps_the_name(self, app_client, world):
        response = app_client.client.put(f"{BASE}/{world.dataset_id}", json={"description": "只改描述"})

        assert response.status_code == 200
        assert (response.json()["name"], response.json()["description"]) == ("场景A", "只改描述")

    def test_a_blank_name_is_rejected_and_nothing_changes(self, app_client, world):
        response = app_client.client.put(f"{BASE}/{world.dataset_id}",
                                         json={"name": "   ", "description": "不该落下"})

        assert response.status_code == 400
        assert response.json() == {"detail": "数据集名称不能为空"}
        stored = _dataset(app_client, world.dataset_id)
        assert (stored["name"], stored["description"]) == ("场景A", "首套")
        assert _op_logs(app_client) == []

    def test_an_overlong_name_is_rejected_and_nothing_changes(self, app_client, world):
        """与新建同口径：名称最多 100 字符。此前改名不查——内存库里悄悄存下，MySQL 严格模式下是 500"""
        response = app_client.client.put(f"{BASE}/{world.dataset_id}", json={"name": "长" * 101})

        assert response.status_code == 400
        assert response.json() == {"detail": "名称最多 100 字符"}
        assert _dataset(app_client, world.dataset_id)["name"] == "场景A"
        assert _op_logs(app_client) == []

    def test_a_name_of_exactly_100_characters_can_be_set(self, app_client, world):
        response = app_client.client.put(f"{BASE}/{world.dataset_id}", json={"name": "长" * 100})

        assert response.status_code == 200
        assert response.json()["name"] == "长" * 100

    def test_a_bound_dataset_cannot_be_deleted(self, app_client, world):
        response = app_client.client.delete(f"{BASE}/{world.dataset_id}")

        assert response.status_code == 400
        assert response.json() == {"detail": "数据集已被用例绑定（bound），请先在用例「绑定数据集」中取消勾选再删除"}
        assert _dataset(app_client, world.dataset_id)["bound"] is True
        assert _rows(app_client, world.dataset_id) == [(world.row_id, 1, ROW)]
        assert _op_logs(app_client) == []

    def test_an_unbound_dataset_is_deleted_together_with_its_rows(self, app_client, world):
        client = app_client.client
        unbound = _create(client, world.project_id, world.case_id, "场景B")
        assert _save_node(client, unbound["id"], "n1", {"body": {"order_no": _const("ON9")}}).status_code == 200
        assert len(_rows(app_client, unbound["id"])) == 1

        response = client.delete(f"{BASE}/{unbound['id']}")

        assert response.status_code == 200
        assert response.json() == {"message": "已删除"}
        assert _dataset(app_client, unbound["id"]) is None
        assert _rows(app_client, unbound["id"]) == []
        assert _dataset(app_client, world.dataset_id) is not None  # 别的数据集不受影响
        assert _op_logs(app_client)[-1][:3] == ("delete", unbound["id"], "场景B")


class TestParamsView:
    def test_view_is_organised_by_canvas_nodes(self, app_client, world):
        """节点 = 画布节点 × 接口字段 × 行内现值 × 静态产出（参数路径、末段别名、后置提取名）"""
        response = app_client.client.get(f"{BASE}/{world.dataset_id}/params-view")

        assert response.status_code == 200, response.text
        field_1, field_2 = world.field_ids
        assert response.json() == {
            "dataset_id": world.dataset_id, "case_id": world.case_id,
            "nodes": [
                {"node_id": "n1", "label": "创建订单", "api_id": world.api_id, "api_name": "POST /order",
                 "fields": [
                     {"id": field_1, "api_id": world.api_id, "key": "order_no", "label": "订单号",
                      "field_type": "string", "required": True, "default_value": None, "remark": None, "sort_order": 0},
                     {"id": field_2, "api_id": world.api_id, "key": "to_customer.put_amount", "label": "放入金额",
                      "field_type": "int", "required": False, "default_value": None, "remark": None, "sort_order": 1}],
                 "params": N1_PARAMS,
                 "productions": ["order_id", "order_no", "put_amount", "to_customer.put_amount"],
                 "contract_template_id": world.template_id, "contract_template_name": "精简提交"},
                # n2 在编排里没有节点配置：接口 / 字段 / 模板都是空的
                {"node_id": "n2", "label": "付款", "api_id": None, "api_name": "", "fields": [],
                 "params": N2_PARAMS, "productions": ["amount"],
                 "contract_template_id": None, "contract_template_name": None},
            ],
            "edges": [{"source": "n1", "target": "n2"}],
            "orphan_node_ids": ["ghost"],  # 行内配了、画布上已没有的节点
        }

    def test_node_tabs_follow_the_execution_order_and_tolerate_bad_shapes(self, app_client, world):
        """页签按用例实际执行的顺序：有连线的按连线（a_top → b_left），其余按引擎启动它们的顺序
        （节点 id 字典序）。此前按画布位置排（y 主序、x 次序）——节点摆得零散时和执行顺序对不上。
        编排里的坏数据（不是字典的节点 / 连线、空 id、坏坐标）不影响：照旧被忽略，页面不会打不开"""
        client = app_client.client
        nodes = [
            _node("z_bottom", "底", x=10, y=900),
            _node("a_top", "顶", x=50, y=100),
            _node("c_right", "右", x=900, y=500),
            _node("b_left", "左", x=100, y=500),
            _node("m_unplaced", "无坐标"),
            {"id": "q_none", "position": {"x": None, "y": None}, "data": {"label": "空坐标"}},
            {"id": "n_bad", "position": "oops", "data": {"label": "坏坐标"}},
            {"id": "p_zero", "position": {"x": 0, "y": 0}, "data": {}},
            "不是字典的节点",
            {"id": ""},  # 空 id 不算节点
        ]
        with app_client.factory() as db:
            case_id = _add_case(db, world.project_id, "多节点", nodes,
                                edges=[{"id": "e1", "source": "a_top", "target": "b_left"},
                                       "不是字典的边", {"id": "e2", "source": "a_top"}])
            db.commit()
        dataset = _create(client, world.project_id, case_id, "空数据集")

        response = client.get(f"{BASE}/{dataset['id']}/params-view")

        assert response.status_code == 200, response.text
        body = response.json()
        assert [n["node_id"] for n in body["nodes"]] == [
            "a_top", "b_left", "c_right", "m_unplaced", "n_bad", "p_zero", "q_none", "z_bottom"]
        # label：有中文名用中文名，没有就回退为节点 id
        assert [n["label"] for n in body["nodes"]] == [
            "顶", "左", "右", "无坐标", "坏坐标", "p_zero", "空坐标", "底"]
        assert all(n["params"] == {} and n["productions"] == [] for n in body["nodes"])  # 没有行：现值为空
        assert body["edges"] == [{"source": "a_top", "target": "b_left"}, {"source": "a_top", "target": None}]
        assert body["orphan_node_ids"] == []

    def test_a_node_bound_to_an_api_without_fields_shows_the_api_but_no_fields(self, app_client, world):
        with app_client.factory() as db:
            api = models.ApiDefinition(project_id=world.project_id, name="心跳", code="ping", method="GET", path="/ping")
            db.add(api)
            db.flush()
            case_id = _add_case(db, world.project_id, "只有接口", [_node("h1", "心跳")])
            db.add(models.CaseNodeConfig(case_id=case_id, node_id="h1", api_id=api.id))
            db.commit()
            api_id = api.id
        dataset = _create(app_client.client, world.project_id, case_id, "心跳数据")

        node = app_client.client.get(f"{BASE}/{dataset['id']}/params-view").json()["nodes"][0]

        assert (node["api_id"], node["api_name"], node["fields"]) == (api_id, "GET /ping", [])
        assert (node["contract_template_id"], node["contract_template_name"]) == (None, None)

    def test_a_node_config_without_an_api_is_empty(self, app_client, world):
        with app_client.factory() as db:
            case_id = _add_case(db, world.project_id, "空壳", [_node("s1", "空壳节点")])
            db.add(models.CaseNodeConfig(case_id=case_id, node_id="s1"))
            db.commit()
        dataset = _create(app_client.client, world.project_id, case_id, "空壳数据")

        node = app_client.client.get(f"{BASE}/{dataset['id']}/params-view").json()["nodes"][0]

        assert node == {"node_id": "s1", "label": "空壳节点", "api_id": None, "api_name": "", "fields": [],
                        "params": {}, "productions": [], "contract_template_id": None, "contract_template_name": None}


class TestOwnerCaseMissing:
    def test_a_dataset_whose_owner_case_is_gone_names_the_missing_case(self, app_client, world):
        """归属用例已经不在库里（遗留数据）：读归属用例的两个入口都 404 并点名用例 id。
        外键约束开着时造不出这种数据，所以先在这条连接上临时关掉约束删掉用例，测完恢复。"""
        raw = app_client.engine.raw_connection()
        try:
            raw.cursor().execute("PRAGMA foreign_keys=OFF")
            raw.cursor().execute("DELETE FROM test_cases WHERE id = ?", (world.case_id,))
            raw.commit()
        finally:
            raw.rollback()  # PRAGMA foreign_keys 在事务里不生效：先把隐式事务收掉
            raw.cursor().execute("PRAGMA foreign_keys=ON")
            raw.close()
        with app_client.engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1

        view = app_client.client.get(f"{BASE}/{world.dataset_id}/params-view")
        save = _save_node(app_client.client, world.dataset_id, "n1", {"body": {}})

        missing = f"归属用例不存在: {world.case_id}"
        assert view.status_code == 404 and view.json() == {"detail": missing}
        assert save.status_code == 404 and save.json() == {"detail": missing}
        assert _dataset(app_client, world.dataset_id) is not None  # 数据集本身还在


class TestSaveNodeConfig:
    def test_saving_replaces_that_nodes_params_and_leaves_the_rest(self, app_client, world, tester):
        response = _save_node(app_client.client, world.dataset_id, "n2",
                              {"body": {"amount": _ref("n1", "order_no")}})

        assert response.status_code == 200, response.text
        assert response.json()["updated_by"] == 1 and response.json()["updated_by_name"] == "测试员"
        nodes = _rows(app_client, world.dataset_id)[0][2]["nodes"]
        assert nodes["n2"] == {"params": {"body": {"amount": _ref("n1", "order_no")}}}
        assert nodes["n1"] == {"params": N1_PARAMS} and nodes["ghost"] == {"params": GHOST_PARAMS}
        assert _op_logs(app_client) == [("update", world.dataset_id, "node-config n2 (1 参数)", None, "tester")]

    def test_a_dataset_without_a_row_gets_one_on_its_first_save(self, app_client, world):
        dataset = _create(app_client.client, world.project_id, world.case_id, "场景B")

        response = _save_node(app_client.client, dataset["id"], "n1", {"body": {"order_no": _const("ON2")}})

        assert response.status_code == 200, response.text
        assert _rows(app_client, dataset["id"]) == [
            (response.json()["rows"][0]["id"], 1, {"nodes": {"n1": {"params": {"body": {"order_no": _const("ON2")}}}}})]

    def test_headers_only_params_are_saved_and_counted_as_zero_body_parameters(self, app_client, world):
        params = {"headers": {"X-Trace-Id": _const("t-1")}}

        response = _save_node(app_client.client, world.dataset_id, "n1", params)

        assert response.status_code == 200, response.text
        assert _rows(app_client, world.dataset_id)[0][2]["nodes"]["n1"] == {"params": params}
        assert _op_logs(app_client)[-1][2] == "node-config n1 (0 参数)"

    def test_a_node_that_is_not_on_the_canvas_cannot_be_saved(self, app_client, world):
        """行里的 ghost 是画布上已删的节点：只能清理，不能再保存"""
        response = _save_node(app_client.client, world.dataset_id, "ghost", {"body": {}})

        assert response.status_code == 400
        assert response.json() == {"detail": "节点 ghost 不在用例编排中（可能已被删除，请刷新页面）"}
        assert _rows(app_client, world.dataset_id) == [(world.row_id, 1, ROW)]

    @pytest.mark.parametrize("params, detail", [
        ({"body": {"x": {"source": "magic"}}}, "节点 「付款」(n2) 参数 x：未知来源 'magic'"),
        ({"body": {"x": _ref("n9", "a")}}, "节点 「付款」(n2) 参数 x：引用了不存在的节点 'n9'"),
    ])
    def test_invalid_sources_and_references_are_rejected_with_the_offending_parameter(self, app_client, world, params, detail):
        response = _save_node(app_client.client, world.dataset_id, "n2", params)

        assert response.status_code == 400
        assert response.json() == {"detail": detail}
        assert _rows(app_client, world.dataset_id) == [(world.row_id, 1, ROW)]

    def test_a_reference_to_something_the_upstream_node_does_not_produce_is_rejected(self, app_client, world):
        response = _save_node(app_client.client, world.dataset_id, "n2", {"body": {"x": _ref("n1", "missing")}})

        assert response.status_code == 400
        assert response.json() == {"detail": "节点 「付款」(n2) 参数 x：悬空引用 「创建订单」(n1).missing"
                                              "（该节点产出：['order_id', 'order_no', 'put_amount', 'to_customer.put_amount']）"}

    def test_a_reference_to_a_later_node_is_rejected(self, app_client, world):
        response = _save_node(app_client.client, world.dataset_id, "n1", {"body": {"x": _ref("n2", "amount")}})

        assert response.status_code == 400
        assert response.json() == {"detail": "节点 「创建订单」(n1) 参数 x：引用了拓扑后置节点 「付款」(n2)"
                                              "（引用目标必须在该节点之前执行）"}

    def test_validation_uses_the_other_nodes_current_values(self, app_client, world):
        """保存 n1 时，n2 按它行内的现值一起校验：拿掉 n2 还在引用的参数会被拦下"""
        client = app_client.client
        assert _save_node(client, world.dataset_id, "n2", {"body": {"amount": _ref("n1", "order_no")}}).status_code == 200

        response = _save_node(client, world.dataset_id, "n1", {"body": {"only_this": _const(1)}})

        assert response.status_code == 400
        assert response.json() == {"detail": "节点 「付款」(n2) 参数 amount：悬空引用 「创建订单」(n1).order_no"
                                              "（该节点产出：['only_this', 'order_id']）"}
        assert _rows(app_client, world.dataset_id)[0][2]["nodes"]["n1"] == {"params": N1_PARAMS}

    def test_at_most_twenty_errors_are_listed(self, app_client, world):
        params = {"body": {f"p{i}": {"source": "magic"} for i in range(25)}}

        response = _save_node(app_client.client, world.dataset_id, "n2", params)

        assert response.status_code == 400
        detail = response.json()["detail"]
        assert detail.startswith("节点 「付款」(n2) 参数 p0：未知来源 'magic'；")
        assert detail.count("；") == 19  # 20 条，条间以「；」分隔
        assert "p19" in detail and "p20" not in detail

    def test_saving_is_blocked_while_the_owner_case_is_running(self, app_client, world):
        execution_id = _start_execution(app_client, world.case_id, started_at=datetime.now())

        response = _save_node(app_client.client, world.dataset_id, "n2", {"body": {}})

        assert response.status_code == 400
        assert response.json() == {"detail": f"用例正在执行中#{execution_id}：执行读的是开跑时的配置，此时保存会让报告和当前配置对不上，保存节点入参配置已被阻止；"
                                             "请等执行结束，或到执行记录中手动终止后再保存"}
        assert _rows(app_client, world.dataset_id) == [(world.row_id, 1, ROW)]

    def test_a_zombie_running_record_past_the_cutoff_does_not_block(self, app_client, world):
        _start_execution(app_client, world.case_id, started_at=datetime.now() - timedelta(hours=7))

        response = _save_node(app_client.client, world.dataset_id, "n2", {"body": {"amount": _const(1)}})

        assert response.status_code == 200, response.text
        assert _rows(app_client, world.dataset_id)[0][2]["nodes"]["n2"] == {"params": {"body": {"amount": _const(1)}}}

    def test_a_plain_member_can_save_under_their_own_id(self, app_client, world):
        app_client.app.dependency_overrides[app_client.get_current_user] = lambda: models.User(
            id=2, username="member", name="成员", role="member")

        response = _save_node(app_client.client, world.dataset_id, "n2", {"body": {"amount": _const(2)}})

        assert response.status_code == 200, response.text
        assert response.json()["updated_by"] == 2
        assert _op_logs(app_client)[-1][4] == "member"

    def test_anonymous_calls_are_rejected(self, app_client, world):
        app_client.app.dependency_overrides.pop(app_client.get_current_user)

        response = app_client.client.get(BASE)

        assert response.status_code == 401


class TestRemoveNodeConfig:
    def test_removing_an_orphan_node_drops_only_that_node(self, app_client, world, tester):
        response = app_client.client.delete(f"{BASE}/{world.dataset_id}/node-config/ghost")

        assert response.status_code == 200, response.text
        assert (response.json()["updated_by"], response.json()["updated_by_name"]) == (1, "测试员")
        nodes = _rows(app_client, world.dataset_id)[0][2]["nodes"]
        assert nodes == {"n1": {"params": N1_PARAMS}, "n2": {"params": N2_PARAMS}}
        assert _op_logs(app_client) == [("update", world.dataset_id, "remove node-config ghost", None, "tester")]

    def test_removing_a_node_that_has_no_config_changes_nothing(self, app_client, world):
        before = (_rows(app_client, world.dataset_id), _dataset(app_client, world.dataset_id)["updated_at"])

        response = app_client.client.delete(f"{BASE}/{world.dataset_id}/node-config/nope")

        assert response.status_code == 200
        assert (_rows(app_client, world.dataset_id), _dataset(app_client, world.dataset_id)["updated_at"]) == before

    def test_removing_from_a_dataset_without_rows_changes_nothing(self, app_client, world):
        dataset = _create(app_client.client, world.project_id, world.case_id, "场景B")

        response = app_client.client.delete(f"{BASE}/{dataset['id']}/node-config/n1")

        assert response.status_code == 200
        assert response.json()["rows"] == []
        assert _rows(app_client, dataset["id"]) == []

    def test_removing_is_blocked_while_the_owner_case_is_running(self, app_client, world):
        execution_id = _start_execution(app_client, world.case_id, started_at=datetime.now())

        response = app_client.client.delete(f"{BASE}/{world.dataset_id}/node-config/ghost")

        assert response.status_code == 400
        assert response.json() == {"detail": f"用例正在执行中#{execution_id}：执行读的是开跑时的配置，此时保存会让报告和当前配置对不上，清理节点入参配置已被阻止；"
                                             "请等执行结束，或到执行记录中手动终止后再保存"}
        assert _rows(app_client, world.dataset_id) == [(world.row_id, 1, ROW)]


class TestParamsViewNodeOrder:
    """节点页签的顺序 = 用例实际执行的顺序（由连线决定）。"""

    def _tab_order(self, app_client, nodes, edges=()):
        with app_client.factory() as db:
            project = models.Project(name="订单系统")
            db.add(project)
            db.flush()
            case_id = _add_case(db, project.id, "订舱链路", nodes, edges)
            dataset = models.DataSet(project_id=project.id, case_id=case_id, name="场景A", bound=True)
            db.add(dataset)
            db.commit()
            dataset_id = dataset.id
        view = app_client.client.get(f"{BASE}/{dataset_id}/params-view").json()
        return [node["node_id"] for node in view["nodes"]]

    def test_node_tabs_follow_the_execution_order_not_where_the_nodes_sit_on_the_canvas(self, app_client):
        """提交订单 → 保存订舱费用 → 发起资产推送审批 → 审核：画布上四个节点摆得零散。
        此前页签按画布位置排（从上到下、从左到右），和实际执行的顺序对不上，编辑数据集时有歧义
        （线上反馈：显示成了 发起资产推送审批、保存订舱费用、提交订单、审核）"""
        order = self._tab_order(app_client, [
            _node("submit", "提交订单", x=600, y=900),
            _node("fee", "保存订舱费用", x=100, y=500),
            _node("approve", "发起资产推送审批", x=50, y=100),
            _node("audit", "审核", x=900, y=300),
        ], [{"source": "submit", "target": "fee"}, {"source": "fee", "target": "approve"},
            {"source": "approve", "target": "audit"}])

        assert order == ["submit", "fee", "approve", "audit"]

    def test_independent_nodes_follow_the_order_the_engine_runs_them_in(self, app_client):
        """没有连线的并行节点：按执行引擎启动它们的顺序（节点 id 字典序）排，和报告里的步骤顺序一致"""
        order = self._tab_order(app_client, [_node("c"), _node("a"), _node("b")])

        assert order == ["a", "b", "c"]

    def test_nodes_the_engine_would_skip_still_show_up_at_the_end(self, app_client):
        """成环的节点引擎不执行，但配置过入参：排在最后，不至于从页签里消失、没法清理"""
        order = self._tab_order(app_client, [_node("a"), _node("x"), _node("b"), _node("y")],
                                [{"source": "a", "target": "b"}, {"source": "x", "target": "y"},
                                 {"source": "y", "target": "x"}])

        assert order == ["a", "b", "x", "y"]
