"""取消与终止（重构路线图批次 3b）。

- 进程内的取消信号：终止接口发出，执行线程在节点边界看它；重试间隔、节点间等待由它打断。
  此前终止只靠库里的标志，节点跑着的时候（请求超时后的重试、节点间等待）无从知晓
- 终止接口：带条件的写入，只连带**同一次**方案运行
- 断点续跑走执行主管（见 routers/test_executions_routes.py）
"""
import threading
import time
from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker

from app import models
from app.crud import executions as exec_domain
from app.engine import dag_executor as dag_module
from app.engine import waits
from app.runtime import execution as runner
from app.engine.dag_executor import DagExecutor
from app.runtime.execution import ExecutionSpec
from app.engine.snapshot import snapshot_of
from app.engine.waits import Cancellation
from app.routers import executions as executions_router
from app.runtime import launch
from app.runtime.persistence import ExecutionStore
from app.runtime import supervisor as supervisor_module
from app.runtime.cancel import CancelRegistry


# ==================== 信号与等待 ====================
class TestWaits:
    def test_without_a_channel_a_wait_is_a_plain_sleep(self):
        started = time.monotonic()

        assert waits.cancel_reason() is None
        assert waits.pause(0.05) is False

        assert time.monotonic() - started >= 0.045


class _Signal(Cancellation):
    """想什么时候取消就什么时候取消的信号：sleep 只记录，不真等"""

    def __init__(self):
        self.reason_text = None
        self.slept = []

    def cancel(self, text):
        self.reason_text = text

    def reason(self):
        return self.reason_text

    def sleep(self, seconds):
        self.slept.append(seconds)
        return self.reason_text is not None


class TestBoundChannel:
    def test_the_signal_is_bound_to_this_thread_and_released_on_the_way_out(self):
        signal = _Signal()
        with waits.bound(signal):
            signal.cancel("用户 tester 手动终止")
            assert waits.cancel_reason() == "用户 tester 手动终止"
            assert waits.pause(3) is True               # 不真的等：被取消了
            seen_elsewhere = []
            thread = threading.Thread(target=lambda: seen_elsewhere.append(waits.cancel_reason()))
            thread.start()
            thread.join(5)
            assert seen_elsewhere == [None]             # 别的线程（别的执行）看不到这条执行的信号
        assert waits.cancel_reason() is None
        assert signal.slept == [3]

    def test_an_exception_in_the_execution_still_releases_it(self):
        with pytest.raises(RuntimeError), waits.bound(_Signal()):
            raise RuntimeError("执行里出了错")
        assert waits.cancel_reason() is None


class TestCancelRegistry:
    def test_a_waiting_thread_is_woken_by_its_own_cancellation(self):
        registry = CancelRegistry()
        reading = registry.bind(7)
        timer = threading.Timer(0.1, lambda: registry.cancel(7, "用户 tester 手动终止"))
        timer.start()

        started = time.monotonic()
        assert reading.sleep(30) is True                # 本来要等 30 秒
        assert time.monotonic() - started < 15
        assert reading.reason() == "用户 tester 手动终止"
        timer.join(5)

    def test_someone_elses_cancellation_does_not_cut_the_wait_short(self):
        """叫醒是广播的：醒来要看是不是自己被取消，不是就接着等剩下的时间"""
        registry = CancelRegistry()
        mine, other = registry.bind(1), registry.bind(2)
        timer = threading.Timer(0.05, lambda: registry.cancel(2, "别人的"))
        timer.start()

        started = time.monotonic()
        assert mine.sleep(0.4) is False
        assert time.monotonic() - started >= 0.38
        assert other.reason() == "别人的"
        timer.join(5)

    def test_forgetting_clears_the_signal(self):
        registry = CancelRegistry()
        assert registry.cancel(1, "第一次") is True
        assert registry.cancel(1, "第二次") is False     # 已经登记过
        assert registry.bind(1).reason() == "第二次"

        registry.forget([1, 999])

        assert registry.bind(1).reason() is None


