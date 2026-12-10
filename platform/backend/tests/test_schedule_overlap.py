"""定时任务防重叠与启动对账（质量与可靠性审计 D10，以及「进程重启后执行记录永远停在执行中」）。

- 防重叠：APScheduler 的 max_instances=1 只约束触发函数本身（它把执行提交给线程池
  就返回）。此前间隔小于执行时长时，同一个用例被并发叠加执行（写接口重复提交）。
  「这个用例有没有定时触发、还没结束的执行」按用例算，不分触发源（单用例定时、方案定时一起算）；
  「检查 → 建记录」都持成员用例的发射锁：单用例定时持一把，方案定时同时持有全部成员的。
- 启动对账：进程重启会杀掉执行线程，上一次运行遗留的 running 记录永远等不到收尾。
"""
import logging
import threading
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker

from app import models
from app.crud import executions as exec_domain
from app.services import scheduler as sched_mod


@pytest.fixture()
def engine(make_sqlite_engine):
    engine = make_sqlite_engine()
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
def launchable(db, case):
    """让这个用例真的建得出执行记录：绑定环境 + 一套单行数据集"""
    testcase = db.get(models.TestCase, case.case_id)
    testcase.env_id = case.env_id
    dataset = models.DataSet(project_id=case.project_id, case_id=case.case_id, name="默认数据集", bound=True)
    db.add(dataset)
    db.flush()
    db.add(models.DataSetRow(dataset_id=dataset.id, row_index=1, data={"nodes": {}}))
    db.commit()
    return case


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
        started_at=started or datetime.now(),
        ended_at=datetime.now() if status not in ("running", "queued") else None,
        summary={"total": 1, "passed": 0, "failed": 1},
    ))
    db.commit()


