"""用例路由（routers/testcases.py）黑盒测试：用例分组 4 个端点 + 用例 16 个端点。

真实应用（app.main:app）跑在一次性 SQLite 库上，请求一律视为已登录的管理员 tester。
项目 / 环境 / 接口 / 用例 / 分组 / 数据集都经各自的真实路由造出，再打被测路由；
只有没有路由可达的数据（用户表、数据集行、执行中的执行记录、定时任务行）直接写库。

跨系统用例（原生项目 A、节点引用项目 B 的接口）在两个项目下都可见，列表会按
「发起视角」改写分组与环境——这部分最容易回归，单独成类（TestCrossProjectView）。
调度器是进程内 APScheduler：删除用例会通知它移除 job，测试里把 scheduler_service
的方法换成只记录调用的替身，绝不真正注册 job。
"""
import io
import re
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook

from app import auth, models
from app.services.scheduler import scheduler_service

NOT_FOUND_CASE = {"detail": "用例不存在"}


# ============ 造数与读库辅助 ============

def _node(node_id, label=None, x=0, y=0):
    return {"id": node_id, "position": {"x": x, "y": y}, "data": {"label": label or node_id}}


def _chain(*node_ids):
    """一条直线 DAG：node_ids 依次相连（无参 = 空画布）"""
    nodes = [_node(n, x=i * 200) for i, n in enumerate(node_ids)]
    edges = [{"id": f"e_{a}_{b}", "source": a, "target": b} for a, b in zip(node_ids, node_ids[1:])]
    return {"nodes": nodes, "edges": edges}


def _nc(node_id, api_id=None, **extra):
    """节点配置载荷：只带结构层（接口绑定 + 可选的环境 / 模板 / 提取 / 断言）"""
    return {"node_id": node_id, "api_id": api_id, **extra}


class _Seed:
    """经真实路由造基础数据：每个方法断言 200 并返回响应 JSON"""

    def __init__(self, client):
        self.client = client

    def _post(self, path, payload):
        response = self.client.post(path, json=payload)
        assert response.status_code == 200, response.text
        return response.json()

    def project(self, name):
        return self._post("/api/projects", {"name": name})

    def environment(self, project_id, name, *, is_default=False):
        return self._post("/api/environments", {"project_id": project_id, "name": name,
                                                "base_url": "http://sut", "is_default": is_default})

    def api(self, project_id, name, code, path, *, fields=()):
        return self._post("/api/apis", {"project_id": project_id, "name": name, "code": code,
                                        "method": "POST", "path": path, "fields": list(fields)})

    def template(self, api_id, name, field_keys):
        return self._post(f"/api/apis/{api_id}/contract-templates", {"name": name, "field_keys": field_keys})

    def group(self, project_id, name, *, parent_id=None, sort_order=0):
        return self._post("/api/case-groups", {"project_id": project_id, "name": name,
                                               "parent_id": parent_id, "sort_order": sort_order})

    def dataset(self, project_id, case_id, name):
        return self._post("/api/datasets", {"project_id": project_id, "case_id": case_id, "name": name})

    def case(self, project_id, name, *, dag=None, node_configs=(), env_id=None, group_id=None, description=None):
        payload = {"project_id": project_id, "name": name, "dag_config": dag or _chain(),
                   "node_configs": list(node_configs)}
        for key, value in (("env_id", env_id), ("group_id", group_id), ("description", description)):
            if value is not None:
                payload[key] = value
        return self._post("/api/testcases", payload)


@pytest.fixture()
def world(app_client):
    """双项目舞台：物流（原生）与亿海融，各有环境与接口；物流的接口上带一个契约模板"""
    seed = _Seed(app_client.client)
    pa, pb = seed.project("物流系统"), seed.project("亿海融")
    env_a = seed.environment(pa["id"], "物流-test", is_default=True)
    env_a2 = seed.environment(pa["id"], "物流-prod")
    env_b = seed.environment(pb["id"], "亿海融-test", is_default=True)
    api_a = seed.api(pa["id"], "创建订单", "order_create", "/order", fields=[
        {"key": "order_no", "label": "订单号", "default_value": "A1"},
        {"key": "remark", "label": "备注", "default_value": "尽快"},
    ])
    api_b = seed.api(pb["id"], "推送资产", "asset_push", "/asset", fields=[
        {"key": "asset_no", "default_value": "B1"},
    ])
    tpl_a = seed.template(api_a["id"], "精简", ["order_no"])
    return SimpleNamespace(client=app_client.client, seed=seed, pa=pa, pb=pb,
                           env_a=env_a, env_a2=env_a2, env_b=env_b, api_a=api_a, api_b=api_b, tpl_a=tpl_a)


@pytest.fixture()
def people(app_client):
    """用户表里的两行：tester（替身用户 id=1）与 member（id=2）——审计名回填要查用户表"""
    with app_client.factory() as db:
        db.add_all([
            models.User(id=1, username="tester", password_hash="x", name="测试员", role="admin"),
            models.User(id=2, username="member", password_hash="x", name="成员", role="member"),
        ])
        db.commit()
    return SimpleNamespace(admin_id=1, member_id=2, admin_name="测试员", member_name="成员")


def _act_as(app_client, user_id, role="member"):
    """之后的请求改由另一个用户发起（替身用户不在用户表也不影响：审计名回查得到就填）"""
    app_client.app.dependency_overrides[app_client.get_current_user] = lambda: models.User(
        id=user_id, username=f"u{user_id}", name=f"用户{user_id}", role=role)


def _node_configs(app_client, case_id):
    """{node_id: 结构配置}——会话关掉后 ORM 行的惰性关系读不了，这里只取标量"""
    with app_client.factory() as db:
        rows = db.query(models.CaseNodeConfig).filter(models.CaseNodeConfig.case_id == case_id).all()
        return {nc.node_id: {"api_id": nc.api_id, "env_id": nc.env_id,
                             "contract_template_id": nc.contract_template_id,
                             "post_extract": nc.post_extract, "assertions": nc.assertions,
                             "wait_after_ms": nc.wait_after_ms} for nc in rows}


def _datasets(app_client, case_id):
    """{数据集名: (是否 bound, 行数据列表)}"""
    with app_client.factory() as db:
        rows = db.query(models.DataSet).filter(models.DataSet.case_id == case_id) \
            .order_by(models.DataSet.id).all()
        return {d.name: (d.bound, [dict(r.data or {}) for r in d.rows]) for d in rows}


def _case_row(app_client, case_id):
    with app_client.factory() as db:
        case = db.get(models.TestCase, case_id)
        if case is None:
            return None
        return SimpleNamespace(name=case.name, description=case.description, group_id=case.group_id,
                               env_id=case.env_id, dag_config=case.dag_config, project_id=case.project_id,
                               created_by=case.created_by, updated_by=case.updated_by, sort_order=case.sort_order,
                               updated_at=case.updated_at)


def _logs(app_client, action, target_type):
    """操作日志 [(target_id, 该行的文字)]，按写入顺序。说明文字落在 target_name 还是 detail
    因端点而异（目标名称 / 详情两列），这里两列合并着看"""
    with app_client.factory() as db:
        rows = db.query(models.OperationLog).filter_by(action=action, target_type=target_type) \
            .order_by(models.OperationLog.id).all()
        return [(r.target_id, " ".join(p for p in (r.target_name, r.detail) if p)) for r in rows]


def _add_execution(app_client, case_id, *, status="running", started_at=None, trigger_type="manual"):
    """直接写一条执行记录：执行线程不归这组路由管，只要库里有一条「在跑」的记录"""
    with app_client.factory() as db:
        record = models.ExecutionRecord(case_id=case_id, env_id=None, status=status, trigger_type=trigger_type,
                                        started_at=started_at or datetime.now(), summary={})
        db.add(record)
        db.commit()
        return record.id


def _cross_case(world, name="跨系统-推送", *, node_env=False, **kwargs):
    """原生在物流的跨系统用例：n1 走物流接口，n2 走亿海融接口（node_env=True 时 n2 再绑亿海融的环境）"""
    return world.seed.case(world.pa["id"], name, dag=_chain("n1", "n2"), env_id=world.env_a["id"],
                           node_configs=[_nc("n1", world.api_a["id"]),
                                         _nc("n2", world.api_b["id"], env_id=world.env_b["id"] if node_env else None)],
                           **kwargs)


# ============ 用例分组 ============

class TestGroups:
    def test_create_group(self, app_client, world):
        response = world.client.post("/api/case-groups", json={"project_id": world.pa["id"], "name": "冒烟"})
        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["project_id"], body["name"], body["parent_id"], body["sort_order"]) == (world.pa["id"], "冒烟", None, 0)
        assert body["created_at"]
        with app_client.factory() as db:
            assert db.get(models.CaseGroup, body["id"]).name == "冒烟"
            log = db.query(models.OperationLog).filter_by(action="create", target_type="case_group").one()
            assert (log.target_id, log.target_name, log.username) == (body["id"], "冒烟", "tester")

    def test_create_group_requires_a_name(self, world):
        response = world.client.post("/api/case-groups", json={"project_id": world.pa["id"]})
        assert response.status_code == 422
        assert response.json() == {"code": "validation_error", "detail": "name: Field required"}

    def test_create_sub_group_under_a_parent(self, world):
        parent = world.seed.group(world.pa["id"], "订单")
        child = world.seed.group(world.pa["id"], "下单", parent_id=parent["id"], sort_order=3)
        assert (child["parent_id"], child["sort_order"]) == (parent["id"], 3)

    def test_group_under_a_missing_project_is_not_created(self, app_client, world):
        """没有项目存在性预检，靠外键兜底：统一错误模型把约束冲突报成 409，库里不留孤儿分组"""
        response = world.client.post("/api/case-groups", json={"project_id": 99999, "name": "孤儿"})
        assert response.status_code == 409
        assert response.json()["code"] == "data_conflict"
        with app_client.factory() as db:
            assert db.query(models.CaseGroup).count() == 0

    def test_list_is_scoped_to_the_project_and_ordered_by_sort_order(self, world):
        world.seed.group(world.pa["id"], "下单", sort_order=2)
        world.seed.group(world.pa["id"], "支付", sort_order=1)
        world.seed.group(world.pb["id"], "亿海融-资产")
        response = world.client.get("/api/case-groups", params={"project_id": world.pa["id"]})
        assert response.status_code == 200
        assert [g["name"] for g in response.json()] == ["支付", "下单"]

    def test_list_requires_project_id(self, world):
        response = world.client.get("/api/case-groups")
        assert response.status_code == 422
        assert response.json()["detail"] == "query.project_id: Field required"

    def test_update_group(self, app_client, world):
        group = world.seed.group(world.pa["id"], "冒烟")
        response = world.client.put(f"/api/case-groups/{group['id']}", json={"name": "冒烟-改", "sort_order": 5})
        assert response.status_code == 200, response.text
        assert (response.json()["name"], response.json()["sort_order"]) == ("冒烟-改", 5)
        assert response.json()["project_id"] == world.pa["id"]
        with app_client.factory() as db:
            row = db.get(models.CaseGroup, group["id"])
            assert (row.name, row.sort_order) == ("冒烟-改", 5)
        assert _logs(app_client, "update", "case_group") == [(group["id"], "冒烟-改")]

    def test_update_missing_group_is_404(self, world):
        response = world.client.put("/api/case-groups/99999", json={"name": "改"})
        assert response.status_code == 404
        assert response.json() == {"detail": "用例分组不存在"}

    def test_delete_empty_group(self, app_client, world):
        group = world.seed.group(world.pa["id"], "待删")
        response = world.client.delete(f"/api/case-groups/{group['id']}")
        assert response.status_code == 200, response.text
        assert response.json() == {"message": "已删除"}
        with app_client.factory() as db:
            assert db.get(models.CaseGroup, group["id"]) is None
        assert _logs(app_client, "delete", "case_group") == [(group["id"], "待删")]

    def test_delete_missing_group_is_404(self, world):
        response = world.client.delete("/api/case-groups/99999")
        assert response.status_code == 404
        assert response.json() == {"detail": "用例分组不存在"}

    def test_group_with_sub_groups_cannot_be_deleted(self, app_client, world):
        parent = world.seed.group(world.pa["id"], "订单")
        child = world.seed.group(world.pa["id"], "下单", parent_id=parent["id"])
        response = world.client.delete(f"/api/case-groups/{parent['id']}")
        assert response.status_code == 400
        assert "子分组" in response.json()["detail"]
        with app_client.factory() as db:
            assert db.get(models.CaseGroup, parent["id"]) is not None and db.get(models.CaseGroup, child["id"]) is not None
        assert _logs(app_client, "delete", "case_group") == []

    def test_group_with_cases_cannot_be_deleted(self, app_client, world):
        group = world.seed.group(world.pa["id"], "冒烟")
        case = world.seed.case(world.pa["id"], "下单链路", group_id=group["id"])
        response = world.client.delete(f"/api/case-groups/{group['id']}")
        assert response.status_code == 400
        assert "用例" in response.json()["detail"]
        assert _case_row(app_client, case["id"]).group_id == group["id"]

    def test_group_can_be_deleted_once_its_cases_are_moved_out(self, app_client, world):
        group = world.seed.group(world.pa["id"], "冒烟")
        other = world.seed.group(world.pa["id"], "回归")
        case = world.seed.case(world.pa["id"], "下单链路", group_id=group["id"])
        assert world.client.post("/api/testcases/batch-move",
                                 json={"case_ids": [case["id"]], "group_id": other["id"]}).status_code == 200
        assert world.client.delete(f"/api/case-groups/{group['id']}").status_code == 200
        assert _case_row(app_client, case["id"]).group_id == other["id"]