# ==================== 执行引擎：被取消的执行怎么停 ====================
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
def wired(db, monkeypatch):
    """三节点用例（n1 → n2 → n3）+ 一条在跑的记录；登录、HTTP、业务库都换成替身"""
    project = models.Project(name="订单系统")
    db.add(project)
    db.flush()
    env = models.Environment(project_id=project.id, name="test", base_url="http://sut")
    db.add(env)
    db.flush()
    record = exec_domain.create_execution(db, case_id=None, env_id=env.id, user_id=1)
    record.status = "running"
    db.commit()
    monkeypatch.setattr(dag_module, "build_http_client", lambda env: SimpleNamespace(session=None))
    monkeypatch.setattr(dag_module, "build_db_client", lambda env: None)
    monkeypatch.setattr(dag_module, "login", lambda client, env: None)
    dag = {"nodes": [{"id": "n1"}, {"id": "n2"}, {"id": "n3"}],
           "edges": [{"source": "n1", "target": "n2"}, {"source": "n2", "target": "n3"}]}
    return SimpleNamespace(db=db, record=record,
                          case=SimpleNamespace(id=1, name="提单改单", dag_config=dag),
                          env=SimpleNamespace(id=env.id, timeout=5, node_retry_count=0, node_retry_interval=1))


def _executor(wired, cancellation=None):
    """出口就是生产的 ExecutionStore：步骤落库；库里的终止标志每次新开一个会话读，
    别的会话提交的终止看得到"""
    store = ExecutionStore(sessionmaker(bind=wired.db.get_bind()), wired.record.id)
    return DagExecutor(snapshot_of(case=wired.case, env=wired.env), store, cancellation=cancellation)


