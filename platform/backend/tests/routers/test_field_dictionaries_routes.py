"""字段字典路由（routers/field_dictionaries.py）：项目级「英文字段名 → 中文含义」的增删改查、批量导入、映射查询。

真实的 app.main:app 跑在内存 SQLite 上。字段字典对所有登录用户开放编辑（没有角色限制），
这里连普通成员的写操作一起验证；唯一性由 (project_id, key) 唯一约束兜底，路由自己只做部分查重。
"""
from types import SimpleNamespace

import pytest

from app import models


def _create(client, project_id, key, label):
    response = client.post("/api/field-dictionaries", json={"project_id": project_id, "key": key, "label": label})
    assert response.status_code == 200, response.text
    return response.json()


def _rows(app_client):
    with app_client.factory() as db:
        rows = db.query(models.FieldDictionary).order_by(models.FieldDictionary.id).all()
        return [{"id": r.id, "project_id": r.project_id, "key": r.key, "label": r.label,
                 "created_by": r.created_by, "updated_by": r.updated_by} for r in rows]


def _op_logs(app_client):
    with app_client.factory() as db:
        return [(log.action, log.target_id, log.target_name, log.detail, log.username)
                for log in db.query(models.OperationLog)
                .filter(models.OperationLog.target_type == "field_dictionary")
                .order_by(models.OperationLog.id).all()]


@pytest.fixture()
def projects(app_client):
    with app_client.factory() as db:
        a, b = models.Project(name="订单系统"), models.Project(name="结算系统")
        db.add_all([a, b])
        db.commit()
        return SimpleNamespace(a=a.id, b=b.id)


@pytest.fixture()
def tester(app_client):
    """把替身登录用户（id=1 tester）写进库：审计名 created_by_name / updated_by_name 靠用户表回填"""
    with app_client.factory() as db:
        db.add(models.User(id=1, username="tester", password_hash="x", name="测试员", role="admin"))
        db.commit()


class TestListAndMap:
    def test_list_is_scoped_to_the_project_sorted_by_key_with_audit_names(self, app_client, projects, tester):
        client = app_client.client
        for key, label in [("order_id", "订单ID"), ("to_customer.put_amount", "转入金额"), ("bl_no", "提单号")]:
            _create(client, projects.a, key, label)
        _create(client, projects.b, "settle_no", "结算单号")

        response = client.get("/api/field-dictionaries", params={"project_id": projects.a})

        assert response.status_code == 200, response.text
        assert [(e["key"], e["label"]) for e in response.json()] == [
            ("bl_no", "提单号"), ("order_id", "订单ID"), ("to_customer.put_amount", "转入金额")]
        assert {(e["project_id"], e["created_by"], e["created_by_name"]) for e in response.json()} == \
            {(projects.a, 1, "测试员")}
        assert [e["key"] for e in client.get("/api/field-dictionaries", params={"project_id": projects.b}).json()] \
            == ["settle_no"]
        assert client.get("/api/field-dictionaries", params={"project_id": projects.a + 1000}).json() == []

    @pytest.mark.parametrize("keyword, expected", [
        ("_no", ["bl_no"]),                  # 命中 key
        ("订单", ["order_id"]),               # 命中中文含义
        ("put_amount", ["to_customer.put_amount"]),
        ("nothing-matches", []),
    ])
    def test_keyword_matches_the_key_or_the_label(self, app_client, projects, keyword, expected):
        client = app_client.client
        for key, label in [("order_id", "订单ID"), ("to_customer.put_amount", "转入金额"), ("bl_no", "提单号")]:
            _create(client, projects.a, key, label)

        response = client.get("/api/field-dictionaries", params={"project_id": projects.a, "keyword": keyword})

        assert response.status_code == 200
        assert [e["key"] for e in response.json()] == expected

    def test_map_returns_key_to_label_for_that_project_only(self, app_client, projects):
        client = app_client.client
        _create(client, projects.a, "order_id", "订单ID")
        _create(client, projects.a, "bl_no", "提单号")
        _create(client, projects.b, "order_id", "结算单号")  # 同名 key 在别的项目各有一份

        assert client.get("/api/field-dictionaries/map", params={"project_id": projects.a}).json() == \
            {"order_id": "订单ID", "bl_no": "提单号"}
        assert client.get("/api/field-dictionaries/map", params={"project_id": projects.b}).json() == \
            {"order_id": "结算单号"}
        assert client.get("/api/field-dictionaries/map", params={"project_id": projects.a + 1000}).json() == {}

    @pytest.mark.parametrize("path", ["/api/field-dictionaries", "/api/field-dictionaries/map"])
    def test_project_is_required(self, app_client, path):
        response = app_client.client.get(path)

        assert response.status_code == 422
        assert response.json() == {"code": "validation_error", "detail": "query.project_id: Field required"}


