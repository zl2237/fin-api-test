"""定时任务路由（routers/schedules.py）黑盒测试：列表 / 创建 / 更新 / 删除 / 立即执行。

真实应用（app.main:app）跑在一次性 SQLite 库上；项目 → 环境 → 用例经各自的真实路由造出。
调度器是进程内 APScheduler，这组测试绝不让它真正注册 job 或起线程：
- 夹具 sched：路由会调用的 scheduler_service.add_or_update / remove 和触发函数
  _run_schedule_job 都换成只记录调用的替身——断言路由把什么交给了它们、库里写了什么。
- 夹具 aps：把 scheduler_service 底下的 APScheduler 对象换成替身，服务层代码照常执行，
  验证真正注册的 job id / 触发器 / 回写的 next_run_at（触发器对象是 APScheduler 真造的，
  但没有线程、没有调度循环）。
"""
from datetime import datetime
from types import SimpleNamespace

import pytest

from app import auth, models
from app.services import scheduler as sched_mod
from app.services.scheduler import scheduler_service

requires_apscheduler = pytest.mark.skipif(
    not sched_mod.APSCHEDULER_AVAILABLE, reason="未安装 APScheduler（生产必装，沙箱降级跳过）")

UNAVAILABLE = {"detail": "定时任务功能未启用：服务器未安装 APScheduler"}


@pytest.fixture(autouse=True)
def _scheduler_state_untouched():
    """这组路由的任何请求都不该启动调度器或留下 job"""
    before = scheduler_service._scheduler
    yield
    assert scheduler_service._scheduler is before


# ============ 造数与读库辅助 ============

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

    def case(self, project_id, name, *, env_id=None):
        payload = {"project_id": project_id, "name": name, "dag_config": {"nodes": [], "edges": []}}
        if env_id is not None:
            payload["env_id"] = env_id
        return self._post("/api/testcases", payload)


@pytest.fixture()
def world(app_client):
    """一个项目、两个环境、一个绑定了 test 环境的用例"""
    seed = _Seed(app_client.client)
    project = seed.project("订单系统")
    env = seed.environment(project["id"], "test", is_default=True)
    prod = seed.environment(project["id"], "prod")
    case = seed.case(project["id"], "下单链路", env_id=env["id"])
    return SimpleNamespace(client=app_client.client, seed=seed, project=project, env=env, prod=prod, case=case)


@pytest.fixture()
def people(app_client):
    """用户表里的 tester（替身用户 id=1）——审计名回填要查用户表"""
    with app_client.factory() as db:
        db.add(models.User(id=1, username="tester", password_hash="x", name="测试员", role="admin"))
        db.commit()


@pytest.fixture()
def sched(monkeypatch):
    """替身：不真正注册 job、不起线程，只记录路由交给了调度服务什么"""
    calls = SimpleNamespace(updates=[], removes=[], runs=[])
    monkeypatch.setattr(scheduler_service, "add_or_update", calls.updates.append)
    monkeypatch.setattr(scheduler_service, "remove", calls.removes.append)
    # 路由在函数内按名取触发函数：打在模块上才生效
    monkeypatch.setattr(sched_mod, "_run_schedule_job", calls.runs.append)
    return calls


class _FakeAps:
    """APScheduler 调度器替身：只记录注册的 job（get_job 供服务层回写 next_run_at）"""

    def __init__(self, next_run):
        self.next_run = next_run
        self.jobs = {}
        self.removed = []

    def add_job(self, fn, trigger=None, id=None, replace_existing=True, **options):
        self.jobs[id] = SimpleNamespace(fn=fn, trigger=trigger, replace_existing=replace_existing, options=options)

    def remove_job(self, job_id):
        self.removed.append(job_id)
        self.jobs.pop(job_id, None)

    def get_job(self, job_id):
        return SimpleNamespace(next_run_time=self.next_run) if job_id in self.jobs else None


