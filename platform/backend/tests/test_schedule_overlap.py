"""定时任务防重叠与启动对账（质量与可靠性审计 D10，以及「进程重启后执行记录永远停在执行中」）。

- 防重叠：APScheduler 的 max_instances=1 只约束触发函数本身（它把执行提交给线程池
  就返回）。此前间隔小于执行时长时，同一个用例被并发叠加执行（写接口重复提交）。
  单用例定时与方案定时各有一份执行级检查；单用例的「检查 → 建记录」持用例级锁。
- 启动对账：进程重启会杀掉执行线程，上一次运行遗留的 running 记录永远等不到收尾。
"""
import threading
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import models
from app.crud import executions as exec_domain
from app.services import scheduler as sched_mod


@pytest.fixture()
def engine():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    models.Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture()
def db(engine):
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


@pytest.fixture()
def case(db):
    project = models.Project(name="订单系统")
    db.add(project)
    db.flush()
    env = models.Environment(project_id=project.id, name="test", base_url="http://sut")
    db.add(env)
    db.flush()
    case = models.TestCase(project_id=project.id, name="下单链路", dag_config={"nodes": [], "edges": []})
    db.add(case)
    db.flush()
    # 定时任务上的 env_id 列已废止（执行环境取用例绑定），但仍是必填外键
    schedule = models.TestSchedule(case_id=case.id, env_id=env.id, schedule_type="interval",
                                   interval_minutes=5, enabled=True, created_by=1)
    db.add(schedule)
    db.commit()
    return SimpleNamespace(case_id=case.id, case_name=case.name, schedule_id=schedule.id,
                           project_id=project.id, env_id=env.id)


@pytest.fixture()
def plan(db, case):
    """配了间隔定时的执行方案，成员是上面那个用例"""
    row = models.ExecutionPlan(project_id=case.project_id, name="夜间方案", created_by=1,
                               schedule_type="interval", schedule_interval_minutes=30,
                               schedule_enabled=True, enabled=True)
    db.add(row)
    db.flush()
    db.add(models.ExecutionPlanItem(plan_id=row.id, case_id=case.case_id, run_count=1))
    db.commit()
    return row.id


def _record(db, case_id, *, trigger="schedule", status="running", started=None, plan_id=None):
    db.add(models.ExecutionRecord(
        case_id=case_id, status=status, trigger_type=trigger, plan_id=plan_id,
        started_at=started or datetime.now(), ended_at=datetime.now() if status != "running" else None,
        summary={"total": 1, "passed": 0, "failed": 1},
    ))
    db.commit()


@pytest.fixture()
def launcher(monkeypatch):
    """替身：不真正建记录、不起线程，只记录是否触发"""
    calls = []
    monkeypatch.setattr(sched_mod, "build_launch_plan",
                        lambda db, c, user_id, *, trigger_type="manual", **kw: SimpleNamespace(records=[], specs=[]))
    monkeypatch.setattr(sched_mod, "commit_launch", lambda plans, concurrency=4: calls.append(list(plans)))
    return calls


def _run(engine, schedule_id):
    factory = sessionmaker(bind=engine)
    sched_mod._run_schedule_job(schedule_id)
    return factory()


class TestScheduleOverlap:
    def test_skips_when_previous_scheduled_execution_is_still_running(self, engine, db, case, launcher, monkeypatch):
        _record(db, case.case_id, started=datetime.now() - timedelta(minutes=1))
        monkeypatch.setattr(sched_mod, "SessionLocal", sessionmaker(bind=engine))

        _run(engine, case.schedule_id)

        assert launcher == []
        check = sessionmaker(bind=engine)()
        try:
            # 跳过本轮不记「最近触发时间」
            assert check.query(models.TestSchedule).one().last_run_at is None
        finally:
            check.close()

    def test_launches_when_previous_running_record_is_a_zombie(self, engine, db, case, launcher, monkeypatch):
        """线程失联留下的 running（超过僵尸阈值）不能永久压住这个用例的调度"""
        _record(db, case.case_id, started=datetime.now() - timedelta(hours=7))
        monkeypatch.setattr(sched_mod, "SessionLocal", sessionmaker(bind=engine))

        _run(engine, case.schedule_id)

        assert len(launcher) == 1

    def test_launches_when_only_a_manual_execution_is_running(self, engine, db, case, launcher, monkeypatch):
        _record(db, case.case_id, trigger="manual")
        monkeypatch.setattr(sched_mod, "SessionLocal", sessionmaker(bind=engine))

        _run(engine, case.schedule_id)

        assert len(launcher) == 1

    def test_launches_when_nothing_is_running(self, engine, db, case, launcher, monkeypatch):
        monkeypatch.setattr(sched_mod, "SessionLocal", sessionmaker(bind=engine))

        _run(engine, case.schedule_id)

        assert len(launcher) == 1


