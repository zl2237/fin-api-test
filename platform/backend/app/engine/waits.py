"""执行线程里的「停」：取消信号，以及能被打断的等待（重构路线图批次 3b）。

此前终止只靠库里的标志：执行线程在每个节点开跑前查一次库，节点跑着的时候（请求超时后的
重试、数据库断言的重试、节点间等待）无从知晓——用户点了终止，还得等这些重试和等待走完。

现在取消信号是进程内的（runtime/cancel.py 的登记表，由终止接口发出）：执行线程在节点边界
看它，等待也靠它打断——被取消的执行最多再把当前这一个请求跑完，不再进入下一次重试。

引擎不认识 runtime：读取端是一个很小的协议（Cancellation），由 runtime 起线程时注入。
不注入时（退路的旧线程池、单元测试）退回原来的做法——查库里的终止标志、普通睡眠。
"""
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager


class Cancellation:
    """取消信号的读取端（一条执行一个）。"""

    def reason(self) -> str | None:
        """这条执行被要求停下了：返回原因（给用户看的一句话）；没有返回 None"""
        raise NotImplementedError

    def sleep(self, seconds: float) -> bool:
        """等待 seconds 秒；期间被取消就提前返回 True"""
        raise NotImplementedError


class _Never(Cancellation):
    """没有取消信号通道：等待就是普通睡眠"""

    def reason(self) -> str | None:
        return None

    def sleep(self, seconds: float) -> bool:
        time.sleep(seconds)
        return False


_NEVER = _Never()
_local = threading.local()


def bind(cancellation: Cancellation | None) -> None:
    """把取消信号绑到当前线程（一条执行一个线程）"""
    _local.cancellation = cancellation


def release() -> None:
    _local.cancellation = None


@contextmanager
def bound(cancellation: Cancellation | None) -> Iterator[None]:
    bind(cancellation)
    try:
        yield
    finally:
        release()


def current() -> Cancellation:
    return getattr(_local, "cancellation", None) or _NEVER


def cancel_reason() -> str | None:
    """当前线程这条执行的取消原因；没被取消返回 None"""
    return current().reason()


def pause(seconds: float) -> bool:
    """等待 seconds 秒（重试间隔、节点间等待）。被取消时提前返回 True，调用方据此不再重试。"""
    return current().sleep(seconds)
