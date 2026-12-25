"""执行方案路由（routers/plans.py）：方案的增删改查、成员整体替换、一键执行与内嵌定时。

真实的 app.main:app 跑在一次性 SQLite 库上（conftest 的 app_client），走完整的请求栈；
方案、用例、数据集用 app_client.factory 以真实模型直接落库。

只替换会跑进后台的部分：
- 一键执行在「提交线程池」处截断：execution_launcher.submit_batch_execution 换成记录器，
  执行记录照常真实落库为排队中（queued），但没有任何线程去执行；run_plan 收尾起的通知看门狗线程同样不起；
  「提交失败」的分支用一提交就报错的线程池替身；
- 调度器在测试里没有启动：scheduler_service.upsert_plan_job / remove_plan_job 换成记录器，
  用来断言「哪些改动会同步定时 job」。
"""
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from app import models
from app.runtime import execution as runner
from app.services import execution_launcher as launcher
from app.services import plan_executor
from app.services import scheduler as scheduler_module
from app.services.scheduler import scheduler_service

PLANS = "/api/plans"
ROW = {"nodes": {"n1": {"params": {"bl_no": "BL001"}}}}


@pytest.fixture(autouse=True)
def _stand_in_user_exists_in_the_database(app_client):
    """app_client 把每个请求当作已登录的 tester，但库里没有这个用户行：
    审计名（created_by_name 等）靠查用户表回填，这里补上这一行，回填才有东西可查。"""
    with app_client.factory() as db:
        db.add(models.User(id=app_client.user.id, username=app_client.user.username,
                           name=app_client.user.name, role=app_client.user.role, password_hash="x"))
        db.commit()


@pytest.fixture()
def launches(monkeypatch):
    """执行的最后一环换成记录器：记录照常真实落库为排队中，但不起任何线程、不起通知看门狗"""
    calls = []
    monkeypatch.setattr(launcher, "submit_batch_execution",
                        lambda specs, concurrency=4: calls.append([list(specs), concurrency]))
    monkeypatch.setattr(plan_executor, "_spawn_plan_notify_watcher", lambda *args: None)
    return calls


@pytest.fixture()
def scheduler_calls(monkeypatch):
    """调度器未启动：把方案定时的两个同步入口换成记录器（路由里引用的正是这个单例）"""
    calls = SimpleNamespace(upserted=[], removed=[])
    monkeypatch.setattr(scheduler_service, "upsert_plan_job", lambda plan: calls.upserted.append(plan.id))
    monkeypatch.setattr(scheduler_service, "remove_plan_job", lambda plan_id: calls.removed.append(plan_id))
    return calls


def _project_with_env(db, name="订单系统"):
    project = models.Project(name=name)
    db.add(project)
    db.flush()
    env = models.Environment(project_id=project.id, name="test", base_url="http://sut")
    db.add(env)
    db.flush()
    return project, env


def _case(db, env, name, *, bind_env=True):
    case = models.TestCase(project_id=env.project_id, name=name,
                           env_id=env.id if bind_env else None,
                           dag_config={"nodes": [], "edges": []})
    db.add(case)
    db.flush()
    return case


def _dataset(db, case, name, *, bound=True, rows=1):
    ds = models.DataSet(project_id=case.project_id, case_id=case.id, name=name, bound=bound)
    db.add(ds)
    db.flush()
    for i in range(rows):
        db.add(models.DataSetRow(dataset_id=ds.id, row_index=i + 1, data=ROW))
    db.flush()
    return ds


def _plan(db, name="夜间方案", *, project_id=None, concurrency=4, items=()):
    """items: [(case, dataset_ids | None, run_count), ...]，顺序即成员顺序"""
    plan = models.ExecutionPlan(project_id=project_id, name=name, concurrency=concurrency)
    db.add(plan)
    db.flush()
    for order, (case, dataset_ids, run_count) in enumerate(items):
        db.add(models.ExecutionPlanItem(plan_id=plan.id, case_id=case.id, dataset_ids=dataset_ids,
                                        run_count=run_count, sort_order=order))
    db.commit()
    return plan


def _create_plan(client, name, **extra):
    response = client.post(PLANS, json={"name": name, **extra})
    assert response.status_code == 200, response.text
    return response.json()["id"]


def _replace_items(client, plan_id, items):
    return client.put(f"{PLANS}/{plan_id}/items", json={"items": items})


def _detail(client, plan_id):
    return client.get(f"{PLANS}/{plan_id}").json()


def _records(app_client):
    with app_client.factory() as db:
        return [(r.id, r.case_id, r.dataset_id, r.status, r.plan_id)
                for r in db.query(models.ExecutionRecord).order_by(models.ExecutionRecord.id).all()]


