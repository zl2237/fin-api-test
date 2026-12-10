"""执行主管（runtime/supervisor.py）：排队、上限、拒绝、停机。

主管不认识数据库：真正干活的是传进来的 run。这里用会等待、会放行的假 run，
把「谁在什么时候跑」的每条规则钉住。
"""
import threading
import time

import pytest

from app.runtime import supervisor as supervisor_module
from app.runtime.supervisor import ExecutionSupervisor, QueueFull

# 这里的执行线程由各测试自己的夹具（rig）放行并收尾：conftest 的线程守卫不对它们判失败
pytestmark = pytest.mark.usefixtures("own_threads")


class Gate:
    """假 run：每个执行跑到 gate 前就停住，测试放行后才结束。记录开跑的先后顺序。"""

    def __init__(self):
        self.started: list[int] = []           # 开跑顺序
        self.finished: list[int] = []
        self._release = threading.Event()
        self._started = threading.Semaphore(0)

    def __call__(self, spec):
        self.started.append(spec.execution_id)
        self._started.release()
        self._release.wait(10)
        self.finished.append(spec.execution_id)

    def wait_started(self, count, timeout=5):
        """等到 count 个执行开跑（否则失败，不 hang）"""
        for _ in range(count):
            assert self._started.acquire(timeout=timeout), f"只有 {len(self.started)} 个开跑，等不到第 {count} 个"

    def release(self):
        self._release.set()

    def wait_until(self, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.005)
        return predicate()


def _spec(execution_id):
    from app.runtime.execution import ExecutionSpec
    return ExecutionSpec(execution_id=execution_id, case_id=execution_id * 10, env_id=1)


@pytest.fixture()
def rig():
    gate = Gate()
    supervisor = ExecutionSupervisor(max_workers=2, max_queue=3, run=gate)
    yield gate, supervisor
    gate.release()


class TestQueueing:
    def test_runs_at_most_the_worker_limit_at_once(self, rig):
        gate, supervisor = rig
        supervisor.submit([_spec(i) for i in range(1, 6)], concurrency=4)   # 2 开跑 + 3 等待 = 正好放得下
        gate.wait_started(2)
        assert sorted(gate.started) == [1, 2]          # 线程上限 2：第 3 条在排队
        assert supervisor.stats()["running"] == 2
        assert supervisor.stats()["queued"] == 3

    def test_six_specs_do_not_fit(self, rig):
        """同上再多一条：2 条开跑、4 条等待，超过队列上限 3，整批被拒"""
        gate, supervisor = rig
        with pytest.raises(QueueFull):
            supervisor.submit([_spec(i) for i in range(1, 7)], concurrency=4)
        assert gate.started == [] and supervisor.stats()["queued"] == 0

    def test_freed_slot_goes_to_the_next_in_line(self, rig):
        """两条同时放行、两个位置同时空出来：排在后面的接着跑完。
        两个线程谁先真正开跑不保证（起线程在锁外），所以只断言都跑过、没有漏的"""
        gate, supervisor = rig
        supervisor.submit([_spec(i) for i in range(1, 5)], concurrency=4)
        gate.wait_started(2)
        gate.release()
        assert gate.wait_until(lambda: len(gate.finished) == 4)
        assert sorted(gate.started) == [1, 2, 3, 4]
        assert supervisor.stats() == {"queued": 0, "running": 0, "max_workers": 2, "max_queue": 3}

    def test_one_by_one_is_strictly_in_order(self):
        """线程上限 1：前一条结束，下一条才开始，顺序就是提交顺序"""
        calls = []
        supervisor = ExecutionSupervisor(max_workers=1, max_queue=9, run=lambda spec: calls.append(spec.execution_id))
        supervisor.submit([_spec(i) for i in range(1, 6)], concurrency=1)
        gate = Gate()
        assert gate.wait_until(lambda: len(calls) == 5)     # 等全部跑完（停机会取消还在排队的，不能用它等）
        assert calls == [1, 2, 3, 4, 5]

    def test_a_batch_never_exceeds_its_own_concurrency(self, rig):
        """并发上限 1 = 串行：即使线程池还有空位，同一批也只跑一条"""
        gate, supervisor = rig
        supervisor.submit([_spec(1), _spec(2)], concurrency=1)
        gate.wait_started(1)
        assert gate.wait_until(lambda: supervisor.stats()["running"] == 1)
        assert supervisor.stats() == {"queued": 1, "running": 1, "max_workers": 2, "max_queue": 3}

    def test_batches_do_not_block_each_other_beyond_the_global_limit(self, rig):
        """先提交的批次并发是 1，占不满线程；后提交的批次可以用剩下的空位"""
        gate, supervisor = rig
        supervisor.submit([_spec(1), _spec(2), _spec(3)], concurrency=1)
        supervisor.submit([_spec(11), _spec(12)], concurrency=4)
        gate.wait_started(2)
        assert sorted(gate.started) == [1, 11]

    def test_an_empty_submission_does_nothing(self, rig):
        _, supervisor = rig
        assert supervisor.submit([], concurrency=4) == 0
        assert supervisor.stats()["queued"] == 0


