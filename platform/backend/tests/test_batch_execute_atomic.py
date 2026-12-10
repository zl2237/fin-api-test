"""批量执行「先校验、后建记录」（质量与可靠性审计 D4）。

此前批量执行逐个用例「建记录并提交 → 处理下一个」：后面的用例校验不过时，前面
用例的执行记录已经落库为 running，却永远不会被提交给线程池——报告页永远「执行中」，
这些用例在僵尸阈值内还会被「执行中禁止保存」拦住。

在开启外键约束的 SQLite 上走真实路由函数；只把「提交线程池」换成记录器。
"""
import threading
import time

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import sessionmaker

from app import models, schemas
from app.runtime import execution as runner
from app.runtime.execution import LaunchSubmitError
from app.routers import executions as executions_router


@pytest.fixture()
def db(make_sqlite_engine):
    engine = make_sqlite_engine()

    models.Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


@pytest.fixture()
def user(db):
    u = models.User(username="alice", password_hash="x", name="Alice", role="member")
    db.add(u)
    db.commit()
    return u


@pytest.fixture()
def env(db):
    project = models.Project(name="订单系统")
    db.add(project)
    db.flush()
    e = models.Environment(project_id=project.id, name="test", base_url="http://sut")
    db.add(e)
    db.commit()
    return e


@pytest.fixture()
def launched(monkeypatch):
    """替身：记录 commit_launch 收到的 plan，不起线程"""
    calls = []
    monkeypatch.setattr(executions_router, "commit_launch",
                        lambda plans, concurrency=4: calls.append([list(plans), concurrency]))
    return calls


def _case(db, env, name, *, bind_env=True, bind_dataset=True):
    case = models.TestCase(project_id=env.project_id, name=name, dag_config={"nodes": [], "edges": []},
                           env_id=env.id if bind_env else None)
    db.add(case)
    db.flush()
    if bind_dataset:
        ds = models.DataSet(project_id=env.project_id, case_id=case.id, name=f"{name}-数据", bound=True)
        db.add(ds)
        db.flush()
        db.add(models.DataSetRow(dataset_id=ds.id, row_index=1, data={"nodes": {}}))
    db.commit()
    return case


def _records(db):
    return db.query(models.ExecutionRecord).order_by(models.ExecutionRecord.id).all()


class TestBatchExecuteValidateFirst:
    def test_invalid_member_leaves_no_records(self, db, user, env, launched):
        """A 可执行、B 没绑环境：整批拒绝，A 不能留下一条永远不会执行的 running 记录"""
        good = _case(db, env, "可执行用例")
        bad = _case(db, env, "没绑环境的用例", bind_env=False)

        with pytest.raises(HTTPException) as exc:
            executions_router.batch_execute(
                schemas.BatchExecutionCreate(case_ids=[good.id, bad.id], counts=None, concurrency=4), db, user)

        assert exc.value.status_code == 400
        assert "没绑环境的用例" in exc.value.detail
        assert _records(db) == []
        assert launched == []

    @pytest.mark.parametrize("problem", ["no_dataset", "empty_dataset"])
    def test_every_kind_of_unexecutable_member_is_caught_before_any_record(self, db, user, env, launched, problem):
        good = _case(db, env, "可执行用例")
        bad = _case(db, env, "问题用例", bind_dataset=(problem != "no_dataset"))
        if problem == "empty_dataset":
            db.query(models.DataSetRow).filter(models.DataSetRow.dataset_id.in_(
                [d.id for d in db.query(models.DataSet).filter(models.DataSet.case_id == bad.id)])).delete()
        db.commit()

        with pytest.raises(HTTPException) as exc:
            executions_router.batch_execute(
                schemas.BatchExecutionCreate(case_ids=[good.id, bad.id], counts=None, concurrency=4), db, user)

        assert exc.value.status_code == 400
        assert _records(db) == []
        assert launched == []

    def test_valid_batch_creates_records_then_launches(self, db, user, env, launched):
        a = _case(db, env, "用例A")
        b = _case(db, env, "用例B")

        returned = executions_router.batch_execute(
            schemas.BatchExecutionCreate(case_ids=[a.id, b.id], counts=[2, 1], concurrency=2), db, user)

        assert [r.case_id for r in returned] == [a.id, a.id, b.id]
        assert {r.status for r in _records(db)} == {"queued"}   # 先排队，真正开跑才变执行中
        assert len(launched) == 1 and launched[0][1] == 2  # 一次提交，并发数透传
        assert sum(len(plan.records) for plan in launched[0][0]) == 3

    def test_submit_failure_marks_records_failed_instead_of_leaving_running(self, db, user, env, monkeypatch):
        """线程池提交失败（如起不了线程）：记录不能停在 running——当场收尾成失败"""
        case = _case(db, env, "用例A")

        def boom(plans, concurrency=4):
            raise RuntimeError("can't start new thread")

        monkeypatch.setattr(executions_router, "commit_launch", boom)
        with pytest.raises(RuntimeError, match="can't start new thread"):
            executions_router.batch_execute(
                schemas.BatchExecutionCreate(case_ids=[case.id], counts=None, concurrency=4), db, user)

        records = _records(db)
        assert [r.status for r in records] == ["failed"]
        assert records[0].summary["error"].startswith("执行提交失败")
        assert records[0].ended_at is not None