@pytest.fixture()
def launcher(monkeypatch):
    """替身：不真正建记录、不起线程，只记录是否触发"""
    calls = []
    monkeypatch.setattr(sched_mod, "build_launch_plans",
                        lambda db, user_id, members, **kw: [SimpleNamespace(records=[], specs=[])])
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

        def build(db_, user_id, members, *, trigger_type="manual", **kwargs):
            if not first_parked.is_set():
                first_parked.set()
                assert release_first.wait(5), "第一个触发一直没被放行"
            _record(db_, members[0].case.id, trigger=trigger_type)  # 真实路径：每条记录一次提交
            launched.append(threading.current_thread().name)
            return [SimpleNamespace(records=[], specs=[])]

        monkeypatch.setattr(sched_mod, "build_launch_plans", build)
        monkeypatch.setattr(sched_mod, "commit_launch", lambda plans, concurrency=4: None)

        # MySQL / TiDB 的一致性读是快照读：检查之前必须先结束本会话早先的读事务，
        # 否则看不到等锁期间别的触发提交的记录。这里记下每次检查时本会话是否提交过
        commits = {}
        real_factory = sessionmaker(bind=engine)
        real_check = sched_mod._scheduled_run_in_flight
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
        monkeypatch.setattr(sched_mod, "_scheduled_run_in_flight", check)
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

    def test_waits_for_a_member_launch_then_checks_with_fresh_eyes(self, engine, db, case, plan, monkeypatch, caplog):
        """同一个用例既挂在单用例定时里、又是这个方案的成员，两边同时到点：方案定时等单用例定时
        建完记录（它持着成员用例的发射锁）再检查——查到上一轮在跑，这一轮跳过。

        拿到锁之后必须先结束读事务、重新读方案，再去检查。MySQL / TiDB 的一致性读是快照读：
        沿用等锁之前读方案时取的快照，查不到等锁期间提交的记录，防叠加检查就是空转，同一批
        写接口被两个定时叠加执行。SQLite 上看不出区别（读不加锁，随时看得到最新数据），
        所以这里按「读方案 → 提交 → 重读 → 检查」的先后顺序断言"""
        parked, taking_locks, release = threading.Event(), threading.Event(), threading.Event()
        launched, steps = [], defaultdict(list)

        def build(db_, user_id, members, *, trigger_type="manual", **kwargs):
            if not parked.is_set():
                parked.set()                               # 单用例定时：拿着锁，停在建记录之前
                assert release.wait(5), "单用例定时一直没被放行"
            _record(db_, members[0].case.id, trigger=trigger_type)
            launched.append("case-schedule")
            return [SimpleNamespace(records=[], specs=[])]

        real_locks, real_check = sched_mod._case_launch_locks, sched_mod._scheduled_run_in_flight

        @contextmanager
        def locks(case_ids):
            taking_locks.set()                             # 方案定时已经读过一遍方案，正要去拿锁
            with real_locks(case_ids):
                yield

        def check(db_, case_id):
            steps[threading.current_thread().name].append("check")
            return real_check(db_, case_id)

        factory = sessionmaker(bind=engine)

        def session_factory():                             # 记下每个线程里「读方案、提交、检查」的先后
            session, name = factory(), threading.current_thread().name
            real_commit, real_query = session.commit, session.query

            def commit():
                steps[name].append("commit")
                real_commit()

            def query(*args, **kwargs):
                if args[:1] == (models.ExecutionPlan,):
                    steps[name].append("read plan")
                return real_query(*args, **kwargs)

            session.commit, session.query = commit, query
            return session

        monkeypatch.setattr(sched_mod, "SessionLocal", session_factory)
        monkeypatch.setattr(sched_mod, "build_launch_plans", build)
        monkeypatch.setattr(sched_mod, "commit_launch", lambda plans, concurrency=4: None)
        monkeypatch.setattr(sched_mod, "run_plan", lambda *a, **kw: launched.append("plan-schedule"))
        monkeypatch.setattr(sched_mod, "_case_launch_locks", locks)
        monkeypatch.setattr(sched_mod, "_scheduled_run_in_flight", check)
        case_job = threading.Thread(target=sched_mod._run_schedule_job, args=(case.schedule_id,), name="case-schedule")
        plan_job = threading.Thread(target=sched_mod._run_plan_job, args=(plan,), name="plan-schedule")
        with caplog.at_level(logging.INFO, logger="app.services.scheduler"):
            case_job.start()
            assert parked.wait(5)
            plan_job.start()
            assert taking_locks.wait(5)
            plan_job.join(0.3)
            assert launched == []                          # 方案定时被挡在成员用例的锁外
            release.set()
            case_job.join(5)
            plan_job.join(5)

        assert launched == ["case-schedule"]               # 单用例定时建了记录；方案这一轮跳过
        assert steps["plan-schedule"] == ["read plan", "commit", "read plan", "check"]
        assert "上一轮定时执行（#1）尚未结束，跳过本轮" in caplog.text

    def test_rereads_the_plan_after_taking_the_locks(self, engine, db, case, plan, monkeypatch, caplog):
        """等锁期间有人停了这个方案的定时：拿到锁之后重新读方案，这一轮不跑。
        沿用等锁之前读到的那一行（旧快照）的话，用户刚点的「停用」这一轮不生效"""
        with sessionmaker(bind=engine)() as other:
            other.get(models.ExecutionPlan, plan).schedule_enabled = False       # 等锁期间发生的变化
            other.commit()
        # 等锁之前那一次读方案读到的：旧快照，开关还开着。只让第一次读返回它，之后读真实的行
        stale = SimpleNamespace(id=plan, created_by=1, enabled=True, schedule_enabled=True,
                                items=[SimpleNamespace(case_id=case.case_id)])
        factory, events = sessionmaker(bind=engine), []
        real_locks = sched_mod._case_launch_locks

        @contextmanager
        def locks(case_ids):
            events.append("locks")
            with real_locks(case_ids):
                yield

        def session_factory():
            session, first = factory(), []
            real_query = session.query

            def query(*args, **kwargs):
                if args[:1] == (models.ExecutionPlan,) and not first:
                    first.append(1)
                    events.append("read plan (stale)")
                    return SimpleNamespace(filter=lambda *a, **kw: SimpleNamespace(first=lambda: stale))
                if args[:1] == (models.ExecutionPlan,):
                    events.append("read plan")
                return real_query(*args, **kwargs)

            session.query = query
            return session

        ran = []
        monkeypatch.setattr(sched_mod, "SessionLocal", session_factory)
        monkeypatch.setattr(sched_mod, "_case_launch_locks", locks)
        monkeypatch.setattr(sched_mod, "run_plan", lambda *a, **kw: ran.append("plan_schedule"))

        with caplog.at_level(logging.INFO, logger="app.services.scheduler"):
            sched_mod._run_plan_job(plan)

        assert ran == []                                   # 按重新读到的开关：这一轮不跑
        assert events == ["read plan (stale)", "locks", "read plan"]   # 拿锁之后重新读了一遍
        assert "方案/定时开关已关，跳过本轮" in caplog.text


