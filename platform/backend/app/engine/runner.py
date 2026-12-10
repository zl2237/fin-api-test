"""执行入口：从数据库加载用例与环境，驱动 DAG 执行。

提交到线程的方式不在这里：见 runtime/launch.py（执行主管）与下面的 submit_batch_execution（退路）。
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime

from .. import crud, models
from ..database import SessionLocal
from ..runtime.snapshot import load_execution_snapshot
from .dag_executor import DagExecutor
from .waits import Cancellation

# 批量执行默认并发数：用户未指定时的并发上限
DEFAULT_CONCURRENCY = 4


@dataclass
class ExecutionSpec:
    """单条执行的提交规格：record 已建好（排队中，或旧做法下的执行中），executor 按此执行。
    env_id 为用例绑定环境。"""

    execution_id: int
    case_id: int
    env_id: int | None = None
    # 数据集行数据 {"nodes": {...}}——各节点入参配置源（四来源参数模型）
    dataset_row: dict | None = None
    # 断点续跑：{"start_node": 从哪个节点起, "context_seed": 前缀步骤的上下文}（见 services/replay_service）
    resume: dict | None = None


def begin_execution(record: models.ExecutionRecord, db) -> bool:
    """排队结束、真正开跑：queued → running，立即提交（列表页马上从「排队中」变成「执行中」）。
    返回这条执行要不要继续：排队期间被终止的记录不再执行。
    执行主管关着时记录一建就是 running，照常执行。

    写成带条件的 UPDATE（只改仍在排队中的行），并按实际改了几行来定：工作线程读到记录之后、
    落「执行中」之前，终止接口 / 停机可能已经先写了终态——无条件写入会把它顶掉，
    接口回了「已终止」、执行却照常跑完。"""
    if record.status != "queued":
        return record.status == "running"
    changed = (db.query(models.ExecutionRecord)
               .filter(models.ExecutionRecord.id == record.id,
                       models.ExecutionRecord.status == "queued")
               .update({"status": "running", "started_at": datetime.now()}, synchronize_session=False))
    if not changed:
        db.rollback()      # 排队期间已被终止 / 中断：不动别人写的终态
        db.refresh(record)
        return False
    db.commit()
    db.refresh(record)
    return True


def run_execution_background(execution_id: int, case_id: int, env_id: int | None,
                             dataset_row: dict | None = None, resume: dict | None = None,
                             cancellation: Cancellation | None = None) -> None:
    """在后台线程中执行用例，使用独立的数据库会话。
    execution_id 对应的 ExecutionRecord 已由调用方创建（排队中，或旧做法下的 running）。
    dataset_row：数据集行数据（{"nodes": {...}}，节点入参配置源）。
    resume：断点续跑的起点与前缀步骤的上下文（DagExecutor 的 start_node / context_seed）；
    cancellation：取消信号的读取端，由执行主管注入。

    用例或环境已经不在了：记录当场标成失败——此前直接返回，记录永远停在「执行中」。"""
    db = SessionLocal()
    try:
        case = crud.get_testcase(db, case_id)
        # 加载已有的 record 并传入 DagExecutor，避免重复创建
        record = db.query(models.ExecutionRecord).filter(models.ExecutionRecord.id == execution_id).first()
        if not record:
            return  # record 已被删除，放弃执行
        if not begin_execution(record, db):
            return
        if not case:
            # 用例不存在，标记执行失败
            record.status = "failed"
            record.ended_at = datetime.now()
            record.summary = {"total": 0, "passed": 0, "failed": 1, "error": f"用例不存在: {case_id}"}
            db.commit()
            return
        # 普通用例：按用例绑定环境执行（launcher 已校验；此处兜底拦截脏数据）
        env = crud.get_environment(db, env_id) if env_id else None
        if not env:
            record.status = "failed"
            record.ended_at = datetime.now()
            reason = f"环境不存在: {env_id}" if env_id else "用例未绑定执行环境"
            record.summary = {**(record.summary or {}), "total": 0, "passed": 0, "failed": 1, "error": reason}
            db.commit()
            from ..crud.executions import touch_case_last_exec
            touch_case_last_exec(db, record)
            return
        # 配置快照：开跑前把用例、节点配置、接口定义、环境读成一份不再变化的数据，
        # 执行全程只读它——执行途中改接口定义、环境配置，不再影响后面的节点（审计 REL-12）
        snapshot = load_execution_snapshot(db, case_id, env_id)
        if snapshot is None:      # 上面刚查到过用例和环境（同一个会话，对象还在），走不到；真没了就交给兜底收尾
            raise LookupError(f"用例或执行环境在开跑前被删除（用例 #{case_id}，环境 #{env_id}）")
        DagExecutor(snapshot, db, execution_record=record, dataset_row=dataset_row,
                    cancellation=cancellation, **(resume or {})).execute()
    except Exception as e:
        # 兜底：任何异常都标记执行失败，避免 record 永远停在 running
        try:
            rec = db.query(models.ExecutionRecord).filter(models.ExecutionRecord.id == execution_id).first()
            if rec and rec.status in ("running", "queued"):
                rec.status = "failed"
                rec.ended_at = datetime.now()
                rec.summary = {**(rec.summary or {}), "error": str(e)}
                db.commit()
                from ..crud.executions import touch_case_last_exec
                touch_case_last_exec(db, rec)
        except Exception:
            pass
    finally:
        db.close()


class LaunchSubmitError(RuntimeError):
    """提交线程池失败（典型原因：系统线程耗尽，起不了新线程）。

    submitted 是失败前已成功提交的条数。这些执行有线程在跑、会自行收尾，
    调用方只能处理它们之后的记录（见 services/execution_launcher.fail_unlaunched_records）。
    失败的那一次按「未提交」算——保守处理：它即使已经入队并在执行，状态也会被
    执行线程在结束时覆盖。
    """

    def __init__(self, cause: BaseException, submitted: int):
        super().__init__(str(cause))
        self.submitted = submitted


def submit_batch_execution(specs: list[ExecutionSpec],
                           concurrency: int = DEFAULT_CONCURRENCY) -> None:
    """旧做法（执行主管关闭时的退路）：每批一个线程池，非阻塞。specs 为空则什么都不做。

    每条 spec 独立 submit 到批次专用线程池（max_workers=concurrency）：
    concurrency=1 时逐个串行（一个结束再下一个），>1 并行。环境为每 spec
    自带（用例严格绑定），批次可混环境；同环境并发下的登录互踢由
    EnvTokenCache 共享 token 方案消除（见 services/token_cache.py）。

    提交可能进行到一半失败（起不了新线程）：此时抛 LaunchSubmitError，带上已提交条数。
    已入队的任务照常执行完。
    """
    if not specs:
        return
    pool = ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix=f"case-c{concurrency}")
    submitted = 0
    try:
        for spec in specs:
            pool.submit(run_execution_background, spec.execution_id, spec.case_id, spec.env_id,
                        spec.dataset_row, spec.resume)
            submitted += 1
    except Exception as e:
        raise LaunchSubmitError(e, submitted) from e
    finally:
        # 提交完（或中途失败）即关闭：已入队的任务继续执行完
        pool.shutdown(wait=False)