class TestPlanSubmitFailure:
    def test_plan_submit_failure_marks_records_failed(self, db, user, env, monkeypatch):
        """方案执行走同一个发射入口：线程池提交失败时同样不能留下 running 记录"""
        from app.services import plan_executor

        case = _case(db, env, "成员用例")
        plan = models.ExecutionPlan(project_id=env.project_id, name="夜间方案")
        db.add(plan)
        db.flush()
        db.add(models.ExecutionPlanItem(plan_id=plan.id, case_id=case.id, run_count=1))
        db.commit()

        def boom(plans, concurrency=4):
            raise RuntimeError("can't start new thread")

        monkeypatch.setattr(plan_executor, "commit_launch", boom)
        with pytest.raises(RuntimeError, match="can't start new thread"):
            plan_executor.run_plan(db, plan, user.id)

        records = db.query(models.ExecutionRecord).all()
        assert [r.status for r in records] == ["failed"]
        assert records[0].summary["error"].startswith("执行提交失败")
        assert db.query(models.TestCase).one().last_exec_status == "failed"
        assert db.query(models.ExecutionPlan).one().last_run_at is None  # 没真正跑起来，不记最近执行时间


class _PoolOutOfThreads:
    """线程池替身：前 ok 次 submit 成功，之后起不了线程（系统线程耗尽）。不执行任何任务。"""

    def __init__(self, ok):
        self.ok = ok
        self.shutdown_calls = 0

    def submit(self, fn, *args):
        if self.ok <= 0:
            raise RuntimeError("can't start new thread")
        self.ok -= 1

    def shutdown(self, wait=True):
        self.shutdown_calls += 1


@pytest.fixture()
def legacy_pool(monkeypatch):
    """执行主管关着（EXECUTION_SUPERVISOR=false）：退回「每批一个线程池」的旧做法。
    下面几条测的就是这条退路——记录一建就是 running，提交中途可能失败"""
    from dataclasses import replace

    from app.core.settings import settings
    from app.crud import executions as exec_domain
    from app.runtime import launch

    legacy = replace(settings, execution_supervisor=False)
    monkeypatch.setattr(exec_domain, "settings", legacy)  # 记录初始状态
    monkeypatch.setattr(launch, "settings", legacy)       # 提交走旧线程池


