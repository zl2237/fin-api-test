"""执行路由（routers/executions.py）：单用例执行、批量执行，以及执行记录的列表 / 统计 / 清理 /
详情 / 终止，和报告页的重放与断点续跑。

真实的 app.main:app 跑在一次性 SQLite 库上（conftest 的 app_client），走完整的请求栈；
用例、数据集、执行记录用 app_client.factory 以真实模型直接落库。

只替换会离开本进程或跑进后台的部分：
- 执行发射在「交给执行主管」处截断：execution_launcher.submit_batch_execution 换成记录器，
  执行记录照常真实落库（排队中 queued），但没有任何线程去执行。「提交失败」的分支让这个替身
  抛 QueueFull（队列在检查之后刚好被占满）；「线程起不来」的分支把主管里起线程的那一步
  （supervisor._spawn）换成报错的替身；
- 重放会真的给被测系统发请求：HttpClient 构建、登录、发送三步换成记录器；
- 续跑和普通执行走同一条路，同样在提交处截断（resume_launches 夹具），不自己起线程；
- 清理按「当前时间」算截止点：把路由里的 datetime 换成固定时钟。
"""
import threading
import time
from dataclasses import asdict
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app import models
from app.runtime import execution as runner
from app.crud.executions import node_bindings_of
from app.engine.dag_executor import ExecutionOutcome
from app.engine.orchestration import compute_structure_fingerprint
from app.routers import executions as executions_router
from app.runtime import launch
from app.runtime import supervisor as supervisor_module
from app.services import execution_launcher as launcher
from app.services import replay_service
from app.services.deletion_service import delete_environment

EXECUTE = "/api/testcases/{}/execute"
BATCH = "/api/testcases/batch-execute"
LIST = "/api/executions"
REPLAY = "/api/executions/steps/{}/replay"
RESUME = "/api/executions/{}/resume"
TERMINATE = "/api/executions/{}/terminate"
ROW = {"nodes": {"n1": {"params": {"bl_no": "BL001"}}}}


@pytest.fixture(autouse=True)
def _users_exist_in_the_database(app_client):
    """app_client 把每个请求当作已登录的 tester（id=1），但库里没有这个用户行：
    审计名（created_by_name）靠查用户表回填，这里补上 tester 和另一位执行人。"""
    with app_client.factory() as db:
        db.add_all([
            models.User(id=1, username="tester", password_hash="x", name="测试员", role="admin"),
            models.User(id=2, username="colleague", password_hash="x", name="同事", role="member"),
        ])
        db.commit()


@pytest.fixture()
def launches(monkeypatch):
    """执行的最后一环换成记录器：执行记录照常真实落库（排队中），但不起任何线程"""
    calls = []
    monkeypatch.setattr(launcher, "submit_batch_execution",
                        lambda specs, concurrency=4: calls.append([list(specs), concurrency]))
    return calls


def _project_with_env(db, name="订单系统"):
    project = models.Project(name=name)
    db.add(project)
    db.flush()
    env = models.Environment(project_id=project.id, name="test", base_url="http://sut")
    db.add(env)
    db.flush()
    return project, env


def _case(db, env, name, *, bind_env=True):
    case = models.TestCase(project_id=env.project_id, name=name,
                           env_id=env.id if bind_env else None,
                           dag_config={"nodes": [], "edges": []})
    db.add(case)
    db.flush()
    return case


def _dataset(db, case, name, *, bound=True, rows=1):
    ds = models.DataSet(project_id=case.project_id, case_id=case.id, name=name, bound=bound)
    db.add(ds)
    db.flush()
    for i in range(rows):
        db.add(models.DataSetRow(dataset_id=ds.id, row_index=i + 1, data=ROW))
    db.flush()
    return ds


def _step(db, execution, *, node_id, api_path="/order", request_body=None, status="failed"):
    step = models.StepRecord(execution_id=execution.id, node_id=node_id, api_path=api_path, api_method="POST",
                             request_headers={}, request_body=request_body if request_body is not None else {},
                             response_body={}, pre_process=[], post_extract=[], extracted_vars={}, status=status)
    db.add(step)
    db.flush()
    return step


def _stored_records(app_client):
    with app_client.factory() as db:
        return [(r.id, r.case_id, r.dataset_id, r.env_id, r.status, r.plan_id)
                for r in db.query(models.ExecutionRecord).order_by(models.ExecutionRecord.id).all()]


def _op_logs(app_client, action, target_type):
    """操作日志（按时间顺序）：(target_id, target_name, username)"""
    with app_client.factory() as db:
        rows = (db.query(models.OperationLog)
                .filter(models.OperationLog.action == action,
                        models.OperationLog.target_type == target_type)
                .order_by(models.OperationLog.id).all())
        return [(row.target_id, row.target_name, row.username) for row in rows]


@pytest.fixture()
def world(app_client):
    """「订单系统」（环境 test）：提单用例绑 2 套数据集、融资用例绑 1 套；「对方系统」：推送资产绑 1 套"""
    with app_client.factory() as db:
        project, env = _project_with_env(db)
        a = _case(db, env, "提单用例")
        a_datasets = [_dataset(db, a, "提单-主数据"), _dataset(db, a, "提单-备用数据")]
        b = _case(db, env, "融资用例")
        b_dataset = _dataset(db, b, "融资-数据")
        other_project, other_env = _project_with_env(db, "对方系统")
        c = _case(db, other_env, "推送资产")
        c_dataset = _dataset(db, c, "推送-数据")
        db.commit()
        return SimpleNamespace(
            project_id=project.id, env_id=env.id, a_id=a.id, b_id=b.id, c_id=c.id,
            a_dataset_ids=[d.id for d in a_datasets], b_dataset_id=b_dataset.id,
            c_dataset_id=c_dataset.id, other_project_id=other_project.id, other_env_id=other_env.id)


