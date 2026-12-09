"""DagExecutor 执行主链路测试（通过事件接缝）。

接缝：DagExecutor(sink=...) + _execute_node —— 执行产出 StepResult 事件写入 sink，
不接触真实 DB/HTTP。断言只看事件内容与上下文状态，不看落库副作用。

fake db 沿用项目现有测试风格（见 test_file_update.py）。
"""
from types import SimpleNamespace
from typing import Any

from app.engine.dag_executor import DagExecutor
from app.engine.events import StepResult


class FakeDb:
    """最小 Session 替身：支持 query().filter().first() / .scalar() 链式调用（scalar 恒 None）"""

    def __init__(self, first_results: list[Any] | None = None):
        # first_results 按查询顺序依次弹出；空则返回 None
        self._firsts = list(first_results or [])
        self.added: list[Any] = []
        self.commits = 0

    def query(self, *_a, **_kw):
        db = self

        class _Q:
            def filter(self, *a, **kw):
                return self

            def first(self):
                return db._firsts.pop(0) if db._firsts else None

            def scalar(self):
                return None

            def update(self, *_a, **_kw):
                return 1            # 收尾的条件更新：这条记录仍未结束，写进去了

        return _Q()

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass                    # 收尾先丢开内存里的改动、再按条件重写；替身不做过期，对象上还是新值

    def refresh(self, _obj):
        pass


class MemorySink:
    """内存 sink：收集事件，供断言"""

    def __init__(self):
        self.steps: list[StepResult] = []

    def record_step(self, result: StepResult) -> None:
        self.steps.append(result)


def _executor(db, env=None, sink=None) -> DagExecutor:
    """构造不触发网络/DB 的 DagExecutor"""
    env = env or SimpleNamespace(variables={}, timeout=5)
    case = SimpleNamespace(id=1, dag_config={"nodes": [], "edges": []})
    return DagExecutor(db, case, env, sink=sink)


class StubHttpClient:
    """不发网络的 http client 替身：post 返回固定响应，记录收到的 body"""

    def __init__(self, response=None):
        self.headers: dict[str, str] = {}
        self.session = None  # execute() 收尾会访问 .session（关闭连接池），替身置空
        self.response = response if response is not None else {"code": 200, "msg": "ok"}
        self.last_json_body = None
        self.last_path = None

    def post(self, path, json=None, timeout=None):
        self.last_path = path
        self.last_json_body = json
        return self.response

    def get(self, path, params=None, timeout=None):
        self.last_path = path
        self.last_json_body = params
        return self.response


def _api(**over):
    base = dict(id=10, name="下单", path="/order/create", method="POST",
                request_template={}, api_fields=None, fields=[])
    base.update(over)
    return SimpleNamespace(**base)


def _config(**over):
    base = dict(api_id=10, post_extract=None, assertions=None, wait_after_ms=0)
    base.update(over)
    return SimpleNamespace(**base)


class TestExecuteNodeSuccess:
    def test_success_emits_success_event_with_request_response(self):
        """绑定接口 + 请求成功 + 无断言 → success 事件，请求/响应原样入事件"""
        config = _config(api_id=10)
        api = _api()
        db = FakeDb(first_results=[config, api])  # 两次查询：CaseNodeConfig → ApiDefinition
        sink = MemorySink()
        ex = _executor(db, sink=sink)
        ex.http_client = StubHttpClient(response={"code": 200, "data": {"id": 1}})

        passed, wait_ms = ex._execute_node(100, "n1", {"id": "n1"})

        assert passed is True
        assert wait_ms == 0
        ev = sink.steps[0]
        assert ev.status == "success"
        assert ev.api_name == "下单"
        assert ev.api_path == "/order/create"
        assert ev.response_status == 200
        assert ev.response_body == {"code": 200, "data": {"id": 1}}
        assert ev.request_body is not None


class TestExecuteNodeAssertionFail:
    def test_failed_assertion_emits_failed_event_with_assertion_results(self):
        """断言不通过 → 事件 status=failed，assertions 列表携带每条断言的 pass/actual/expected"""
        config = _config(api_id=10, assertions=[
            {"type": "json_path_equals", "path": "$.code", "expected": 500},
        ])
        api = _api()
        db = FakeDb(first_results=[config, api])
        sink = MemorySink()
        ex = _executor(db, sink=sink)
        ex.http_client = StubHttpClient(response={"code": 200, "data": {"id": 1}})

        passed, _ = ex._execute_node(100, "n1", {"id": "n1"})

        assert passed is False
        ev = sink.steps[0]
        assert ev.status == "failed"
        assert len(ev.assertions) == 1
        ar = ev.assertions[0]
        assert ar.type == "json_path_equals"
        assert ar.passed is False
        assert ar.actual == 200
        assert ar.expected == 500


