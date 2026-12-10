"""一条执行的运行时编排（重构路线图批次 3c-2）：从「排队结束」到「收尾、通知」。

执行线程不再一直持有数据库会话。每个阶段各用一个短会话，用完即还：
- 排队结束、读配置快照、续跑前的取材 → 一个（续跑时旧的失败步骤不在这里清，见 ResumingStore）；
- 每一步落库 → 各一个（runtime/persistence.py 的 ExecutionStore）；
- 收尾回写、回写用例的最近执行、通知 → 一个。

引擎（engine/dag_executor.py）只做计算：读快照、经出口（ExecutionStore）落库，返回这次的结果。

提交到线程的方式不在这里：见 runtime/launch.py（执行主管）与下面的 submit_batch_execution（退路）。
"""
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime

from .. import crud, models
from ..crud.executions import (
    begin_execution,
    mark_execution_started,
    replay_snapshot_for,
    touch_case_last_exec,
    write_outcome,
)
from ..database import SessionLocal
from ..engine.dag_executor import DagExecutor, ExecutionOutcome, ResumePlan
from ..engine.orchestration import compute_structure_fingerprint
from ..engine.topo import topo_order
from ..engine.waits import Cancellation
from ..services.notifier import send_notify
from .persistence import ExecutionStore, ResumingStore
from .snapshot import ExecutionSnapshot, load_execution_snapshot

logger = logging.getLogger(__name__)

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
    # 断点续跑：{"start_node": 从哪个节点起, "context_seed": 前缀步骤的上下文,
    # "suppress_notify": True}（见 services/replay_service）
    resume: dict | None = None


@dataclass(frozen=True)
class _PreparedResume:
    """开跑前定好的续跑准备。全新执行两样都是「无」"""
    plan: ResumePlan | None          # 引擎照着跑的计划
    replace_old_steps: bool          # 这一轮的步骤会顶替旧的失败步骤（起点在编排里才是）


def _prepare_resume(db, execution_id: int, start_node, dag_config) -> _PreparedResume:
    """续跑的准备：定下从第几个节点起、起点有没有可重放的响应快照。
    旧失败步骤的清理不在这里做——它和这一轮的第一步在同一个事务里落库（见 ResumingStore）。

    起点节点已不在编排里（结构变更被入口拦下后的防御）：按新编排从头跑。"""
    if not start_node:
        return _PreparedResume(None, False)
    order, _ = topo_order(dag_config or {"nodes": [], "edges": []})
    if start_node not in order:
        logger.info("[断点续跑] 起点节点 %s 不在编排中，改为全量执行", start_node)
        return _PreparedResume(ResumePlan(start_index=0, replay=None), False)
    replay = replay_snapshot_for(db, execution_id, start_node)     # 请求层成功过就不再重发
    return _PreparedResume(ResumePlan(start_index=order.index(start_node), replay=replay), True)


def _missing_reason(db, case_id: int, env_id: int | None) -> str:
    """开跑前发现用例或环境没了：原因写进记录"""
    if not crud.get_testcase(db, case_id):
        return f"用例不存在: {case_id}"
    return f"环境不存在: {env_id}" if env_id else "用例未绑定执行环境"


def _failed(db, execution_id: int, reason: str, *, before_start: bool) -> None:
    """没能跑起来的收尾：记录标成失败、写明原因，带上原有摘要；回写用例的最近执行。
    写法是带条件的 UPDATE（只改仍未结束的行），不会盖掉别人先写的终态"""
    record = db.get(models.ExecutionRecord, execution_id)
    summary = {**(record.summary or {}), "error": reason} if record is not None else {"error": reason}
    if before_start:
        summary.update(total=0, passed=0, failed=1)
    write_outcome(db, execution_id, "failed", summary, datetime.now())
    if record is not None:
        touch_case_last_exec(db, record)


