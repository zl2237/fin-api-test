"""项目路由（routers/projects.py）：增删改查与拖拽排序。

真实的 app.main:app 跑在一次性内存 SQLite 上，经 TestClient 调真实路由；断言落在状态码、
响应里要紧的字段和落库结果上。删除走 services/deletion_service：一个事务删完项目名下的
全部子数据；被其它项目的用例节点引用（跨系统编排）时整笔拒绝，什么都不动。

造数：项目一律经接口创建（顺带验证创建）；接口 / 用例 / 定时任务 / 文件记录这些
「会被连带删除」的子数据用 ORM 直接写——它们不是被测对象。事务之外的两步收尾各替换
一处边界：调度器只记录调用；物理文件的根目录指向 tmp_path（不碰仓库里的 uploads/）。
"""
import hashlib
from types import SimpleNamespace

import pytest

from app import models
from app.services import file_helpers
from app.services.scheduler import scheduler_service

TESTER = 1  # conftest 登录替身 tester 的 id


@pytest.fixture()
def tester(app_client):
    """登录替身在库里的用户行：创建人 / 更新人的显示名靠它回填。"""
    with app_client.factory() as db:
        db.add(models.User(id=TESTER, username="tester", name="测试员", role="admin", password_hash="x"))
        db.commit()
    return TESTER


@pytest.fixture()
def upload_root(monkeypatch, tmp_path):
    """物理文件的根目录指向 tmp_path：file_helpers.resolve_physical_path 按绝对路径拼接。"""
    root = tmp_path / "uploads"
    monkeypatch.setattr(file_helpers, "UPLOAD_ROOT", root)
    return root


def _create(client, name, **extra):
    response = client.post("/api/projects", json={"name": name, **extra})
    assert response.status_code == 200, response.text
    return response.json()


def _create_environment(client, project_id, name):
    response = client.post("/api/environments", json={"project_id": project_id, "name": name, "base_url": "http://sut"})
    assert response.status_code == 200, response.text
    return response.json()


def _rows(app_client, model, *fields, **where):
    """把一张表的若干列取成列表（按 id 升序，可按列过滤；只取一列时直接给值）。
    返回普通数据，不依赖会话。"""
    with app_client.factory() as db:
        query = db.query(model)
        for column, value in where.items():
            query = query.filter(getattr(model, column) == value)
        rows = [[getattr(row, field) for field in fields] for row in query.order_by(model.id).all()]
    return [values[0] for values in rows] if len(fields) == 1 else [tuple(values) for values in rows]


def _add_child_rows(app_client, project_id, env_id, tag):
    """项目名下会被连带删除的子数据：用例（带节点配置）、绑定该环境的定时任务、一条文件记录。"""
    sha = hashlib.sha256(tag.encode()).hexdigest()
    with app_client.factory() as db:
        case = models.TestCase(project_id=project_id, name=f"{tag}-用例",
                               dag_config={"nodes": [], "edges": []}, env_id=env_id)
        db.add(case)
        db.flush()
        db.add(models.CaseNodeConfig(case_id=case.id, node_id="n1"))
        schedule = models.TestSchedule(case_id=case.id, env_id=env_id, schedule_type="daily", daily_time="08:00")
        db.add(schedule)
        db.add(models.TestFile(project_id=project_id, name="a.png", original_name="a.png", sha256=sha,
                               storage_path=file_helpers.build_storage_path(sha), size=1))
        db.commit()
        return SimpleNamespace(case_id=case.id, case_name=case.name, schedule_id=schedule.id, sha=sha)


def _write_physical(upload_root, sha):
    physical = upload_root / sha[:2] / sha
    physical.parent.mkdir(parents=True)
    physical.write_bytes(b"png-bytes")
    return physical


class TestCreate:
    def test_creates_the_project_and_logs_the_operation(self, app_client, tester):
        response = app_client.client.post("/api/projects", json={"name": "订单系统", "description": "下单与履约"})

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["name"], body["description"]) == ("订单系统", "下单与履约")
        assert (body["created_by"], body["created_by_name"]) == (tester, "测试员")
        assert body["sort_order"] == 0
        assert _rows(app_client, models.Project, "id", "name", "created_by", "updated_by") == [
            (body["id"], "订单系统", tester, tester)]
        assert _rows(app_client, models.OperationLog, "user_id", "action", "target_type", "target_id", "target_name",
                     target_type="project") == [(tester, "create", "project", body["id"], "订单系统")]


