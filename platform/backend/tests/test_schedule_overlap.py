"""定时任务防重叠与启动对账（质量与可靠性审计 D10，以及「进程重启后执行记录永远停在执行中」）。

- 防重叠：APScheduler 的 max_instances=1 只约束触发函数本身（它把执行提交给线程池
  就返回）。此前间隔小于执行时长时，同一个用例被并发叠加执行（写接口重复提交）。
- 启动对账：进程重启会杀掉执行线程，上一次运行遗留的 running 记录永远等不到收尾。
"""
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
    return SimpleNamespace(case_id=case.id, case_name=case.name, schedule_id=schedule.id)


def _record(db, case_id, *, trigger="schedule", status="running", started=None):
    db.add(models.ExecutionRecord(
        case_id=case_id, status=status, trigger_type=trigger,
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
