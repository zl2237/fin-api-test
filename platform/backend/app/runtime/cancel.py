"""取消信号的登记表（进程内）。

终止接口把记录标成 terminated 之后，在这里给还在执行主管手里的那条执行记下原因；
执行线程通过 engine/waits.py 的 Cancellation 读它：节点边界上看一眼有没有被取消，
等待（重试间隔、节点间等待）由它打断。只管「让正在跑的执行尽快停」，不认识数据库：
记录的状态由终止接口写，线程交回来的汇总靠带条件的写入（crud/executions.py 的 write_outcome）。

单进程假设：登记表只在进程内。退路（执行主管关闭）和多 worker 这种不支持的部署下
执行线程拿不到它，退回查库里的终止标志。
"""
import threading
import time
from collections.abc import Iterable

from ..engine.waits import Cancellation


class CancelRegistry:
    def __init__(self):
        # 一把锁管两件事：登记表本身，以及等在 sleep 里的人被取消时要被叫醒
        self._condition = threading.Condition()
        self._reasons: dict[int, str] = {}

    def cancel(self, execution_id: int, reason: str) -> bool:
        """给一条执行记下取消原因，叫醒正在等待的线程。返回是否第一次登记。"""
        with self._condition:
            first = execution_id not in self._reasons
            self._reasons[execution_id] = reason
            self._condition.notify_all()
        return first

    def reason(self, execution_id: int) -> str | None:
        with self._condition:
            return self._reasons.get(execution_id)

    def forget(self, execution_ids: Iterable[int]) -> None:
        """执行收尾之后摘掉，登记表不随执行次数越长越大"""
        with self._condition:
            for execution_id in execution_ids:
                self._reasons.pop(execution_id, None)

    def clear(self) -> None:
        """全部清空。执行主管整个换掉的时候用（测试里执行 id 从 1 重新开始，残留的信号会被下一条执行读到）"""
        with self._condition:
            self._reasons.clear()

    def bind(self, execution_id: int) -> Cancellation:
        """给执行线程用的读取端。"""
        registry = self
        return _Reading(registry, execution_id)

    def _wait(self, execution_id: int, seconds: float) -> bool:
        """最多等 seconds 秒；这条执行被取消时立即返回 True。
        可能被别人的取消叫醒（notify_all）：醒来再看一眼自己的，没被取消就接着等剩下的时间"""
        deadline = time.monotonic() + seconds
        with self._condition:
            while True:
                if execution_id in self._reasons:
                    return True
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self._condition.wait(left)


class _Reading(Cancellation):
    def __init__(self, registry: CancelRegistry, execution_id: int):
        self._registry = registry
        self._execution_id = execution_id

    def reason(self) -> str | None:
        return self._registry.reason(self._execution_id)

    def sleep(self, seconds: float) -> bool:
        return self._registry._wait(self._execution_id, seconds)
