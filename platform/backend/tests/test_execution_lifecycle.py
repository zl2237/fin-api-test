"""执行的生命周期（重构路线图批次 3）：排队 → 执行中 → 终态，以及停机、终止时谁能写终态。

- 排队：记录以「排队中」落库，真正开跑才变「执行中」；排队期间被终止的不再执行
- 收尾：终态只在记录仍未结束时写入，终止接口 / 停机先写的 terminated / interrupted 不被汇总覆盖
- 会话纪律（批次 3c-2）：执行线程不再一直持有数据库会话。开跑前的准备、收尾各用一个短会话，
  引擎跑的时候手里没有会话；它要落步骤、看终止标志再各开各的（runtime/persistence.py）
- 停机：排队中的立刻标成已中断，在途的最多等宽限期
- 队列：放不下时请求被拒（429），一条记录都不留
- 配置：并发 / 队列 / 宽限期的校验，多 worker 拒绝启动
"""
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker

from app import main as app_main
from app import models
from app.crud import executions as exec_domain
from app.engine import dag_executor as dag_module
from app.crud.executions import node_bindings_of
from app.engine.dag_executor import DagExecutor, ExecutionOutcome, ResumePlan
from app.engine.orchestration import compute_structure_fingerprint
from app.engine.snapshot import ExecutionSnapshot
from app.runtime import execution as runner
from app.runtime.execution import ExecutionSpec
from app.runtime.persistence import ExecutionStore
from app.core.settings import ConfigError, Settings
from app.runtime import launch
from app.services import execution_launcher as launcher
from app.services import plan_executor
from app.services import replay_service
from app.services.scheduler import scheduler_service
from tests.test_execute_node import StubHttpClient

MINIMAL = {"JWT_SECRET_KEY": "k" * 32, "DB_PASSWORD": "secret"}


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


def _record(db, **overrides):
    values = dict(case_id=None, env_id=None, user_id=1)
    values.update(overrides)
    return exec_domain.create_execution(db, **values)


