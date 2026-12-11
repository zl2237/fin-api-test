"""项目版本路由（routers/versions.py）：快照的生成 / 列表 / 详情 / 对比 / 回滚 / 删除。

真实的 app.main:app 跑在一次性 SQLite 库上（conftest 的 app_client），走完整的请求栈；
回滚在开着外键约束的 SQLite 上真实执行（原地恢复：还在的接口 / 用例就地改回快照的内容、id 不变；
回滚规则本身在 tests/test_rollback_restore.py、tests/test_rollback_safety.py 里逐条验证）。

只替换会跑进后台的部分：回滚后路由让调度器整体重载（版本之后新增的用例被移除时，定时任务一起删了），
scheduler_service.reload 换成记录器——测试里调度器没有启动。
"""
import pytest

from app import models
from app.crud import versions as crud_versions
from app.services.scheduler import scheduler_service

VERSIONS = "/api/projects/{}/versions"
DETAIL = "/api/project-versions/{}"
DIFF = "/api/project-versions/{}/diff"
ROLLBACK = "/api/project-versions/{}/rollback"
EMPTY_DIFF = {"added": [], "removed": [], "modified": []}


@pytest.fixture(autouse=True)
def _stand_in_user_exists_in_the_database(app_client):
    """app_client 把每个请求当作已登录的 tester，但库里没有这个用户行：
    审计名（created_by_name）靠查用户表回填，这里补上这一行，回填才有东西可查。"""
    with app_client.factory() as db:
        db.add(models.User(id=app_client.user.id, username=app_client.user.username,
                           name=app_client.user.name, role=app_client.user.role, password_hash="x"))
        db.commit()


@pytest.fixture()
def reloaded(monkeypatch):
    """调度器未启动：把整体重载换成记录器"""
    calls = []
    monkeypatch.setattr(scheduler_service, "reload", lambda: calls.append(1))
    return calls


def _projects(db, *names) -> list[int]:
    """建若干项目并提交，按顺序返回 id"""
    ids = []
    for name in names:
        project = models.Project(name=name)
        db.add(project)
        db.flush()
        ids.append(project.id)
    db.commit()
    return ids


def _group(db, model, project, name):
    group = model(project_id=project.id, name=name)
    db.add(group)
    db.flush()
    return group


def _api(db, project, code, *, name=None, group=None, description=None):
    api = models.ApiDefinition(project_id=project.id, group_id=group.id if group else None,
                               name=name or code, code=code, method="POST", path=f"/{code}",
                               description=description, request_template={}, headers_template={})
    db.add(api)
    db.flush()
    return api


def _case(db, project, name, *, node_api=None, group=None):
    case = models.TestCase(project_id=project.id, group_id=group.id if group else None, name=name,
                           dag_config={"nodes": [{"id": "n1"}], "edges": []})
    db.add(case)
    db.flush()
    db.add(models.CaseNodeConfig(case_id=case.id, node_id="n1",
                                 api_id=node_api.id if node_api else None))
    db.flush()
    return case


def _node(db, case_id):
    return db.query(models.CaseNodeConfig).filter(models.CaseNodeConfig.case_id == case_id).one()


def _rich_project(db) -> int:
    """接口分组「订单组」→ 接口 order_create（字段 bl_no、契约模板「精简」）；
    用例分组「冒烟组」→ 用例「下单链路」（节点 n1 绑该接口）。返回项目 id。"""
    project = models.Project(name="订单系统")
    db.add(project)
    db.flush()
    api_group = _group(db, models.ApiGroup, project, "订单组")
    api = _api(db, project, "order_create", name="下单", group=api_group)
    db.add(models.ApiField(api_id=api.id, key="bl_no", label="提单号", field_type="string", required=True))
    db.flush()
    db.add(models.ApiContractTemplate(api_id=api.id, name="精简", field_keys=["bl_no"]))
    case_group = _group(db, models.CaseGroup, project, "冒烟组")
    _case(db, project, "下单链路", node_api=api, group=case_group)
    db.commit()
    return project.id


def _snapshot(client, project_id, name, description=None):
    response = client.post(VERSIONS.format(project_id), json={"name": name, "description": description})
    assert response.status_code == 200, response.text
    return response.json()