@pytest.fixture()
def aps(monkeypatch):
    """把 scheduler_service 底下的 APScheduler 换成替身：add_or_update / remove 走真实的服务层代码"""
    fake = _FakeAps(next_run=datetime(2030, 1, 2, 3, 4, 5))
    monkeypatch.setattr(scheduler_service, "_scheduler", fake)
    return fake


def _create(world, **fields):
    payload = {"case_id": world.case["id"], **fields}
    response = world.client.post("/api/schedules", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def _interval(world, minutes=5, **fields):
    return _create(world, schedule_type="interval", interval_minutes=minutes, **fields)


def _daily(world, at="08:30", **fields):
    return _create(world, schedule_type="daily", daily_time=at, **fields)


def _update(world, schedule_id, payload):
    return world.client.put(f"/api/schedules/{schedule_id}", json=payload)


def _listed(world, **params):
    return world.client.get("/api/schedules", params=params).json()


def _row(app_client, schedule_id):
    with app_client.factory() as db:
        row = db.get(models.TestSchedule, schedule_id)
        if row is None:
            return None
        return SimpleNamespace(case_id=row.case_id, env_id=row.env_id, schedule_type=row.schedule_type,
                               interval_minutes=row.interval_minutes, daily_time=row.daily_time,
                               enabled=row.enabled, next_run_at=row.next_run_at, last_run_at=row.last_run_at,
                               created_by=row.created_by, updated_by=row.updated_by)


def _logs(app_client, action):
    """定时任务的操作日志 [(target_id, 文字)]，按写入顺序"""
    with app_client.factory() as db:
        rows = db.query(models.OperationLog).filter_by(action=action, target_type="schedule") \
            .order_by(models.OperationLog.id).all()
        return [(r.target_id, " ".join(p for p in (r.target_name, r.detail) if p)) for r in rows]


# ============ 列表 ============

class TestList:
    def test_empty_list(self, world, sched):
        response = world.client.get("/api/schedules")
        assert response.status_code == 200
        assert response.json() == []

    def test_schedules_are_listed_newest_first_with_their_names(self, world, people, sched):
        first = _interval(world)
        second = _daily(world, enabled=False)
        listed = _listed(world)
        assert [s["id"] for s in listed] == [second["id"], first["id"]]
        by_id = {s["id"]: s for s in listed}
        for schedule in (first, second):
            item = by_id[schedule["id"]]
            assert (item["case_id"], item["case_name"], item["env_id"], item["env_name"]) == (
                world.case["id"], "下单链路", world.env["id"], "test")
            assert (item["created_by"], item["created_by_name"], item["updated_by_name"]) == (1, "测试员", "测试员")
            assert (item["last_run_at"], item["next_run_at"]) == (None, None)
            assert item["created_at"] and item["updated_at"]
        assert (by_id[first["id"]]["schedule_type"], by_id[first["id"]]["interval_minutes"],
                by_id[first["id"]]["daily_time"], by_id[first["id"]]["enabled"]) == ("interval", 5, None, True)
        assert (by_id[second["id"]]["schedule_type"], by_id[second["id"]]["interval_minutes"],
                by_id[second["id"]]["daily_time"], by_id[second["id"]]["enabled"]) == ("daily", None, "08:30", False)

    def test_filters_by_case_and_project(self, world, sched):
        other_project = world.seed.project("另一个系统")
        other_env = world.seed.environment(other_project["id"], "other")
        other_case = world.seed.case(other_project["id"], "别的用例", env_id=other_env["id"])
        mine = _interval(world)
        theirs = _create(world, case_id=other_case["id"], schedule_type="daily", daily_time="09:00")
        mine_daily = _daily(world)

        def ids(**params):
            return [s["id"] for s in _listed(world, **params)]

        assert ids() == [mine_daily["id"], theirs["id"], mine["id"]]
        assert ids(case_id=world.case["id"]) == [mine_daily["id"], mine["id"]]
        assert ids(project_id=world.project["id"]) == [mine_daily["id"], mine["id"]]
        assert ids(project_id=other_project["id"]) == [theirs["id"]]
        assert ids(case_id=world.case["id"], project_id=other_project["id"]) == []
        assert ids(case_id=99999) == [] and ids(project_id=99999) == []

    def test_shows_the_environment_the_case_is_bound_to_now(self, app_client, world, sched):
        """行内 env_id 只是创建时的快照：展示的是用例当前绑定的环境"""
        schedule = _interval(world)
        assert world.client.put(f"/api/testcases/{world.case['id']}", json={"env_id": world.prod["id"]}).status_code == 200
        [item] = _listed(world)
        assert (item["env_id"], item["env_name"]) == (world.prod["id"], "prod")
        assert _row(app_client, schedule["id"]).env_id == world.env["id"]  # 库里的快照列没动
        # 用例解绑环境后：环境名为空，快照保留
        assert world.client.put(f"/api/testcases/{world.case['id']}", json={"env_id": None}).status_code == 200
        [item] = _listed(world)
        assert (item["env_id"], item["env_name"]) == (world.env["id"], None)

    def test_schedule_of_a_case_without_environment_lists_without_a_name(self, app_client, world, sched):
        unbound = world.seed.case(world.project["id"], "没绑环境的用例")
        with app_client.factory() as db:  # 路由不给这种用例建定时任务（见 TestCreate），行只能直接写
            db.add(models.TestSchedule(case_id=unbound["id"], env_id=world.env["id"], schedule_type="daily", daily_time="07:00"))
            db.commit()
        [item] = _listed(world)
        assert (item["case_name"], item["env_id"], item["env_name"]) == ("没绑环境的用例", world.env["id"], None)


# ============ 创建 ============

class TestCreate:
    def test_create_interval_schedule(self, app_client, world, people, sched):
        response = world.client.post("/api/schedules", json={
            "case_id": world.case["id"], "schedule_type": "interval", "interval_minutes": 5, "env_id": 99999})
        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["case_id"], body["case_name"], body["env_id"], body["env_name"]) == (
            world.case["id"], "下单链路", world.env["id"], "test")  # 请求里已废止的 env_id 被忽略，快照取用例绑定
        assert (body["schedule_type"], body["interval_minutes"], body["daily_time"], body["enabled"]) == ("interval", 5, None, True)
        assert (body["created_by"], body["created_by_name"], body["updated_by"], body["updated_by_name"]) == (1, "测试员", 1, "测试员")
        assert body["created_at"] and body["updated_at"] and body["next_run_at"] is None and body["last_run_at"] is None
        row = _row(app_client, body["id"])
        assert (row.case_id, row.env_id, row.schedule_type, row.interval_minutes, row.daily_time, row.enabled) == (
            world.case["id"], world.env["id"], "interval", 5, None, True)
        assert (row.created_by, row.updated_by) == (1, 1)
        assert [obj.id for obj in sched.updates] == [body["id"]]  # 交给调度器的是刚落库的那一行
        assert sched.updates[0].enabled is True
        assert _logs(app_client, "create") == [(body["id"], f"case#{world.case['id']}")]

    def test_create_daily_schedule_ignores_interval_minutes(self, app_client, world, sched):
        body = _create(world, schedule_type="daily", daily_time="08:30", interval_minutes=5)
        assert (body["interval_minutes"], body["daily_time"]) == (None, "08:30")
        assert (_row(app_client, body["id"]).interval_minutes, _row(app_client, body["id"]).daily_time) == (None, "08:30")

    def test_create_disabled_schedule_still_hands_it_to_the_scheduler(self, world, sched):
        _interval(world, enabled=False)
        assert [obj.enabled for obj in sched.updates] == [False]  # 去留由服务层按 enabled 决定

    def test_one_case_may_carry_several_schedules(self, world, sched):
        first, second = _interval(world), _daily(world)
        assert [s["id"] for s in _listed(world)] == [second["id"], first["id"]]
        assert len(sched.updates) == 2

    def test_missing_case_is_404(self, app_client, world, sched):
        response = world.client.post("/api/schedules", json={"case_id": 99999, "schedule_type": "interval", "interval_minutes": 5})
        assert response.status_code == 404
        assert response.json() == {"detail": "用例不存在"}
        assert sched.updates == []
        with app_client.factory() as db:
            assert db.query(models.TestSchedule).count() == 0

    def test_case_without_an_environment_is_rejected(self, app_client, world, sched):
        unbound = world.seed.case(world.project["id"], "没绑环境的用例")
        response = world.client.post("/api/schedules", json={"case_id": unbound["id"], "schedule_type": "interval", "interval_minutes": 5})
        assert response.status_code == 400
        assert "未绑定执行环境" in response.json()["detail"] and "没绑环境的用例" in response.json()["detail"]
        assert sched.updates == []
        with app_client.factory() as db:
            assert db.query(models.TestSchedule).count() == 0

    @pytest.mark.parametrize("fields, fragment", [
        ({"schedule_type": "interval"}, "间隔分钟数必须 ≥ 1"),
        ({"schedule_type": "interval", "interval_minutes": 0}, "间隔分钟数必须 ≥ 1"),
        ({"schedule_type": "interval", "interval_minutes": -5}, "间隔分钟数必须 ≥ 1"),
        ({"schedule_type": "daily"}, "HH:MM"),
        ({"schedule_type": "daily", "daily_time": "25:00"}, "HH:MM"),
        ({"schedule_type": "daily", "daily_time": "0800"}, "HH:MM"),
    ])
    def test_invalid_schedule_config_is_400(self, app_client, world, sched, fields, fragment):
        response = world.client.post("/api/schedules", json={"case_id": world.case["id"], **fields})
        assert response.status_code == 400
        assert fragment in response.json()["detail"]
        assert sched.updates == []
        with app_client.factory() as db:
            assert db.query(models.TestSchedule).count() == 0

    def test_unknown_schedule_type_is_rejected_by_the_schema(self, world, sched):
        response = world.client.post("/api/schedules", json={"case_id": world.case["id"], "schedule_type": "weekly"})
        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"
        assert sched.updates == []

    def test_case_id_and_schedule_type_are_required(self, world):
        response = world.client.post("/api/schedules", json={"interval_minutes": 5})
        assert response.status_code == 422
        assert "case_id: Field required" in response.json()["detail"] and "schedule_type: Field required" in response.json()["detail"]


