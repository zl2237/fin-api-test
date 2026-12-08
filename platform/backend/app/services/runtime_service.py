"""运行时服务：构建 HTTP 客户端与登录，供 DagExecutor / 接口调试 / 环境登录测试复用。

从 DagExecutor._build_http_client / _login 提取，消除路由层对 DagExecutor 私有方法的
依赖及 _DummyCase 占位对象的重复定义。行为与原 DagExecutor 实现完全一致。
"""
import io
import time
import logging
from copy import deepcopy
from typing import Any

from jsonpath_ng import parse as jsonpath_parse
from jsonpath_ng.exceptions import JsonPathParserError
from utils.http_client import HttpClient

from .. import path_setup  # noqa: F401  确保 utils 可导入
from .token_cache import EnvTokenCache

logger = logging.getLogger(__name__)


def _extract_by_jsonpath(data: Any, path: str) -> Any:
    try:
        matches = jsonpath_parse(path).find(data)
        return matches[0].value if matches else None
    except JsonPathParserError:
        # jsonpath 语法错误（如路径写错）
        return None
    except (IndexError, KeyError, TypeError, AttributeError):
        # 数据结构不匹配：取值越界 / 字段缺失 / 类型不支持
        return None


def build_http_client(env) -> HttpClient:
    """按 env 构建 HttpClient：base_url + common_headers（空则用默认 JSON 头）+ 业务成功码。"""
    client = HttpClient(base_url=env.base_url)
    client.headers = deepcopy(env.common_headers or {}) or {"Content-Type": "application/json"}
    client.set_success_codes(getattr(env, "success_codes", None) or "200")
    # 环境级加密密钥库（名称→材料表）：send_request 按接口 crypto_config 取用。
    # 此处不做格式校验（懒校验：用到哪把才解析哪把，坏密钥不影响无加密接口的环境）；
    # getattr 防御无该列的测试桩。跨项目节点各自环境的 client 各带各的密钥。
    from .cipher_service import key_pairs_from_config
    client.cipher_keys = key_pairs_from_config(getattr(env, "cipher_config", None))
    return client


# ddddocr 懒加载单例：None=未初始化，False=不可用（缺失时验证码自动识别降级跳过）
_ocr_instance: Any = None


def _get_ocr():
    """获取 ddddocr 识别器单例；包缺失/初始化失败时返回 None（调用方降级）。"""
    global _ocr_instance
    if _ocr_instance is False:
        return None
    if _ocr_instance is None:
        try:
            import ddddocr
            try:
                _ocr_instance = ddddocr.DdddOcr(show_ad=False)
            except TypeError:
                # 旧版 ddddocr 无 show_ad 参数
                _ocr_instance = ddddocr.DdddOcr()
        except Exception as e:
            logger.warning("[验证码] ddddocr 不可用，跳过自动识别: %s", e)
            _ocr_instance = False
            return None
    return _ocr_instance