class TestCreate:
    def test_create_stores_the_entry_with_audit_trail_and_log(self, app_client, projects, tester):
        response = app_client.client.post("/api/field-dictionaries",
                                          json={"project_id": projects.a, "key": "order_id", "label": "订单ID"})

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["project_id"], body["key"], body["label"]) == (projects.a, "order_id", "订单ID")
        assert (body["created_by"], body["updated_by"]) == (1, 1)
        assert (body["created_by_name"], body["updated_by_name"]) == ("测试员", "测试员")
        assert _rows(app_client) == [{"id": body["id"], "project_id": projects.a, "key": "order_id",
                                      "label": "订单ID", "created_by": 1, "updated_by": 1}]
        assert _op_logs(app_client) == [("create", body["id"], "order_id", None, "tester")]

    def test_the_same_key_cannot_exist_twice_in_a_project(self, app_client, projects):
        client = app_client.client
        _create(client, projects.a, "order_id", "订单ID")

        response = client.post("/api/field-dictionaries",
                               json={"project_id": projects.a, "key": "order_id", "label": "另一个含义"})

        assert response.status_code == 400
        assert response.json() == {"detail": "字段已存在: order_id"}
        assert _rows(app_client)[0]["label"] == "订单ID"  # 原条目不被覆盖
        assert [log[0] for log in _op_logs(app_client)] == ["create"]

    def test_the_same_key_may_exist_in_another_project(self, app_client, projects):
        client = app_client.client
        _create(client, projects.a, "order_id", "订单ID")

        body = _create(client, projects.b, "order_id", "结算单号")

        assert body["project_id"] == projects.b
        assert [(r["project_id"], r["label"]) for r in _rows(app_client)] == [
            (projects.a, "订单ID"), (projects.b, "结算单号")]

    def test_a_project_that_does_not_exist_is_refused(self, app_client, projects):
        response = app_client.client.post("/api/field-dictionaries",
                                          json={"project_id": projects.a + 1000, "key": "k", "label": "v"})

        assert response.status_code == 409
        assert response.json()["code"] == "data_conflict"
        assert _rows(app_client) == []

    @pytest.mark.parametrize("payload", [
        {"key": "k", "label": "v"},
        {"project_id": 1, "label": "v"},
        {"project_id": 1, "key": "k"},
    ])
    def test_every_field_is_required(self, app_client, payload):
        response = app_client.client.post("/api/field-dictionaries", json=payload)

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"
        assert "Field required" in response.json()["detail"]

    @pytest.mark.parametrize("payload, field", [
        ({"key": "   ", "label": "v"}, "key"),
        ({"key": "k", "label": "  "}, "label"),
        ({"key": "k" * 201, "label": "v"}, "key"),
        ({"key": "k", "label": "长" * 101}, "label"),
    ], ids=["blank-key", "blank-label", "overlong-key", "overlong-label"])
    def test_blank_or_overlong_keys_and_labels_are_rejected(self, app_client, projects, payload, field):
        """空白的 key / 含义、超过列宽的（200 / 100）是 422。此前空白照收——字典里多出一条永远匹配不上
        字段的条目；超长的到 MySQL 严格模式下是 500"""
        response = app_client.client.post("/api/field-dictionaries",
                                          json={"project_id": projects.a, **payload})

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"
        assert response.json()["detail"].startswith(f"{field}: ")
        assert _rows(app_client) == []

    def test_surrounding_spaces_are_trimmed(self, app_client, projects):
        """「 order_id 」和「order_id」是同一个字段：首尾空白去掉再存、再查重"""
        client = app_client.client
        entry = _create(client, projects.a, " order_id ", " 订单ID ")

        assert (entry["key"], entry["label"]) == ("order_id", "订单ID")
        response = client.post("/api/field-dictionaries",
                               json={"project_id": projects.a, "key": "order_id ", "label": "另一个含义"})

        assert response.status_code == 400
        assert response.json() == {"detail": "字段已存在: order_id"}

    def test_a_plain_member_can_create_entries(self, app_client, projects):
        app_client.app.dependency_overrides[app_client.get_current_user] = lambda: models.User(
            id=2, username="member", name="成员", role="member")

        response = app_client.client.post("/api/field-dictionaries",
                                          json={"project_id": projects.a, "key": "order_id", "label": "订单ID"})

        assert response.status_code == 200, response.text
        assert response.json()["created_by"] == 2

    def test_anonymous_reads_are_rejected(self, app_client):
        app_client.app.dependency_overrides.pop(app_client.get_current_user)

        response = app_client.client.get("/api/field-dictionaries", params={"project_id": 1})

        assert response.status_code == 401