# ============ 创建用例 ============

class TestCreateCase:
    def test_create_persists_the_case_its_nodes_and_a_default_dataset(self, app_client, world, people):
        group = world.seed.group(world.pa["id"], "冒烟")
        dag = _chain("n1", "n2")
        dag["nodes"][0]["data"]["label"] = "下单"
        response = world.client.post("/api/testcases", json={
            "project_id": world.pa["id"], "group_id": group["id"], "name": "下单链路", "description": "两步",
            "env_id": world.env_a["id"], "dag_config": dag, "node_configs": [
                _nc("n1", world.api_a["id"],
                    post_extract=[{"name": "order_id", "source": "json", "jsonpath": "$.data.id"}],
                    assertions=[{"type": "response_status_equals", "expected": 200}],
                    wait_after_ms=100, contract_template_id=world.tpl_a["id"]),
                _nc("n2", world.api_b["id"], env_id=world.env_b["id"]),
            ]})
        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["project_id"], body["group_id"], body["name"], body["description"]) == (world.pa["id"], group["id"], "下单链路", "两步")
        assert (body["env_id"], body["env_name"]) == (world.env_a["id"], "物流-test")
        assert (body["created_by"], body["created_by_name"], body["updated_by"], body["updated_by_name"]) == (1, "测试员", 1, "测试员")
        assert body["dag_config"] == dag
        assert [(nc["node_id"], nc["api_id"], nc["env_id"], nc["contract_template_id"], nc["wait_after_ms"])
                for nc in body["node_configs"]] == [("n1", world.api_a["id"], None, world.tpl_a["id"], 100),
                                                    ("n2", world.api_b["id"], world.env_b["id"], None, 0)]
        # 派生归属 = 原生项目 ∪ 节点引用接口的项目
        assert body["involved_project_ids"] == sorted([world.pa["id"], world.pb["id"]])
        # 新用例自动建「默认数据集」并置 bound
        datasets = _datasets(app_client, body["id"])
        assert body["bound_dataset_ids"] and len(body["bound_dataset_ids"]) == 1
        assert datasets["默认数据集"][0] is True
        nodes = datasets["默认数据集"][1][0]["nodes"]
        # 示例值初始化：每个节点按所绑接口的字段默认值生成 constant 参数
        assert nodes["n1"]["params"]["body"] == {"order_no": {"source": "constant", "value": "A1"},
                                                 "remark": {"source": "constant", "value": "尽快"}}
        assert nodes["n2"]["params"]["body"] == {"asset_no": {"source": "constant", "value": "B1"}}
        row = _case_row(app_client, body["id"])
        assert (row.name, row.env_id, row.group_id, row.created_by, row.updated_by) == ("下单链路", world.env_a["id"], group["id"], 1, 1)
        assert _logs(app_client, "create", "testcase") == [(body["id"], "下单链路")]

    def test_create_requires_project_name_and_dag(self, world):
        response = world.client.post("/api/testcases", json={"name": "缺项"})
        assert response.status_code == 422
        detail = response.json()["detail"]
        assert response.json()["code"] == "validation_error"
        assert "project_id: Field required" in detail and "dag_config: Field required" in detail

    def test_create_rejects_dag_that_is_not_an_object(self, world):
        response = world.client.post("/api/testcases", json={"project_id": world.pa["id"], "name": "x", "dag_config": []})
        assert response.status_code == 422
        assert "dag_config" in response.json()["detail"]

    @pytest.mark.parametrize("sql, fragment", [
        ("SELECT pay_idfrom sys_order", "粘连"),
        ("pay_id from sys_order", "开头"),
        ("SELECT pay_id, bl_no WHERE x = 1", "FROM"),
    ])
    def test_create_rejects_suspicious_post_extract_sql(self, app_client, world, sql, fragment):
        response = world.client.post("/api/testcases", json={
            "project_id": world.pa["id"], "name": "坏 SQL", "dag_config": _chain("n1"),
            "node_configs": [_nc("n1", world.api_a["id"],
                                 post_extract=[{"name": "pay_id", "source": "db", "sql": sql, "field": "pay_id"}])]})
        assert response.status_code == 400
        # 消息按画布节点中文名定位
        detail = response.json()["detail"]
        assert fragment in detail and "「n1」(n1)" in detail
        with app_client.factory() as db:
            assert db.query(models.TestCase).count() == 0

    def test_create_accepts_well_formed_extract_sql(self, app_client, world):
        sql = "SELECT user_group, bl_no FROM sys_order WHERE user_group = 1"
        body = world.seed.case(world.pa["id"], "好 SQL", dag=_chain("n1"),
                               node_configs=[_nc("n1", world.api_a["id"],
                                                 post_extract=[{"name": "pay_id", "source": "db", "sql": sql, "field": "pay_id"}])])
        assert _node_configs(app_client, body["id"])["n1"]["post_extract"][0]["sql"] == sql

    def test_create_rejects_unknown_case_environment(self, app_client, world):
        response = world.client.post("/api/testcases", json={"project_id": world.pa["id"], "name": "x",
                                                             "dag_config": _chain(), "env_id": 99999})
        assert response.status_code == 400
        assert response.json() == {"detail": "绑定的环境不存在: 99999"}
        with app_client.factory() as db:
            assert db.query(models.TestCase).count() == 0

    def test_create_without_environment_is_allowed(self, world):
        body = world.seed.case(world.pa["id"], "未绑环境")
        assert (body["env_id"], body["env_name"]) == (None, None)

    def test_create_rejects_unknown_node_environment(self, world):
        response = world.client.post("/api/testcases", json={
            "project_id": world.pa["id"], "name": "x", "dag_config": _chain("n1"),
            "node_configs": [_nc("n1", world.api_b["id"], env_id=99999)]})
        assert response.status_code == 400
        assert response.json() == {"detail": "节点 n1 绑定的环境不存在: 99999"}

    def test_create_rejects_node_environment_from_another_project(self, world):
        """亿海融的接口绑物流的环境：相对 path 会打偏域，保存期拦下"""
        response = world.client.post("/api/testcases", json={
            "project_id": world.pa["id"], "name": "x", "dag_config": _chain("n1"),
            "node_configs": [_nc("n1", world.api_b["id"], env_id=world.env_a["id"])]})
        assert response.status_code == 400
        detail = response.json()["detail"]
        assert "不一致" in detail and "物流-test" in detail and str(world.pa["id"]) in detail

    def test_create_accepts_node_environment_of_the_node_api_project(self, app_client, world):
        body = world.seed.case(
            world.pa["id"], "跨系统", dag=_chain("n1", "n2"), env_id=world.env_a["id"],
            node_configs=[_nc("n1", world.api_a["id"]), _nc("n2", world.api_b["id"], env_id=world.env_b["id"])])
        assert body["involved_project_ids"] == sorted([world.pa["id"], world.pb["id"]])
        assert _node_configs(app_client, body["id"])["n2"]["env_id"] == world.env_b["id"]

    @pytest.mark.parametrize("env, accepted", [("env_a", True), ("env_b", False)])
    def test_node_without_api_is_checked_against_the_case_project(self, world, env, accepted):
        """节点没绑接口时，它的环境须属于用例所在项目"""
        response = world.client.post("/api/testcases", json={
            "project_id": world.pa["id"], "name": "x", "dag_config": _chain("n1"),
            "node_configs": [_nc("n1", None, env_id=getattr(world, env)["id"])]})
        if accepted:
            assert response.status_code == 200, response.text
        else:
            assert response.status_code == 400
            detail = response.json()["detail"]
            assert "不一致" in detail and f"与接口所在项目 ({world.pa['id']})" in detail


# ============ 用例列表 ============

class TestListCases:
    def test_list_returns_every_case_newest_first(self, world):
        first = world.seed.case(world.pa["id"], "一")
        second = world.seed.case(world.pa["id"], "二")
        third = world.seed.case(world.pb["id"], "三")
        response = world.client.get("/api/testcases")
        assert response.status_code == 200
        assert [c["id"] for c in response.json()] == [third["id"], second["id"], first["id"]]

    def test_list_project_filter_includes_cross_system_cases(self, world):
        only_a = world.seed.case(world.pa["id"], "纯物流")
        cross = _cross_case(world)
        only_b = world.seed.case(world.pb["id"], "纯亿海融")
        ids = {c["id"] for c in world.client.get("/api/testcases", params={"project_id": world.pa["id"]}).json()}
        assert ids == {only_a["id"], cross["id"]}
        ids = {c["id"] for c in world.client.get("/api/testcases", params={"project_id": world.pb["id"]}).json()}
        assert ids == {only_b["id"], cross["id"]}
        assert world.client.get("/api/testcases", params={"project_id": 99999}).json() == []

    def test_list_filters_by_creator_and_updater(self, app_client, world, people):
        first = world.seed.case(world.pa["id"], "管理员建的")
        _act_as(app_client, people.member_id)
        second = world.seed.case(world.pa["id"], "成员建的")
        assert world.client.put(f"/api/testcases/{first['id']}", json={"name": "管理员建的-成员改"}).status_code == 200

        def listed_ids(**params):
            return sorted(c["id"] for c in world.client.get("/api/testcases", params=params).json())

        assert listed_ids(created_by=1) == [first["id"]]
        assert listed_ids(created_by=2) == [second["id"]]
        assert listed_ids(updated_by=2) == sorted([first["id"], second["id"]])
        assert listed_ids(created_by=1, updated_by=2) == [first["id"]]
        assert listed_ids(created_by=1, updated_by=1) == []
        by_id = {c["id"]: c for c in world.client.get("/api/testcases", params={"updated_by": 2}).json()}
        assert (by_id[first["id"]]["created_by_name"], by_id[first["id"]]["updated_by_name"]) == ("测试员", "成员")
        assert (by_id[second["id"]]["created_by_name"], by_id[second["id"]]["updated_by_name"]) == ("成员", "成员")

    def test_list_carries_names_bindings_and_involved_projects(self, app_client, world, people):
        group = world.seed.group(world.pa["id"], "冒烟")
        case = world.seed.case(world.pa["id"], "下单链路", dag=_chain("n1", "n2"), group_id=group["id"],
                              env_id=world.env_a["id"], node_configs=[_nc("n1", world.api_a["id"])])
        world.seed.dataset(world.pa["id"], case["id"], "场景二")
        [item] = world.client.get("/api/testcases", params={"project_id": world.pa["id"]}).json()
        assert (item["name"], item["group_id"], item["env_id"], item["env_name"]) == ("下单链路", group["id"], world.env_a["id"], "物流-test")
        assert (item["created_by_name"], item["env_source"], item["project_env_bindings"]) == ("测试员", None, [])
        assert item["bound_dataset_ids"] and all(isinstance(i, int) for i in item["bound_dataset_ids"])
        assert [nc["node_id"] for nc in item["node_configs"]] == ["n1"]
        assert item["involved_project_ids"] == [world.pa["id"]]