class TestOwnerName:
    """列表 / 详情的「创建人」展示 = 归属人（owner 优先），归属为空才看字面创建人——
    界面编辑里改归属（owner_id），列表展示必须跟着变（此前编辑改 owner_id、列表显示
    created_by_name，同一个「创建人」标签两个口径，改完像没生效）"""

    @pytest.fixture()
    def two_users(self, app_client):
        with app_client.factory() as db:
            db.add_all([
                models.User(id=2, username="alice", name="甲", role="member", password_hash="x"),
                models.User(id=3, username="bob", name="乙", role="member", password_hash="x"),
            ])
            db.commit()

    def test_handover_changes_owner_name_in_list_and_detail(self, app_client, tester, two_users):
        proj = _create(app_client.client, "移交项目")
        response = app_client.client.put(f"/api/projects/{proj['id']}", json={"owner_id": 2})
        assert response.status_code == 200, response.text

        listed = next(r for r in app_client.client.get("/api/projects").json() if r["id"] == proj["id"])
        detail = app_client.client.get(f"/api/projects/{proj['id']}").json()

        assert listed["owner_name"] == "甲"
        assert listed["created_by_name"] == "测试员"          # 字面创建人不变
        assert detail["owner_name"] == "甲"

    def test_owner_name_empty_for_legacy_rows(self, app_client, tester, two_users):
        """迁移前的历史行归属为空：owner_name 就是 None，界面回落到 created_by_name"""
        with app_client.factory() as db:
            db.add(models.Project(name="历史项目", created_by=2, owner_id=None))
            db.commit()

        listed = next(r for r in app_client.client.get("/api/projects").json() if r["name"] == "历史项目")

        assert listed["owner_id"] is None and listed["owner_name"] is None
        assert listed["created_by_name"] == "甲"

    def test_handover_to_same_owner_is_noop(self, app_client, tester, two_users):
        proj = _create(app_client.client, "原样项目")
        response = app_client.client.put(f"/api/projects/{proj['id']}", json={"owner_id": 2})
        assert response.status_code == 200, response.text

        again = app_client.client.put(f"/api/projects/{proj['id']}", json={"owner_id": 2})

        assert again.status_code == 200, again.text
        assert again.json()["owner_name"] == "甲"

    def test_rejects_a_payload_without_a_name(self, app_client):
        response = app_client.client.post("/api/projects", json={"description": "没有名字"})

        assert response.status_code == 422
        assert response.json() == {"code": "validation_error", "detail": "name: Field required"}
        assert _rows(app_client, models.Project, "id") == []


class TestList:
    def test_an_empty_database_lists_nothing(self, app_client):
        assert app_client.client.get("/api/projects").json() == []

    def test_same_sort_order_lists_the_newest_project_first(self, app_client):
        ids = [_create(app_client.client, f"项目{i}")["id"] for i in range(3)]

        assert [p["id"] for p in app_client.client.get("/api/projects").json()] == ids[::-1]

    def test_filters_by_creator_and_by_last_editor(self, app_client, tester):
        client = app_client.client
        first = _create(client, "甲")
        second = _create(client, "乙")
        # 另一位登录用户（库里要有行，显示名才回填得了）改了「乙」
        with app_client.factory() as db:
            db.add(models.User(id=2, username="other", name="别人", role="member", password_hash="x"))
            db.commit()
        app_client.app.dependency_overrides[app_client.get_current_user] = lambda: models.User(
            id=2, username="other", name="别人", role="member")
        edited = client.put(f"/api/projects/{second['id']}", json={"name": "乙-改"})
        assert edited.status_code == 200
        assert (edited.json()["updated_by"], edited.json()["updated_by_name"]) == (2, "别人")

        def listed(**params):
            return [p["id"] for p in client.get("/api/projects", params=params).json()]

        assert listed(created_by=tester) == [second["id"], first["id"]]
        assert listed(created_by=2) == []
        assert listed(updated_by=2) == [second["id"]]
        assert listed(created_by=tester, updated_by=tester) == [first["id"]]