class TestExecuteSingleCase:
    def test_case_id_in_the_body_must_match_the_path(self, app_client, world, launches):
        response = app_client.client.post(EXECUTE.format(world.b_id), json={"case_id": world.a_id})

        assert response.status_code == 400
        assert response.json() == {"detail": "case_id 不一致"}
        assert launches == [] and _stored_records(app_client) == []

    def test_unknown_case_is_404(self, app_client, launches):
        response = app_client.client.post(EXECUTE.format(999), json={"case_id": 999})

        assert response.status_code == 404
        assert response.json() == {"detail": "用例不存在: 999"}

    def test_creates_a_queued_record_and_submits_it_once(self, app_client, world, launches):
        response = app_client.client.post(EXECUTE.format(world.b_id), json={"case_id": world.b_id})

        assert response.status_code == 200, response.text
        record = response.json()
        assert (record["case_id"], record["env_id"], record["status"], record["trigger_type"]) == (
            world.b_id, world.env_id, "queued", "manual")   # 先排队；真正开跑由后台线程改成执行中
        assert record["dataset_id"] == world.b_dataset_id
        assert record["dataset_row"] == {"row_index": 1, "data": ROW, "label": "融资-数据"}
        assert (record["case_name"], record["env_name"], record["project_id"], record["project_name"]) == (
            "融资用例", "test", world.project_id, "订单系统")
        assert (record["created_by"], record["created_by_name"]) == (1, "测试员")

        assert _stored_records(app_client) == [
            (record["id"], world.b_id, world.b_dataset_id, world.env_id, "queued", None)]
        assert len(launches) == 1
        specs, concurrency = launches[0]
        assert concurrency == 4  # 缺省并发
        assert [asdict(s) for s in specs] == [
            {"execution_id": record["id"], "case_id": world.b_id, "env_id": world.env_id, "dataset_row": ROW,
             "resume": None}]

    def test_the_bound_environment_wins_over_the_one_in_the_request(self, app_client, world, launches):
        """请求里的 env_id 已废止（环境是用例属性）：即使给了别的环境，也用用例绑定的那个"""
        response = app_client.client.post(
            EXECUTE.format(world.b_id), json={"case_id": world.b_id, "env_id": world.other_env_id})

        record = response.json()
        assert (record["env_id"], record["env_name"]) == (world.env_id, "test")
        specs, _concurrency = launches[0]
        assert [s.env_id for s in specs] == [world.env_id]

    def test_case_without_an_environment_is_rejected_and_nothing_is_recorded(self, app_client, launches):
        with app_client.factory() as db:
            _project, env = _project_with_env(db)
            case = _case(db, env, "没绑环境的用例", bind_env=False)
            _dataset(db, case, "没绑环境-数据")
            db.commit()
            case_id = case.id

        response = app_client.client.post(EXECUTE.format(case_id), json={"case_id": case_id})

        assert response.status_code == 400
        assert response.json() == {"detail": "用例「没绑环境的用例」未绑定执行环境，请先在用例列表的「执行环境」列选择"}
        assert launches == [] and _stored_records(app_client) == []

    def test_explicit_dataset_id_runs_only_that_dataset(self, app_client, world, launches):
        chosen = world.a_dataset_ids[1]

        record = app_client.client.post(
            EXECUTE.format(world.a_id), json={"case_id": world.a_id, "dataset_id": chosen}).json()

        assert (record["dataset_id"], record["dataset_row"]["label"]) == (chosen, "提单-备用数据")
        assert [s.case_id for s in launches[0][0]] == [world.a_id]

    def test_without_a_choice_the_single_bound_dataset_is_used(self, app_client, world, launches):
        # launches 不能省：少了它，这次执行会真的提交进线程池，测试结束后线程还在查库
        record = app_client.client.post(EXECUTE.format(world.b_id), json={"case_id": world.b_id}).json()

        assert record["dataset_id"] == world.b_dataset_id
        assert len(launches) == 1

    def test_several_bound_datasets_need_an_explicit_choice(self, app_client, world, launches):
        response = app_client.client.post(EXECUTE.format(world.a_id), json={"case_id": world.a_id})

        assert response.status_code == 400
        assert response.json() == {
            "detail": "用例绑定了 2 个数据集，单次执行请显式指定 dataset_id（或用批量执行/方案多套并行）"}
        assert launches == [] and _stored_records(app_client) == []

    def test_case_without_a_bound_dataset_is_rejected(self, app_client, launches):
        with app_client.factory() as db:
            _project, env = _project_with_env(db)
            case = _case(db, env, "没绑数据集的用例")
            _dataset(db, case, "没勾选的数据", bound=False)
            db.commit()
            case_id = case.id

        response = app_client.client.post(EXECUTE.format(case_id), json={"case_id": case_id})

        assert response.status_code == 400
        assert response.json() == {"detail": "用例未绑定数据集：请先在用例列表「绑定数据集」勾选"}
        assert launches == [] and _stored_records(app_client) == []

    def test_explicit_dataset_must_belong_to_the_case(self, app_client, world, launches):
        """数据集按用例隔离：融资用例的数据集不能拿给提单用例跑"""
        response = app_client.client.post(
            EXECUTE.format(world.a_id), json={"case_id": world.a_id, "dataset_id": world.b_dataset_id})

        assert response.status_code == 400
        assert response.json() == {"detail": "数据集不属于该用例（数据集按用例隔离，请在用例自己的数据集中选择）"}
        assert launches == [] and _stored_records(app_client) == []

    def test_unknown_dataset_id_is_rejected(self, app_client, world, launches):
        response = app_client.client.post(EXECUTE.format(world.a_id), json={"case_id": world.a_id, "dataset_id": 999})

        assert response.status_code == 400
        assert response.json() == {"detail": "数据集不存在: 999"}
        assert launches == [] and _stored_records(app_client) == []

    def test_dataset_without_rows_is_rejected(self, app_client, launches):
        with app_client.factory() as db:
            _project, env = _project_with_env(db)
            case = _case(db, env, "空数据用例")
            _dataset(db, case, "空数据", rows=0)
            db.commit()
            case_id = case.id

        response = app_client.client.post(EXECUTE.format(case_id), json={"case_id": case_id})

        assert response.status_code == 400
        assert response.json() == {"detail": "数据集「空数据」无数据行，请先在数据集页完成入参配置"}
        assert launches == [] and _stored_records(app_client) == []

    @pytest.mark.parametrize("concurrency", [0, 17])
    def test_concurrency_outside_one_to_sixteen_is_rejected(self, app_client, world, launches, concurrency):
        response = app_client.client.post(
            EXECUTE.format(world.b_id), json={"case_id": world.b_id, "concurrency": concurrency})

        assert response.status_code == 400
        assert response.json() == {"detail": "并发数须在 1~16 之间"}
        # 参数不合法：没有任何东西交给线程池，也不留记录——记录建好之后才校验的话，
        # 会留下一条没有线程执行的 running 记录（拦住用例保存 6 小时；批量执行曾出过同一类问题）
        assert launches == [] and _stored_records(app_client) == []

    @pytest.mark.parametrize("concurrency", [1, 16])
    def test_concurrency_is_passed_on_to_the_pool(self, app_client, world, launches, concurrency):
        app_client.client.post(EXECUTE.format(world.b_id), json={"case_id": world.b_id, "concurrency": concurrency})

        assert launches[0][1] == concurrency


def _cannot_start():
    def spawn(name, target, args):
        raise RuntimeError("can't start new thread")
    return spawn