class TestStartupReconciliation:
    def test_stale_running_records_are_interrupted_with_reason(self, engine, db, case):
        """上次进程遗留的 running → interrupted：原因写进摘要、原有摘要字段保留、用例最近执行状态同步。
        不再记成 failed：它不是用例跑出来的失败，而是没跑完——可以续跑"""
        _record(db, case.case_id, started=datetime.now() - timedelta(hours=1))
        _record(db, case.case_id, started=datetime.now() - timedelta(hours=2))
        _record(db, case.case_id, status="success", started=datetime.now() - timedelta(hours=3))

        count = exec_domain.fail_stale_running_executions(db)

        assert count == 2
        records = db.query(models.ExecutionRecord).order_by(models.ExecutionRecord.id).all()
        assert [r.status for r in records] == ["interrupted", "interrupted", "success"]
        for record in records[:2]:
            assert record.summary["error"] == exec_domain.INTERRUPTED_BY_RESTART
            assert record.summary["total"] == 1  # 原有字段不被覆盖
            assert record.ended_at is not None
            db.refresh(record)
            assert record.status == "interrupted"  # 已提交，不只是内存态
        case_row = db.query(models.TestCase).one()
        assert case_row.last_exec_status == "interrupted"
        assert exec_domain.fail_stale_running_executions(db) == 0  # 幂等

    def test_records_left_in_the_queue_are_interrupted_too(self, db, case):
        """上次进程重启时还在排队的记录同样等不到线程：标成 interrupted，原因说明「未开始执行」"""
        _record(db, case.case_id, status="queued")

        assert exec_domain.fail_stale_running_executions(db) == 1

        record = db.query(models.ExecutionRecord).one()
        assert (record.status, record.summary["error"]) == ("interrupted", exec_domain.INTERRUPTED_IN_QUEUE)
        assert record.ended_at is not None

    def test_interrupting_a_batch_leaves_final_records_alone(self, db, case):
        """优雅停机时把一批执行标成 interrupted：已经自己结束的、或被终止的不动"""
        for status in ("success", "terminated", "running", "queued"):
            _record(db, case.case_id, status=status)

        by_status = {r.status: r.id for r in db.query(models.ExecutionRecord)}
        changed = exec_domain.interrupt_executions(db, list(by_status.values()),
                                                   running=exec_domain.STOPPED_WHILE_RUNNING,
                                                   queued=exec_domain.STOPPED_IN_QUEUE)

        assert changed == 2
        db.expire_all()
        rows = {r.id: r.status for r in db.query(models.ExecutionRecord)}
        assert rows == {by_status["success"]: "success", by_status["terminated"]: "terminated",
                       by_status["running"]: "interrupted", by_status["queued"]: "interrupted"}
        assert exec_domain.interrupt_executions(db, [by_status["running"]], running="x", queued="x") == 0   # 已是终态：幂等

    def test_app_startup_reports_reconciled_count(self, engine, db, case, monkeypatch, caplog):
        from app import main as app_main

        _record(db, case.case_id)
        _record(db, case.case_id)
        monkeypatch.setattr(app_main, "SessionLocal", sessionmaker(bind=engine))

        with caplog.at_level(logging.INFO, logger="app.main"):
            app_main._reconcile_running_executions()

        assert "[启动对账] 上次运行遗留 2 条未结束的执行记录，已标记为已中断" in caplog.text
        check = sessionmaker(bind=engine)()
        try:
            active = (models.ExecutionRecord.status == "running") | (models.ExecutionRecord.status == "queued")
            assert check.query(models.ExecutionRecord).filter(active).count() == 0
        finally:
            check.close()