class TestGetOne:
    def test_returns_the_project_with_audit_names(self, app_client, tester):
        created = _create(app_client.client, "订单系统", description="d")

        response = app_client.client.get(f"/api/projects/{created['id']}")

        assert response.status_code == 200
        assert response.json() == created

    def test_unknown_project_is_404(self, app_client):
        response = app_client.client.get("/api/projects/999")

        assert response.status_code == 404
        assert response.json() == {"detail": "项目不存在"}


class TestUpdate:
    def test_changes_the_given_fields_records_the_editor_and_logs(self, app_client, tester):
        project = _create(app_client.client, "订单系统", description="旧描述")

        response = app_client.client.put(f"/api/projects/{project['id']}",
                                         json={"name": "订单中台", "description": "新描述"})

        assert response.status_code == 200, response.text
        assert (response.json()["name"], response.json()["description"]) == ("订单中台", "新描述")
        assert _rows(app_client, models.Project, "name", "description", "updated_by") == [
            ("订单中台", "新描述", tester)]
        assert _rows(app_client, models.OperationLog, "action", "target_type", "target_id", "target_name",
                     target_type="project") == [("create", "project", project["id"], "订单系统"),
                                                ("update", "project", project["id"], "订单中台")]

    def test_fields_left_out_of_the_payload_keep_their_values(self, app_client, tester):
        project = _create(app_client.client, "订单系统", description="保持不变")

        response = app_client.client.put(f"/api/projects/{project['id']}", json={"name": "订单中台"})

        assert response.status_code == 200
        assert _rows(app_client, models.Project, "name", "description") == [("订单中台", "保持不变")]

    def test_unknown_project_is_404_and_nothing_is_logged(self, app_client, tester):
        response = app_client.client.put("/api/projects/999", json={"name": "无主之地"})

        assert response.status_code == 404
        assert response.json() == {"detail": "项目不存在"}
        assert _rows(app_client, models.OperationLog, "id") == []

    def test_rejects_a_field_of_the_wrong_type(self, app_client):
        _create(app_client.client, "订单系统")

        response = app_client.client.put("/api/projects/1", json={"name": 123})

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"
        assert _rows(app_client, models.Project, "name") == ["订单系统"]


class TestDelete:
    def test_deletes_children_and_clears_the_schedule_job_and_the_file(self, app_client, tester, upload_root, monkeypatch):
        removed_jobs = []
        monkeypatch.setattr(scheduler_service, "remove", removed_jobs.append)
        client = app_client.client
        project = _create(client, "订单系统")
        environment = _create_environment(client, project["id"], "test")
        seeded = _add_child_rows(app_client, project["id"], environment["id"], "a")
        physical = _write_physical(upload_root, seeded.sha)

        response = client.delete(f"/api/projects/{project['id']}")

        assert response.status_code == 200
        assert response.json() == {"message": "已删除"}
        for model in (models.Project, models.Environment, models.TestCase, models.CaseNodeConfig,
                      models.TestSchedule, models.TestFile):
            assert _rows(app_client, model, "id") == [], model.__name__
        assert removed_jobs == [seeded.schedule_id]
        assert not physical.exists()
        assert _rows(app_client, models.OperationLog, "action", "target_type", "target_id", "target_name",
                     target_type="project") == [("create", "project", project["id"], "订单系统"),
                                                ("delete", "project", project["id"], "订单系统")]

    def test_file_still_referenced_by_another_project_is_kept(self, app_client, tester, upload_root):
        client = app_client.client
        a = _create(client, "A系统")
        b = _create(client, "B系统")
        environment = _create_environment(client, a["id"], "test")
        seeded = _add_child_rows(app_client, a["id"], environment["id"], "shared")
        physical = _write_physical(upload_root, seeded.sha)
        with app_client.factory() as db:
            db.add(models.TestFile(project_id=b["id"], name="copy.png", original_name="copy.png", sha256=seeded.sha,
                                   storage_path=file_helpers.build_storage_path(seeded.sha), size=1))
            db.commit()

        response = client.delete(f"/api/projects/{a['id']}")

        assert response.status_code == 200
        assert physical.exists(), "同一份内容别的项目还在引用，不能删盘"
        assert _rows(app_client, models.TestFile, "project_id", "sha256") == [(b["id"], seeded.sha)]

    def test_refuses_while_another_projects_case_references_its_api(self, app_client, tester, monkeypatch):
        removed_jobs = []
        monkeypatch.setattr(scheduler_service, "remove", removed_jobs.append)
        client = app_client.client
        a = _create(client, "A系统")
        b = _create(client, "B系统")
        _create_environment(client, a["id"], "test")
        with app_client.factory() as db:
            api = models.ApiDefinition(project_id=a["id"], name="创建订单", code="order_create", path="/order")
            db.add(api)
            db.flush()
            foreign_case = models.TestCase(project_id=b["id"], name="跨系统-下单", dag_config={"nodes": [], "edges": []})
            db.add(foreign_case)
            db.flush()
            db.add(models.CaseNodeConfig(case_id=foreign_case.id, node_id="nx", api_id=api.id))
            db.commit()

        response = client.delete(f"/api/projects/{a['id']}")

        assert response.status_code == 409
        body = response.json()
        assert "A系统" in body["detail"] and "跨系统-下单" in body["detail"]
        # 整笔拒绝：项目及其子数据原样都在，事务之外的收尾一步也没做
        assert _rows(app_client, models.Project, "name") == ["A系统", "B系统"]
        assert _rows(app_client, models.Environment, "name") == ["test"]
        assert _rows(app_client, models.ApiDefinition, "code") == ["order_create"]
        assert _rows(app_client, models.TestCase, "name") == ["跨系统-下单"]
        assert removed_jobs == []
        assert _rows(app_client, models.OperationLog, "action", "target_name", target_type="project") == [
            ("create", "A系统"), ("create", "B系统")]

        # 引用解除后即可删除
        with app_client.factory() as db:
            db.query(models.CaseNodeConfig).delete()
            db.commit()
        assert client.delete(f"/api/projects/{a['id']}").json() == {"message": "已删除"}
        assert _rows(app_client, models.Project, "name") == ["B系统"]

    def test_unknown_project_is_404(self, app_client):
        response = app_client.client.delete("/api/projects/999")

        assert response.status_code == 404
        assert response.json() == {"detail": "项目不存在"}


