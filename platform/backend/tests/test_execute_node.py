"""DagExecutor 执行主链路测试（通过事件接缝）。

接缝：DagExecutor(出口=内存替身) + _execute_node —— 执行产出 StepResult 事件交给出口，
不接触真实 DB/HTTP。断言只看事件内容与上下文状态，不看落库副作用。

配置直接放进执行快照（engine/snapshot.py）：节点配置、接口定义按节点 / id 查。
引擎不持有数据库会话——写回执行记录、回写用例的最近执行、发通知都在 runtime/execution.py，
那边的测试在 tests/test_execution_lifecycle.py。
"""
from types import SimpleNamespace

from app.engine.dag_executor import DagExecutor
from app.engine.events import StepResult
from app.engine.snapshot import ExecutionSnapshot, snapshot_of


class MemorySink:
    """内存出口：收集步骤事件；库里的终止标志恒为 False（没被终止）；这些测试不带文件字段。
    满足 engine/events.py 的 ExecutionIO 协议，直接当执行器的出口用"""

    def __init__(self):
        self.steps: list[StepResult] = []

    def record_step(self, result: StepResult) -> None:
        self.steps.append(result)

    def terminated_in_db(self) -> bool:
        return False

    def upload_record(self, file_id: int):
        raise AssertionError("这些测试的节点不带文件字段")


def _executor(nodes=(), apis=(), env=None, io=None, **more) -> DagExecutor:
    """构造不触发网络/DB 的 DagExecutor。nodes / apis 是快照里的节点配置与接口定义
    （映射：节点 id → 配置、接口 id → 定义）。出口不给就是 MemorySink"""
    env = env or SimpleNamespace(id=1, variables={}, timeout=5)
    case = SimpleNamespace(id=1, project_id=None, dag_config={"nodes": [], "edges": []})
    return DagExecutor(snapshot_of(case=case, env=env, nodes=nodes, apis=apis, **more), io or MemorySink())


def _snapshot(case, env) -> ExecutionSnapshot:
    return snapshot_of(case=case, env=env)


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
        sink = MemorySink()
        ex = _executor({"n1": config}, {10: api}, io=sink)
        ex.http_client = StubHttpClient(response={"code": 200, "data": {"id": 1}})

        passed, wait_ms = ex._execute_node(100, "n1", {"id": "n1"})

        assert passed is True
        assert wait_ms == 0
        ev = sink.steps[0]
        assert ev.status == "success"
        assert ev.resumed is False              # 普通执行的步骤不带「续跑」标记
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
        sink = MemorySink()
        ex = _executor({"n1": config}, {10: api}, io=sink)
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
        sink = MemorySink()
        ex = _executor({"n1": config}, {10: api}, io=sink)
        ex.http_client = StubHttpClient(response={"code": 200, "data": {"id": 42}})

        passed, _ = ex._execute_node(100, "n1", {"id": "n1"})

        assert passed is True
        # 变量已写入本节点命名空间（后续节点经 {node_id, var_path} 结构化引用可取）
        assert ex.context.registry.read("n1", "order_id") == 42


