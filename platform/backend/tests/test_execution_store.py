"""执行引擎与数据库之间的出口（runtime/persistence.py）：落步骤、看库里的终止标志、取上传文件的记录，
各开各的短会话、用完即还。真 SQLite（开外键约束）。

引擎不认识 Session（engine/events.py 的 ExecutionIO），这里是它唯一碰数据库的方式——
所以这个出口本身要在真库上验，不能只靠替身。
"""
from datetime import datetime

import pytest
from sqlalchemy.orm import sessionmaker

from app import models
from app.engine import dag_executor as dag_module
from app.engine.dag_executor import DagExecutor
from app.engine.events import AssertionResult, StepResult
from app.runtime.persistence import DbSink, ExecutionStore, ResumingStore
from app.runtime.snapshot import load_execution_snapshot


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