class TestBatchImport:
    def test_existing_keys_are_relabelled_and_new_keys_inserted(self, app_client, projects, tester):
        client = app_client.client
        kept = _create(client, projects.a, "bl_no", "提单号")
        relabelled = _create(client, projects.a, "order_id", "旧含义")
        _create(client, projects.b, "fee", "别的项目的费用")

        response = client.post("/api/field-dictionaries/batch", json={
            "project_id": projects.a,
            "items": [{"key": "order_id", "label": "订单ID"}, {"key": "fee", "label": "费用"}],
        })

        assert response.status_code == 200, response.text
        assert response.json() == {"message": "已导入 2 条字段字典", "count": 2}
        rows = {(r["project_id"], r["key"]): r for r in _rows(app_client)}
        assert len(rows) == 4
        order, fee = rows[(projects.a, "order_id")], rows[(projects.a, "fee")]
        assert (order["id"], order["label"], order["updated_by"]) == (relabelled["id"], "订单ID", 1)  # 同 key：只改含义
        assert (fee["label"], fee["created_by"], fee["updated_by"]) == ("费用", 1, 1)  # 新 key：插入
        assert rows[(projects.b, "fee")]["label"] == "别的项目的费用"  # 别的项目的条目不受影响
        assert rows[(projects.a, "bl_no")]["id"] == kept["id"]
        listed = {e["id"]: e for e in client.get("/api/field-dictionaries", params={"project_id": projects.a}).json()}
        assert listed[kept["id"]]["updated_at"] == kept["updated_at"]  # 不在清单里：一个字段都没动
        assert _op_logs(app_client)[-1] == ("batch_import", None, "2 items", None, "tester")

    def test_a_key_that_appears_twice_in_one_batch_keeps_the_last_label(self, app_client, projects, tester):
        """一批里同一个 key 出现多次：按后者为准，只落一条。此前库里已有的 key 能认出来（只改含义），
        新 key 认不出来——两条都当新 key 插入，撞上唯一约束，整批 409「数据不满足约束条件」"""
        client = app_client.client
        existing = _create(client, projects.a, "fee", "旧的含义")

        response = client.post("/api/field-dictionaries/batch", json={
            "project_id": projects.a,
            "items": [{"key": "order_id", "label": "旧"}, {"key": "order_id", "label": "新"},
                      {"key": " fee ", "label": "费用"}, {"key": "fee", "label": "手续费"},
                      {"key": "bl_no", "label": "提单号"}],
        })

        assert response.status_code == 200, response.text
        assert response.json() == {"message": "已导入 3 条字段字典", "count": 3}
        assert client.get("/api/field-dictionaries/map", params={"project_id": projects.a}).json() == {
            "order_id": "新", "fee": "手续费", "bl_no": "提单号"}
        rows = {r["key"]: r for r in _rows(app_client)}
        assert len(rows) == 3 and rows["fee"]["id"] == existing["id"]  # 已有的那条：只改含义
        assert [(r["created_by"], r["updated_by"]) for r in rows.values()] == [(1, 1)] * 3
        assert _op_logs(app_client)[-1] == ("batch_import", None, "3 items", None, "tester")

    @pytest.mark.parametrize("item, field", [
        ({"key": "  ", "label": "v"}, "items.0.key"),
        ({"key": "k", "label": ""}, "items.0.label"),
        ({"key": "k" * 201, "label": "v"}, "items.0.key"),
        ({"key": "k", "label": "长" * 101}, "items.0.label"),
    ], ids=["blank-key", "blank-label", "overlong-key", "overlong-label"])
    def test_blank_or_overlong_keys_and_labels_are_validation_errors(self, app_client, projects, item, field):
        """一条不合格，整批不收（请求解析时就是 422）"""
        response = app_client.client.post("/api/field-dictionaries/batch",
                                          json={"project_id": projects.a,
                                                "items": [item, {"key": "ok", "label": "好的"}]})

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error" and field in response.json()["detail"]
        assert _rows(app_client) == []

    def test_an_empty_batch_is_rejected(self, app_client, projects):
        response = app_client.client.post("/api/field-dictionaries/batch",
                                          json={"project_id": projects.a, "items": []})

        assert response.status_code == 400
        assert response.json() == {"detail": "导入列表不能为空"}
        assert _rows(app_client) == [] and _op_logs(app_client) == []

    def test_a_project_that_does_not_exist_is_refused_without_writing_anything(self, app_client, projects):
        response = app_client.client.post("/api/field-dictionaries/batch", json={
            "project_id": projects.a + 1000, "items": [{"key": "k", "label": "v"}]})

        assert response.status_code == 409
        assert response.json()["code"] == "data_conflict"
        assert _rows(app_client) == []

    def test_items_without_a_key_or_label_are_validation_errors(self, app_client, projects):
        response = app_client.client.post("/api/field-dictionaries/batch",
                                          json={"project_id": projects.a, "items": [{"key": "k"}]})

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"
        assert "items.0.label" in response.json()["detail"]