def _default_dataset_id(world, case_id):
    return world.client.get(f"/api/testcases/{case_id}").json()["bound_dataset_ids"][0]


def _set_node_params(world, dataset_id, node_id, body):
    """经数据集路由给某节点写入参数（走它的保存期校验）"""
    response = world.client.put(f"/api/datasets/{dataset_id}/node-config",
                                json={"node_id": node_id, "params": {"body": body}})
    assert response.status_code == 200, response.text


def _view(world, project_id):
    """项目视角的用例列表 {id: 条目}"""
    return {c["id"]: c for c in world.client.get("/api/testcases", params={"project_id": project_id}).json()}


# ============ 跨系统视角（派生归属 / 分组覆写 / 项目环境绑定） ============

class TestCrossProjectView:
    def test_foreign_project_view_shows_its_default_environment(self, world):
        cross = _cross_case(world)
        native_b = world.seed.case(world.pb["id"], "亿海融本地", env_id=world.env_b["id"])
        seen = _view(world, world.pb["id"])
        assert set(seen) == {cross["id"], native_b["id"]}
        assert (seen[cross["id"]]["env_id"], seen[cross["id"]]["env_name"], seen[cross["id"]]["env_source"]) == (
            world.env_b["id"], "亿海融-test", "default")
        assert seen[cross["id"]]["group_id"] is None  # 原生未分组
        # 原生成员不走视角改写
        assert (seen[native_b["id"]]["env_id"], seen[native_b["id"]]["env_source"]) == (world.env_b["id"], None)

    def test_native_view_is_not_rewritten(self, world):
        group_a = world.seed.group(world.pa["id"], "物流-组")
        cross = _cross_case(world, group_id=group_a["id"])
        item = _view(world, world.pa["id"])[cross["id"]]
        assert (item["env_id"], item["env_name"], item["env_source"], item["group_id"]) == (
            world.env_a["id"], "物流-test", None, group_a["id"])

    def test_foreign_project_view_prefers_an_explicit_binding(self, world):
        cross = _cross_case(world)
        pre = world.seed.environment(world.pb["id"], "亿海融-pre")
        response = world.client.put(f"/api/testcases/{cross['id']}/project-env",
                                    json={"project_id": world.pb["id"], "env_id": pre["id"]})
        assert response.status_code == 200, response.text
        item = _view(world, world.pb["id"])[cross["id"]]
        assert (item["env_id"], item["env_name"], item["env_source"]) == (pre["id"], "亿海融-pre", "binding")

    def test_group_override_resolves_per_project(self, app_client, world):
        group_a = world.seed.group(world.pa["id"], "物流-组")
        group_b = world.seed.group(world.pb["id"], "亿海融-组")
        cross = _cross_case(world, group_id=group_a["id"])
        response = world.client.post("/api/testcases/batch-move", json={
            "case_ids": [cross["id"]], "group_id": group_b["id"], "project_id": world.pb["id"]})
        assert response.status_code == 200, response.text
        assert _view(world, world.pb["id"])[cross["id"]]["group_id"] == group_b["id"]
        assert _view(world, world.pa["id"])[cross["id"]]["group_id"] == group_a["id"]  # 原生分组不被连坐
        assert _case_row(app_client, cross["id"]).group_id == group_a["id"]

    def test_group_referenced_by_a_cross_system_move_cannot_be_deleted(self, app_client, world):
        group_b = world.seed.group(world.pb["id"], "亿海融-组")
        cross = _cross_case(world)
        move = {"case_ids": [cross["id"]], "project_id": world.pb["id"]}
        assert world.client.post("/api/testcases/batch-move", json={**move, "group_id": group_b["id"]}).status_code == 200
        response = world.client.delete(f"/api/case-groups/{group_b['id']}")
        assert response.status_code == 400
        assert "跨系统用例" in response.json()["detail"]
        assert world.client.post("/api/testcases/batch-move", json={**move, "group_id": None}).status_code == 200
        assert world.client.delete(f"/api/case-groups/{group_b['id']}").status_code == 200

    def test_view_of_a_project_without_environments(self, world):
        """项目一个环境都没有：没有默认环境可回填——不标来源、不带环境名"""
        pc = world.seed.project("无环境系统")
        api_c = world.seed.api(pc["id"], "查询", "query_c", "/q")
        cross = world.seed.case(world.pa["id"], "跨到无环境", dag=_chain("n1", "n2"), env_id=world.env_a["id"],
                                node_configs=[_nc("n1", world.api_a["id"]), _nc("n2", api_c["id"])])
        item = _view(world, pc["id"])[cross["id"]]
        assert (item["env_name"], item["env_source"]) == (None, None)


# ============ 用例详情 ============

class TestGetCase:
    def test_get_one_fills_the_detail_fields(self, app_client, world, people):
        cross = _cross_case(world)
        pre = world.seed.environment(world.pb["id"], "亿海融-pre")
        world.client.put(f"/api/testcases/{cross['id']}/project-env",
                         json={"project_id": world.pb["id"], "env_id": pre["id"]})
        response = world.client.get(f"/api/testcases/{cross['id']}")
        assert response.status_code == 200
        body = response.json()
        assert (body["id"], body["name"], body["project_id"], body["env_id"], body["env_name"]) == (
            cross["id"], cross["name"], world.pa["id"], world.env_a["id"], "物流-test")
        assert [(nc["node_id"], nc["api_id"]) for nc in body["node_configs"]] == [("n1", world.api_a["id"]), ("n2", world.api_b["id"])]
        # 详情比列表多回填各项目的环境绑定（设计器提示生效环境用）
        assert body["project_env_bindings"] == [{"project_id": world.pb["id"], "env_id": pre["id"]}]
        assert body["created_by_name"] == "测试员"
        assert [name for name, (bound, _) in _datasets(app_client, cross["id"]).items() if bound] == ["默认数据集"]
        assert len(body["bound_dataset_ids"]) == 1

    def test_get_missing_case_is_404(self, world):
        response = world.client.get("/api/testcases/99999")
        assert response.status_code == 404
        assert response.json() == NOT_FOUND_CASE

    def test_case_id_must_be_an_integer(self, world):
        response = world.client.get("/api/testcases/not-an-id")
        assert response.status_code == 422
        assert "case_id" in response.json()["detail"]


# ============ 更新用例 ============

class TestUpdateCase:
    def test_update_rewrites_fields_and_replaces_node_configs(self, app_client, world, people):
        group, other = world.seed.group(world.pa["id"], "冒烟"), world.seed.group(world.pa["id"], "回归")
        case = world.seed.case(world.pa["id"], "下单链路", dag=_chain("n1", "n2"), group_id=group["id"],
                               env_id=world.env_a["id"], description="旧描述",
                               node_configs=[_nc("n1", world.api_a["id"], wait_after_ms=100), _nc("n2", world.api_b["id"])])
        _set_node_params(world, _default_dataset_id(world, case["id"]), "n1",
                         {"order_no": {"source": "constant", "value": "手改"}})
        before = _case_row(app_client, case["id"])
        _act_as(app_client, people.member_id)
        response = world.client.put(f"/api/testcases/{case['id']}", json={
            "name": "下单链路-改", "description": "新描述", "group_id": other["id"], "dag_config": _chain("n1", "n3"),
            "node_configs": [_nc("n1", world.api_a["id"], assertions=[{"type": "response_status_equals", "expected": 200}]),
                             _nc("n3", world.api_a["id"], env_id=world.env_a2["id"])]})
        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["name"], body["description"], body["group_id"]) == ("下单链路-改", "新描述", other["id"])
        assert (body["env_id"], body["env_name"]) == (world.env_a["id"], "物流-test")  # 没传 env_id：保持原绑定
        assert (body["created_by_name"], body["updated_by"], body["updated_by_name"]) == ("测试员", 2, "成员")
        configs = _node_configs(app_client, case["id"])
        assert sorted(configs) == ["n1", "n3"]  # 节点配置整体覆盖：n2 的配置行没了
        assert (configs["n1"]["wait_after_ms"], configs["n1"]["assertions"]) == (0, [{"type": "response_status_equals", "expected": 200}])
        assert (configs["n3"]["api_id"], configs["n3"]["env_id"]) == (world.api_a["id"], world.env_a2["id"])
        nodes = _datasets(app_client, case["id"])["默认数据集"][1][0]["nodes"]
        assert nodes["n1"]["params"]["body"]["order_no"]["value"] == "手改"  # 已有参数不动
        assert nodes["n3"]["params"]["body"]["order_no"] == {"source": "constant", "value": "A1"}  # 新增节点补初始参数
        after = _case_row(app_client, case["id"])
        assert (after.updated_by, after.created_by) == (2, 1)
        assert after.updated_at > before.updated_at
        assert _logs(app_client, "update", "testcase") == [(case["id"], "下单链路-改")]

    def test_fields_left_out_keep_their_values(self, app_client, world):
        case = world.seed.case(world.pa["id"], "下单链路", dag=_chain("n1", "n2"), env_id=world.env_a["id"],
                               node_configs=[_nc("n1", world.api_a["id"], wait_after_ms=100)])
        response = world.client.put(f"/api/testcases/{case['id']}", json={"name": "只改名"})
        assert response.status_code == 200, response.text
        row = _case_row(app_client, case["id"])
        assert (row.name, row.env_id) == ("只改名", world.env_a["id"])
        assert [n["id"] for n in row.dag_config["nodes"]] == ["n1", "n2"]
        assert _node_configs(app_client, case["id"])["n1"]["wait_after_ms"] == 100

    def test_update_missing_case_is_404(self, world):
        response = world.client.put("/api/testcases/99999", json={"name": "改"})
        assert response.status_code == 404
        assert response.json() == NOT_FOUND_CASE

    def test_running_case_cannot_be_saved(self, app_client, world):
        case = world.seed.case(world.pa["id"], "执行中")
        execution_id = _add_execution(app_client, case["id"])
        response = world.client.put(f"/api/testcases/{case['id']}", json={"name": "改不了"})
        assert response.status_code == 409
        detail = response.json()["detail"]
        assert "正在执行中" in detail and f"#{execution_id}" in detail and "保存用例" in detail
        assert _case_row(app_client, case["id"]).name == "执行中"

    def test_zombie_running_record_does_not_block_saving(self, app_client, world):
        """线程失联留下的 running（超过僵尸阈值）不能让用例永远改不了"""
        case = world.seed.case(world.pa["id"], "僵尸")
        _add_execution(app_client, case["id"], started_at=datetime.now() - timedelta(hours=7))
        assert world.client.put(f"/api/testcases/{case['id']}", json={"name": "僵尸-改"}).status_code == 200

    def test_update_rejects_suspicious_post_extract_sql(self, app_client, world):
        case = world.seed.case(world.pa["id"], "好 SQL", dag=_chain("n1"))
        response = world.client.put(f"/api/testcases/{case['id']}", json={
            "node_configs": [_nc("n1", world.api_a["id"],
                                 post_extract=[{"name": "pay_id", "source": "db", "sql": "SELECT aidfrom t"}])]})
        assert response.status_code == 400
        assert "粘连" in response.json()["detail"]
        assert _node_configs(app_client, case["id"]) == {}

    def test_explicit_null_env_unbinds_the_case(self, app_client, world):
        case = world.seed.case(world.pa["id"], "解绑", env_id=world.env_a["id"])
        response = world.client.put(f"/api/testcases/{case['id']}", json={"env_id": None})
        assert response.status_code == 200, response.text
        assert (response.json()["env_id"], response.json()["env_name"]) == (None, None)
        assert _case_row(app_client, case["id"]).env_id is None

    def test_unknown_env_is_rejected_only_when_env_is_sent(self, world):
        case = world.seed.case(world.pa["id"], "改绑", env_id=world.env_a["id"])
        response = world.client.put(f"/api/testcases/{case['id']}", json={"env_id": 99999})
        assert response.status_code == 400
        assert response.json() == {"detail": "绑定的环境不存在: 99999"}
        assert world.client.put(f"/api/testcases/{case['id']}", json={"env_id": world.env_a2["id"]}).status_code == 200
        assert world.client.get(f"/api/testcases/{case['id']}").json()["env_name"] == "物流-prod"

    def test_update_rejects_node_environment_from_another_project(self, world):
        case = world.seed.case(world.pa["id"], "x", dag=_chain("n1", "n2"))
        response = world.client.put(f"/api/testcases/{case['id']}", json={
            "node_configs": [_nc("n1", world.api_b["id"], env_id=world.env_a["id"])]})
        assert response.status_code == 400
        assert "不一致" in response.json()["detail"]

    def test_node_without_api_is_checked_against_the_case_project(self, world):
        case = world.seed.case(world.pb["id"], "亿海融本地", dag=_chain("n1"))
        response = world.client.put(f"/api/testcases/{case['id']}", json={
            "node_configs": [_nc("n1", None, env_id=world.env_a["id"])]})
        assert response.status_code == 400
        assert f"与接口所在项目 ({world.pb['id']})" in response.json()["detail"]
        assert world.client.put(f"/api/testcases/{case['id']}", json={
            "node_configs": [_nc("n1", None, env_id=world.env_b["id"])]}).status_code == 200

    def test_update_requires_well_formed_payload(self, world):
        case = world.seed.case(world.pa["id"], "x")
        response = world.client.put(f"/api/testcases/{case['id']}", json={"dag_config": "not-a-dict"})
        assert response.status_code == 422
        assert "dag_config" in response.json()["detail"]