def _wait_until(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _in_flight():
    return bool(launch.get_supervisor().in_flight_ids())


class TestBatchExecute:
    def test_an_empty_selection_is_rejected(self, app_client, launches):
        response = app_client.client.post(BATCH, json={"case_ids": []})

        assert response.status_code == 400
        assert response.json() == {"detail": "请至少选择一个用例"}
        assert launches == []

    def test_records_are_expanded_per_dataset_and_per_run_then_submitted_together(self, app_client, world, launches):
        response = app_client.client.post(BATCH, json={
            "case_ids": [world.a_id, world.b_id], "counts": [2, 1], "concurrency": 3})

        assert response.status_code == 200, response.text
        records = response.json()
        # 提单用例跑 2 轮、每轮 2 套数据集；融资用例跑 1 轮、1 套
        assert [(r["case_id"], r["dataset_id"]) for r in records] == [
            (world.a_id, world.a_dataset_ids[0]), (world.a_id, world.a_dataset_ids[1]),
            (world.a_id, world.a_dataset_ids[0]), (world.a_id, world.a_dataset_ids[1]),
            (world.b_id, world.b_dataset_id)]
        assert all(r["status"] == "queued" and r["trigger_type"] == "manual" for r in records)
        assert {(r["env_id"], r["env_name"], r["project_name"]) for r in records} == {
            (world.env_id, "test", "订单系统")}
        assert _stored_records(app_client) == [
            (r["id"], r["case_id"], r["dataset_id"], world.env_id, "queued", None) for r in records]

        assert len(launches) == 1  # 整批一次提交
        specs, concurrency = launches[0]
        assert concurrency == 3 and [s.execution_id for s in specs] == [r["id"] for r in records]

    def test_counts_default_to_one_run_each(self, app_client, world, launches):
        records = app_client.client.post(BATCH, json={"case_ids": [world.a_id, world.b_id]}).json()

        assert [(r["case_id"], r["dataset_id"]) for r in records] == [
            (world.a_id, world.a_dataset_ids[0]), (world.a_id, world.a_dataset_ids[1]),
            (world.b_id, world.b_dataset_id)]
        assert launches[0][1] == 4  # 缺省并发

    def test_counts_must_line_up_with_case_ids(self, app_client, world, launches):
        response = app_client.client.post(BATCH, json={"case_ids": [world.a_id, world.b_id], "counts": [2]})

        assert response.status_code == 400
        assert response.json() == {"detail": "counts 长度必须与 case_ids 一致"}
        assert launches == [] and _stored_records(app_client) == []

    @pytest.mark.parametrize("count", [0, -1, 10000])
    def test_run_count_outside_one_to_9999_is_rejected(self, app_client, world, launches, count):
        response = app_client.client.post(BATCH, json={"case_ids": [world.b_id], "counts": [count]})

        assert response.status_code == 400
        assert response.json() == {"detail": "执行次数须在 1~9999 之间"}
        assert launches == [] and _stored_records(app_client) == []

    def test_concurrency_outside_one_to_sixteen_is_rejected(self, app_client, world, launches):
        response = app_client.client.post(BATCH, json={"case_ids": [world.b_id], "concurrency": 0})

        assert response.status_code == 400
        assert response.json() == {"detail": "并发数须在 1~16 之间"}
        assert launches == [] and _stored_records(app_client) == []

    def test_unknown_case_rejects_the_whole_batch(self, app_client, world, launches):
        response = app_client.client.post(BATCH, json={"case_ids": [world.a_id, 999]})

        assert response.status_code == 404
        assert response.json() == {"detail": "用例不存在: 999"}
        assert launches == [] and _stored_records(app_client) == []  # 先校验后建记录：可执行的用例也不留记录

    def test_unexecutable_member_rejects_the_whole_batch_before_any_record(self, app_client, world, launches):
        """前面的用例可执行、后面的不行：整批拒绝，不能留下一条永远不会执行的 running 记录"""
        with app_client.factory() as db:
            env = db.get(models.Environment, world.env_id)
            bad = _case(db, env, "没绑环境的用例", bind_env=False)
            _dataset(db, bad, "没绑环境-数据")
            db.commit()
            bad_id = bad.id

        response = app_client.client.post(BATCH, json={"case_ids": [world.a_id, bad_id]})

        assert response.status_code == 400
        assert response.json() == {
            "detail": "用例 没绑环境的用例: 用例「没绑环境的用例」未绑定执行环境，请先在用例列表的「执行环境」列选择"}
        assert launches == [] and _stored_records(app_client) == []

    def test_records_whose_threads_cannot_start_are_failed_with_a_reason(self, app_client, world, monkeypatch):
        """线程起不来（系统线程耗尽）：记录不能停在排队中——当场收尾成失败、写明原因；
        请求本身照常返回，响应里看到的就是失败后的状态"""
        monkeypatch.setattr(runner, "run_execution_background", lambda *args: None)
        monkeypatch.setattr(supervisor_module, "_spawn", _cannot_start())

        response = app_client.client.post(BATCH, json={"case_ids": [world.a_id]})

        assert response.status_code == 200, response.text
        records = response.json()
        assert [r["status"] for r in records] == ["failed", "failed"]  # 提单用例绑了 2 套数据集
        assert all(r["summary"]["error"].startswith("执行未能启动") and r["ended_at"] for r in records)
        with app_client.factory() as db:
            assert db.get(models.TestCase, world.a_id).last_exec_status == "failed"

    def test_only_the_record_whose_thread_cannot_start_is_failed(self, app_client, world, monkeypatch):
        """一批里只有第一条起不了线程：它当场收尾，其余的照常交给执行线程"""
        started = []
        monkeypatch.setattr(runner, "run_execution_background", lambda execution_id, *args: started.append(execution_id))
        real_spawn = supervisor_module._spawn
        attempts = []

        def first_one_fails(name, target, args):
            attempts.append(name)
            if len(attempts) == 1:
                raise RuntimeError("can't start new thread")
            real_spawn(name, target, args)

        monkeypatch.setattr(supervisor_module, "_spawn", first_one_fails)

        response = app_client.client.post(BATCH, json={"case_ids": [world.b_id, world.a_id]})

        assert response.status_code == 200, response.text
        assert len(attempts) == 3
        assert _wait_until(lambda: len(started) == 2), "其余两条应被真正执行"
        with app_client.factory() as db:
            rows = db.query(models.ExecutionRecord).order_by(models.ExecutionRecord.id).all()
        assert rows[0].status == "failed" and rows[0].summary["error"].startswith("执行未能启动")
        assert rows[0].ended_at is not None
        # 另两条交给了替身执行（替身不改状态）：仍是排队中，没有被连坐
        assert [r.status for r in rows[1:]] == ["queued", "queued"]

    @pytest.mark.usefixtures("own_threads")
    def test_a_queued_record_can_be_terminated_and_is_never_run(self, app_client, world, monkeypatch):
        """排队中的记录被终止：轮到它时不再执行，状态保持「已终止」。
        走真实的 run_execution_background（「排队期间被终止就跳过」在那里面），只把真正干活的
        DagExecutor 换成会等待的替身"""
        gate = threading.Event()
        ran = []

        class BlockingExecutor:
            def __init__(self, snapshot, store, **kwargs):
                self.record_id = store.execution_id

            def execute(self, execution_id):
                ran.append(self.record_id)
                gate.wait(10)
                return _outcome()

        monkeypatch.setattr(runner, "DagExecutor", BlockingExecutor)
        released = False
        try:
            # 并发 1：第一条占着线程，第二条排队
            records = app_client.client.post(BATCH, json={"case_ids": [world.b_id, world.c_id], "concurrency": 1}).json()
            assert _wait_until(lambda: ran == [records[0]["id"]])
            with app_client.factory() as db:
                assert db.get(models.ExecutionRecord, records[1]["id"]).status == "queued"

            response = app_client.client.post(TERMINATE.format(records[1]["id"]))

            assert response.status_code == 200, response.text
            assert response.json()["status"] == "terminated"
            gate.set()
            released = True
            assert _wait_until(lambda: not _in_flight()), "两条都离开了在途登记表"
            with app_client.factory() as db:
                # 被终止的那条轮到时被跳过：没有执行，状态也没被改写
                assert db.get(models.ExecutionRecord, records[1]["id"]).status == "terminated"
            assert ran == [records[0]["id"]]
        finally:
            if not released:
                gate.set()


def _seed_history(app_client):
    """六条执行记录（id 递增），开始时间故意不按 id 单调，排序才有区分度：
    订单系统——提单：r1 成功(测试员, 1 日)、r2 失败(同事, 4 日)、r5 运行中(测试员, 3 日，方案)；
              融资：r3 成功(测试员, 2 日)、r6 失败(同事, 6 日，方案)
    对方系统——推送资产：r4 成功(测试员, 5 日)"""
    with app_client.factory() as db:
        project, env = _project_with_env(db)
        a = _case(db, env, "提单用例")
        b = _case(db, env, "融资用例")
        other_project, other_env = _project_with_env(db, "对方系统")
        c = _case(db, other_env, "推送资产")
        plan = models.ExecutionPlan(project_id=project.id, name="夜间方案")
        db.add(plan)
        db.flush()
        rows = [(a, env, 1, "success", 1, None), (a, env, 2, "failed", 4, None),
                (b, env, 1, "success", 2, None), (c, other_env, 1, "success", 5, None),
                (a, env, 1, "running", 3, plan.id), (b, env, 2, "failed", 6, plan.id)]
        ids = []
        for case, record_env, created_by, status, day, plan_id in rows:
            record = models.ExecutionRecord(case_id=case.id, env_id=record_env.id, status=status,
                                            created_by=created_by, plan_id=plan_id,
                                            started_at=datetime(2026, 1, day, 10))
            db.add(record)
            db.flush()
            ids.append(record.id)
        db.commit()
        return SimpleNamespace(r=ids, a_id=a.id, b_id=b.id, c_id=c.id, env_id=env.id,
                               other_env_id=other_env.id,
                               project_id=project.id, other_project_id=other_project.id, plan_id=plan.id)


def _list(client, **params):
    response = client.get(LIST, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def _ids(page) -> list:
    return [item["id"] for item in page["items"]]


class TestListExecutions:
    def test_returns_the_newest_page_and_the_unfiltered_total(self, app_client):
        history = _seed_history(app_client)
        r = history.r

        page = _list(app_client.client)

        assert list(page) == ["items", "total"]
        assert (_ids(page), page["total"]) == ([r[5], r[4], r[3], r[2], r[1], r[0]], 6)

    def test_empty_when_there_are_no_records(self, app_client):
        assert _list(app_client.client) == {"items": [], "total": 0}

    def test_filters_by_case(self, app_client):
        history = _seed_history(app_client)
        r = history.r

        page = _list(app_client.client, case_id=history.a_id)

        assert (_ids(page), page["total"]) == ([r[4], r[1], r[0]], 3)

    def test_filters_by_status(self, app_client):
        history = _seed_history(app_client)
        r = history.r

        page = _list(app_client.client, status="failed")

        assert (_ids(page), page["total"]) == ([r[5], r[1]], 2)

    def test_filters_by_creator(self, app_client):
        history = _seed_history(app_client)
        r = history.r

        page = _list(app_client.client, created_by=2)

        assert (_ids(page), page["total"]) == ([r[5], r[1]], 2)

    def test_filters_by_plan(self, app_client):
        history = _seed_history(app_client)
        r = history.r

        page = _list(app_client.client, plan_id=history.plan_id)

        assert (_ids(page), page["total"]) == ([r[5], r[4]], 2)

    def test_filters_by_env(self, app_client):
        history = _seed_history(app_client)
        r = history.r

        page = _list(app_client.client, env_id=history.env_id)
        other_page = _list(app_client.client, env_id=history.other_env_id)

        # 环境是记录自身的快照列（执行时落库），只筛本环境记录，不联表
        assert (_ids(page), page["total"]) == ([r[5], r[4], r[2], r[1], r[0]], 5)
        assert (_ids(other_page), other_page["total"]) == ([r[3]], 1)

    def test_filters_by_project(self, app_client):
        history = _seed_history(app_client)
        r = history.r

        page = _list(app_client.client, project_id=history.project_id)

        assert (_ids(page), page["total"]) == ([r[5], r[4], r[2], r[1], r[0]], 5)  # 对方系统的 r4 不在内

    def test_case_name_filter_matches_part_of_the_name_and_combines_with_other_filters(self, app_client):
        history = _seed_history(app_client)
        r = history.r

        page = _list(app_client.client, case_name="提单")
        elsewhere = _list(app_client.client, case_name="提单", project_id=history.other_project_id)

        assert (_ids(page), page["total"]) == ([r[4], r[1], r[0]], 3)
        assert (elsewhere["items"], elsewhere["total"]) == ([], 0)

    def test_time_range_applies_to_the_start_time(self, app_client):
        history = _seed_history(app_client)
        r = history.r

        page = _list(app_client.client, start_time="2026-01-02T00:00:00", end_time="2026-01-04T23:59:59")

        assert (_ids(page), page["total"]) == ([r[4], r[2], r[1]], 3)  # 3 日、2 日、4 日

    def test_pagination_slices_the_filtered_set_and_keeps_the_total(self, app_client):
        history = _seed_history(app_client)
        r = history.r

        first = _list(app_client.client, limit=2)
        second = _list(app_client.client, limit=2, offset=2)
        beyond = _list(app_client.client, limit=2, offset=100)

        assert (_ids(first), first["total"]) == ([r[5], r[4]], 6)
        assert (_ids(second), second["total"]) == ([r[3], r[2]], 6)
        assert (beyond["items"], beyond["total"]) == ([], 6)

    def test_sorts_by_start_time_in_either_direction(self, app_client):
        history = _seed_history(app_client)
        r = history.r

        ascending = _ids(_list(app_client.client, sort_by="started_at", order="asc"))
        descending = _ids(_list(app_client.client, sort_by="started_at", order="desc"))

        assert ascending == [r[0], r[2], r[4], r[1], r[3], r[5]]  # 1, 2, 3, 4, 5, 6 日
        assert descending == [r[5], r[3], r[1], r[4], r[2], r[0]]

    def test_unknown_sort_field_or_direction_is_rejected(self, app_client):
        bad_field = app_client.client.get(LIST, params={"sort_by": "status"})
        bad_order = app_client.client.get(LIST, params={"order": "up"})

        assert bad_field.status_code == 400
        assert bad_field.json() == {"detail": "不支持的排序字段: status"}
        assert bad_order.status_code == 400
        assert bad_order.json() == {"detail": "order 仅支持 asc / desc"}

    def test_display_names_are_filled_in(self, app_client):
        history = _seed_history(app_client)

        item = _list(app_client.client, case_id=history.a_id, status="running")["items"][0]

        assert (item["case_name"], item["env_name"]) == ("提单用例", "test")
        assert (item["project_id"], item["project_name"]) == (history.project_id, "订单系统")
        assert (item["plan_id"], item["plan_name"], item["created_by_name"]) == (
            history.plan_id, "夜间方案", "测试员")
        assert item["steps"] == []

    def test_a_bad_datetime_is_a_validation_error(self, app_client):
        response = app_client.client.get(LIST, params={"start_time": "not-a-date"})

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"


def _seed_stats(app_client):
    """两条近 1 小时内的执行（成功、失败各一）、一条 20 天前的成功、一条 2020 年的成功，都在订单系统；
    对方系统另有一条刚刚的失败"""
    with app_client.factory() as db:
        _project, env = _project_with_env(db)
        a = _case(db, env, "提单用例")
        other_project, other_env = _project_with_env(db, "对方系统")
        c = _case(db, other_env, "推送资产")
        now = datetime.now()
        rows = [(a, env, "success", now), (a, env, "failed", now - timedelta(hours=1)),
                (a, env, "success", now - timedelta(days=20)), (a, env, "success", datetime(2020, 1, 1)),
                (c, other_env, "failed", now)]
        for case, record_env, status, started_at in rows:
            db.add(models.ExecutionRecord(case_id=case.id, env_id=record_env.id, status=status, started_at=started_at))
        db.commit()
        return SimpleNamespace(project_id=_project.id, other_project_id=other_project.id)


class TestExecutionStats:
    def test_counts_recent_records_and_the_pass_rate(self, app_client):
        stats = _seed_stats(app_client)

        response = app_client.client.get(f"{LIST}/stats", params={"days": 7, "project_id": stats.project_id})

        assert response.status_code == 200, response.text
        assert response.json() == {"count": 2, "passed": 1, "rate": 50, "days": 7}

    def test_without_a_project_filter_every_project_counts(self, app_client):
        _seed_stats(app_client)

        body = app_client.client.get(f"{LIST}/stats", params={"days": 7}).json()

        assert body == {"count": 3, "passed": 1, "rate": 33, "days": 7}  # 订单系统 2 条 + 对方系统 1 条

    def test_the_window_widens_with_days(self, app_client):
        stats = _seed_stats(app_client)

        body = app_client.client.get(f"{LIST}/stats", params={"days": 30, "project_id": stats.project_id}).json()

        assert (body["count"], body["passed"], body["rate"]) == (3, 2, 67)  # 20 天前的那条进了窗口

    def test_project_filter_counts_only_that_projects_records(self, app_client):
        stats = _seed_stats(app_client)

        body = app_client.client.get(f"{LIST}/stats", params={"days": 7, "project_id": stats.other_project_id}).json()

        assert (body["count"], body["passed"], body["rate"]) == (1, 0, 0)

    def test_without_records_the_rate_is_null(self, app_client):
        body = app_client.client.get(f"{LIST}/stats").json()

        assert body == {"count": 0, "passed": 0, "rate": None, "days": 7}

    @pytest.mark.parametrize("days", [0, 366])
    def test_days_outside_one_to_365_is_rejected(self, app_client, days):
        response = app_client.client.get(f"{LIST}/stats", params={"days": days})

        assert response.status_code == 400
        assert response.json() == {"detail": "天数须在 1~365 之间"}


class _FrozenDatetime(datetime):
    """固定在 2026-12-09 12:00 的时钟（路由里只用到 now）"""

    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 12, 9, 12, 0, 0)


def _seed_for_cleanup(app_client):
    """一条 38 天前的旧记录（带步骤和断言）、一条 2020 年的、一条 4 小时前的"""
    with app_client.factory() as db:
        _project, env = _project_with_env(db)
        case = _case(db, env, "提单用例")
        old = models.ExecutionRecord(case_id=case.id, env_id=env.id, status="success",
                                     started_at=datetime(2026, 11, 1, 10))
        ancient = models.ExecutionRecord(case_id=case.id, env_id=env.id, status="failed",
                                         started_at=datetime(2020, 1, 1, 10))
        recent = models.ExecutionRecord(case_id=case.id, env_id=env.id, status="success",
                                        started_at=datetime(2026, 12, 9, 8))
        db.add_all([old, ancient, recent])
        db.flush()
        step = _step(db, old, node_id="n1")
        db.add(models.AssertionRecord(step_id=step.id, rule_type="json_path_equals", rule_config={}))
        db.commit()
        return SimpleNamespace(old=old.id, ancient=ancient.id, recent=recent.id, step=step.id)


class TestCleanup:
    def test_deletes_records_that_started_before_the_cutoff_together_with_their_steps(self, app_client, monkeypatch):
        monkeypatch.setattr(executions_router, "datetime", _FrozenDatetime)
        ids = _seed_for_cleanup(app_client)

        response = app_client.client.delete(f"{LIST}/cleanup", params={"days": 30})

        assert response.status_code == 200, response.text
        assert response.json() == {"message": "已清理 2 条 30 天前的执行记录", "deleted": 2, "days": 30}
        with app_client.factory() as db:
            assert [r.id for r in db.query(models.ExecutionRecord).all()] == [ids.recent]
            assert db.query(models.StepRecord).count() == 0  # 步骤和断言随记录一起清掉
            assert db.query(models.AssertionRecord).count() == 0

    def test_nothing_old_enough_deletes_nothing(self, app_client, monkeypatch):
        monkeypatch.setattr(executions_router, "datetime", _FrozenDatetime)

        response = app_client.client.delete(f"{LIST}/cleanup")

        assert response.status_code == 200
        assert response.json() == {"message": "已清理 0 条 30 天前的执行记录", "deleted": 0, "days": 30}

    def test_days_must_be_positive(self, app_client, monkeypatch):
        monkeypatch.setattr(executions_router, "datetime", _FrozenDatetime)
        ids = _seed_for_cleanup(app_client)

        response = app_client.client.delete(f"{LIST}/cleanup", params={"days": 0})

        assert response.status_code == 400
        assert response.json() == {"detail": "天数必须大于 0"}
        with app_client.factory() as db:
            assert sorted(r.id for r in db.query(models.ExecutionRecord).all()) == sorted(
                [ids.old, ids.ancient, ids.recent])

    def test_unknown_project_is_404(self, app_client, monkeypatch):
        monkeypatch.setattr(executions_router, "datetime", _FrozenDatetime)
        ids = _seed_for_cleanup(app_client)

        response = app_client.client.delete(f"{LIST}/cleanup", params={"days": 30, "project_id": 999})

        assert response.status_code == 404
        assert response.json() == {"detail": "项目不存在"}
        with app_client.factory() as db:
            assert sorted(r.id for r in db.query(models.ExecutionRecord).all()) == sorted(
                [ids.old, ids.ancient, ids.recent])

    def test_only_admins_may_clean_up(self, app_client, monkeypatch):
        monkeypatch.setattr(executions_router, "datetime", _FrozenDatetime)
        ids = _seed_for_cleanup(app_client)
        app_client.app.dependency_overrides[app_client.get_current_user] = lambda: models.User(
            id=2, username="colleague", name="同事", role="member")

        response = app_client.client.delete(f"{LIST}/cleanup", params={"days": 30})

        assert response.status_code == 403
        assert response.json() == {"detail": "需要管理员权限"}
        with app_client.factory() as db:
            assert sorted(r.id for r in db.query(models.ExecutionRecord).all()) == sorted(
                [ids.old, ids.ancient, ids.recent])


def _seed_report(db, *, assertions=()):
    """一份可重放的失败报告：接口 POST /order，用例「下单链路」的节点 n1 绑它，n1 这一步失败"""
    project, env = _project_with_env(db)
    api = models.ApiDefinition(project_id=project.id, name="下单", code="order_create", method="POST",
                               path="/order", request_template={}, headers_template={})
    db.add(api)
    db.flush()
    case = models.TestCase(project_id=project.id, name="下单链路", env_id=env.id,
                           dag_config={"nodes": [{"id": "n1"}, {"id": "n2"}], "edges": []})
    db.add(case)
    db.flush()
    db.add(models.CaseNodeConfig(case_id=case.id, node_id="n1", api_id=api.id, assertions=list(assertions)))
    execution = models.ExecutionRecord(case_id=case.id, env_id=env.id, status="failed", summary={})
    db.add(execution)
    db.flush()
    step = _step(db, execution, node_id="n1", request_body={"bl_no": "BL001"})
    db.commit()
    return SimpleNamespace(env_id=env.id, api_id=api.id, case_id=case.id,
                           execution_id=execution.id, step_id=step.id)


@pytest.fixture()
def transport(monkeypatch):
    """重放的网络层替身：HttpClient 构建 / 登录 / 发送三步只记录，不出本进程"""
    calls = SimpleNamespace(sent=[], logins=0, response={"code": 0, "data": {"id": 7}}, login_error=None)
    client = SimpleNamespace(headers={"Content-Type": "application/json"}, session=None)

    def fake_login(_client, _env):
        calls.logins += 1
        if calls.login_error:
            raise RuntimeError(calls.login_error)

    def fake_send(_db, http_client, api, body, file_fields=None, timeout=15, headers=None, cipher_out=None):
        calls.sent.append({"code": api.code, "body": body, "headers": dict(http_client.headers), "timeout": timeout})
        return 200, calls.response, None

    monkeypatch.setattr(replay_service, "build_http_client", lambda env: client)
    monkeypatch.setattr(replay_service, "login", fake_login)
    monkeypatch.setattr(replay_service, "send_request", fake_send)
    return calls


class TestReplayStep:
    def test_body_is_required(self, app_client):
        response = app_client.client.post(REPLAY.format(1))

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"

    def test_unknown_step_is_404(self, app_client):
        response = app_client.client.post(REPLAY.format(999), json={})

        assert response.status_code == 404
        assert response.json() == {"detail": "步骤不存在: 999"}

    def test_step_whose_execution_lost_its_environment_is_rejected(self, app_client):
        with app_client.factory() as db:
            refs = _seed_report(db)
            delete_environment(db, db.get(models.Environment, refs.env_id))  # 历史记录的环境外键被置空

        response = app_client.client.post(REPLAY.format(refs.step_id), json={})

        assert response.status_code == 400
        assert response.json() == {"detail": "原执行记录缺失或无环境/用例信息，无法重放"}

    def test_rejected_when_the_api_is_gone(self, app_client):
        with app_client.factory() as db:
            refs = _seed_report(db)
            db.get(models.ApiDefinition, refs.api_id).path = "/moved"
            db.commit()

        response = app_client.client.post(REPLAY.format(refs.step_id), json={})

        assert response.status_code == 404
        assert response.json() == {"detail": "接口已不存在或已改路径: /order"}

    def test_resends_the_snapshot_body_and_reports_the_outcome(self, app_client, transport):
        with app_client.factory() as db:
            refs = _seed_report(db)

        response = app_client.client.post(REPLAY.format(refs.step_id), json={})

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["status_code"], body["error"], body["passed"]) == (200, None, True)
        assert body["request_body"] == {"bl_no": "BL001"}
        assert body["response_body"] == {"code": 0, "data": {"id": 7}}
        assert (body["assertions"], body["extracted"], body["cipher"]) == ([], {}, None)
        assert isinstance(body["elapsed_ms"], int)
        assert transport.logins == 1
        assert transport.sent == [{"code": "order_create", "body": {"bl_no": "BL001"},
                                   "headers": {"Content-Type": "application/json"}, "timeout": 15}]
        with app_client.factory() as db:
            step = db.get(models.StepRecord, refs.step_id)
            # 报告内容不改：步骤仍是失败，只打「已重放通过」的点
            assert (step.status, step.replay_passed_at is not None) == ("failed", True)
        assert _op_logs(app_client, "execute", "api") == [(refs.api_id, f"replay step#{refs.step_id} (下单)", "tester")]

    def test_an_edited_body_is_sent_instead_of_the_snapshot(self, app_client, transport):
        with app_client.factory() as db:
            refs = _seed_report(db)

        response = app_client.client.post(REPLAY.format(refs.step_id), json={"body_override": {"bl_no": "BL002"}})

        assert response.status_code == 200
        assert transport.sent[0]["body"] == {"bl_no": "BL002"}
        assert response.json()["request_body"] == {"bl_no": "BL002"}

    def test_a_step_whose_stored_request_body_was_cut_cannot_be_replayed_as_it_is(self, app_client, transport):
        """存下来的请求体超过落库上限、只有前半截：不能原样重放——半截请求体会连标记一起发给
        被测系统，「重放通过」之后同步进数据集的也是半截"""
        with app_client.factory() as db:
            refs = _seed_report(db)
            db.get(models.StepRecord, refs.step_id).request_body = {
                "bl_no": "BL001", "__truncated__": {"original_bytes": 9 * 1024 * 1024}}
            db.commit()

        response = app_client.client.post(REPLAY.format(refs.step_id), json={})

        assert response.status_code == 400
        assert response.json() == {"detail": "这一步的请求体过大，报告里没有完整保存，不能原样重放；请改写请求体后再重放"}
        assert transport.sent == []                                   # 什么都没发出去
        with app_client.factory() as db:
            assert db.get(models.StepRecord, refs.step_id).replay_passed_at is None

    def test_an_edited_body_is_replayed_even_if_the_stored_one_was_cut(self, app_client, transport):
        """改写了请求体的不受影响：发的是改写后的那份"""
        with app_client.factory() as db:
            refs = _seed_report(db)
            db.get(models.StepRecord, refs.step_id).request_body = {"bl_no": "BL001", "__truncated__": {"original_bytes": 9}}
            db.commit()

        response = app_client.client.post(REPLAY.format(refs.step_id), json={"body_override": {"bl_no": "BL002"}})

        assert response.status_code == 200
        assert transport.sent[0]["body"] == {"bl_no": "BL002"}

    def test_login_failure_is_reported_as_a_failed_replay(self, app_client, transport):
        with app_client.factory() as db:
            refs = _seed_report(db)
        transport.login_error = "口令错误"

        response = app_client.client.post(REPLAY.format(refs.step_id), json={})

        assert response.status_code == 200
        body = response.json()
        assert (body["status_code"], body["error"], body["passed"]) == (0, "登录失败", False)
        assert body["response_body"] == {"error": "口令错误"}
        assert transport.sent == []  # 没登录上就不发请求
        with app_client.factory() as db:
            assert db.get(models.StepRecord, refs.step_id).replay_passed_at is None

    def test_current_node_assertions_decide_whether_the_replay_passed(self, app_client, transport):
        """断言规则取节点当前配置；全过才打「已重放通过」的点"""
        with app_client.factory() as db:
            refs = _seed_report(db, assertions=[{"type": "json_path_equals", "path": "$.code", "expected": 0}])
        transport.response = {"code": 1}

        failed = app_client.client.post(REPLAY.format(refs.step_id), json={}).json()

        assert (failed["passed"], failed["assertions"][0]["pass"]) == (False, False)
        with app_client.factory() as db:
            assert db.get(models.StepRecord, refs.step_id).replay_passed_at is None

        transport.response = {"code": 0}
        passed = app_client.client.post(REPLAY.format(refs.step_id), json={}).json()

        assert (passed["passed"], passed["assertions"][0]["pass"]) == (True, True)
        with app_client.factory() as db:
            assert db.get(models.StepRecord, refs.step_id).replay_passed_at is not None


