"""定时任务域单测：调度器配置解析、触发器构建、路由校验与触发动作。

覆盖：
- _parse_daily_time：HH:MM 合法性
- SchedulerService._build_trigger：interval/daily 触发器构建与非法配置拒绝
  （未安装 APScheduler 时跳过——生产环境必装，沙箱可缺）
- _validate_payload（schedules 路由）：配置校验错误直给前端
- _run_schedule_job：触发动作编排（查 schedule → 校验引用 → 建记录 → 提交执行），
  含引用被删后的自愈禁用路径
- 方案内嵌定时（B 方案）：upsert_plan_job 分流注册/移除、_run_plan_job 编排
  （plan_schedule 触发/自愈移除/开关跳过/预检失败跳过本轮）
"""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.routers.schedules import _validate_payload
from app.services import scheduler as sched_mod
from app.services.scheduler import SchedulerService, _parse_daily_time

requires_apscheduler = pytest.mark.skipif(
    not sched_mod.APSCHEDULER_AVAILABLE,
    reason="未安装 APScheduler（生产必装，沙箱降级跳过）",
)


def _schedule(**kw):
    """构造 TestSchedule 假对象（仅触发器构建所需字段）。"""
    base = dict(id=1, schedule_type="interval", interval_minutes=None,
                daily_time=None, enabled=True, case_id=1, env_id=1, created_by=1)
    base.update(kw)
    return SimpleNamespace(**base)


class TestParseDailyTime:
    @pytest.mark.parametrize("value,expected", [
        ("09:30", (9, 30)),
        ("00:00", (0, 0)),
        ("23:59", (23, 59)),
        ("9:05", (9, 5)),
    ])
    def test_valid(self, value, expected):
        assert _parse_daily_time(value) == expected

    @pytest.mark.parametrize("value", [
        None, "", "0930", "abc", "25:00", "09:60", "-1:00", "09:30:00", "aa:bb",
    ])
    def test_invalid(self, value):
        assert _parse_daily_time(value) == (None, None)


class TestBuildTrigger:
    svc = SchedulerService()

    @requires_apscheduler
    def test_interval_valid(self):
        trigger = self.svc._build_trigger("interval", 5, None)
        assert trigger is not None
        assert trigger.interval.total_seconds() == 5 * 60

    @requires_apscheduler
    def test_daily_valid(self):
        trigger = self.svc._build_trigger("daily", None, "08:30")
        assert trigger is not None

    def test_interval_below_one_rejected(self):
        assert self.svc._build_trigger("interval", 0, None) is None
        assert self.svc._build_trigger("interval", None, None) is None

    def test_daily_invalid_time_rejected(self):
        assert self.svc._build_trigger("daily", None, "25:00") is None
        assert self.svc._build_trigger("daily", None, None) is None

    def test_unknown_type_rejected(self):
        assert self.svc._build_trigger("weekly", 10, None) is None


class TestValidatePayload:
    def test_valid_interval(self):
        _validate_payload("interval", 10, None)  # 不抛即通过

    def test_valid_daily(self):
        _validate_payload("daily", None, "08:00")

    def test_interval_missing_minutes(self):
        with pytest.raises(HTTPException) as e:
            _validate_payload("interval", None, None)
        assert e.value.status_code == 400

    def test_interval_zero_minutes(self):
        with pytest.raises(HTTPException) as e:
            _validate_payload("interval", 0, None)
        assert e.value.status_code == 400

    def test_daily_invalid_time(self):
        with pytest.raises(HTTPException) as e:
            _validate_payload("daily", None, "99:00")
        assert e.value.status_code == 400

    def test_unknown_type(self):
        with pytest.raises(HTTPException) as e:
            _validate_payload("weekly", 10, None)
        assert e.value.status_code == 400


class FakeDb:
    """按查询模型返回预设结果的假会话（_run_schedule_job 编排测试用）。"""

    def __init__(self, first_by_model=None):
        self._first = first_by_model or {}
        self._model = None
        self.queried_models = set()
        self.committed = 0
        self.closed = False

    def query(self, model):
        self._model = model
        self.queried_models.add(model)
        return self

    def filter(self, *a, **kw):
        return self

    def first(self):
        return self._first.get(self._model)

    def commit(self):
        self.committed += 1

    def close(self):
        self.closed = True