# ============ 更新 ============

class TestUpdate:
    def test_switch_interval_to_daily_clears_the_old_setting(self, app_client, world, people, sched):
        schedule = _interval(world)
        response = _update(world, schedule["id"], {"schedule_type": "daily", "daily_time": "08:30"})
        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["schedule_type"], body["interval_minutes"], body["daily_time"], body["enabled"]) == ("daily", None, "08:30", True)
        assert (body["case_name"], body["env_name"], body["updated_by_name"]) == ("下单链路", "test", "测试员")
        row = _row(app_client, schedule["id"])
        assert (row.schedule_type, row.interval_minutes, row.daily_time, row.enabled, row.updated_by) == ("daily", None, "08:30", True, 1)
        assert [obj.id for obj in sched.updates] == [schedule["id"]] * 2  # 创建一次、更新一次
        assert sched.updates[-1].schedule_type == "daily"
        assert _logs(app_client, "update") == [(schedule["id"], f"case#{world.case['id']}")]
        # 再切回间隔：时刻清掉，只留分钟
        body = _update(world, schedule["id"], {"schedule_type": "interval", "interval_minutes": 10}).json()
        assert (body["schedule_type"], body["interval_minutes"], body["daily_time"]) == ("interval", 10, None)

    def test_enable_and_disable(self, app_client, world, sched):
        schedule = _interval(world)
        body = _update(world, schedule["id"], {"enabled": False}).json()
        assert body["enabled"] is False and _row(app_client, schedule["id"]).enabled is False
        assert [obj.enabled for obj in sched.updates] == [True, False]
        assert _update(world, schedule["id"], {"enabled": True}).json()["enabled"] is True
        # 没传 enabled 就保持原样，其余字段照常更新
        body = _update(world, schedule["id"], {"interval_minutes": 15}).json()
        assert (body["enabled"], body["interval_minutes"]) == (True, 15)
        assert [obj.enabled for obj in sched.updates] == [True, False, True, True]

    def test_partial_update_is_validated_on_the_merged_config(self, app_client, world, sched):
        schedule = _interval(world)
        assert _update(world, schedule["id"], {"interval_minutes": 15}).status_code == 200
        # 只改类型、没给时刻：合并后是 daily 且无时刻 → 拒，原配置不动
        response = _update(world, schedule["id"], {"schedule_type": "daily"})
        assert response.status_code == 400
        assert "HH:MM" in response.json()["detail"]
        assert _row(app_client, schedule["id"]).schedule_type == "interval"
        daily = _daily(world)
        response = _update(world, daily["id"], {"schedule_type": "interval"})  # 合并后 interval 且无分钟
        assert response.status_code == 400
        assert "间隔分钟数必须 ≥ 1" in response.json()["detail"]
        assert _row(app_client, daily["id"]).schedule_type == "daily"
        assert _update(world, daily["id"], {"daily_time": "25:00"}).status_code == 400
        # 两次创建 + 唯一合法的那次更新；被拒的请求到不了调度器
        assert [(obj.id, obj.schedule_type) for obj in sched.updates] == [
            (schedule["id"], "interval"), (schedule["id"], "interval"), (daily["id"], "daily")]
        assert _row(app_client, schedule["id"]).interval_minutes == 15

    def test_snapshot_follows_the_case_environment(self, app_client, world, sched):
        schedule = _interval(world)
        assert world.client.put(f"/api/testcases/{world.case['id']}", json={"env_id": world.prod["id"]}).status_code == 200
        body = _update(world, schedule["id"], {"enabled": False}).json()
        assert (body["env_id"], body["env_name"]) == (world.prod["id"], "prod")
        assert _row(app_client, schedule["id"]).env_id == world.prod["id"]
        # 用例已解绑环境：没有可对齐的，快照保留
        assert world.client.put(f"/api/testcases/{world.case['id']}", json={"env_id": None}).status_code == 200
        body = _update(world, schedule["id"], {}).json()
        assert (body["env_id"], body["env_name"]) == (world.prod["id"], None)

    def test_request_env_id_is_ignored(self, app_client, world, sched):
        schedule = _interval(world)
        body = _update(world, schedule["id"], {"env_id": 99999}).json()
        assert body["env_id"] == world.env["id"] and _row(app_client, schedule["id"]).env_id == world.env["id"]

    def test_missing_schedule_is_404(self, world, sched):
        response = _update(world, 99999, {"enabled": False})
        assert response.status_code == 404
        assert response.json() == {"detail": "定时任务不存在"}
        assert sched.updates == []

    def test_enabled_must_be_a_boolean(self, world):
        schedule = _interval(world)
        response = _update(world, schedule["id"], {"enabled": "maybe"})
        assert response.status_code == 422
        assert "enabled" in response.json()["detail"]


