"""执行的提交入口（重构路线图批次 3）。

执行主管开着（EXECUTION_SUPERVISOR，默认开）：记录先以「排队中」落库，交给进程内唯一的
有界线程池与等待队列（supervisor.py）；排到线程、真正开跑的那一刻才变成「执行中」。
队列放不下时抛 QueueFull（429）。

关着：退回旧做法——每批一个线程池，记录一建就是「执行中」。只在主管本身出问题时当退路。
"""
import logging
import threading
from datetime import datetime

from ..core.settings import settings
from ..models import ExecutionRecord
from .execution import DEFAULT_CONCURRENCY, ExecutionSpec
# 调用时才取 execution 里的函数：测试可以替换（runtime/execution.py 管一条执行从开跑到收尾）
from . import execution
from .cancel import CancelRegistry
from .supervisor import ExecutionSupervisor, QueueFull

logger = logging.getLogger(__name__)

_supervisor: ExecutionSupervisor | None = None
_lock = threading.Lock()
# 取消信号的登记表：终止接口往里记，执行线程（经 engine/waits）读
_cancels = CancelRegistry()


def _run_spec(spec: ExecutionSpec) -> None:
    """执行主管起线程后跑的那一条：把取消信号的读取端交给执行线程。
    收尾后从登记表摘掉这件事不在这里做——见 settle。"""
    cancellation = _cancels.bind(spec.execution_id)
    execution.run_execution_background(spec.execution_id, spec.case_id, spec.env_id, spec.dataset_row,
                                       spec.resume, cancellation)


def settle(execution_id: int) -> None:
    """一条执行在主管那里彻底结束了（摘牌之后）：摘掉它的取消信号。
    由主管在摘牌的同一个临界区里调用——摘牌之前登记的信号，事后都有机会被摘掉；
    先摘信号、后摘牌的话，中间那一瞬间登记的信号就没人摘了。"""
    _cancels.forget((execution_id,))


def cancel_executions(reasons: dict[int, str]) -> list[int]:
    """终止接口用：给还在执行主管手里的执行发取消信号，返回其中的 id。

    「在不在主管手里」和「登记」在主管的锁里一起完成，和「执行结束、摘牌、摘信号」互斥。
    不在主管手里的（已从队列里摘掉、或早已跑完）不用发——发了也没人读，登记表还会一直留着。
    主管关着时没有信号通道：执行线程退回查库里的终止标志。"""
    if not settings.execution_supervisor or not reasons:
        return []

    def register(execution_ids: list[int]) -> None:
        for execution_id in execution_ids:
            _cancels.cancel(execution_id, reasons[execution_id])

    return get_supervisor().signal_in_flight(list(reasons), register)


def _mark_unstartable(spec: ExecutionSpec, error: BaseException) -> None:
    """线程起不来的那条执行：记录还是「排队中」，却不会有线程去收尾它，当场标成失败。"""
    from ..crud.executions import touch_case_last_exec

    db = execution.SessionLocal()     # 按名取：测试把它指到内存库
    try:
        record = db.get(ExecutionRecord, spec.execution_id)
        if record and record.status in ("queued", "running"):
            record.status = "failed"
            record.ended_at = datetime.now()
            record.summary = {**(record.summary or {}), "error": f"执行未能启动：{error}"}
            db.commit()
            touch_case_last_exec(db, record)
    except Exception:
        logger.exception("执行 #%s 未能启动，收尾也失败了", spec.execution_id)
    finally:
        db.close()


def get_supervisor() -> ExecutionSupervisor:
    """进程内唯一的一个，第一次用到时按配置建。

    首次创建加锁：两个请求同时第一次用到时各建一个的话，后写的那个留下、另一个被丢在一边——
    它接下的执行不计入并发上限，停机时也等不到。"""
    global _supervisor
    if _supervisor is None:
        with _lock:
            if _supervisor is None:
                _supervisor = ExecutionSupervisor(
                    max_workers=settings.max_concurrent_executions,
                    max_queue=settings.max_execution_queue,
                    # 调用时才取 execution 里的函数：测试可以替换
                    run=_run_spec,
                    failed=_mark_unstartable,
                    settled=settle,
                )
    return _supervisor


def reset_supervisor() -> None:
    """丢掉当前这一个，下次用到时重建，登记表里残留的取消信号一并清掉。给测试用：
    主管停机之后不再接单；测试里执行 id 从 1 重新开始，残留的信号会被下一条执行读到。"""
    global _supervisor
    with _lock:
        _supervisor = None
    _cancels.clear()


def discard_queued(execution_ids) -> None:
    """排队期间被终止的执行：从等待队列里摘掉，名额立刻还给后面的提交（主管关着时没有队列）"""
    if settings.execution_supervisor:
        get_supervisor().discard(execution_ids)


def submit_batch_execution(specs: list[ExecutionSpec], concurrency: int = DEFAULT_CONCURRENCY) -> None:
    """提交一批并行执行（非阻塞）。specs 为空则什么都不做。

    执行主管开着：入队；队列放不下抛 QueueFull（此时一条都没入队，记录仍是「排队中」，
    由调用方收尾）。每批的 concurrency 是这一批自己的并发上限。
    关着：旧做法，提交中途失败抛 LaunchSubmitError。"""
    if not specs:
        return
    if settings.execution_supervisor:
        get_supervisor().submit(specs, concurrency)
        return
    execution.submit_batch_execution(specs, concurrency=concurrency)


def ensure_capacity(count: int, concurrency: int) -> None:
    """执行队列放得下 count 条（这一批的并发上限 concurrency）才继续；放不下抛 QueueFull（→ 429），
    回滚由调用方做。

    在记录已经建好、还没提交的时候调用：被拒的请求一条记录都不留——否则会留下一串
    永远不会执行的「排队中」，还把用例的保存拦住。按这一批真正的并发上限问：
    并发是 1 的批次只占得到 1 个线程，其余都要进队列。"""
    if not settings.execution_supervisor:
        return
    supervisor = get_supervisor()
    if not supervisor.has_room_for(count, concurrency):
        raise QueueFull(supervisor.rejection_reason(count, concurrency))