def _op_logs(app_client, action, target_type="plan"):
    """操作日志（按时间顺序）：(action, target_id, target_name, username)"""
    with app_client.factory() as db:
        rows = (db.query(models.OperationLog)
                .filter(models.OperationLog.action == action,
                        models.OperationLog.target_type == target_type)
                .order_by(models.OperationLog.id).all())
        return [(row.action, row.target_id, row.target_name, row.username) for row in rows]


@pytest.fixture()
def seeded(app_client):
    """两个项目；「订单系统」带环境和两个用例：提单用例绑 2 套数据集、融资用例绑 1 套（各有一行数据）"""
    with app_client.factory() as db:
        project, env = _project_with_env(db)
        other = models.Project(name="对方系统")
        db.add(other)
        db.flush()
        a = _case(db, env, "提单用例")
        a_datasets = [_dataset(db, a, "提单-主数据"), _dataset(db, a, "提单-备用数据")]
        b = _case(db, env, "融资用例")
        b_dataset = _dataset(db, b, "融资-数据")
        db.commit()
        return SimpleNamespace(project_id=project.id, other_project_id=other.id, env_id=env.id,
                               a_id=a.id, b_id=b.id,
                               a_dataset_ids=[d.id for d in a_datasets], b_dataset_id=b_dataset.id)


class TestListPlans:
    def test_empty_list(self, app_client):
        response = app_client.client.get(PLANS)

        assert response.status_code == 200
        assert response.json() == []

    def test_env_names_aggregate_member_case_environments(self, app_client):
        """列表聚合 env_names：成员用例绑定环境的去重名称（环境跟用例走，方案本身不存环境）"""
        with app_client.factory() as db:
            project, env1 = _project_with_env(db, "订单系统")
            env2 = models.Environment(project_id=project.id, name="库存系统", base_url="http://sut2")
            db.add(env2)
            db.flush()
            c1 = _case(db, env1, "用例-订单")
            c2 = _case(db, env2, "用例-库存")
            c3 = _case(db, env1, "用例-未绑环境", bind_env=False)
            _plan(db, "跨环境方案", items=[(c1, None, 1), (c2, None, 1), (c3, None, 1)])
            _plan(db, "无成员方案")
            db.commit()

        rows = app_client.client.get(PLANS).json()
        by_name = {r["name"]: r for r in rows}

        assert by_name["跨环境方案"]["env_names"] == ["test", "库存系统"]  # 去重；未绑环境不贡献
        assert by_name["无成员方案"]["env_names"] == []

    def test_newest_first_with_member_count_and_creator_name(self, app_client, seeded):
        client = app_client.client
        first = _create_plan(client, "夜间回归")
        assert _replace_items(client, first, [
            {"case_id": seeded.a_id}, {"case_id": seeded.b_id, "run_count": 2}]).status_code == 200
        second = _create_plan(client, "冒烟")

        body = client.get(PLANS).json()

        assert [p["id"] for p in body] == [second, first]  # 新 → 旧
        assert [p["item_count"] for p in body] == [0, 2]
        assert [(p["created_by"], p["created_by_name"]) for p in body] == [(1, "测试员")] * 2
        assert "items" not in body[0]  # 列表不带成员明细

    def test_project_filter_returns_only_that_projects_plans(self, app_client, seeded):
        client = app_client.client
        mine = _create_plan(client, "订单系统方案", project_id=seeded.project_id)
        _create_plan(client, "全局方案")  # 不归属任何项目
        _create_plan(client, "别的项目方案", project_id=seeded.other_project_id)

        body = client.get(PLANS, params={"project_id": seeded.project_id}).json()

        assert [p["id"] for p in body] == [mine]
        assert client.get(PLANS, params={"project_id": 9999}).json() == []


