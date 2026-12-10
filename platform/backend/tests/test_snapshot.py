"""执行快照：engine/snapshot.py 的数据类型与 runtime/snapshot.py 的加载。

真实的内存 SQLite（开外键约束）。要钉住的是四件事：
- 开跑那一刻读到什么，之后就不变（审计 REL-12：执行途中改接口定义、环境配置不再影响后面的节点）；
- 跨项目节点的环境怎么解析（显式绑定 > 项目绑定 > 项目默认 > 没有）；
- 和以前逐节点查库同口径——编排结构指纹逐字相同，否则存量报告全部续跑不了；
- 查询次数固定，不随节点数涨。
"""
from types import SimpleNamespace

import pytest
from sqlalchemy import event
from sqlalchemy.orm import sessionmaker

from app import models
from app.engine.dag_executor import DagExecutor
from app.engine.orchestration import compute_structure_fingerprint
from app.engine.snapshot import EnvSnapshot, snapshot_of
from app.crud.executions import node_bindings_of
from app.runtime.persistence import ExecutionStore
from app.runtime.snapshot import load_execution_snapshot

DAG = {"nodes": [{"id": "n1"}, {"id": "n2"}], "edges": [{"source": "n1", "target": "n2"}]}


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


def _project(db, name):
    row = models.Project(name=name)
    db.add(row)
    db.flush()
    return row


def _env(db, project, name, *, host="sut", **over):
    values = dict(is_default=False, sort_order=0, db_config={"host": "db", "password": "secret"},
                  login_config={"enabled": False}, common_headers={"X-Env": name}, timeout=15,
                  node_retry_count=2, node_retry_interval=3, success_codes="200,0")
    values.update(over)
    row = models.Environment(project_id=project.id, name=name, base_url=f"http://{host}", **values)
    db.add(row)
    db.flush()
    return row


def _api(db, project, name, **over):
    row = models.ApiDefinition(project_id=project.id, name=name, code=f"code_{name}", method="POST",
                               path="/order/create", request_template={"order": "${n1.id}"},
                               headers_template={"X-Api": "1"}, **over)
    row.fields = [models.ApiField(key="bl_no", label="提单号", field_type="string", required=True,
                                  default_value="BL001", sort_order=0),
                  models.ApiField(key="amount", field_type="int", required=False, default_value=None, sort_order=1)]
    db.add(row)
    db.flush()
    return row


def _case(db, project, env, *, dag=DAG, name="下单链路"):
    row = models.TestCase(project_id=project.id, name=name, env_id=env.id, dag_config=dag)
    db.add(row)
    db.flush()
    return row


def _node(db, case, node_id, api=None, **over):
    values = dict(
        api_id=api.id if api else None,
        post_extract=[{"name": "id", "source": "response", "json_path": "$.data.id"}],
        assertions=[{"type": "json_path_equals", "path": "$.code", "expected": 200}],
        wait_after_ms=250)
    values.update(over)
    row = models.CaseNodeConfig(case_id=case.id, node_id=node_id, **values)
    db.add(row)
    db.flush()
    return row


def _selects(engine, action):
    """跑一遍 action，数期间发出的 SELECT"""
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_args):
        statements.append(statement.split()[0].upper())

    event.listen(engine, "before_cursor_execute", record)
    try:
        result = action()
    finally:
        event.remove(engine, "before_cursor_execute", record)
    return result, statements.count("SELECT")


