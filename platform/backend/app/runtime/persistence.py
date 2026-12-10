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
from ..core.json_budget import clip_text, fit_json
from ..crud.executions import prune_steps_from_first_unfinished
from ..engine.events import StepResult

logger = logging.getLogger(__name__)

SessionFactory = Callable[[], Any]

# 步骤的 JSON 字段落库时的上限（字节，按实际发给数据库的报文算）。请求体、响应体各 1 MiB，其余各 256 KiB：
# 一步加起来不到 4 MiB，低于数据库单行 / 单个报文的上限。超了只留前面一部分、在截断处留标记
# （core/json_budget.py）。断言和提取在这之前已经对完整的响应做完，不受影响；
# 被截过的步骤不能再当续跑 / 重放的上下文（engine/report_context.py、crud/executions.py 认顶层标记）。
# 线上最大的一条响应不到 20 KB，够用
STEP_FIELD_LIMITS = {"request_body": 1024 * 1024, "response_body": 1024 * 1024}
STEP_FIELD_DEFAULT_LIMIT = 256 * 1024
# 断言记录的三个文本列（和表结构一致）：message 是 VARCHAR(500)，按字符算；
# actual_value / expected_value 是 TEXT（最多 65535 字节），按字节算。断言打在一个大列表上时
# 实际值能有几 MB，不截的话这一步同样落不了库
ASSERTION_MESSAGE_MAX_CHARS = 500
ASSERTION_VALUE_MAX_BYTES = 65_000


class DbSink:
    """生产出口：一条步骤事件落 StepRecord / AssertionRecord，一个短事务。
    session_factory 每次调用给一个新会话（app.database.SessionLocal），用完即关"""

    def __init__(self, session_factory: SessionFactory):
        self._session_factory = session_factory

    def record_step(self, result: StepResult) -> None:
        with self._session_factory() as db:
            self._write_step(db, result)

    def _write_step(self, db: Any, result: StepResult) -> None:
        columns = dict(
            request_headers=result.request_headers,
            request_body=result.request_body,
            response_body=result.response_body if isinstance(result.response_body, (dict, list)) else {"text": str(result.response_body)},
            post_extract=result.post_extract,
            extracted_vars=result.extracted_vars,
            retry_history=result.retry_history,
            cipher_snapshot=result.cipher_snapshot,
        )
        step = models.StepRecord(
            execution_id=result.execution_id, node_id=result.node_id,
            api_name=result.api_name, api_path=result.api_path, api_method=result.api_method,
            # JSON 字段落库前各过一遍上限
            **{name: fit_json(value, STEP_FIELD_LIMITS.get(name, STEP_FIELD_DEFAULT_LIMIT))
               for name, value in columns.items()},
            response_status=result.response_status,
            response_time_ms=result.response_time_ms,
            retry_count=result.retry_count,
            resumed=result.resumed,
            started_at=result.started_at, ended_at=result.ended_at,
            status=result.status,
        )
        db.add(step)
        # flush 取 step.id 供断言关联（不提前提交）；步骤 + 全部断言合并为一次提交
        db.flush()
        for ar in result.assertions:
            db.add(models.AssertionRecord(
                step_id=step.id, rule_type=ar.type, rule_config=fit_json(ar.rule_config, STEP_FIELD_DEFAULT_LIMIT),
                result=ar.passed,
                # 引擎已经把默认文案写短；这里是最后一道：超宽的一样会让这一步落不了库
                actual_value=clip_text(str(ar.actual), ASSERTION_VALUE_MAX_BYTES, by_bytes=True),
                expected_value=clip_text(str(ar.expected), ASSERTION_VALUE_MAX_BYTES, by_bytes=True),
                message=clip_text(ar.message, ASSERTION_MESSAGE_MAX_CHARS),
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


class ResumingStore(ExecutionStore):
    """续跑用的出口：这一轮的第一步落库时，才清掉旧的失败步骤。

    清早了会出事：续跑没能跑起来（登录失败、开跑前出异常）时，旧的失败步骤已经没了、
    又没有新步骤顶替——报告里再找不到续跑的起点，这份报告就再也续不了。
    所以一步都没落库就结束的，旧的失败步骤一律不清：它们记下的请求 / 响应证据还在，
    记录标成失败的那几种下一次还能从原起点续跑"""

    def __init__(self, session_factory: SessionFactory, execution_id: int):
        super().__init__(session_factory, execution_id)
        self._cleared = False

    def record_step(self, result: StepResult) -> None:
        if self._cleared:
            super().record_step(result)
            return
        self._cleared = True
        with self._session_factory() as db:      # 清旧步骤和落这一步是同一个事务：不会只发生一半
            prune_steps_from_first_unfinished(db, self.execution_id)
            self._write_step(db, result)