class TestCreatePlan:
    def test_creates_a_plan_with_audit_fields_and_logs_the_operation(self, app_client, seeded):
        response = app_client.client.post(PLANS, json={
            "name": "  夜间回归  ", "description": "每晚跑一遍", "concurrency": 8,
            "project_id": seeded.project_id})

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["name"], body["description"], body["concurrency"]) == ("夜间回归", "每晚跑一遍", 8)
        assert (body["project_id"], body["created_by"], body["updated_by"]) == (
            seeded.project_id, app_client.user.id, app_client.user.id)
        assert (body["created_by_name"], body["updated_by_name"]) == ("测试员", "测试员")
        assert body["enabled"] is True and body["schedule_type"] is None and body["schedule_enabled"] is True
        assert body["items"] == [] and body["item_count"] == 0

        with app_client.factory() as db:
            plan = db.query(models.ExecutionPlan).one()
            assert (plan.name, plan.concurrency, plan.created_by, plan.updated_by) == (
                "夜间回归", 8, app_client.user.id, app_client.user.id)
            assert plan.items == []
        assert _op_logs(app_client, "create") == [("create", body["id"], "夜间回归", "tester")]

    def test_a_plan_need_not_belong_to_a_project(self, app_client):
        body = app_client.client.post(PLANS, json={"name": "全局方案"}).json()

        assert (body["project_id"], body["concurrency"]) == (None, 4)

    @pytest.mark.parametrize("name", ["", "   ", "\t\n"])
    def test_blank_name_is_rejected(self, app_client, name):
        response = app_client.client.post(PLANS, json={"name": name})

        assert response.status_code == 400
        assert response.json() == {"detail": "方案名称不能为空"}
        with app_client.factory() as db:
            assert db.query(models.ExecutionPlan).count() == 0
        assert _op_logs(app_client, "create") == []

    @pytest.mark.parametrize("concurrency", [0, -1, 17, 100])
    def test_concurrency_outside_one_to_sixteen_is_rejected(self, app_client, concurrency):
        response = app_client.client.post(PLANS, json={"name": "x", "concurrency": concurrency})

        assert response.status_code == 400
        assert response.json() == {"detail": "并发数须在 1~16 之间"}

    @pytest.mark.parametrize("concurrency", [1, 16])
    def test_concurrency_boundaries_are_accepted(self, app_client, concurrency):
        body = app_client.client.post(PLANS, json={"name": "x", "concurrency": concurrency}).json()

        assert body["concurrency"] == concurrency

    def test_unknown_project_is_rejected(self, app_client):
        response = app_client.client.post(PLANS, json={"name": "x", "project_id": 999})

        assert response.status_code == 404
        assert response.json() == {"detail": "项目不存在"}

    def test_missing_name_is_a_validation_error(self, app_client):
        response = app_client.client.post(PLANS, json={"description": "没有名字"})

        assert response.status_code == 422
        assert response.json() == {"code": "validation_error", "detail": "name: Field required"}

    def test_any_logged_in_member_can_manage_plans(self, app_client):
        """方案与用例同口径：登录即可管理，不限管理员"""
        app_client.app.dependency_overrides[app_client.get_current_user] = lambda: models.User(
            id=2, username="member", name="成员", role="member")

        body = app_client.client.post(PLANS, json={"name": "成员建的方案"}).json()

        assert (body["created_by"], body["created_by_name"]) == (2, None)  # 库里没有 2 号用户行


class TestGetPlan:
    def test_unknown_plan_is_404(self, app_client):
        response = app_client.client.get(f"{PLANS}/999")

        assert response.status_code == 404
        assert response.json() == {"detail": "执行方案不存在"}

    def test_detail_lists_members_in_order_with_live_names(self, app_client):
        with app_client.factory() as db:
            _project, env = _project_with_env(db)
            a = _case(db, env, "提单用例")
            ds1 = _dataset(db, a, "提单-主数据")
            ds2 = _dataset(db, a, "提单-备用数据")
            b = _case(db, env, "融资用例")  # 未选数据集：沿用自身绑定
            ds3 = _dataset(db, b, "融资-数据")
            plan = _plan(db, "夜间方案", items=[(b, None, 1), (a, [ds2.id, ds1.id], 3)])
            ids = dict(plan=plan.id, a=a.id, b=b.id, ds1=ds1.id, ds2=ds2.id, ds3=ds3.id)

        body = _detail(app_client.client, ids["plan"])

        assert (body["name"], body["item_count"]) == ("夜间方案", 2)
        first, second = body["items"]
        assert (first["case_id"], first["case_name"], first["sort_order"], first["run_count"]) == (
            ids["b"], "融资用例", 0, 1)
        # 未选数据集：dataset_names 为空，case_dataset_ids 回传用例自身绑定供前端标记
        assert first["dataset_ids"] is None and first["dataset_names"] is None
        assert first["case_dataset_ids"] == [ids["ds3"]]
        assert (second["case_id"], second["case_name"], second["sort_order"], second["run_count"]) == (
            ids["a"], "提单用例", 1, 3)
        assert second["dataset_ids"] == [ids["ds2"], ids["ds1"]]
        assert second["dataset_names"] == ["提单-备用数据", "提单-主数据"]
        assert (second["case_missing"], second["dataset_missing"]) == (False, False)

    def test_member_whose_selected_dataset_was_deleted_is_flagged(self, app_client):
        """dataset_ids 是纯引用、无外键：数据集删了成员行还在——详情不炸，标红交前端"""
        with app_client.factory() as db:
            _project, env = _project_with_env(db)
            case = _case(db, env, "提单用例")
            ds = _dataset(db, case, "提单-数据")
            plan = _plan(db, items=[(case, [ds.id], 1)])
            plan_id, ds_id = plan.id, ds.id
            db.delete(ds)
            db.commit()

        item = _detail(app_client.client, plan_id)["items"][0]

        assert item["dataset_names"] == [f"# {ds_id}"]
        assert item["dataset_missing"] is True and item["case_missing"] is False

    def test_member_whose_case_row_is_gone_is_flagged_instead_of_breaking_the_detail(self, app_client):
        """成员行指向的用例已不在库里。正常情况下外键级联会连带删掉成员行，这里模拟没级联的库。"""
        with app_client.factory() as db:
            _project, env = _project_with_env(db)
            case = _case(db, env, "提单用例")
            _dataset(db, case, "提单-数据")
            plan = _plan(db, items=[(case, None, 1)])
            plan_id, case_id = plan.id, case.id
        _delete_case_row_without_cascade(app_client.engine, case_id)

        item = _detail(app_client.client, plan_id)["items"][0]

        assert (item["case_name"], item["case_missing"], item["case_dataset_ids"]) == (f"# {case_id}", True, [])

    def test_requires_login(self, app_client):
        app_client.app.dependency_overrides.pop(app_client.get_current_user)

        assert app_client.client.get(PLANS).status_code == 401