class TestQueuedAndQueueFull:
    """批次 3：上一轮的执行还在排队也算「尚未结束」；执行队列已满时跳过本轮而不是报错"""

    def test_a_record_still_queued_from_the_previous_round_blocks_this_one(self, engine, db, case, launcher, caplog):
        _record(db, case.case_id, status="queued")          # 上一轮触发的执行还没开跑
        sched_mod.SessionLocal = sessionmaker(bind=engine)   # 调度线程用自己的会话工厂

        with caplog.at_level(logging.INFO, logger="app.services.scheduler"):
            _run(engine, case.schedule_id)

        assert launcher == []
        assert "上一轮定时执行（#1）尚未结束，跳过本轮" in caplog.text   # 点名是哪一条

    def test_plan_schedule_treats_queued_the_same_way(self, engine, db, case, plan, monkeypatch, caplog):
        calls = []
        monkeypatch.setattr(sched_mod, "run_plan", lambda *a, **kw: calls.append(a))
        _record(db, case.case_id, status="queued", trigger="plan_schedule", plan_id=plan)

        with caplog.at_level(logging.INFO, logger="app.services.scheduler"):
            sched_mod.SessionLocal = sessionmaker(bind=engine)
            sched_mod._run_plan_job(plan)

        assert calls == []
        assert "上一轮定时执行（#1）尚未结束，跳过本轮" in caplog.text     # 日志里带上一轮的执行编号

    def test_a_full_queue_skips_the_round_without_raising(self, engine, db, case, launchable, monkeypatch, caplog):
        """队列已满：建记录之前就被拒，一条记录都没留；调度线程只记一条警告，下一轮到点再试。
        走真实的建记录（不换成替身），「一条都没留」才不是空转的断言"""
        from app.runtime import launch

        supervisor = launch.get_supervisor()
        monkeypatch.setattr(supervisor, "_max_workers", 0)
        monkeypatch.setattr(supervisor, "_max_queue", 0)
        with caplog.at_level(logging.WARNING, logger="app.services.scheduler"):
            sched_mod.SessionLocal = sessionmaker(bind=engine)
            sched_mod._run_schedule_job(case.schedule_id)
            with sessionmaker(bind=engine)() as check:
                assert check.query(models.ExecutionRecord).count() == 0
                assert check.get(models.TestSchedule, case.schedule_id).last_run_at is None
        assert "执行队列已满，跳过本轮" in caplog.text

    def test_records_left_behind_by_a_rejected_submit_are_failed_not_left_queued(
            self, engine, db, case, launchable, monkeypatch, caplog):
        """记录已经落库、提交执行时才被拒（「检查放得下」与「提交」之间队列刚好被别的提交占满）：
        这一轮不跑，记录要当场收尾成失败。此前只记了一条日志，记录一直停在「排队中」——
        用例 6 小时内不能保存，这个用例的定时任务也每轮都被「上一轮尚未结束」压住"""
        from app.runtime.supervisor import QueueFull

        def full(plans, concurrency=4):
            raise QueueFull("执行队列已满（等待中 200 条，上限 200 条）")

        monkeypatch.setattr(sched_mod, "commit_launch", full)
        with caplog.at_level(logging.WARNING, logger="app.services.scheduler"):
            sched_mod.SessionLocal = sessionmaker(bind=engine)
            sched_mod._run_schedule_job(case.schedule_id)
            with sessionmaker(bind=engine)() as check:
                records = check.query(models.ExecutionRecord).all()
                assert [(r.status, r.trigger_type) for r in records] == [("failed", "schedule")]   # 真的建过记录
                assert records[0].summary["error"].startswith("执行提交失败")
                assert check.get(models.TestCase, case.case_id).last_exec_status == "failed"
                assert check.get(models.TestSchedule, case.schedule_id).last_run_at is None
        assert "执行队列在提交时被占满" in caplog.text
        assert not exec_domain.running_execution_of(db, case.case_id)      # 不再挡着下一轮 / 保存

    def test_plan_schedule_survives_a_full_queue_too(self, engine, db, case, plan, monkeypatch, caplog):
        from app.runtime.supervisor import QueueFull

        def full(*args, **kwargs):
            raise QueueFull("执行队列已满")

        monkeypatch.setattr(sched_mod, "run_plan", full)
        with caplog.at_level(logging.WARNING, logger="app.services.scheduler"):
            sched_mod.SessionLocal = sessionmaker(bind=engine)
            sched_mod._run_plan_job(plan)                # 不抛异常：APScheduler 的任务线程不会因此报错
        assert "执行队列已满，跳过本轮" in caplog.text


