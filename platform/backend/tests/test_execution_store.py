"""执行引擎与数据库之间的出口（runtime/persistence.py）：落步骤、看库里的终止标志、取上传文件的记录，
各开各的短会话、用完即还。真 SQLite（开外键约束）。

引擎不认识 Session（engine/events.py 的 ExecutionIO），这里是它唯一碰数据库的方式——
所以这个出口本身要在真库上验，不能只靠替身。
"""
from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker

from app import models
from app.core.json_budget import TRUNCATED_KEY, is_truncated, json_bytes
from app.engine import dag_executor as dag_module
from app.engine.dag_executor import DagExecutor
from app.engine.events import AssertionResult, StepResult
from app.engine.snapshot import snapshot_of
from app.runtime.persistence import DbSink, ExecutionStore, ResumingStore
from app.runtime.snapshot import load_execution_snapshot
from tests.test_execute_node import StubHttpClient, _api, _config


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


def _record(db, status="running"):
    record = models.ExecutionRecord(case_id=None, env_id=None, status=status, started_at=datetime.now(), summary={})
    db.add(record)
    db.commit()
    return record


def _result(execution_id, node_id="n1", **over):
    now = datetime.now()
    values = dict(execution_id=execution_id, node_id=node_id, api_name="下单", api_path="/order/create", api_method="POST",
                  request_headers={"X-A": "1"}, request_body={"bl_no": "BL1"}, response_status=200,
                  response_body={"code": 200, "data": {"id": 1}}, response_time_ms=12, started_at=now, ended_at=now,
                  status="success")
    values.update(over)
    return StepResult(**values)


def _tracked_sessions(engine):
    """会话工厂：记下开过几个、关过几个"""
    opened, closed, factory = [], [], sessionmaker(bind=engine)

    def make():
        session = factory()
        real_close = session.close

        def close():
            closed.append(session)
            real_close()

        session.close = close
        opened.append(session)
        return session

    return make, opened, closed


class TestRecordingSteps:
    def test_a_step_and_its_assertions_land_together(self, db, engine):
        record = _record(db)
        step = _result(record.id, retry_count=1, retry_history=[{"attempt": 1, "error": "HTTP 500"}],
                       cipher_snapshot={"request": "QkFTRTY0"}, resumed=True,
                       extracted_vars={"order_id": 1},
                       assertions=[AssertionResult(type="json_path_equals", rule_config={"path": "$.code"},
                                                   passed=True, actual=200, expected=200, message="ok")])

        DbSink(sessionmaker(bind=engine)).record_step(step)

        db.expire_all()
        saved = db.query(models.StepRecord).one()
        assert (saved.execution_id, saved.node_id, saved.api_name, saved.api_path, saved.api_method) == (
            record.id, "n1", "下单", "/order/create", "POST")
        assert (saved.request_headers, saved.request_body, saved.response_status, saved.response_body) == (
            {"X-A": "1"}, {"bl_no": "BL1"}, 200, {"code": 200, "data": {"id": 1}})
        assert (saved.status, saved.retry_count, saved.resumed, saved.cipher_snapshot) == (
            "success", 1, True, {"request": "QkFTRTY0"})
        assert saved.retry_history == [{"attempt": 1, "error": "HTTP 500"}]
        assert saved.extracted_vars == {"order_id": 1}
        (assertion,) = saved.assertions
        assert (assertion.rule_type, assertion.result, assertion.actual_value, assertion.message) == (
            "json_path_equals", True, "200", "ok")

    def test_every_step_gets_its_own_session_and_gives_it_back(self, db, engine):
        """每步一个短事务：落完就还回去，不在步骤之间占着连接"""
        record = _record(db)
        make, opened, closed = _tracked_sessions(engine)
        sink = DbSink(make)

        sink.record_step(_result(record.id, "n1"))
        sink.record_step(_result(record.id, "n2"))

        assert len(opened) == 2 and len(closed) == 2 and opened[0] is not opened[1]
        db.expire_all()
        assert [s.node_id for s in db.query(models.StepRecord).order_by(models.StepRecord.id)] == ["n1", "n2"]

    def test_a_text_response_body_is_wrapped_like_before(self, db, engine):
        DbSink(sessionmaker(bind=engine)).record_step(_result(_record(db).id, response_body="plain text"))

        db.expire_all()
        saved = db.query(models.StepRecord).one()
        assert saved.response_body == {"text": "plain text"}
        assert saved.resumed is False                        # 普通执行的步骤不带「续跑」标记