def _delete_case_row_without_cascade(engine, case_id: int) -> None:
    """绕开外键级联删掉用例行。测试库的外键约束开着，而 SQLite 的 PRAGMA foreign_keys
    只能在事务外改，所以走原生连接。"""
    raw = engine.raw_connection()
    try:
        cursor = raw.cursor()
        cursor.execute("PRAGMA foreign_keys=OFF")
        cursor.execute("DELETE FROM test_cases WHERE id=?", (case_id,))
        cursor.execute("PRAGMA foreign_keys=ON")
        raw.commit()
    finally:
        raw.close()


class TestUpdatePlan:
    def test_unknown_plan_is_404(self, app_client):
        response = app_client.client.put(f"{PLANS}/999", json={"name": "x"})

        assert response.status_code == 404
        assert response.json() == {"detail": "执行方案不存在"}

    def test_updates_the_fields_that_were_sent_and_logs_the_change(self, app_client, scheduler_calls):
        plan_id = _create_plan(app_client.client, "旧名字", concurrency=4)

        response = app_client.client.put(f"{PLANS}/{plan_id}", json={
            "name": "  新名字  ", "description": "改了描述", "concurrency": 2, "enabled": False})

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["name"], body["description"], body["concurrency"], body["enabled"]) == (
            "新名字", "改了描述", 2, False)
        assert body["updated_by"] == app_client.user.id
        with app_client.factory() as db:
            plan = db.get(models.ExecutionPlan, plan_id)
            assert (plan.name, plan.description, plan.concurrency, plan.enabled, plan.updated_by) == (
                "新名字", "改了描述", 2, False, app_client.user.id)
        assert _op_logs(app_client, "update") == [("update", plan_id, "新名字", "tester")]
        assert scheduler_calls.upserted == []  # 没碰定时相关字段：不同步 job

    def test_fields_left_out_keep_their_values(self, app_client):
        plan_id = _create_plan(app_client.client, "保持不变", concurrency=6)

        body = app_client.client.put(f"{PLANS}/{plan_id}", json={"description": "只改描述"}).json()

        assert (body["name"], body["concurrency"], body["description"]) == ("保持不变", 6, "只改描述")

    def test_blank_name_is_rejected_and_nothing_changes(self, app_client):
        plan_id = _create_plan(app_client.client, "原名")

        response = app_client.client.put(f"{PLANS}/{plan_id}", json={"name": "   ", "concurrency": 9})

        assert response.status_code == 400
        assert response.json() == {"detail": "方案名称不能为空"}
        assert _detail(app_client.client, plan_id)["concurrency"] == 4  # 同一请求里的其它改动也不落库

    @pytest.mark.parametrize("concurrency", [0, 17])
    def test_concurrency_outside_one_to_sixteen_is_rejected(self, app_client, concurrency):
        plan_id = _create_plan(app_client.client, "原名")

        response = app_client.client.put(f"{PLANS}/{plan_id}", json={"concurrency": concurrency})

        assert response.status_code == 400
        assert response.json() == {"detail": "并发数须在 1~16 之间"}
        assert _detail(app_client.client, plan_id)["concurrency"] == 4

    def test_unknown_schedule_type_is_a_validation_error(self, app_client):
        plan_id = _create_plan(app_client.client, "原名")

        response = app_client.client.put(f"{PLANS}/{plan_id}", json={"schedule_type": "weekly"})

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"


