"""执行主管：进程内唯一的执行线程与等待队列（重构路线图批次 3）。

此前每一批执行各自新建一个线程池，批与批之间互不知情，线程总数没有上限（审计 REL-02）；
记录在提交那一刻就写成「执行中」，排队等待的时间也显示成执行中。

- 提交即入队：按提交的先后顺序排，先到先跑
- 整个进程同时在跑的执行不超过 max_workers；等待中的执行最多 max_queue 条，
  放不下时 submit 抛 QueueFull——什么都不入队。调用方在建记录之前可以先问 has_room_for。
  一批放得下多少 = 这一批能立刻开跑的（不超过它自己的并发上限）+ max_queue；超过的批次等别人结束
  也没用，被拒的原因里会直接说
- 每一批保留自己的并发上限：同一批里同时在跑的不超过它（concurrency=1 即串行）
- 排队期间被终止的执行由调用方 discard 掉：名额立刻还给后面的提交，不用等轮到它
- 停机：stop() 之后不再接单；shutdown() 把还没开跑的立刻交出去标成 interrupted，
  在途的最多等 grace_seconds 秒，到点仍未结束的也交出去标成 interrupted

本模块只管「谁在什么时候跑」，不认识数据库：真正执行一条 spec 的是 run（收到整个 spec，
续跑的起点、取消信号这些随 spec 走），线程起不了一条执行时通知 failed，一条执行在主管这里
彻底结束时通知 settled——给还在手里的执行发信号走 signal_in_flight，把一批执行标成 interrupted
的是调用方传进来的回调。

每个执行一个守护线程：进程退出不会被还没跑完的执行拖住（ThreadPoolExecutor 的工作线程
不是守护线程，解释器退出时会等它们跑完）。
"""
import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from typing import Any

from ..core.errors import AppError

logger = logging.getLogger(__name__)


class QueueFull(AppError):
    """等待队列放不下这次提交。响应 429。"""

    status_code = 429
    code = "queue_full"


def _spawn(name: str, target, args: tuple) -> None:
    """起一个守护线程（单独成函数：测试可以把它换成「起不了线程」）"""
    threading.Thread(target=target, args=args, name=name, daemon=True).start()


class _Batch:
    """一次提交：这批里同时在跑的不超过 limit"""

    __slots__ = ("specs", "limit", "running")

    def __init__(self, specs: Iterable[Any], limit: int):
        self.specs = deque(specs)
        self.limit = max(1, limit)
        self.running = 0