class TestSubmitFailsMidway:
    """提交进行到一半失败：已提交的记录有线程在跑，只收尾没提交的那些。

    此前只要提交抛错，整批记录（包括已经在执行的）都被标成失败。"""

    @pytest.mark.parametrize("submitted,expected", [
        (1, ["running", "failed", "failed"]),      # 已提交的有线程在跑：不动
        (2, ["running", "running", "failed"]),
        (0, ["failed", "failed", "failed"]),  # 一条都没提交出去：整批收尾
    ])
    def test_only_records_never_submitted_are_failed(self, db, user, env, legacy_pool, monkeypatch, submitted, expected):
        cases = [_case(db, env, name) for name in ("用例A", "用例B", "用例C")]
        pool = _PoolOutOfThreads(submitted)
        monkeypatch.setattr(runner, "ThreadPoolExecutor", lambda **kwargs: pool)

        with pytest.raises(LaunchSubmitError) as exc:
            executions_router.batch_execute(
                schemas.BatchExecutionCreate(case_ids=[c.id for c in cases], counts=None, concurrency=4), db, user)

        assert exc.value.submitted == submitted
        assert "can't start new thread" in str(exc.value)
        assert [r.status for r in _records(db)] == expected
        for record in (r for r in _records(db) if r.status == "failed"):
            assert record.summary["error"].startswith("执行提交失败")
            assert record.ended_at is not None
        assert pool.shutdown_calls == 1  # 中途失败也要关闭线程池，否则它永远不会被回收

    def test_submit_error_keeps_the_cause_for_callers(self, db, user, env, legacy_pool, monkeypatch):
        """调用方按 RuntimeError 处理提交失败：包装后类型不变、原因不丢"""
        case = _case(db, env, "用例A")
        monkeypatch.setattr(runner, "ThreadPoolExecutor", lambda **kwargs: _PoolOutOfThreads(0))

        with pytest.raises(RuntimeError, match="can't start new thread"):
            executions_router.batch_execute(
                schemas.BatchExecutionCreate(case_ids=[case.id], counts=None, concurrency=4), db, user)

    def test_real_pool_executes_every_submitted_spec(self, monkeypatch):
        """正常路径不受影响：每条 spec 恰好被执行一次（并发数小于条数时排队执行）"""
        done = []
        threads_before = {t.ident for t in threading.enumerate()}
        monkeypatch.setattr(runner, "run_execution_background",
                            lambda execution_id, *_args: done.append(execution_id))
        specs = [runner.ExecutionSpec(execution_id=i, case_id=1, env_id=1) for i in range(6)]

        runner.submit_batch_execution(specs, concurrency=3)

        deadline = time.time() + 10
        while len(done) < 6 and time.time() < deadline:
            time.sleep(0.01)
        assert sorted(done) == list(range(6))
        _wait_for_new_threads_to_exit(threads_before)

    def test_the_fallback_pool_hands_the_resume_plan_to_the_execution(self, monkeypatch):
        """执行主管关着时的续跑同样从没跑完的节点接着跑：旧做法的线程池把 spec 里的续跑起点
        原样交给执行入口。取消信号传 None——这条退路没有信号通道，执行线程退回查库里的终止标志"""
        seen = []
        threads_before = {t.ident for t in threading.enumerate()}
        monkeypatch.setattr(runner, "run_execution_background", lambda *args: seen.append(args))
        specs = [runner.ExecutionSpec(execution_id=5, case_id=1, env_id=2, dataset_row={"nodes": {}},
                                     resume={"start_node": "n2", "suppress_notify": True})]

        runner.submit_batch_execution(specs, concurrency=1)

        deadline = time.time() + 10
        while len(seen) < 1 and time.time() < deadline:
            time.sleep(0.01)
        assert seen == [(5, 1, 2, {"nodes": {}}, {"start_node": "n2", "suppress_notify": True})]
        _wait_for_new_threads_to_exit(threads_before)


def _wait_for_new_threads_to_exit(before: set[int]) -> None:
    """等本次新起的线程退出再返回（conftest 不许测试留下还在跑的线程）。
    线程池关掉之后，工作线程还要再过一瞬间才真正退出。这是全套里故意用真实线程池的两条测试"""
    deadline = time.time() + 10
    while any(t.is_alive() and t.ident not in before for t in threading.enumerate()) and time.time() < deadline:
        time.sleep(0.01)
    assert not [t for t in threading.enumerate() if t.is_alive() and t.ident not in before]