class TestConcurrentTriggersOfOneCase:
    def test_second_trigger_waits_for_the_first_to_commit_then_skips(self, engine, db, case, monkeypatch):
        """同一个用例的两个定时任务同时触发（或与「立即执行」撞车）：第二个触发必须等第一个
        建完记录再检查。各查各的话两个都查到「没有在跑」，各自建记录——检查形同虚设。"""
        env_id = db.query(models.TestSchedule).one().env_id
        twin = models.TestSchedule(case_id=case.case_id, env_id=env_id, schedule_type="daily",
                                   daily_time="08:00", enabled=True, created_by=1)
        db.add(twin)
        db.commit()
        first_parked = threading.Event()
        release_first = threading.Event()
        launched = []

        def build(db_, case_, user_id, *, trigger_type="manual", **kwargs):
            if not first_parked.is_set():
                first_parked.set()
                assert release_first.wait(5), "第一个触发一直没被放行"
            _record(db_, case_.id, trigger=trigger_type)  # 真实路径：每条记录一次提交
            launched.append(threading.current_thread().name)
            return SimpleNamespace(records=[], specs=[])

        monkeypatch.setattr(sched_mod, "build_launch_plan", build)
        monkeypatch.setattr(sched_mod, "commit_launch", lambda plans, concurrency=4: None)

        # MySQL / TiDB 的一致性读是快照读：检查之前必须先结束本会话早先的读事务，
        # 否则看不到等锁期间别的触发提交的记录。这里记下每次检查时本会话是否提交过
        commits = {}
        real_factory = sessionmaker(bind=engine)
        real_check = sched_mod._has_running_schedule_execution
        checked_after_commit = []

        def session_factory():
            session = real_factory()
            real_commit = session.commit

            def counted_commit():
                name = threading.current_thread().name
                commits[name] = commits.get(name, 0) + 1
                real_commit()

            session.commit = counted_commit
            return session

        def check(db_, case_id):
            checked_after_commit.append(commits.get(threading.current_thread().name, 0) >= 1)
            return real_check(db_, case_id)

        monkeypatch.setattr(sched_mod, "SessionLocal", session_factory)
        monkeypatch.setattr(sched_mod, "_has_running_schedule_execution", check)
        first = threading.Thread(target=sched_mod._run_schedule_job, args=(case.schedule_id,), name="trigger-1")
        second = threading.Thread(target=sched_mod._run_schedule_job, args=(twin.id,), name="trigger-2")

        first.start()
        assert first_parked.wait(5)
        second.start()
        second.join(0.5)
        assert launched == []  # 第一个还停在建记录之前，第二个被挡在检查外

        release_first.set()
        first.join(5)
        second.join(5)
        assert launched == ["trigger-1"]  # 第二个等第一个提交后才检查：查到在跑，跳过
        assert checked_after_commit == [True, True]
        assert db.query(models.ExecutionRecord).filter(models.ExecutionRecord.status == "running").count() == 1


@pytest.fixture()
def plan_runner(monkeypatch):
    """替身：不真正执行方案，只记录是否触发"""
    calls = []
    monkeypatch.setattr(sched_mod, "run_plan",
                        lambda db, plan, user_id, *, trigger_type="plan": calls.append(trigger_type))
    return calls


class TestPlanScheduleOverlap:
    """方案定时同样防叠加：方案耗时超过间隔时，上一轮还没结束不再起下一轮"""

    def test_skips_round_while_previous_plan_schedule_execution_is_running(self, engine, db, case, plan, plan_runner, monkeypatch):
        _record(db, case.case_id, trigger="plan_schedule", plan_id=plan, started=datetime.now() - timedelta(minutes=1))
        monkeypatch.setattr(sched_mod, "SessionLocal", sessionmaker(bind=engine))

        sched_mod._run_plan_job(plan)

        assert plan_runner == []

    def test_launches_when_previous_plan_schedule_execution_has_finished(self, engine, db, case, plan, plan_runner, monkeypatch):
        _record(db, case.case_id, trigger="plan_schedule", plan_id=plan, status="failed",
                started=datetime.now() - timedelta(minutes=1))
        monkeypatch.setattr(sched_mod, "SessionLocal", sessionmaker(bind=engine))

        sched_mod._run_plan_job(plan)

        assert plan_runner == ["plan_schedule"]

    def test_launches_when_only_a_manual_plan_run_is_running(self, engine, db, case, plan, plan_runner, monkeypatch):
        _record(db, case.case_id, trigger="plan", plan_id=plan)
        monkeypatch.setattr(sched_mod, "SessionLocal", sessionmaker(bind=engine))

        sched_mod._run_plan_job(plan)

        assert plan_runner == ["plan_schedule"]


class TestStartupReconciliation:
    def test_stale_running_records_are_failed_with_reason(self, engine, db, case):
        """上次进程遗留的 running → failed，原因写进摘要，原有摘要字段保留，用例最近执行状态同步"""
        _record(db, case.case_id, started=datetime.now() - timedelta(hours=1))
        _record(db, case.case_id, started=datetime.now() - timedelta(hours=2))
        _record(db, case.case_id, status="success", started=datetime.now() - timedelta(hours=3))

        count = exec_domain.fail_stale_running_executions(db)

        assert count == 2
        records = db.query(models.ExecutionRecord).order_by(models.ExecutionRecord.id).all()
        assert [r.status for r in records] == ["failed", "failed", "success"]
        for record in records[:2]:
            assert record.summary["error"] == exec_domain.INTERRUPTED_BY_RESTART
            assert record.summary["total"] == 1  # 原有字段不被覆盖
            assert record.ended_at is not None
            db.refresh(record)
            assert record.status == "failed"  # 已提交，不只是内存态
        case_row = db.query(models.TestCase).one()
        assert case_row.last_exec_status == "failed"
        assert exec_domain.fail_stale_running_executions(db) == 0  # 幂等

    def test_app_startup_reports_reconciled_count(self, engine, db, case, monkeypatch, capsys):
        from app import main as app_main

        _record(db, case.case_id)
        _record(db, case.case_id)
        monkeypatch.setattr(app_main, "SessionLocal", sessionmaker(bind=engine))

        app_main._reconcile_running_executions()

        assert "[启动对账] 上次运行遗留 2 条执行中记录" in capsys.readouterr().out
        check = sessionmaker(bind=engine)()
        try:
            assert check.query(models.ExecutionRecord).filter(models.ExecutionRecord.status == "running").count() == 0
        finally:
            check.close()
