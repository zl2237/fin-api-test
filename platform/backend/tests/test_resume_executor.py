# -*- coding: utf-8 -*-
"""断点续跑执行器测试：start_node 跳过前缀 / context_seed 注入 / 旧记录清理 / resumed 标记。

接缝沿用 test_execute_node.py（sink=MemorySink + http 替身）。节点配置与接口定义放进
执行快照；db 用 RoutingFakeDb（execute 里剩下的查询：旧步骤、终止标记、收尾的条件更新）。
"""
from types import SimpleNamespace

import pytest

import app.engine.dag_executor as de
from app.engine.dag_executor import DagExecutor
from app.engine.orchestration import compute_structure_fingerprint
from app.engine.snapshot import snapshot_of
from app.models import ExecutionRecord, StepRecord
from tests.test_execute_node import MemorySink, StubHttpClient, _api, _config

import app.models as models


class RoutingFakeDb:
    """Session 替身：只管旧步骤这一种查询。

    - StepRecord：first 给首条非成功步骤（_pick_resume_replay 只看这一条）；
      all 一次性返回全部（_prune_stale_steps）
    - 其他（终止标记、收尾的条件更新）：scalar None、update 返回 1
    """

    def __init__(self, steps=None):
        self._steps = list(steps or [])
        self.deleted: list = []
        self.commits = 0

    def query(self, model, *a, **kw):
        db = self
        cls = getattr(model, "class_", None) or model

        class _Q:
            def filter(self, *a, **kw):
                return self

            def order_by(self, *a, **kw):
                return self

            def first(self):
                if cls is models.StepRecord:
                    return next((s for s in db._steps if s.status != "success"), None)
                return None

            def all(self):
                if cls is models.StepRecord:
                    steps, db._steps = db._steps, []
                    return steps
                return []

            def scalar(self):
                return None

            def update(self, *_a, **_kw):
                return 1            # 收尾的条件更新：这条记录仍未结束，写进去了

        return _Q()

    def add(self, obj):
        pass

    def delete(self, obj):
        self.deleted.append(obj)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass                    # 收尾先丢开内存里的改动、再按条件重写；替身不做过期，对象上还是新值

    def refresh(self, obj):
        pass

    def merge(self, obj):
        return obj

    def __contains__(self, obj):
        return False


DAG = {"nodes": [{"id": "n1"}, {"id": "n2"}, {"id": "n3"}],
       "edges": [{"source": "n1", "target": "n2"}, {"source": "n2", "target": "n3"}]}


def _env():
    return SimpleNamespace(id=2, timeout=5, node_retry_count=0, node_retry_interval=1)


def _case():
    return SimpleNamespace(id=1, dag_config=DAG, project_id=None)


@pytest.fixture(autouse=True)
def _patch_env(monkeypatch):
    monkeypatch.setattr(de, "login", lambda *a, **kw: None)
    # http 替身挂在 env 上（execute 会用 build 结果覆盖 self.http_client）
    monkeypatch.setattr(de, "build_http_client", lambda env: getattr(env, "_stub_client", None))
    monkeypatch.setattr(de, "build_db_client", lambda env: None)
    monkeypatch.setattr(de, "send_notify", lambda *a, **kw: None)


def _resume_executor(start_node, context_seed=None, steps=None):
    """构造续跑执行器：n2/n3 可执行（快照里有它们的节点配置和接口定义），n1 是跳过的前缀"""
    db = RoutingFakeDb(steps=steps or [])
    record = ExecutionRecord(case_id=1, env_id=2, status="failed")
    sink = MemorySink()
    env = _env()
    env._stub_client = StubHttpClient(response={"code": 200, "data": {"id": 1}})
    snapshot = snapshot_of(case=_case(), env=env, apis={10: _api()},
                           nodes={"n2": _config(api_id=10), "n3": _config(api_id=10)})
    ex = DagExecutor(snapshot, db, execution_record=record, sink=sink,
                     start_node=start_node, context_seed=context_seed,
                     suppress_notify=True)
    return ex, record, sink, db