# ============ 绑定数据集 ============

class TestDatasetBinding:
    def test_binding_replaces_the_whole_selection(self, app_client, world, people):
        case = world.seed.case(world.pa["id"], "下单链路", dag=_chain("n1"), env_id=world.env_a["id"],
                               node_configs=[_nc("n1", world.api_a["id"])])
        default_id = _default_dataset_id(world, case["id"])
        second = world.seed.dataset(world.pa["id"], case["id"], "场景二")
        response = world.client.put(f"/api/testcases/{case['id']}/dataset-binding", json={"dataset_ids": [second["id"]]})
        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["id"], body["bound_dataset_ids"], body["env_name"], body["created_by_name"]) == (
            case["id"], [second["id"]], "物流-test", "测试员")
        assert {name: bound for name, (bound, _) in _datasets(app_client, case["id"]).items()} == {"默认数据集": False, "场景二": True}
        response = world.client.put(f"/api/testcases/{case['id']}/dataset-binding",
                                    json={"dataset_ids": [second["id"], default_id]})
        assert sorted(response.json()["bound_dataset_ids"]) == sorted([default_id, second["id"]])
        assert _logs(app_client, "update", "testcase") == [(case["id"], "绑定数据集 ×1"), (case["id"], "绑定数据集 ×2")]

    def test_empty_list_unbinds_everything(self, app_client, world):
        case = world.seed.case(world.pa["id"], "下单链路", dag=_chain("n1"), node_configs=[_nc("n1", world.api_a["id"])])
        response = world.client.put(f"/api/testcases/{case['id']}/dataset-binding", json={"dataset_ids": []})
        assert response.status_code == 200, response.text
        assert response.json()["bound_dataset_ids"] == []
        assert [bound for bound, _ in _datasets(app_client, case["id"]).values()] == [False]
        assert _logs(app_client, "update", "testcase") == [(case["id"], "绑定数据集 ×0")]

    def test_dataset_of_another_case_is_rejected(self, app_client, world):
        mine = world.seed.case(world.pa["id"], "我的")
        theirs = world.seed.case(world.pa["id"], "别人的", dag=_chain("n1"), node_configs=[_nc("n1", world.api_a["id"])])
        mine_id, foreign_id = _default_dataset_id(world, mine["id"]), _default_dataset_id(world, theirs["id"])
        response = world.client.put(f"/api/testcases/{mine['id']}/dataset-binding", json={"dataset_ids": [foreign_id]})
        assert response.status_code == 400
        assert "数据集不属于该用例" in response.json()["detail"]
        # 原子：一个不合法，两边的绑定都原样保留
        assert world.client.get(f"/api/testcases/{mine['id']}").json()["bound_dataset_ids"] == [mine_id]
        assert world.client.get(f"/api/testcases/{theirs['id']}").json()["bound_dataset_ids"] == [foreign_id]

    def test_running_case_cannot_be_rebound(self, app_client, world):
        case = world.seed.case(world.pa["id"], "执行中")
        _add_execution(app_client, case["id"])
        response = world.client.put(f"/api/testcases/{case['id']}/dataset-binding", json={"dataset_ids": []})
        assert response.status_code == 409
        assert "绑定数据集" in response.json()["detail"]

    def test_missing_case_is_404(self, world):
        response = world.client.put("/api/testcases/99999/dataset-binding", json={"dataset_ids": []})
        assert response.status_code == 404
        assert response.json() == NOT_FOUND_CASE

    def test_dataset_ids_must_be_integers(self, world):
        response = world.client.put("/api/testcases/1/dataset-binding", json={"dataset_ids": ["two"]})
        assert response.status_code == 422
        assert "dataset_ids" in response.json()["detail"]


# ============ 跨系统用例的项目环境绑定 ============

class TestProjectEnvBinding:
    def test_binding_is_written_and_echoed_from_that_project_view(self, app_client, world):
        cross = _cross_case(world)
        pre = world.seed.environment(world.pb["id"], "亿海融-pre")
        response = world.client.put(f"/api/testcases/{cross['id']}/project-env",
                                    json={"project_id": world.pb["id"], "env_id": pre["id"]})
        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["id"], body["name"], body["env_id"], body["env_name"], body["env_source"]) == (
            cross["id"], cross["name"], pre["id"], "亿海融-pre", "binding")
        assert body["project_env_bindings"] == [{"project_id": world.pb["id"], "env_id": pre["id"]}]
        with app_client.factory() as db:
            row = db.query(models.CaseProjectEnv).one()
            assert (row.case_id, row.project_id, row.env_id) == (cross["id"], world.pb["id"], pre["id"])
        # 改绑到亿海融的默认环境
        body = world.client.put(f"/api/testcases/{cross['id']}/project-env",
                                json={"project_id": world.pb["id"], "env_id": world.env_b["id"]}).json()
        assert (body["env_id"], body["env_source"]) == (world.env_b["id"], "binding")
        # 清除绑定 → 回退该项目默认环境
        body = world.client.put(f"/api/testcases/{cross['id']}/project-env",
                                json={"project_id": world.pb["id"], "env_id": None}).json()
        assert (body["env_id"], body["env_name"], body["env_source"]) == (world.env_b["id"], "亿海融-test", "default")
        assert body["project_env_bindings"] == []
        with app_client.factory() as db:
            assert db.query(models.CaseProjectEnv).count() == 0
            assert db.get(models.TestCase, cross["id"]).updated_by == 1
        assert _logs(app_client, "update", "testcase") == [
            (cross["id"], f"项目#{world.pb['id']}视角环境绑定: {pre['id']}"),
            (cross["id"], f"项目#{world.pb['id']}视角环境绑定: {world.env_b['id']}"),
            (cross["id"], f"项目#{world.pb['id']}视角环境绑定: 默认"),
        ]

    def test_clearing_when_the_project_has_no_default_environment_echoes_nothing(self, world):
        """用例未绑环境、项目也没有环境：回填的生效环境为空（不能拿别的项目的环境充数）"""
        pc = world.seed.project("无环境系统")
        api_c = world.seed.api(pc["id"], "查询", "query_c", "/q")
        case = world.seed.case(world.pa["id"], "跨到无环境", dag=_chain("n1", "n2"),
                               node_configs=[_nc("n1", world.api_a["id"]), _nc("n2", api_c["id"])])
        response = world.client.put(f"/api/testcases/{case['id']}/project-env",
                                    json={"project_id": pc["id"], "env_id": None})
        assert response.status_code == 200, response.text
        assert (response.json()["env_id"], response.json()["env_name"], response.json()["env_source"]) == (None, None, None)

    def test_binding_for_the_native_project_is_rejected(self, world):
        case = world.seed.case(world.pa["id"], "本地用例", env_id=world.env_a["id"])
        response = world.client.put(f"/api/testcases/{case['id']}/project-env",
                                    json={"project_id": world.pa["id"], "env_id": world.env_a2["id"]})
        assert response.status_code == 400
        assert "原生项目" in response.json()["detail"]
        assert world.client.get(f"/api/testcases/{case['id']}").json()["env_id"] == world.env_a["id"]

    def test_binding_for_a_project_the_case_does_not_touch_is_rejected(self, app_client, world):
        cross = _cross_case(world)
        outsider = world.seed.project("局外人")
        response = world.client.put(f"/api/testcases/{cross['id']}/project-env",
                                    json={"project_id": outsider["id"], "env_id": None})
        assert response.status_code == 400
        assert "不可见" in response.json()["detail"]
        with app_client.factory() as db:
            assert db.query(models.CaseProjectEnv).count() == 0

    def test_environment_of_another_project_is_rejected(self, world):
        cross = _cross_case(world)
        for env_id in (world.env_a["id"], 99999):
            response = world.client.put(f"/api/testcases/{cross['id']}/project-env",
                                        json={"project_id": world.pb["id"], "env_id": env_id})
            assert response.status_code == 400, response.text
            assert "不属于当前项目" in response.json()["detail"]

    def test_missing_case_is_404(self, world):
        response = world.client.put("/api/testcases/99999/project-env", json={"project_id": 1, "env_id": None})
        assert response.status_code == 404
        assert response.json() == NOT_FOUND_CASE

    def test_project_id_is_required(self, world):
        response = world.client.put("/api/testcases/1/project-env", json={"env_id": None})
        assert response.status_code == 422
        assert "project_id" in response.json()["detail"]