class TestTheTerminationFlag:
    def test_it_turns_true_once_another_session_commits_a_termination(self, db, engine):
        """终止接口在别的会话里提交之后，这里读得到。（「每次新开会话去读」这个性质本身由下一条守着：
        内存 SQLite 是单连接、没有快照隔离，在它上面「沿用旧会话也看得到」，证明不了为什么要新开——
        那是 MySQL 可重复读下才成立的事）"""
        record = _record(db)
        store = ExecutionStore(sessionmaker(bind=engine), record.id)
        assert store.terminated_in_db() is False

        with sessionmaker(bind=engine)() as other:          # 另一个会话：终止接口
            other.get(models.ExecutionRecord, record.id).status = "terminated"
            other.commit()

        assert store.terminated_in_db() is True

    def test_every_look_opens_a_fresh_session_and_closes_it(self, db, engine):
        record = _record(db)
        make, opened, closed = _tracked_sessions(engine)
        store = ExecutionStore(make, record.id)

        assert [store.terminated_in_db(), store.terminated_in_db()] == [False, False]

        assert len(opened) == 2 and len(closed) == 2

    def test_a_record_that_is_gone_is_not_reported_as_terminated(self, db, engine):
        record = _record(db)
        db.delete(record)
        db.commit()

        assert ExecutionStore(sessionmaker(bind=engine), record.id).terminated_in_db() is False


class TestUploadRecords:
    def _file(self, db):
        project = models.Project(name="订单系统")
        db.add(project)
        db.flush()
        digest = "a" * 64
        row = models.TestFile(project_id=project.id, name="报关单.pdf", original_name="报关单.pdf",
                              content_type="application/pdf", sha256=digest, storage_path=f"files/aa/{digest}")
        db.add(row)
        db.commit()
        return row

    def test_gives_the_record_detached_from_the_session(self, db, engine):
        row = self._file(db)

        record = ExecutionStore(sessionmaker(bind=engine), 1).upload_record(row.id)

        assert (record.name, record.storage_path, record.content_type) == ("报关单.pdf", f"files/aa/{row.sha256}", "application/pdf")
        assert not isinstance(record, models.Base)         # 纯数据交出去，不是 ORM 对象：出了出口就不该再挂着会话

    def test_a_missing_file_is_none(self, db, engine):
        assert ExecutionStore(sessionmaker(bind=engine), 1).upload_record(404040) is None

    def test_a_node_with_a_file_field_sends_the_file_while_the_engine_holds_no_session(
            self, db, engine, tmp_path, monkeypatch):
        """带文件字段的节点：发请求时经出口取文件记录（一个短会话），取完就关；
        这一步也真的经出口落了库（测试库的步骤表现在和线上一样，这一列可空）"""
        import app.services.request_sender as sender
        physical = tmp_path / "报关单.pdf"
        physical.write_bytes(b"%PDF-1.4 fake")
        monkeypatch.setattr(sender, "resolve_physical_path", lambda path: physical)
        project = models.Project(name="订单系统")
        db.add(project)
        db.flush()
        env = models.Environment(project_id=project.id, name="test", base_url="http://sut")
        api = models.ApiDefinition(project_id=project.id, name="上传报关单", code="upload", method="POST",
                                   path="/upload", request_template={}, headers_template={})
        api.fields = [models.ApiField(key="doc", field_type="file")]
        case = models.TestCase(project_id=project.id, name="传报关单", env_id=env.id,
                               dag_config={"nodes": [{"id": "n1"}], "edges": []})
        db.add_all([env, api, case])
        db.flush()
        db.add(models.CaseNodeConfig(case_id=case.id, node_id="n1", api_id=api.id))
        file_row = self._file(db)
        record = models.ExecutionRecord(case_id=case.id, env_id=env.id, status="running", started_at=datetime.now(),
                                        summary={})
        db.add(record)
        db.commit()
        snapshot = load_execution_snapshot(db, case.id, env.id)

        class MultipartClient:
            headers = {"Content-Type": "application/json"}
            session = None

            def __init__(self):
                self.uploads = []

            def post_multipart(self, path, data=None, files=None, timeout=None):
                self.uploads.append((path, data, [(f[0], f[1][0], f[1][1], f[1][2]) for f in files]))
                return {"code": 200}

        client = MultipartClient()
        monkeypatch.setattr(dag_module, "build_http_client", lambda env: client)
        monkeypatch.setattr(dag_module, "build_db_client", lambda env: None)
        monkeypatch.setattr(dag_module, "login", lambda client, env: None)
        make, opened, closed = _tracked_sessions(engine)
        executor = DagExecutor(
            snapshot, ExecutionStore(make, record.id),
            dataset_row={"nodes": {"n1": {"params": {"body": {"doc": {"source": "constant", "value": str(file_row.id)}}}}}})

        outcome = executor.execute(record.id)

        assert outcome.status == "success", outcome.summary
        assert client.uploads == [("/upload", {}, [("doc", "报关单.pdf", b"%PDF-1.4 fake", "application/pdf")])]
        assert len(opened) == 3 and len(closed) == 3          # 看终止标志、取文件记录、落步骤：各一个，都还回去了
        db.expire_all()
        assert [(s.node_id, s.status) for s in db.query(models.StepRecord)] == [("n1", "success")]