def _seed_failed_report(db, *, statuses=("success", "failed")):
    """一条失败的报告：节点 n1 成功、n2 失败；带编排指纹、绑了数据集——续跑的两项前置"""
    project, env = _project_with_env(db)
    case = models.TestCase(project_id=project.id, name="下单链路", env_id=env.id,
                           dag_config={"nodes": [{"id": "n1"}, {"id": "n2"}],
                                       "edges": [{"source": "n1", "target": "n2"}]})
    db.add(case)
    db.flush()
    for node in ("n1", "n2"):
        db.add(models.CaseNodeConfig(case_id=case.id, node_id=node))
    db.flush()
    dataset = _dataset(db, case, "下单-数据")
    record = models.ExecutionRecord(
        case_id=case.id, env_id=env.id, status="failed", dataset_id=dataset.id, summary={},
        orchestration_fingerprint=compute_structure_fingerprint(case.dag_config, node_bindings_of(db, case.id)))
    db.add(record)
    db.flush()
    for node, status in zip(("n1", "n2"), statuses):
        _step(db, record, node_id=node, status=status)
    db.commit()
    return SimpleNamespace(case_id=case.id, env_id=env.id, record_id=record.id)


@pytest.fixture()
def resume_launches(monkeypatch):
    """续跑不再自己起线程，而是交给执行主管：截断「提交」这一步，只记下提交的 specs
    （队列放不放得下的检查照常走）。线程要做的事由 _run_thread 同步跑一遍"""
    submitted = []
    monkeypatch.setattr(replay_service, "submit_batch_execution",
                        lambda specs, concurrency=4: submitted.append((list(specs), concurrency)))
    return submitted