def _finish(db, execution_id: int, outcome: ExecutionOutcome, *, snapshot, suppress_notify: bool,
            keep_summary: bool = False) -> None:
    """收尾：结果写回记录（带条件：只在记录仍未结束时写），回写用例的最近执行，发通知。

    keep_summary：在原摘要上叠加这次的结果，不整个换掉。开跑前就出异常的那条路要用——
    被打断的报告靠摘要里「没跑的节点」找续跑起点，换掉之后这份报告就再也续不了"""
    record = db.get(models.ExecutionRecord, execution_id)
    if record is None:
        return                              # 记录在执行期间被删了：没有谁会被覆盖
    summary = {**(record.summary or {}), **outcome.summary} if keep_summary else outcome.summary
    # 没有取消信号时（退路、信号没送到），引擎只从库里看到「已终止」，原因是它自己的「手动终止」；
    # 终止接口已经写了一句更具体的（谁终止的），保留那一句
    if outcome.status == "terminated" and (record.summary or {}).get("error"):
        summary["error"] = record.summary["error"]
    write_outcome(db, execution_id, outcome.status, summary, outcome.ended_at)
    db.expire(record)                                          # 手里这份可能是写入前的旧对象：作废它
    record = db.get(models.ExecutionRecord, execution_id)      # 读回收尾之后的状态（可能是别人先写的终态）
    if record is None:
        return                                                 # 记录刚被删了：没有谁会被回写、被通知
    touch_case_last_exec(db, record)
    # 方案成员不逐条通知（plan_executor 收尾发一条方案聚合通知）；续跑、数据驱动批量执行由调用方
    # 说明要不要逐条通知
    if snapshot is None or record.plan_id or suppress_notify:
        return
    send_notify(db, snapshot.env, snapshot.case, record)


def run_execution_background(execution_id: int, case_id: int, env_id: int | None,
                             dataset_row: dict | None = None, resume: dict | None = None,
                             cancellation: Cancellation | None = None) -> None:
    """在后台线程中执行用例。
    execution_id 对应的 ExecutionRecord 已由调用方创建（排队中，或旧做法下的 running）。
    dataset_row：数据集行数据（{"nodes": {...}}，节点入参配置源）。
    resume：断点续跑的起点与前缀步骤的上下文（见 ExecutionSpec）；
    cancellation：取消信号的读取端，由执行主管注入。

    用例或环境已经不在了：记录当场标成失败——此前直接返回，记录永远停在「执行中」。
    任何一步出异常都把记录标成失败，不让它停在「执行中」。"""
    resume = resume or {}
    snapshot: ExecutionSnapshot | None = None
    keep_summary = False
    try:
        with SessionLocal() as db:          # 短会话：排队结束、读快照、续跑前的取材
            if not begin_execution(db, execution_id):
                return                      # 排队期间被终止 / 中断，或记录已不存在
            # 配置快照：开跑前把用例、节点配置、接口定义、环境读成一份不再变化的数据，
            # 执行全程只读它——执行途中改接口定义、环境配置，不再影响后面的节点（审计 REL-12）
            snapshot = load_execution_snapshot(db, case_id, env_id)
            if snapshot is None:
                _failed(db, execution_id, _missing_reason(db, case_id, env_id), before_start=True)
                return
            # 真正开始的这一刻才计耗时；指纹从开跑起就在记录上
            mark_execution_started(db, execution_id,
                                   compute_structure_fingerprint(snapshot.case.dag_config, snapshot.node_bindings()))
            prepared = _prepare_resume(db, execution_id, resume.get("start_node"), snapshot.case.dag_config)
        store: ExecutionStore = ExecutionStore(SessionLocal, execution_id)
        if prepared.replace_old_steps:
            store = ResumingStore(SessionLocal, execution_id)    # 旧的失败步骤和这一轮的第一步一起落库
        outcome = DagExecutor(snapshot, store, dataset_row=dataset_row, resume=prepared.plan,
                              context_seed=resume.get("context_seed"),
                              cancellation=cancellation).execute(execution_id)
    except Exception as e:
        # 兜底：引擎自己有兜底，走到这里多半是开跑前（读快照、续跑准备）出了问题。
        # 不打堆栈：异常原文里可能带业务库的 SQL 和参数，只记类型和截短的原因
        logger.warning("[执行收尾] 执行 #%s 开跑前出异常，已标成失败：%s: %s",
                       execution_id, type(e).__name__, str(e)[:300])
        outcome = ExecutionOutcome(status="failed", summary={"error": str(e)}, ended_at=datetime.now())
        keep_summary = True                 # 原摘要（没跑的节点）要留着：报告还得能续跑
    try:
        with SessionLocal() as db:          # 短会话：收尾
            _finish(db, execution_id, outcome, snapshot=snapshot,
                    suppress_notify=bool(resume.get("suppress_notify")), keep_summary=keep_summary)
    except Exception as e:
        # 连库都连不上时记录只能停在「执行中」，下次启动对账会把它收尾成已中断
        logger.warning("[执行收尾] 执行 #%s 收尾失败（记录可能停在执行中，下次启动对账会收尾）：%s: %s",
                       execution_id, type(e).__name__, str(e)[:300])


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