class TestPlanSchedule:
    """内嵌定时的局部更新：合并后的最终配置整体校验，定时有变化就同步调度器 job"""

    def _set(self, app_client, plan_id, **payload):
        response = app_client.client.put(f"{PLANS}/{plan_id}", json=payload)
        assert response.status_code == 200, response.text
        return response.json()

    def test_interval_schedule_needs_minutes(self, app_client, scheduler_calls):
        plan_id = _create_plan(app_client.client, "定时方案")

        response = app_client.client.put(f"{PLANS}/{plan_id}", json={"schedule_type": "interval"})

        assert response.status_code == 400
        assert response.json() == {"detail": "间隔分钟数必须 ≥ 1"}
        assert scheduler_calls.upserted == []

    def test_interval_schedule_is_saved_and_synced(self, app_client, scheduler_calls):
        plan_id = _create_plan(app_client.client, "定时方案")

        body = self._set(app_client, plan_id, schedule_type="interval", schedule_interval_minutes=30)

        assert (body["schedule_type"], body["schedule_interval_minutes"], body["schedule_daily_time"]) == (
            "interval", 30, None)
        assert body["schedule_enabled"] is True and body["next_run_at"] is None  # 下次触发时间由调度器注册后回写
        assert scheduler_calls.upserted == [plan_id]

    def test_daily_schedule_needs_a_valid_time(self, app_client, scheduler_calls):
        plan_id = _create_plan(app_client.client, "定时方案")

        for payload in ({"schedule_type": "daily"}, {"schedule_type": "daily", "schedule_daily_time": "25:00"}):
            response = app_client.client.put(f"{PLANS}/{plan_id}", json=payload)
            assert response.status_code == 400
            assert response.json() == {"detail": "每日时刻格式应为 HH:MM（24小时制）"}
        assert scheduler_calls.upserted == []

    def test_switching_to_daily_keeps_only_the_daily_time(self, app_client, scheduler_calls):
        plan_id = _create_plan(app_client.client, "定时方案")
        self._set(app_client, plan_id, schedule_type="interval", schedule_interval_minutes=30)

        body = self._set(app_client, plan_id, schedule_type="daily", schedule_daily_time="08:30")

        assert (body["schedule_type"], body["schedule_interval_minutes"], body["schedule_daily_time"]) == (
            "daily", None, "08:30")  # 上一档的分钟数不残留
        assert scheduler_calls.upserted == [plan_id, plan_id]

    def test_switching_to_interval_keeps_only_the_minutes(self, app_client, scheduler_calls):
        plan_id = _create_plan(app_client.client, "定时方案")
        self._set(app_client, plan_id, schedule_type="daily", schedule_daily_time="08:30")

        body = self._set(app_client, plan_id, schedule_type="interval", schedule_interval_minutes=15)

        assert (body["schedule_type"], body["schedule_interval_minutes"], body["schedule_daily_time"]) == (
            "interval", 15, None)
        assert scheduler_calls.upserted == [plan_id, plan_id]

    def test_schedule_off_clears_every_schedule_field(self, app_client, scheduler_calls):
        plan_id = _create_plan(app_client.client, "定时方案")
        self._set(app_client, plan_id, schedule_type="daily", schedule_daily_time="08:30")

        body = self._set(app_client, plan_id, schedule_off=True)

        assert (body["schedule_type"], body["schedule_interval_minutes"], body["schedule_daily_time"],
                body["next_run_at"]) == (None, None, None, None)
        assert scheduler_calls.upserted == [plan_id, plan_id]  # 清除同样收敛到 upsert（真实实现里走移除分支）

    def test_schedule_switch_is_synced_on_its_own(self, app_client, scheduler_calls):
        plan_id = _create_plan(app_client.client, "定时方案")

        body = self._set(app_client, plan_id, schedule_enabled=False)

        assert body["schedule_enabled"] is False and body["schedule_type"] is None
        assert scheduler_calls.upserted == [plan_id]

    def test_master_switch_resyncs_only_plans_that_have_a_schedule(self, app_client, scheduler_calls):
        plain = _create_plan(app_client.client, "无定时")
        scheduled = _create_plan(app_client.client, "有定时")
        self._set(app_client, scheduled, schedule_type="interval", schedule_interval_minutes=30)

        assert self._set(app_client, plain, enabled=False)["enabled"] is False
        assert self._set(app_client, scheduled, enabled=False)["enabled"] is False

        assert scheduler_calls.upserted == [scheduled, scheduled]  # 配了定时的方案切总开关才同步

    def test_schedule_changes_need_the_scheduler(self, app_client, scheduler_calls, monkeypatch):
        """未安装 APScheduler 的部署：定时相关改动一律 503，且不落库；与定时无关的改动不受影响"""
        monkeypatch.setattr(scheduler_module, "APSCHEDULER_AVAILABLE", False)
        plan_id = _create_plan(app_client.client, "定时方案")

        response = app_client.client.put(f"{PLANS}/{plan_id}", json={
            "name": "顺便改名", "schedule_type": "interval", "schedule_interval_minutes": 30})

        assert response.status_code == 503
        assert response.json() == {"detail": "定时任务功能未启用：服务器未安装 APScheduler"}
        after = _detail(app_client.client, plan_id)
        assert (after["name"], after["schedule_type"]) == ("定时方案", None)
        assert self._set(app_client, plan_id, name="仍可改名")["name"] == "仍可改名"
        assert scheduler_calls.upserted == []