class TestBackPressure:
    def test_a_full_queue_rejects_the_whole_submission(self, rig):
        gate, supervisor = rig
        supervisor.submit([_spec(i) for i in range(1, 6)], concurrency=4)   # 2 在跑 + 3 排队 = 满
        gate.wait_started(2)
        with pytest.raises(QueueFull, match="队列已满"):
            supervisor.submit([_spec(9), _spec(10)])
        assert supervisor.stats()["queued"] == 3          # 被拒的那批一条都没进

    def test_queue_length_counts_only_waiting_specs(self, rig):
        """上限 3 条说的是「开跑之后还在等待的」条数：能立刻开跑的不占队列"""
        gate, supervisor = rig
        assert supervisor.has_room_for(3, concurrency=4) is True
        assert supervisor.has_room_for(5, concurrency=4) is True          # 2 条立刻开跑，3 条等待：放得下
        assert supervisor.has_room_for(6, concurrency=4) is False         # 2 条开跑，4 条等待：放不下
        supervisor.submit([_spec(i) for i in range(1, 6)], concurrency=4)
        gate.wait_started(2)
        assert supervisor.stats()["queued"] == 3
        assert supervisor.has_room_for(0, concurrency=4) is True          # 线程都占着：再来一条就是等待，队列已满
        assert supervisor.has_room_for(1, concurrency=4) is False

    def test_a_serial_batch_only_gets_one_thread_right_away(self, rig):
        """并发 1 的 5 条：只有 1 条能立刻开跑，其余 4 条等待，超过队列上限 3。
        按空闲线程数估（2 条开跑、3 条等待）会误判成放得下——建记录之前就该拒的请求，
        不该等到落库之后才在提交时被拒"""
        _, supervisor = rig
        assert supervisor.has_room_for(5, concurrency=2) is True
        assert supervisor.has_room_for(5, concurrency=1) is False

    def test_a_slot_an_earlier_serial_batch_cannot_use_belongs_to_the_new_batch(self, rig):
        """前一批并发是 1：它排在后面的用不了空着的那个线程，这个位置其实归新的一批。
        按「排队的都开跑之后还剩几个线程」估会把它算没了，把放得下的批次误拒掉"""
        gate, supervisor = rig
        supervisor.submit([_spec(1), _spec(2), _spec(3)], concurrency=1)     # 1 在跑、2 在排队
        gate.wait_started(1)
        assert supervisor.stats() == {"queued": 2, "running": 1, "max_workers": 2, "max_queue": 3}

        assert supervisor.has_room_for(2, concurrency=4) is True             # 1 条立刻开跑、1 条等待：放得下
        supervisor.submit([_spec(11), _spec(12)], concurrency=4)
        gate.wait_started(1)                                               # 新的一批里 1 条立刻开跑
        assert supervisor.stats() == {"queued": 3, "running": 2, "max_workers": 2, "max_queue": 3}

    def test_a_batch_too_big_for_an_idle_executor_is_told_apart_from_a_busy_queue(self, rig):
        """一批 6 条、并发 1：主管完全空闲时也只有 1 条能立刻开跑、5 条要等待，超过队列上限 3。
        这是「这一批本身太大」，不是「队列被别人占满」——话要说对，用户才知道该分批或调大并发"""
        gate, supervisor = rig
        with pytest.raises(QueueFull) as caught:
            supervisor.submit([_spec(i) for i in range(1, 7)], concurrency=1)
        assert str(caught.value) == ("这一批 6 条超过单批上限（同时开跑 1 条 + 排队 3 条，共 4 条），"
                                     "请调大并发数或分批执行")
        assert supervisor.stats()["queued"] == 0 and gate.started == []      # 一条都没入队

        # 队列真的被占满时仍说「队列已满」
        supervisor.submit([_spec(i) for i in range(1, 5)], concurrency=4)    # 2 在跑 + 2 等待
        gate.wait_started(2)
        with pytest.raises(QueueFull, match="执行队列已满（等待中 2 条，上限 3 条）"):
            supervisor.submit([_spec(9), _spec(10), _spec(11), _spec(12)], concurrency=4)
        # 只问原因（建记录之前先问一句）：同一个说法
        assert supervisor.rejection_reason(6, 1).startswith("这一批 6 条超过单批上限")
        assert supervisor.rejection_reason(1, 4).startswith("执行队列已满")

    def test_the_preview_and_the_real_submission_never_disagree(self):
        """同一状态下，「先问一句」说放得下的，真正提交一定收；说放不下的，一定拒。
        遍历各种条数与并发，每格用两个状态相同的主管：一个只问、一个真提交。
        两者不一致时，放不下的批次会先落库、再在提交时被标成一串失败"""
        def parked():
            gate = Gate()
            supervisor = ExecutionSupervisor(max_workers=2, max_queue=3, run=gate)
            supervisor.submit([_spec(1), _spec(2), _spec(3)], concurrency=1)   # 1 在跑、2 在排队
            gate.wait_started(1)
            return gate, supervisor

        gates = []
        try:
            for count in range(0, 6):
                for concurrency in (1, 2, 4):
                    gate, asker = parked()
                    gates.append(gate)
                    gate, submitter = parked()
                    gates.append(gate)

                    room = asker.has_room_for(count, concurrency)
                    try:
                        submitter.submit([_spec(10 + i) for i in range(count)], concurrency=concurrency)
                        accepted = True
                    except QueueFull:
                        accepted = False

                    assert room == accepted, f"{count} 条、并发 {concurrency}：先问={room}，真提交={accepted}"
        finally:
            for gate in gates:
                gate.release()

    def test_a_rejected_submission_still_gives_freed_slots_to_the_ones_already_waiting(self, rig, monkeypatch):
        """被拒的这一批不影响已经在排队的：刚好空出来的线程位置照常给它们"""
        gate, supervisor = rig
        supervisor.submit([_spec(1), _spec(2), _spec(3), _spec(4)], concurrency=1)     # 1 在跑、3 在排队（队列已满）
        gate.wait_started(1)
        # 让第 1 条收尾时来不及给排队的开跑（收尾与开跑之间就有这么一个瞬间）
        real_pump = supervisor._pump
        monkeypatch.setattr(supervisor, "_pump", lambda: None)
        gate.release()
        assert gate.wait_until(lambda: supervisor.stats()["running"] == 0)             # 3 条在排队，线程其实空着
        monkeypatch.setattr(supervisor, "_pump", real_pump)

        with pytest.raises(QueueFull):                                                # 3 条里只有 1 条能立刻开跑，2 条等待放不下
            supervisor.submit([_spec(9), _spec(10), _spec(11)], concurrency=4)

        gate.wait_started(1)                                                          # 排在最前面的第 2 条已经开跑
        assert 2 in gate.started

    def test_rejected_submission_leaves_nothing_in_flight(self, rig):
        gate, supervisor = rig
        supervisor.submit([_spec(i) for i in range(1, 6)], concurrency=4)
        gate.wait_started(2)
        with pytest.raises(QueueFull):
            supervisor.submit([_spec(9)])
        assert supervisor.in_flight_ids() == {1, 2, 3, 4, 5}

    def test_queue_full_is_a_429_business_error(self):
        from app.core.errors import AppError
        assert issubclass(QueueFull, AppError)
        assert (QueueFull.status_code, QueueFull.code) == (429, "queue_full")