def _clear_project_content(db):
    """把库里的接口 / 用例 / 分组清空（按外键依赖顺序），模拟用户在打完版本后删光了"""
    db.query(models.CaseNodeConfig).delete()
    db.query(models.TestCase).delete()
    db.query(models.ApiContractTemplate).delete()
    db.query(models.ApiField).delete()
    db.query(models.ApiDefinition).delete()
    db.query(models.ApiGroup).delete()
    db.query(models.CaseGroup).delete()


def _version_rows(app_client):
    with app_client.factory() as db:
        return [(v.project_id, v.version_no, v.name) for v in db.query(models.ProjectVersion)
                .order_by(models.ProjectVersion.id).all()]


def _op_logs(app_client, action, target_type):
    """操作日志（按时间顺序）：(target_id, target_name, username)"""
    with app_client.factory() as db:
        rows = (db.query(models.OperationLog)
                .filter(models.OperationLog.action == action,
                        models.OperationLog.target_type == target_type)
                .order_by(models.OperationLog.id).all())
        return [(row.target_id, row.target_name, row.username) for row in rows]


class TestCreateSnapshot:
    def test_unknown_project_is_404(self, app_client):
        response = app_client.client.post(VERSIONS.format(999), json={"name": "v1"})

        assert response.status_code == 404
        assert response.json() == {"detail": "项目不存在"}

    def test_snapshot_captures_apis_cases_and_groups_as_they_are_now(self, app_client):
        with app_client.factory() as db:
            project_id = _rich_project(db)

        response = app_client.client.post(VERSIONS.format(project_id),
                                          json={"name": "v1.0", "description": "首个基线"})

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["version_no"], body["project_id"], body["name"], body["description"]) == (
            1, project_id, "v1.0", "首个基线")
        assert (body["created_by"], body["created_by_name"]) == (app_client.user.id, "测试员")
        snapshot = body["snapshot"]
        assert sorted(snapshot) == ["api_groups", "apis", "case_groups", "cases"]
        assert [g["name"] for g in snapshot["api_groups"]] == ["订单组"]
        api = snapshot["apis"][0]
        assert (api["code"], api["name"], api["path"]) == ("order_create", "下单", "/order_create")
        assert [(f["key"], f["required"]) for f in api["fields"]] == [("bl_no", True)]
        assert [(t["name"], t["field_keys"]) for t in api["templates"]] == [("精简", ["bl_no"])]
        case = snapshot["cases"][0]
        assert (case["name"], case["group_id"]) == ("下单链路", snapshot["case_groups"][0]["id"])
        assert [(n["node_id"], n["api_id"]) for n in case["node_configs"]] == [("n1", api["id"])]

        with app_client.factory() as db:
            assert db.query(models.ProjectVersion).one().snapshot == snapshot
        assert _op_logs(app_client, "create", "project_version") == [(body["id"], "订单系统 v1", "tester")]

    def test_version_numbers_increase_within_each_project(self, app_client):
        with app_client.factory() as db:
            ids = _projects(db, "订单系统", "对方系统")

        numbers = [_snapshot(app_client.client, project_id, "v")["version_no"]
                   for project_id in ids for _ in range(2)]

        assert numbers == [1, 2, 1, 2]

    def test_an_empty_project_gives_an_empty_snapshot(self, app_client):
        with app_client.factory() as db:
            project_id = _projects(db, "空项目")[0]

        body = _snapshot(app_client.client, project_id, "空版本")

        assert body["snapshot"] == {"api_groups": [], "case_groups": [], "apis": [], "cases": []}

    def test_missing_name_is_a_validation_error(self, app_client):
        with app_client.factory() as db:
            project_id = _projects(db, "订单系统")[0]

        response = app_client.client.post(VERSIONS.format(project_id), json={"description": "没有名字"})

        assert response.status_code == 422
        assert response.json() == {"code": "validation_error", "detail": "name: Field required"}