class TestReplaceItems:
    def test_unknown_plan_is_404(self, app_client):
        response = _replace_items(app_client.client, 999, [])

        assert response.status_code == 404
        assert response.json() == {"detail": "执行方案不存在"}

    def test_replaces_every_member_in_submission_order(self, app_client, seeded):
        client = app_client.client
        plan_id = _create_plan(client, "夜间方案")
        assert _replace_items(client, plan_id, [{"case_id": seeded.a_id}]).status_code == 200

        response = _replace_items(client, plan_id, [
            {"case_id": seeded.b_id, "sort_order": 9, "run_count": 2},
            {"case_id": seeded.a_id, "dataset_ids": seeded.a_dataset_ids, "run_count": 3, "sort_order": 0},
        ])

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["item_count"] == 2
        # sort_order 按提交序重排，载荷里的值不采信
        assert [(i["case_id"], i["sort_order"], i["run_count"]) for i in body["items"]] == [
            (seeded.b_id, 0, 2), (seeded.a_id, 1, 3)]
        assert body["items"][1]["dataset_names"] == ["提单-主数据", "提单-备用数据"]
        assert body["updated_by"] == app_client.user.id
        with app_client.factory() as db:
            rows = (db.query(models.ExecutionPlanItem)
                    .filter(models.ExecutionPlanItem.plan_id == plan_id)
                    .order_by(models.ExecutionPlanItem.sort_order).all())
            assert [(r.case_id, r.sort_order, r.run_count) for r in rows] == [
                (seeded.b_id, 0, 2), (seeded.a_id, 1, 3)]
        assert _op_logs(app_client, "update")[-1] == ("update", plan_id, "夜间方案 成员×2", "tester")

    def test_an_empty_list_clears_every_member(self, app_client, seeded):
        client = app_client.client
        plan_id = _create_plan(client, "夜间方案")
        _replace_items(client, plan_id, [{"case_id": seeded.a_id}, {"case_id": seeded.b_id}])

        body = _replace_items(client, plan_id, []).json()

        assert body["items"] == [] and body["item_count"] == 0
        with app_client.factory() as db:
            assert db.query(models.ExecutionPlanItem).count() == 0

    def test_omitted_member_fields_take_their_defaults(self, app_client, seeded):
        plan_id = _create_plan(app_client.client, "夜间方案")

        item = _replace_items(app_client.client, plan_id, [{"case_id": seeded.a_id}]).json()["items"][0]

        assert (item["run_count"], item["dataset_ids"], item["sort_order"]) == (1, None, 0)

    def test_duplicate_dataset_ids_are_kept_once_in_order(self, app_client, seeded):
        plan_id = _create_plan(app_client.client, "夜间方案")
        first, second = seeded.a_dataset_ids

        item = _replace_items(app_client.client, plan_id, [
            {"case_id": seeded.a_id, "dataset_ids": [second, first, second]}]).json()["items"][0]

        assert item["dataset_ids"] == [second, first]
        assert item["dataset_names"] == ["提单-备用数据", "提单-主数据"]

    def test_unknown_case_is_rejected_and_the_members_are_left_as_they_were(self, app_client, seeded):
        client = app_client.client
        plan_id = _create_plan(client, "夜间方案")
        _replace_items(client, plan_id, [{"case_id": seeded.a_id}])

        response = _replace_items(client, plan_id, [{"case_id": seeded.b_id}, {"case_id": 999}])

        assert response.status_code == 400
        assert response.json() == {"detail": "第 2 个成员的用例不存在（id=999）"}
        # 先全量校验再落库：失败的替换不动现有成员
        assert [i["case_id"] for i in _detail(client, plan_id)["items"]] == [seeded.a_id]
        assert _op_logs(app_client, "update") == [("update", plan_id, "夜间方案 成员×1", "tester")]

    def test_dataset_of_another_case_is_rejected(self, app_client, seeded):
        plan_id = _create_plan(app_client.client, "夜间方案")

        response = _replace_items(app_client.client, plan_id, [
            {"case_id": seeded.a_id, "dataset_ids": [seeded.b_dataset_id]}])

        assert response.status_code == 400
        assert response.json() == {"detail": "数据集不属于该用例（数据集按用例隔离）"}

    def test_missing_dataset_is_rejected(self, app_client, seeded):
        plan_id = _create_plan(app_client.client, "夜间方案")

        response = _replace_items(app_client.client, plan_id, [
            {"case_id": seeded.a_id, "dataset_ids": [999]}])

        assert response.status_code == 400
        assert response.json() == {"detail": "数据集不存在: 999"}

    @pytest.mark.parametrize("run_count", [0, -1, 10000])
    def test_run_count_outside_one_to_9999_is_rejected(self, app_client, seeded, run_count):
        plan_id = _create_plan(app_client.client, "夜间方案")

        response = _replace_items(app_client.client, plan_id, [
            {"case_id": seeded.a_id, "run_count": run_count}])

        assert response.status_code == 400
        assert response.json() == {"detail": "第 1 个成员「提单用例」执行次数须在 1~9999 之间"}
        with app_client.factory() as db:
            assert db.query(models.ExecutionPlanItem).count() == 0

    def test_member_without_a_case_id_is_a_validation_error(self, app_client):
        plan_id = _create_plan(app_client.client, "夜间方案")

        response = _replace_items(app_client.client, plan_id, [{"run_count": 1}])

        assert response.status_code == 422
        assert response.json() == {"code": "validation_error", "detail": "items.0.case_id: Field required"}