class TestShutdown:
    def test_waiting_specs_are_interrupted_immediately(self, rig):
        gate, supervisor = rig
        supervisor.submit([_spec(i) for i in range(1, 6)], concurrency=4)
        gate.wait_started(2)
        interrupted: list[tuple[list[int], str]] = []

        def interrupt(ids, phase):
            interrupted.append((sorted(ids), phase))

        outcome = supervisor.shutdown(grace_seconds=0, interrupt=interrupt)
        assert interrupted[0] == ([3, 4, 5], "queued")
        assert outcome == {"queued": 3, "running": 2}      # 宽限期 0：在跑的也当场标成中断

    def test_running_specs_finishing_within_the_grace_are_not_interrupted(self, rig):
        gate, supervisor = rig
        supervisor.submit([_spec(1), _spec(2)], concurrency=4)
        gate.wait_started(2)
        interrupted = []
        threading.Timer(0.1, gate.release).start()          # 0.1 秒后放行，远早于宽限期

        supervisor.shutdown(grace_seconds=5, interrupt=lambda ids, phase: interrupted.append((ids, phase)))
        assert gate.finished == [1, 2] or sorted(gate.finished) == [1, 2]
        assert interrupted == []                             # 自己跑完的，不算被中断
        assert supervisor.stats()["running"] == 0

    def test_specs_still_running_at_the_deadline_are_interrupted(self, rig):
        gate, supervisor = rig
        supervisor.submit([_spec(7)], concurrency=1)
        gate.wait_started(1)
        interrupted = []

        started = time.monotonic()
        supervisor.shutdown(grace_seconds=0.15, interrupt=lambda ids, phase: interrupted.append((ids, phase)))
        assert time.monotonic() - started >= 0.12          # 确实等了宽限期
        assert interrupted == [([7], "running")]
        gate.release()

    def test_shutdown_returns_as_soon_as_the_running_ones_finish(self, rig):
        """在途的提前跑完，停机立刻继续，不干等满宽限期——否则每次部署都要白等 30 秒"""
        gate, supervisor = rig
        supervisor.submit([_spec(1), _spec(2)], concurrency=4)
        gate.wait_started(2)
        threading.Timer(0.2, gate.release).start()

        started = time.monotonic()
        outcome = supervisor.shutdown(grace_seconds=30, interrupt=lambda ids, phase: pytest.fail("不该有东西被中断"))

        assert time.monotonic() - started < 15      # 宽限期 30 秒，实际远早于此
        assert outcome == {"queued": 0, "running": 0}

    def test_nothing_in_flight_is_a_no_op(self, rig):
        _, supervisor = rig
        assert supervisor.shutdown(grace_seconds=5, interrupt=lambda ids, phase: pytest.fail("不该有东西被中断")) \
            == {"queued": 0, "running": 0}

    def test_stopped_supervisor_refuses_new_work(self, rig):
        gate, supervisor = rig
        supervisor.stop()
        with pytest.raises(QueueFull, match="正在停止"):
            supervisor.submit([_spec(1)])
        assert gate.started == []