def _run_thread(spec):
    """把执行线程要做的事在这里同步跑一遍（走真实的执行入口；执行器由各测试换成记录器）"""
    runner.run_execution_background(spec.execution_id, spec.case_id, spec.env_id, spec.dataset_row, spec.resume)


def _outcome(status="success"):
    return ExecutionOutcome(status=status, summary={"total": 2, "passed": 2, "failed": 0, "leftover": []},
                            ended_at=datetime.now())


@pytest.fixture()
def executor(monkeypatch):
    """执行器替身：只记下拿到的续跑计划（后台线程的会话随即关闭，这里只留带得出来的东西），
    交回一个成功的结果——收尾照常走"""
    seen = []

    def fake_executor(_snapshot, store, **kwargs):
        plan = kwargs["resume"]
        seen.append({"execution_id": store.execution_id, "dataset_row": kwargs["dataset_row"],
                     "resume": None if plan is None else {"start_index": plan.start_index,
                                                          "has_replay": plan.replay is not None}})
        return SimpleNamespace(execute=lambda execution_id: _outcome())

    monkeypatch.setattr(runner, "DagExecutor", fake_executor)
    return seen


def _only_launch(resume_launches):
    assert len(resume_launches) == 1                       # 一条执行、一次提交
    (specs, concurrency), = resume_launches
    assert concurrency == 1 and len(specs) == 1
    return specs[0]