class TestListVersions:
    def test_unknown_project_is_404(self, app_client):
        response = app_client.client.get(VERSIONS.format(999))

        assert response.status_code == 404
        assert response.json() == {"detail": "项目不存在"}

    def test_empty_list(self, app_client):
        with app_client.factory() as db:
            project_id = _projects(db, "订单系统")[0]

        assert app_client.client.get(VERSIONS.format(project_id)).json() == []

    def test_lists_this_projects_versions_newest_first_without_the_snapshot(self, app_client):
        with app_client.factory() as db:
            mine, other = _projects(db, "订单系统", "对方系统")
        client = app_client.client
        v1 = _snapshot(client, mine, "v1")
        v2 = _snapshot(client, mine, "v2")
        _snapshot(client, other, "别的项目的版本")

        body = client.get(VERSIONS.format(mine)).json()

        assert [v["id"] for v in body] == [v2["id"], v1["id"]]  # 新 → 旧，且不含别的项目
        assert set(body[0]) == {"id", "project_id", "version_no", "name", "description",
                                "created_by", "created_by_name", "created_at"}
        assert (body[0]["version_no"], body[0]["created_by"], body[0]["created_by_name"]) == (2, 1, "测试员")


class TestGetVersion:
    def test_unknown_version_is_404(self, app_client):
        response = app_client.client.get(DETAIL.format(999))

        assert response.status_code == 404
        assert response.json() == {"detail": "版本不存在"}

    def test_returns_the_snapshot_and_the_creator_name(self, app_client):
        with app_client.factory() as db:
            project_id = _rich_project(db)
        created = _snapshot(app_client.client, project_id, "v1", "说明")

        body = app_client.client.get(DETAIL.format(created["id"])).json()

        assert (body["name"], body["description"], body["created_by_name"]) == ("v1", "说明", "测试员")
        assert [api["code"] for api in body["snapshot"]["apis"]] == ["order_create"]


class TestDiff:
    def test_base_version_must_exist(self, app_client):
        response = app_client.client.get(DIFF.format(999), params={"target_id": 1})

        assert response.status_code == 404
        assert response.json() == {"detail": "基础版本不存在"}

    def test_target_version_must_exist(self, app_client):
        with app_client.factory() as db:
            project_id = _projects(db, "订单系统")[0]
        base = _snapshot(app_client.client, project_id, "v1")

        response = app_client.client.get(DIFF.format(base["id"]), params={"target_id": 999})

        assert response.status_code == 404
        assert response.json() == {"detail": "对比目标版本不存在"}

    def test_target_version_is_required(self, app_client):
        with app_client.factory() as db:
            project_id = _projects(db, "订单系统")[0]
        base = _snapshot(app_client.client, project_id, "v1")

        response = app_client.client.get(DIFF.format(base["id"]))

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"

    def test_versions_of_different_projects_cannot_be_compared(self, app_client):
        with app_client.factory() as db:
            mine, other = _projects(db, "本系统", "对方系统")
        base = _snapshot(app_client.client, mine, "v1")
        target = _snapshot(app_client.client, other, "v1")

        response = app_client.client.get(DIFF.format(base["id"]), params={"target_id": target["id"]})

        assert response.status_code == 400
        assert response.json() == {"detail": "两个版本不属于同一项目，无法对比"}

    def test_nothing_changed_between_two_versions_is_an_empty_diff(self, app_client):
        with app_client.factory() as db:
            project_id = _rich_project(db)
        base = _snapshot(app_client.client, project_id, "v1")
        target = _snapshot(app_client.client, project_id, "v2")

        body = app_client.client.get(DIFF.format(base["id"]), params={"target_id": target["id"]}).json()

        assert body["diff"] == {"api_groups": EMPTY_DIFF, "case_groups": EMPTY_DIFF,
                                "apis": EMPTY_DIFF, "cases": EMPTY_DIFF}
        assert (body["base"]["id"], body["target"]["id"]) == (base["id"], target["id"])

    def test_reports_added_removed_and_modified_per_resource(self, app_client):
        with app_client.factory() as db:
            (project_id,) = _projects(db, "订单系统")
            project = db.get(models.Project, project_id)
            api = _api(db, project, "order_create", description="旧描述")
            case = _case(db, project, "下单链路", node_api=api)
            api_id, case_id = api.id, case.id
            db.commit()
        base = _snapshot(app_client.client, project_id, "v1")
        with app_client.factory() as db:  # 快照之后：改了接口、加了接口、删了用例、加了用例
            project = db.get(models.Project, project_id)
            db.get(models.ApiDefinition, api_id).description = "新描述"
            _api(db, project, "order_cancel")
            db.delete(db.get(models.TestCase, case_id))
            _case(db, project, "退款链路")
            db.commit()
        target = _snapshot(app_client.client, project_id, "v2")

        response = app_client.client.get(DIFF.format(base["id"]), params={"target_id": target["id"]})

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["base"]["version_no"], body["target"]["version_no"]) == (1, 2)
        assert (body["base"]["created_by_name"], body["target"]["created_by_name"]) == ("测试员", "测试员")
        assert [api["code"] for api in body["base"]["snapshot"]["apis"]] == ["order_create"]  # 两边都带完整快照
        diff = body["diff"]
        assert sorted(diff) == ["api_groups", "apis", "case_groups", "cases"]
        assert (diff["api_groups"], diff["case_groups"]) == (EMPTY_DIFF, EMPTY_DIFF)
        assert [a["key"] for a in diff["apis"]["added"]] == ["order_cancel"]
        assert [m["key"] for m in diff["apis"]["modified"]] == ["order_create"]
        modified = diff["apis"]["modified"][0]
        assert (modified["base"]["description"], modified["target"]["description"]) == ("旧描述", "新描述")
        assert diff["apis"]["removed"] == []
        assert [a["key"] for a in diff["cases"]["added"]] == ["退款链路"]
        assert [r["key"] for r in diff["cases"]["removed"]] == ["下单链路"]
        assert diff["cases"]["modified"] == []