# ============ 节点契约模板绑定 ============

def _template_case(world):
    """画布四个节点：n1 / n2 绑接口，n3 有配置行但没绑接口，n4 没有配置行"""
    return world.seed.case(world.pa["id"], "绑定模板", dag=_chain("n1", "n2", "n3", "n4"),
                           node_configs=[_nc("n1", world.api_a["id"]), _nc("n2", world.api_b["id"]), _nc("n3", None)])


def _bind_template(world, case_id, node_id, template_id):
    return world.client.put(f"/api/testcases/{case_id}/nodes/{node_id}/contract-template",
                            json={"template_id": template_id})


class TestNodeContractTemplate:
    def test_bind_then_unbind_a_template_of_the_node_api(self, app_client, world):
        case = _template_case(world)
        response = _bind_template(world, case["id"], "n1", world.tpl_a["id"])
        assert response.status_code == 200, response.text
        assert response.json() == {"message": "节点契约模板已更新为 「精简」"}
        configs = _node_configs(app_client, case["id"])
        assert (configs["n1"]["contract_template_id"], configs["n2"]["contract_template_id"]) == (world.tpl_a["id"], None)
        response = _bind_template(world, case["id"], "n1", None)
        assert response.status_code == 200, response.text
        assert response.json() == {"message": "节点契约模板已更新为 （解绑）"}
        assert _node_configs(app_client, case["id"])["n1"]["contract_template_id"] is None
        assert _logs(app_client, "update", "testcase") == [
            (case["id"], "节点 n1 契约模板绑定 → 「精简」"), (case["id"], "节点 n1 契约模板绑定 → （解绑）")]

    def test_binding_only_touches_the_structure_layer(self, app_client, world):
        case = _template_case(world)
        before_configs, before_datasets = _node_configs(app_client, case["id"]), _datasets(app_client, case["id"])
        assert _bind_template(world, case["id"], "n1", world.tpl_a["id"]).status_code == 200
        after = _node_configs(app_client, case["id"])

        def strip(config):
            return {k: v for k, v in config.items() if k != "contract_template_id"}

        assert after["n1"]["contract_template_id"] == world.tpl_a["id"]
        assert strip(after["n1"]) == strip(before_configs["n1"])
        assert {k: after[k] for k in ("n2", "n3")} == {k: before_configs[k] for k in ("n2", "n3")}
        assert _datasets(app_client, case["id"]) == before_datasets

    def test_template_of_another_api_is_rejected(self, app_client, world):
        case = _template_case(world)
        foreign = world.seed.template(world.api_b["id"], "资产精简", ["asset_no"])
        response = _bind_template(world, case["id"], "n1", foreign["id"])
        assert response.status_code == 400
        assert response.json() == {"detail": "模板「资产精简」不属于该节点绑定的接口"}
        assert _node_configs(app_client, case["id"])["n1"]["contract_template_id"] is None

    def test_node_without_an_api_cannot_take_a_template(self, world):
        case = _template_case(world)
        response = _bind_template(world, case["id"], "n3", world.tpl_a["id"])
        assert response.status_code == 400
        assert "不属于该节点绑定的接口" in response.json()["detail"]

    def test_unknown_template_is_404(self, world):
        case = _template_case(world)
        response = _bind_template(world, case["id"], "n1", 99999)
        assert response.status_code == 404
        assert response.json() == {"detail": "契约模板不存在"}

    def test_node_without_a_config_row_is_404(self, world):
        case = _template_case(world)
        response = _bind_template(world, case["id"], "n4", world.tpl_a["id"])
        assert response.status_code == 404
        assert response.json() == {"detail": "节点 n4 无配置行（先在编排中保存该节点）"}

    def test_missing_case_is_404(self, world):
        response = _bind_template(world, 99999, "n1", None)
        assert response.status_code == 404
        assert response.json() == NOT_FOUND_CASE

    def test_running_case_cannot_rebind(self, app_client, world):
        case = _template_case(world)
        _add_execution(app_client, case["id"])
        response = _bind_template(world, case["id"], "n1", world.tpl_a["id"])
        assert response.status_code == 409
        assert "绑定契约模板" in response.json()["detail"]
        assert _node_configs(app_client, case["id"])["n1"]["contract_template_id"] is None

    def test_template_id_must_be_an_integer(self, world):
        case = _template_case(world)
        response = _bind_template(world, case["id"], "n1", "one")
        assert response.status_code == 422
        assert "template_id" in response.json()["detail"]


# ============ 删除用例 ============

class TestDeleteCase:
    def test_delete_removes_the_case_with_all_assets_and_scheduler_jobs(self, app_client, world, monkeypatch):
        removed = []
        monkeypatch.setattr(scheduler_service, "remove", removed.append)  # 不碰真实调度器，只记录要移除的 job
        case = world.seed.case(world.pa["id"], "待删", dag=_chain("n1", "n2"), env_id=world.env_a["id"],
                               node_configs=[_nc("n1", world.api_a["id"])])
        world.seed.dataset(world.pa["id"], case["id"], "场景二")
        _add_execution(app_client, case["id"], status="failed")
        with app_client.factory() as db:
            schedules = [
                models.TestSchedule(case_id=case["id"], env_id=world.env_a["id"], schedule_type="interval", interval_minutes=5),
                models.TestSchedule(case_id=case["id"], env_id=world.env_a["id"], schedule_type="daily", daily_time="08:00", enabled=False),
            ]
            db.add_all(schedules)
            db.commit()
            schedule_ids = [s.id for s in schedules]
            dataset_ids = [d.id for d in db.query(models.DataSet).filter(models.DataSet.case_id == case["id"]).all()]
        response = world.client.delete(f"/api/testcases/{case['id']}")
        assert response.status_code == 200, response.text
        assert response.json() == {"message": "已删除"}
        with app_client.factory() as db:
            assert db.get(models.TestCase, case["id"]) is None
            assert db.query(models.CaseNodeConfig).filter(models.CaseNodeConfig.case_id == case["id"]).count() == 0
            assert db.query(models.DataSet).filter(models.DataSet.case_id == case["id"]).count() == 0
            assert db.query(models.DataSetRow).filter(models.DataSetRow.dataset_id.in_(dataset_ids)).count() == 0
            assert db.query(models.ExecutionRecord).filter(models.ExecutionRecord.case_id == case["id"]).count() == 0
            assert db.query(models.TestSchedule).count() == 0
        assert removed == schedule_ids
        assert _logs(app_client, "delete", "testcase") == [(case["id"], "待删")]

    @pytest.mark.parametrize("status, word", [("running", "执行中"), ("queued", "排队中")])
    def test_a_case_whose_execution_has_not_finished_cannot_be_deleted(self, app_client, world, monkeypatch,
                                                                       status, word):
        """用例还在执行（排队中或执行中）：删除被拒。此前直接删——执行线程照常往下跑、发请求，
        这一条执行的结果和步骤却没处记了。先等执行结束，或到执行记录里手动终止"""
        removed = []
        monkeypatch.setattr(scheduler_service, "remove", removed.append)
        case = world.seed.case(world.pa["id"], "执行中")
        execution_id = _add_execution(app_client, case["id"], status=status)

        response = world.client.delete(f"/api/testcases/{case['id']}")

        assert response.status_code == 409
        assert response.json() == {"detail": f"用例「执行中」正在{word}（记录 #{execution_id}）：删掉用例，"
                                             "这一条执行的结果和步骤就没处记了。请等执行结束，或到执行记录中手动终止后再删除"}
        assert _case_row(app_client, case["id"]).name == "执行中"       # 用例还在
        assert removed == []

    def test_a_zombie_record_does_not_block_deletion(self, app_client, world):
        """线程失联留下的 running（超过僵尸阈值）不能让用例永远删不掉"""
        case = world.seed.case(world.pa["id"], "僵尸")
        _add_execution(app_client, case["id"], started_at=datetime.now() - timedelta(hours=7))
        assert world.client.delete(f"/api/testcases/{case['id']}").status_code == 200

    def test_an_unfinished_record_without_a_start_time_also_blocks_deletion(self, app_client, world):
        """没有开始时间的未结束记录（脏数据）同样算没结束：不能因为比不出先后就放行"""
        case = world.seed.case(world.pa["id"], "没有开始时间")
        _add_execution(app_client, case["id"])
        with app_client.factory() as db:      # ORM 写入时总会给开始时间：直接把这一列改成空
            db.query(models.ExecutionRecord).filter(models.ExecutionRecord.case_id == case["id"]) \
                .update({models.ExecutionRecord.started_at: None}, synchronize_session=False)
            db.commit()

        assert world.client.delete(f"/api/testcases/{case['id']}").status_code == 409

    @pytest.mark.parametrize("status", ["success", "failed", "terminated", "interrupted"])
    def test_once_the_execution_has_ended_the_case_can_be_deleted(self, app_client, world, status):
        case = world.seed.case(world.pa["id"], f"跑完-{status}")
        _add_execution(app_client, case["id"], status=status)
        assert world.client.delete(f"/api/testcases/{case['id']}").status_code == 200

    def test_delete_without_schedules_leaves_the_scheduler_alone(self, app_client, world, monkeypatch):
        removed = []
        monkeypatch.setattr(scheduler_service, "remove", removed.append)
        case = world.seed.case(world.pa["id"], "无定时")
        assert world.client.delete(f"/api/testcases/{case['id']}").status_code == 200
        assert removed == []

    def test_delete_missing_case_is_404(self, world):
        response = world.client.delete("/api/testcases/99999")
        assert response.status_code == 404
        assert response.json() == NOT_FOUND_CASE


# ============ 复制用例 ============

class TestCopyCase:
    def test_copy_clones_nodes_bindings_and_datasets(self, app_client, world, people):
        group = world.seed.group(world.pa["id"], "冒烟")
        case = _cross_case(world, "跨系统-推送", node_env=True, group_id=group["id"], description="原件")
        assert _bind_template(world, case["id"], "n1", world.tpl_a["id"]).status_code == 200
        second = world.seed.dataset(world.pa["id"], case["id"], "场景二")
        with app_client.factory() as db:
            db.add(models.DataSetRow(dataset_id=second["id"], row_index=1,
                                     data={"nodes": {"n1": {"params": {"body": {"order_no": "手改"}}}}}))
            db.commit()
        original_configs, original_datasets = _node_configs(app_client, case["id"]), _datasets(app_client, case["id"])
        _act_as(app_client, people.member_id)
        response = world.client.post(f"/api/testcases/{case['id']}/copy")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["id"] != case["id"]
        assert (body["name"], body["project_id"], body["group_id"], body["description"]) == ("跨系统-推送_copy", world.pa["id"], group["id"], "原件")
        assert (body["env_id"], body["env_name"]) == (world.env_a["id"], "物流-test")
        assert (body["created_by"], body["created_by_name"], body["updated_by"]) == (2, "成员", 2)  # 复制人是创建人
        assert [(nc["node_id"], nc["env_id"]) for nc in body["node_configs"]] == [("n1", None), ("n2", world.env_b["id"])]
        # 节点级环境绑定、契约模板绑定、数据集（名字 / 行数据 / bound 标志）全部随迁；原用例不动
        assert _node_configs(app_client, body["id"]) == original_configs
        assert _datasets(app_client, body["id"]) == original_datasets
        assert _node_configs(app_client, case["id"]) == original_configs
        assert _datasets(app_client, case["id"]) == original_datasets
        assert _logs(app_client, "copy", "testcase") == [(body["id"], "跨系统-推送_copy")]

    def test_second_copy_gets_a_numbered_name(self, world):
        case = world.seed.case(world.pa["id"], "原件")
        first = world.client.post(f"/api/testcases/{case['id']}/copy").json()
        second = world.client.post(f"/api/testcases/{case['id']}/copy").json()
        assert (first["name"], second["name"]) == ("原件_copy", "原件_copy_2")

    def test_copy_missing_case_is_404(self, world):
        response = world.client.post("/api/testcases/99999/copy")
        assert response.status_code == 404
        assert response.json() == NOT_FOUND_CASE


