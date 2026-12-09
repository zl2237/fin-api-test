"""重新登录的重入防护（质量与可靠性审计 D9）。

被测系统的登录接口对错误凭据常直接返回 401。此前登录请求也走 HttpClient 的
「鉴权失效 → 调用重登回调」：重登的过程中再次重登——shared 模式下同一线程在环境
登录锁里重入，旧锁不可重入，线程永久阻塞并持有该环境的锁，这个环境上后续所有
需要登录 / 刷新的执行全部卡死，只能重启进程；isolated 模式下则无限递归。

每个用例都在带超时的线程里跑：防线失效时表现为「线程不结束」，而不是把测试套件挂死。
"""
import json
import threading
from collections import defaultdict
from types import SimpleNamespace

import pytest

from app.services.runtime_service import login
from app.services.token_cache import EnvTokenCache
from app.core.exceptions import AuthError, HttpStatusError
from app.core.http_client import HttpClient


class _Response:
    def __init__(self, status_code: int, body):
        self.status_code = status_code
        self._body = body
        self.text = json.dumps(body, ensure_ascii=False)

    def json(self):
        return self._body


def _ok(**data):
    return _Response(200, {"code": 200, **data})


def _unauthorized():
    return _Response(401, {"code": 401, "msg": "账号或密码错误"})


class _FakeSession:
    """requests.Session 替身：按顺序吐出预设响应，最后一个响应重复使用。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.cookies = []

    def request(self, method, url, headers=None, params=None, json=None, data=None, files=None, timeout=None):
        self.calls.append((method, url.rsplit("/", 1)[-1]))
        return self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]

    def login_calls(self) -> int:
        return sum(1 for _method, path in self.calls if path == "login")


def _env(share_mode="shared", env_id=7):
    return SimpleNamespace(
        id=env_id,
        base_url="http://sut",
        common_headers={},
        db_config={},
        success_codes="200",
        cipher_config=None,
        login_config={
            "login_path": "/login",
            "login_body": {"username": "u", "password": "p"},
            "token_jsonpath": "$.data.token",
            "token_share_mode": share_mode,
        },
    )


def _client(responses):
    client = HttpClient(base_url="http://sut")
    client.session = _FakeSession(responses)
    return client


def _run_with_timeout(target, timeout=5.0):
    """在守护线程里执行 target；返回 (是否结束, 结果或异常)。"""
    outcome = {}

    def _worker():
        try:
            outcome["result"] = target()
        except Exception as e:  # noqa: BLE001
            outcome["error"] = e

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    thread.join(timeout)
    return not thread.is_alive(), outcome


def _fresh_locks():
    """换一批新锁，锁的类型沿用 EnvTokenCache 自己声明的那一种（不在这里写死）：
    这里要是替它换成可重入锁，就测不出「类用了不可重入锁」的问题了。"""
    lock_type = type(EnvTokenCache._locks.default_factory())
    return defaultdict(lock_type)


@pytest.fixture(autouse=True)
def _clean_cache():
    """每个用例从干净的缓存与锁开始。锁也要换新：防线失效时会有线程卡在旧锁上，
    沿用同一把锁会让后面的用例（乃至主线程）一起挂住，测试套件就卡死了。"""
    EnvTokenCache._tokens.clear()
    EnvTokenCache._locks = _fresh_locks()
    yield
    EnvTokenCache._tokens.clear()
    EnvTokenCache._locks = _fresh_locks()


class TestLockIsReentrant:
    def test_same_thread_can_reenter_the_environment_lock(self):
        """纯锁语义：持锁期间同一线程再次进入同一环境的锁不会被挡住"""
        EnvTokenCache._tokens[99] = "stale"

        def do_login():
            # 模拟登录请求自身又触发了一次刷新回调
            return EnvTokenCache.refresh_shared(99, "stale", lambda: "fresh")

        done, outcome = _run_with_timeout(lambda: EnvTokenCache.refresh_shared(99, "stale", do_login))

        assert done, "同一线程重入环境锁被阻塞"
        assert outcome.get("result") == "fresh"


class TestReloginWhenLoginEndpointReturns401:
    @pytest.mark.parametrize("share_mode", ["shared", "isolated"])
    def test_relogin_failure_ends_with_auth_error_instead_of_hanging(self, share_mode):
        """业务请求 401 → 重登；登录接口也回 401（账号被改密 / 锁定）→ 必须以鉴权失败结束"""
        env = _env(share_mode)
        client = _client([_ok(data={"token": "T1"})])
        login(client, env)  # 首次登录成功
        assert client._token_refresh_callback is not None

        # 之后：业务请求 401 → 触发重登 → 登录接口 401 → 重试业务请求仍 401
        client.session = _FakeSession([_unauthorized()])
        done, outcome = _run_with_timeout(lambda: client.post("/order/create"))

        assert done, "线程卡死：重登过程中再次重登"
        assert isinstance(outcome.get("error"), (AuthError, HttpStatusError))
        assert client.session.login_calls() == 1  # 只重登了一次，没有嵌套的第二次登录

        # 这个环境的锁必须已经释放（此前死锁时锁被永久持有，后续登录全部挂起）
        lock = EnvTokenCache._locks[env.id]
        assert lock.acquire(timeout=2), "环境登录锁仍被失败的线程持有"
        lock.release()

    def test_relogin_success_still_works(self):
        """回归：登录接口正常时，重登照旧拿到新 token 并重试成功"""
        env = _env()
        client = _client([_ok(data={"token": "T1"})])
        login(client, env)
        client.session = _FakeSession([_unauthorized(), _ok(data={"token": "T2"}), _ok(data={"id": 1})])

        done, outcome = _run_with_timeout(lambda: client.post("/order/create"))

        assert done and outcome.get("result") == {"code": 200, "data": {"id": 1}}
        assert client.headers["Authorization"] == "T2"
        assert EnvTokenCache.get(env.id) == "T2"

    def test_first_login_rejecting_credentials_fails_loudly(self):
        """首次登录就被拒：报登录失败，而不是卡住或静默放行"""
        env = _env()
        client = _client([_unauthorized()])

        done, outcome = _run_with_timeout(lambda: login(client, env))

        assert done
        assert isinstance(outcome.get("error"), RuntimeError)
        assert "登录失败" in str(outcome["error"])