def _old_steps(db, execution_id):
    """一份失败报告的旧步骤：n1 成功、n2 失败（后面还跟着上次续跑段残留的僵尸成功步骤）"""
    now = datetime.now()
    for node_id, status in (("n1", "success"), ("n2", "failed"), ("n3", "success")):
        db.add(models.StepRecord(execution_id=execution_id, node_id=node_id, status=status, request_headers={},
                                request_body={}, response_body={"code": 500 if status == "failed" else 200},
                                pre_process=[], post_extract=[], extracted_vars={}, started_at=now, ended_at=now))
    db.commit()


class TestResumingStore:
    def test_old_steps_stay_until_the_first_new_step_lands(self, db, engine):
        """续跑：引擎开跑后先看了一眼终止标志——这时候旧步骤还在；这一轮的第一步落库时才清掉旧的失败步骤"""
        record = _record(db)
        _old_steps(db, record.id)
        store = ResumingStore(sessionmaker(bind=engine), record.id)

        assert store.terminated_in_db() is False
        db.expire_all()
        assert [s.node_id for s in db.query(models.StepRecord).order_by(models.StepRecord.id)] == ["n1", "n2", "n3"]

        store.record_step(_result(record.id, "n2", status="success"))

        db.expire_all()
        assert [(s.node_id, s.status) for s in db.query(models.StepRecord).order_by(models.StepRecord.id)] == [
            ("n1", "success"), ("n2", "success")]        # 失败的 n2 和它后面的僵尸 n3 被新步骤顶替
        store.record_step(_result(record.id, "n3"))
        db.expire_all()
        assert [s.node_id for s in db.query(models.StepRecord).order_by(models.StepRecord.id)] == ["n1", "n2", "n3"]   # 只清第一次

    def test_when_no_step_lands_nothing_is_cleared(self, db, engine):
        """续跑没能跑起来（登录失败、一开跑就被终止）：一步都没落库，旧步骤原样保留——
        它们记下的请求 / 响应证据不丢。登录失败的那种报告里还找得到续跑的起点，下一次还能续跑
        （已终止的报告入口不接受续跑）"""
        record = _record(db)
        _old_steps(db, record.id)

        ResumingStore(sessionmaker(bind=engine), record.id).terminated_in_db()

        db.expire_all()
        assert [s.node_id for s in db.query(models.StepRecord).order_by(models.StepRecord.id)] == ["n1", "n2", "n3"]

    def test_old_steps_survive_a_first_step_that_fails_to_land(self, db, engine, monkeypatch):
        """清旧步骤和落这一轮的第一步是同一个事务：这一步没落成（写入时数据库出错），
        旧的失败步骤原样保留——报告仍找得到续跑的起点"""
        record = _record(db)
        _old_steps(db, record.id)

        def cannot_write(self, db, result):
            raise RuntimeError("Lost connection to MySQL server")
        monkeypatch.setattr(ExecutionStore, "_write_step", cannot_write)

        with pytest.raises(RuntimeError, match="Lost connection"):
            ResumingStore(sessionmaker(bind=engine), record.id).record_step(_result(record.id, "n2"))

        db.expire_all()
        assert [s.node_id for s in db.query(models.StepRecord).order_by(models.StepRecord.id)] == ["n1", "n2", "n3"]