class TestUpdate:
    def test_relabel_keeps_the_key_and_is_logged(self, app_client, projects, tester):
        client = app_client.client
        entry = _create(client, projects.a, "order_id", "订单ID")

        response = client.put(f"/api/field-dictionaries/{entry['id']}", json={"label": "订单编号"})

        assert response.status_code == 200, response.text
        assert (response.json()["key"], response.json()["label"]) == ("order_id", "订单编号")
        assert response.json()["updated_by_name"] == "测试员"
        assert _op_logs(app_client)[-1] == ("update", entry["id"], "order_id", None, "tester")

    def test_renaming_to_a_free_key_is_allowed(self, app_client, projects):
        client = app_client.client
        entry = _create(client, projects.a, "order_id", "订单ID")

        response = client.put(f"/api/field-dictionaries/{entry['id']}",
                              json={"key": "order_no", "label": "订单编号"})

        assert response.status_code == 200, response.text
        assert (response.json()["key"], response.json()["label"]) == ("order_no", "订单编号")
        assert _rows(app_client) == [{"id": entry["id"], "project_id": projects.a, "key": "order_no",
                                      "label": "订单编号", "created_by": 1, "updated_by": 1}]
        assert _op_logs(app_client)[-1][:3] == ("update", entry["id"], "order_no")

    def test_renaming_to_a_key_already_used_in_the_project_is_rejected(self, app_client, projects):
        client = app_client.client
        _create(client, projects.a, "bl_no", "提单号")
        entry = _create(client, projects.a, "order_id", "订单ID")

        response = client.put(f"/api/field-dictionaries/{entry['id']}", json={"key": "bl_no", "label": "x"})

        assert response.status_code == 400
        assert response.json() == {"detail": "字段已存在: bl_no"}
        assert _rows(app_client)[1] == {"id": entry["id"], "project_id": projects.a, "key": "order_id",
                                        "label": "订单ID", "created_by": 1, "updated_by": 1}  # 整笔不动
        assert [log[0] for log in _op_logs(app_client)] == ["create", "create"]

    def test_keeping_its_own_key_is_not_a_conflict(self, app_client, projects):
        client = app_client.client
        entry = _create(client, projects.a, "order_id", "订单ID")

        response = client.put(f"/api/field-dictionaries/{entry['id']}",
                              json={"key": "order_id", "label": "订单编号"})

        assert response.status_code == 200, response.text
        assert (response.json()["key"], response.json()["label"]) == ("order_id", "订单编号")

    def test_a_key_used_only_in_another_project_does_not_conflict(self, app_client, projects):
        client = app_client.client
        _create(client, projects.b, "bl_no", "结算单号")
        entry = _create(client, projects.a, "order_id", "订单ID")

        response = client.put(f"/api/field-dictionaries/{entry['id']}", json={"key": "bl_no"})

        assert response.status_code == 200, response.text
        assert response.json()["label"] == "订单ID"  # 没传的含义保持原值

    @pytest.mark.parametrize("payload, fragment", [
        ({"key": "  "}, "key: Value error, 不能为空白"),
        ({"label": ""}, "label: Value error, 不能为空白"),
        ({"key": None}, "key 不能为空"),
        ({"label": None}, "label 不能为空"),
        ({"key": "k" * 201}, "key: String should have at most 200 characters"),
        ({"label": "长" * 101}, "label: String should have at most 100 characters"),
    ], ids=["blank-key", "blank-label", "null-key", "null-label", "overlong-key", "overlong-label"])
    def test_blank_null_or_overlong_values_are_rejected_and_nothing_changes(self, app_client, projects,
                                                                           payload, fragment):
        """空白的 key / 含义照收、显式传 null 一路落到数据库的非空约束上：都是 422"""
        client = app_client.client
        entry = _create(client, projects.a, "order_id", "订单ID")

        response = client.put(f"/api/field-dictionaries/{entry['id']}", json=payload)

        assert response.status_code == 422
        assert fragment in response.json()["detail"]
        assert _rows(app_client) == [{"id": entry["id"], "project_id": projects.a, "key": "order_id",
                                      "label": "订单ID", "created_by": 1, "updated_by": 1}]
        assert [log[0] for log in _op_logs(app_client)] == ["create"]

    @pytest.mark.parametrize("method", ["put", "delete"])
    def test_an_unknown_entry_is_404(self, app_client, method):
        response = app_client.client.request(method.upper(), "/api/field-dictionaries/999999",
                                             json={"label": "x"} if method == "put" else None)

        assert response.status_code == 404
        assert response.json() == {"detail": "字典条目不存在"}
        assert _op_logs(app_client) == []


class TestDelete:
    def test_delete_removes_the_entry_and_is_logged(self, app_client, projects):
        client = app_client.client
        entry = _create(client, projects.a, "order_id", "订单ID")
        _create(client, projects.b, "order_id", "结算单号")

        response = client.delete(f"/api/field-dictionaries/{entry['id']}")

        assert response.status_code == 200
        assert response.json() == {"message": "已删除"}
        assert [r["project_id"] for r in _rows(app_client)] == [projects.b]
        assert client.get("/api/field-dictionaries/map", params={"project_id": projects.a}).json() == {}
        assert _op_logs(app_client)[-1][:3] == ("delete", entry["id"], "order_id")

    def test_a_deleted_key_can_be_created_again(self, app_client, projects):
        client = app_client.client
        entry = _create(client, projects.a, "order_id", "订单ID")
        assert client.delete(f"/api/field-dictionaries/{entry['id']}").status_code == 200

        _create(client, projects.a, "order_id", "订单编号")

        assert client.get("/api/field-dictionaries/map", params={"project_id": projects.a}).json() == \
            {"order_id": "订单编号"}
        assert len(_rows(app_client)) == 1