class TestReorder:
    def test_reorders_and_the_list_follows(self, app_client, tester):
        client = app_client.client
        ids = [_create(client, f"项目{i}")["id"] for i in range(3)]

        response = client.post("/api/projects/reorder", json={"items": [
            {"id": ids[2], "sort_order": 0}, {"id": ids[0], "sort_order": 1}, {"id": ids[1], "sort_order": 2}]})

        assert response.status_code == 200
        assert response.json() == {"message": "已更新 3 个项目排序", "updated": 3}
        assert _rows(app_client, models.Project, "id", "sort_order", "updated_by") == [
            (ids[0], 1, tester), (ids[1], 2, tester), (ids[2], 0, tester)]
        assert [p["id"] for p in client.get("/api/projects").json()] == [ids[2], ids[0], ids[1]]

    def test_counts_only_projects_that_exist(self, app_client, tester):
        project = _create(app_client.client, "订单系统")

        response = app_client.client.post("/api/projects/reorder", json={"items": [
            {"id": project["id"], "sort_order": 5}, {"id": 9999, "sort_order": 1}]})

        assert response.status_code == 200
        assert response.json() == {"message": "已更新 1 个项目排序", "updated": 1}
        assert _rows(app_client, models.Project, "id", "sort_order") == [(project["id"], 5)]

    def test_empty_list_updates_nothing(self, app_client):
        response = app_client.client.post("/api/projects/reorder", json={"items": []})

        assert response.status_code == 200
        assert response.json() == {"message": "已更新 0 个项目排序", "updated": 0}

    @pytest.mark.parametrize("item, field", [
        ({"id": 1}, "items.0.sort_order"),
        ({"sort_order": 1}, "items.0.id"),
        ([1], "items.0"),
    ], ids=["no-sort-order", "no-id", "not-an-object"])
    def test_an_item_that_lacks_a_field_is_a_validation_error(self, app_client, item, field):
        """排序项缺 id / sort_order：422。此前是裸 dict，取键时才炸，回 500"""
        response = app_client.client.post("/api/projects/reorder", json={"items": [item]})

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error" and field in response.json()["detail"]

    def test_items_are_required(self, app_client):
        response = app_client.client.post("/api/projects/reorder", json={})

        assert response.status_code == 422
        assert response.json() == {"code": "validation_error", "detail": "items: Field required"}