class TestResumeExecution:
    def test_unknown_record_is_404(self, app_client, resume_launches):
        response = app_client.client.post(RESUME.format(999))

        assert response.status_code == 404
        assert response.json() == {"detail": "执行记录不存在: 999"}
        assert resume_launches == []

    def test_only_failed_reports_can_be_resumed(self, app_client, resume_launches):
        with app_client.factory() as db:
            refs = _seed_failed_report(db)
            db.get(models.ExecutionRecord, refs.record_id).status = "success"
            db.commit()

        response = app_client.client.post(RESUME.format(refs.record_id))

        assert response.status_code == 400
        assert response.json() == {"detail": "仅失败或已中断的报告可续跑（当前状态: success），成功/执行中请直接执行"}
        assert resume_launches == []

    @pytest.mark.parametrize("status", ["running", "queued"])
    def test_unfinished_reports_cannot_be_resumed(self, app_client, resume_launches, status):
        with app_client.factory() as db:
            refs = _seed_failed_report(db)
            db.get(models.ExecutionRecord, refs.record_id).status = status
            db.commit()

        response = app_client.client.post(RESUME.format(refs.record_id))

        assert response.status_code == 400
        assert "仅失败或已中断的报告可续跑" in response.json()["detail"]
        assert resume_launches == []

    def test_report_from_before_the_feature_is_rejected(self, app_client, resume_launches):
        with app_client.factory() as db:
            refs = _seed_failed_report(db)
            db.get(models.ExecutionRecord, refs.record_id).orchestration_fingerprint = None
            db.commit()

        response = app_client.client.post(RESUME.format(refs.record_id))

        assert response.status_code == 400
        assert response.json() == {"detail": "该报告产生于续跑功能上线前（无编排指纹），请重新执行一次后再续跑"}

    def test_structure_changed_since_the_report_is_rejected(self, app_client, resume_launches):
        with app_client.factory() as db:
            refs = _seed_failed_report(db)
            db.get(models.TestCase, refs.case_id).dag_config = {  # 报告之后加了节点
                "nodes": [{"id": "n1"}, {"id": "n2"}, {"id": "n3"}], "edges": []}
            db.commit()

        response = app_client.client.post(RESUME.format(refs.record_id))

        assert response.status_code == 400
        assert response.json() == {"detail": "编排结构已变更（节点/连线/接口绑定与报告时不一致），请重新执行"}
        with app_client.factory() as db:
            assert db.get(models.ExecutionRecord, refs.record_id).status == "failed"  # 被拒不改状态

    def test_report_without_environment_information_is_rejected(self, app_client, resume_launches):
        with app_client.factory() as db:
            refs = _seed_failed_report(db)
            db.get(models.ExecutionRecord, refs.record_id).env_id = None
            db.commit()

        response = app_client.client.post(RESUME.format(refs.record_id))

        assert response.status_code == 400
        assert response.json() == {"detail": "记录缺少环境信息，无法续跑"}

    def test_report_without_a_dataset_is_rejected(self, app_client, resume_launches):
        with app_client.factory() as db:
            refs = _seed_failed_report(db)
            db.get(models.ExecutionRecord, refs.record_id).dataset_id = None
            db.commit()

        response = app_client.client.post(RESUME.format(refs.record_id))

        assert response.status_code == 400
        assert response.json() == {"detail": "原执行未绑定数据集（或数据集已无数据行），续跑需绑定数据集，请重新执行"}

    def test_report_with_nothing_left_to_run_is_rejected(self, app_client, resume_launches):
        with app_client.factory() as db:
            refs = _seed_failed_report(db, statuses=("success", "success"))  # 无失败节点、摘要里也没有未执行节点

        response = app_client.client.post(RESUME.format(refs.record_id))

        assert response.status_code == 400
        assert response.json() == {"detail": "报告中无可续跑的失败节点（异常中断且无未执行节点），请重新执行"}
        assert resume_launches == []

    def test_marks_the_record_queued_and_resumes_from_the_first_failed_node(self, app_client, resume_launches, executor):
        """续跑和普通执行走同一条路：交给执行主管，先排队、真正开跑才变执行中（此前自己起线程，
        不计入并发上限，停机时也不在等待之列）"""
        with app_client.factory() as db:
            refs = _seed_failed_report(db)

        response = app_client.client.post(RESUME.format(refs.record_id))

        assert response.status_code == 200, response.text
        assert response.json()["status"] == "queued"
        spec = _only_launch(resume_launches)
        assert (spec.execution_id, spec.case_id, spec.env_id) == (refs.record_id, refs.case_id, refs.env_id)
        assert spec.dataset_row == ROW and spec.resume["start_node"] == "n2"
        assert spec.resume["suppress_notify"] is True          # 续跑是调试动作，不发企微通知
        assert _op_logs(app_client, "execute", "case") == [
            (refs.case_id, f"resume execution#{refs.record_id} from node n2", "tester")]

        _run_thread(spec)   # 执行线程要做的事在这里同步跑一遍（执行器已换成记录器）

        assert len(executor) == 1
        # 跳过已成功的 n1（拓扑序的第 0 个）；起点上次请求层就失败，没有可重放的响应快照
        assert executor[0]["resume"] == {"start_index": 1, "has_replay": False}
        assert executor[0]["dataset_row"] == ROW   # 数据集取当前行
        assert executor[0]["execution_id"] == refs.record_id
        with app_client.factory() as db:
            assert db.get(models.ExecutionRecord, refs.record_id).status == "success"   # 真正跑完了

    def test_a_resume_that_fails_before_its_first_step_can_be_resumed_again(self, app_client, resume_launches, monkeypatch):
        """续跑的线程在第一步落库之前就失败了（这里是登录失败）：旧的失败步骤还在，报告还能再续跑。
        旧的失败步骤清早了的话，这一步失败之后报告里再没有失败节点——再也续不了（审查抓到的回归）"""
        from app.engine import dag_executor as engine_module
        with app_client.factory() as db:
            refs = _seed_failed_report(db)
        assert app_client.client.post(RESUME.format(refs.record_id)).status_code == 200
        spec = _only_launch(resume_launches)
        monkeypatch.setattr(engine_module, "build_http_client", lambda env: SimpleNamespace(session=None))
        monkeypatch.setattr(engine_module, "build_db_client", lambda env: None)
        monkeypatch.setattr(engine_module, "login",
                           lambda client, env: (_ for _ in ()).throw(RuntimeError("登录失败：连接超时")))

        _run_thread(spec)               # 走真实的引擎

        with app_client.factory() as db:
            steps = [(s.node_id, s.status) for s in db.query(models.StepRecord).filter_by(execution_id=refs.record_id)]
            assert steps == [("n1", "success"), ("n2", "failed")]       # 旧的失败步骤和它的请求 / 响应证据都还在
            assert db.get(models.ExecutionRecord, refs.record_id).summary["error"] == "登录失败：连接超时"
        assert app_client.client.post(RESUME.format(refs.record_id)).status_code == 200
        assert len(resume_launches) == 2

    def test_an_interrupted_report_resumes_from_the_first_node_that_never_ran(
            self, app_client, resume_launches, executor, monkeypatch):
        """多步用例跑到一半被打断（发版、重启）：已落库的步骤都是成功的，摘要里有停机时补算的
        「跑到哪了」，续跑从第一个没跑的节点起"""
        from app import main as app_main
        from app.crud import executions as exec_domain

        with app_client.factory() as db:
            refs = _seed_failed_report(db, statuses=("success",))     # 只有 n1 落了库：n2 还没跑
            record = db.get(models.ExecutionRecord, refs.record_id)
            record.status = "running"
            db.commit()
            assert exec_domain.interrupt_executions(
                db, [record.id], running=exec_domain.STOPPED_WHILE_RUNNING,
                queued=exec_domain.STOPPED_IN_QUEUE, summarize=app_main._progress_of) == 1

        response = app_client.client.post(RESUME.format(refs.record_id))

        assert response.status_code == 200, response.text
        spec = _only_launch(resume_launches)
        assert spec.resume["start_node"] == "n2"
        _run_thread(spec)
        assert executor[0]["resume"] == {"start_index": 1, "has_replay": False}   # n2 还没跑过：没有可重放的

    def test_a_resumed_record_from_before_the_run_id_gets_its_own(self, app_client, resume_launches, monkeypatch):
        """续跑一条运行标识出现之前的方案成员记录：它是新的一次尝试，带一个新的运行标识——
        此后终止它，不会连带同方案正在跑的另一次运行"""
        with app_client.factory() as db:
            refs = _seed_failed_report(db)                          # n1 成功、n2 失败：可以续跑
            db.get(models.ExecutionRecord, refs.record_id).plan_id = 900
            others = [models.ExecutionRecord(case_id=refs.case_id, env_id=refs.env_id, status="running",
                                             plan_id=900, plan_run_id="b" * 32, started_at=datetime.now(), summary={})
                      for _ in range(2)]
            db.add_all(others)
            db.commit()
            other_ids = [row.id for row in others]

        assert app_client.client.post(RESUME.format(refs.record_id)).status_code == 200

        with app_client.factory() as db:
            run_id = db.get(models.ExecutionRecord, refs.record_id).plan_run_id
            assert run_id and run_id != "b" * 32
        # 续跑的记录排在队列里，还没有线程会动它：直接终止
        monkeypatch.setattr(executions_router, "release_queued", lambda ids: None)
        monkeypatch.setattr(executions_router, "cancel_executions", lambda reasons: [])
        assert app_client.client.post(f"{LIST}/{refs.record_id}/terminate").status_code == 200
        with app_client.factory() as db:
            assert db.get(models.ExecutionRecord, refs.record_id).status == "terminated"
            assert [db.get(models.ExecutionRecord, i).status for i in other_ids] == ["running", "running"]   # 另一次运行不受影响

    def test_a_full_queue_is_a_429_and_leaves_the_report_as_it_was(self, app_client, resume_launches, monkeypatch):
        """执行队列放不下：回 429，记录还是原来的样子（没被改成排队中），什么都没提交"""
        supervisor = launch.get_supervisor()
        monkeypatch.setattr(supervisor, "_max_workers", 0)
        monkeypatch.setattr(supervisor, "_max_queue", 0)
        with app_client.factory() as db:
            refs = _seed_failed_report(db)

        response = app_client.client.post(RESUME.format(refs.record_id))

        assert response.status_code == 429 and response.json()["code"] == "queue_full"
        assert resume_launches == []
        assert _op_logs(app_client, "execute", "case") == []
        with app_client.factory() as db:
            assert db.get(models.ExecutionRecord, refs.record_id).status == "failed"

    def test_when_the_queue_is_taken_between_check_and_submit_the_report_is_put_back(
            self, app_client, monkeypatch):
        """「检查放得下」与「提交」之间队列刚好被占满：回 429，记录恢复成续跑之前的样子——
        状态和原因都还在，可以再点一次。这条记录带着历史，不能当成新建的记录标成失败
        （此前自己起线程，起不来时记录永远停在「执行中」）"""
        from app.runtime.supervisor import QueueFull

        def full(specs, concurrency=4):
            raise QueueFull("执行队列已满（等待中 200 条，上限 200 条）")

        monkeypatch.setattr(replay_service, "submit_batch_execution", full)
        with app_client.factory() as db:
            refs = _seed_failed_report(db)
            record = db.get(models.ExecutionRecord, refs.record_id)
            record.status = "interrupted"
            record.summary = {"error": "服务停止时执行未结束，被中断", "leftover": ["n2"],
                             "total": 2, "passed": 1, "failed": 1}
            db.commit()
            before = (record.started_at, record.ended_at)

        response = app_client.client.post(RESUME.format(refs.record_id))

        assert response.status_code == 429 and response.json()["code"] == "queue_full"
        with app_client.factory() as db:
            record = db.get(models.ExecutionRecord, refs.record_id)
            assert (record.status, record.summary["error"]) == ("interrupted", "服务停止时执行未结束，被中断")   # 原因没被覆盖
            assert record.summary["leftover"] == ["n2"]
            assert (record.started_at, record.ended_at) == before

    def test_a_queued_resume_counts_as_a_run_right_away(self, app_client, resume_launches):
        """续跑一条 7 小时前的报告、队列又忙：记录排在队列里期间也算在跑——耗时起点刷新到现在，
        保存拦截和定时防叠加才看得到它（两者都只认 6 小时内开始的记录）。此前沿用旧报告的起点，
        排队期间这个用例可以保存、定时也能再起一轮"""
        from app.crud import executions as exec_domain

        with app_client.factory() as db:
            refs = _seed_failed_report(db)
            db.get(models.ExecutionRecord, refs.record_id).started_at = datetime.now() - timedelta(hours=7)
            db.commit()

        assert app_client.client.post(RESUME.format(refs.record_id)).status_code == 200

        with app_client.factory() as db:
            record = db.get(models.ExecutionRecord, refs.record_id)
            assert record.status == "queued" and record.ended_at is None
            assert datetime.now() - record.started_at < timedelta(minutes=1)
            assert exec_domain.running_execution_of(db, refs.case_id) is not None     # 保存拦截看得到它

    def test_a_second_resume_of_the_same_report_never_runs_it_twice(self, app_client, resume_launches, monkeypatch):
        """两个标签页同时点续跑：一个改到了状态，另一个改 0 行、回 409，不再提交——
        此前置状态不带条件，两个线程会各自把这条记录跑一遍。先后点的也一样：第一次之后记录
        已是排队中，第二次过不了前置校验"""
        from sqlalchemy.orm import sessionmaker

        with app_client.factory() as db:
            refs = _seed_failed_report(db)

        assert app_client.client.post(RESUME.format(refs.record_id)).status_code == 200
        again = app_client.client.post(RESUME.format(refs.record_id))
        assert again.status_code == 400 and "仅失败或已中断" in again.json()["detail"]
        assert len(resume_launches) == 1

        # 真正的并发：两个请求都读到了「失败」，另一个标签页抢先一步写成了排队中
        with app_client.factory() as db:
            db.get(models.ExecutionRecord, refs.record_id).status = "failed"
            db.commit()
        real = replay_service.claim_for_resume

        def other_tab_wins_first(db, record_id):
            with sessionmaker(bind=app_client.engine)() as other:
                other.execute(models.ExecutionRecord.__table__.update()
                              .where(models.ExecutionRecord.id == record_id).values(status="queued"))
                other.commit()
            return real(db, record_id)

        monkeypatch.setattr(replay_service, "claim_for_resume", other_tab_wins_first)
        second = app_client.client.post(RESUME.format(refs.record_id))

        assert second.status_code == 409 and "已经在续跑" in second.json()["detail"]
        assert len(resume_launches) == 1                      # 仍然只提交过一次

    @pytest.mark.parametrize("column", ["extracted_vars", "request_body"])
    def test_a_report_whose_earlier_step_was_cut_when_stored_cannot_be_resumed(
            self, app_client, resume_launches, column):
        """续跑靠前面成功步骤的提取值和入参当上下文。哪一步的内容过大、报告里只存了前半截，
        后面引用它的节点就会取不到值：入口直接说清，不让它跑到一半才失败，也不动这条报告"""
        with app_client.factory() as db:
            refs = _seed_failed_report(db)
            first = db.query(models.StepRecord).filter_by(execution_id=refs.record_id, node_id="n1").one()
            setattr(first, column, {"order_id": "x" * 10, "__truncated__": {"original_bytes": 999999}})
            db.commit()

        response = app_client.client.post(RESUME.format(refs.record_id))

        assert response.status_code == 400
        assert response.json() == {"detail": "步骤「n1」的请求或提取结果过大，报告里没有完整保存，"
                                             "续跑时后面的节点引用不到它的值；请重新执行整条用例"}
        assert resume_launches == []
        with app_client.factory() as db:
            assert db.get(models.ExecutionRecord, refs.record_id).status == "failed"     # 没被占位

    def test_a_failed_step_whose_own_response_was_cut_does_not_block_the_resume(self, app_client, resume_launches):
        """失败步骤自己的响应过大被截，不影响续跑：起点会真实重发，用不着那份半截响应"""
        with app_client.factory() as db:
            refs = _seed_failed_report(db)
            failed = db.query(models.StepRecord).filter_by(execution_id=refs.record_id, node_id="n2").one()
            failed.response_status, failed.response_body = 200, {
                "code": 200, "data": {"id": 7}, "__truncated__": {"original_bytes": 999999}}
            db.commit()

        response = app_client.client.post(RESUME.format(refs.record_id))

        assert response.status_code == 200, response.text
        assert _only_launch(resume_launches).resume["start_node"] == "n2"

    @pytest.mark.parametrize("gone, reason", [("case", "用例不存在"), ("env", "环境不存在")])
    def test_a_case_or_environment_deleted_meanwhile_fails_the_record(
            self, app_client, resume_launches, monkeypatch, gone, reason):
        """点续跑之后、真正开跑之前，用例或环境被删了：记录当场标成失败——
        此前线程直接返回，记录永远停在「排队中 / 执行中」"""
        from app import crud

        with app_client.factory() as db:
            refs = _seed_failed_report(db)
            db.get(models.ExecutionRecord, refs.record_id).summary = {"leftover": ["n2"], "total": 2}
            db.commit()
        assert app_client.client.post(RESUME.format(refs.record_id)).status_code == 200
        spec = _only_launch(resume_launches)
        monkeypatch.setattr(crud, "get_testcase" if gone == "case" else "get_environment",
                            lambda db, _id: None)
        # 开跑前读配置快照：用例 / 环境没了就读不出来
        monkeypatch.setattr(runner, "load_execution_snapshot", lambda *args, **kwargs: None)

        _run_thread(spec)

        with app_client.factory() as db:
            record = db.get(models.ExecutionRecord, refs.record_id)
            assert record.status == "failed" and record.summary["error"].startswith(reason)
            # 没跑起来：统计是 0 步通过、1 步失败；原来摘要里的东西（没跑的节点）还在
            assert (record.summary["total"], record.summary["passed"], record.summary["failed"]) == (0, 0, 1)
            assert record.summary["leftover"] == ["n2"]

    def test_the_legacy_mode_starts_right_away(self, app_client, resume_launches, monkeypatch):
        """执行主管关着（退路）：没有队列可排，记录直接是执行中"""
        from dataclasses import replace

        from app.crud import executions as exec_domain

        legacy = replace(exec_domain.settings, execution_supervisor=False)
        monkeypatch.setattr(exec_domain, "settings", legacy)       # 置状态的是 crud（排队中还是执行中）
        monkeypatch.setattr(launch, "settings", legacy)            # 队列放不放得下：退路下不问
        with app_client.factory() as db:
            refs = _seed_failed_report(db)

        response = app_client.client.post(RESUME.format(refs.record_id))

        assert response.status_code == 200 and response.json()["status"] == "running"
        assert _only_launch(resume_launches).resume["start_node"] == "n2"