class TestCancelledExecution:
    def test_stops_at_the_next_node_and_keeps_the_reason_it_was_given(self, wired, monkeypatch):
        """第一个节点跑完时收到取消：后两个节点不再执行，摘要写明原因和没跑的节点。
        有了取消信号就不再查库（信号是快路径）；只有还没收到信号的那一次才查"""
        registry = CancelRegistry()
        executor = _executor(wired, registry.bind(wired.record.id))
        ran = []

        def run_node(execution_id, node_id, node, replay=None):
            ran.append(node_id)
            registry.cancel(execution_id, "用户 tester 手动终止")     # 节点跑着的时候用户点了终止
            return True, 0

        db_checks = []
        monkeypatch.setattr(executor, "_execute_node", run_node)
        monkeypatch.setattr(executor.io, "terminated_in_db",
                            lambda: db_checks.append(wired.record.id) or False)

        returned = executor.execute(wired.record.id)

        assert ran == ["n1"]
        assert db_checks == [wired.record.id]               # 只查过开跑前那一次（那时还没有信号）
        assert returned.status == "terminated"
        assert returned.summary == {"total": 3, "passed": 1, "failed": 2, "leftover": ["n2", "n3"],
                                    "error": "用户 tester 手动终止"}

    def test_cancellation_between_nodes_is_seen_before_the_node_starts(self, wired, monkeypatch):
        registry = CancelRegistry()
        executor = _executor(wired, registry.bind(wired.record.id))
        ran = []

        def run_node(execution_id, node_id, node, replay=None):
            ran.append(node_id)
            return True, 0

        monkeypatch.setattr(executor, "_execute_node", run_node)
        registry.cancel(wired.record.id, "方案成员执行被手动终止，连带终止")   # 线程开跑之前就已经被取消

        returned = executor.execute(wired.record.id)

        assert ran == []
        assert returned.status == "terminated"
        assert returned.summary["leftover"] == ["n1", "n2", "n3"] and returned.summary["passed"] == 0

    def test_the_wait_between_nodes_is_cut_short(self, wired, monkeypatch):
        """节点间要等 5 秒；等待期间被取消就不再往下走，不用把这 5 秒等完"""
        registry = CancelRegistry()
        executor = _executor(wired, registry.bind(wired.record.id))
        ran = []

        def run_node(execution_id, node_id, node, replay=None):
            ran.append(node_id)
            return True, 5000

        monkeypatch.setattr(executor, "_execute_node", run_node)
        timer = threading.Timer(0.1, lambda: registry.cancel(wired.record.id, "用户 tester 手动终止"))
        timer.start()

        started = time.monotonic()
        returned = executor.execute(wired.record.id)
        timer.join(5)

        assert time.monotonic() - started < 3
        assert ran == ["n1"]
        assert returned.status == "terminated" and returned.summary["leftover"] == ["n2", "n3"]

    def test_a_retry_wait_is_cut_short_and_the_request_is_not_resent(self, wired, monkeypatch):
        """请求失败后要隔 5 秒重试 3 次：等待第一次重试时被取消——不再重发，按这次的失败结果收尾。
        此前这个节点跑着的时候无从知道被终止，要把重试全部走完"""
        registry = CancelRegistry()
        executor = _executor(wired, registry.bind(wired.record.id))
        wired.env.node_retry_count, wired.env.node_retry_interval = 3, 5
        monkeypatch.setattr(executor, "_resolve_node_config", lambda node_id: SimpleNamespace(
            api_id=10, post_extract=None, assertions=None, wait_after_ms=0))
        monkeypatch.setattr(executor, "_resolve_param_config", lambda node_id: None)
        monkeypatch.setattr(executor, "_resolve_api", lambda api_id: SimpleNamespace(
            id=10, name="下单", path="/order/create", method="POST", fields=[], request_template={}))
        executor.http_client = SimpleNamespace(headers={}, session=None)     # 节点运行时用的客户端
        sent = []

        def always_fails(*_args, **_kwargs):
            sent.append(1)
            return 500, {"code": 500}, "HTTP 500"

        monkeypatch.setattr(executor, "_send_request", always_fails)
        timer = threading.Timer(0.1, lambda: registry.cancel(wired.record.id, "用户 tester 手动终止"))
        timer.start()

        started = time.monotonic()
        with waits.bound(registry.bind(wired.record.id)):       # 执行线程里的等待走这条信号（execute() 里会绑）
            passed, _ = executor._execute_node(wired.record.id, "n1", {"id": "n1"})
        timer.join(5)

        assert time.monotonic() - started < 3                # 本来要等 5 秒再重试
        assert passed is False
        assert sent == [1]                                   # 没有重发

    def test_the_database_flag_stops_it_even_when_no_signal_arrived(self, wired, monkeypatch):
        """有信号通道，但登记表里没有信号：终止接口刚落库、还没来得及发信号的那一瞬间，
        别的进程写的终止，运维手工改库——信号只在进程内，库里的终止标志才是全量的"""
        registry = CancelRegistry()
        executor = _executor(wired, registry.bind(wired.record.id))     # 有通道，但没人往登记表里记
        ran = []

        def run_node(execution_id, node_id, node, replay=None):
            ran.append(node_id)
            with sessionmaker(bind=wired.db.get_bind())() as other:   # 库里的终止标志
                other.get(models.ExecutionRecord, execution_id).status = "terminated"
                other.commit()
            return True, 0

        monkeypatch.setattr(executor, "_execute_node", run_node)

        returned = executor.execute(wired.record.id)

        assert ran == ["n1"]
        assert returned.status == "terminated"
        assert returned.summary == {"total": 3, "passed": 1, "failed": 2, "leftover": ["n2", "n3"],
                                   "error": "手动终止"}

    def test_without_a_channel_the_database_flag_still_stops_it(self, wired, monkeypatch):
        """退路（没有信号通道）：还是查库里的终止标志"""
        executor = _executor(wired)
        ran = []

        def run_node(execution_id, node_id, node, replay=None):
            ran.append(node_id)
            with sessionmaker(bind=wired.db.get_bind())() as other:   # 另一个会话（终止接口）写了标志
                other.get(models.ExecutionRecord, execution_id).status = "terminated"
                other.commit()
            return True, 0

        monkeypatch.setattr(executor, "_execute_node", run_node)

        returned = executor.execute(wired.record.id)

        assert ran == ["n1"]
        assert returned.status == "terminated" and returned.summary["error"] == "手动终止"