# ============ 删除 ============

class TestDelete:
    def test_delete_removes_the_row_and_the_scheduler_job(self, app_client, world, sched):
        schedule = _interval(world)
        response = world.client.delete(f"/api/schedules/{schedule['id']}")
        assert response.status_code == 200, response.text
        assert response.json() == {"message": "已删除"}
        assert _row(app_client, schedule["id"]) is None
        assert sched.removes == [schedule["id"]]
        assert _logs(app_client, "delete") == [(schedule["id"], f"case#{world.case['id']}")]
        assert world.client.delete(f"/api/schedules/{schedule['id']}").status_code == 404

    def test_delete_missing_schedule_is_404(self, world, sched):
        response = world.client.delete("/api/schedules/99999")
        assert response.status_code == 404
        assert response.json() == {"detail": "定时任务不存在"}
        assert sched.removes == []


# ============ 立即执行 ============

class TestRunNow:
    def test_run_now_hands_the_schedule_to_the_trigger_function(self, app_client, world, sched):
        schedule = _interval(world)
        response = world.client.post(f"/api/schedules/{schedule['id']}/run")
        assert response.status_code == 200, response.text
        assert response.json() == {"message": "已触发执行"}
        assert sched.runs == [schedule["id"]]
        assert _logs(app_client, "execute") == [(schedule["id"], f"case#{world.case['id']}")]
        assert _row(app_client, schedule["id"]).last_run_at is None  # 触发时间由触发动作回写，不在路由里
        # 替身没有起执行：没有执行记录，调度器也没被启动
        with app_client.factory() as db:
            assert db.query(models.ExecutionRecord).count() == 0
        assert scheduler_service.running is False

    def test_run_missing_schedule_is_404(self, world, sched):
        response = world.client.post("/api/schedules/99999/run")
        assert response.status_code == 404
        assert response.json() == {"detail": "定时任务不存在"}
        assert sched.runs == []