def _wait_until(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


# ==================== 排队 ====================
class TestBeginExecution:
    def test_a_queued_record_becomes_running_and_the_clock_starts_when_it_really_begins(self, db):
        record = _record(db)
        before = datetime.now()
        assert record.status == "queued"

        assert exec_domain.begin_execution(db, record.id) is True

        db.refresh(record)
        assert record.status == "running"
        assert record.started_at >= before          # 耗时从真正开跑算，排队等待不计入

    def test_a_record_terminated_while_queued_is_not_started(self, db):
        record = _record(db)
        record.status, record.ended_at = "terminated", datetime.now()
        db.commit()

        assert exec_domain.begin_execution(db, record.id) is False

        db.refresh(record)
        assert record.status == "terminated"       # 终止接口写的终态和原因原样保留

    @pytest.mark.parametrize("status", ["failed", "success", "interrupted"])
    def test_any_final_record_is_left_alone(self, db, status):
        record = _record(db)
        record.status = status
        db.commit()
        assert exec_domain.begin_execution(db, record.id) is False

    def test_the_legacy_mode_still_begins_from_running(self, db, monkeypatch):
        monkeypatch.setattr(exec_domain, "settings", replace(exec_domain.settings, execution_supervisor=False))
        record = _record(db)
        assert record.status == "running"
        assert exec_domain.begin_execution(db, record.id) is True

    def test_a_termination_landing_just_before_the_start_is_not_overwritten(self, db, engine):
        """工作线程读到记录（排队中）之后、落「执行中」之前，终止接口先提交了：开跑是带条件的写入，
        改不动已终止的行——这条执行不开跑。无条件写入的话，接口回了「已终止」、执行却照常跑完"""
        record = _record(db)
        assert record.status == "queued"                # 工作线程刚读到的
        with sessionmaker(bind=engine)() as other:      # 另一个会话：终止接口
            other.execute(models.ExecutionRecord.__table__.update()
                          .where(models.ExecutionRecord.id == record.id)
                          .values(status="terminated", ended_at=datetime.now(),
                                  summary={"error": "用户 tester 手动终止"}))
            other.commit()
        assert record.status == "queued"                # 工作线程内存里还是排队中

        assert exec_domain.begin_execution(db, record.id) is False

        assert (record.status, record.summary["error"]) == ("terminated", "用户 tester 手动终止")


def _outcome(status="success", **summary):
    values = {"total": 0, "passed": 0, "failed": 0, "leftover": []}
    values.update(summary)
    return ExecutionOutcome(status=status, summary=values, ended_at=datetime.now())


def _resumable_report(db, case_id, env_id, *, status, summary):
    """一条可以续跑的记录：带编排指纹、绑了有行的数据集（续跑入口的两项前置）"""
    case = db.get(models.TestCase, case_id)
    dataset = models.DataSet(project_id=case.project_id, case_id=case_id, name="下单-数据", bound=True)
    db.add(dataset)
    db.flush()
    db.add(models.DataSetRow(dataset_id=dataset.id, row_index=1, data={"nodes": {}}))
    record = _record(db, case_id=case_id, env_id=env_id)
    record.status, record.summary, record.dataset_id = status, summary, dataset.id
    record.orchestration_fingerprint = compute_structure_fingerprint(case.dag_config, node_bindings_of(db, case_id))
    db.commit()
    return record


class TestRunExecutionBackground:
    """一条执行从排队结束到收尾的编排（runtime/execution.py）。真正干活的执行器换成替身——
    这里只看编排：状态怎么流转、执行器拿到什么、收尾写没写对"""

    @pytest.fixture()
    def wired(self, db, monkeypatch):
        """后台线程用的会话工厂（runtime.execution.SessionLocal）：指到同一个内存库"""
        project = models.Project(name="订单系统")
        db.add(project)
        db.flush()
        env = models.Environment(project_id=project.id, name="test", base_url="http://sut")
        case = models.TestCase(project_id=project.id, name="提单用例", env_id=env.id,
                              dag_config={"nodes": [], "edges": []})
        db.add_all([env, case])
        db.commit()
        monkeypatch.setattr(runner, "SessionLocal", sessionmaker(bind=db.get_bind()))
        return SimpleNamespace(case_id=case.id, env_id=env.id, project_id=project.id)

    def _engine_stand_in(self, monkeypatch, execute):
        """执行器替身：记下拿到的快照和出口，execute 交给调用方给的函数"""
        seen = []

        def stand_in(snapshot, store, **kwargs):
            seen.append(SimpleNamespace(snapshot=snapshot, store=store, kwargs=kwargs))
            return SimpleNamespace(execute=execute)

        monkeypatch.setattr(runner, "DagExecutor", stand_in)
        return seen

    def test_a_record_terminated_while_queued_never_reaches_the_executor(self, wired, db, monkeypatch):
        record = _record(db, case_id=wired.case_id, env_id=wired.env_id)
        record.status, record.ended_at = "terminated", datetime.now()
        record.summary = {"error": "用户 tester 手动终止"}
        db.commit()
        executors = []
        monkeypatch.setattr(runner, "DagExecutor", lambda *args, **kwargs: executors.append(kwargs))

        runner.run_execution_background(record.id, wired.case_id, wired.env_id)

        assert executors == []
        db.expire_all()
        assert (record.status, record.summary) == ("terminated", {"error": "用户 tester 手动终止"})

    def test_a_record_deleted_while_queued_is_simply_not_run(self, wired, db, monkeypatch):
        """记录在排队期间被清理了：什么也不做，也不抛错"""
        record = _record(db, case_id=wired.case_id, env_id=wired.env_id)
        record_id = record.id
        db.delete(record)
        db.commit()
        executors = []
        monkeypatch.setattr(runner, "DagExecutor", lambda *args, **kwargs: executors.append(kwargs))

        runner.run_execution_background(record_id, wired.case_id, wired.env_id)   # 不抛错

        assert executors == []

    def test_the_record_is_running_by_the_time_the_engine_sees_it(self, wired, db, monkeypatch):
        """真正开跑的那一刻记录已经是「执行中」并且提交了：列表页立刻从「排队中」变成「执行中」"""
        record = _record(db, case_id=wired.case_id, env_id=wired.env_id)
        seen = []

        def look(execution_id):
            with runner.SessionLocal() as session:        # 另开一个会话看：像列表页的请求那样
                seen.append(session.get(models.ExecutionRecord, execution_id).status)
            return _outcome()

        self._engine_stand_in(monkeypatch, look)

        runner.run_execution_background(record.id, wired.case_id, wired.env_id)

        assert seen == ["running"]

    def test_the_engine_is_given_a_snapshot_and_a_store_taken_right_before_the_run(
            self, wired, db, monkeypatch):
        """开跑前读出快照，交给执行器的是它（纯数据，不是 ORM 对象），用例的节点配置和接口定义都在里面；
        落库的出口绑在这条执行上。「之后改配置进不了这一条执行」本身由 tests/test_snapshot.py
        的端到端用例验证"""
        record = _record(db, case_id=wired.case_id, env_id=wired.env_id)
        api = models.ApiDefinition(project_id=wired.project_id, name="下单", code="order_create", method="POST",
                                   path="/order/create", request_template={}, headers_template={})
        db.add(api)
        db.flush()
        db.add(models.CaseNodeConfig(case_id=wired.case_id, node_id="n1", api_id=api.id))
        db.commit()
        seen = self._engine_stand_in(monkeypatch, lambda execution_id: _outcome(passed=1))

        runner.run_execution_background(record.id, wired.case_id, wired.env_id)

        (handed,) = seen
        snapshot, store = handed.snapshot, handed.store
        assert isinstance(snapshot, ExecutionSnapshot) and isinstance(store, ExecutionStore)
        assert (snapshot.case.id, snapshot.env.id) == (wired.case_id, wired.env_id)
        assert snapshot.api(snapshot.node_config("n1").api_id).path == "/order/create"   # 节点配置、接口定义都在
        assert store.execution_id == record.id
        assert (handed.kwargs["resume"], handed.kwargs["cancellation"]) == (None, None)
        db.expire_all()
        assert (record.status, record.summary["passed"]) == ("success", 1)   # 执行器交回来的结果落进了记录

    def test_the_clock_and_the_fingerprint_are_written_when_the_run_really_starts(self, wired, db, monkeypatch):
        """记录建好之后排了一会儿才轮到线程（旧做法下串行批次里排在后面的就是）：耗时从真正开跑算，
        排队等待不计入；编排结构指纹从开跑起就在记录上——第一步还没落库就被停机打断的，续跑也找得到依据
        （此前两者都要等收尾才落库）"""
        record = _record(db, case_id=wired.case_id, env_id=wired.env_id)
        api = models.ApiDefinition(project_id=wired.project_id, name="下单", code="order_create", method="POST",
                                   path="/order/create", request_template={}, headers_template={})
        db.add(api)
        db.flush()
        db.add(models.CaseNodeConfig(case_id=wired.case_id, node_id="n1", api_id=api.id))
        db.commit()
        submitted_at = datetime.now() - timedelta(hours=1)      # 排队等了一小时
        record.started_at, record.orchestration_fingerprint = submitted_at, None
        db.commit()
        self._engine_stand_in(monkeypatch, lambda execution_id: _outcome())

        runner.run_execution_background(record.id, wired.case_id, wired.env_id)

        db.expire_all()
        assert record.started_at > submitted_at + timedelta(minutes=59)
        # 和续跑入口重算用的是同一批绑定行（ crud 的 node_bindings_of）：两边对不上的话，
        # 这条执行产生的报告每次续跑都会被「编排结构已变更」拒掉
        assert record.orchestration_fingerprint == compute_structure_fingerprint(
            db.get(models.TestCase, wired.case_id).dag_config, node_bindings_of(db, wired.case_id))
        assert node_bindings_of(db, wired.case_id) == [("n1", api.id)]

    def test_a_crash_inside_the_engine_fails_the_record_instead_of_leaving_it_running(self, wired, db, monkeypatch):
        record = _record(db, case_id=wired.case_id, env_id=wired.env_id)

        def explode(execution_id):
            raise RuntimeError("pymysql err")

        self._engine_stand_in(monkeypatch, explode)

        runner.run_execution_background(record.id, wired.case_id, wired.env_id)

        db.expire_all()
        assert record.status == "failed"
        assert record.summary["error"] == "pymysql err" and record.ended_at is not None
        assert db.get(models.TestCase, wired.case_id).last_exec_status == "failed"

    def test_a_crash_before_the_engine_starts_fails_the_record_too(self, wired, db, monkeypatch, caplog):
        """开跑前的准备出异常（读快照时数据库断连）：记录同样不能停在「执行中」"""
        record = _record(db, case_id=wired.case_id, env_id=wired.env_id)

        def cannot_read(*_args, **_kwargs):
            raise RuntimeError("Lost connection to MySQL server")

        monkeypatch.setattr(runner, "load_execution_snapshot", cannot_read)

        runner.run_execution_background(record.id, wired.case_id, wired.env_id)

        db.expire_all()
        assert (record.status, record.summary["error"], record.ended_at is not None) == (
            "failed", "Lost connection to MySQL server", True)
        assert db.get(models.TestCase, wired.case_id).last_exec_status == "failed"
        assert "执行 #%s 开跑前出异常" % record.id in caplog.text

    def test_a_crash_while_resuming_an_interrupted_report_keeps_it_resumable(self, wired, db, engine, monkeypatch):
        """被打断的报告没有失败的步骤，续跑的起点靠摘要里「没跑的节点」。续跑时开跑前出了异常：
        原因叠加到原摘要上，不整个换掉——换掉之后这份报告再也续不了（审查抓到的回归）"""
        db.get(models.TestCase, wired.case_id).dag_config = {
            "nodes": [{"id": "n1"}, {"id": "n2"}], "edges": [{"source": "n1", "target": "n2"}]}
        db.commit()
        record = _resumable_report(db, wired.case_id, wired.env_id, status="interrupted",
                                  summary={"total": 2, "passed": 1, "failed": 1, "leftover": ["n2"]})
        _success_step(db, record.id, "n1")                  # 一步都没失败过：n2 只是没跑
        record.status = "queued"                             # 续跑接口受理后的样子（入口只接排队中的）
        db.commit()

        def cannot_read(*_args, **_kwargs):
            raise RuntimeError("Lost connection to MySQL server")

        with monkeypatch.context() as crashed:
            crashed.setattr(runner, "load_execution_snapshot", cannot_read)
            runner.run_execution_background(record.id, wired.case_id, wired.env_id, resume={"start_node": "n2"})

        db.expire_all()
        assert record.status == "failed"
        assert record.summary == {"total": 2, "passed": 1, "failed": 1, "leftover": ["n2"],
                                 "error": "Lost connection to MySQL server"}     # 没跑的节点还在
        launches = []
        monkeypatch.setattr(replay_service, "submit_batch_execution",
                           lambda specs, concurrency=4: launches.append(list(specs)))
        replay_service.resume_execution_async(db, SimpleNamespace(id=1, username="tester"), record.id)
        assert [spec.resume["start_node"] for (spec,) in launches] == ["n2"]       # 还能再续跑

    def test_the_engine_gets_the_resume_plan_and_the_context_of_the_prefix(self, wired, db, monkeypatch):
        """续跑：引擎拿到运行时定好的计划（从拓扑序第几个起、有没有可重放的快照）和前缀步骤的上下文"""
        db.get(models.TestCase, wired.case_id).dag_config = {
            "nodes": [{"id": "n1"}, {"id": "n2"}], "edges": [{"source": "n1", "target": "n2"}]}
        db.commit()
        record = _record(db, case_id=wired.case_id, env_id=wired.env_id)
        seen = self._engine_stand_in(monkeypatch, lambda execution_id: _outcome())
        seed = {"n1": {"bl_no": "BL1"}}

        runner.run_execution_background(record.id, wired.case_id, wired.env_id,
                                       resume={"start_node": "n2", "context_seed": seed, "suppress_notify": True})

        (handed,) = seen
        assert handed.kwargs["resume"] == ResumePlan(start_index=1, replay=None)   # 没有可重放的快照；起点是第 1 个
        assert handed.kwargs["context_seed"] == seed

    def test_a_resume_that_runs_replaces_the_old_failed_steps(self, wired, db, engine, monkeypatch):
        """续跑真的跑起来了（真实的引擎、真实的落库出口）：这一轮的第一步落库时顶替旧的失败步骤，
        报告时间线收敛为「成功前缀 + 续跑段」"""
        db.get(models.TestCase, wired.case_id).dag_config = {
            "nodes": [{"id": "n1"}, {"id": "n2"}], "edges": [{"source": "n1", "target": "n2"}]}
        api = models.ApiDefinition(project_id=wired.project_id, name="下单", code="order_create", method="POST",
                                   path="/order/create", request_template={}, headers_template={})
        db.add(api)
        db.flush()
        db.add(models.CaseNodeConfig(case_id=wired.case_id, node_id="n2", api_id=api.id))
        db.commit()
        record = _resumable_report(db, wired.case_id, wired.env_id, status="queued",
                                  summary={"total": 2, "passed": 1, "failed": 1, "leftover": []})
        _success_step(db, record.id, "n1")
        _failed_step(db, record.id, "n2")
        db.commit()
        monkeypatch.setattr(dag_module, "build_http_client", lambda env: StubHttpClient(response={"code": 200}))
        monkeypatch.setattr(dag_module, "build_db_client", lambda env: None)
        monkeypatch.setattr(dag_module, "login", lambda client, env: None)

        runner.run_execution_background(record.id, wired.case_id, wired.env_id, {"nodes": {}},
                                       resume={"start_node": "n2", "suppress_notify": True})

        db.expire_all()
        assert (record.status, record.summary) == (
            "success", {"total": 2, "passed": 2, "failed": 0, "leftover": []})
        steps = db.query(models.StepRecord).filter_by(execution_id=record.id).order_by(models.StepRecord.id)
        assert [(s.node_id, s.status, s.resumed) for s in steps] == [
            ("n1", "success", False), ("n2", "success", True)]      # 旧的失败步骤被这一轮的顶替

    def test_what_the_engine_returns_is_what_lands_in_the_record(self, wired, db, engine, monkeypatch):
        """走真实的引擎、真实的落库出口：执行途中看到了终止接口写的标志，交回来的结果写进记录——
        状态是 terminated，「执行到哪」的统计补上了（审计 REL-10）"""
        db.get(models.TestCase, wired.case_id).dag_config = {
            "nodes": [{"id": "n1"}, {"id": "n2"}], "edges": [{"source": "n1", "target": "n2"}]}
        db.commit()
        record = _record(db, case_id=wired.case_id, env_id=wired.env_id)
        monkeypatch.setattr(dag_module, "build_http_client", lambda env: SimpleNamespace(session=None))
        monkeypatch.setattr(dag_module, "build_db_client", lambda env: None)
        monkeypatch.setattr(dag_module, "login", lambda client, env: None)
        monkeypatch.setattr(runner, "send_notify", lambda *args: None)
        ran = []

        def node_ran_then_user_terminated(self, execution_id, node_id, node, replay=None):
            ran.append(node_id)
            with sessionmaker(bind=engine)() as other:      # 另一个会话（终止接口）在第 1 个节点跑完时写了 terminated
                other.get(models.ExecutionRecord, execution_id).status = "terminated"
                other.commit()
            return True, 0

        monkeypatch.setattr(DagExecutor, "_execute_node", node_ran_then_user_terminated)

        runner.run_execution_background(record.id, wired.case_id, wired.env_id)

        db.expire_all()
        assert ran == ["n1"]
        assert record.status == "terminated"
        assert record.summary == {"total": 2, "passed": 1, "failed": 1, "leftover": ["n2"], "error": "手动终止"}

    def test_the_reason_the_terminate_api_wrote_is_kept(self, wired, db, engine, monkeypatch):
        """没有取消信号、引擎只是在节点边界看到库里的终止标志时，它给的原因是笼统的「手动终止」。
        终止接口已经写明了是谁终止的——收尾只补统计，不把这句话换掉"""
        db.get(models.TestCase, wired.case_id).dag_config = {
            "nodes": [{"id": "n1"}, {"id": "n2"}], "edges": [{"source": "n1", "target": "n2"}]}
        db.commit()
        record = _record(db, case_id=wired.case_id, env_id=wired.env_id)
        monkeypatch.setattr(dag_module, "build_http_client", lambda env: SimpleNamespace(session=None))
        monkeypatch.setattr(dag_module, "build_db_client", lambda env: None)
        monkeypatch.setattr(dag_module, "login", lambda client, env: None)
        monkeypatch.setattr(runner, "send_notify", lambda *args: None)

        def node_ran_then_the_user_terminated(self, execution_id, node_id, node, replay=None):
            with sessionmaker(bind=engine)() as other:      # 另一个会话（终止接口）：写了状态，也写了原因
                other.execute(models.ExecutionRecord.__table__.update()
                              .where(models.ExecutionRecord.id == execution_id)
                              .values(status="terminated", ended_at=datetime.now(),
                                      summary={"error": "用户 tester 手动终止"}))
                other.commit()
            return True, 0

        monkeypatch.setattr(DagExecutor, "_execute_node", node_ran_then_the_user_terminated)

        runner.run_execution_background(record.id, wired.case_id, wired.env_id)

        db.expire_all()
        assert (record.status, record.summary) == ("terminated", {
            "total": 2, "passed": 1, "failed": 1, "leftover": ["n2"],         # 「执行到哪」的统计补上了
            "error": "用户 tester 手动终止"})                                   # 原因还是接口写的那句

    def test_no_session_is_held_while_the_case_is_running(self, wired, db, monkeypatch):
        """执行线程不再一直占着一个会话：开跑前的准备用一个、收尾用一个，引擎跑的时候它们都已经关了。
        此前一条执行从头到尾带着同一个会话——长用例的连接一直被占着"""
        db.get(models.TestCase, wired.case_id).dag_config = {
            "nodes": [{"id": "n1"}, {"id": "n2"}], "edges": [{"source": "n1", "target": "n2"}]}
        db.commit()
        record = _record(db, case_id=wired.case_id, env_id=wired.env_id)
        monkeypatch.setattr(dag_module, "build_http_client", lambda env: SimpleNamespace(session=None))
        monkeypatch.setattr(dag_module, "build_db_client", lambda env: None)
        monkeypatch.setattr(dag_module, "login", lambda client, env: None)
        monkeypatch.setattr(runner, "send_notify", lambda *args: None)
        sessions, closed, open_while_running = [], [], []

        def factory():
            session = sessionmaker(bind=db.get_bind())()
            real_close = session.close

            def close():
                closed.append(session)
                real_close()

            session.close = close               # 记下每个会话是什么时候关的
            sessions.append(session)
            return session

        def node(self, execution_id, node_id, node, replay=None):
            open_while_running.append(len(sessions) - len(closed))     # 节点跑着的时候，有几个会话还开着
            return True, 0

        monkeypatch.setattr(runner, "SessionLocal", factory)
        monkeypatch.setattr(DagExecutor, "_execute_node", node)

        runner.run_execution_background(record.id, wired.case_id, wired.env_id)

        assert open_while_running == [0, 0]                     # 引擎跑的时候，编排开的会话都已经关了
        # 准备 1 个 + 收尾 1 个 + 每个节点之前看一次终止标志 2 个
        assert len(sessions) == 4 and len(closed) == 4

    @pytest.fixture()
    def notified(self, monkeypatch):
        calls = []
        monkeypatch.setattr(runner, "send_notify", lambda db, env, case, record: calls.append((env, case, record)))
        return calls

    def _runs_quietly(self, wired, db, monkeypatch, **resume):
        record = _record(db, case_id=wired.case_id, env_id=wired.env_id)
        self._engine_stand_in(monkeypatch, lambda execution_id: _outcome())
        runner.run_execution_background(record.id, wired.case_id, wired.env_id, resume=resume or None)
        return record

    def test_an_ordinary_execution_notifies_with_what_the_snapshot_knows(self, wired, db, monkeypatch, notified):
        record = self._runs_quietly(wired, db, monkeypatch)

        ((env, case, sent_record),) = notified
        assert sent_record.id == record.id and sent_record.status == "success"
        assert (env.name, case.name) == ("test", "提单用例")       # 环境名、用例名取自快照

    def test_the_case_and_the_notification_see_the_final_state_even_if_the_session_keeps_its_objects(
            self, wired, db, engine, monkeypatch, notified):
        """收尾的后两步要的是记录的最终状态。读回它不能靠「提交之后对象过期」这个默认行为：
        会话工厂一旦关掉它（expire_on_commit=False），手里的记录就还是写入前的「执行中」——
        用例的最近执行不回写，通知里说的是一条还在执行的记录"""
        record = _record(db, case_id=wired.case_id, env_id=wired.env_id)
        self._engine_stand_in(monkeypatch, lambda execution_id: _outcome())
        monkeypatch.setattr(runner, "SessionLocal", sessionmaker(bind=engine, expire_on_commit=False))

        runner.run_execution_background(record.id, wired.case_id, wired.env_id)

        ((_, _, sent_record),) = notified
        assert sent_record.status == "success"                    # 通知说的是收尾之后的状态
        db.expire_all()
        assert db.get(models.TestCase, wired.case_id).last_exec_status == "success"

    def test_a_record_deleted_right_after_the_result_lands_is_left_alone(
            self, wired, db, engine, monkeypatch, notified, caplog):
        """结果已经落库、记录随即被删：收尾的后两步（回写用例、通知）发现记录没了就停。
        不抛错——也不是被外层的兜底吞掉的"""
        record = _record(db, case_id=wired.case_id, env_id=wired.env_id)
        self._engine_stand_in(monkeypatch, lambda execution_id: _outcome())
        real_write = runner.write_outcome

        def write_then_someone_deletes_the_record(db, execution_id, *args):
            written = real_write(db, execution_id, *args)
            with sessionmaker(bind=engine)() as other:          # 另一个会话：用户删了这条记录
                other.execute(models.ExecutionRecord.__table__.delete()
                              .where(models.ExecutionRecord.id == execution_id))
                other.commit()
            return written

        monkeypatch.setattr(runner, "write_outcome", write_then_someone_deletes_the_record)

        runner.run_execution_background(record.id, wired.case_id, wired.env_id)

        assert notified == []
        assert "[执行收尾]" not in caplog.text                    # 收尾没有半路出错
        db.expire_all()
        assert db.query(models.ExecutionRecord).count() == 0

    def test_a_plan_member_does_not_notify_one_by_one(self, wired, db, monkeypatch, notified):
        """方案成员不逐条通知：方案收尾发一条聚合通知"""
        record = _record(db, case_id=wired.case_id, env_id=wired.env_id, plan_id=9)
        self._engine_stand_in(monkeypatch, lambda execution_id: _outcome())
        runner.run_execution_background(record.id, wired.case_id, wired.env_id)
        assert notified == []

    def test_a_resume_does_not_notify_one_by_one(self, wired, db, monkeypatch, notified):
        """断点续跑是调试动作：不发企微通知"""
        self._runs_quietly(wired, db, monkeypatch, suppress_notify=True)
        assert notified == []

# ==================== 收尾：谁能写终态 ====================
class _StaleSnapshotDb:
    """会话替身：模拟可重复读下「条件更新如实报告改了 0 行」——库里其实已经是别人写的终态。
    读状态永远返回开跑时的 running；收尾要是去读了它，这个替身记得住"""

    def __init__(self):
        self.commits = self.reads = 0

    def query(self, *_args, **_kwargs):
        db = self

        class _Query:
            def filter(self, *_a, **_kw):
                return self

            def scalar(self):
                db.reads += 1
                return "running"

            def update(self, *_a, **_kw):
                return 0

        return _Query()

    def commit(self):
        self.commits += 1


def _success_step(db, execution_id, node_id):
    now = datetime.now()
    db.add(models.StepRecord(execution_id=execution_id, node_id=node_id, status="success", request_headers={},
                             request_body={}, response_body={}, pre_process=[], post_extract=[], extracted_vars={},
                             started_at=now, ended_at=now))
    db.flush()


def _failed_step(db, execution_id, node_id):
    now = datetime.now()
    db.add(models.StepRecord(execution_id=execution_id, node_id=node_id, status="failed", request_headers={},
                             request_body={}, response_status=500, response_body={"error": "HTTP 500"},
                             pre_process=[], post_extract=[], extracted_vars={}, started_at=now, ended_at=now))
    db.flush()


def _case_with_steps(db, statuses):
    """一条在跑的执行记录：用例按顺序有 statuses 这几个节点，前面标了成功的步骤已落库。
    statuses 形如 (("n1", "success"), ("n2", "success"), ("n3", None))——None 表示这个节点还没跑"""
    project = models.Project(name="订单系统")
    db.add(project)
    db.flush()
    env = models.Environment(project_id=project.id, name="test", base_url="http://sut")
    db.add(env)
    db.flush()
    nodes = [node_id for node_id, _ in statuses]
    case = models.TestCase(project_id=project.id, name="提单改单", env_id=env.id,
                           dag_config={"nodes": [{"id": n} for n in nodes],
                                       "edges": [{"source": a, "target": b} for a, b in zip(nodes, nodes[1:])]})
    db.add(case)
    db.flush()
    record = _record(db, case_id=case.id, env_id=env.id)
    record.status = "running"
    db.commit()
    for node_id, status in statuses:
        if status == "success":
            _success_step(db, record.id, node_id)
    db.commit()
    return record


class TestWritingTheOutcome:
    """收尾只在记录仍未结束时写终态（审计 REL-10：终止会被收尾覆盖）。

    不看读出来的状态，只看带条件的 UPDATE 实际改了几行：读出来的值可能是旧快照
    （MySQL / TiDB 的可重复读），UPDATE 读的才是最新提交的版本。"""

    RESULT = {"total": 3, "passed": 3, "failed": 0, "leftover": []}

    @pytest.fixture()
    def running_record(self, db):
        record = _record(db)
        record.status = "running"
        db.commit()
        return record

    def test_a_record_still_unfinished_gets_its_result(self, db, running_record):
        ended = datetime.now()

        assert exec_domain.write_outcome(db, running_record.id, "success", self.RESULT, ended) is True

        db.expire_all()
        assert (running_record.status, running_record.summary, running_record.ended_at) == ("success", self.RESULT, ended)

    @pytest.mark.parametrize("current", ["terminated", "interrupted"])
    def test_final_state_written_by_someone_else_is_kept(self, db, engine, running_record, current):
        """终止接口 / 停机已经写了终态和原因：收尾的结果不能盖掉它"""
        with sessionmaker(bind=engine)() as other:          # 另一个会话：终止接口 / 停机
            other.execute(models.ExecutionRecord.__table__.update()
                          .where(models.ExecutionRecord.id == running_record.id)
                          .values(status=current, ended_at=datetime.now(), summary={"error": "别人写的原因"}))
            other.commit()

        assert exec_domain.write_outcome(db, running_record.id, "success", self.RESULT, datetime.now()) is False

        db.expire_all()
        assert (running_record.status, running_record.summary) == (current, {"error": "别人写的原因"})

    def test_the_decision_comes_from_the_conditional_update_not_from_a_read(self, running_record):
        """读出来的还是开跑时的旧状态（可重复读的快照），库里却已经是别人写的终态：
        收尾不去读——读出来的值不可信；条件更新改了 0 行就说明已经是终态，保住它"""
        stale = _StaleSnapshotDb()

        assert exec_domain.write_outcome(stale, running_record.id, "success", self.RESULT, datetime.now()) is False

        assert stale.reads == 0

    def test_record_deleted_before_the_end_does_not_break_the_finish(self, db, running_record):
        record_id = running_record.id
        db.execute(models.ExecutionRecord.__table__.delete().where(models.ExecutionRecord.id == record_id))
        db.commit()

        assert exec_domain.write_outcome(db, record_id, "success", self.RESULT, datetime.now()) is False
        runner._finish(db, record_id, _outcome(), snapshot=None, suppress_notify=False)   # 不抛错：没有谁会被覆盖

    def test_termination_seen_during_the_run_gets_its_statistics(self, db, running_record):
        """执行途中自己看到了终止标志：终止接口已经写了 terminated 和原因，引擎交回来的也是 terminated——
        把「执行到哪」的统计补进那条记录"""
        summary = {"total": 3, "passed": 1, "failed": 2, "leftover": ["n2", "n3"], "error": "手动终止"}
        running_record.status, running_record.ended_at = "terminated", datetime.now()
        running_record.summary = {"error": "手动终止"}
        db.commit()

        assert exec_domain.write_outcome(db, running_record.id, "terminated", summary, datetime.now()) is True

        db.expire_all()
        assert (running_record.status, running_record.summary) == ("terminated", summary)

    def test_a_stale_result_cannot_turn_a_terminated_record_into_a_success(self, db, running_record):
        running_record.status, running_record.summary = "terminated", {"error": "手动终止"}
        db.commit()

        assert exec_domain.write_outcome(db, running_record.id, "success", self.RESULT, datetime.now()) is False

        db.expire_all()
        assert (running_record.status, running_record.summary) == ("terminated", {"error": "手动终止"})


class TestMarkingTheStart:
    def test_the_clock_and_the_fingerprint_are_written_on_a_running_record(self, db):
        record = _record(db)
        record.status = "running"
        submitted_at = record.started_at = datetime.now() - timedelta(hours=1)     # 排队等了一小时
        db.commit()

        exec_domain.mark_execution_started(db, record.id, "fp-1")

        with sessionmaker(bind=db.get_bind())() as other:      # 另一个会话读回：真的提交了，不只是内存里的
            saved = other.get(models.ExecutionRecord, record.id)
            assert saved.started_at > submitted_at + timedelta(minutes=59)       # 耗时从真正开跑算
            assert saved.orchestration_fingerprint == "fp-1"

    @pytest.mark.parametrize("status", ["terminated", "interrupted", "success"])
    def test_a_record_that_stopped_meanwhile_is_left_alone(self, db, status):
        """排队结束之后、真正开跑之前被终止 / 中断：不改它的耗时，也不改它的状态"""
        record = _record(db)
        record.status = status
        db.commit()

        exec_domain.mark_execution_started(db, record.id, "fp-1")

        db.expire_all()
        assert (record.status, record.orchestration_fingerprint) == (status, None)

# ==================== 停机 ====================
@pytest.fixture()
def boot(app_client, monkeypatch):
    """启动流程里会碰真实环境的几步换成替身（迁移、调度器），其余照常"""
    monkeypatch.setattr(app_main, "SessionLocal", app_client.factory)
    monkeypatch.setattr(app_main, "init_db", lambda: models.Base.metadata.create_all(app_client.engine))
    monkeypatch.setattr(scheduler_service, "_scheduler", None)
    monkeypatch.setattr(scheduler_service, "start", lambda: setattr(scheduler_service, "_scheduler", object()))
    monkeypatch.setattr(scheduler_service, "shutdown", lambda: setattr(scheduler_service, "_scheduler", None))


def _park_executions(app_client, monkeypatch, count, gate=None, nodes=(), done=0):
    """往执行主管里放 count 条会停住不动的执行：返回放行闸门、已开跑的记录 id 列表和全部记录 id。
    状态流转走真实的 run_execution_background（排队中 → 执行中），只把真正干活的 DagExecutor 换成会等待的替身。
    nodes 给了的话用例有这些节点；done 是第一条记录已经成功落库的前几个节点"""
    gate, started = gate or threading.Event(), []

    class ParkedExecutor:
        def __init__(self, snapshot, store, **kwargs):
            self.execution_id = store.execution_id

        def execute(self, execution_id):
            started.append(self.execution_id)
            gate.wait(10)
            return _outcome()

    monkeypatch.setattr(runner, "DagExecutor", ParkedExecutor)
    with app_client.factory() as db:
        project = models.Project(name="订单系统")
        db.add(project)
        db.flush()
        env = models.Environment(project_id=project.id, name="test", base_url="http://sut")
        db.add(env)
        db.flush()
        case = models.TestCase(project_id=project.id, name="提单用例", env_id=env.id,
                               dag_config={"nodes": [{"id": n} for n in nodes], "edges": []})
        db.add(case)
        db.flush()
        ids = [_record(db, case_id=case.id, env_id=env.id).id for _ in range(count)]
        for node_id in nodes[:done]:
            _success_step(db, ids[0], node_id)
        db.commit()
        case_id, env_id = case.id, env.id
    launch.get_supervisor().submit(
        [ExecutionSpec(execution_id=i, case_id=case_id, env_id=env_id) for i in ids], concurrency=1)
    return gate, started, ids


class TestGracefulShutdown:
    @pytest.mark.usefixtures("own_threads")
    def test_queued_ones_are_interrupted_at_once_and_running_ones_after_the_grace(self, boot, app_client, monkeypatch):
        monkeypatch.setattr(app_main, "settings", replace(app_main.settings, shutdown_grace_seconds=0.2))
        gate = threading.Event()
        try:
            with app_client.client:
                # 启动流程走完之后再放执行进去：否则启动对账会先把它们当成上一个进程的遗留
                gate, started, (first, second) = _park_executions(app_client, monkeypatch, 2, gate,
                                                                   nodes=("n1", "n2"), done=1)
                assert _wait_until(lambda: started == [first])
            # 走出 with：停机流程已经跑完
            with app_client.factory() as db:
                queued, running = db.get(models.ExecutionRecord, second), db.get(models.ExecutionRecord, first)
                # 排队中的：一步没跑，只写原因
                assert (queued.status, queued.summary) == ("interrupted", {"error": exec_domain.STOPPED_IN_QUEUE})
                # 在跑的：补上「跑到哪了」——n1 已通过、n2 没跑。续跑的起点、首页卡片的 1/2 都靠它
                assert (running.status, running.summary) == ("interrupted", {
                    "error": exec_domain.STOPPED_WHILE_RUNNING,
                    "total": 2, "passed": 1, "failed": 1, "leftover": ["n2"]})
                assert queued.ended_at and running.ended_at
            assert launch.get_supervisor().has_room_for(1, 1) is False    # 停机后不再接单
        finally:
            gate.set()
            # 在途的线程自己收完再交给夹具收尾（收尾会关引擎，Linux 上线程还在查库时关就是段错误）
            assert _wait_until(lambda: not launch.get_supervisor().in_flight_ids())

    @pytest.mark.usefixtures("own_threads")
    def test_running_ones_that_finish_within_the_grace_are_not_interrupted(self, boot, app_client, monkeypatch):
        gate = threading.Event()
        monkeypatch.setattr(app_main, "settings", replace(app_main.settings, shutdown_grace_seconds=5))
        with app_client.client:
            _, started, (only,) = _park_executions(app_client, monkeypatch, 1, gate)
            assert _wait_until(lambda: started == [only])
            gate.set()                                   # 在停机之前自己跑完，远早于宽限期

        with app_client.factory() as db:
            record = db.get(models.ExecutionRecord, only)
            assert record.status == "success"          # 自己收了尾；停机没有把它标成中断
            assert "error" not in (record.summary or {})

    def test_nothing_in_flight_logs_zeros(self, boot, app_client, restore_root_logger, capsys):
        capsys.readouterr()
        with app_client.client:
            pass
        assert "[优雅停机] 执行收尾：排队中被中断 0 条，等满 30 秒仍未结束 0 条" in capsys.readouterr().out


# ==================== 队列放不下 ====================
def _seed_launchable_cases(app_client, *names):
    """造几个可以直接执行的用例（同一个项目、同一个环境、各绑定一套单行数据集）"""
    with app_client.factory() as db:
        project = models.Project(name="订单系统")
        db.add(project)
        db.flush()
        env = models.Environment(project_id=project.id, name="test", base_url="http://sut")
        db.add(env)
        db.flush()
        ids = []
        for name in names:
            case = models.TestCase(project_id=project.id, name=name, env_id=env.id,
                                  dag_config={"nodes": [], "edges": []})
            db.add(case)
            db.flush()
            dataset = models.DataSet(project_id=project.id, case_id=case.id, name="默认数据集", bound=True)
            db.add(dataset)
            db.flush()
            db.add(models.DataSetRow(dataset_id=dataset.id, row_index=1, data={"nodes": {}}))
            ids.append(case.id)
        db.commit()
        return SimpleNamespace(case_id=ids[0], ids=ids, env_id=env.id, project_id=project.id)


def _seed_launchable(app_client):
    return _seed_launchable_cases(app_client, "提单用例")


class TestQueueFull:
    @pytest.fixture()
    def no_capacity(self, monkeypatch):
        """4 个线程都占着（登记 4 条在跑的执行，不起线程）、队列长度 0：再来一条就是等待，而等待放不下"""
        supervisor = launch.get_supervisor()
        monkeypatch.setattr(supervisor, "_max_workers", 4)
        monkeypatch.setattr(supervisor, "_max_queue", 0)
        monkeypatch.setattr(supervisor, "_running_ids", supervisor._running_ids | {900001, 900002, 900003, 900004})

    def _assert_rejected(self, response):
        assert response.status_code == 429
        assert response.json()["code"] == "queue_full"
        assert "执行队列已满" in response.json()["detail"]
        assert response.headers["x-request-id"]

    def test_single_execute_is_rejected_and_leaves_no_record(self, app_client, no_capacity):
        refs = _seed_launchable(app_client)

        response = app_client.client.post(f"/api/testcases/{refs.case_id}/execute", json={"case_id": refs.case_id})

        self._assert_rejected(response)
        with app_client.factory() as db:
            assert db.query(models.ExecutionRecord).count() == 0
            assert db.get(models.TestCase, refs.case_id).last_exec_status is None

    def test_batch_execute_is_all_or_nothing(self, app_client, no_capacity):
        refs = _seed_launchable(app_client)

        response = app_client.client.post("/api/testcases/batch-execute", json={"case_ids": [refs.case_id], "counts": [4]})

        self._assert_rejected(response)
        with app_client.factory() as db:
            assert db.query(models.ExecutionRecord).count() == 0   # 不是「前面几条提交、后面失败」

    def test_plan_execution_is_rejected_too(self, app_client, no_capacity):
        refs = _seed_launchable(app_client)
        with app_client.factory() as db:
            plan = models.ExecutionPlan(project_id=refs.project_id, name="夜间方案", concurrency=1)
            db.add(plan)
            db.flush()
            db.add(models.ExecutionPlanItem(plan_id=plan.id, case_id=refs.case_id, run_count=1))
            db.commit()
            plan_id = plan.id

        response = app_client.client.post(f"/api/plans/{plan_id}/execute")

        self._assert_rejected(response)
        with app_client.factory() as db:
            assert db.query(models.ExecutionRecord).count() == 0
            assert db.get(models.ExecutionPlan, plan_id).last_run_at is None

    def test_the_rejected_case_is_not_blocked_from_saving(self, app_client, no_capacity):
        refs = _seed_launchable(app_client)
        app_client.client.post(f"/api/testcases/{refs.case_id}/execute", json={"case_id": refs.case_id})

        saved = app_client.client.put(f"/api/testcases/{refs.case_id}", json={"description": "改一下说明"})

        assert saved.status_code == 200, saved.text

    def test_the_real_limit_counts_only_waiting_specs(self, app_client, monkeypatch):
        """线程都占着时，队列上限就是能接受的条数：2 条放得下，第 3 条让整批被拒"""
        refs = _seed_launchable(app_client)
        supervisor = launch.get_supervisor()
        monkeypatch.setattr(supervisor, "_max_workers", 0)
        monkeypatch.setattr(supervisor, "_max_queue", 2)
        batch = "/api/testcases/batch-execute"

        assert app_client.client.post(batch, json={"case_ids": [refs.case_id], "counts": [2]}).status_code == 200
        assert [r["status"] for r in app_client.client.get("/api/executions").json()["items"]] == ["queued", "queued"]

        self._assert_rejected(app_client.client.post(batch, json={"case_ids": [refs.case_id], "counts": [1]}))
        with app_client.factory() as db:
            assert db.query(models.ExecutionRecord).count() == 2

    def test_a_batch_too_big_even_for_an_idle_executor_is_told_to_split(self, app_client, monkeypatch):
        """2 个线程、队列 3、并发 1：空闲时一批最多放 4 条（1 条开跑 + 3 条排队）。第 5 条起等别人结束
        也没用——提示要说「超过单批上限」，而不是「队列已满，请等正在执行的用例结束」
        （健康检查里明明排队 0、在跑 0，操作者照着提示去查只会一头雾水）"""
        refs = _seed_launchable(app_client)
        _limits(monkeypatch, workers=2, queue=3)
        monkeypatch.setattr(launch.get_supervisor(), "_run", lambda *args: None)
        batch = "/api/testcases/batch-execute"

        response = app_client.client.post(batch, json={"case_ids": [refs.case_id], "counts": [5], "concurrency": 1})

        assert response.status_code == 429 and response.json()["code"] == "queue_full"
        assert response.json()["detail"] == ("这一批 5 条超过单批上限（同时开跑 1 条 + 排队 3 条，共 4 条），"
                                             "请调大并发数或分批执行")
        _no_records_left(app_client)
        # 调大并发数就放得下：2 条开跑 + 3 条排队
        assert app_client.client.post(batch, json={"case_ids": [refs.case_id], "counts": [5], "concurrency": 2}).status_code == 200


# ==================== 排队中被终止：名额当场释放 ====================
class TestTerminatingQueuedExecutions:
    @pytest.mark.usefixtures("own_threads")
    def test_terminated_records_free_their_queue_slots_at_once(self, boot, app_client, monkeypatch):
        """串行批次排了 3 条（1 条在跑、队列 2 已满）：终止排队中的 2 条之后，新的执行马上放得下。
        此前这些名额要等它们被取出、起了线程、发现已终止才释放——在跑的那条不结束就一直占着，期间全是 429"""
        monkeypatch.setattr(app_main, "settings", replace(app_main.settings, shutdown_grace_seconds=0.2))
        supervisor = launch.get_supervisor()
        monkeypatch.setattr(supervisor, "_max_workers", 1)
        monkeypatch.setattr(supervisor, "_max_queue", 2)
        gate = threading.Event()
        try:
            with app_client.client:
                gate, started, ids = _park_executions(app_client, monkeypatch, 3, gate)
                assert _wait_until(lambda: len(started) == 1)
                assert supervisor.stats()["queued"] == 2 and supervisor.has_room_for(1, 1) is False

                for execution_id in ids[1:]:
                    assert app_client.client.post(f"/api/executions/{execution_id}/terminate").status_code == 200

                assert supervisor.stats()["queued"] == 0            # 名额当场释放，不用等在跑的那条结束
                assert supervisor.has_room_for(2, 1) is True
        finally:
            gate.set()
            assert _wait_until(lambda: not launch.get_supervisor().in_flight_ids())


# ==================== 执行主管是进程内唯一的一个 ====================
class TestSupervisorSingleton:
    def test_concurrent_first_use_still_builds_exactly_one(self):
        """两个请求同时第一次用到主管：各建一个的话，被丢在一边的那个接下的执行不计入并发上限，
        停机时也等不到、标不成已中断"""
        from app.runtime.supervisor import ExecutionSupervisor

        real_init = ExecutionSupervisor.__init__

        def slow_init(self, *args, **kwargs):
            real_init(self, *args, **kwargs)
            time.sleep(0.05)             # 放大「正在建」的窗口

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(ExecutionSupervisor, "__init__", slow_init)
            launch.reset_supervisor()
            seen, barrier = [], threading.Barrier(8)

            def grab():
                barrier.wait(5)
                seen.append(launch.get_supervisor())

            threads = [threading.Thread(target=grab) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)

            assert [t for t in threads if t.is_alive()] == []
            assert len({id(one) for one in seen}) == 1
            assert seen[0] is launch.get_supervisor()


# ==================== 中断：原因按实际状态写，补上「跑到哪了」 ====================
class TestInterruptingExecutions:
    """停机流程与启动对账把未结束的记录标成已中断（原因文案是 crud.executions 里的常量）"""

    REASONS = {"running": "跑着被打断", "queued": "排队被打断"}

    def test_a_running_record_keeps_where_it_got_to(self, db):
        """三节点跑到第二个就被打断（已落库的步骤都是成功的）：摘要里补上通过数与未执行的节点。
        续跑的起点、首页卡片的「2/3」都靠它——此前只有原因，续跑找不到起点、卡片显示 0/0"""
        record = _case_with_steps(db, (("n1", "success"), ("n2", "success"), ("n3", None)))

        assert exec_domain.interrupt_executions(db, [record.id], **self.REASONS, summarize=app_main._progress_of) == 1

        db.expire_all()
        assert (record.status, record.summary) == ("interrupted", {
            "error": "跑着被打断", "total": 3, "passed": 2, "failed": 1, "leftover": ["n3"]})
        assert record.ended_at is not None

    def test_the_node_in_flight_counts_as_not_run(self, db):
        """正在跑的那一个还没有步骤记录：算进未执行，续跑从它起"""
        record = _case_with_steps(db, (("n1", "success"), ("n2", None), ("n3", None)))

        exec_domain.interrupt_executions(db, [record.id], **self.REASONS, summarize=app_main._progress_of)

        db.expire_all()
        assert record.summary["leftover"] == ["n2", "n3"]
        assert (record.summary["passed"], record.summary["failed"]) == (1, 2)

    def test_a_queued_record_only_gets_the_reason(self, db):
        """排队中被中断的记录一步都没跑：没有进度可补，原因说「可重新执行」而不是「可续跑」（没有指纹，续不了）"""
        queued = _record(db)

        assert exec_domain.interrupt_executions(db, [queued.id], **self.REASONS, summarize=app_main._progress_of) == 1

        db.expire_all()
        assert (queued.status, queued.summary) == ("interrupted", {"error": "排队被打断"})

    def test_records_that_finished_meanwhile_are_left_alone(self, db, engine):
        """停机流程读到「在跑」之后、写入之前，执行线程抢先一步收尾：不改成已中断，它的成功原样保留"""
        record = _record(db)
        record.status = "running"
        db.commit()
        assert record.status == "running"                     # 停机流程读到的那一刻
        with sessionmaker(bind=engine)() as other:            # 执行线程收尾
            other.execute(models.ExecutionRecord.__table__.update()
                          .where(models.ExecutionRecord.id == record.id)
                          .values(status="success", summary={"total": 1, "passed": 1, "failed": 0}))
            other.commit()

        assert exec_domain._interrupt(db, [record], **self.REASONS) == 0

        db.expire_all()
        assert (record.status, record.summary) == ("success", {"total": 1, "passed": 1, "failed": 0})

    def test_already_final_records_are_untouched(self, db):
        record = _record(db)
        record.status = "failed"
        db.commit()

        assert exec_domain.interrupt_executions(db, [record.id], **self.REASONS) == 0

        db.expire_all()
        assert record.status == "failed"


# ==================== 定时任务「立即执行」：没触发就如实说 ====================
class TestScheduleRunNow:
    """此前一律回「已触发执行」：被拒、被跳过的那一轮什么也没跑，界面上却看不到原因"""

    def _schedule(self, app_client, refs, *, enabled=True):
        with app_client.factory() as db:
            row = models.TestSchedule(case_id=refs.case_id, env_id=db.get(models.TestCase, refs.case_id).env_id,
                                      schedule_type="interval", interval_minutes=5, enabled=enabled, created_by=1)
            db.add(row)
            db.commit()
            return row.id

    def test_full_queue_is_a_429_and_the_round_is_not_recorded_as_run(self, app_client, monkeypatch):
        refs = _seed_launchable(app_client)
        schedule_id = self._schedule(app_client, refs)
        _limits(monkeypatch, workers=0, queue=0)

        response = app_client.client.post(f"/api/schedules/{schedule_id}/run")

        assert response.status_code == 429 and response.json()["code"] == "queue_full"
        with app_client.factory() as db:
            assert db.query(models.ExecutionRecord).count() == 0
            assert db.get(models.TestSchedule, schedule_id).last_run_at is None    # 这一轮没跑，不算「最近触发」

    def test_a_disabled_schedule_is_a_409(self, app_client):
        refs = _seed_launchable(app_client)
        schedule_id = self._schedule(app_client, refs, enabled=False)

        response = app_client.client.post(f"/api/schedules/{schedule_id}/run")

        assert response.status_code == 409 and response.json()["code"] == "trigger_skipped"
        assert response.json()["detail"] == "该定时任务已停用：请先启用，或直接到用例列表执行"
        with app_client.factory() as db:
            assert db.query(models.ExecutionRecord).count() == 0

    def test_a_round_still_running_is_a_409_too(self, app_client):
        refs = _seed_launchable(app_client)
        schedule_id = self._schedule(app_client, refs)
        with app_client.factory() as db:
            db.add(models.ExecutionRecord(case_id=refs.case_id, status="running", trigger_type="schedule",
                                          started_at=datetime.now(), summary={}))
            db.commit()

        response = app_client.client.post(f"/api/schedules/{schedule_id}/run")

        assert response.status_code == 409
        assert response.json()["detail"] == "上一轮定时执行尚未结束，本次未触发：可到执行记录里查看或终止"
        with app_client.factory() as db:
            assert db.query(models.ExecutionRecord).count() == 1
            assert db.get(models.TestSchedule, schedule_id).last_run_at is None

    def test_a_round_that_really_launches_is_still_reported_as_triggered(self, app_client, monkeypatch):
        refs = _seed_launchable(app_client)
        schedule_id = self._schedule(app_client, refs)
        monkeypatch.setattr(launch.get_supervisor(), "_run", lambda *args: None)

        response = app_client.client.post(f"/api/schedules/{schedule_id}/run")

        assert response.status_code == 200 and response.json() == {"message": "已触发执行"}
        with app_client.factory() as db:
            assert [(r.status, r.trigger_type) for r in db.query(models.ExecutionRecord)] == [("queued", "schedule")]
            assert db.get(models.TestSchedule, schedule_id).last_run_at is not None

# ==================== 配置 ====================
class TestExecutionSettings:
    def test_defaults(self):
        settings = Settings.from_env(MINIMAL)
        assert settings.execution_supervisor is True
        assert (settings.max_concurrent_executions, settings.max_execution_queue,
                settings.shutdown_grace_seconds, settings.allow_multi_worker_unsafe) == (8, 200, 30, False)

    @pytest.mark.parametrize("name, raw", [
        ("MAX_CONCURRENT_EXECUTIONS", "0"), ("MAX_CONCURRENT_EXECUTIONS", "-1"),
        ("MAX_EXECUTION_QUEUE", "-1"), ("SHUTDOWN_GRACE_SECONDS", "-5"),
        ("MAX_CONCURRENT_EXECUTIONS", "many"),
    ])
    def test_nonsensical_values_are_rejected(self, name, raw):
        with pytest.raises(ConfigError, match=name):
            Settings.from_env(dict(MINIMAL, **{name: raw}))

    def test_multi_worker_deployment_refuses_to_start(self):
        settings = Settings.from_env(dict(MINIMAL, WEB_CONCURRENCY="4"))
        problems = settings.problems()
        assert len(problems) == 1 and "多 worker" in problems[0] and "ALLOW_MULTI_WORKER_UNSAFE" in problems[0]

    def test_unsafe_opt_in_leaves_the_choice_to_the_operator(self):
        settings = Settings.from_env(dict(MINIMAL, WEB_CONCURRENCY="4", ALLOW_MULTI_WORKER_UNSAFE="yes"))
        assert settings.problems() == []


# ==================== 多 worker：启动被拒 ====================
class TestMultiWorkerStartup:
    def test_startup_is_refused_with_a_reason(self, boot, app_client, monkeypatch):
        monkeypatch.setattr(app_main, "settings",
                           replace(app_main.settings, web_concurrency=4, allow_multi_worker_unsafe=False))
        with pytest.raises(RuntimeError, match="ALLOW_MULTI_WORKER_UNSAFE"), app_client.client:
            pass


# ==================== 整批受理：要么全部建成，要么一条不留 ====================
def _limits(monkeypatch, *, workers, queue):
    """改执行主管的线程数与队列长度（每个测试结束主管都会重建）"""
    supervisor = launch.get_supervisor()
    monkeypatch.setattr(supervisor, "_max_workers", workers)
    monkeypatch.setattr(supervisor, "_max_queue", queue)


def _no_records_left(app_client):
    with app_client.factory() as db:
        assert db.query(models.ExecutionRecord).count() == 0
        assert all(case.last_exec_status is None for case in db.query(models.TestCase))


class TestWholeBatchAdmission:
    """记录是逐个成员建的，提交执行却是整批一起提交的。所以队列必须按整批来问、记录必须整批一起提交。

    此前逐个成员建记录并各自提交、队列也逐个成员问：队列快满时每个成员单独看都放得下、
    合起来放不下——记录全部落库之后才在提交时被拒，留下一串失败记录；后面的成员建记录
    出错时，前面成员的「排队中」记录已经提交，却永远不会被提交执行"""

    @pytest.fixture(autouse=True)
    def idle_workers(self, monkeypatch, own_threads):
        """执行线程起来后什么都不做，记录停在「排队中」：受理与拒绝的判定照常走真实的执行主管。
        被受理的那几条会真的起线程：响应发出时它可能还没退出，conftest 的线程守卫会判成泄漏，
        所以声明 own_threads、由这里在夹具收尾时等它结束（它不碰数据库，等一下就退）"""
        monkeypatch.setattr(launch.get_supervisor(), "_run", lambda *args: None)
        yield
        assert _wait_until(lambda: not launch.get_supervisor().in_flight_ids())

    @pytest.fixture()
    def two_cases(self, app_client):
        return _seed_launchable_cases(app_client, "提单用例", "融资用例")

    @pytest.fixture()
    def plan_of_both(self, app_client, two_cases, monkeypatch):
        """两个成员的方案：提单用例 ×1、融资用例 ×2"""
        monkeypatch.setattr(plan_executor, "_spawn_plan_notify_watcher", lambda *args: None)
        with app_client.factory() as db:
            plan = models.ExecutionPlan(project_id=two_cases.project_id, name="夜间方案", concurrency=1)
            db.add(plan)
            db.flush()
            for case_id, run_count in ((two_cases.ids[0], 1), (two_cases.ids[1], 2)):
                db.add(models.ExecutionPlanItem(plan_id=plan.id, case_id=case_id, run_count=run_count))
            db.commit()
            return plan.id

    def test_a_batch_that_fits_member_by_member_but_not_together_is_rejected_before_any_record(
            self, app_client, two_cases, monkeypatch, idle_workers):
        """1 个线程、队列长度 1：单个成员单独提交都放得下（最多 2 条，1 条开跑、1 条等待），
        合起来 3 条放不下。要在建记录之前就拒掉，而不是落库之后标成 3 条失败"""
        _limits(monkeypatch, workers=1, queue=1)

        response = app_client.client.post("/api/testcases/batch-execute",
                                          json={"case_ids": two_cases.ids, "counts": [1, 2], "concurrency": 1})

        assert response.status_code == 429 and response.json()["code"] == "queue_full"
        _no_records_left(app_client)

    def test_plan_members_are_admitted_as_one_batch(self, app_client, two_cases, plan_of_both, monkeypatch, idle_workers):
        _limits(monkeypatch, workers=1, queue=1)

        response = app_client.client.post(f"/api/plans/{plan_of_both}/execute")

        assert response.status_code == 429 and response.json()["code"] == "queue_full"
        _no_records_left(app_client)
        with app_client.factory() as db:
            assert db.get(models.ExecutionPlan, plan_of_both).last_run_at is None

    def test_a_serial_batch_is_admitted_by_how_many_will_really_wait(self, app_client, monkeypatch, idle_workers):
        """并发 1 的 5 条：只有 1 条能立刻开跑，其余 4 条都要排队，超过队列长度 3。
        按空闲线程数估（2 条开跑、3 条等待 = 放得下）的话，记录落库之后才在提交时被拒"""
        refs = _seed_launchable(app_client)
        _limits(monkeypatch, workers=2, queue=3)
        batch = "/api/testcases/batch-execute"

        response = app_client.client.post(batch, json={"case_ids": [refs.case_id], "counts": [5], "concurrency": 1})

        assert response.status_code == 429 and response.json()["code"] == "queue_full"
        _no_records_left(app_client)

        # 4 条正好：1 条开跑、3 条等待
        accepted = app_client.client.post(batch, json={"case_ids": [refs.case_id], "counts": [4], "concurrency": 1})
        assert accepted.status_code == 200 and [r["status"] for r in accepted.json()] == ["queued"] * 4

    def test_a_later_member_that_cannot_be_built_takes_the_earlier_records_with_it(
            self, app_client, two_cases, monkeypatch, idle_workers):
        """路由的预先校验两个用例都过了；真正建记录时第二个成员的数据集不可执行。
        第一个成员已经建成的记录在同一事务里：一并回滚，不能留成「排队中」"""
        real = launcher.resolve_launch_items
        seen = []

        def second_member_fails(db, case, dataset_ids=None):
            seen.append(case.id)
            if len(seen) == 2:
                raise ValueError("数据集无数据行，请先录入数据再执行")
            return real(db, case, dataset_ids=dataset_ids)

        monkeypatch.setattr(launcher, "resolve_launch_items", second_member_fails)

        response = app_client.client.post("/api/testcases/batch-execute", json={"case_ids": two_cases.ids})

        assert response.status_code == 400 and "无数据行" in response.json()["detail"]
        assert seen == two_cases.ids                              # 第一个成员确实建过记录
        _no_records_left(app_client)

    def test_a_plan_member_that_cannot_be_built_takes_the_earlier_records_with_it(
            self, app_client, two_cases, plan_of_both, monkeypatch, idle_workers):
        real = launcher.resolve_launch_items
        seen = []

        def second_member_fails(db, case, dataset_ids=None):
            seen.append(case.id)
            if len(seen) == 2:
                raise ValueError("数据集无数据行，请先录入数据再执行")
            return real(db, case, dataset_ids=dataset_ids)

        monkeypatch.setattr(launcher, "resolve_launch_items", second_member_fails)

        response = app_client.client.post(f"/api/plans/{plan_of_both}/execute")

        assert response.status_code == 400 and "无数据行" in response.json()["detail"]
        _no_records_left(app_client)
        with app_client.factory() as db:
            assert db.get(models.ExecutionPlan, plan_of_both).last_run_at is None