class TestGetExecution:
    def test_unknown_record_is_404(self, app_client):
        response = app_client.client.get(f"{LIST}/999")

        assert response.status_code == 404
        assert response.json() == {"detail": "执行记录不存在"}

    def test_returns_the_record_with_its_names_and_steps(self, app_client):
        with app_client.factory() as db:
            project, env = _project_with_env(db)
            case = _case(db, env, "提单用例")
            plan = models.ExecutionPlan(project_id=project.id, name="夜间方案")
            db.add(plan)
            db.flush()
            record = models.ExecutionRecord(case_id=case.id, env_id=env.id, status="failed",
                                            created_by=1, plan_id=plan.id)
            db.add(record)
            db.flush()
            _step(db, record, node_id="n1")
            db.commit()
            record_id, project_id, plan_id = record.id, project.id, plan.id

        body = app_client.client.get(f"{LIST}/{record_id}").json()

        assert (body["status"], body["case_name"], body["env_name"], body["plan_name"], body["plan_id"]) == (
            "failed", "提单用例", "test", "夜间方案", plan_id)
        assert (body["project_id"], body["project_name"], body["created_by_name"]) == (project_id, "订单系统", "测试员")
        assert [step["node_id"] for step in body["steps"]] == ["n1"]

    def test_environment_deleted_since_keeps_the_name_snapshot(self, app_client):
        """环境被删后执行记录的环境外键置空，名称靠删除时写进摘要的快照回显"""
        with app_client.factory() as db:
            _project, env = _project_with_env(db)
            case = _case(db, env, "提单用例")
            record = models.ExecutionRecord(case_id=case.id, env_id=env.id, status="success")
            db.add(record)
            db.commit()
            record_id = record.id
            delete_environment(db, env)

        body = app_client.client.get(f"{LIST}/{record_id}").json()

        assert (body["env_id"], body["env_name"]) == (None, "test")