class TestRollback:
    """回滚是原地恢复：还在的接口 / 用例就地改回快照的内容、id 不变（规则本身在
    tests/test_rollback_restore.py、tests/test_rollback_safety.py 里逐条验证）。这里看路由这一层：
    回话、三种拒绝、失败时整笔撤销。"""

    def test_unknown_version_is_404(self, app_client, reloaded):
        response = app_client.client.post(ROLLBACK.format(999))

        assert response.status_code == 404
        assert response.json() == {"detail": "版本不存在"}
        assert reloaded == []

    def test_restores_the_snapshot_after_taking_a_safety_copy(self, app_client, reloaded):
        with app_client.factory() as db:
            project_id = _rich_project(db)
        base = _snapshot(app_client.client, project_id, "v1", "首个版本")
        with app_client.factory() as db:  # 快照之后：原有内容全删了，另建了一个用例和一个接口
            project = db.get(models.Project, project_id)
            _clear_project_content(db)
            # SQLite 会复用删掉的最大行号：先在别的项目放两行占位的，新加的行才拿得到新的 id
            # （MySQL 的自增本来就不复用）。否则新加的行会和快照里的行撞上同一个 id，被当成「改了名的同一个」
            other = models.Project(name="别的项目")
            db.add(other)
            db.flush()
            _api(db, other, "spacer_api")
            db.add(models.TestCase(project_id=other.id, name="占位的用例", dag_config={"nodes": [], "edges": []}))
            db.flush()
            _case(db, project, "版本之后新增的用例")
            _api(db, project, "refund_create")
            db.commit()

        response = app_client.client.post(ROLLBACK.format(base["id"]))

        assert response.status_code == 200, response.text
        summary = "恢复 1 个接口、1 个用例；移除了版本之后新增的 1 个接口、1 个用例"
        assert response.json() == {"message": f"已回滚到 v1：{summary}"}
        with app_client.factory() as db:
            assert [(a.code, a.name) for a in db.query(models.ApiDefinition).filter_by(project_id=project_id)] == [
                ("order_create", "下单")]
            assert [f.key for f in db.query(models.ApiField)] == ["bl_no"]
            assert [t.name for t in db.query(models.ApiContractTemplate)] == ["精简"]
            assert [g.name for g in db.query(models.ApiGroup)] == ["订单组"]
            assert [g.name for g in db.query(models.CaseGroup)] == ["冒烟组"]
            assert [c.name for c in db.query(models.TestCase).filter_by(project_id=project_id)] == ["下单链路"]
            restored_api = db.query(models.ApiDefinition).filter_by(code="order_create").one()
            assert db.query(models.CaseNodeConfig).one().api_id == restored_api.id
            # 回滚前自动留痕：把回滚前的状态（含快照之后新增的内容）存成一个新版本
            versions = db.query(models.ProjectVersion).order_by(models.ProjectVersion.version_no).all()
            assert [(v.version_no, v.name, v.description, v.created_by) for v in versions] == [
                (1, "v1", "首个版本", app_client.user.id),
                (2, "回滚前自动快照 v1", "回滚到 v1 前的自动留痕", app_client.user.id)]
            safety = versions[1].snapshot
            assert ([c["name"] for c in safety["cases"]], [a["code"] for a in safety["apis"]]) == (
                ["版本之后新增的用例"], ["refund_create"])
        assert reloaded == []  # 没有定时任务被删：不重载调度器（重载会让全系统的间隔计时重新开始）
        assert _op_logs(app_client, "rollback", "project") == [(project_id, f"回滚到 v1：{summary}", "tester")]

    def test_the_scheduler_is_reloaded_when_a_schedule_was_removed(self, app_client, reloaded):
        """版本之后新增的用例带着定时任务：回滚移除它时任务一起删了，路由让调度器整体重载一次
        （否则那个 job 每次触发都空转）"""
        with app_client.factory() as db:
            (project_id,) = _projects(db, "订单系统")
            project = db.get(models.Project, project_id)
            api = _api(db, project, "order_create")
            _case(db, project, "下单链路", node_api=api)
            db.commit()
        base = _snapshot(app_client.client, project_id, "v1")
        with app_client.factory() as db:
            env = models.Environment(project_id=project_id, name="test", base_url="http://sut")
            db.add(env)
            db.flush()
            extra = _case(db, db.get(models.Project, project_id), "后来加的用例")
            db.add(models.TestSchedule(case_id=extra.id, env_id=env.id, schedule_type="interval",
                                       interval_minutes=5))
            db.commit()

        response = app_client.client.post(ROLLBACK.format(base["id"]))

        assert response.status_code == 200, response.text
        assert response.json() == {
            "message": "已回滚到 v1：恢复 1 个接口、1 个用例；移除了版本之后新增的 1 个用例"}
        with app_client.factory() as db:
            assert db.query(models.TestSchedule).count() == 0
        assert reloaded == [1]

    def test_a_project_whose_api_is_bound_by_another_projects_case_can_roll_back(self, app_client, reloaded):
        """本项目的接口被别的项目的用例节点绑着（跨系统编排）：照样回滚，接口原地恢复、id 不变，
        对方的节点不受影响（此前不管在不在版本里都整笔拒绝）。回话里说明对方下次执行就用回滚后的定义"""
        with app_client.factory() as db:
            home, other = _projects(db, "本系统", "对方系统")
            api = _api(db, db.get(models.Project, home), "order_create", description="版本里的描述")
            _case(db, db.get(models.Project, home), "本系统用例", node_api=api)
            db.commit()
            api_id = api.id
        base = _snapshot(app_client.client, home, "v1")
        with app_client.factory() as db:
            db.get(models.ApiDefinition, api_id).description = "版本之后改的"
            _case(db, db.get(models.Project, other), "外部用例", node_api=db.get(models.ApiDefinition, api_id))
            db.commit()

        response = app_client.client.post(ROLLBACK.format(base["id"]))

        assert response.status_code == 200, response.text
        assert response.json() == {
            "message": "已回滚到 v1：恢复 1 个接口、1 个用例；"
                       "其中 1 个接口被别的项目的用例绑着，对方下次执行即用回滚后的定义"}
        with app_client.factory() as db:
            api = db.get(models.ApiDefinition, api_id)
            assert (api.id, api.description) == (api_id, "版本里的描述")
            assert sorted(c.name for c in db.query(models.TestCase)) == ["外部用例", "本系统用例"]
            assert {n.api_id for n in db.query(models.CaseNodeConfig)} == {api_id}  # 两边的节点都还绑着它
        assert reloaded == []

    def test_a_template_bound_by_another_projects_case_is_restored_in_place(self, app_client, reloaded):
        with app_client.factory() as db:
            home, other = _projects(db, "本系统", "对方系统")
            api = _api(db, db.get(models.Project, home), "order_create")
            template = models.ApiContractTemplate(api_id=api.id, name="精简", field_keys=["bl_no"])
            db.add(template)
            db.commit()
            template_id = template.id
        base = _snapshot(app_client.client, home, "v1")
        with app_client.factory() as db:
            db.get(models.ApiContractTemplate, template_id).field_keys = ["bl_no", "amount"]
            foreign = _case(db, db.get(models.Project, other), "外部用例")
            _node(db, foreign.id).contract_template_id = template_id
            db.commit()
            foreign_id = foreign.id

        response = app_client.client.post(ROLLBACK.format(base["id"]))

        assert response.status_code == 200, response.text
        assert response.json()["message"] == (
            "已回滚到 v1：恢复 1 个接口、0 个用例；其中 1 个契约模板被别的项目的用例绑着，"
            "对方下次执行即用回滚后的定义")
        with app_client.factory() as db:
            template = db.get(models.ApiContractTemplate, template_id)
            assert (template.id, template.field_keys) == (template_id, ["bl_no"])
            assert _node(db, foreign_id).contract_template_id == template_id

    def test_still_refused_when_a_bound_api_is_not_in_the_version(self, app_client, reloaded):
        """对方绑着的接口是版本之后才加的：回滚要删掉它，对方的节点会失效——仍然拒绝，什么都不动"""
        with app_client.factory() as db:
            home, other = _projects(db, "本系统", "对方系统")
            _api(db, db.get(models.Project, home), "kept_api")
            db.commit()
        base = _snapshot(app_client.client, home, "v1")
        with app_client.factory() as db:
            added = _api(db, db.get(models.Project, home), "added_api")
            db.commit()
            added_id = added.id
        with app_client.factory() as db:
            _case(db, db.get(models.Project, other), "外部用例", node_api=db.get(models.ApiDefinition, added_id))
            db.commit()

        response = app_client.client.post(ROLLBACK.format(base["id"]))

        assert response.status_code == 409
        detail = response.json()["detail"]
        assert "外部用例" in detail and "added_api" in detail  # 点名是哪个接口、哪个用例在绑
        with app_client.factory() as db:
            assert sorted(a.code for a in db.query(models.ApiDefinition)) == ["added_api", "kept_api"]
            assert _version_rows(app_client) == [(home, 1, "v1")]  # 被拒不留「回滚前自动快照」
        assert reloaded == []
        assert _op_logs(app_client, "rollback", "project") == []

    def test_execution_history_stays_with_its_case(self, app_client, reloaded):
        with app_client.factory() as db:
            (project_id,) = _projects(db, "订单系统")
            project = db.get(models.Project, project_id)
            api = _api(db, project, "order_create")
            case = _case(db, project, "下单链路", node_api=api)
            record = models.ExecutionRecord(case_id=case.id, status="success")
            db.add(record)
            db.flush()
            db.add(models.StepRecord(execution_id=record.id, node_id="n1", request_headers={},
                                     request_body={}, response_body={}, pre_process=[], post_extract=[],
                                     extracted_vars={}))
            db.commit()
            case_id, record_id = case.id, record.id
        base = _snapshot(app_client.client, project_id, "v1")
        with app_client.factory() as db:
            (other,) = _projects(db, "别的项目")                         # 占位：行号比上面几行大
            spacer = _api(db, db.get(models.Project, other), "spacer_api")
            _case(db, db.get(models.Project, other), "占位的用例", node_api=spacer)
            db.commit()

        response = app_client.client.post(ROLLBACK.format(base["id"]))

        assert response.status_code == 200, response.text
        with app_client.factory() as db:
            # 用例是原来那一行（id 没换），执行记录和步骤原地没动
            assert db.get(models.TestCase, case_id).name == "下单链路"
            stored = db.get(models.ExecutionRecord, record_id)
            assert (stored.case_id, stored.status, len(stored.steps)) == (case_id, "success", 1)

    def test_nodes_pointing_at_another_projects_api_do_not_block_the_rollback(self, app_client, reloaded):
        """反过来：本项目的用例节点绑了对方接口——对方接口不被重建，绑定原样保留"""
        with app_client.factory() as db:
            home, other = _projects(db, "本系统", "对方系统")
            foreign_api = _api(db, db.get(models.Project, other), "fx_rate")
            _case(db, db.get(models.Project, home), "跨系统链路", node_api=foreign_api)
            db.commit()
            foreign_api_id = foreign_api.id
        base = _snapshot(app_client.client, home, "v1")

        response = app_client.client.post(ROLLBACK.format(base["id"]))

        assert response.status_code == 200, response.text
        assert response.json() == {"message": "已回滚到 v1：恢复 0 个接口、1 个用例"}
        with app_client.factory() as db:
            assert db.query(models.CaseNodeConfig).one().api_id == foreign_api_id
            assert db.get(models.ApiDefinition, foreign_api_id) is not None
        assert reloaded == []

    @pytest.mark.parametrize("status", ["running", "queued"])
    def test_refused_while_an_execution_has_not_finished(self, app_client, reloaded, status):
        """回滚会改动这些用例：还有执行没结束就拒绝（和删除拦截同一个口径），什么都不动"""
        with app_client.factory() as db:
            (project_id,) = _projects(db, "订单系统")
            project = db.get(models.Project, project_id)
            api = _api(db, project, "order_create")
            case = _case(db, project, "下单链路", node_api=api)
            db.commit()
            case_id = case.id
        base = _snapshot(app_client.client, project_id, "v1")
        with app_client.factory() as db:
            db.query(models.ApiDefinition).one().description = "版本之后改的"
            db.add(models.ExecutionRecord(case_id=case_id, status=status))
            db.commit()

        response = app_client.client.post(ROLLBACK.format(base["id"]))

        assert response.status_code == 409
        assert "还没结束" in response.json()["detail"] and "下单链路" in response.json()["detail"]
        with app_client.factory() as db:
            assert db.query(models.ApiDefinition).one().description == "版本之后改的"    # 没动
            assert _version_rows(app_client) == [(project_id, 1, "v1")]
        assert reloaded == []

    def test_a_code_taken_by_another_project_is_refused_before_anything_changes(self, app_client, reloaded):
        """快照之后本项目的接口删了，编码被别的项目占用（编码全局唯一）：恢复不出这个接口。
        此前是重建时撞唯一约束，回 500，还留下一个「回滚前自动快照」"""
        with app_client.factory() as db:
            home, other = _projects(db, "本系统", "对方系统")
            api = _api(db, db.get(models.Project, home), "order_create")
            db.commit()
            api_id = api.id
        base = _snapshot(app_client.client, home, "v1")
        with app_client.factory() as db:  # 快照之后：本项目的接口删了，对方建了一个同编码的
            db.query(models.ApiDefinition).filter(models.ApiDefinition.id == api_id).delete()
            _api(db, db.get(models.Project, other), "order_create")
            db.commit()

        response = app_client.client.post(ROLLBACK.format(base["id"]))

        assert response.status_code == 409
        assert "order_create" in response.json()["detail"] and "别的项目" in response.json()["detail"]
        with app_client.factory() as db:
            assert [(a.code, a.project_id) for a in db.query(models.ApiDefinition)] == [("order_create", other)]
            assert _version_rows(app_client) == [(home, 1, "v1")]
        assert reloaded == []

    def test_a_failure_during_the_restore_is_a_500_and_leaves_everything_as_it_was(
            self, app_client, reloaded, capsys, caplog, monkeypatch):
        """恢复做到一半出错（这里让「移除版本之后新增的用例」那一步当场抛错）：整笔回滚撤销，
        接口和用例还是回滚前的样子，版本列表里也没有多出「回滚前自动快照」（RISK_BACKLOG DATA-14）"""
        with app_client.factory() as db:
            (project_id,) = _projects(db, "本系统")
            project = db.get(models.Project, project_id)
            api = _api(db, project, "order_create")
            _case(db, project, "下单链路", node_api=api)
            db.commit()
            api_id = api.id
        base = _snapshot(app_client.client, project_id, "v1")
        with app_client.factory() as db:
            _case(db, db.get(models.Project, project_id), "版本之后新增的用例")
            db.get(models.ApiDefinition, api_id).description = "版本之后改的"
            db.commit()

        def blow_up(*_args, **_kwargs):
            raise RuntimeError("磁盘满了")

        monkeypatch.setattr(crud_versions, "_remove_cases", blow_up)
        response = app_client.client.post(ROLLBACK.format(base["id"]))

        assert response.status_code == 500
        body = response.json()
        assert body["code"] == "rollback_failed" and body["detail"].startswith("回滚失败")
        # 数据库的原始报错不回给前端，堆栈不打到标准输出：细节只进服务端日志，靠请求 ID 对上
        assert response.headers["x-request-id"]
        assert "磁盘满了" not in response.text and "RuntimeError" not in response.text
        printed = capsys.readouterr()
        assert "Traceback" not in printed.out + printed.err
        assert any("回滚到 v1 失败" in record.getMessage() for record in caplog.records)
        with app_client.factory() as db:
            assert sorted(c.name for c in db.query(models.TestCase)) == ["下单链路", "版本之后新增的用例"]
            assert db.get(models.ApiDefinition, api_id).description == "版本之后改的"
            assert [v.name for v in db.query(models.ProjectVersion).order_by(models.ProjectVersion.id)] == ["v1"]
        assert reloaded == []
        assert _op_logs(app_client, "rollback", "project") == []

    def test_a_real_database_error_halfway_through_is_a_500_without_the_raw_message(
            self, app_client, reloaded, monkeypatch):
        """真的撞了外键（检查过了之后别的项目才绑上要删的接口，删的时候撞上）：整笔撤销，回 500
        通用文案——数据库的原文和 SQL 不外泄"""
        with app_client.factory() as db:
            home, other = _projects(db, "本系统", "对方系统")
            _api(db, db.get(models.Project, home), "kept_api")
            db.commit()
        base = _snapshot(app_client.client, home, "v1")
        with app_client.factory() as db:
            late = _api(db, db.get(models.Project, home), "late_api")
            db.commit()
            late_id = late.id
        restore = crud_versions._restore_cases

        def racing(*args, **kwargs):
            restore(*args, **kwargs)                               # 检查已经过了、还没开始删
            session = args[0]
            _case(session, session.get(models.Project, other), "外部用例",
                  node_api=session.get(models.ApiDefinition, late_id))
            session.flush()

        monkeypatch.setattr(crud_versions, "_restore_cases", racing)
        response = app_client.client.post(ROLLBACK.format(base["id"]))

        assert response.status_code == 500
        body = response.json()
        assert body["code"] == "rollback_failed" and body["detail"].startswith("回滚失败")
        assert response.headers["x-request-id"]
        for leak in ("FOREIGN KEY", "IntegrityError", "DELETE", "late_api"):
            assert leak not in response.text
        with app_client.factory() as db:
            assert sorted(a.code for a in db.query(models.ApiDefinition)) == ["kept_api", "late_api"]
            assert db.query(models.TestCase).count() == 0        # 对方那条在同一笔事务里，一起撤销
            assert _version_rows(app_client) == [(home, 1, "v1")]
        assert reloaded == []
        assert _op_logs(app_client, "rollback", "project") == []


