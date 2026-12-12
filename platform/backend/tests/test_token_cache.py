"""EnvTokenCache 单测：环境级共享 token 缓存（防乒乓互踢核心）。

覆盖：
- login_shared：并发只登录一次，等待者复用结果（锁登录不锁执行）
- refresh_shared：double-checked 条件重登——缓存已被他人刷新则复用，否则重登
- invalidate：清缓存
- get：无缓存返回 None
- 存活时间：登录一次拿到的 token 在缓存里最多留 TOKEN_CACHE_TTL_SECONDS（默认 30 分钟），
  过期视同没有、重新登录
"""
import threading
from dataclasses import replace

import pytest

from app.services import token_cache
from app.services.token_cache import EnvTokenCache


@pytest.fixture(autouse=True)
def _reset_cache():
    """类级缓存，用例间必须清空隔离。"""
    EnvTokenCache.clear()
    yield
    EnvTokenCache.clear()


@pytest.fixture()
def clock(monkeypatch):
    """可控的时钟：now[0] 就是「现在」（秒）"""
    now = [1000.0]
    monkeypatch.setattr(EnvTokenCache, "_clock", lambda: now[0])
    return now


@pytest.fixture()
def ttl(monkeypatch):
    """把存活时间换成给定的秒数"""
    def set_ttl(seconds):
        monkeypatch.setattr(token_cache, "settings", replace(token_cache.settings, token_cache_ttl_seconds=seconds))
    return set_ttl


class TestGet:
    def test_no_cache_returns_none(self):
        assert EnvTokenCache.get(999) is None

    def test_after_login_returns_token(self):
        EnvTokenCache._tokens[1] = "T1"
        assert EnvTokenCache.get(1) == "T1"


class TestLoginShared:
    def test_first_login_caches(self):
        calls = []

        def do_login():
            calls.append(1)
            return "TOKEN"

        assert EnvTokenCache.login_shared(1, do_login) == "TOKEN"
        assert calls == [1]
        assert EnvTokenCache.get(1) == "TOKEN"

    def test_second_call_reuses_without_login(self):
        EnvTokenCache.login_shared(1, lambda: "T1")
        # 第二次：do_login 不应被调用
        assert EnvTokenCache.login_shared(1, lambda: (_ for _ in ()).throw(AssertionError("不应登录"))) == "T1"

    def test_concurrent_only_one_login(self):
        """8 线程并发登录同一环境：登录动作只发生一次，人人拿到同一 token。"""
        calls = []
        lock = threading.Lock()

        def do_login():
            with lock:
                calls.append(1)
            threading.Event().wait(0.05)  # 模拟登录耗时，放大竞争窗口
            return "SHARED"

        results = []
        barrier = threading.Barrier(8)

        def worker():
            barrier.wait()  # 尽量同时冲锁
            results.append(EnvTokenCache.login_shared(1, do_login))

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(calls) == 1
        assert results == ["SHARED"] * 8

    def test_different_envs_independent(self):
        EnvTokenCache.login_shared(1, lambda: "A")
        assert EnvTokenCache.login_shared(2, lambda: "B") == "B"
        assert EnvTokenCache.get(1) == "A"
        assert EnvTokenCache.get(2) == "B"


class TestRefreshShared:
    def test_cache_refreshed_by_other_reuses_new(self):
        """乒乓消除关键路径：自己 token 失效，但缓存已被他人刷新 → 直接复用，不重登。"""
        EnvTokenCache._tokens[1] = "NEW"
        login_calls = []

        def do_login():
            login_calls.append(1)
            return "MINE"

        result = EnvTokenCache.refresh_shared(1, "OLD_STALE", do_login)
        assert result == "NEW"
        assert login_calls == []  # 未发生登录

    def test_cache_still_stale_relogs(self):
        """缓存仍是自己失效的 token → 真正重登并更新缓存。"""
        EnvTokenCache._tokens[1] = "STALE"
        result = EnvTokenCache.refresh_shared(1, "STALE", lambda: "FRESH")
        assert result == "FRESH"
        assert EnvTokenCache.get(1) == "FRESH"

    def test_no_cache_relogs(self):
        # 缓存被清空（如环境配置变更）→ 直接重登
        result = EnvTokenCache.refresh_shared(1, "OLD", lambda: "T")
        assert result == "T"
        assert EnvTokenCache.get(1) == "T"

    def test_concurrent_refresh_single_login(self):
        """多执行同时 401：第一个重登，其余复用——不会登录风暴。"""
        EnvTokenCache._tokens[1] = "STALE"
        calls = []

        def do_login():
            calls.append(1)
            threading.Event().wait(0.05)
            return "FRESH"

        results = []
        barrier = threading.Barrier(6)

        def worker():
            barrier.wait()
            results.append(EnvTokenCache.refresh_shared(1, "STALE", do_login))

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(calls) == 1
        assert results == ["FRESH"] * 6