class TestExecuteNodeUnboundApi:
    def test_unbound_node_emits_failed_step_event(self):
        """节点未绑定接口 → 产出 status=failed 的 StepResult，error 信息入 response_body"""
        sink = MemorySink()
        ex = _executor(io=sink)             # 快照里没有这个节点的配置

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
        sink = MemorySink()
        ex = _executor({"n1": config}, {10: api}, io=sink)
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
        sink = MemorySink()
        ex = _executor({"n1": config}, {10: api}, io=sink)
        ex.http_client = StubHttpClient(response={"code": 200})
        ex.context.dataset_vars = {"nodes": {"n1": {"params": {
            "body": {"bl_no": {"source": "constant", "value": "B1"}}}}}}

        ex._execute_node(100, "n1", {"id": "n1"})

        assert ex._contract_gaps == {}

    def test_bound_template_narrows_the_contract(self):
        """节点绑了契约模板：missing / extra 都按模板的 key 集判（模板外的字段不算契约内）。
        模板的 key 集取自快照"""
        config = _config(api_id=10, contract_template_id=7)
        api = _api(fields=[SimpleNamespace(key="bl_no", field_type="string", default_value=None),
                           SimpleNamespace(key="remark", field_type="string", default_value=None)])
        sink = MemorySink()
        ex = _executor({"n1": config}, {10: api}, io=sink, templates={7: frozenset({"bl_no"})})
        ex.http_client = StubHttpClient(response={"code": 200})
        ex.context.dataset_vars = {"nodes": {"n1": {"params": {
            "body": {"remark": {"source": "constant", "value": "x"}}}}}}     # 只给了模板外的字段

        ex._execute_node(100, "n1", {"id": "n1"})

        # 模板只要 bl_no：它没给 → missing；remark 在模板外 → extra
        assert ex._contract_gaps == {"n1": {
            "missing": ["bl_no"],
            "extra": [{"path": "remark", "source": "constant", "dynamic": False}],
        }}


class TestLoginFailureSurfaced:
    """登录取不到 token 时执行必须当场失败并说明原因（不打桩 login，走真实登录编排）。

    2026-12-04 线上案例：平台自测项目的环境 token_jsonpath 与登录响应结构不匹配，引擎
    静默放行，占位鉴权头被发给被测系统，报告里只剩目标系统的 401，看不出是登录配置的问题。
    """

    def _run(self, monkeypatch, token_jsonpath):
        import app.engine.dag_executor as de
        from app.services.token_cache import EnvTokenCache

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
        env = SimpleNamespace(id=28, variables={}, timeout=5, login_config={
            "login_path": "/api/auth/login", "login_body": {"username": "u", "password": "p"},
            "token_jsonpath": token_jsonpath, "auth_header_value_template": "Bearer ${token}"})
        case = SimpleNamespace(id=1, project_id=None, dag_config={"nodes": [], "edges": []})
        try:
            outcome = de.DagExecutor(_snapshot(case, env), MemorySink()).execute(1)
        finally:
            EnvTokenCache._tokens.clear()
        return outcome, client

    def test_token_not_extracted_fails_execution_with_reason(self, monkeypatch):
        outcome, client = self._run(monkeypatch, "$.data.token")
        assert outcome.status == "failed"
        err = outcome.summary["error"]
        assert err.startswith("登录失败：")
        assert "未从登录响应提取到 token" in err
        assert "$.data.token" in err
        assert client.post_calls == ["/api/auth/login"]  # 止步于登录，业务请求一个没发

    def test_token_extracted_proceeds(self, monkeypatch):
        outcome, client = self._run(monkeypatch, "$.token")
        assert outcome.status == "success"
        assert client.headers["Authorization"] == "Bearer T"


class TestClosingResources:
    """跑完关掉这条执行开过的连接——否则连续执行多个用例时连接池累积，后面的请求会超时"""

    @staticmethod
    def _closables(closed):
        class Closable:
            def __init__(self, label, broken=False):
                self.label, self.broken = label, broken

            def close(self):
                if self.broken:
                    raise RuntimeError("关不动")
                closed.append(self.label)

        class Client(StubHttpClient):
            def __init__(self, label, broken=False):
                super().__init__()
                self.session = Closable(label, broken)

        return Closable, Client

    def test_everything_the_run_opened_is_closed_including_extra_environments(self):
        closed = []
        Closable, Client = self._closables(closed)
        other_env = SimpleNamespace(id=9, variables={}, timeout=5, node_retry_count=0, node_retry_interval=1)
        executor = _executor(env=SimpleNamespace(id=1, variables={}, timeout=5, node_retry_count=0, node_retry_interval=1),
                              envs={9: other_env})
        executor.http_client, executor.db_client = Client("http:用例环境"), Closable("db:用例环境")
        executor._extra_runtimes[9] = (other_env, Client("http:节点环境"), Closable("db:节点环境"))

        executor._close_resources()

        assert closed == ["db:用例环境", "http:用例环境", "db:节点环境", "http:节点环境"]

    def test_one_that_will_not_close_does_not_stop_the_others_or_raise(self):
        closed = []
        Closable, Client = self._closables(closed)
        executor = _executor()
        executor.http_client, executor.db_client = Client("http", broken=True), Closable("db")

        executor._close_resources()                 # 不抛错：结果已经算出来了，不能因为关不动连接丢掉

        assert closed == ["db"]

    def test_a_run_closes_what_it_opened(self, monkeypatch):
        """跑完 execute()：它开过的连接都关了——连接是 execute() 自己建的，收尾也归它"""
        import app.engine.dag_executor as de
        closed = []
        Closable, Client = self._closables(closed)
        monkeypatch.setattr(de, "build_http_client", lambda env: Client("http"))
        monkeypatch.setattr(de, "build_db_client", lambda env: Closable("db"))
        monkeypatch.setattr(de, "login", lambda client, env: None)

        outcome = _executor().execute(1)

        assert outcome.status == "success" and closed == ["db", "http"]