# ==================== 信号怎么送到线程、什么时候摘掉 ====================
@pytest.mark.usefixtures("own_threads")
class TestSignalDelivery:
    @pytest.fixture()
    def parked(self, app_client, monkeypatch):
        """一条真的在执行线程里跑的执行：执行器替身等到取消信号才结束"""
        seen = []
        release = threading.Event()

        class WaitingExecutor:
            def __init__(self, snapshot, session, **kwargs):
                self.cancellation = kwargs["cancellation"]

            def execute(self, execution_id):
                deadline = time.monotonic() + 10
                while self.cancellation.reason() is None and not release.is_set() \
                        and time.monotonic() < deadline:
                    time.sleep(0.005)
                seen.append(self.cancellation.reason())

        monkeypatch.setattr("app.runtime.execution.DagExecutor", WaitingExecutor)
        with app_client.factory() as db:
            project = models.Project(name="订单系统")
            db.add(project)
            db.flush()
            env = models.Environment(project_id=project.id, name="test", base_url="http://sut")
            case = models.TestCase(project_id=project.id, name="提单用例", env_id=env.id,
                                  dag_config={"nodes": [], "edges": []})
            db.add_all([env, case])
            db.flush()
            record = exec_domain.create_execution(db, case_id=case.id, env_id=env.id, user_id=1)
            record_id, case_id, env_id = record.id, case.id, env.id
        launch.get_supervisor().submit(
            [ExecutionSpec(execution_id=record_id, case_id=case_id, env_id=env_id)], concurrency=1)
        return SimpleNamespace(record_id=record_id, seen=seen, release=release)

    def _wait_until(self, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.01)
        return predicate()

    def test_the_terminate_endpoint_reaches_the_running_thread(self, app_client, parked):
        assert self._wait_until(lambda: launch.get_supervisor().stats()["running"] == 1)

        response = app_client.client.post(f"/api/executions/{parked.record_id}/terminate")

        assert response.status_code == 200 and response.json()["status"] == "terminated"
        assert self._wait_until(lambda: parked.seen == ["用户 tester 手动终止"])   # 线程收到了信号
        assert self._wait_until(lambda: launch.get_supervisor().stats()["running"] == 0)
        assert launch._cancels.reason(parked.record_id) is None                   # 收尾之后从登记表摘掉

    def test_an_execution_that_is_not_in_flight_is_not_signalled(self, parked):
        assert self._wait_until(lambda: launch.get_supervisor().stats()["running"] == 1)

        assert launch.cancel_executions({parked.record_id + 1000: "原因"}) == []   # 不在主管手里

        assert launch._cancels.reason(parked.record_id + 1000) is None             # 不登记：发了也没人读
        parked.release.set()
        assert self._wait_until(lambda: parked.seen == [None])

    def test_the_legacy_mode_has_no_channel(self, monkeypatch):
        from dataclasses import replace

        legacy = replace(launch.settings, execution_supervisor=False)
        monkeypatch.setattr(launch, "settings", legacy)

        assert launch.cancel_executions({1: "原因"}) == []
        assert launch._cancels.reason(1) is None


# ==================== 终止接口：带条件的写入、连带范围 ====================
def _plan_run(app_client, case_id, env_id, plan_id, run_id, statuses):
    with app_client.factory() as db:
        records = [models.ExecutionRecord(case_id=case_id, env_id=env_id, status=status,
                                           trigger_type="plan", plan_id=plan_id, plan_run_id=run_id,
                                           started_at=datetime.now(), summary={})
                   for status in statuses]
        db.add_all(records)
        db.commit()
        return [record.id for record in records]