class TestLoading:
    def test_a_missing_case_or_environment_gives_no_snapshot(self, db, engine):
        project = _project(db, "订单系统")
        env = _env(db, project, "test")
        case = _case(db, project, env)
        db.commit()

        assert load_execution_snapshot(db, 404040, env.id) is None        # 用例已删
        assert load_execution_snapshot(db, case.id, None) is None         # 用例没绑环境
        assert load_execution_snapshot(db, case.id, 404040) is None       # 环境已删

    def test_the_run_reads_everything_from_the_snapshot(self, db, engine):
        project = _project(db, "订单系统")
        env = _env(db, project, "test", cipher_config={"key_pairs": [{"name": "cfca", "public_key": "PUB"}]},
                   login_config={"enabled": True, "login_path": "/login", "login_body": {"u": "tester"}},
                   notify_config={"wecom_webhook": "https://example.invalid/hook"})
        api = _api(db, project, "创建订单", crypto_config={"request": {"enabled": True, "key": "cfca"}},
                   description="建单")
        case = _case(db, project, env)
        _node(db, case, "n1", api, env_id=None)
        _node(db, case, "n2")
        db.commit()

        snapshot = load_execution_snapshot(db, case.id, env.id)

        assert (snapshot.case.id, snapshot.case.project_id, snapshot.case.name, snapshot.case.dag_config) == (
            case.id, project.id, "下单链路", DAG)
        assert snapshot.env.id == env.id and snapshot.env is snapshot.env_by_id(env.id)
        assert snapshot.env.name == "test"                         # 通知里要写环境名
        assert snapshot.env.login_config == {"enabled": True, "login_path": "/login", "login_body": {"u": "tester"}}
        assert snapshot.env.notify_config == {"wecom_webhook": "https://example.invalid/hook"}
        assert snapshot.env.cipher_config == {"key_pairs": [{"name": "cfca", "public_key": "PUB"}]}
        assert (snapshot.env.db_config, snapshot.env.common_headers) == ({"host": "db", "password": "secret"}, {"X-Env": "test"})
        assert (snapshot.env.timeout, snapshot.env.node_retry_count, snapshot.env.node_retry_interval) == (15, 2, 3)
        assert snapshot.env.success_codes == "200,0"
        n1, n2 = snapshot.node_config("n1"), snapshot.node_config("n2")
        assert (n1.node_id, n1.api_id, n1.env_id, n1.wait_after_ms) == ("n1", api.id, None, 250)
        assert n1.post_extract == [{"name": "id", "source": "response", "json_path": "$.data.id"}]
        assert n1.assertions == [{"type": "json_path_equals", "path": "$.code", "expected": 200}]
        assert (n2.api_id, n2.post_extract is not None) == (None, True)   # 没绑接口的节点也在表里
        assert snapshot.node_config("nope") is None
        loaded = snapshot.api(api.id)
        assert (loaded.id, loaded.project_id, loaded.name, loaded.method, loaded.path, loaded.description) == (
            api.id, project.id, "创建订单", "POST", "/order/create", "建单")
        # 字段只带执行会用到的三项（组装骨架、类型强转）；label / required 这些不在快照里
        assert [(f.key, f.field_type, f.default_value) for f in loaded.fields] == [
            ("bl_no", "string", "BL001"), ("amount", "int", None)]
        assert loaded.request_template == {"order": "${n1.id}"}
        assert loaded.headers_template == {"X-Api": "1"}
        assert loaded.crypto_config == {"request": {"enabled": True, "key": "cfca"}}
        assert snapshot.api(None) is None and snapshot.api(404040) is None

    def test_changing_the_rows_afterwards_does_not_touch_the_snapshot(self, db, engine):
        """REL-12：执行途中改接口定义、环境配置、节点配置、用例编排，这一条执行用的还是开跑时的那份。
        整列重新赋值、原地改 dict / list 都试"""
        project = _project(db, "订单系统")
        env = _env(db, project, "test")
        api = _api(db, project, "创建订单")
        case = _case(db, project, env)
        node = _node(db, case, "n1", api)
        db.commit()
        snapshot = load_execution_snapshot(db, case.id, env.id)

        def seen():
            return (snapshot.api(api.id).path, snapshot.api(api.id).fields[0].default_value,
                    snapshot.api(api.id).request_template, snapshot.env.base_url, snapshot.env.common_headers,
                    snapshot.env.node_retry_count, snapshot.node_config("n1").assertions, snapshot.case.dag_config)

        before = seen()
        api.path, api.fields[0].default_value = "/order/update", "BL999"            # 整列重新赋值
        env.base_url, env.node_retry_count = "http://evil", 9
        env.common_headers["X-Env"] = "prod"                                          # 原地改：是不是快照里同一个 dict
        node.assertions.append({"type": "json_path_equals", "path": "$.code", "expected": 500})
        api.request_template["order"] = "${changed}"
        case.dag_config["nodes"] = []
        db.commit()
        db.expire_all()                                # 旧做法读的就是重新加载后的值

        assert seen() == before

    def test_nothing_in_the_snapshot_is_the_row_itself(self, db, engine):
        """11 个 JSON 列的值都是拷贝，不是同一个 dict / list：留着同一个对象的话，改它等于改快照"""
        project = _project(db, "订单系统")
        env = _env(db, project, "test", cipher_config={"key_pairs": [{"name": "cfca", "private_key": "SECRET"}]},
                   notify_config={"wecom_webhook": "https://example.invalid/hook"})
        api = _api(db, project, "创建订单", crypto_config={"request": {"enabled": True, "key": "cfca"}})
        case = _case(db, project, env)
        node = _node(db, case, "n1", api)
        db.commit()
        snapshot = load_execution_snapshot(db, case.id, env.id)

        columns = [(snapshot.case.dag_config, case.dag_config),
                   (snapshot.env.db_config, env.db_config),
                   (snapshot.env.login_config, env.login_config),
                   (snapshot.env.notify_config, env.notify_config),
                   (snapshot.env.common_headers, env.common_headers),
                   (snapshot.env.cipher_config, env.cipher_config),
                   (snapshot.api(api.id).request_template, api.request_template),
                   (snapshot.api(api.id).headers_template, api.headers_template),
                   (snapshot.api(api.id).crypto_config, api.crypto_config),
                   (snapshot.node_config("n1").post_extract, node.post_extract),
                   (snapshot.node_config("n1").assertions, node.assertions)]
        assert len(columns) == 11
        for copied, original in columns:
            assert copied == original, original
            assert copied is not original and type(copied) is type(original), original
        # 嵌套的那一层也不共享（密钥就藏在里面）
        assert (snapshot.env.cipher_config["key_pairs"][0] is not env.cipher_config["key_pairs"][0]
                and snapshot.api(api.id).crypto_config["request"] is not api.crypto_config["request"])

    def test_a_case_without_node_configs_still_loads(self, db, engine):
        project = _project(db, "订单系统")
        env = _env(db, project, "test")
        case = _case(db, project, env, dag={"nodes": [], "edges": []})
        db.commit()

        snapshot = load_execution_snapshot(db, case.id, env.id)

        assert (len(snapshot.nodes), len(snapshot.apis), len(snapshot.templates), len(snapshot.project_envs)) == (0, 0, 0, 0)
        assert snapshot.env.id == env.id and isinstance(snapshot.env_by_id(env.id), EnvSnapshot)   # 用例环境在


