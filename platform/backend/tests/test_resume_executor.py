# -*- coding: utf-8 -*-
"""断点续跑：开跑前的准备（runtime/execution.py、crud/executions.py）和引擎照计划跑（engine/dag_executor.py）。

- 引擎：拿到 ResumePlan（从第几个节点起、起点有没有可重放的响应快照）照着跑。
  接缝沿用 test_execute_node.py（出口是内存替身、http 是替身）
- 准备：旧步骤的清理、重放快照的取材，在真 SQLite 上验
"""
from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker

import app.engine.dag_executor as de
from app.crud import executions as exec_domain
from app.engine.dag_executor import DagExecutor, ResumePlan
from app.engine.snapshot import snapshot_of
from app.models import StepRecord
from app.runtime import execution as runner
from tests.test_execute_node import MemorySink, StubHttpClient, _api, _config

DAG = {"nodes": [{"id": "n1"}, {"id": "n2"}, {"id": "n3"}],
       "edges": [{"source": "n1", "target": "n2"}, {"source": "n2", "target": "n3"}]}
EXTRACT_ID = [{"name": "order_id", "source": "response", "json_path": "$.data.id", "sql": "", "field": ""}]


def _env(client):
    env = SimpleNamespace(id=2, timeout=5, node_retry_count=0, node_retry_interval=1)
    env._stub_client = client
    return env


class CountingClient(StubHttpClient):
    """记下发过几次请求（重放的节点不该发）"""

    def __init__(self, response):
        super().__init__(response=response)
        self.posts = []

    def post(self, path, json=None, timeout=None):
        self.posts.append(path)
        return super().post(path, json=json, timeout=timeout)


@pytest.fixture(autouse=True)
def _patch_env(monkeypatch):
    monkeypatch.setattr(de, "login", lambda *a, **kw: None)
    # http 替身挂在 env 上（execute 会用 build 结果覆盖 self.http_client）
    monkeypatch.setattr(de, "build_http_client", lambda env: getattr(env, "_stub_client", None))
    monkeypatch.setattr(de, "build_db_client", lambda env: None)


def _executor(resume=None, context_seed=None, nodes=None, client=None):
    """续跑执行器：n2/n3 有节点配置和接口定义（n1 是跳过的前缀），出口是内存替身"""
    client = client or CountingClient({"code": 200, "data": {"id": 1}})
    sink = MemorySink()
    snapshot = snapshot_of(case=SimpleNamespace(id=1, dag_config=DAG, project_id=None), env=_env(client),
                           apis={10: _api()},
                           nodes=nodes or {"n2": _config(api_id=10), "n3": _config(api_id=10)})
    executor = DagExecutor(snapshot, sink, resume=resume, context_seed=context_seed)
    return executor, sink, client