class TestInvalidate:
    def test_clears_cache(self):
        EnvTokenCache.login_shared(1, lambda: "T1")
        EnvTokenCache.invalidate(1)
        assert EnvTokenCache.get(1) is None

    def test_missing_env_is_noop(self):
        EnvTokenCache.invalidate(404)  # 不应抛错

    def test_clear_empties_everything(self):
        EnvTokenCache.login_shared(1, lambda: "T1")
        EnvTokenCache.login_shared(2, lambda: "T2")

        EnvTokenCache.clear()

        assert (EnvTokenCache.get(1), EnvTokenCache.get(2)) == (None, None)


class TestLifetime:
    """共享登录态的存活时间（TOKEN_CACHE_TTL_SECONDS，默认 30 分钟）。此前一次登录拿到的 token
    在进程里一直留到有人改环境配置——被测系统那边它多半早就没用了，平台上还当成有效的"""

    def test_a_token_is_good_for_thirty_minutes_by_default(self, clock):
        EnvTokenCache.login_shared(1, lambda: "T1")

        clock[0] += 30 * 60 - 1
        assert EnvTokenCache.get(1) == "T1"
        clock[0] += 1
        assert EnvTokenCache.get(1) is None          # 过期视同没有

    def test_an_expired_token_is_replaced_by_a_new_login(self, clock):
        EnvTokenCache.login_shared(1, lambda: "T1")

        clock[0] += 30 * 60 + 1

        assert EnvTokenCache.login_shared(1, lambda: "T2") == "T2"
        assert EnvTokenCache.get(1) == "T2"

    def test_a_401_on_an_expired_token_relogs_instead_of_reusing_it(self, clock):
        """401 之后本该先看缓存里是不是别人已经换了新 token；缓存里那个自己也过期了，不能拿来复用"""
        EnvTokenCache.login_shared(1, lambda: "T1")

        clock[0] += 30 * 60 + 1

        assert EnvTokenCache.refresh_shared(1, "T1", lambda: "T2") == "T2"
        assert EnvTokenCache.get(1) == "T2"

    def test_someone_elses_new_token_is_not_reused_once_it_has_expired_too(self, clock):
        """401 时缓存里已经是别人重登后的新 token，但它也过了存活时间：不能拿来复用，得再登一次"""
        EnvTokenCache.login_shared(1, lambda: "T1")

        clock[0] += 1000
        assert EnvTokenCache.refresh_shared(1, "T1", lambda: "T2") == "T2"     # 别人已经重登过
        clock[0] += 30 * 60 + 1                                               # T2 也过期了

        assert EnvTokenCache.refresh_shared(1, "T1", lambda: "T3") == "T3"

    def test_a_relogin_starts_the_clock_again(self, clock):
        EnvTokenCache.login_shared(1, lambda: "T1")

        clock[0] += 1000
        assert EnvTokenCache.refresh_shared(1, "T1", lambda: "T2") == "T2"     # 401 重登：从这一刻重新计时
        clock[0] += 1000                                  # 距第一次登录 2000 秒，距重登 1000 秒

        assert EnvTokenCache.get(1) == "T2"

    def test_the_ttl_is_a_setting(self, clock, ttl):
        ttl(60)
        EnvTokenCache.login_shared(1, lambda: "T1")

        clock[0] += 61

        assert EnvTokenCache.get(1) is None

    def test_zero_means_never_expire(self, clock, ttl):
        ttl(0)
        EnvTokenCache.login_shared(1, lambda: "T1")

        clock[0] += 365 * 24 * 3600

        assert EnvTokenCache.get(1) == "T1"

    def test_an_expired_token_is_forgotten_not_just_hidden(self, clock):
        EnvTokenCache.login_shared(1, lambda: "T1")

        clock[0] += 30 * 60 + 1
        assert EnvTokenCache.get(1) is None

        assert 1 not in EnvTokenCache._tokens
