"""登录限速：按来源地址、按「账号 + 来源地址」分别数最近 15 分钟内的失败。

此前是账号级的硬锁定（连续错 5 次锁 15 分钟、计数不衰减）：任何人对着 admin 连错 5 次，就能把
管理员反复锁在外面；而且只有真实存在的账号才会被锁（403），不存在的永远 401——账号名可以被
枚举出来（审计 SEC-08）。

现在的口径：
- 同一个「账号 + 来源地址」15 分钟内失败 5 次：这个地址登这个账号被拒（403）。别的地址照常能登，
  管理员不会被别人锁掉；不存在的账号同样会走到这一步，提示一字不差
- 同一个来源地址 15 分钟内失败 10 次（可以分散在不同账号上）：这个地址暂时登不了任何账号（429）
- 只算窗口内的失败：15 分钟之前的自动作废（衰减），不用等到有一次成功登录才清零

怎么数：请求进来时先「记一笔失败」再放行去验密码，验对了再把这一笔撤掉（admit / cancel）。
查和记在同一把锁里——分成「查限速 → 验密码 → 记一笔」三步的话，并发的一批请求全都先过了查
这一关，一波能验几十次密码，5 次的限制只在慢速尝试面前成立。

来源地址用连接对端的地址，不自己解析 X-Forwarded-For（直连时可以伪造）。应用和反向代理在
同一台机器上时，uvicorn 默认就信 127.0.0.1 转来的地址；代理在别的机器上要配 FORWARDED_ALLOW_IPS，
否则所有人共用一个名额（见 docs/DEPLOYMENT.md）。

状态在进程内存里（同调度器、登录态缓存的单进程假设）：重启清零，多 worker 时各算各的。
窗口内的记录占内存，有上限：先丢过期的，都在窗口内时丢最旧的——被几十万个地址刷也不会撑爆
（代价是这种时候限额变松）。"""
import math
import threading
import time
import unicodedata
from collections import deque
from collections.abc import Callable
from typing import Any

ADDRESS_LIMIT = 10           # 同一个来源地址 15 分钟内最多失败几次
ACCOUNT_LIMIT = 5            # 同一个「账号 + 来源地址」15 分钟内最多失败几次
WINDOW_SECONDS = 15 * 60
MAX_TRACKED = 10_000         # 最多记多少个键（来源地址 + 「账号 + 来源」）


class LoginLimited(Exception):
    """这个来源（登这个账号）失败太多次，窗口空出名额之前不受理"""

    def __init__(self, status_code: int, detail: str, retry_after: int):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.retry_after = retry_after


def _key(username: str) -> str:
    """账号名归一：大小写、首尾空白、全角、重音都算同一个。

    账号名的比对本来不分大小写；线上库的排序规则还不分重音（álice 和 alice 是同一个账号）。
    这里要是分得更细，换个写法就多一份名额"""
    text = unicodedata.normalize("NFKC", (username or "").strip()).casefold()
    text = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in text if not unicodedata.combining(ch))


def _wait_text(seconds: int) -> str:
    return f"请 {max(1, math.ceil(seconds / 60))} 分钟后再试"


# 一个键（来源地址，或「账号 + 来源」）→ 这个键的失败时刻，新的在右
Bucket = dict[Any, "deque[float]"]