class TestRunScheduleJob:
    """触发动作编排：monkeypatch 掉 SessionLocal/build_launch_plans/commit_launch。
    展开语义（按行展开/聚合抑制）已收敛到 execution_launcher，在
    test_execution_launcher.py 单测；此处只测 scheduler 的编排与自愈。"""

    @pytest.fixture
    def patched(self, monkeypatch):
        built = []
        committed = []

        def fake_build(db, user_id, members, *, trigger_type="manual", **kw):
            case = members[0].case
            plan = SimpleNamespace(trigger_type=trigger_type, records=[], specs=[],
                                   aggregate_groups=[])
            built.append(dict(case=case, user_id=user_id,
                              trigger_type=trigger_type))
            return [plan]

        def fake_commit(plans, concurrency=4):
            committed.append((plans, concurrency))

        monkeypatch.setattr(sched_mod, "build_launch_plans", fake_build)
        monkeypatch.setattr(sched_mod, "commit_launch", fake_commit)
        return SimpleNamespace(built=built, committed=committed)

    def _mk_db(self, sched_mod_alias, schedule, case=SimpleNamespace(id=11), env=object()):
        """默认用例带 id：触发前要按用例 id 查「上一轮定时执行是否仍在跑」（防重叠）"""
        return FakeDb({
            sched_mod_alias.models.TestSchedule: schedule,
            sched_mod_alias.models.TestCase: case,
            sched_mod_alias.models.Environment: env,
        })

    def test_happy_path_creates_schedule_execution(self, patched, monkeypatch):
        schedule = _schedule(id=7, case_id=11, env_id=22, created_by=5)
        db = self._mk_db(sched_mod, schedule)
        monkeypatch.setattr(sched_mod, "SessionLocal", lambda: db)

        sched_mod._run_schedule_job(7)

        # launcher 收到 trigger_type=schedule，执行人归属 schedule 创建者
        assert len(patched.built) == 1
        assert patched.built[0]["user_id"] == 5
        assert patched.built[0]["trigger_type"] == "schedule"
        # plan 原样提交一次，默认并发（环境为用例属性，schedule 不再传环境）
        assert len(patched.committed) == 1
        plans, concurrency = patched.committed[0]
        assert concurrency == 4
        assert plans[0].trigger_type == "schedule"
        assert schedule.last_run_at is not None
        assert db.closed

    def test_bound_case_passes_case_to_launcher(self, patched, monkeypatch):
        """数据驱动绑定用例：case 对象原样传给 launcher，由其按行展开"""
        case = SimpleNamespace(id=11, dataset_id=7, name="数据驱动用例")
        schedule = _schedule(id=12, case_id=11, env_id=22, created_by=5)
        db = self._mk_db(sched_mod, schedule, case=case)
        monkeypatch.setattr(sched_mod, "SessionLocal", lambda: db)

        sched_mod._run_schedule_job(12)

        assert patched.built[0]["case"] is case  # 用例对象直传，展开语义在 launcher
        assert len(patched.committed) == 1

    def test_zero_rows_swallowed(self, patched, monkeypatch):
        """数据集 0 行/用例未绑定环境：launcher 抛 ValueError，打印跳过，不提交"""
        schedule = _schedule(id=13)
        db = self._mk_db(sched_mod, schedule, case=SimpleNamespace(dataset_id=7))
        monkeypatch.setattr(sched_mod, "SessionLocal", lambda: db)

        def boom(db_, user_id, members, **kw):
            raise ValueError("数据集无数据行，请先录入数据再执行")

        monkeypatch.setattr(sched_mod, "build_launch_plans", boom)

        sched_mod._run_schedule_job(13)  # 不应抛出

        assert patched.committed == []

    def test_schedule_missing_removes_stale_job(self, patched, monkeypatch):
        """定时任务行已删而 job 漏删（删除流程在事务提交后才移除 job）：触发时自愈移除。
        不移除的话它每次触发都空转，直到下次重启整体重载。"""
        removed = []
        monkeypatch.setattr(sched_mod.scheduler_service, "remove", removed.append)
        db = self._mk_db(sched_mod, None)
        monkeypatch.setattr(sched_mod, "SessionLocal", lambda: db)

        sched_mod._run_schedule_job(404)  # 不应抛错

        assert removed == [404]
        assert patched.built == []
        assert patched.committed == []

    def test_disabled_schedule_removed_without_execution(self, patched, monkeypatch):
        schedule = _schedule(id=8, enabled=False)
        db = self._mk_db(sched_mod, schedule)
        monkeypatch.setattr(sched_mod, "SessionLocal", lambda: db)

        sched_mod._run_schedule_job(8)

        assert patched.built == []

    def test_case_deleted_self_heals_disable(self, patched, monkeypatch):
        """引用的用例已删除：自动禁用 schedule 并清 next_run（自愈不报错）。"""
        schedule = _schedule(id=9, next_run_at="whenever")
        db = self._mk_db(sched_mod, schedule, case=None)
        monkeypatch.setattr(sched_mod, "SessionLocal", lambda: db)

        sched_mod._run_schedule_job(9)

        assert schedule.enabled is False
        assert schedule.next_run_at is None
        assert patched.built == []
        assert db.committed >= 1

    def test_env_no_longer_queried_schedule_env_deprecated(self, patched, monkeypatch):
        """环境严格绑定：schedule.env_id 已废止——触发时不再查询 Environment 表"""
        schedule = _schedule(id=10)
        db = self._mk_db(sched_mod, schedule)
        monkeypatch.setattr(sched_mod, "SessionLocal", lambda: db)

        sched_mod._run_schedule_job(10)

        assert sched_mod.models.Environment not in db.queried_models
        assert patched.built  # 正常走完编排

    def test_submit_failure_swallowed(self, patched, monkeypatch):
        """提交抛异常：捕获打印，不让调度线程崩掉（不影响下轮触发）。"""
        schedule = _schedule(id=11)
        db = self._mk_db(sched_mod, schedule)
        monkeypatch.setattr(sched_mod, "SessionLocal", lambda: db)

        def boom(plans, concurrency=4):
            raise RuntimeError("thread pool down")

        monkeypatch.setattr(sched_mod, "commit_launch", boom)

        sched_mod._run_schedule_job(11)  # 不应抛出

        assert patched.built  # launcher 已规划（执行会停在 running，由清理任务兜底）


