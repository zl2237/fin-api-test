"""批量执行「先校验、后建记录」（质量与可靠性审计 D4）。

此前批量执行逐个用例「建记录并提交 → 处理下一个」：后面的用例校验不过时，前面
用例的执行记录已经落库为 running，却永远不会被提交给线程池——报告页永远「执行中」，
这些用例在僵尸阈值内还会被「执行中禁止保存」拦住。

在开启外键约束的 SQLite 上走真实路由函数；只把「提交线程池」换成记录器。
"""
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import models, schemas
from app.routers import executions as executions_router


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)

    @event.listens_for(engine, "connect")
    def _enforce_foreign_keys(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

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
        assert {r.status for r in _records(db)} == {"running"}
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