class TestCrossProjectEnvironments:
    """跨项目节点（接口属于别的项目）用哪个环境：节点显式绑定 > 用例在那个项目上的绑定 > 那个项目的默认环境"""

    def _world(self, db, *, binding=None, default=True, envs=("explicit", "first", "second")):
        home = _project(db, "订单系统")
        away = _project(db, "资产系统")
        case_env = _env(db, home, "test")
        api = _api(db, away, "推送资产")
        case = _case(db, home, case_env)
        made = {}
        if "first" in envs:
            made["first"] = _env(db, away, "first", sort_order=1)
        if "second" in envs:
            made["second"] = _env(db, away, "second", is_default=default, sort_order=5)
        if "explicit" in envs:
            made["explicit"] = _env(db, away, "explicit", sort_order=9)      # 排最后，不参与「排最前」的判定
        if binding is not None:
            db.add(models.CaseProjectEnv(case_id=case.id, project_id=away.id, env_id=made[binding].id))
        db.commit()
        return SimpleNamespace(case=case, case_env=case_env, away=away, api=api, env=made)

    def test_the_node_says_which_environment(self, db, engine):
        world = self._world(db)
        _node(db, world.case, "n1", world.api, env_id=world.env["explicit"].id)
        db.commit()

        snapshot = load_execution_snapshot(db, world.case.id, world.case.env_id)

        assert snapshot.node_config("n1").env_id == world.env["explicit"].id
        assert snapshot.env_by_id(world.env["explicit"].id).name == "explicit"

    def test_project_binding_when_the_node_does_not_say(self, db, engine):
        world = self._world(db, binding="explicit")
        _node(db, world.case, "n1", world.api)
        db.commit()

        snapshot = load_execution_snapshot(db, world.case.id, world.case.env_id)

        assert snapshot.bound_env_id(world.away.id) == world.env["explicit"].id     # 绑定优先于项目默认环境

    def test_project_default_when_there_is_no_binding(self, db, engine):
        world = self._world(db)
        _node(db, world.case, "n1", world.api)
        db.commit()

        snapshot = load_execution_snapshot(db, world.case.id, world.case.env_id)

        assert snapshot.bound_env_id(world.away.id) == world.env["second"].id      # is_default 的那个，不是排最前的

    def test_first_environment_when_none_is_default(self, db, engine):
        world = self._world(db, default=False)
        _node(db, world.case, "n1", world.api)
        db.commit()

        snapshot = load_execution_snapshot(db, world.case.id, world.case.env_id)

        assert snapshot.bound_env_id(world.away.id) == world.env["first"].id

    def test_when_none_is_default_a_tie_in_sort_order_goes_to_the_newer_environment(self, db, engine):
        """排序值相同的环境里取 id 大的那个（和环境列表的排法一致）"""
        world = self._world(db, default=False, envs=())
        older = _env(db, world.away, "older", sort_order=3)
        newer = _env(db, world.away, "newer", sort_order=3)
        _node(db, world.case, "n1", world.api)
        db.commit()

        snapshot = load_execution_snapshot(db, world.case.id, world.case_env.id)

        assert older.id < newer.id
        assert snapshot.bound_env_id(world.away.id) == newer.id

    def test_project_without_environments_resolves_to_nothing(self, db, engine):
        """那个项目一个环境都没有：解析成 None。执行到这个节点时按「项目未配置任何环境」失败，
        不落到用例环境的域名上"""
        world = self._world(db, envs=())
        _node(db, world.case, "n1", world.api)
        db.commit()

        snapshot = load_execution_snapshot(db, world.case.id, world.case.env_id)

        assert snapshot.bound_env_id(world.away.id) is None

    def test_native_nodes_do_not_need_a_binding(self, db, engine):
        home = _project(db, "订单系统")
        env = _env(db, home, "test")
        api = _api(db, home, "创建订单")
        case = _case(db, home, env)
        _node(db, case, "n1", api)
        db.commit()

        snapshot = load_execution_snapshot(db, case.id, env.id)

        assert dict(snapshot.project_envs) == {}
        assert snapshot.env_by_id(env.id) is not None