def _plan(**kw):
    """构造 ExecutionPlan 假对象（仅方案定时同步/触发所需字段）。"""
    base = dict(id=3, enabled=True, schedule_type=None, schedule_interval_minutes=None,
                schedule_daily_time=None, schedule_enabled=True, created_by=5,
                concurrency=4, items=[])
    base.update(kw)
    return SimpleNamespace(**base)


class TestUpsertPlanJob:
    """upsert_plan_job 分流：配置了定时且方案/定时双开关开 → 注册 plan-{id}；否则移除。"""

    @pytest.fixture
    def svc(self, monkeypatch):
        s = SchedulerService()

        class FakeSched:
            def __init__(self):
                self.jobs, self.removed = {}, []

            def add_job(self, fn, trigger=None, id=None, replace_existing=True, **kw):
                self.jobs[id] = (fn, trigger, kw)

            def remove_job(self, jid):
                self.removed.append(jid)
                self.jobs.pop(jid, None)

            def get_jobs(self):
                return [SimpleNamespace(id=k) for k in self.jobs]

        s._scheduler = FakeSched()
        monkeypatch.setattr(s, "_sync_next_run", lambda *a, **k: None)  # 不碰真库
        monkeypatch.setattr(sched_mod, "SessionLocal", lambda: FakeDb())  # remove 分支不碰真库
        return s

    def test_configured_plan_registers_plan_job(self, svc):
        svc.upsert_plan_job(_plan(schedule_type="interval", schedule_interval_minutes=5))
        assert "plan-3" in svc._scheduler.jobs

    def test_remove_plan_job_clears_next_run_at(self, monkeypatch):
        """移除 job 连带清 next_run_at：关开关/清定时后「下次」不再残留误导"""
        s = SchedulerService()
        s._scheduler = SimpleNamespace(remove_job=lambda jid: None)
        plan = _plan(next_run_at="2026-10-27 23:58")
        db = FakeDb({sched_mod.models.ExecutionPlan: plan})
        monkeypatch.setattr(sched_mod, "SessionLocal", lambda: db)

        s.remove_plan_job(3)

        assert plan.next_run_at is None
        assert db.committed == 1 and db.closed

    def test_no_schedule_removes(self, svc):
        svc._scheduler.jobs["plan-3"] = None
        svc.upsert_plan_job(_plan())
        assert "plan-3" not in svc._scheduler.jobs
        assert "plan-3" in svc._scheduler.removed

    def test_schedule_disabled_removes(self, svc):
        svc.upsert_plan_job(_plan(schedule_type="interval", schedule_interval_minutes=5,
                                  schedule_enabled=False))
        assert "plan-3" not in svc._scheduler.jobs

    def test_plan_disabled_removes(self, svc):
        svc.upsert_plan_job(_plan(schedule_type="daily", schedule_daily_time="08:00",
                                  enabled=False))
        assert "plan-3" not in svc._scheduler.jobs