class TestDeleteVersion:
    def test_unknown_version_is_404(self, app_client):
        response = app_client.client.delete(DETAIL.format(999))

        assert response.status_code == 404
        assert response.json() == {"detail": "版本不存在"}

    def test_deletes_only_that_version_and_logs_it(self, app_client):
        with app_client.factory() as db:
            mine, other = _projects(db, "订单系统", "对方系统")
        client = app_client.client
        v1 = _snapshot(client, mine, "v1")
        v2 = _snapshot(client, mine, "v2")
        foreign = _snapshot(client, other, "别的项目的版本")

        response = client.delete(DETAIL.format(v2["id"]))

        assert response.status_code == 200
        assert response.json() == {"message": "已删除"}
        assert _version_rows(app_client) == [(mine, 1, "v1"), (other, 1, "别的项目的版本")]
        assert [v["id"] for v in client.get(VERSIONS.format(mine)).json()] == [v1["id"]]
        assert client.get(DETAIL.format(foreign["id"])).status_code == 200
        assert _op_logs(app_client, "delete", "project_version") == [(v2["id"], "v2", "tester")]

    def test_the_last_version_of_a_project_can_be_deleted(self, app_client):
        with app_client.factory() as db:
            project_id = _projects(db, "订单系统")[0]
        only = _snapshot(app_client.client, project_id, "v1")

        response = app_client.client.delete(DETAIL.format(only["id"]))

        assert response.status_code == 200
        assert app_client.client.get(VERSIONS.format(project_id)).json() == []

    def test_requires_login(self, app_client):
        app_client.app.dependency_overrides.pop(app_client.get_current_user)

        assert app_client.client.get(VERSIONS.format(1)).status_code == 401
