"""登录限速（core/login_throttle.py）：按来源地址、按「账号 + 来源地址」数最近 15 分钟内的失败。

此前是账号级的硬锁定：连续错 5 次锁 15 分钟、计数不衰减——任何人对着 admin 连错 5 次就能把管理员
反复锁在外面（审计 SEC-08）。限速的判定和计数是纯逻辑，这里用可控的时钟逐条钉住口径；
路由这一层的表现（状态码、提示、别的地址照常能登）在 tests/routers/test_auth_routes.py。
"""
import pytest

from app.core.login_throttle import LoginLimited, LoginThrottle


@pytest.fixture()
def clock():
    """可控的时钟：now[0] 就是「现在」（秒）。窗口 15 分钟 = 900 秒"""
    now = [1000.0]
    return now


def _wrong(throttle, ip="203.0.113.7", username="alice", times=1):
    """连错几次：每个请求进来时先记一笔（admit），密码错了就不撤"""
    for _ in range(times):
        throttle.admit(ip, username)


class TestAccountLimit:
    def test_four_failures_do_not_block_a_fifth_attempt(self, clock):
        throttle = LoginThrottle(clock=lambda: clock[0])
        _wrong(throttle, times=4)

        throttle.check("203.0.113.7", "alice")

    def test_the_fifth_failure_blocks_this_account_from_this_address(self, clock):
        throttle = LoginThrottle(clock=lambda: clock[0])
        _wrong(throttle, times=5)

        with pytest.raises(LoginLimited) as caught:
            throttle.check("203.0.113.7", "alice")

        assert (caught.value.status_code, caught.value.detail, caught.value.retry_after) == (
            403, "连续登录失败 5 次，请 15 分钟后再试", 900)

    def test_the_block_does_not_reach_other_addresses_or_other_accounts(self, clock):
        """别的地址照常能登（管理员不会被别人锁掉）；同一个地址登别的账号也不受影响"""
        throttle = LoginThrottle(clock=lambda: clock[0])
        _wrong(throttle, times=5)

        throttle.check("203.0.113.8", "alice")
        throttle.check("203.0.113.7", "bob")

    def test_retry_after_counts_down_to_when_a_slot_frees_up(self, clock):
        throttle = LoginThrottle(clock=lambda: clock[0])
        _wrong(throttle, times=5)
        clock[0] += 200          # 最早那次失败是 200 秒前：再过 700 秒它就出窗口，名额空出来

        with pytest.raises(LoginLimited) as caught:
            throttle.check("203.0.113.7", "alice")

        assert caught.value.retry_after == 700

    def test_failures_older_than_the_window_stop_counting(self, clock):
        """只算最近 15 分钟的：过了窗口自动放行，不用等到有一次成功登录"""
        throttle = LoginThrottle(clock=lambda: clock[0])
        _wrong(throttle, times=4)
        clock[0] += 901
        _wrong(throttle, times=4)       # 窗口里只剩这 4 次

        throttle.check("203.0.113.7", "alice")

    def test_failures_right_at_the_edge_of_the_window_stop_counting(self, clock):
        """正好 15 分钟前的失败不再算数。整体清垃圾 90 秒才跑一次，这一次轮不到它：
        靠读的时候自己把过期的丢掉（顺便把这个键从内存里去掉）"""
        throttle = LoginThrottle(clock=lambda: clock[0])
        clock[0] = 1100.0
        _wrong(throttle, times=5)                      # 第 1100 秒连错 5 次
        clock[0] = 1999.0                              # 899 秒后：还差 1 秒才满 15 分钟

        with pytest.raises(LoginLimited) as caught:
            throttle.check("203.0.113.7", "alice")
        assert caught.value.retry_after == 1

        clock[0] = 2000.0                              # 正好 15 分钟

        throttle.check("203.0.113.7", "alice")
        assert throttle.tracked == 0

    def test_a_new_failure_right_after_a_slot_freed_blocks_again(self, clock):
        """被挡期间不记新的失败；最早的一次失败出窗口、名额刚空出来时放行——这时再错一次，
        窗口里又是 5 次"""
        throttle = LoginThrottle(clock=lambda: clock[0])
        for index in range(5):
            clock[0] = 1000.0 + index * 10      # 第 0、10、20、30、40 秒各失败一次
            _wrong(throttle)
        clock[0] = 1905.0                       # 最早那次（第 0 秒）刚出窗口，后四次还在

        throttle.check("203.0.113.7", "alice")
        _wrong(throttle)

        with pytest.raises(LoginLimited):
            throttle.check("203.0.113.7", "alice")

    @pytest.mark.parametrize("other", ["Alice", "ALICE", " alice ", "alice\n", "álice", "ÀLICE", "ａｌｉｃｅ"])
    def test_usernames_differing_only_by_case_or_space_share_one_bucket(self, clock, other):
        """换个大小写就多一份名额的话，一个账号能被拆成几十份来试"""
        throttle = LoginThrottle(clock=lambda: clock[0])
        _wrong(throttle, times=5)

        with pytest.raises(LoginLimited):
            throttle.check("203.0.113.7", other)

    def test_a_blocked_account_is_reported_identically_whether_it_exists_or_not(self, clock):
        """限速器不知道账号存不存在（也不需要知道）：提示一字不差，枚举不出账号名"""
        throttle = LoginThrottle(clock=lambda: clock[0])
        _wrong(throttle, username="ghost", times=5)

        with pytest.raises(LoginLimited) as caught:
            throttle.check("203.0.113.7", "ghost")

        assert (caught.value.status_code, caught.value.detail) == (403, "连续登录失败 5 次，请 15 分钟后再试")