def _preprocess_captcha(content: bytes) -> bytes:
    """验证码图预处理：灰度 → 对比度拉伸 → 二值化 → 2x 放大。

    低对比度验证码（如 21eline 144×36，灰度 169~249）实测单次识别率 25%→50%。
    PIL 缺失或图损坏时原样返回（降级直读），不阻断登录。
    """
    try:
        from PIL import Image, ImageOps
        img = Image.open(io.BytesIO(content)).convert("L")
        img = ImageOps.autocontrast(img)
        img = img.point(lambda p: 255 if p > 127 else 0)
        img = img.resize((img.width * 2, img.height * 2), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()
    except Exception:
        return content


def login(client: HttpClient, env) -> None:
    """按 env.login_config 配置登录并注册 token 刷新回调；未配置则跳过。

    - 登录时带占位鉴权头跳过验证码校验，成功后用真实 token 覆盖
    - 首次登录失败抛 RuntimeError（上层统一捕获记为执行失败）
    - 取不到 token（登录响应结构与 token_jsonpath 不匹配、或 token 为空白）同样按登录失败
      处理，错误信息点名 token_jsonpath——不再静默放行把占位鉴权头发给被测系统
    - token 共享模式（login_config.token_share_mode，默认 shared）：
      - shared：环境级共享 token（EnvTokenCache）。同环境并行执行复用一次登录，
        401 时条件重登（已被他人刷新则直接复用），消除单会话系统下的乒乓互踢
      - isolated：每执行独立登录（原行为）。多会话系统用，保留每执行独立 session

    登录方式与提交格式（login_config，均可选，向后兼容）：
    - login_mode：token（默认，提取 token 注入鉴权头）/ session（登录后靠 Cookie 会话，
      不提取 token 不注头；Cookie 由 requests.Session 自动保持到后续请求）
    - login_content_type：json（默认）/ form（x-www-form-urlencoded 表单提交）
    - login_check_jsonpath + login_check_value：session 模式可选成功校验
      （这类后台登录失败也常返回 HTTP 200，靠特征字段区分成败；两者都填才生效）

    验证码自动识别（login_config，可选）：
    - captcha_url + captcha_field：两者都填才启用。登录前经同一 Session 取验证码图
      → ddddocr OCR 识别 → 填入表单该字段后提交（同会话保证验证码与登录请求绑定）
    - captcha_retry：识别错误自动重试次数，默认 3（每次重试取新验证码图）
    - ddddocr 缺失时降级：不取图不填码，字段保持 login_body 原值

    免登录开关（login_config.enabled，2026-11-16）：显式 False = 本环境跳过登录
    （网关直连的第三方接口等）；存量数据无此键 = 启用（向后兼容）。关闭时
    登录配置原样保留，重新开启即恢复。
    """
    login_cfg: dict[str, Any] = env.login_config or {}
    # 免登录：显式关闭即整体跳过（配置保留；环境级 token 缓存也不参与）
    if login_cfg.get("enabled") is False:
        return
    login_path = login_cfg.get("login_path", "/api/home/login/userLogin")
    login_body = login_cfg.get("login_body")
    token_jsonpath = login_cfg.get("token_jsonpath", "$.data.token")
    auth_header_name = login_cfg.get("auth_header_name", "Authorization")
    # 鉴权头值模板：支持 ${token} 和 ${timestamp} 占位符
    # 默认 ${token}（直接注入）；可配为 Bearer ${token}、${token}_${timestamp} 等
    auth_header_value_template = login_cfg.get("auth_header_value_template") or "${token}"
    # token 共享模式：shared 默认（单会话系统防乒乓），isolated 保留独立登录
    share_mode = login_cfg.get("token_share_mode", "shared")
    login_mode = login_cfg.get("login_mode", "token")
    content_type = login_cfg.get("login_content_type", "json")
    check_jsonpath = login_cfg.get("login_check_jsonpath") or ""
    check_value = login_cfg.get("login_check_value") or ""
    captcha_url = login_cfg.get("captcha_url") or ""
    captcha_field = login_cfg.get("captcha_field") or ""
    try:
        captcha_attempts = max(1, int(login_cfg.get("captcha_retry", 3)))
    except (TypeError, ValueError):
        captcha_attempts = 3
    captcha_enabled = bool(captcha_url and captcha_field)
    # 鉴权失效业务码注入：HTTP 200 + code 命中（405 异地登录、407 登录已过期等）
    # 也触发 token 自动刷新重试。默认 {401,405,407} 与环境配置 login_config
    # .auth_expire_codes 合并（配置只追加不替换——只配系统特有码时不会
    # 把默认的异地登录 405 / 登录已过期 407 挤掉）；不配行为不变。
    # 407 入默认：2026-10-12 生产实证 fin 系统登录失效返回 HTTP 200 +
    # code 407（record 992），未命中默认集合导致续跑不自动重登直接失败
    expire_extra = login_cfg.get("auth_expire_codes") or []
    client.set_auth_expire_codes(["401", "405", "407", *expire_extra])
    if not login_body:
        return

    # 重入防护：登录过程中发出的请求（登录接口自身）不允许再次触发「鉴权失效 → 重登」。
    # 被测系统的登录接口对错误凭据常直接返回 401；登录请求若也走重登回调，就是
    # 「重登的过程中再次重登」——shared 模式下同一线程在环境登录锁里重入（2026-12-08 之前
    # 锁不可重入，整个环境的后续登录 / 刷新全部卡死，只能重启进程），isolated 模式下无限递归。
    _state: dict[str, int] = {"logging_in": 0}

    def _guard(attempt):
        def wrapper():
            _state["logging_in"] += 1
            try:
                return attempt()
            finally:
                _state["logging_in"] -= 1
        return wrapper

    def _reject_nested_relogin():
        """重登回调的入口检查：此刻正处于登录过程内，直接抛错让登录请求以鉴权失败结束"""
        if _state["logging_in"]:
            raise RuntimeError("登录请求自身返回鉴权失效，已中止重登（请检查环境的登录配置与账号状态）")

    def _build_header_value(token: str) -> str:
        """按模板渲染鉴权头值"""
        return (auth_header_value_template
                .replace("${token}", str(token))
                .replace("${timestamp}", str(int(time.time()))))

    def _fill_captcha(form: dict[str, Any]) -> None:
        """经同一 Session 取验证码图 → ddddocr OCR → 填入表单字段。

        同会话是关键：验证码绑定 PHPSESSID，取图与提交登录必须共用 Session。
        任何失败仅打印日志降级（字段保持原值），不阻断登录流程。
        """
        ocr = _get_ocr()
        if not ocr:
            return
        try:
            img_resp = client.session.get(
                client.base_url + captcha_url, headers=dict(client.headers), timeout=20)
            if img_resp.status_code != 200:
                logger.warning("[验证码] 取图失败 HTTP %s", img_resp.status_code)
                return
            code = (ocr.classification(_preprocess_captcha(img_resp.content)) or "").replace(" ", "").strip()
            if code:
                form[captcha_field] = code
            else:
                logger.warning("[验证码] OCR 识别结果为空")
        except Exception as e:
            logger.warning("[验证码] 获取/识别失败（忽略）: %s", e)

    def _post_login_raw():
        """经 requests.Session 直发登录请求（绕过 HttpClient 的严格响应校验，
        适配响应非 {code:200} 约定的后台系统，如 ThinkPHP 的 {status:1}）。
        form 模式必须覆写 Content-Type：默认 JSON 头会让服务端按 JSON 解析表单体。
        每次调用独立拷贝表单并重填验证码（重试时取新图新码）。"""
        headers = dict(client.headers)
        kwargs: dict[str, Any]
        if content_type == "form":
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            form = dict(login_body)
            if captcha_enabled:
                _fill_captcha(form)
            kwargs = {"data": form}
        else:
            payload = dict(login_body)
            if captcha_enabled:
                _fill_captcha(payload)
            kwargs = {"json": payload}
        return client.session.request(
            "POST", client.base_url + login_path, headers=headers, timeout=20, **kwargs)

    def _retry(attempt):
        """验证码登录重试装饰逻辑：未启用验证码时 attempt 原样返回（行为不变）。"""
        def wrapper():
            last_exc = None
            for i in range(captcha_attempts if captcha_enabled else 1):
                try:
                    return attempt()
                except Exception as e:
                    last_exc = e
                    if captcha_enabled and i < captcha_attempts - 1:
                        logger.warning("[验证码] 第 %s 次登录失败，取新验证码重试: %s", i + 1, e)
            assert last_exc is not None
            raise last_exc
        return wrapper

    if login_mode == "session":
        # session 模式：登录成功即止，Set-Cookie 由 requests.Session 自动保持；
        # 不提取 token、不注入鉴权头，也不进共享缓存
        # （Cookie 无法跨客户端共享，每执行独立登录）
        def _attempt_login_session():
            resp = _post_login_raw()
            if resp.status_code != 200:
                raise RuntimeError(f"登录接口 HTTP {resp.status_code}: {resp.text[:200]}")
            if check_jsonpath:
                try:
                    body = resp.json()
                except Exception:
                    body = None
                actual = _extract_by_jsonpath(body, check_jsonpath)
                ok = (actual is not None) if not check_value else (str(actual) == str(check_value))
                if not ok:
                    detail = f"登录成功特征不匹配：{check_jsonpath} = {actual!r}"
                    if check_value:
                        detail += f"（期望 {check_value!r}）"
                    raise RuntimeError(detail)

        _do_login_session = _guard(_retry(_attempt_login_session))

        try:
            _do_login_session()
        except Exception as e:
            raise RuntimeError(f"登录失败：{e}") from e

        def refresh_session():
            _reject_nested_relogin()
            # 401 等鉴权失效时重登刷 session cookie；失败返回 None 不污染调用方
            try:
                _do_login_session()
                return True
            except Exception as e:
                logger.warning("[token刷新] 重新登录失败（忽略）: %s", e)
                return None

        client.set_token_refresh_callback(refresh_session)
        return

    def _attempt_login():
        # 登录时带任意 Authorization 头跳过验证码校验，登录成功后会被真实 token 覆盖
        client.set_header(auth_header_name, "skip-captcha-placeholder")
        if content_type == "form":
            # 表单提交走 Session 直发（绕过严格校验），手动解析 JSON 供 token 提取
            resp = _post_login_raw()
            if resp.status_code != 200:
                raise RuntimeError(f"登录接口 HTTP {resp.status_code}: {resp.text[:200]}")
            try:
                resp_json = resp.json()
            except Exception as e:
                raise RuntimeError(f"登录响应非 JSON: {resp.text[:200]}") from e
            return _extract_by_jsonpath(resp_json, token_jsonpath)
        payload = dict(login_body)
        if captcha_enabled:
            _fill_captcha(payload)
        resp = client.post(login_path, json=payload)
        return _extract_by_jsonpath(resp, token_jsonpath)

    def _attempt_login_with_token_retry():
        """token 模式的登录尝试：取不到 token 一律按登录失败处理，绝不静默放行。

        - 未启用验证码：登录响应里取不到（非空白）token = 登录配置有问题（token_jsonpath
          与响应结构不匹配），立即抛错。2026-12-04 之前此处静默返回 None：占位鉴权头
          skip-captcha-placeholder 被原样发给被测系统，现场只看到目标系统的 401，
          环境页「测试登录」还报成功，排查十分绕（线上案例：平台自测项目）。
        - 启用验证码：未取到 token 多半是识别错被服务端拒，取新验证码重试；用尽仍无则抛错。
        """
        last_exc: BaseException | None = None
        for i in range(captcha_attempts if captcha_enabled else 1):
            try:
                token = _attempt_login()
            except Exception as e:
                last_exc = e
                if not captcha_enabled or i == captcha_attempts - 1:
                    raise
                logger.warning("[验证码] 第 %s 次登录异常，取新验证码重试: %s", i + 1, e)
                continue
            if token is not None and str(token).strip():
                return token
            no_token = RuntimeError(
                f"未从登录响应提取到 token（token_jsonpath={token_jsonpath}），"
                f"请核对环境登录配置的「token 提取路径」与登录接口的实际返回结构")
            if not captcha_enabled:
                raise no_token
            last_exc = no_token
            logger.warning("[验证码] 第 %s 次未取到 token，取新验证码重试", i + 1)
        assert last_exc is not None
        raise last_exc

    _do_login = _guard(_attempt_login_with_token_retry)

    def _apply_token(token) -> None:
        if token:
            client.set_header(auth_header_name, _build_header_value(token))

    # 跟踪当前使用的裸 token（refresh 时识别 stale；嵌套函数写回需容器）
    current: dict[str, Any] = {"token": None}

    if share_mode == "isolated":
        # 原行为：独立登录 + 独立刷新，token 不进共享缓存
        try:
            current["token"] = _do_login()
            _apply_token(current["token"])
        except Exception as e:
            raise RuntimeError(f"登录失败：{e}") from e

        def refresh():
            _reject_nested_relogin()
            try:
                current["token"] = _do_login()
                _apply_token(current["token"])
                return current["token"]
            except Exception as e:
                logger.warning("[token刷新] 重新登录失败（忽略）: %s", e)
                return None

        client.set_token_refresh_callback(refresh)
        return

    # ---- shared 模式：环境级共享 token ----
    cached = EnvTokenCache.get(env.id)
    if cached:
        # 其他执行已登录过：直接复用，零登录请求
        current["token"] = cached
        _apply_token(cached)
    else:
        # 首个执行：加锁登录一次入缓存；并发到达者等待后直接复用结果
        try:
            token = EnvTokenCache.login_shared(env.id, _do_login)
        except Exception as e:
            raise RuntimeError(f"登录失败：{e}") from e
        current["token"] = token
        _apply_token(token)

    def refresh_shared():
        _reject_nested_relogin()
        # 401 条件重登：缓存 token 已被其他执行刷新则直接复用新值（不登录），
        # 仅当缓存仍是自己失效的那个 token 时才真正重登，消除乒乓互踢
        try:
            stale = current["token"]
            if stale is None:
                return None
            token = EnvTokenCache.refresh_shared(env.id, stale, _do_login)
            current["token"] = token
            _apply_token(token)
            return token
        except Exception as e:
            logger.warning("[token刷新] 重新登录失败（忽略）: %s", e)
            return None

    client.set_token_refresh_callback(refresh_shared)


def build_db_client(env):
    """按 env.db_config 构建 DBClient；未配置 host 或导入/初始化失败时返回 None（降级无 DB 模式）。

    从 DagExecutor._build_db_client 提取，与 build_http_client 对称，统一运行时资源构建。
    DBClient 构造不建连（self.conn=None），实际连接在 query 时懒建立。
    """
    cfg = env.db_config or {}
    if not cfg.get("host"):
        return None
    # 延迟导入，避免无 DB 环境启动报错
    try:
        from db.db_client import DBClient
        return DBClient(
            host=cfg.get("host"),
            port=int(cfg.get("port", 3306)),
            user=cfg.get("user", ""),
            password=cfg.get("password", ""),
            database=cfg.get("database", ""),
        )
    except ImportError as e:
        # db_client 模块缺失（精简部署），降级为无 DB 模式
        logger.warning("[DBClient] 导入失败，跳过 DB 能力: %s", e)
        return None
    except (KeyError, ValueError, TypeError) as e:
        # 配置项缺失或类型错误
        logger.warning("[DBClient] 配置异常，跳过 DB 能力: %s", e)
        return None
    except Exception as e:
        # 连接失败等运行时异常
        logger.warning("[DBClient] 初始化失败，跳过 DB 能力: %s", e)
        return None
