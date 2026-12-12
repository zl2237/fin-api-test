"""环境级 token 共享缓存：单会话目标系统的防乒乓方案。

背景：单会话系统（同账号后登录踢前登录）下，多个并行执行各自登录会互相顶失效，
401 自动重登再互踢，形成"乒乓互踢"——用例随机失败 + 登录接口被轰炸。
且此类系统同一账号在服务端本就只有一份 session 数据，独立登录买不到数据隔离。

方案：锁登录，不锁执行——
- 首个执行：加锁登录一次，token 入缓存（env_id → token），后续执行直接复用
- 请求全程并行，只有登录瞬间串行
- 遇 401：条件重登（double-checked）——缓存 token 已被他人刷新则直接复用新 token，
  只有缓存 token 仍是自己失败用的那个才真正重登，彻底消除乒乓

存活时间（TOKEN_CACHE_TTL_SECONDS，默认 30 分钟）：登录一次拿到的 token 在缓存里最多留这么久，
过了就当没有、下次用时重新登录。此前它会一直留到有人改环境配置——被测系统那边多半早就
没用了，平台上还当成有效的；这一份 token 也等于在进程里长期留着被测系统的一个有效会话。
0 表示不过期。

降级：login_config.token_share_mode = "isolated" 时走原独立登录行为（多会话系统用，
保留每执行独立 session）。默认 shared。

边界：缓存仅在进程内（与 APScheduler 同一单进程部署假设）；多 worker 部署时
退化为每 worker 各自缓存——仍无乒乓（同 worker 内共享），只是多登几次。

锁用可重入锁（2026-12-08）：登录动作是在持锁期间发出的，若登录请求本身又触发
「鉴权失效 → 重登」回调（登录接口对错误凭据返回 401 是常见约定），同一个线程会
再次进来拿同一把锁——不可重入锁在这里永久阻塞，整个环境的后续登录 / 刷新全部卡死，
只能重启进程。登录请求已另行关闭自动重登（runtime_service._attempt_login），
可重入锁是第二道保险。
"""
import threading
import time
from collections import defaultdict
from collections.abc import Callable

from ..core.settings import settings


class EnvTokenCache:
    """环境级 token 缓存（线程安全，进程内）"""

    _locks: dict[int, threading.RLock] = defaultdict(threading.RLock)
    _tokens: dict[int, str] = {}
    _stored_at: dict[int, float] = {}      # 每个环境的 token 是什么时候存进去的（单调时钟）
    _clock = time.monotonic                # 测试里换成可控的时钟

    @classmethod
    def get(cls, env_id: int) -> str | None:
        """取缓存里还能用的 token：没有、或者过了存活时间的都是 None（读不加锁）"""
        token = cls._live(env_id)
        if token is None and env_id in cls._tokens:
            cls._forget_expired(env_id)     # 过期的当场丢掉，不在内存里留着一个用不上的会话
        return token

    @classmethod
    def login_shared(cls, env_id: int, do_login: Callable[[], str]) -> str:
        """加锁登录：并发到达时只有第一个真正登录，其余等待者直接复用结果"""
        with cls._locks[env_id]:
            token = cls._live(env_id)
            if token:
                return token
            token = do_login()
            cls._store(env_id, token)
            return token

    @classmethod
    def refresh_shared(cls, env_id: int, stale_token: str, do_login: Callable[[], str]) -> str:
        """401 条件重登：token 已被他人刷新则复用新值，仅当缓存仍是失效 token 时才重登"""
        with cls._locks[env_id]:
            current = cls._live(env_id)
            if current and current != stale_token:
                return current
            token = do_login()
            cls._store(env_id, token)
            return token

    @classmethod
    def invalidate(cls, env_id: int) -> None:
        """清除环境缓存（环境登录配置变更时调用，避免旧 token 残留）"""
        with cls._locks[env_id]:
            cls._tokens.pop(env_id, None)
            cls._stored_at.pop(env_id, None)

    @classmethod
    def clear(cls) -> None:
        """全清（测试之间隔离用）"""
        cls._tokens.clear()
        cls._stored_at.clear()

    # ---- 内部 ----
    @classmethod
    def _live(cls, env_id: int) -> str | None:
        """缓存里还能用的 token。没有记存入时刻的当作刚存进去（只可能是测试直接往 _tokens 里塞的）"""
        token = cls._tokens.get(env_id)
        if token is None:
            return None
        stored_at = cls._stored_at.get(env_id)
        ttl = settings.token_cache_ttl_seconds
        if stored_at is not None and ttl and cls._clock() - stored_at >= ttl:
            return None
        return token

    @classmethod
    def _store(cls, env_id: int, token: str) -> None:
        cls._tokens[env_id] = token
        cls._stored_at[env_id] = cls._clock()

    @classmethod
    def _forget_expired(cls, env_id: int) -> None:
        """加锁再看一眼才丢：别的线程可能刚好换上了新的"""
        with cls._locks[env_id]:
            if cls._live(env_id) is None:
                cls._tokens.pop(env_id, None)
                cls._stored_at.pop(env_id, None)