class TestKeepingStepsStorable:
    """落库上限（审计 R34）。此前请求 / 响应体原样入库：超大响应这一行就超大，超过数据库单个
    报文的上限——这一步落库失败，执行被标成失败，这一步的记录还丢了。现在超了只留前面一部分，
    截断处留标记"""

    MIB = 1024 * 1024

    def test_a_huge_response_lands_with_its_head_and_a_mark(self, db, engine):
        record = _record(db)
        rows = [{"id": i, "name": f"订单{i:06d}", "amount": 100 + i} for i in range(60000)]
        response = {"code": 200, "data": {"total": len(rows), "list": rows}}
        assert json_bytes(response) > 2 * self.MIB                      # 2 MB 多

        DbSink(sessionmaker(bind=engine)).record_step(_result(record.id, response_body=response))

        db.expire_all()
        saved = db.query(models.StepRecord).one()
        assert 256 * 1024 < json_bytes(saved.response_body) <= self.MIB   # 响应体的上限是 1 MiB，不是别的字段的 256 KiB
        assert is_truncated(saved.response_body)
        assert (saved.status, saved.response_body["code"], saved.response_body["data"]["total"]) == (
            "success", 200, 60000)
        kept = saved.response_body["data"]["list"]
        assert kept[:-1] == rows[:len(kept) - 1] and len(kept) > 1000    # 前面的一千多条原样，末尾写明还有多少没保存
        assert saved.response_body[TRUNCATED_KEY] == {"original_bytes": json_bytes(response)}

    def test_each_field_has_its_own_cap_and_the_whole_step_stays_small(self, db, engine):
        """请求体、响应体各 1 MiB，其余字段各 256 KiB：每个字段都超大时，一步合计也到不了 4 MiB"""
        record = _record(db)
        huge = "x" * (3 * self.MIB)

        DbSink(sessionmaker(bind=engine)).record_step(_result(
            record.id, request_body={"data": huge}, response_body={"data": huge},
            request_headers={"X-Big": huge}, extracted_vars={"everything": huge},
            post_extract=[{"name": "all", "note": huge}],
            retry_history=[{"attempt": 1, "response": huge}], cipher_snapshot={"request": huge}))

        db.expire_all()
        saved = db.query(models.StepRecord).one()
        assert json_bytes(saved.request_body) > 256 * 1024      # 请求体的上限也是 1 MiB，不是别的字段的 256 KiB
        caps = {"request_body": self.MIB, "response_body": self.MIB, "request_headers": self.MIB // 4,
                "post_extract": self.MIB // 4,
                "extracted_vars": self.MIB // 4, "retry_history": self.MIB // 4, "cipher_snapshot": self.MIB // 4}
        for column, cap in caps.items():
            assert json_bytes(getattr(saved, column)) <= cap and is_truncated(getattr(saved, column)), column
        assert sum(json_bytes(getattr(saved, column)) for column in caps) < 4 * self.MIB
        assert (saved.node_id, saved.api_name, saved.status, saved.response_status) == (   # 别的列原样
            "n1", "下单", "success", 200)

    def test_what_fits_is_stored_byte_for_byte(self, db, engine):
        """线上最大的响应不到 20 KB：这种一个字节都不变，也不带标记"""
        record = _record(db)
        response = {"code": 200, "data": {"list": [{"id": i} for i in range(300)]}}

        DbSink(sessionmaker(bind=engine)).record_step(_result(record.id, response_body=response))

        db.expire_all()
        saved = db.query(models.StepRecord).one()
        assert saved.response_body == response and not is_truncated(saved.response_body)

    def test_the_line_is_drawn_at_1_mib(self, db, engine):
        """正好 1 MiB 的原样保存，多一个字节就被截：手册和设计文档里写的上限就是这条线"""
        def body_of(size):
            return {"data": "x" * (size - json_bytes({"data": ""}))}

        just_under, just_over = body_of(self.MIB), body_of(self.MIB + 1)
        assert (json_bytes(just_under), json_bytes(just_over)) == (self.MIB, self.MIB + 1)
        DbSink(sessionmaker(bind=engine)).record_step(_result(_record(db).id, response_body=just_under))
        DbSink(sessionmaker(bind=engine)).record_step(_result(_record(db).id, response_body=just_over))

        db.expire_all()
        under, over = db.query(models.StepRecord).order_by(models.StepRecord.id)
        assert under.response_body == just_under and not is_truncated(under.response_body)
        assert is_truncated(over.response_body) and over.response_body["data"].endswith("字符）")

    def test_the_assertion_columns_respect_their_column_sizes(self, db, engine):
        """断言记录的文案列是 500 字符、实际值 / 期望值列是 TEXT（65535 字节）：超了同样会让这一步
        落不了库（MySQL 严格模式下，断言打在一个大列表上就会这样）。引擎那边已经把默认文案写短，
        这里是最后一道"""
        record = _record(db)
        rows = [{"id": i, "name": f"订单{i:06d}"} for i in range(3000)]

        DbSink(sessionmaker(bind=engine)).record_step(_result(record.id, assertions=[AssertionResult(
            type="json_path_equals", rule_config={}, passed=False, actual=rows, expected=rows,
            message="字" * 800)]))

        db.expire_all()
        saved = db.query(models.AssertionRecord).one()
        assert len(saved.message) == 500 and (saved.result, saved.rule_type) == (False, "json_path_equals")
        for column in ("actual_value", "expected_value"):
            value = getattr(saved, column)
            assert len(value.encode("utf-8")) <= 65_000 and value.endswith("已截断）")
            assert value.startswith("[{'id': 0")                              # 开头还在，报告里看得到是什么

    def test_assertions_and_extraction_see_the_whole_response_before_anything_is_cut(self, db, engine, monkeypatch):
        """截断只发生在落库这一步：断言和提取面对的是完整响应。这里取的是 15 万条列表的
        最后一项——存下来的响应里早就没有这一项了"""
        record = _record(db)
        client = StubHttpClient(response={"code": 200, "data": {"list": [{"id": i} for i in range(150000)]}})
        last = "$.data.list[149999].id"
        config = _config(api_id=10, assertions=[{"type": "json_path_equals", "path": last, "expected": 149999}],
                         post_extract=[{"name": "last_id", "source": "response", "json_path": last, "sql": "", "field": ""}])
        snapshot = snapshot_of(
            case=SimpleNamespace(id=1, dag_config={"nodes": [{"id": "n1"}], "edges": []}, project_id=None),
            env=SimpleNamespace(id=2, timeout=5, node_retry_count=0, node_retry_interval=1),
            apis={10: _api()}, nodes={"n1": config})
        monkeypatch.setattr(dag_module, "build_http_client", lambda env: client)
        monkeypatch.setattr(dag_module, "build_db_client", lambda env: None)
        monkeypatch.setattr(dag_module, "login", lambda client, env: None)

        outcome = DagExecutor(snapshot, ExecutionStore(sessionmaker(bind=engine), record.id)).execute(record.id)

        assert outcome.status == "success", outcome.summary
        db.expire_all()
        saved = db.query(models.StepRecord).one()
        assert saved.status == "success" and saved.extracted_vars == {"last_id": 149999}
        assert saved.assertions[0].result is True
        assert is_truncated(saved.response_body) and len(saved.response_body["data"]["list"]) < 100000