class TestRobustness:
    def test_a_crashing_run_does_not_strand_the_slot(self, rig):
        """run 抛了异常：并发名额照样归还，排队里的下一条接着跑"""
        calls = []
        gate, supervisor = rig

        def run(spec):
            calls.append(spec.execution_id)
            raise RuntimeError("boom")

        supervisor._run = run
        supervisor.submit([_spec(1), _spec(2)], concurrency=1)
        assert gate.wait_until(lambda: len(calls) == 2)
        assert calls == [1, 2]                           # 第一条抛了异常，第二条照样开跑
        assert gate.wait_until(lambda: supervisor.stats()["running"] == 0)
        assert supervisor.stats() == {"queued": 0, "running": 0, "max_workers": 2, "max_queue": 3}

    def test_unstartable_thread_is_reported_and_does_not_hold_a_slot(self, rig, monkeypatch):
        """线程起不来：这一条交给 failed 回调收尾，并发名额立刻还给排队的下一条"""
        failures = []
        gate, supervisor = rig
        supervisor._failed = lambda spec, error: failures.append((spec.execution_id, str(error)))
        real_spawn = supervisor_module._spawn
        attempts = []

        def flaky_spawn(name, target, args):
            attempts.append(name)
            if len(attempts) == 1:
                raise RuntimeError("can't start new thread")
            real_spawn(name, target, args)

        monkeypatch.setattr(supervisor_module, "_spawn", flaky_spawn)
        supervisor.submit([_spec(1), _spec(2)], concurrency=1)
        gate.wait_started(1)
        assert attempts == ["exec-1", "exec-2"]            # 第一条起失败，下一条顶上
        assert failures[0][0] == 1 and "can't start new thread" in failures[0][1]
        assert gate.started == [2]
        assert supervisor.stats()["running"] == 1 and supervisor.stats()["queued"] == 0
        gate.release()

    def test_worker_threads_are_daemons(self):
        """进程退出时不被还没跑完的执行拖住"""
        names = []
        started, release, finished = threading.Event(), threading.Event(), threading.Event()

        def run(*_):
            names.append(threading.current_thread())
            started.set()
            release.wait(10)
            finished.set()

        supervisor = ExecutionSupervisor(max_workers=1, max_queue=1, run=run)
        try:
            supervisor.submit([_spec(1)], concurrency=1)
            assert started.wait(5)
            assert names[0].daemon is True and names[0].name == "exec-1"
        finally:
            release.set()                     # 线程自己收尾，不留到测试结束之后
            assert finished.wait(5)

    def test_a_failure_callback_that_raises_does_not_strand_the_rest_of_the_batch(self, rig, monkeypatch):
        """线程起不来时交给 failed 回调收尾；回调自己抛了异常，这一批剩下的也要照常起线程——
        它们已经登记为在跑，没人给它们起线程的话名额到重启才回来"""
        gate, supervisor = rig

        def broken_callback(spec, error):
            raise RuntimeError("回调出错")

        supervisor._failed = broken_callback
        attempts = []
        real_spawn = supervisor_module._spawn

        def flaky_spawn(name, target, args):
            attempts.append(name)
            if len(attempts) == 1:
                raise RuntimeError("can't start new thread")
            real_spawn(name, target, args)

        monkeypatch.setattr(supervisor_module, "_spawn", flaky_spawn)

        supervisor.submit([_spec(1), _spec(2)], concurrency=4)      # 不抛错

        gate.wait_started(1)
        assert attempts == ["exec-1", "exec-2"]                     # 第一条起失败，第二条照常起
        assert gate.started == [2]
        assert supervisor.stats() == {"queued": 0, "running": 1, "max_workers": 2, "max_queue": 3}

    def test_a_settled_callback_that_raises_still_wakes_the_waiters(self, rig, monkeypatch):
        """一条执行结束后的 settled 回调（摘掉它的取消信号）自己抛了异常：摘牌已经做完，不算这条执行的错。
        等「在途数变化」的人（停机时等着收尾的）照样要被叫醒——回调一抛就不叫醒的话，
        停机要白等满宽限期"""
        gate, supervisor = rig
        logged = []
        monkeypatch.setattr(supervisor_module.logger, "exception", lambda message, *args: logged.append(message))

        def broken_callback(execution_id):
            raise RuntimeError("回调出错")

        supervisor._settled = broken_callback
        supervisor.submit([_spec(1)], concurrency=1)
        gate.wait_started(1)
        outcomes = []
        waiter = threading.Thread(target=lambda: outcomes.append(
            supervisor.shutdown(grace_seconds=30, interrupt=lambda ids, phase: pytest.fail("不该有东西被中断"))))
        waiter.start()
        time.sleep(0.1)                                    # 停机已经在这条执行上等着了

        started = time.monotonic()
        gate.release()
        waiter.join(15)

        assert not waiter.is_alive()                       # 没有干等满 30 秒的宽限期
        assert outcomes == [{"queued": 0, "running": 0}]
        assert time.monotonic() - started < 15
        assert logged == ["执行 #%s 结束后的回调出错了"]