class TestExecuteNodePostExtract:
    def test_post_extract_updates_context(self):
        """post_extract 从响应提取变量 → 写入执行上下文，后续节点可用"""
        config = _config(api_id=10, post_extract=[
            {"name": "order_id", "json_path": "$.data.id"},
        ])
        api = _api()
        db = FakeDb(first_results=[config, api])
        sink = MemorySink()
        ex = _executor(db, sink=sink)
        ex.http_client = StubHttpClient(response={"code": 200, "data": {"id": 42}})

        passed, _ = ex._execute_node(100, "n1", {"id": "n1"})

        assert passed is True
        # 变量已写入本节点命名空间（后续节点经 {node_id, var_path} 结构化引用可取）
        assert ex.context.registry.read("n1", "order_id") == 42


class TestExecuteNodeUnboundApi:
    def test_unbound_node_emits_failed_step_event(self):
        """节点未绑定接口 → 产出 status=failed 的 StepResult，error 信息入 response_body"""
        db = FakeDb(first_results=[None])  # CaseNodeConfig 查询 → None
        sink = MemorySink()
        ex = _executor(db, sink=sink)

        passed, wait_ms = ex._execute_node(100, "n1", {"id": "n1"})

        assert passed is False
        assert wait_ms == 0
        assert len(sink.steps) == 1
        ev = sink.steps[0]
        assert ev.status == "failed"
        assert ev.node_id == "n1"
        assert ev.response_status == 0
        assert "未绑定接口" in str(ev.response_body)
        assert ev.assertions == []


class TestEngineLayering:
    def test_engine_does_not_import_routers(self):
        """分层约束：engine 不得依赖 routers 层（持久化接缝的一部分）"""
        import inspect

        import app.engine.dag_executor as de

        src = inspect.getsource(de)
        assert "from ..routers" not in src, "engine 反向依赖 routers，应改走 services 层"


class TestContractGapsCollection:
    """契约出入检测（2026-10-10 定案 Q3）：只收集标注，不阻断不改变取值"""

    def test_gaps_collected_and_not_blocking(self):
        """参数有 extra（契约外）且字段 missing → 收集进 _contract_gaps，节点照常成功"""
        config = _config(api_id=10)
        api = _api(fields=[SimpleNamespace(key="bl_no", field_type="string",
                                           default_value=None)])
        db = FakeDb(first_results=[config, api])
        sink = MemorySink()
        ex = _executor(db, sink=sink)
        ex.http_client = StubHttpClient(response={"code": 200, "data": {"id": 1}})
        ex.context.dataset_vars = {"nodes": {"n1": {"params": {
            "body": {"ghost": {"source": "constant", "value": "x"}}}}}}

        passed, _ = ex._execute_node(100, "n1", {"id": "n1"})

        assert passed is True  # 不阻断
        assert sink.steps[0].status == "success"
        assert ex._contract_gaps == {"n1": {
            "missing": ["bl_no"],
            "extra": [{"path": "ghost", "source": "constant", "dynamic": False}],
        }}

    def test_consistent_node_no_gaps(self):
        config = _config(api_id=10)
        api = _api(fields=[SimpleNamespace(key="bl_no", field_type="string",
                                           default_value=None)])
        db = FakeDb(first_results=[config, api])
        sink = MemorySink()
        ex = _executor(db, sink=sink)
        ex.http_client = StubHttpClient(response={"code": 200})
        ex.context.dataset_vars = {"nodes": {"n1": {"params": {
            "body": {"bl_no": {"source": "constant", "value": "B1"}}}}}}

        ex._execute_node(100, "n1", {"id": "n1"})

        assert ex._contract_gaps == {}


class TestExecuteStartedAt:
    """execute() 的 started_at 口径：真正开始执行的时刻，而非 record 创建（批量提交）时刻"""

    def test_precreated_record_started_at_refreshed_on_execute(self, monkeypatch):
        """批量预创建 record 排队 1 小时后才执行：耗时不应包含排队等待

        场景：批量执行（尤其串行 concurrency=1）时 record 在提交瞬间统一创建，
        started_at 落为提交时刻；若执行时不刷新，报告耗时 = 排队 + 真实执行。
        """
        from datetime import datetime, timedelta

        import app.engine.dag_executor as de
        from app.models import ExecutionRecord

        monkeypatch.setattr(de, "login", lambda *a, **kw: None)
        monkeypatch.setattr(de, "build_http_client", lambda env: None)
        monkeypatch.setattr(de, "build_db_client", lambda env: None)
        monkeypatch.setattr(de, "send_notify", lambda *a, **kw: None)

        class MergeableDb(FakeDb):
            """支持预创建 record 的 merge/contains 的 FakeDb 变体"""

            def merge(self, obj):
                return obj

            def __contains__(self, obj):
                return False

        submitted_at = datetime.now() - timedelta(hours=1)  # 模拟提交后排队 1 小时
        record = ExecutionRecord(case_id=1, env_id=2, status="running")
        record.started_at = submitted_at

        db = MergeableDb()
        env = SimpleNamespace(variables={}, timeout=5)
        case = SimpleNamespace(id=1, project_id=None, dag_config={"nodes": [], "edges": []})
        de.DagExecutor(db, case, env, execution_record=record).execute()

        # started_at 已刷新为执行时刻（距提交时刻远小于 1 小时）
        assert record.started_at > submitted_at + timedelta(minutes=59)
        # 结束不早于开始
        assert record.ended_at >= record.started_at
        # 空 DAG：全部通过
        assert record.status == "success"

    def test_selfcreated_record_started_at_set(self, monkeypatch):
        """无预创建 record（自建分支）：started_at 同样在执行时写入"""
        import app.engine.dag_executor as de

        monkeypatch.setattr(de, "login", lambda *a, **kw: None)
        monkeypatch.setattr(de, "build_http_client", lambda env: None)
        monkeypatch.setattr(de, "build_db_client", lambda env: None)
        monkeypatch.setattr(de, "send_notify", lambda *a, **kw: None)

        db = FakeDb()
        env = SimpleNamespace(id=2, variables={}, timeout=5)
        case = SimpleNamespace(id=1, project_id=None, dag_config={"nodes": [], "edges": []})
        record = de.DagExecutor(db, case, env).execute()

        assert record.started_at is not None
        assert record.ended_at >= record.started_at