# ============ 调度器未安装 ============

class TestSchedulerUnavailable:
    def test_changes_are_503_but_listing_and_deleting_still_work(self, app_client, world, sched, monkeypatch):
        with app_client.factory() as db:  # 建不了（下面会 503），行只能直接写
            db.add(models.TestSchedule(case_id=world.case["id"], env_id=world.env["id"], schedule_type="interval", interval_minutes=5))
            db.commit()
        [schedule] = _listed(world)
        monkeypatch.setattr(sched_mod, "APSCHEDULER_AVAILABLE", False)
        assert scheduler_service.available is False

        response = world.client.post("/api/schedules", json={"case_id": world.case["id"], "schedule_type": "interval", "interval_minutes": 5})
        assert response.status_code == 503
        assert response.json() == UNAVAILABLE
        for response in (_update(world, schedule["id"], {"enabled": False}),
                         world.client.post(f"/api/schedules/{schedule['id']}/run")):
            assert response.status_code == 503
            assert response.json() == UNAVAILABLE
        assert (sched.updates, sched.runs) == ([], [])
        with app_client.factory() as db:
            assert db.query(models.TestSchedule).count() == 1 and db.get(models.TestSchedule, schedule["id"]).enabled
        # 查询与删除不依赖调度器
        assert [s["id"] for s in _listed(world)] == [schedule["id"]]
        assert world.client.delete(f"/api/schedules/{schedule['id']}").json() == {"message": "已删除"}
        assert _row(app_client, schedule["id"]) is None