class ExecutionSupervisor:
    def __init__(self, *, max_workers: int, max_queue: int,
                 run: Callable[..., None], failed: Callable[[Any, BaseException], None] | None = None,
                 settled: Callable[[int], None] | None = None):
        if max_workers < 1 or max_queue < 0:
            raise ValueError("max_workers 须 ≥ 1，max_queue 须 ≥ 0")
        self._max_workers = max_workers
        self._max_queue = max_queue
        self._run = run
        self._failed = failed
        self._settled = settled
        self._lock = threading.Lock()
        self._idle = threading.Condition(self._lock)   # 在途数变化时通知等它的人
        self._batches: deque[_Batch] = deque()         # 按提交顺序
        self._running_ids: set[int] = set()            # 在途登记表：正在跑的执行 id
        self._queued = 0
        self._stopped = False

    # ---------- 查询 ----------
    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"queued": self._queued, "running": len(self._running_ids),
                    "max_workers": self._max_workers, "max_queue": self._max_queue}

    def in_flight_ids(self) -> set[int]:
        """正在跑和还在排队的执行 id"""
        with self._lock:
            return self._in_flight_locked()

    def _in_flight_locked(self) -> set[int]:
        """（调用方持锁）正在跑和还在排队的执行 id"""
        queued = {spec.execution_id for batch in self._batches for spec in batch.specs}
        return queued | set(self._running_ids)

    def signal_in_flight(self, execution_ids: Iterable[int], register: Callable[[list[int]], None]) -> list[int]:
        """给还在主管手里的执行发信号（终止接口用）：只对还在排队、在跑的 id 调 register，返回这些 id。

        「在不在手里」的判断和登记在同一个临界区里完成，和「执行结束、摘牌」（_done）互斥：
        分开做的话，线程刚收尾、还没摘牌的那一瞬间登记的信号，事后没人摘。"""
        with self._lock:
            in_flight = self._in_flight_locked()
            live = [execution_id for execution_id in execution_ids if execution_id in in_flight]
            if live:
                register(live)
        return live

    def has_room_for(self, count: int, concurrency: int) -> bool:
        """这一批（count 条、并发上限 concurrency）现在提交，队列放得下吗。
        调用方在建记录之前先问一句；判定和 submit 是同一套规则，真正的提交时还会再查一次"""
        with self._lock:
            return not self._stopped and self._waiting_after_locked(count, concurrency) <= self._max_queue

    def rejection_reason(self, count: int | None = None, concurrency: int = 1) -> str:
        """刚才（或即将）被拒的原因，给用户看的一句话。带上这一批的条数与并发上限时，
        分得清「这一批本身放不下」和「队列被别人占满」"""
        with self._lock:
            return self._rejection(count, concurrency)

    def _waiting_after_locked(self, count: int, concurrency: int) -> int:
        """现在提交 count 条之后，还在等待的条数（调用方持锁）"""
        starts_in_queue, starts_now = self._admission_locked(count, concurrency)
        return self._queued - starts_in_queue + count - starts_now

    def _admission_locked(self, count: int, concurrency: int) -> tuple[int, int]:
        """现在提交 count 条：（已经在排队的里能立刻开跑几条，这一批能立刻开跑几条）。调用方持锁。

        先到先跑：排在前面的批次先占线程位置；轮到这一批时还剩几个位置，它最多开跑几条，
        且不超过它自己的并发上限。和 _pump_locked 是同一套规则，只算不动"""
        free = max(0, self._max_workers - len(self._running_ids))
        starts_in_queue = 0
        for batch in self._batches:
            starting = min(len(batch.specs), batch.limit - batch.running, free)
            starts_in_queue += starting
            free -= starting
        return starts_in_queue, min(count, max(1, concurrency), free)

    def _rejection(self, count: int | None = None, concurrency: int = 1) -> str:
        """（调用方持锁）放不下有两种，对用户的意思完全不同：这一批自己就超过上限——等别人结束
        也没用，得调大并发或分批；队列被占满——等一会儿再试。分不清的话，健康检查里明明
        排队 0、在跑 0，提示却是「队列已满，请等正在执行的用例结束」"""
        if self._stopped:
            return "服务正在停止，不再接受新的执行，请稍后重试"
        if count is not None:
            # 主管完全空闲时这一批能立刻开跑几条：受它自己的并发上限约束
            starts_now = min(count, max(1, concurrency), self._max_workers)
            if count - starts_now > self._max_queue:
                return (f"这一批 {count} 条超过单批上限（同时开跑 {starts_now} 条 + 排队 {self._max_queue} 条，"
                        f"共 {starts_now + self._max_queue} 条），请调大并发数或分批执行")
        return (f"执行队列已满（等待中 {self._queued} 条，上限 {self._max_queue} 条），"
                "请等正在执行或排队的用例结束后再试")

    # ---------- 提交 ----------
    def submit(self, specs: list, concurrency: int = 1) -> int:
        """把一批执行入队（非阻塞），返回入队条数。放不下抛 QueueFull：这一批一条都不入队。

        队列上限只算「开跑之后还在等待的」条数：有空闲线程时，能立刻开跑的不占队列
        （这一批最多开跑到它自己的并发上限）。判定和 has_room_for 是同一个算法，
        和入队在同一个临界区里完成，判定之后不会被别的提交插队。"""
        if not specs:
            return 0
        startable: list[tuple[_Batch, Any]] = []
        reason: str | None = None
        with self._lock:
            accepted = (not self._stopped
                        and self._waiting_after_locked(len(specs), concurrency) <= self._max_queue)
            can_start = self._admission_locked(len(specs), concurrency)[1] if accepted else 0
            if not accepted:
                reason = self._rejection(len(specs), concurrency)
            # 先给已经在排队的腾位置（这一批被拒时，腾出的位置照常开跑），再把这一批登记进去
            startable = self._pump_locked()
            if accepted:
                batch = _Batch([], concurrency)
                for spec in specs[:can_start]:
                    batch.running += 1
                    self._running_ids.add(spec.execution_id)
                    startable.append((batch, spec))
                batch.specs.extend(specs[can_start:])
                self._queued += len(specs) - can_start
                self._batches.append(batch)
        # 起线程放在锁外：起不来时要回滚计数、通知等它的人，这些都要拿同一把锁
        for batch, spec in startable:
            self._start_thread(batch, spec)
        if reason is not None:
            raise QueueFull(reason)
        return len(specs)

    def _pump(self) -> None:
        """把能开跑的执行交给线程"""
        with self._lock:
            startable = self._pump_locked()
        for batch, spec in startable:
            self._start_thread(batch, spec)

    def _pump_locked(self) -> list[tuple[_Batch, Any]]:
        """按批次提交的先后顺序，每批不超过自己的并发上限，总数不超过线程上限。
        返回可以开跑的（计数已更新）；起线程由调用方在锁外做"""
        startable = []
        for batch in self._batches:
            while batch.specs and batch.running < batch.limit and len(self._running_ids) < self._max_workers:
                spec = batch.specs.popleft()
                batch.running += 1
                self._queued -= 1
                self._running_ids.add(spec.execution_id)
                startable.append((batch, spec))
        return startable

    def _start_thread(self, batch: _Batch, spec: Any) -> None:
        """起线程跑一条执行。线程起不来（系统线程耗尽）时这条当场收尾，不占着并发名额"""
        try:
            _spawn(f"exec-{spec.execution_id}", self._run_one, (batch, spec))
        except Exception as e:
            logger.error("执行 #%s 起不了线程: %s", spec.execution_id, e)
            self._done(batch, spec.execution_id)
            if self._failed is not None:
                try:
                    self._failed(spec, e)
                except Exception:
                    # 回调自己出错不能把这一批剩下的执行带走：它们已经登记为在跑，没人给它们起线程的话名额到重启才回来
                    logger.exception("执行 #%s 未能启动，收尾回调也出错了", spec.execution_id)
            self._pump()

    def _run_one(self, batch: _Batch, spec: Any) -> None:
        try:
            self._run(spec)
        except Exception:
            # run 自己有兜底（把记录标成失败）；走到这里说明兜底也失败了，至少留一行日志
            logger.exception("执行 #%s 的后台线程异常退出", spec.execution_id)
        finally:
            self._done(batch, spec.execution_id)
            self._pump()

    def _done(self, batch: _Batch, execution_id: int) -> None:
        with self._lock:
            batch.running -= 1
            self._running_ids.discard(execution_id)
            self._drop_finished_locked()
            # 摘牌之后才告诉调用方「这条执行在主管这里彻底结束了」（它借此摘掉这条执行的取消信号）：
            # 和 signal_in_flight 在同一个临界区里——先摘信号、后摘牌的话，中间那一瞬间登记的信号就没人摘了
            if self._settled is not None:
                try:
                    self._settled(execution_id)
                except Exception:
                    logger.exception("执行 #%s 结束后的回调出错了", execution_id)
            self._idle.notify_all()

    def _drop_finished_locked(self) -> None:
        """摘掉既不排队也没有在跑的批次（调用方持锁）"""
        self._batches = deque(batch for batch in self._batches if batch.specs or batch.running > 0)

    def discard(self, execution_ids: Iterable[int]) -> int:
        """把还在排队的执行从队列里摘掉，返回摘掉的条数；在跑的与不在队列里的不受影响。

        排队期间被终止的记录不必再占名额：等轮到它、起了线程、发现已终止才释放的话，
        同一批里在跑的那条不结束（串行批次正是这样），这些名额就一直被占着，新的执行全是 429。"""
        ids = set(execution_ids)
        removed = 0
        with self._lock:
            for batch in self._batches:
                gone = sum(1 for spec in batch.specs if spec.execution_id in ids)
                if not gone:
                    continue
                batch.specs = deque(spec for spec in batch.specs if spec.execution_id not in ids)
                removed += gone
            if removed:
                self._queued -= removed
                self._idle.notify_all()
            self._drop_finished_locked()
        return removed

    # ---------- 停机 ----------
    def stop(self) -> None:
        """不再接受新的执行"""
        with self._lock:
            self._stopped = True

    def shutdown(self, *, grace_seconds: float, interrupt: Callable[[list[int], str], None]) -> dict[str, Any]:
        """优雅停机。返回 {"queued": 还没开跑就被中断的条数, "running": 等满宽限期仍未结束的条数}。

        还在排队的等不到线程了，立刻交出去标成 interrupted；正在跑的最多等 grace_seconds 秒。"""
        self.stop()
        with self._lock:
            waiting = [spec.execution_id for batch in self._batches for spec in batch.specs]
            for batch in self._batches:
                batch.specs.clear()
            self._queued = 0
        if waiting:
            interrupt(waiting, "queued")
        with self._idle:
            deadline = time.monotonic() + grace_seconds
            while self._running_ids:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self._idle.wait(left)
            still_running = sorted(self._running_ids)
        if still_running:
            interrupt(still_running, "running")
        return {"queued": len(waiting), "running": len(still_running)}