class TestCrossTriggerOverlap:
    """定时防叠加按用例算，不分触发源（REL-18）。

    此前单用例定时、方案定时各管各的：同一个用例既挂在单用例定时里、又出现在某个方案里
    （或出现在两个方案里）时，两边的定时各自查到「我这一路没有在跑」，同一条写接口被并发叠加执行"""

    def test_a_case_schedule_skips_while_a_plan_schedule_is_running_the_same_case(
            self, engine, db, case, plan, launcher, caplog):
        _record(db, case.case_id, trigger="plan_schedule", plan_id=plan, status="running")

        with caplog.at_level(logging.INFO, logger="app.services.scheduler"):
            sched_mod.SessionLocal = sessionmaker(bind=engine)
            sched_mod._run_schedule_job(case.schedule_id)

        assert launcher == []
        assert "上一轮定时执行" in caplog.text

    def test_a_plan_schedule_skips_while_a_case_schedule_is_running_one_of_its_members(
            self, engine, db, case, plan, monkeypatch, caplog):
        calls = []
        monkeypatch.setattr(sched_mod, "run_plan", lambda *a, **kw: calls.append(a))
        _record(db, case.case_id, trigger="schedule", status="queued")

        with caplog.at_level(logging.INFO, logger="app.services.scheduler"):
            sched_mod.SessionLocal = sessionmaker(bind=engine)
            sched_mod._run_plan_job(plan)

        assert calls == []                                   # 整个方案这一轮都不跑
        assert "上一轮定时执行（#1）尚未结束，跳过本轮" in caplog.text     # 日志里带上一轮的执行编号

    def test_a_plan_schedule_skips_while_another_plan_is_running_the_same_case(
            self, engine, db, case, plan, monkeypatch, caplog):
        other = models.ExecutionPlan(project_id=db.get(models.ExecutionPlan, plan).project_id, name="另一个方案",
                                     created_by=1, enabled=True)
        db.add(other)
        db.commit()
        calls = []
        monkeypatch.setattr(sched_mod, "run_plan", lambda *a, **kw: calls.append(a))
        _record(db, case.case_id, trigger="plan_schedule", plan_id=other.id, status="running")

        with caplog.at_level(logging.INFO, logger="app.services.scheduler"):
            sched_mod.SessionLocal = sessionmaker(bind=engine)
            sched_mod._run_plan_job(plan)

        assert calls == []

    def test_run_now_on_a_case_busy_with_another_schedule_of_its_own_is_a_409(self, engine, db, case):
        from app.core.errors import TriggerSkipped

        _record(db, case.case_id, trigger="plan_schedule", plan_id=424242, status="running")
        sched_mod.SessionLocal = sessionmaker(bind=engine)

        with pytest.raises(TriggerSkipped, match="上一轮定时执行尚未结束"):
            sched_mod.run_schedule_now(case.schedule_id)


class TestCaseLaunchLocks:
    def test_locks_are_taken_in_id_order_and_released_on_the_way_out(self, monkeypatch):
        """方案定时要同时持有几个成员用例的发射锁：按 id 升序拿，谁都不会等着别人手里的那把"""
        taken = []
        real = sched_mod._case_launch_lock

        def tracked(case_id):
            taken.append(case_id)
            return real(case_id)

        monkeypatch.setattr(sched_mod, "_case_launch_lock", tracked)
        with sched_mod._case_launch_locks([7, 3, 7, 5]):
            assert taken == [3, 5, 7]                        # 去重、升序

        with pytest.raises(RuntimeError), sched_mod._case_launch_locks([9]):
            raise RuntimeError("建记录时出了错")               # 出错也要把锁放掉

        acquired = []
        thread = threading.Thread(target=lambda: acquired.append(_try_lock(sched_mod._case_launch_lock(9))))
        thread.start()
        thread.join(5)
        assert acquired == [True]


def _try_lock(lock) -> bool:
    got_it = lock.acquire(timeout=2)
    if got_it:
        lock.release()
    return got_it