class TestRunPlanJob:
    """方案定时触发编排：SessionLocal/run_plan 打桩；自愈与跳过语义同单用例定时。"""

    @pytest.fixture
    def patched(self, monkeypatch):
        ran, removed = [], []
        monkeypatch.setattr(sched_mod, "run_plan",
                            lambda db, plan, uid, *, trigger_type="plan":
                                ran.append(dict(plan=plan, user_id=uid,
                                                trigger_type=trigger_type)))
        monkeypatch.setattr(sched_mod.scheduler_service, "remove_plan_job", removed.append)
        return SimpleNamespace(ran=ran, removed=removed)

    def _mk_db(self, plan):
        return FakeDb({sched_mod.models.ExecutionPlan: plan})

    def test_happy_path_runs_plan_schedule(self, patched, monkeypatch):
        """正常触发：run_plan(trigger_type=plan_schedule)，执行人归属方案创建者"""
        plan = _plan(id=3, created_by=9)
        db = self._mk_db(plan)
        monkeypatch.setattr(sched_mod, "SessionLocal", lambda: db)

        sched_mod._run_plan_job(3)

        assert patched.ran == [dict(plan=plan, user_id=9, trigger_type="plan_schedule")]
        assert db.closed

    def test_plan_missing_removes_job(self, patched, monkeypatch):
        """方案已删除：移除 job（自愈），不再触发"""
        db = self._mk_db(None)
        monkeypatch.setattr(sched_mod, "SessionLocal", lambda: db)

        sched_mod._run_plan_job(404)

        assert patched.ran == []
        assert patched.removed == [404]

    @pytest.mark.parametrize("kw", [
        dict(enabled=False),
        dict(schedule_enabled=False),
        dict(enabled=False, schedule_enabled=False),
    ])
    def test_switches_off_skip_round(self, patched, monkeypatch, kw):
        """方案总开关/定时开关关闭：跳过本轮（job 去留由 upsert 分流，此处不重复移除）"""
        plan = _plan(**kw)
        monkeypatch.setattr(sched_mod, "SessionLocal", lambda: self._mk_db(plan))

        sched_mod._run_plan_job(3)

        assert patched.ran == []
        assert patched.removed == []

    def test_precheck_failure_swallowed(self, patched, monkeypatch):
        """成员预检失败：打印跳过本轮（自愈语义，不让调度线程崩掉）"""
        plan = _plan(id=3)
        monkeypatch.setattr(sched_mod, "SessionLocal", lambda: self._mk_db(plan))

        def boom(db, plan_, uid, *, trigger_type="plan"):
            raise ValueError("成员「提单」未绑定执行环境，请先在用例列表的「执行环境」列选择")

        monkeypatch.setattr(sched_mod, "run_plan", boom)
        sched_mod._run_plan_job(3)  # 不应抛出


class TestSchedulerDegradation:
    """未安装 APScheduler 的降级行为（沙箱即此形态）。"""

    def test_available_flag_matches_install(self):
        assert sched_mod.scheduler_service.available == sched_mod.APSCHEDULER_AVAILABLE

    def test_unavailable_start_is_noop(self):
        # 未安装时 start 不抛错且不创建调度器（真实启动集成由部署验证）
        if not sched_mod.APSCHEDULER_AVAILABLE:
            svc = SchedulerService()
            svc.start()
            assert svc._scheduler is None