class TestResumeExecutor:
    def test_resume_skips_prefix_and_finishes_success(self):
        """从 n2 续跑：n1 不发请求；前缀计入 passed；跑完 status=success"""
        ex, record, sink, db = _resume_executor("n2")

        record = ex.execute()

        # 续跑段只产出 n2/n3 两步（n1 前缀跳过，不落新步骤）
        assert [s.node_id for s in sink.steps] == ["n2", "n3"]
        assert record.status == "success"
        assert record.summary["total"] == 3
        assert record.summary["passed"] == 3
        assert record.summary["failed"] == 0

    def test_context_seed_injected_into_pool(self):
        """报告虚拟上下文按节点命名空间还原注入注册表，后续节点 {{节点.变量}} 可引用"""
        ex, record, sink, db = _resume_executor(
            "n2", context_seed={"n1": {"seed_var": 42}})

        ex.execute()

        assert ex.context.registry.read("n1", "seed_var") == 42

    def test_resumed_steps_marked(self):
        """续跑段产出的步骤全部带 resumed=True"""
        ex, record, sink, db = _resume_executor("n2")

        ex.execute()

        assert len(sink.steps) == 2
        assert all(s.resumed for s in sink.steps)

    def test_stale_failed_steps_pruned(self):
        """续跑前清理旧失败记录：首个非成功前缀保留，其后（含僵尸）删除"""
        stale_ok = StepRecord(execution_id=1, node_id="n1", status="success")
        stale_fail = StepRecord(execution_id=1, node_id="n2", status="failed")
        ex, record, sink, db = _resume_executor("n2", steps=[stale_ok, stale_fail])

        ex.execute()

        assert db.deleted == [stale_fail]

    def test_stale_success_zombies_after_failure_pruned(self):
        """exec 1571 回归：首个非成功之后的僵尸 success（上次续跑段残留）一并
        删除——只删非成功会让它们躲过清理，与新重跑步骤并存致报告重复"""
        ok = StepRecord(execution_id=1, node_id="n1", status="success")
        fail = StepRecord(execution_id=1, node_id="n2", status="failed")
        zombie1 = StepRecord(execution_id=1, node_id="n3", status="success")
        zombie2 = StepRecord(execution_id=1, node_id="n4", status="success")
        ex, record, sink, db = _resume_executor("n2", steps=[ok, fail, zombie1, zombie2])

        ex.execute()

        assert db.deleted == [fail, zombie1, zombie2]

    def test_fingerprint_written_on_execute(self):
        """执行时写入结构指纹：输入是快照里的节点绑定，和续跑前按当前配置重算的同口径"""
        ex, record, sink, db = _resume_executor("n2")

        ex.execute()

        assert record.orchestration_fingerprint == compute_structure_fingerprint(
            DAG, [("n2", 10), ("n3", 10)])

    def test_normal_execute_not_resumed(self):
        """普通执行（无 start_node）：步骤 resumed=False，行为不变"""
        db = RoutingFakeDb()
        record = ExecutionRecord(case_id=1, env_id=2, status="running")
        sink = MemorySink()
        single = {"nodes": [{"id": "n1"}], "edges": []}
        env = _env()
        env._stub_client = StubHttpClient(response={"code": 200})
        snapshot = snapshot_of(case=SimpleNamespace(id=1, dag_config=single, project_id=None), env=env,
                               nodes={"n1": _config(api_id=10)}, apis={10: _api()})
        ex = DagExecutor(snapshot, db, execution_record=record, sink=sink)

        ex.execute()

        assert record.status == "success"
        assert all(not s.resumed for s in sink.steps)

    def _replay_executor(self, stale_step):
        """续跑提取重放场景：n2 当前配置含响应体提取规则"""
        extract_rule = [{"name": "order_id", "source": "response",
                         "json_path": "$.data.id", "sql": "", "field": ""}]
        record = ExecutionRecord(case_id=1, env_id=2, status="failed")
        sink = MemorySink()
        env = _env()
        env._stub_client = StubHttpClient(response={"code": 200, "data": {"id": 1}})
        snapshot = snapshot_of(case=_case(), env=env, apis={10: _api()},
                               nodes={"n2": _config(api_id=10, post_extract=extract_rule),
                                      "n3": _config(api_id=10)})
        ex = DagExecutor(snapshot, RoutingFakeDb(steps=[stale_step]), execution_record=record, sink=sink,
                         start_node="n2", suppress_notify=True)
        return ex, record, sink, env

    def test_resume_replays_extract_without_resend_when_response_ok(self):
        """起点节点上次请求已成功（提取失败）：续跑用响应快照重跑提取，
        不重发请求（写接口重复建单风险），按当前配置提取成功则节点转 success"""
        stale = StepRecord(execution_id=1, node_id="n2", status="failed",
                           response_status=200, response_time_ms=50,
                           response_body={"code": 200, "data": {"id": 7}},
                           request_headers={"Auth": "x"}, request_body={"bl_no": "BL1"})
        ex, record, sink, env = self._replay_executor(stale)

        ex.execute()

        # 起点节点未重发请求：提取值来自快照响应（id=7；若重发则 stub 响应为 id=1）
        assert record.status == "success"
        first = sink.steps[0]
        assert first.node_id == "n2"
        assert first.extracted_vars == {"order_id": 7}
        assert first.status == "success"
        # 本节点入参按快照回放进命名空间，下游/提取 {{n2.bl_no}} 可引用
        assert ex.context.registry.read("n2", "bl_no") == "BL1"

    def test_resume_resends_when_previous_request_failed(self):
        """起点节点上次请求层失败（响应体 {"error": ...}）：续跑正常重发请求"""
        stale = StepRecord(execution_id=1, node_id="n2", status="failed",
                           response_status=0, response_time_ms=0,
                           response_body={"error": "请求组装/前置处理失败: 引用取值失败"},
                           request_headers={}, request_body={})
        ex, record, sink, env = self._replay_executor(stale)

        ex.execute()

        # 重发了请求（stub 收到调用），且当前配置对真实响应提取成功
        assert env._stub_client.last_json_body is not None
        assert record.status == "success"
        assert sink.steps[0].extracted_vars == {"order_id": 1}