class TestTerminateRoute:
    def _plan(self, app_client):
        refs = None
        with app_client.factory() as db:
            project = models.Project(name="订单系统")
            db.add(project)
            db.flush()
            env = models.Environment(project_id=project.id, name="test", base_url="http://sut")
            db.add(env)
            db.flush()
            case = models.TestCase(project_id=project.id, name="提单用例", env_id=env.id,
                                  dag_config={"nodes": [], "edges": []})
            db.add(case)
            db.flush()
            plan = models.ExecutionPlan(project_id=project.id, name="夜间方案")
            db.add(plan)
            db.commit()
            refs = SimpleNamespace(case_id=case.id, env_id=env.id, plan_id=plan.id)
        return refs

    def test_only_the_same_run_of_the_plan_is_terminated_with_it(self, app_client):
        """同一个方案跑了两遍：终止第一遍的一个成员，连带的是第一遍的其余成员，第二遍照常跑。
        此后按方案整体算，两遍一起停"""
        refs = self._plan(app_client)
        first_run = _plan_run(app_client, refs.case_id, refs.env_id, refs.plan_id, "a" * 32, ["running", "queued"])
        second_run = _plan_run(app_client, refs.case_id, refs.env_id, refs.plan_id, "b" * 32, ["running", "queued"])

        response = app_client.client.post(f"/api/executions/{first_run[0]}/terminate")

        assert response.status_code == 200
        assert response.json()["summary"]["cascaded"] == 1
        assert response.json()["summary"]["error"] == "用户 tester 手动终止"
        with app_client.factory() as db:
            by_id = {record.id: record for record in db.query(models.ExecutionRecord)}
            assert [(by_id[i].status, by_id[i].summary["error"]) for i in first_run] == [
                ("terminated", "用户 tester 手动终止"), ("terminated", "方案成员执行被手动终止，连带终止")]
            assert [by_id[i].status for i in second_run] == ["running", "queued"]      # 第二遍不受影响

    def test_records_from_before_the_run_id_existed_are_grouped_by_plan(self, app_client):
        refs = self._plan(app_client)
        old = _plan_run(app_client, refs.case_id, refs.env_id, refs.plan_id, None, ["running", "queued"])

        assert app_client.client.post(f"/api/executions/{old[0]}/terminate").status_code == 200

        with app_client.factory() as db:
            assert [db.get(models.ExecutionRecord, i).status for i in old] == ["terminated", "terminated"]

    def test_queue_slots_and_signals_follow_exactly_the_terminated_records(self, app_client, monkeypatch):
        refs = self._plan(app_client)
        run = _plan_run(app_client, refs.case_id, refs.env_id, refs.plan_id, "c" * 32, ["queued", "running"])
        released, signalled = [], []
        monkeypatch.setattr(executions_router, "release_queued", lambda ids: released.append(sorted(ids)))
        monkeypatch.setattr(executions_router, "cancel_executions", lambda reasons: signalled.append(reasons))

        response = app_client.client.post(f"/api/executions/{run[1]}/terminate")

        assert response.status_code == 200
        assert released == [sorted(run)]                    # 排队中的那个成员：名额当场释放
        assert signalled == [{run[1]: "用户 tester 手动终止", run[0]: "方案成员执行被手动终止，连带终止"}]

    def test_an_execution_that_finished_meanwhile_keeps_its_result(self, app_client):
        """终止请求读到了「执行中」，写入之前这条执行自己跑完了：它的成功原样保留。
        此前无条件写入，把刚跑完的成功记成了「已终止」"""
        refs = self._plan(app_client)
        (record_id,) = _plan_run(app_client, refs.case_id, refs.env_id, refs.plan_id, None, ["running"])
        with app_client.factory() as db:
            stale = [db.get(models.ExecutionRecord, record_id)]       # 终止请求查到的那一刻：执行中
            assert stale[0].status == "running"
            with sessionmaker(bind=app_client.engine)() as other:     # 执行线程抢先一步收尾
                other.execute(models.ExecutionRecord.__table__.update()
                              .where(models.ExecutionRecord.id == record_id)
                              .values(status="success", summary={"total": 1, "passed": 1, "failed": 0}))
                other.commit()

            assert exec_domain._terminate_records(db, stale, {record_id: "用户 tester 手动终止"}) == []

            db.expire_all()
            record = db.get(models.ExecutionRecord, record_id)
            assert (record.status, record.summary) == ("success", {"total": 1, "passed": 1, "failed": 0})

    def test_records_read_as_unfinished_are_terminated(self, app_client):
        refs = self._plan(app_client)
        run = _plan_run(app_client, refs.case_id, refs.env_id, refs.plan_id, None, ["running", "queued"])
        with app_client.factory() as db:
            seen = db.query(models.ExecutionRecord).order_by(models.ExecutionRecord.id).all()

            assert exec_domain._terminate_records(db, seen, {record.id: f"原因 {record.id}" for record in seen}) == run

            db.expire_all()
            for record_id in run:
                record = db.get(models.ExecutionRecord, record_id)
                assert (record.status, record.summary["error"], record.ended_at is not None) == (
                    "terminated", f"原因 {record_id}", True)