class TestDiscard:
    """排队中被终止的执行：从队列里摘掉，名额立刻还给后面的提交"""

    def test_discarding_queued_specs_frees_their_slots_at_once(self, rig):
        gate, supervisor = rig
        supervisor.submit([_spec(i) for i in range(1, 5)], concurrency=1)     # 1 在跑、3 在排队（队列已满）
        gate.wait_started(1)
        with pytest.raises(QueueFull):                                       # 空着的那个线程位置只够 1 条开跑，第 2 条要排队：放不下
            supervisor.submit([_spec(9), _spec(10)], concurrency=4)

        assert supervisor.discard([2, 3, 777]) == 2                           # 4 还在排队；777 不在队列里
        assert supervisor.stats() == {"queued": 1, "running": 1, "max_workers": 2, "max_queue": 3}

        supervisor.submit([_spec(9), _spec(10)], concurrency=4)              # 空出来的位置马上能用
        gate.wait_started(1)
        assert supervisor.in_flight_ids() == {1, 4, 9, 10}

    def test_running_and_unknown_specs_are_left_alone(self, rig):
        gate, supervisor = rig
        supervisor.submit([_spec(1)], concurrency=4)
        gate.wait_started(1)

        assert supervisor.discard([1, 999]) == 0                              # 在跑的不受影响
        assert supervisor.stats() == {"queued": 0, "running": 1, "max_workers": 2, "max_queue": 3}
        assert supervisor.in_flight_ids() == {1}

    def test_a_batch_whose_specs_are_all_discarded_is_forgotten_once_its_running_ones_finish(self, rig):
        gate, supervisor = rig
        supervisor.submit([_spec(1), _spec(2), _spec(3)], concurrency=1)
        gate.wait_started(1)

        assert supervisor.discard([2, 3]) == 2
        assert supervisor.in_flight_ids() == {1}
        gate.release()
        assert gate.wait_until(lambda: supervisor.stats()["running"] == 0)
        assert supervisor.in_flight_ids() == set()                            # 批次也摘干净了


class TestInvalidConfiguration:
    def test_zero_workers_or_negative_queue_is_rejected(self):
        with pytest.raises(ValueError):
            ExecutionSupervisor(max_workers=0, max_queue=1, run=lambda *_: None)
        with pytest.raises(ValueError):
            ExecutionSupervisor(max_workers=1, max_queue=-1, run=lambda *_: None)