class TestTheEngineFollowsThePlan:
    def test_skips_the_prefix_and_counts_it_as_passed(self):
        """从 n2 续跑（n1 是拓扑序第 0 个）：n1 不发请求、不落新步骤；前缀计入 passed"""
        executor, sink, client = _executor(ResumePlan(start_index=1))

        outcome = executor.execute(1)

        assert [s.node_id for s in sink.steps] == ["n2", "n3"]
        assert (outcome.status, outcome.summary) == ("success", {"total": 3, "passed": 3, "failed": 0, "leftover": []})
        assert len(client.posts) == 2

    def test_the_context_seed_goes_into_the_pool(self):
        """报告虚拟上下文按节点命名空间还原注入注册表，后续节点 {{节点.变量}} 可引用"""
        executor, _, _ = _executor(ResumePlan(start_index=1), context_seed={"n1": {"seed_var": 42}})

        executor.execute(1)

        assert executor.context.registry.read("n1", "seed_var") == 42

    def test_steps_of_a_resumed_run_are_marked(self):
        """续跑段产出的步骤全部带 resumed=True"""
        executor, sink, _ = _executor(ResumePlan(start_index=1))

        executor.execute(1)

        assert len(sink.steps) == 2 and all(s.resumed for s in sink.steps)

    def test_a_start_node_that_left_the_dag_runs_everything(self):
        """起点节点已不在编排里：按新编排从头跑——仍是续跑，步骤带 resumed 标记"""
        every = {node_id: _config(api_id=10) for node_id in ("n1", "n2", "n3")}
        executor, sink, client = _executor(ResumePlan(start_index=0), nodes=every)

        outcome = executor.execute(1)

        assert [s.node_id for s in sink.steps] == ["n1", "n2", "n3"]
        assert all(s.resumed for s in sink.steps)
        assert (outcome.status, outcome.summary["passed"]) == ("success", 3)

    def test_replays_the_saved_response_instead_of_resending(self):
        """起点节点上次请求已成功（只是提取失败）：用响应快照重跑提取，不重发请求
        （写接口重复建单的风险）"""
        saved = SimpleNamespace(response_body={"code": 200, "data": {"id": 7}}, response_status=200,
                                response_time_ms=50, request_headers={"Auth": "x"}, request_body={"bl_no": "BL1"})
        executor, sink, client = _executor(
            ResumePlan(start_index=1, replay=saved),
            nodes={"n2": _config(api_id=10, post_extract=EXTRACT_ID), "n3": _config(api_id=10)})

        outcome = executor.execute(1)

        first = sink.steps[0]
        assert (first.node_id, first.extracted_vars, first.status, first.response_time_ms) == (
            "n2", {"order_id": 7}, "success", 50)                  # 提取值来自快照（重发的话替身给的是 1）
        assert outcome.status == "success"
        assert executor.context.registry.read("n2", "bl_no") == "BL1"   # 本节点入参按快照回放进命名空间
        assert len(client.posts) == 1                            # 只有 n3 发了请求

    def test_resends_when_there_is_no_saved_response(self):
        """起点节点没有可重放的快照（上次请求层就失败了）：照常重发"""
        executor, sink, client = _executor(
            ResumePlan(start_index=1),
            nodes={"n2": _config(api_id=10, post_extract=EXTRACT_ID), "n3": _config(api_id=10)})

        outcome = executor.execute(1)

        assert outcome.status == "success"
        assert sink.steps[0].extracted_vars == {"order_id": 1}    # 来自这次的响应
        assert len(client.posts) == 2


# ==================== 开跑前的准备（真 SQLite） ====================
@pytest.fixture()
def engine(make_sqlite_engine):
    engine = make_sqlite_engine()
    from app import models
    models.Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture()
def db(engine):
    """两条已结束的执行记录（步骤表的执行 id 是外键）：#1 是被续跑的那条"""
    from app import models
    session = sessionmaker(bind=engine)()
    session.add_all([models.ExecutionRecord(case_id=None, env_id=None, status="failed", started_at=datetime.now(),
                                            ended_at=datetime.now(), summary={}) for _ in (1, 2)])
    session.commit()
    yield session
    session.close()


def _step(db, node_id, status="success", **over):
    now = datetime.now()
    values = dict(execution_id=1, node_id=node_id, status=status, request_headers={}, request_body={},
                  response_body={}, pre_process=[], post_extract=[], extracted_vars={}, started_at=now, ended_at=now)
    values.update(over)
    db.add(StepRecord(**values))
    db.flush()


def _left(db):
    return [(s.node_id, s.status) for s in db.query(StepRecord).order_by(StepRecord.id)]