class TestAddressLimit:
    def test_ten_failures_from_one_address_block_it_for_every_account(self, clock):
        """同一个地址 15 分钟内失败 10 次（可以分散在不同账号上）：这个地址暂时登不了任何账号"""
        throttle = LoginThrottle(clock=lambda: clock[0])
        for index in range(9):
            _wrong(throttle, username=f"ghost-{index}")

        throttle.check("203.0.113.7", "alice")            # 第 10 次失败之前还放行
        _wrong(throttle, username="ghost-9")

        for username in ("alice", "ghost-0", "never-tried"):
            with pytest.raises(LoginLimited) as caught:
                throttle.check("203.0.113.7", username)
            assert (caught.value.status_code, caught.value.detail) == (429, "登录尝试过于频繁，请 15 分钟后再试")

    def test_other_addresses_are_not_affected(self, clock):
        throttle = LoginThrottle(clock=lambda: clock[0])
        for index in range(10):
            _wrong(throttle, username=f"ghost-{index}")

        throttle.check("203.0.113.8", "alice")

    def test_the_address_limit_is_checked_after_the_account_one(self, clock):
        """两个都超了时报「账号」那一条（更具体），状态码是 403 不是 429"""
        throttle = LoginThrottle(clock=lambda: clock[0])
        for index in range(4):
            _wrong(throttle, username=f"other-{index}")
        _wrong(throttle, times=5)                        # alice 5 次、地址一共 9 次
        _wrong(throttle, username="another")              # 地址第 10 次

        with pytest.raises(LoginLimited) as caught:
            throttle.check("203.0.113.7", "alice")
        assert caught.value.status_code == 403

    def test_retry_after_is_rounded_up_to_whole_seconds(self, clock):
        throttle = LoginThrottle(clock=lambda: clock[0])
        for index in range(10):                  # 分散在不同账号上：只触来源地址这一条线
            _wrong(throttle, username=f"ghost-{index}")
        clock[0] += 0.5

        with pytest.raises(LoginLimited) as caught:
            throttle.check("203.0.113.7", "alice")

        assert caught.value.retry_after == 900


class TestAdmission:
    """请求进来时先记一笔、验对了再撤：查和记在同一把锁里（并发的那一半在路由测试里）"""

    def test_an_attempt_that_succeeds_is_not_counted_as_a_failure(self, clock):
        throttle = LoginThrottle(clock=lambda: clock[0])
        for _ in range(10):
            stamp = throttle.admit("203.0.113.7", "alice")
            throttle.cancel("203.0.113.7", "alice", stamp)

        throttle.check("203.0.113.7", "alice")
        assert throttle.tracked == 0              # 两个表里都不留

    def test_the_sixth_attempt_is_not_admitted_and_leaves_no_trace(self, clock):
        throttle = LoginThrottle(clock=lambda: clock[0])
        for _ in range(5):
            throttle.admit("203.0.113.7", "alice")

        with pytest.raises(LoginLimited) as caught:
            throttle.admit("203.0.113.7", "alice")

        assert (caught.value.status_code, caught.value.retry_after) == (403, 900)
        assert throttle.tracked == 2              # 「账号 + 来源」和来源各一个键，被挡的那次没多留

    def test_cancelling_an_attempt_that_was_already_swept_out_is_harmless(self, clock):
        throttle = LoginThrottle(clock=lambda: clock[0])
        stamp = throttle.admit("203.0.113.7", "alice")
        clock[0] += 901
        throttle.check("203.0.113.9", "bob")      # 整体清一次：上一笔已经出了窗口
        assert throttle.tracked == 0

        throttle.cancel("203.0.113.7", "alice", stamp)

        assert throttle.tracked == 0


class TestHousekeeping:
    def test_reset_clears_everything(self, clock):
        throttle = LoginThrottle(clock=lambda: clock[0])
        _wrong(throttle, times=5)

        throttle.reset()

        throttle.check("203.0.113.7", "alice")

    def test_entries_outside_the_window_are_forgotten(self, clock):
        """只在窗口内的记录占内存：过期的键（来源地址、账号）当场丢掉，不限速的状态不会越攒越多"""
        throttle = LoginThrottle(clock=lambda: clock[0])
        for index in range(50):
            _wrong(throttle, ip=f"198.51.100.{index}", username=f"user-{index}")
        clock[0] += 901

        throttle.check("203.0.113.7", "alice")

        assert throttle.tracked == 0

    def test_a_flood_of_distinct_addresses_is_pruned_as_soon_as_the_window_allows(self, clock):
        """窗口内被几十万个不同地址刷：内存有上限——过期的先丢，还都在窗口内的按最旧的丢"""
        throttle = LoginThrottle(clock=lambda: clock[0], max_tracked=1000)
        for index in range(1500):
            _wrong(throttle, ip=f"198.51.100.{index}", username="alice")

        assert throttle.tracked <= 1000