# ==================== 更深一层的重试：取数重查、数据库断言重试 ====================
class TestRetriesDeepInsideTheNode:
    """被测系统异步落库时，取数和数据库断言都会按配置重查。等这些间隔时被取消，也应该立刻收尾"""

    @pytest.mark.parametrize("component", ["extractor", "db_assertion", "db_vs_json_assertion"])
    def test_a_retry_wait_inside_the_node_is_cut_short(self, component):
        from app.engine.assertion_engine import AssertionEngine
        from app.engine.extractor import Extractor
        from app.engine.variables import VariableRegistry

        registry = CancelRegistry()
        registry.cancel(1, "用户 tester 手动终止")            # 等待之前就已经被取消
        empty_client = SimpleNamespace(query=lambda sql: [])

        class NeverPasses(AssertionEngine):
            def _eval_db(self, rule_type, rule, message):
                return {"type": rule_type, "pass": False, "message": message}

            def _eval_db_vs_jsonpath(self, response_body, rule, message):
                return {"type": rule["type"], "pass": False, "message": message}

        engine = NeverPasses(VariableRegistry(), empty_client, self_node="n1")
        rule = {"type": "db_query_equals", "retry_count": 5, "retry_interval": 5, "field": "x"}

        with waits.bound(registry.bind(1)):
            started = time.monotonic()
            if component == "extractor":
                outcome = Extractor(empty_client, retry=5, interval=5).extract(
                    {}, [{"name": "id", "source": "db", "sql": "select id from t"}], VariableRegistry(), "n1")
            elif component == "db_assertion":
                outcome = engine._eval_db_with_retry("db_query_equals", rule, "msg")
            else:
                outcome = engine._eval_db_vs_jsonpath_with_retry({}, {"type": "db_vs_jsonpath_equals", **rule}, "msg")

        assert time.monotonic() - started < 2               # 不取消的话要等 5 × 5 秒
        assert component == "extractor" and "__error__" in outcome["id"] or outcome["pass"] is False


class TestCancelledInsideAFailingNode:
    def test_a_node_that_failed_while_the_execution_was_cancelled_counts_as_terminated(self, wired, monkeypatch):
        """节点请求失败、等重试时被取消：这次执行算「已终止」，不算执行失败——
        终止接口已经把记录写成 terminated，线程这里按同一个结论收尾，才补得上没跑的节点"""
        registry = CancelRegistry()
        executor = _executor(wired, registry.bind(wired.record.id))

        def fails_while_being_cancelled(execution_id, node_id, node, replay=None):
            registry.cancel(execution_id, "用户 tester 手动终止")
            return False, 0

        monkeypatch.setattr(executor, "_execute_node", fails_while_being_cancelled)

        returned = executor.execute(wired.record.id)

        assert returned.status == "terminated"
        assert returned.summary == {"total": 3, "passed": 0, "failed": 3, "leftover": ["n2", "n3"],
                                    "error": "用户 tester 手动终止"}