class TestTemplates:
    def _with_template(self, db, keys):
        project = _project(db, "订单系统")
        env = _env(db, project, "test")
        api = _api(db, project, "创建订单")
        case = _case(db, project, env)
        template = models.ApiContractTemplate(api_id=api.id, name="精简", field_keys=keys)
        db.add(template)
        db.flush()
        _node(db, case, "n1", api, contract_template_id=template.id)
        db.commit()
        return case, env, template

    def test_bound_template_gives_its_keys(self, db, engine):
        case, env, template = self._with_template(db, ["bl_no"])
        snapshot = load_execution_snapshot(db, case.id, env.id)
        assert snapshot.template_keys(template.id) == frozenset({"bl_no"})

    def test_empty_or_missing_template_means_every_field(self, db, engine):
        case, env, template = self._with_template(db, [])
        snapshot = load_execution_snapshot(db, case.id, env.id)
        assert snapshot.template_keys(template.id) is None            # 模板没有字段
        assert snapshot.template_keys(404040) is None                 # 模板已删
        assert snapshot.template_keys(None) is None                   # 节点没绑定


class TestTheRunReadsOnlyTheSnapshot:
    """开跑之后库里怎么改，都不进这一条执行（审计 REL-12）。走真实的 execute()，只把发请求换成记录器。
    以前配置是 ORM 对象：每步落库提交后过期，下一个节点一读又从库里重新加载——执行途中改的接口定义、
    环境配置，后面的节点就用上了"""

    def _two_node_case(self, db):
        project = _project(db, "订单系统")
        env = _env(db, project, "test", timeout=5, node_retry_count=0)
        api = _api(db, project, "创建订单")
        case = _case(db, project, env, dag={
            "nodes": [{"id": "n1"}, {"id": "n2"}], "edges": [{"source": "n1", "target": "n2"}]})
        _node(db, case, "n1", api, wait_after_ms=0)
        _node(db, case, "n2", api, wait_after_ms=0)
        record = models.ExecutionRecord(case_id=case.id, env_id=env.id, status="running", summary={})
        db.add(record)
        db.commit()
        return SimpleNamespace(case=case, env=env, api=api, record=record)

    def test_changes_made_while_the_case_is_running_do_not_reach_the_later_nodes(self, db, engine, monkeypatch):
        """第 1 个节点跑完之后改接口路径和环境超时，第 2 个节点发的还是开跑时读到的那个请求。
        旧做法（配置是 ORM 对象）在同样的场景里第 2 次发出的是 ('/order/update', 60)：每步落库提交后
        对象过期，下一次读属性又从库里重新加载。审查时拿旧执行器在这个场景上实跑验证过"""
        world = self._two_node_case(db)
        case_id, api_id, env_id = world.case.id, world.api.id, world.env.id
        import app.engine.dag_executor as executor_module
        sent = []
        monkeypatch.setattr(executor_module, "build_http_client", lambda env: SimpleNamespace(headers={}, session=None))
        monkeypatch.setattr(executor_module, "build_db_client", lambda env: None)
        monkeypatch.setattr(executor_module, "login", lambda client, env: None)
        monkeypatch.setattr(executor_module, "send_request", lambda session, client, api, body, **kw: (
            sent.append((api.path, kw["timeout"])) or (200, {"code": 200, "data": {"id": 1}}, None)))
        snapshot = load_execution_snapshot(db, case_id, env_id)
        # 出口就是生产的 ExecutionStore：步骤真的落库、看终止标志时新开短会话读真的库
        executor = DagExecutor(snapshot, ExecutionStore(sessionmaker(bind=engine), world.record.id))
        run_node = executor._execute_node

        def run_then_someone_edits(execution_id, node_id, node, replay=None):
            passed, wait_ms = run_node(execution_id, node_id, node, replay)
            if node_id == "n1":                 # 第 1 个节点跑完：有人改了接口定义和环境超时
                with sessionmaker(bind=engine)() as other:
                    other.get(models.ApiDefinition, api_id).path = "/order/update"
                    other.get(models.Environment, env_id).timeout = 60
                    other.commit()
            return passed, wait_ms

        monkeypatch.setattr(executor, "_execute_node", run_then_someone_edits)

        outcome = executor.execute(world.record.id)
        assert outcome.status == "success", outcome.summary

        assert sent == [("/order/create", 5), ("/order/create", 5)]     # 第 2 个节点用的还是开跑时的配置
        db.expire_all()
        assert [(s.node_id, s.api_path, s.status) for s in db.query(models.StepRecord).order_by(models.StepRecord.id)] == [
            ("n1", "/order/create", "success"), ("n2", "/order/create", "success")]   # 落库的步骤也是开跑时的接口路径
        db.expire_all()
        assert (db.get(models.ApiDefinition, api_id).path,
                db.get(models.Environment, env_id).timeout) == ("/order/update", 60)   # 库里确实改了

    def test_the_next_run_sees_the_new_configuration(self, db, engine):
        """下一次执行重新读快照：改过的配置从那一条起生效"""
        world = self._two_node_case(db)
        first = load_execution_snapshot(db, world.case.id, world.env.id)
        world.api.path = "/order/update"
        db.commit()

        second = load_execution_snapshot(db, world.case.id, world.env.id)

        assert first.api(world.api.id).path == "/order/create"
        assert second.api(world.api.id).path == "/order/update"