# ============ 组合用例 ============

class TestCombineCases:
    def test_combine_splices_the_cases_in_the_given_order(self, app_client, world, people):
        group = world.seed.group(world.pa["id"], "组合")
        first = world.seed.case(world.pa["id"], "下单", dag=_chain("a", "b"), env_id=world.env_a["id"],
                                node_configs=[_nc("a", world.api_a["id"], wait_after_ms=50)])
        _set_node_params(world, _default_dataset_id(world, first["id"]), "b",
                         {"next": {"source": "ref", "node_id": "a", "var_path": "order_no"}})
        second = world.seed.case(world.pa["id"], "推送", dag=_chain("c"),
                                 node_configs=[_nc("c", world.api_b["id"], env_id=world.env_b["id"])])
        response = world.client.post("/api/testcases/combine", json={
            "case_ids": [first["id"], second["id"]], "name": "组合链路", "group_id": group["id"]})
        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["name"], body["project_id"], body["group_id"]) == ("组合链路", world.pa["id"], group["id"])
        assert body["description"] == f"组合自用例 {first['id']} + {second['id']}"
        assert (body["env_id"], body["created_by"], body["created_by_name"]) == (None, 1, "测试员")
        one, two = f"c{first['id']}_", f"c{second['id']}_"
        assert [n["id"] for n in body["dag_config"]["nodes"]] == [one + "a", one + "b", two + "c"]
        # 段内边重映射 + 段间出口 → 入口串接边
        assert body["dag_config"]["edges"] == [
            {"id": f"e_{one}a_{one}b", "source": one + "a", "target": one + "b"},
            {"id": f"e_join_{one}b_{two}c", "source": one + "b", "target": two + "c"}]
        assert [n["position"]["x"] for n in body["dag_config"]["nodes"]] == [0, 200, 420]  # 每段右移 420px
        configs = _node_configs(app_client, body["id"])
        assert (configs[one + "a"]["api_id"], configs[one + "a"]["wait_after_ms"]) == (world.api_a["id"], 50)
        assert (configs[two + "c"]["api_id"], configs[two + "c"]["env_id"]) == (world.api_b["id"], world.env_b["id"])
        # 数据集：各源默认数据集的节点参数合并成一个场景并置 bound，段内引用的节点 ID 跟着重映射
        datasets = _datasets(app_client, body["id"])
        assert list(datasets) == ["组合链路-数据"] and datasets["组合链路-数据"][0] is True
        nodes = datasets["组合链路-数据"][1][0]["nodes"]
        assert sorted(nodes) == sorted([one + "a", one + "b", two + "c"])
        assert nodes[one + "b"]["params"]["body"]["next"] == {"source": "ref", "node_id": one + "a", "var_path": "order_no"}
        assert nodes[two + "c"]["params"]["body"]["asset_no"] == {"source": "constant", "value": "B1"}
        assert _logs(app_client, "combine", "testcase") == [(body["id"], "组合链路")]

    def test_combine_of_cases_without_dataset_rows_creates_none(self, app_client, world):
        first = world.seed.case(world.pa["id"], "一", dag=_chain("a"))
        second = world.seed.case(world.pa["id"], "二", dag=_chain("b"))
        body = world.client.post("/api/testcases/combine", json={"case_ids": [first["id"], second["id"]], "name": "组合"}).json()
        assert body["bound_dataset_ids"] == [] and _datasets(app_client, body["id"]) == {}

    def test_combine_needs_two_distinct_existing_cases(self, world):
        case = world.seed.case(world.pa["id"], "x")
        for ids, fragment in ([(case["id"])], "至少需要 2 个"), ([case["id"], case["id"]], "重复"), ([case["id"], 99999], "用例不存在"):
            response = world.client.post("/api/testcases/combine", json={"case_ids": ids, "name": "组合"})
            assert response.status_code == 400, ids
            assert fragment in response.json()["detail"], ids
        assert len(world.client.get("/api/testcases").json()) == 1

    def test_combine_rejects_cases_from_different_projects(self, world):
        first = world.seed.case(world.pa["id"], "物流")
        second = world.seed.case(world.pb["id"], "亿海融")
        response = world.client.post("/api/testcases/combine", json={"case_ids": [first["id"], second["id"]], "name": "组合"})
        assert response.status_code == 400
        assert "不属于同一项目" in response.json()["detail"]

    def test_combine_requires_case_ids_and_name(self, world):
        response = world.client.post("/api/testcases/combine", json={"case_ids": [1]})
        assert response.status_code == 422
        assert "name: Field required" in response.json()["detail"]


# ============ 拆分用例 ============

def _slanted(*node_ids):
    """节点带非零坐标的直线链（拆出的新用例要把画布平移回原点）"""
    nodes = [_node(n, x=100 * (i + 1), y=50 * i) for i, n in enumerate(node_ids)]
    edges = [{"id": f"e_{a}_{b}", "source": a, "target": b} for a, b in zip(node_ids, node_ids[1:])]
    return {"nodes": nodes, "edges": edges}


class TestSplitCase:
    def test_scan_reports_references_crossing_the_boundary(self, app_client, world):
        case = world.seed.case(world.pa["id"], "链路", dag=_chain("a", "m", "b"), node_configs=[
            _nc("a", world.api_a["id"]),
            _nc("m", world.api_a["id"], post_extract=[{"name": "order_id", "source": "json", "jsonpath": "$.data.id"}]),
            _nc("b", world.api_a["id"])])
        dataset_id = _default_dataset_id(world, case["id"])
        # 被抽离的 m 引用留驻节点 a 的产出；留驻节点 b 引用被抽离节点 m 的产出
        _set_node_params(world, dataset_id, "m", {"src": {"source": "ref", "node_id": "a", "var_path": "order_no"}})
        _set_node_params(world, dataset_id, "b", {"oid": {"source": "ref", "node_id": "m", "var_path": "order_id"}})
        response = world.client.post(f"/api/testcases/{case['id']}/scan-split", json={"node_ids": ["m"]})
        assert response.status_code == 200, response.text
        assert response.json() == {
            "node_ids": ["m"], "outgoing_count": 1, "incoming_count": 1,
            "outgoing": [{"var": "m", "providers": ["m"], "consumer": "b"}],
            "incoming": [{"var": "a", "providers": ["a"], "consumer": "m"}]}

    def test_scan_with_nothing_crossing_the_boundary(self, world):
        case = world.seed.case(world.pa["id"], "干净", dag=_chain("a", "b"), node_configs=[_nc("a", world.api_a["id"]), _nc("b", world.api_a["id"])])
        body = world.client.post(f"/api/testcases/{case['id']}/scan-split", json={"node_ids": ["b"]}).json()
        assert (body["outgoing_count"], body["incoming_count"], body["outgoing"], body["incoming"]) == (0, 0, [], [])

    def test_scan_of_a_missing_case_is_400(self, world):
        response = world.client.post("/api/testcases/99999/scan-split", json={"node_ids": ["a"]})
        assert response.status_code == 400
        assert response.json() == {"detail": "用例不存在: 99999"}

    def test_split_moves_nodes_edges_and_configs_to_a_new_case(self, app_client, world, people):
        group = world.seed.group(world.pa["id"], "拆出")
        case = world.seed.case(world.pa["id"], "原链路", dag=_slanted("a", "b", "c"), env_id=world.env_a["id"], node_configs=[
            _nc("a", world.api_a["id"], wait_after_ms=10), _nc("b", world.api_b["id"], env_id=world.env_b["id"]), _nc("c", world.api_a["id"])])
        response = world.client.post(f"/api/testcases/{case['id']}/split",
                                     json={"node_ids": ["a", "b"], "new_name": "拆出链路", "new_group_id": group["id"]})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["message"] == "拆分完成"
        new_case, origin = body["new_case"], body["origin_case"]
        assert (new_case["name"], new_case["project_id"], new_case["group_id"], new_case["description"]) == (
            "拆出链路", world.pa["id"], group["id"], f"拆分自用例 #{case['id']}")
        assert (new_case["id"] != case["id"], new_case["env_id"], new_case["created_by_name"]) == (True, None, "测试员")
        assert [(n["id"], n["position"]) for n in new_case["dag_config"]["nodes"]] == [("a", {"x": 0, "y": 0}), ("b", {"x": 100, "y": 50})]
        assert new_case["dag_config"]["edges"] == [{"id": "e_a_b", "source": "a", "target": "b"}]
        assert [(nc["node_id"], nc["api_id"], nc["env_id"], nc["wait_after_ms"]) for nc in new_case["node_configs"]] == [
            ("a", world.api_a["id"], None, 10), ("b", world.api_b["id"], world.env_b["id"], 0)]
        assert (origin["id"], origin["name"], origin["env_id"], origin["group_id"]) == (case["id"], "原链路", world.env_a["id"], None)
        assert [n["id"] for n in origin["dag_config"]["nodes"]] == ["c"]
        assert origin["dag_config"]["edges"] == []  # 跨界边 a→b→c 丢弃
        assert [nc["node_id"] for nc in origin["node_configs"]] == ["c"]
        # 数据集按节点归属分流：各留各的节点参数，两边都保持 bound
        origin_nodes = _datasets(app_client, case["id"])
        new_nodes = _datasets(app_client, new_case["id"])
        assert (origin_nodes["默认数据集"][0], list(origin_nodes["默认数据集"][1][0]["nodes"])) == (True, ["c"])
        assert (new_nodes["默认数据集"][0], sorted(new_nodes["默认数据集"][1][0]["nodes"])) == (True, ["a", "b"])
        assert new_nodes["默认数据集"][1][0]["nodes"]["b"]["params"]["body"]["asset_no"] == {"source": "constant", "value": "B1"}
        assert sorted(c["id"] for c in world.client.get("/api/testcases").json()) == sorted([case["id"], new_case["id"]])
        assert _logs(app_client, "split", "testcase") == [(new_case["id"], f"从 #{case['id']} 拆分")]

    @pytest.mark.parametrize("payload, fragment", [
        ({"node_ids": ["a"]}, "新用例名不能为空"),
        ({"node_ids": ["ghost"], "new_name": "x"}, "均不存在"),
        ({"node_ids": ["a", "b"], "new_name": "x"}, "至少要保留一个节点"),
    ])
    def test_split_refuses_invalid_requests(self, app_client, world, payload, fragment):
        case = world.seed.case(world.pa["id"], "原链路", dag=_chain("a", "b"))
        response = world.client.post(f"/api/testcases/{case['id']}/split", json=payload)
        assert response.status_code == 400
        assert fragment in response.json()["detail"]
        with app_client.factory() as db:
            assert db.query(models.TestCase).count() == 1

    def test_split_of_a_missing_case_is_400(self, world):
        response = world.client.post("/api/testcases/99999/split", json={"node_ids": ["a"], "new_name": "x"})
        assert response.status_code == 400
        assert response.json() == {"detail": "用例不存在: 99999"}