# ==================== 终止：读到之后、写入之前状态变了 ====================
class TestTerminateWhenTheStateChangedMeanwhile:
    def test_a_record_that_started_after_the_read_is_still_terminated(self, db, engine):
        """终止请求查到它时还在排队，写入之前它开跑了（排到线程）：照样终止。
        此前条件写的是「等于查询时读到的状态」：这一条改 0 行、不发信号，执行照常跑完，
        而接口回了已终止"""
        record = exec_domain.create_execution(db, case_id=None, env_id=None, user_id=1)     # 排队中
        seen = [db.get(models.ExecutionRecord, record.id)]            # 终止请求查到的那一刻
        with sessionmaker(bind=engine)() as other:                   # 查询之后、写入之前，它开跑了
            other.execute(models.ExecutionRecord.__table__.update()
                          .where(models.ExecutionRecord.id == record.id).values(status="running"))
            other.commit()

        assert exec_domain._terminate_records(db, seen, {record.id: "用户 tester 手动终止"}) == [record.id]

        db.expire_all()
        assert db.get(models.ExecutionRecord, record.id).status == "terminated"


class TestTerminateThroughTheApi:
    """终止接口：信号先于回写；连带数量的算法；续跑过的旧记录不波及另一次运行"""

    @pytest.fixture()
    def plan(self, app_client):
        with app_client.factory() as db:
            project = models.Project(name="订单系统")
            db.add(project)
            db.flush()
            env = models.Environment(project_id=project.id, name="test", base_url="http://sut")
            db.add(env)
            db.flush()
            case = models.TestCase(project_id=project.id, name="提单用例", env_id=env.id,
                                  dag_config={"nodes": [], "edges": []})
            db.add(case)
            db.flush()
            plan = models.ExecutionPlan(project_id=project.id, name="夜间方案")
            db.add(plan)
            db.commit()
            return SimpleNamespace(case_id=case.id, env_id=env.id, plan_id=plan.id)

    def _records(self, app_client, plan, statuses, run_id):
        with app_client.factory() as db:
            rows = [models.ExecutionRecord(case_id=plan.case_id, env_id=plan.env_id, status=status,
                                          trigger_type="plan", plan_id=plan.plan_id, plan_run_id=run_id,
                                          started_at=datetime.now(), summary={})
                    for status in statuses]
            db.add_all(rows)
            db.commit()
            return [row.id for row in rows]

    def test_the_signal_goes_out_before_the_slow_part(self, app_client, plan, monkeypatch):
        """落库之后先发信号，再做逐条往返数据库的回写：正在跑的线程越早看到越好"""
        (record_id,) = self._records(app_client, plan, ["running"], "a" * 32)
        events = []
        monkeypatch.setattr(executions_router, "release_queued", lambda ids: events.append("release"))
        monkeypatch.setattr(executions_router, "cancel_executions", lambda reasons: events.append("signal"))
        monkeypatch.setattr(exec_domain, "touch_cases", lambda db, records: events.append("touch"))

        assert app_client.client.post(f"/api/executions/{record_id}/terminate").status_code == 200

        assert events == ["release", "signal", "touch"]

    def test_cascaded_counts_the_siblings_even_when_the_target_finished_meanwhile(self, app_client, plan, monkeypatch):
        """目标自己先跑完了、兄弟被连带：响应里的 cascaded 是兄弟的条数（此前固定减 1，少算一个）"""
        target, *siblings = self._records(app_client, plan, ["running", "queued", "queued"], "a" * 32)
        real = exec_domain.plan_run_siblings
        state = app_client

        def siblings_then_target_finishes(db, record):
            found = real(db, record)
            # 连带范围查完之后（目标已按「执行中」读过），目标自己跑完了
            with sessionmaker(bind=state.engine)() as other:
                other.execute(models.ExecutionRecord.__table__.update()
                              .where(models.ExecutionRecord.id == target)
                              .values(status="success", summary={"total": 1, "passed": 1, "failed": 0}))
                other.commit()
            return found

        monkeypatch.setattr(exec_domain, "plan_run_siblings", siblings_then_target_finishes)

        response = app_client.client.post(f"/api/executions/{target}/terminate")

        assert response.status_code == 200
        assert response.json()["status"] == "success"                   # 跑完的结果原样保留
        assert response.json()["summary"]["cascaded"] == 2
        with app_client.factory() as db:
            assert [db.get(models.ExecutionRecord, i).status for i in siblings] == ["terminated", "terminated"]

    def test_a_record_without_a_run_id_only_cascades_to_records_that_also_have_none(self, db):
        """运行标识出现之前的未结束记录（部署那一刻还没跑完的那一批）：只连带同样没有标识的，
        不波及之后带着标识的新运行"""
        record = models.ExecutionRecord(case_id=None, status="running", plan_id=7, plan_run_id=None,
                                       started_at=datetime.now(), summary={})
        plain = models.ExecutionRecord(case_id=None, status="queued", plan_id=7, plan_run_id=None,
                                      started_at=datetime.now(), summary={})
        tagged = models.ExecutionRecord(case_id=None, status="queued", plan_id=7, plan_run_id="c" * 32,
                                       started_at=datetime.now(), summary={})
        db.add_all([record, plain, tagged])
        db.commit()

        assert [row.id for row in exec_domain.plan_run_siblings(db, record)] == [plain.id]