class TestSameMeaningAsBefore:
    def test_fingerprint_written_at_run_time_equals_the_one_recomputed_for_resume(self, db, engine):
        """续跑前拿现在的配置重算指纹、和报告里存的比。执行时写进报告的那份取自快照，两边必须逐字相同，
        否则新产生的报告全部续跑不了（存量报告那份的字面值由 test_orchestration_fingerprint.py 钉着）"""
        home = _project(db, "订单系统")
        away = _project(db, "资产系统")
        env = _env(db, home, "test")
        own_api, other_api = _api(db, home, "创建订单"), _api(db, away, "推送资产")
        case = _case(db, home, env)
        _node(db, case, "n1", own_api)
        _node(db, case, "n2", other_api, env_id=env.id)
        _node(db, case, "n3")
        db.commit()

        snapshot = load_execution_snapshot(db, case.id, env.id)

        assert snapshot.node_bindings() == node_bindings_of(db, case.id)
        assert compute_structure_fingerprint(snapshot.case.dag_config, snapshot.node_bindings()) == \
            compute_structure_fingerprint(case.dag_config, node_bindings_of(db, case.id))

    def test_a_node_with_two_config_rows_fingerprints_the_same_on_both_sides(self, db, engine):
        """同一节点有两行配置（表上没有唯一约束，脏数据）：指纹的输入两边都按行数、不去重，
        所以仍然对得上。按节点归拢的那张表里只剩后一行——节点用哪一行和以前一样"""
        home = _project(db, "订单系统")
        env = _env(db, home, "test")
        api = _api(db, home, "创建订单")
        case = _case(db, home, env, dag={"nodes": [{"id": "n1"}], "edges": []})
        _node(db, case, "n1", api, assertions=[])
        _node(db, case, "n1", api, assertions=[{"type": "json_path_equals", "path": "$.code", "expected": 0}])
        db.commit()

        snapshot = load_execution_snapshot(db, case.id, env.id)

        assert snapshot.node_bindings() == [("n1", api.id), ("n1", api.id)] == node_bindings_of(db, case.id)
        assert compute_structure_fingerprint(snapshot.case.dag_config, snapshot.node_bindings()) == \
            compute_structure_fingerprint(case.dag_config, node_bindings_of(db, case.id))
        assert snapshot.node_config("n1").assertions[0]["expected"] == 0

    def test_query_count_does_not_grow_with_the_case(self, db, engine):
        """固定几条查询。以前每个节点各查两次，节点多的用例光读配置就是几十次往返"""
        project = _project(db, "订单系统")
        env = _env(db, project, "test")
        case = _case(db, project, env, dag={"nodes": [], "edges": []})
        one = _api(db, project, "接口一")
        _node(db, case, "n1", one, contract_template_id=None)
        db.commit()
        _, small = _selects(engine, lambda: load_execution_snapshot(db, case.id, env.id))

        for index in range(2, 31):
            _node(db, case, f"n{index}", _api(db, project, f"接口{index}"))
        db.commit()
        _, big = _selects(engine, lambda: load_execution_snapshot(db, case.id, env.id))

        assert small == big == 5        # 用例、环境、节点配置、接口、字段；没有模板和别的环境要查


class TestTheContainer:
    def test_lookups_are_read_only_views(self):
        config = type("Config", (), {"node_id": "n1", "id": 10, "api_id": 10})()
        snapshot = snapshot_of(case=object(), env=type("Env", (), {"id": 1})(),
                               nodes=[config], apis=[config], envs=[type("Env", (), {"id": 2})()],
                               project_envs={3: 2}, templates={7: frozenset({"a"})})

        assert snapshot.node_config("n1") is config and snapshot.api(10) is config
        assert snapshot.bound_env_id(3) == 2 and snapshot.template_keys(7) == frozenset({"a"})
        assert snapshot.node_bindings() == [("n1", 10)]      # 不单独给绑定时按节点表推出来
        with pytest.raises(TypeError):
            snapshot.nodes["n2"] = config            # type: ignore[index]
        with pytest.raises(TypeError):
            snapshot.project_envs[4] = 2             # type: ignore[index]

    def test_mappings_can_be_given_as_mappings(self):
        config = type("Config", (), {"node_id": "n1", "api_id": None})()
        snapshot = snapshot_of(case=object(), env=object(), nodes={"x": config})

        assert snapshot.node_config("x") is config and snapshot.node_config("n1") is None