class TestTerminateExecution:
    def test_unknown_record_is_404(self, app_client):
        response = app_client.client.post(TERMINATE.format(999))

        assert response.status_code == 404
        assert response.json() == {"detail": "执行记录不存在"}

    @pytest.mark.parametrize("status", ["success", "failed", "terminated", "interrupted"])
    def test_only_unfinished_records_can_be_terminated(self, app_client, status):
        with app_client.factory() as db:
            _project, env = _project_with_env(db)
            case = _case(db, env, "提单用例")
            record = models.ExecutionRecord(case_id=case.id, env_id=env.id, status=status)
            db.add(record)
            db.commit()
            record_id = record.id

        response = app_client.client.post(TERMINATE.format(record_id))

        assert response.status_code == 400
        assert response.json() == {"detail": "仅排队中或执行中的记录可终止"}
        with app_client.factory() as db:
            assert db.get(models.ExecutionRecord, record_id).status == status

    def test_termination_is_recorded_on_the_record_and_on_its_case(self, app_client):
        with app_client.factory() as db:
            _project, env = _project_with_env(db)
            case = _case(db, env, "提单用例")
            record = models.ExecutionRecord(case_id=case.id, env_id=env.id, status="running",
                                            started_at=datetime(2026, 1, 1, 10))
            db.add(record)
            db.commit()
            record_id, case_id = record.id, case.id

        response = app_client.client.post(TERMINATE.format(record_id))

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "terminated" and body["ended_at"] is not None
        assert body["summary"] == {"error": "用户 tester 手动终止"}
        assert body["case_name"] == "提单用例"
        with app_client.factory() as db:
            stored = db.get(models.ExecutionRecord, record_id)
            assert (stored.status, stored.ended_at is not None) == ("terminated", True)
            # 兜底回写用例的「最近执行」列（活动执行的线程收尾时会再写一次同值）
            stored_case = db.get(models.TestCase, case_id)
            assert (stored_case.last_exec_at, stored_case.last_exec_status) == (datetime(2026, 1, 1, 10), "terminated")

    def test_running_members_of_the_same_plan_are_terminated_with_it(self, app_client):
        with app_client.factory() as db:
            project, env = _project_with_env(db)
            a = _case(db, env, "提单用例")
            b = _case(db, env, "融资用例")
            plan = models.ExecutionPlan(project_id=project.id, name="夜间方案")
            db.add(plan)
            db.flush()
            records = []
            for case, status in ((a, "running"), (b, "running"), (a, "success")):
                record = models.ExecutionRecord(case_id=case.id, env_id=env.id, status=status, plan_id=plan.id,
                                                summary={"passed": 3} if status == "running" else None)
                db.add(record)
                db.flush()
                records.append(record.id)
            db.commit()
            target, sibling, finished = records
            b_id = b.id

        response = app_client.client.post(TERMINATE.format(target))

        assert response.status_code == 200
        # 原有的汇总字段保留（终止本身还会往里写），连带终止的条数追加进去
        summary = response.json()["summary"]
        assert (summary["passed"], summary["cascaded"]) == (3, 1)
        with app_client.factory() as db:
            assert db.get(models.ExecutionRecord, target).status == "terminated"
            cascaded = db.get(models.ExecutionRecord, sibling)
            assert (cascaded.status, cascaded.summary["error"]) == ("terminated", "方案成员执行被手动终止，连带终止")
            assert cascaded.summary["passed"] == 3  # 被连带终止的记录：原有的汇总同样保留
            assert db.get(models.ExecutionRecord, finished).status == "success"  # 已结束的成员不动
            assert db.get(models.TestCase, b_id).last_exec_status == "terminated"

    def test_records_of_other_plans_or_without_a_plan_are_left_alone(self, app_client):
        with app_client.factory() as db:
            _project, env = _project_with_env(db)
            case = _case(db, env, "提单用例")
            plans = [models.ExecutionPlan(project_id=_project.id, name=f"方案{i}") for i in (1, 2)]
            db.add_all(plans)
            db.flush()
            records = []
            for plan_id in (plans[0].id, None, plans[1].id):
                record = models.ExecutionRecord(case_id=case.id, env_id=env.id, status="running", plan_id=plan_id)
                db.add(record)
                db.flush()
                records.append(record.id)
            db.commit()

        response = app_client.client.post(TERMINATE.format(records[0]))

        assert response.status_code == 200
        assert "cascaded" not in response.json()["summary"]
        with app_client.factory() as db:
            assert [db.get(models.ExecutionRecord, rid).status for rid in records[1:]] == ["running", "running"]


def test_every_endpoint_requires_login(app_client):
    app_client.app.dependency_overrides.pop(app_client.get_current_user)
    client = app_client.client

    assert client.get(LIST).status_code == 401
    assert client.get(f"{LIST}/stats").status_code == 401
    assert client.delete(f"{LIST}/cleanup").status_code == 401
    assert client.get(f"{LIST}/1").status_code == 401
    assert client.post(EXECUTE.format(1), json={"case_id": 1}).status_code == 401
    assert client.post(BATCH, json={"case_ids": [1]}).status_code == 401
    assert client.post(REPLAY.format(1), json={}).status_code == 401
    assert client.post(RESUME.format(1)).status_code == 401
    assert client.post(TERMINATE.format(1)).status_code == 401