# ============ 真实服务层：job 注册（APScheduler 对象是替身） ============

@requires_apscheduler
class TestJobRegistration:
    def test_create_registers_an_interval_job_and_writes_the_next_run(self, app_client, world, people, aps):
        body = _interval(world, minutes=5)
        [job_id] = aps.jobs
        assert job_id == f"schedule-{body['id']}"
        job = aps.jobs[job_id]
        assert job.fn is sched_mod._run_schedule_job
        assert job.trigger.interval.total_seconds() == 5 * 60
        assert job.options == {"max_instances": 1, "coalesce": True, "misfire_grace_time": sched_mod.MISFIRE_GRACE,
                               "kwargs": {"schedule_id": body["id"]}}
        assert job.replace_existing is True
        # 调度器算出的下次触发时间回写到任务行，并随响应返回
        assert body["next_run_at"] == "2030-01-02T03:04:05"
        assert _row(app_client, body["id"]).next_run_at == datetime(2030, 1, 2, 3, 4, 5)
        assert aps.removed == []

    def test_daily_schedule_gets_a_cron_trigger_at_that_time(self, world, aps):
        _daily(world, at="08:30")
        [job] = aps.jobs.values()
        pinned = {field.name: str(field) for field in job.trigger.fields if field.name in ("hour", "minute", "second")}
        assert pinned == {"hour": "8", "minute": "30", "second": "0"}
        assert str(job.trigger.timezone) == sched_mod.TZ

    def test_update_replaces_the_job_with_the_new_trigger(self, world, aps):
        schedule = _interval(world, minutes=5)
        _update(world, schedule["id"], {"interval_minutes": 30})
        [job_id] = aps.jobs  # replace_existing：同一 job id，不会越更新越多
        assert job_id == f"schedule-{schedule['id']}" and aps.removed == []
        assert aps.jobs[job_id].trigger.interval.total_seconds() == 30 * 60

    def test_disabling_removes_the_job_and_enabling_registers_it_again(self, world, aps):
        schedule = _interval(world)
        assert _update(world, schedule["id"], {"enabled": False}).status_code == 200
        assert aps.jobs == {} and aps.removed == [f"schedule-{schedule['id']}"]
        assert _update(world, schedule["id"], {"enabled": True}).status_code == 200
        assert list(aps.jobs) == [f"schedule-{schedule['id']}"]

    def test_delete_removes_the_job(self, app_client, world, aps):
        schedule = _interval(world)
        assert world.client.delete(f"/api/schedules/{schedule['id']}").status_code == 200
        assert aps.removed == [f"schedule-{schedule['id']}"] and aps.jobs == {}
        assert _row(app_client, schedule["id"]) is None