class TestRegistryHousekeeping:
    def test_resetting_the_supervisor_clears_leftover_signals(self):
        """测试里执行 id 从 1 重新开始：主管换掉时登记表里残留的信号要一并清掉，
        否则下一条 1 号执行一开跑就会被当成已取消"""
        launch._cancels.cancel(1, "上一条执行的信号")

        launch.reset_supervisor()

        assert launch._cancels.reason(1) is None


@pytest.mark.usefixtures("own_threads")
class TestResumeSignalsPassThrough:
    def test_the_supervisor_hands_the_resume_plan_and_the_cancel_reader_to_the_execution(self, monkeypatch):
        """走真实的执行主管：续跑的起点和取消信号的读取端原样交给执行入口"""
        seen = []
        monkeypatch.setattr(runner, "run_execution_background", lambda *args: seen.append(args))
        supervisor = supervisor_module.ExecutionSupervisor(
            max_workers=1, max_queue=1, run=launch._run_spec, settled=launch.settle)

        supervisor.submit([ExecutionSpec(execution_id=5, case_id=1, env_id=2, dataset_row={"nodes": {}},
                                        resume={"start_node": "n2"})], concurrency=1)
        deadline = time.monotonic() + 5
        while not seen and time.monotonic() < deadline:
            time.sleep(0.01)
        while supervisor.stats()["running"] and time.monotonic() < deadline:     # 线程收尾（摘牌、摘信号）之后再查登记表
            time.sleep(0.01)

        assert len(seen) == 1
        execution_id, case_id, env_id, dataset_row, resume, cancellation = seen[0]
        assert (execution_id, case_id, env_id, dataset_row, resume) == (5, 1, 2, {"nodes": {}}, {"start_node": "n2"})
        assert isinstance(cancellation, Cancellation) and cancellation.reason() is None
        assert launch._cancels.reason(5) is None                 # 执行结束后登记表里没有残留

    def test_a_queued_execution_taken_out_of_the_queue_first_gets_no_signal(self, monkeypatch):
        """排队中的执行被终止（终止接口的顺序：先从等待队列里摘掉，之后才发信号）：
        已经不在主管手里的不登记——发了也没人读，登记表里会一直留着"""
        release = threading.Event()
        monkeypatch.setattr(runner, "run_execution_background", lambda *args: release.wait(5))
        launch.get_supervisor().submit(
            [ExecutionSpec(execution_id=7, case_id=1, env_id=2), ExecutionSpec(execution_id=8, case_id=1, env_id=2)],
            concurrency=1)                                # 串行：7 在跑，8 在排队
        launch.discard_queued([8])                        # 终止接口第一步：从等待队列里摘掉

        assert launch.cancel_executions({8: "原因", 7: "原因"}) == [7]   # 只有还在手里的那条登记了信号
        assert launch._cancels.reason(8) is None and launch._cancels.reason(7) == "原因"

        release.set()
        deadline = time.monotonic() + 5
        while launch.get_supervisor().stats()["running"] and time.monotonic() < deadline:
            time.sleep(0.01)

        assert launch._cancels.reason(7) is None          # 跑完摘牌之后，信号一并摘掉