class LoginThrottle:
    def __init__(self, *, address_limit: int = ADDRESS_LIMIT, account_limit: int = ACCOUNT_LIMIT,
                 window: int = WINDOW_SECONDS, max_tracked: int = MAX_TRACKED,
                 clock: Callable[[], float] = time.monotonic):
        self._address_limit = address_limit
        self._account_limit = account_limit
        self._window = window
        self._max_tracked = max_tracked
        self._clock = clock
        self._addresses: Bucket = {}
        self._accounts: Bucket = {}
        self._swept_at = float("-inf")
        self._lock = threading.Lock()

    @property
    def tracked(self) -> int:
        """此刻记着多少个键"""
        with self._lock:
            return len(self._addresses) + len(self._accounts)

    def reset(self) -> None:
        with self._lock:
            self._addresses.clear()
            self._accounts.clear()

    def check(self, ip: str, username: str) -> None:
        """放行就返回；超了抛 LoginLimited。先看「账号 + 来源」，再看来源——都超了时报更具体的那一条"""
        with self._lock:
            now = self._clock()
            self._sweep_if_due(now)
            self._refuse_if_limited(ip, username, now)

    def admit(self, ip: str, username: str) -> float:
        """放一个登录尝试进来，返回这一笔记下的时刻（登录成功时交给 cancel 撤掉）。

        先记一笔失败再放行：查和记在同一把锁里，已经超限的请求进不来、也不留痕迹"""
        with self._lock:
            now = self._clock()
            self._sweep_if_due(now)
            self._refuse_if_limited(ip, username, now)
            stamp = self._clock()
            self._touch(self._accounts, (ip, _key(username)), stamp)
            self._touch(self._addresses, ip, stamp)
            if len(self._addresses) + len(self._accounts) > self._max_tracked:
                self._swept_at = stamp
                self._shed(stamp)
            return stamp

    def cancel(self, ip: str, username: str, stamp: float) -> None:
        """登录成功：admit 记下的那一笔不是失败，撤掉（两个表里各去掉一个这样的时刻）"""
        with self._lock:
            for bucket, key in ((self._accounts, (ip, _key(username))), (self._addresses, ip)):
                entries = bucket.get(key)
                if entries is None:
                    continue
                try:
                    entries.remove(stamp)
                except ValueError:
                    pass                    # 已经被清出窗口了
                if not entries:
                    del bucket[key]

    # ---- 内部 ----
    def _refuse_if_limited(self, ip: str, username: str, now: float) -> None:
        """调用方持锁。先看「账号 + 来源」，再看来源——都超了时报更具体的那一条"""
        failures = self._recent(self._accounts, (ip, _key(username)), now)
        if len(failures) >= self._account_limit:
            raise self._limited(403, f"连续登录失败 {self._account_limit} 次，", failures,
                                self._account_limit, now)
        failures = self._recent(self._addresses, ip, now)
        if len(failures) >= self._address_limit:
            raise self._limited(429, "登录尝试过于频繁，", failures, self._address_limit, now)

    def _limited(self, status_code: int, prefix: str, failures: "deque[float]", limit: int,
                 now: float) -> LoginLimited:
        wait = max(1, math.ceil(failures[-limit] + self._window - now))    # 第 limit 次失败出窗口要几秒
        return LoginLimited(status_code, prefix + _wait_text(wait), wait)

    def _recent(self, bucket: Bucket, key: Any, now: float) -> "deque[float]":
        """这个键在窗口内的失败时刻；过期的当场丢，丢空的键一并删掉"""
        entries = bucket.get(key)
        if entries is None:
            return deque()
        horizon = now - self._window
        while entries and entries[0] <= horizon:
            entries.popleft()
        if not entries:
            del bucket[key]
            return deque()
        return entries

    def _touch(self, bucket: Bucket, key: Any, now: float) -> None:
        entries = bucket.get(key)
        if entries is None:
            entries = bucket[key] = deque()
        entries.append(now)

    def _sweep_if_due(self, now: float) -> None:
        """隔一阵清一次过期记录：没人再登的来源地址、账号不会一直占着内存"""
        if now - self._swept_at >= self._window / 10:
            self._swept_at = now
            self._shed(now)

    def _shed(self, now: float) -> None:
        """先丢过期的，还超就一次次丢全库里最旧的一条，直到回到上限"""
        horizon = now - self._window
        buckets: tuple[Bucket, Bucket] = (self._addresses, self._accounts)
        for bucket in buckets:
            for key in list(bucket):
                entries = bucket[key]
                while entries and entries[0] <= horizon:
                    entries.popleft()
                if not entries:
                    del bucket[key]
        while len(self._addresses) + len(self._accounts) > self._max_tracked:
            oldest: tuple[Any, Bucket, "deque[float]"] | None = None
            for bucket in buckets:
                for key, entries in bucket.items():
                    if entries and (oldest is None or entries[0] < oldest[2][0]):
                        oldest = (key, bucket, entries)
            if oldest is None:
                return
            oldest_key, oldest_bucket, oldest_entries = oldest
            oldest_entries.popleft()
            if not oldest_entries:
                del oldest_bucket[oldest_key]


throttle = LoginThrottle()