class TestCleaningUpOldSteps:
    def test_everything_from_the_first_unfinished_step_is_deleted(self, db):
        """首个非成功步骤保留之前的，其后（含上次续跑段残留的僵尸 success）一并删除"""
        _step(db, "n1")
        _step(db, "n2", "failed")
        _step(db, "n3")                       # 僵尸：首次失败之后的 success

        assert exec_domain.prune_steps_from_first_unfinished(db, 1) == 2

        assert _left(db) == [("n1", "success")]

    def test_nothing_to_delete_when_everything_succeeded(self, db):
        _step(db, "n1")
        _step(db, "n2")

        assert exec_domain.prune_steps_from_first_unfinished(db, 1) == 0

        assert _left(db) == [("n1", "success"), ("n2", "success")]

    def test_another_execution_is_not_touched(self, db):
        _step(db, "n1", "failed")
        db.add(StepRecord(execution_id=2, node_id="n1", status="failed", request_headers={}, request_body={},
                          response_body={}, pre_process=[], post_extract=[], extracted_vars={},
                          started_at=datetime.now(), ended_at=datetime.now()))
        db.commit()

        assert exec_domain.prune_steps_from_first_unfinished(db, 1) == 1

        assert [s.execution_id for s in db.query(StepRecord)] == [2]


class TestPickingTheReplaySnapshot:
    def test_the_last_unfinished_step_of_the_node_supplies_it(self, db):
        _step(db, "n2", "failed", response_status=200, response_time_ms=50, response_body={"code": 200, "data": {"id": 7}},
              request_headers={"Auth": "x"}, request_body={"bl_no": "BL1"})
        _step(db, "n2", "failed", response_status=200, response_time_ms=60, response_body={"code": 200, "data": {"id": 8}},
              request_headers={}, request_body={"bl_no": "BL2"})

        replay = exec_domain.replay_snapshot_for(db, 1, "n2")

        assert (replay.response_body, replay.response_time_ms, replay.request_body) == (
            {"code": 200, "data": {"id": 8}}, 60, {"bl_no": "BL2"})

    @pytest.mark.parametrize("over", [
        dict(response_status=500, response_body={"code": 500}),               # HTTP 错误
        dict(response_status=0, response_body={"error": "请求超时"}),          # 请求异常
        dict(response_status=200, response_body={"error": "HTTP 500"}),       # 请求层失败：响应体固定带 error 键
    ])
    def test_no_snapshot_when_the_request_itself_failed(self, db, over):
        """上次请求层就失败：没有可重放的，必须真实重发"""
        _step(db, "n2", "failed", **over)

        assert exec_domain.replay_snapshot_for(db, 1, "n2") is None

    def test_a_stored_text_body_is_parsed(self, db):
        _step(db, "n2", "failed", response_status=200, response_body='{"code": 200, "data": {"id": 7}}')

        replay = exec_domain.replay_snapshot_for(db, 1, "n2")

        assert replay.response_body == {"code": 200, "data": {"id": 7}}

    def test_no_step_for_the_node_means_no_snapshot(self, db):
        assert exec_domain.replay_snapshot_for(db, 1, "n2") is None


class TestThePlanIsMadeBeforeTheRun:
    def test_points_at_the_start_node_and_clears_what_comes_after_it(self, db):
        _step(db, "n1")
        _step(db, "n2", "failed", response_status=200, response_body={"code": 200, "data": {"id": 7}})

        plan = runner._prepare_resume(db, 1, "n2", DAG)

        assert plan.start_index == 1                           # 拓扑序 n1、n2、n3 的第 1 个
        assert plan.replay.response_body == {"code": 200, "data": {"id": 7}}
        assert _left(db) == [("n1", "success")]                # 旧失败记录已清掉

    def test_a_fresh_execution_has_no_plan(self, db):
        assert runner._prepare_resume(db, 1, None, DAG) is None

    def test_a_start_node_that_left_the_dag_means_a_full_run_and_nothing_is_cleared(self, db):
        """入口会拦下结构变了的报告，这里是兜底：起点不在编排里就从头跑，旧步骤不动"""
        _step(db, "n2", "failed")

        plan = runner._prepare_resume(db, 1, "n9", DAG)

        assert plan == ResumePlan(start_index=0, replay=None)
        assert _left(db) == [("n2", "failed")]