class TestLoginFailureSurfaced:
    """登录取不到 token 时执行必须当场失败并说明原因（不打桩 login，走真实登录编排）。

    2026-12-04 线上案例：平台自测项目的环境 token_jsonpath 与登录响应结构不匹配，引擎
    静默放行，占位鉴权头被发给被测系统，报告里只剩目标系统的 401，看不出是登录配置的问题。
    """

    def _run(self, monkeypatch, token_jsonpath):
        import app.engine.dag_executor as de
        from app.models import ExecutionRecord
        from app.services.token_cache import EnvTokenCache

        class MergeableDb(FakeDb):
            def merge(self, obj):
                return obj

            def __contains__(self, obj):
                return False

        class LoginClient:
            """HttpClient 替身：登录接口返回顶层 {token, user}（平台自身 /api/auth/login 的形状）"""
            session = None

            def __init__(self):
                self.headers = {"Content-Type": "application/json"}
                self.post_calls = []

            def set_header(self, name, value):
                self.headers[name] = value

            def set_auth_expire_codes(self, codes):
                pass

            def post(self, path, json=None):
                self.post_calls.append(path)
                return {"token": "T", "user": {"id": 1}}

            def set_token_refresh_callback(self, cb):
                pass

        EnvTokenCache._tokens.clear()
        client = LoginClient()
        monkeypatch.setattr(de, "build_http_client", lambda env: client)
        monkeypatch.setattr(de, "build_db_client", lambda env: None)
        monkeypatch.setattr(de, "send_notify", lambda *a, **kw: None)
        record = ExecutionRecord(case_id=1, env_id=28, status="running")
        env = SimpleNamespace(id=28, variables={}, timeout=5, login_config={
            "login_path": "/api/auth/login", "login_body": {"username": "u", "password": "p"},
            "token_jsonpath": token_jsonpath, "auth_header_value_template": "Bearer ${token}"})
        case = SimpleNamespace(id=1, project_id=None, dag_config={"nodes": [], "edges": []})
        try:
            de.DagExecutor(MergeableDb(), case, env, execution_record=record).execute()
        finally:
            EnvTokenCache._tokens.clear()
        return record, client

    def test_token_not_extracted_fails_execution_with_reason(self, monkeypatch):
        record, client = self._run(monkeypatch, "$.data.token")
        assert record.status == "failed"
        err = record.summary["error"]
        assert err.startswith("登录失败：")
        assert "未从登录响应提取到 token" in err
        assert "$.data.token" in err
        assert client.post_calls == ["/api/auth/login"]  # 止步于登录，业务请求一个没发

    def test_token_extracted_proceeds(self, monkeypatch):
        record, client = self._run(monkeypatch, "$.token")
        assert record.status == "success"
        assert client.headers["Authorization"] == "Bearer T"


class TestPlanNotifySuppression:
    """方案成员记录不逐条通知：plan_id 非空 → 跳过单条通知（方案聚合通知接管）。"""

    def _run(self, monkeypatch, record) -> list:
        import app.engine.dag_executor as de

        calls = []
        monkeypatch.setattr(de, "login", lambda *a, **kw: None)
        monkeypatch.setattr(de, "build_http_client", lambda env: None)
        monkeypatch.setattr(de, "build_db_client", lambda env: None)
        monkeypatch.setattr(de, "send_notify", lambda *a, **kw: calls.append(a))

        class MergeableDb(FakeDb):
            def merge(self, obj):
                return obj

            def __contains__(self, obj):
                return False

        env = SimpleNamespace(id=2, variables={}, timeout=5)
        case = SimpleNamespace(id=1, project_id=None, dag_config={"nodes": [], "edges": []})
        de.DagExecutor(MergeableDb(), case, env, execution_record=record).execute()
        return calls

    def test_plan_record_suppresses_notify(self, monkeypatch):
        from app.models import ExecutionRecord
        record = ExecutionRecord(case_id=1, env_id=2, status="running", plan_id=9)
        assert self._run(monkeypatch, record) == []

    def test_non_plan_record_still_notifies(self, monkeypatch):
        from app.models import ExecutionRecord
        record = ExecutionRecord(case_id=1, env_id=2, status="running")
        assert len(self._run(monkeypatch, record)) == 1