# ============ 访问控制 ============

class TestAccess:
    def test_without_login_schedule_routes_are_rejected(self, app_client, world):
        app_client.app.dependency_overrides.pop(app_client.get_current_user)
        probes = [("GET", "/api/schedules"), ("POST", "/api/schedules", {"case_id": world.case["id"], "schedule_type": "interval", "interval_minutes": 5}),
                  ("PUT", "/api/schedules/1", {"enabled": False}), ("DELETE", "/api/schedules/1"), ("POST", "/api/schedules/1/run")]
        for method, path, *payload in probes:
            response = app_client.client.request(method, path, json=payload[0] if payload else None)
            assert response.status_code == 401, (method, path)
            assert response.json() == {"detail": "未登录或登录已过期"}
        with app_client.factory() as db:
            assert db.query(models.TestSchedule).count() == 0

    def test_member_manages_schedules_like_an_admin(self, app_client, world, people):
        """定时任务权限与用例一致：登录即可管理，不分角色"""
        app_client.app.dependency_overrides[app_client.get_current_user] = lambda: models.User(
            id=2, username="member", name="成员", role="member")
        with app_client.factory() as db:
            db.add(models.User(id=2, username="member", password_hash="x", name="成员", role="member"))
            db.commit()
        client = world.client
        created = client.post("/api/schedules", json={"case_id": world.case["id"], "schedule_type": "interval", "interval_minutes": 5}).json()
        assert (created["created_by"], created["created_by_name"]) == (2, "成员")
        assert client.put(f"/api/schedules/{created['id']}", json={"enabled": False}).status_code == 200
        assert client.delete(f"/api/schedules/{created['id']}").json() == {"message": "已删除"}

    def test_password_change_required_blocks_schedule_routes(self, app_client, world):
        app_client.app.dependency_overrides.pop(app_client.get_current_user)
        with app_client.factory() as db:
            user = models.User(id=7, username="newbie", password_hash="x", name="新人", role="member", must_change_password=True)
            db.add(user)
            db.commit()
            subject = (user.id, user.username, user.role)
        headers = {"Authorization": f"Bearer {auth.create_token(*subject)}"}
        for method, path in (("GET", "/api/schedules"), ("POST", "/api/schedules"), ("DELETE", "/api/schedules/1")):
            response = app_client.client.request(method, path, headers=headers)
            assert response.status_code == 403, (method, path)
            assert response.headers["x-fin-auth-reason"] == "password_change_required"