# ============ 批量移动 / 重排序 ============

def _move(world, payload):
    return world.client.post("/api/testcases/batch-move", json=payload)


class TestBatchMoveAndReorder:
    def test_move_without_a_project_view_sets_the_group_column(self, app_client, world):
        first, second = world.seed.group(world.pa["id"], "一组"), world.seed.group(world.pa["id"], "二组")
        c1 = world.seed.case(world.pa["id"], "c1", group_id=first["id"])
        c2, c3 = world.seed.case(world.pa["id"], "c2"), world.seed.case(world.pa["id"], "c3")
        response = _move(world, {"case_ids": [c1["id"], c2["id"]], "group_id": second["id"]})
        assert response.status_code == 200, response.text
        assert response.json() == {"message": "已移动 2 个用例", "updated": 2}
        assert [_case_row(app_client, c["id"]).group_id for c in (c1, c2, c3)] == [second["id"], second["id"], None]
        assert (_case_row(app_client, c1["id"]).updated_by, _case_row(app_client, c3["id"]).updated_by) == (1, 1)
        assert _logs(app_client, "update", "testcase") == [(None, "批量移动2个用例")]
        assert _move(world, {"case_ids": [c1["id"]], "group_id": None}).json()["updated"] == 1  # 移回未分组
        assert _case_row(app_client, c1["id"]).group_id is None

    def test_move_without_a_project_view_rejects_a_group_of_another_project(self, app_client, world):
        """不带项目视角时也要校验。此前项目 B 的分组能写到项目 A 的用例上——这个用例在两个项目的
        分组树里都看不到（DATA-18）"""
        own, foreign = world.seed.group(world.pa["id"], "一组"), world.seed.group(world.pb["id"], "二组")
        c1 = world.seed.case(world.pa["id"], "c1", group_id=own["id"])
        c2 = world.seed.case(world.pa["id"], "c2")

        response = _move(world, {"case_ids": [c1["id"], c2["id"]], "group_id": foreign["id"]})

        assert response.status_code == 400
        assert response.json() == {"detail": "目标分组不属于用例「c1」所在的项目（分组按项目隔离）"}
        assert [_case_row(app_client, c["id"]).group_id for c in (c1, c2)] == [own["id"], None]
        assert _logs(app_client, "update", "testcase") == []

    def test_move_without_a_project_view_into_a_group_that_does_not_exist_is_a_data_conflict(self, app_client, world):
        """分组不存在：落库时外键拦（409），用例的分组不变"""
        case = world.seed.case(world.pa["id"], "c1")

        response = _move(world, {"case_ids": [case["id"]], "group_id": 999999})

        assert response.status_code == 409
        assert response.json()["code"] == "data_conflict"
        assert _case_row(app_client, case["id"]).group_id is None

    def test_move_counts_only_cases_that_exist(self, world):
        group = world.seed.group(world.pa["id"], "一组")
        case = world.seed.case(world.pa["id"], "c1")
        assert _move(world, {"case_ids": [case["id"], 99999], "group_id": group["id"]}).json()["updated"] == 1
        assert _move(world, {"case_ids": []}).json() == {"message": "已移动 0 个用例", "updated": 0}

    def test_move_with_project_view_writes_an_override_for_cross_system_cases(self, app_client, world):
        group_a = world.seed.group(world.pa["id"], "物流-组")
        group_b = world.seed.group(world.pb["id"], "亿海融-组")
        cross = _cross_case(world, group_id=group_a["id"])
        native_b = world.seed.case(world.pb["id"], "亿海融本地")
        response = _move(world, {"case_ids": [cross["id"], native_b["id"]], "group_id": group_b["id"], "project_id": world.pb["id"]})
        assert response.json()["updated"] == 2
        assert _case_row(app_client, cross["id"]).group_id == group_a["id"]  # 跨系统用例：原生列不动，写覆写行
        assert _case_row(app_client, native_b["id"]).group_id == group_b["id"]  # 原生成员：改列
        with app_client.factory() as db:
            override = db.query(models.CaseGroupOverride).one()
            assert (override.case_id, override.project_id, override.group_id) == (cross["id"], world.pb["id"], group_b["id"])
        # 移回未分组 = 删覆写行
        assert _move(world, {"case_ids": [cross["id"]], "group_id": None, "project_id": world.pb["id"]}).json()["updated"] == 1
        with app_client.factory() as db:
            assert db.query(models.CaseGroupOverride).count() == 0

    def test_move_rejects_a_group_of_another_project(self, app_client, world):
        group_a = world.seed.group(world.pa["id"], "物流-组")
        case = world.seed.case(world.pb["id"], "亿海融本地")
        response = _move(world, {"case_ids": [case["id"]], "group_id": group_a["id"], "project_id": world.pb["id"]})
        assert response.status_code == 400
        assert "不属于当前项目" in response.json()["detail"]
        assert _case_row(app_client, case["id"]).group_id is None

    def test_move_rejects_a_case_invisible_in_the_project(self, app_client, world):
        group_a = world.seed.group(world.pa["id"], "物流-组")
        case = world.seed.case(world.pb["id"], "亿海融本地")
        response = _move(world, {"case_ids": [case["id"]], "group_id": group_a["id"], "project_id": world.pa["id"]})
        assert response.status_code == 400
        assert "不可见" in response.json()["detail"]
        assert _case_row(app_client, case["id"]).group_id is None

    def test_batch_move_requires_case_ids(self, world):
        response = world.client.post("/api/testcases/batch-move", json={"group_id": 1})
        assert response.status_code == 422
        assert "case_ids: Field required" in response.json()["detail"]

    def test_reorder_changes_the_list_order(self, app_client, world):
        c1, c2, c3 = (world.seed.case(world.pa["id"], n) for n in ("一", "二", "三"))
        response = world.client.post("/api/testcases/reorder", json={"items": [
            {"id": c1["id"], "sort_order": 2}, {"id": c2["id"], "sort_order": 1}, {"id": 99999, "sort_order": 9}]})
        assert response.status_code == 200, response.text
        assert response.json() == {"message": "已更新 2 个用例排序", "updated": 2}
        assert [c["id"] for c in world.client.get("/api/testcases").json()] == [c3["id"], c2["id"], c1["id"]]
        assert (_case_row(app_client, c1["id"]).sort_order, _case_row(app_client, c1["id"]).updated_by) == (2, 1)

    def test_reorder_with_no_items_changes_nothing(self, world):
        response = world.client.post("/api/testcases/reorder", json={"items": []})
        assert response.json() == {"message": "已更新 0 个用例排序", "updated": 0}

    def test_reorder_item_needs_a_sort_order(self, world):
        response = world.client.post("/api/testcases/reorder", json={"items": [{"id": 1}]})
        assert response.status_code == 422
        assert "sort_order: Field required" in response.json()["detail"]


# ============ 导出 / 导入 ============

def _export(world, **params):
    return world.client.get("/api/testcases/export", params=params)


def _attachment_name(response) -> str:
    assert response.headers["content-disposition"].startswith("attachment; filename=")
    return response.headers["content-disposition"].split("filename=", 1)[1].strip('"')


