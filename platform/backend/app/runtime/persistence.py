"""执行引擎与数据库之间的出口（重构路线图批次 3c-2）。

引擎不认识 Session（见 engine/events.py 的 ExecutionIO）：它要落步骤、看库里的终止标志、
取上传文件的记录，都经这里的对象。每个动作各开一个短会话、用完即还——执行线程从开跑到收尾
不再一直占着一个会话。此前一条执行从头到尾带着同一个会话：长用例的连接一直被占着；
MySQL 的可重复读下，一直开着的事务还让别人提交的终止标志看不见（3a 里收尾被改成
带条件的 UPDATE，就是在绕这个问题）。
"""
import logging
from types import SimpleNamespace
from typing import Any, Callable

from .. import models
from ..engine.events import StepResult

logger = logging.getLogger(__name__)

SessionFactory = Callable[[], Any]


class DbSink:
    """生产 sink：一条步骤事件落 StepRecord / AssertionRecord，一个短事务。
    session_factory 每次调用给一个新会话（app.database.SessionLocal），用完即关"""

    def __init__(self, session_factory: SessionFactory):
        self._session_factory = session_factory

    def record_step(self, result: StepResult) -> None:
        with self._session_factory() as db:
            step = models.StepRecord(
                execution_id=result.execution_id, node_id=result.node_id,
                api_name=result.api_name, api_path=result.api_path, api_method=result.api_method,
                request_headers=result.request_headers, request_body=result.request_body,
                response_status=result.response_status,
                response_body=result.response_body if isinstance(result.response_body, (dict, list)) else {"text": str(result.response_body)},
                response_time_ms=result.response_time_ms,
                retry_count=result.retry_count,
                retry_history=result.retry_history,
                resumed=result.resumed,
                cipher_snapshot=result.cipher_snapshot,
                started_at=result.started_at, ended_at=result.ended_at,
                status=result.status,
                post_extract=result.post_extract,
                extracted_vars=result.extracted_vars,
            )
            db.add(step)
            # flush 取 step.id 供断言关联（不提前提交）；步骤 + 全部断言合并为一次提交
            db.flush()
            for ar in result.assertions:
                db.add(models.AssertionRecord(
                    step_id=step.id, rule_type=ar.type, rule_config=ar.rule_config,
                    result=ar.passed, actual_value=str(ar.actual),
                    expected_value=str(ar.expected), message=ar.message,
                ))
            db.commit()


class ExecutionStore(DbSink):
    """一条执行在运行时的落库出口：步骤落库（同 DbSink）、库里的终止标志、上传文件的记录。

    终止标志每次新开会话读：它是别的会话（终止接口、运维）提交的，沿用旧会话的话在
    MySQL 的可重复读下看不到"""

    def __init__(self, session_factory: SessionFactory, execution_id: int):
        super().__init__(session_factory)
        self.execution_id = execution_id

    def terminated_in_db(self) -> bool:
        with self._session_factory() as db:
            status = (db.query(models.ExecutionRecord.status)
                      .filter(models.ExecutionRecord.id == self.execution_id).scalar())
        return bool(status == "terminated")

    def upload_record(self, file_id: int) -> Any:
        """文件中心的一条记录（name / storage_path / content_type），和会话脱开；文件不存在 → None"""
        with self._session_factory() as db:
            row = db.query(models.TestFile).filter(models.TestFile.id == file_id).first()
            if row is None:
                return None
            return SimpleNamespace(name=row.name, storage_path=row.storage_path, content_type=row.content_type)
