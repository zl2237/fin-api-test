"""执行的生命周期（重构路线图批次 3）：排队 → 执行中 → 终态，以及停机、终止时谁能写终态。

- 排队：记录以「排队中」落库，真正开跑才变「执行中」；排队期间被终止的不再执行
- 收尾：终态只在记录仍未结束时写入，终止接口 / 停机先写的 terminated / interrupted 不被汇总覆盖
- 停机：排队中的立刻标成已中断，在途的最多等宽限期
- 队列：放不下时请求被拒（429），一条记录都不留
- 配置：并发 / 队列 / 宽限期的校验，多 worker 拒绝启动
"""
import threading
import time
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker

from app import main as app_main
from app import models
from app.crud import executions as exec_domain
from app.engine import dag_executor as dag_module
from app.engine import runner
from app.engine.dag_executor import DagExecutor
from app.engine.runner import ExecutionSpec
from app.core.settings import ConfigError, Settings
from app.runtime import launch
from app.services import execution_launcher as launcher
from app.services import plan_executor
from app.services.scheduler import scheduler_service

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

        assert runner.begin_execution(record, db) is True

        db.refresh(record)
        assert record.status == "running"
        assert record.started_at >= before          # 耗时从真正开跑算，排队等待不计入

    def test_a_record_terminated_while_queued_is_not_started(self, db):
        record = _record(db)
        record.status, record.ended_at = "terminated", datetime.now()
        db.commit()

        assert runner.begin_execution(record, db) is False

        db.refresh(record)
        assert record.status == "terminated"       # 终止接口写的终态和原因原样保留

    @pytest.mark.parametrize("status", ["failed", "success", "interrupted"])
    def test_any_final_record_is_left_alone(self, db, status):
        record = _record(db)
        record.status = status
        db.commit()
        assert runner.begin_execution(record, db) is False

    def test_the_legacy_mode_still_begins_from_running(self, db, monkeypatch):
        monkeypatch.setattr(exec_domain, "settings", replace(exec_domain.settings, execution_supervisor=False))
        record = _record(db)
        assert record.status == "running"
        assert runner.begin_execution(record, db) is True


class TestRunExecutionBackground:
    @pytest.fixture()
    def wired(self, db, monkeypatch):
        """后台线程用的是 runner.SessionLocal：指到同一个内存库"""
        project = models.Project(name="订单系统")
        db.add(project)
        db.flush()
        env = models.Environment(project_id=project.id, name="test", base_url="http://sut")
        case = models.TestCase(project_id=project.id, name="提单用例", env_id=env.id,
                              dag_config={"nodes": [], "edges": []})
        db.add_all([env, case])
        db.commit()
        monkeypatch.setattr(runner, "SessionLocal", sessionmaker(bind=db.get_bind()))
        return SimpleNamespace(case_id=case.id, env_id=env.id)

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

    def test_the_executor_sees_the_record_as_running(self, wired, db, monkeypatch):
        record = _record(db, case_id=wired.case_id, env_id=wired.env_id)
        seen = []
        # 替身拿到的是后台线程自己那个会话里的记录对象：看它的状态，不看测试会话里的旧对象
        monkeypatch.setattr(runner, "DagExecutor",
                            lambda *args, **kwargs: SimpleNamespace(
                                execute=lambda: seen.append(kwargs["execution_record"].status)))

        runner.run_execution_background(record.id, wired.case_id, wired.env_id)

        assert seen == ["running"]
        db.expire_all()
        assert record.status == "running"           # 已提交：列表页立刻从「排队中」变成「执行中」

    def test_a_crash_inside_the_executor_fails_the_record_instead_of_leaving_it_running(self, wired, db, monkeypatch):
        record = _record(db, case_id=wired.case_id, env_id=wired.env_id)

        def explode():
            raise RuntimeError("pymysql err")

        monkeypatch.setattr(runner, "DagExecutor", lambda *args, **kwargs: SimpleNamespace(execute=explode))

        runner.run_execution_background(record.id, wired.case_id, wired.env_id)

        db.expire_all()
        assert record.status == "failed"
        assert record.summary["error"] == "pymysql err" and record.ended_at is not None
        assert db.get(models.TestCase, wired.case_id).last_exec_status == "failed"


# ==================== 收尾：谁能写终态 ====================
class _StatusDb:
    """只回答「这条记录现在的状态」的会话替身"""

    def __init__(self, status):
        self.status = status
        self.commits = self.rollbacks = 0
        self.refreshed = []

    def query(self, *_args, **_kwargs):
        db = self

        class _Query:
            def filter(self, *_a, **_kw):
                return self

            def scalar(self):
                return db.status

        return _Query()

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def refresh(self, record):
        self.refreshed.append(record)