class TestExport:
    def test_unknown_format_is_rejected(self, world):
        response = _export(world, project_id=world.pa["id"], format="csv")
        assert response.status_code == 400
        assert response.json() == {"detail": "format 仅支持 excel / json"}

    def test_project_id_is_required(self, world):
        response = world.client.get("/api/testcases/export")
        assert response.status_code == 422
        assert "query.project_id: Field required" in response.json()["detail"]

    @pytest.mark.parametrize("params, detail", [
        ({}, "当前筛选条件下没有可导出的用例"),
        ({"case_ids": "99999"}, "勾选的用例中没有可导出的用例"),
    ])
    def test_export_with_no_matching_cases_is_400(self, world, params, detail):
        world.seed.case(world.pb["id"], "别的项目的用例")
        response = _export(world, project_id=world.pa["id"], **params)
        assert response.status_code == 400
        assert response.json() == {"detail": detail}

    def test_malformed_case_ids_are_rejected(self, world):
        world.seed.case(world.pa["id"], "x")
        response = _export(world, project_id=world.pa["id"], case_ids="1,a,3")
        assert response.status_code == 400
        assert "case_ids 格式非法" in response.json()["detail"]

    def test_export_json_of_the_selected_cases_only(self, app_client, world, people):
        group = world.seed.group(world.pa["id"], "冒烟")
        chosen = world.seed.case(world.pa["id"], "选中", dag=_chain("n1", "n2"), group_id=group["id"],
                                 env_id=world.env_a["id"], description="d",
                                 node_configs=[_nc("n1", world.api_a["id"], wait_after_ms=100)])
        world.seed.case(world.pa["id"], "没选中")
        response = _export(world, project_id=world.pa["id"], format="json",
                           case_ids=f"{chosen['id']}, ,{chosen['id']}")
        assert response.status_code == 200, response.text
        assert response.headers["content-type"] == "application/json; charset=utf-8"
        assert re.fullmatch(r"cases_\d{8}_\d{6}\.json", _attachment_name(response))
        data = response.json()
        assert (data["type"], data["version"], data["project"], data["count"]) == ("cases", 2, "物流系统", 1)
        [item] = data["items"]
        assert (item["id"], item["name"], item["group"], item["description"], item["env"]) == (
            chosen["id"], "选中", "冒烟", "d", "物流-test")
        assert (item["bound_dataset_names"], [d["name"] for d in item["datasets"]]) == (["默认数据集"], ["默认数据集"])
        assert [(n["id"], n["api_id"], n["api_snapshot"]["path"] if n["api_snapshot"] else None) for n in item["nodes"]] == [
            ("n1", world.api_a["id"], "/order"), ("n2", None, None)]
        assert [n["config"] for n in item["nodes"]] == [
            {"post_extract": [], "assertions": [], "wait_after_ms": 100, "contract_template_id": None}, None]
        assert _logs(app_client, "export", "testcase") == [(None, "导出1个用例（json，选中）")]

    def test_export_json_only_carries_datasets_that_have_rows(self, world):
        case = world.seed.case(world.pa["id"], "有行", dag=_chain("n1"), node_configs=[_nc("n1", world.api_a["id"])])
        world.seed.dataset(world.pa["id"], case["id"], "空壳")  # 建了没录参数：没有行
        world.seed.case(world.pa["id"], "裸节点", dag=_chain("n1"))
        items = {item["name"]: item for item in _export(world, project_id=world.pa["id"], format="json").json()["items"]}
        assert [d["name"] for d in items["有行"]["datasets"]] == ["默认数据集"]
        assert items["有行"]["datasets"][0]["rows"] == [{
            "row_index": 1, "data": {"nodes": {"n1": {"params": {"body": {
                "order_no": {"source": "constant", "value": "A1"}, "remark": {"source": "constant", "value": "尽快"}}}}}}}]
        assert items["裸节点"]["datasets"] == []

    def test_export_json_follows_creator_filters(self, app_client, world, people):
        world.seed.case(world.pa["id"], "管理员的")
        _act_as(app_client, people.member_id)
        world.seed.case(world.pa["id"], "成员的")
        for params in ({"created_by": 2}, {"updated_by": 2}):
            data = _export(world, project_id=world.pa["id"], format="json", **params).json()
            assert [item["name"] for item in data["items"]] == ["成员的"]
        assert _export(world, project_id=world.pa["id"], format="json", created_by=1, updated_by=2).status_code == 400

    def test_export_excel_summary(self, app_client, world, people):
        group = world.seed.group(world.pa["id"], "冒烟")
        world.seed.case(world.pa["id"], "分组用例", dag=_chain("n1", "n2"), group_id=group["id"], description="带分组")
        world.seed.case(world.pa["id"], "未分组用例", description="没分组")
        response = _export(world, project_id=world.pa["id"])  # 默认 excel
        assert response.status_code == 200, response.text
        assert response.headers["content-type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        assert re.fullmatch(r"cases_\d{8}_\d{6}\.xlsx", _attachment_name(response))
        sheet = load_workbook(io.BytesIO(response.content)).active
        assert sheet.title == "用例列表"
        rows = list(sheet.iter_rows(values_only=True))
        assert rows[0] == ("ID", "名称", "分组", "节点数", "创建人", "更新人", "更新时间", "描述")
        assert [(r[1], r[2], r[3], r[4], r[5], r[7]) for r in rows[1:]] == [
            ("未分组用例", "未分组", 0, "测试员", "测试员", "没分组"),
            ("分组用例", "冒烟", 2, "测试员", "测试员", "带分组")]
        assert _logs(app_client, "export", "testcase") == [(None, "导出2个用例（excel）")]


def _v2_payload(name="迁移用例"):
    """导出 v2 迁移包的最小样本：两个节点（其一带接口快照与配置）+ 一个数据集一行"""
    return {"type": "cases", "version": 2, "project": "源平台", "count": 1, "items": [{
        "id": 1, "name": name, "group": None, "description": "迁移来的", "env": "源环境",
        "bound_dataset_names": ["默认数据集"],
        "edges": [{"id": "e1", "source": "n1", "target": "n2"}],
        "nodes": [
            {"id": "n1", "label": "创建", "api_id": 99, "position": {"x": 1, "y": 2},
             "api_snapshot": {"name": "创建订单", "method": "post", "path": "/imported/order", "description": "快照",
                              "fields": [{"key": "order_no", "label": "订单号", "field_type": "string", "required": True,
                                          "default_value": "A1", "remark": None, "sort_order": 0}]},
             "config": {"post_extract": [{"name": "order_id", "source": "json", "jsonpath": "$.data.id"}],
                        "assertions": [], "wait_after_ms": 0, "contract_template_id": 7}},
            {"id": "n2", "label": "查询", "api_id": None, "position": None, "api_snapshot": None, "config": None},
        ],
        "datasets": [{"name": "默认数据集", "description": None,
                      "rows": [{"row_index": 1, "data": {"nodes": {"n1": {"params": {"body": {"order_no": "A1"}}}}}}]}],
        "updated_at": None,
    }]}


def _import(world, payload, **extra):
    body = {"payload": payload, "project_id": world.pb["id"], **extra}
    return world.client.post("/api/testcases/import", json=body)


class TestImport:
    def test_dry_run_previews_without_writing(self, app_client, world):
        response = _import(world, _v2_payload(), dry_run=True)
        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["dry_run"], body["case_count"]) == (True, 1)
        assert body["cases"] == [{"name": "迁移用例", "nodes": 2, "ui_nodes": 0, "datasets": 1, "rows": 1}]
        assert (body["create_apis"], body["reuse_apis"]) == (["POST /imported/order"], [])
        with app_client.factory() as db:
            assert db.query(models.TestCase).count() == 0
            assert db.query(models.ApiDefinition).filter(models.ApiDefinition.path == "/imported/order").count() == 0
        assert _logs(app_client, "import", "testcase") == [(None, "导入预演 1 个用例")]

    def test_import_rebuilds_the_case_its_api_and_its_datasets(self, app_client, world):
        group = world.seed.group(world.pb["id"], "导入")
        response = _import(world, _v2_payload(), group_id=group["id"], env_id=world.env_b["id"])
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["dry_run"] is False and body["case_count"] == 1
        assert body["created"] == {"cases": 1, "apis": 1, "elements": 0, "custom_actions": 0,
                                   "page_scope_labels": 0, "datasets": 1, "rows": 1}
        assert body["reused"]["apis"] == 0
        assert any("契约模板" in warning for warning in body["warnings"])  # 模板属项目级资产，不随迁移
        case_id = body["case_ids"][0]
        row = _case_row(app_client, case_id)
        assert (row.name, row.project_id, row.group_id, row.env_id, row.description) == (
            "迁移用例", world.pb["id"], group["id"], world.env_b["id"], "迁移来的")
        with app_client.factory() as db:
            api = db.query(models.ApiDefinition).filter(models.ApiDefinition.path == "/imported/order").one()
            assert (api.project_id, api.method, api.name) == (world.pb["id"], "POST", "创建订单")
            assert api.code.startswith("imported_post_imported_order")  # 自动生成，避撞
            assert [(f.key, f.required, f.default_value) for f in api.fields] == [("order_no", True, "A1")]
            api_id = api.id
        configs = _node_configs(app_client, case_id)
        assert (configs["n1"]["api_id"], configs["n1"]["contract_template_id"]) == (api_id, None)
        assert configs["n1"]["post_extract"] == [{"name": "order_id", "source": "json", "jsonpath": "$.data.id"}]
        assert "n2" not in configs  # 源库该节点没有配置行：保持没有
        datasets = _datasets(app_client, case_id)
        assert list(datasets) == ["默认数据集"] and datasets["默认数据集"][0] is True
        assert datasets["默认数据集"][1] == [{"nodes": {"n1": {"params": {"body": {"order_no": "A1"}}}}}]
        assert _logs(app_client, "import", "testcase") == [(None, "导入1 个用例")]

    def test_import_reuses_an_api_with_the_same_method_and_path(self, app_client, world):
        existing = world.seed.api(world.pb["id"], "已有下单", "existing_order", "/imported/order")
        body = _import(world, _v2_payload()).json()
        assert (body["created"]["apis"], body["reused"]["apis"]) == (0, 1)
        assert _node_configs(app_client, body["case_ids"][0])["n1"]["api_id"] == existing["id"]

    def test_same_name_case_is_flagged_on_dry_run(self, world):
        world.seed.case(world.pb["id"], "迁移用例")
        body = _import(world, _v2_payload(), dry_run=True).json()
        assert any("同名" in warning for warning in body["warnings"])

    def test_round_trip_from_export_to_import(self, app_client, world):
        group = world.seed.group(world.pa["id"], "冒烟")
        world.seed.case(world.pa["id"], "往返用例", dag=_chain("n1", "n2"), group_id=group["id"],
                        env_id=world.env_a["id"], description="d",
                        node_configs=[_nc("n1", world.api_a["id"], wait_after_ms=100)])
        exported = _export(world, project_id=world.pa["id"], format="json").json()
        response = _import(world, exported)
        assert response.status_code == 200, response.text
        case_id = response.json()["case_ids"][0]
        detail = world.client.get(f"/api/testcases/{case_id}").json()
        assert (detail["name"], detail["project_id"], detail["description"], detail["group_id"], detail["env_id"]) == (
            "往返用例", world.pb["id"], "d", None, None)  # 分组、环境都不随迁移
        # 源库没有配置行的节点保持没有：只有 n1 带配置回来
        assert [(nc["node_id"], nc["wait_after_ms"]) for nc in detail["node_configs"]] == [("n1", 100)]
        assert [n["id"] for n in detail["dag_config"]["nodes"]] == ["n1", "n2"]
        assert _datasets(app_client, case_id)["默认数据集"][0] is True

    @pytest.mark.parametrize("change, fragment", [
        ({"payload": {"type": "cases", "items": [{"name": "x"}]}}, "旧版（v1）"),
        ({"payload": {"type": "apis", "version": 2}}, "type=cases"),
        ({"payload": {"type": "cases", "version": 3, "items": []}}, "v3"),
        ({"payload": {"type": "cases", "version": 2, "items": []}}, "items 为空"),
        ({"project_id": 99999}, "目标项目不存在"),
        ({"group_id": 99999}, "目标分组不存在"),
        ({"env_id": 99999}, "指定环境不存在"),
    ])
    def test_bad_targets_and_payloads_are_rejected(self, app_client, world, change, fragment):
        request = {"payload": _v2_payload(), "project_id": world.pb["id"], **change}
        response = world.client.post("/api/testcases/import", json=request)
        assert response.status_code == 400, change
        assert fragment in response.json()["detail"], change
        with app_client.factory() as db:
            assert db.query(models.TestCase).count() == 0

    def test_payload_must_be_an_object(self, world):
        response = world.client.post("/api/testcases/import", json={"payload": "not-an-object", "project_id": world.pb["id"]})
        assert response.status_code == 422
        assert "payload" in response.json()["detail"]


# ============ 访问控制 ============

class TestAccess:
    def test_without_login_case_routes_are_rejected(self, app_client, world):
        case = world.seed.case(world.pa["id"], "受保护")
        app_client.app.dependency_overrides.pop(app_client.get_current_user)
        client = app_client.client
        probes = [
            ("GET", "/api/case-groups?project_id=1"), ("POST", "/api/case-groups", {"project_id": 1, "name": "g"}),
            ("GET", "/api/testcases"), ("POST", "/api/testcases", {"project_id": 1, "name": "c", "dag_config": {}}),
            ("GET", f"/api/testcases/{case['id']}"), ("PUT", f"/api/testcases/{case['id']}", {"name": "改"}),
            ("DELETE", f"/api/testcases/{case['id']}"), ("POST", f"/api/testcases/{case['id']}/copy"),
            ("POST", "/api/testcases/batch-move", {"case_ids": [case["id"]]}),
            ("GET", "/api/testcases/export?project_id=1"),
        ]
        for method, path, *payload in probes:
            response = client.request(method, path, json=payload[0] if payload else None)
            assert response.status_code == 401, (method, path)
            assert response.json() == {"detail": "未登录或登录已过期"}
        assert _case_row(app_client, case["id"]).name == "受保护"

    def test_member_manages_cases_like_an_admin(self, app_client, world, people):
        """用例路由不分角色：登录即可管理（权限与项目内其它资源一致）"""
        group = world.seed.group(world.pa["id"], "冒烟")
        _act_as(app_client, people.member_id)
        client = world.client
        created = client.post("/api/testcases", json={"project_id": world.pa["id"], "name": "成员建的", "dag_config": _chain()}).json()
        assert (created["created_by"], created["created_by_name"]) == (2, "成员")
        assert client.put(f"/api/testcases/{created['id']}", json={"name": "成员改"}).status_code == 200
        assert client.post(f"/api/testcases/{created['id']}/copy").status_code == 200
        assert client.delete(f"/api/testcases/{created['id']}").json() == {"message": "已删除"}
        assert client.delete(f"/api/case-groups/{group['id']}").status_code == 200

    def test_password_change_required_blocks_case_routes(self, app_client, world):
        app_client.app.dependency_overrides.pop(app_client.get_current_user)
        with app_client.factory() as db:
            user = models.User(id=7, username="newbie", password_hash="x", name="新人", role="member", must_change_password=True)
            db.add(user)
            db.commit()
            subject = (user.id, user.username, user.role)
        headers = {"Authorization": f"Bearer {auth.create_token(*subject)}"}
        for method, path in (("GET", "/api/testcases"), ("POST", "/api/testcases"),
                             ("DELETE", "/api/testcases/1"), ("GET", "/api/case-groups?project_id=1")):
            response = app_client.client.request(method, path, headers=headers)
            assert response.status_code == 403, (method, path)
            assert response.headers["x-fin-auth-reason"] == "password_change_required"