class TestExecutePlan:
    def test_unknown_plan_is_404(self, app_client, launches):
        response = app_client.client.post(f"{PLANS}/999/execute")

        assert response.status_code == 404
        assert response.json() == {"detail": "执行方案不存在"}
        assert launches == []

    def test_creates_one_queued_record_per_dataset_per_run_and_submits_once(self, app_client, seeded, launches):
        with app_client.factory() as db:
            a = db.get(models.TestCase, seeded.a_id)
            b = db.get(models.TestCase, seeded.b_id)
            plan = _plan(db, "夜间方案", concurrency=2, items=[(a, None, 1), (b, None, 2)])  # A: 2 套 × 1，B: 1 套 × 2
            plan_id = plan.id

        response = app_client.client.post(f"{PLANS}/{plan_id}/execute")

        assert response.status_code == 200, response.text
        records = response.json()
        assert [(r["case_id"], r["dataset_id"]) for r in records] == [
            (seeded.a_id, seeded.a_dataset_ids[0]), (seeded.a_id, seeded.a_dataset_ids[1]),
            (seeded.b_id, seeded.b_dataset_id), (seeded.b_id, seeded.b_dataset_id)]
        assert all(r["status"] == "queued" and r["trigger_type"] == "plan" and r["plan_id"] == plan_id
                   for r in records)
        first = records[0]
        assert (first["env_id"], first["created_by"], first["created_by_name"]) == (
            seeded.env_id, app_client.user.id, "测试员")
        assert (first["case_name"], first["env_name"], first["project_name"]) == ("提单用例", "test", "订单系统")
        assert first["dataset_row"] == {"row_index": 1, "data": ROW, "label": "提单-主数据"}

        assert _records(app_client) == [
            (r["id"], r["case_id"], r["dataset_id"], "queued", plan_id) for r in records]
        with app_client.factory() as db:
            assert db.get(models.ExecutionPlan, plan_id).last_run_at is not None

        assert len(launches) == 1  # 全部成员平铺进一个批次，一次提交
        specs, concurrency = launches[0]
        assert concurrency == 2 and len(specs) == 4  # 并发数取方案配置
        assert [asdict(s) for s in specs] == [
            {"execution_id": r["id"], "case_id": r["case_id"], "env_id": seeded.env_id,
             "dataset_row": ROW, "resume": None} for r in records]
        with app_client.factory() as db:
            # 同一次方案运行一个运行标识：终止其中一个成员时只连带这一次
            run_ids = {record.plan_run_id for record in db.query(models.ExecutionRecord)}
            assert len(run_ids) == 1 and None not in run_ids
        assert _op_logs(app_client, "execute") == [("execute", plan_id, "夜间方案", "tester")]

    def test_member_dataset_selection_decides_what_runs(self, app_client, seeded, launches):
        with app_client.factory() as db:
            a = db.get(models.TestCase, seeded.a_id)
            plan = _plan(db, items=[(a, [seeded.a_dataset_ids[1]], 2)])  # 只选备用数据，跑 2 次
            plan_id = plan.id

        records = app_client.client.post(f"{PLANS}/{plan_id}/execute").json()

        assert [(r["case_id"], r["dataset_id"]) for r in records] == [
            (seeded.a_id, seeded.a_dataset_ids[1])] * 2  # 主数据不跑

    def test_plan_without_members_is_rejected(self, app_client, launches):
        plan_id = _create_plan(app_client.client, "空方案")

        response = app_client.client.post(f"{PLANS}/{plan_id}/execute")

        assert response.status_code == 400
        assert response.json() == {"detail": "方案未配置成员，请先在方案编辑中添加用例"}
        assert launches == [] and _records(app_client) == []
        assert _op_logs(app_client, "execute") == []

    def test_member_without_environment_rejects_the_whole_plan_before_any_record(self, app_client, seeded, launches):
        with app_client.factory() as db:
            env = db.get(models.Environment, seeded.env_id)
            good = db.get(models.TestCase, seeded.a_id)
            bad = _case(db, env, "没绑环境的用例", bind_env=False)
            _dataset(db, bad, "没绑环境-数据")
            plan = _plan(db, items=[(good, None, 1), (bad, None, 1)])
            plan_id = plan.id

        response = app_client.client.post(f"{PLANS}/{plan_id}/execute")

        assert response.status_code == 400
        assert response.json() == {"detail": "成员「没绑环境的用例」未绑定执行环境，请先在用例列表的「执行环境」列选择"}
        assert launches == [] and _records(app_client) == []  # 预检先于建记录：可执行的成员也不留半批 running
        with app_client.factory() as db:
            assert db.get(models.ExecutionPlan, plan_id).last_run_at is None

    def test_member_whose_selected_dataset_is_gone_is_rejected(self, app_client, seeded, launches):
        with app_client.factory() as db:
            a = db.get(models.TestCase, seeded.a_id)
            plan = _plan(db, items=[(a, [999], 1)])  # 选中的数据集已被删除
            plan_id = plan.id

        response = app_client.client.post(f"{PLANS}/{plan_id}/execute")

        assert response.status_code == 400
        assert response.json() == {"detail": "数据集不存在: 999"}
        assert launches == [] and _records(app_client) == []

    def test_member_with_an_empty_dataset_is_rejected(self, app_client, seeded, launches):
        with app_client.factory() as db:
            a = db.get(models.TestCase, seeded.a_id)
            _dataset(db, a, "提单-空数据", rows=0)
            plan = _plan(db, items=[(a, None, 1)])  # 沿用自身绑定：其中一套没有数据行
            plan_id = plan.id

        response = app_client.client.post(f"{PLANS}/{plan_id}/execute")

        assert response.status_code == 400
        assert response.json() == {"detail": "数据集「提单-空数据」无数据行，请先在数据集页完成入参配置"}
        assert launches == [] and _records(app_client) == []

    def test_records_whose_threads_cannot_start_are_failed_with_a_reason(self, app_client, seeded, monkeypatch):
        """线程起不来（系统线程耗尽）：方案成员的记录当场收尾成失败、写明原因（与手动批量执行同一套收尾）"""
        from app.runtime import supervisor as supervisor_module
        monkeypatch.setattr(runner, "run_execution_background", lambda *args: None)
        monkeypatch.setattr(supervisor_module, "_spawn",
                            lambda name, target, args: (_ for _ in ()).throw(RuntimeError("can't start new thread")))
        monkeypatch.setattr(plan_executor, "_spawn_plan_notify_watcher", lambda *args: None)
        with app_client.factory() as db:
            a = db.get(models.TestCase, seeded.a_id)
            plan = _plan(db, items=[(a, None, 1)])
            plan_id = plan.id

        response = app_client.client.post(f"{PLANS}/{plan_id}/execute")

        assert response.status_code == 200, response.text
        assert [r["status"] for r in response.json()] == ["failed", "failed"]  # 提单用例绑了 2 套数据集
        with app_client.factory() as db:
            records = db.query(models.ExecutionRecord).order_by(models.ExecutionRecord.id).all()
            assert all(r.summary["error"].startswith("执行未能启动") and r.ended_at is not None for r in records)


