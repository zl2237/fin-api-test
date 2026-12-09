"""conftest.py 里测试基础设施自身的判定逻辑（「测试不得留下后台线程」的线程筛选）。"""
import threading

import conftest


def _start(name, release):
    """起一个一直活到 release 被置位的线程"""
    thread = threading.Thread(target=release.wait, name=name, daemon=True)
    thread.start()
    return thread


class TestWhichNewThreadsCountAsALeak:
    def test_the_frameworks_own_worker_threads_do_not_count(self):
        """FastAPI 跑同步路由函数用的是 anyio 的工作线程，响应发完还会空闲一小会儿：不算泄漏"""
        release = threading.Event()
        before = {t.ident for t in threading.enumerate()}
        worker = _start("AnyIO worker thread", release)
        try:
            assert worker.is_alive()
            assert conftest._new_threads(before) == []
        finally:
            release.set()
            worker.join()

    def test_every_other_new_thread_counts(self):
        release = threading.Event()
        before = {t.ident for t in threading.enumerate()}
        execution = _start("case-7_0", release)
        plain = _start("Thread-12", release)
        try:
            assert plain.is_alive() and execution.is_alive()
            assert sorted(t.name for t in conftest._new_threads(before)) == ["Thread-12", "case-7_0"]
        finally:
            release.set()
            execution.join()
            plain.join()