class TestFinalizeGuard:
    """收尾只在记录仍未结束时写终态（审计 REL-10：终止会被收尾覆盖）"""

    @pytest.mark.parametrize("current", ["running", "queued", None])
    def test_a_record_still_unfinished_gets_the_summary(self, current):
        db = _StatusDb(current)
        record = SimpleNamespace(id=1, status="success")

        DagExecutor._finalize(SimpleNamespace(db=db), record)

        assert (db.commits, db.rollbacks) == (1, 0)   # 读不到状态（记录已删）也照旧提交：没有谁会被覆盖

    @pytest.mark.parametrize("current", ["terminated", "interrupted"])
    @pytest.mark.parametrize("ours", ["success", "failed"])
    def test_someone_elses_final_state_is_kept(self, current, ours):
        """终止接口 / 停机已经先写了终态和原因：汇总不能把它盖掉"""
        db = _StatusDb(current)
        record = SimpleNamespace(id=1, status=ours, summary={"passed": 3})

        DagExecutor._finalize(SimpleNamespace(db=db), record)

        assert (db.commits, db.rollbacks) == (0, 1)
        assert db.refreshed == [record]              # 交还给调用方的也是库里的状态

    def test_termination_seen_during_the_run_gets_its_statistics(self, db, engine, monkeypatch):
        """执行途中自己看到了终止标记：库里和内存里都是 terminated，把「执行到哪」的统计补上。
        走真实的 execute()，只把发请求换成「模拟用户此刻点了终止」"""
        project = models.Project(name="订单系统")
        db.add(project)
        db.flush()
        env = models.Environment(project_id=project.id, name="test", base_url="http://sut")
        db.add(env)
        db.flush()
        record = _record(db, case_id=None, env_id=env.id)
        case = SimpleNamespace(id=1, name="提单用例", project_id=None,
                               dag_config={"nodes": [{"id": "n1"}, {"id": "n2"}], "edges": []})
        fake_env = SimpleNamespace(id=env.id, timeout=5, node_retry_count=0, node_retry_interval=1)
        monkeypatch.setattr(dag_module, "build_http_client", lambda env: SimpleNamespace(session=None))
        monkeypatch.setattr(dag_module, "build_db_client", lambda env: None)
        monkeypatch.setattr(dag_module, "login", lambda client, env: None)
        executor = DagExecutor(db, case, fake_env, execution_record=record)

        def node_ran_then_user_terminated(execution_id, node_id, node, replay=None):
            # 另一个会话（终止接口）在第 1 个节点跑完时写入了 terminated
            with sessionmaker(bind=engine)() as other:
                other.get(models.ExecutionRecord, execution_id).status = "terminated"
                other.commit()
            return True, 0

        monkeypatch.setattr(executor, "_execute_node", node_ran_then_user_terminated)

        returned = executor.execute()

        db.expire_all()
        assert returned.status == record.status == "terminated"
        assert record.summary["leftover"] == ["n2"]   # 第 2 个节点没跑：统计补上了，终态没被改
        assert record.summary["error"] == "手动终止"


# ==================== 停机 ====================
@pytest.fixture()
def boot(app_client, monkeypatch):
    """启动流程里会碰真实环境的几步换成替身（迁移、调度器），其余照常"""
    monkeypatch.setattr(app_main, "SessionLocal", app_client.factory)
    monkeypatch.setattr(app_main, "init_db", lambda: models.Base.metadata.create_all(app_client.engine))
    monkeypatch.setattr(scheduler_service, "_scheduler", None)
    monkeypatch.setattr(scheduler_service, "start", lambda: setattr(scheduler_service, "_scheduler", object()))
    monkeypatch.setattr(scheduler_service, "shutdown", lambda: setattr(scheduler_service, "_scheduler", None))


def _park_executions(app_client, monkeypatch, count, gate=None):
    """往执行主管里放 count 条会停住不动的执行：返回放行闸门和已开跑的记录 id 列表。
    状态流转走真实的 run_execution_background（排队中 → 执行中），只把真正干活的 DagExecutor 换成会等待的替身"""
    gate, started = gate or threading.Event(), []

    class ParkedExecutor:
        def __init__(self, db, case, env, **kwargs):
            self.execution_id = kwargs["execution_record"].id

        def execute(self):
            started.append(self.execution_id)
            gate.wait(10)

    monkeypatch.setattr(runner, "DagExecutor", ParkedExecutor)
    with app_client.factory() as db:
        project = models.Project(name="订单系统")
        db.add(project)
        db.flush()
        env = models.Environment(project_id=project.id, name="test", base_url="http://sut")
        case = models.TestCase(project_id=project.id, name="提单用例", env_id=env.id,
                              dag_config={"nodes": [], "edges": []})
        db.add_all([env, case])
        db.flush()
        ids = [_record(db, case_id=case.id, env_id=env.id).id for _ in range(count)]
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
                gate, started, (first, second) = _park_executions(app_client, monkeypatch, 2, gate)
                assert _wait_until(lambda: started == [first])
            # 走出 with：停机流程已经跑完
            with app_client.factory() as db:
                queued, running = db.get(models.ExecutionRecord, second), db.get(models.ExecutionRecord, first)
                assert (queued.status, queued.summary["error"]) == ("interrupted", exec_domain.STOPPED_IN_QUEUE)
                assert (running.status, running.summary["error"]) == ("interrupted", exec_domain.STOPPED_WHILE_RUNNING)
                assert queued.ended_at and running.ended_at
            assert launch.get_supervisor().has_room_for(1, 1) is False    # 停机后不再接单
        finally:
            gate.set()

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
            assert record.status == "running"          # 替身不收尾；停机也没有把它标成中断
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
        """没有空闲线程、队列长度 0：再来一条就是等待，而等待放不下"""
        supervisor = launch.get_supervisor()
        monkeypatch.setattr(supervisor, "_max_workers", 0)
        monkeypatch.setattr(supervisor, "_max_queue", 0)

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

        response = app_client.client.post("/api/testcases/batch-execute", json={"case_ids": [refs.case_id], "counts": [5]})

        self._assert_rejected(response)
        with app_client.factory() as db:
            assert db.query(models.ExecutionRecord).count() == 0   # 不是「前两条提交、后面失败」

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
    def idle_workers(self, monkeypatch):
        """执行线程起来后什么都不做，记录停在「排队中」：受理与拒绝的判定照常走真实的执行主管"""
        monkeypatch.setattr(launch.get_supervisor(), "_run", lambda *args: None)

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