class TestOtherHttpMethods:
    """接口是什么方法就发什么方法。此前非 GET 一律按 POST 发：接口编辑里选了 PUT、
    或从 Swagger / HAR / cURL 导入了 PUT / DELETE / PATCH，执行出来的方法是错的"""

    @staticmethod
    def _run(monkeypatch, client, api, **more):
        """一个节点的用例走真实的执行入口和真实的发送器，只有 http 是替身"""
        import app.engine.dag_executor as de
        sink = MemorySink()
        snapshot = snapshot_of(case=SimpleNamespace(id=1, project_id=None,
                                                    dag_config={"nodes": [{"id": "n1"}], "edges": []}),
                               env=SimpleNamespace(id=2, variables={}, timeout=5, node_retry_count=0, node_retry_interval=1),
                               apis={10: api}, nodes={"n1": _config(api_id=10)})
        monkeypatch.setattr(de, "build_http_client", lambda env: client)
        monkeypatch.setattr(de, "build_db_client", lambda env: None)
        monkeypatch.setattr(de, "login", lambda client, env: None)
        return DagExecutor(snapshot, sink, **more).execute(1), sink

    def test_a_put_node_sends_put_and_records_the_status_that_came_back(self, monkeypatch):
        class Client(StubHttpClient):
            def __init__(self):
                super().__init__(response={"id": 9})
                self.sent = []
                self.last_status_code = None          # 真的 HttpClient 记着最近一次响应的状态码

            def request(self, method, url, params=None, json=None, data=None, files=None, timeout=None):
                self.sent.append((method, url, params, json))
                self.last_status_code = 201
                return self.response

        client = Client()
        outcome, sink = self._run(monkeypatch, client, _api(method="PUT"))

        assert outcome.status == "success", outcome.summary
        assert (client.sent[0][0], client.sent[0][2]) == ("PUT", None)      # 方法是 PUT，入参不在查询串上
        assert sink.steps[0].response_status == 201        # 201 也是成功，记的是真实状态码

    def test_a_delete_node_sends_its_parameters_in_the_url(self, monkeypatch):
        class Client(StubHttpClient):
            last_status_code = 204

            def __init__(self):
                super().__init__(response={})
                self.sent = []

            def request(self, method, url, params=None, json=None, data=None, files=None, timeout=None):
                self.sent.append((method, url, params, json))
                return self.response

        client = Client()
        outcome, sink = self._run(monkeypatch, client, _api(method="DELETE"),
                                  dataset_row={"nodes": {"n1": {"params": {"body": {
                                      "id": {"source": "constant", "value": "7"}}}}}})

        assert outcome.status == "success", outcome.summary
        assert client.sent[0][:3] == ("DELETE", "/order/create", {"id": "7"})    # 方法是 DELETE，入参在查询串上
        assert client.sent[0][3] is None
        assert (sink.steps[0].response_status, sink.steps[0].response_body) == (204, {})