class TestDeletePlan:
    def test_unknown_plan_is_404(self, app_client, scheduler_calls):
        response = app_client.client.delete(f"{PLANS}/999")

        assert response.status_code == 404
        assert response.json() == {"detail": "执行方案不存在"}
        assert scheduler_calls.removed == []

    def test_deletes_the_plan_and_its_members_but_keeps_execution_history_and_removes_the_job(
            self, app_client, seeded, scheduler_calls):
        with app_client.factory() as db:
            a = db.get(models.TestCase, seeded.a_id)
            plan = _plan(db, "夜间方案", items=[(a, None, 1)])
            record = models.ExecutionRecord(case_id=a.id, env_id=seeded.env_id, status="success", plan_id=plan.id)
            db.add(record)
            db.commit()
            plan_id, record_id = plan.id, record.id

        response = app_client.client.delete(f"{PLANS}/{plan_id}")

        assert response.status_code == 200
        assert response.json() == {"message": "已删除"}
        with app_client.factory() as db:
            assert db.get(models.ExecutionPlan, plan_id) is None
            assert db.query(models.ExecutionPlanItem).count() == 0  # 成员随方案清掉
            assert db.get(models.TestCase, seeded.a_id) is not None  # 用例本身不动
            assert db.get(models.ExecutionRecord, record_id).plan_id == plan_id  # 执行历史存活（plan_id 无外键）
        assert scheduler_calls.removed == [plan_id]
        assert _op_logs(app_client, "delete") == [("delete", plan_id, "夜间方案", "tester")]

    def test_other_plans_are_left_alone(self, app_client, seeded, scheduler_calls):
        client = app_client.client
        victim = _create_plan(client, "待删")
        _replace_items(client, victim, [{"case_id": seeded.a_id}])
        keeper = _create_plan(client, "保留")
        _replace_items(client, keeper, [{"case_id": seeded.b_id}])

        assert client.delete(f"{PLANS}/{victim}").status_code == 200

        with app_client.factory() as db:
            assert [p.name for p in db.query(models.ExecutionPlan).all()] == ["保留"]
            assert [i.case_id for i in db.query(models.ExecutionPlanItem).all()] == [seeded.b_id]
        assert scheduler_calls.removed == [victim]
