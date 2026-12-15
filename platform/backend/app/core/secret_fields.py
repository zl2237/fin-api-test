"""哪些字段算密钥——下发脱敏（services/environment_secrets.py）和落库加密（core/encrypted_json.py）
共用这一份规则。

规则只有一份，两处才不会走样：被遮的不加密，库里就留着明文；加密的不遮，明文就下发了。

约定：
- 下发：配了值的密钥值 → MASK（"******"）；空值（空串、0、False、None）原样返回，区分「没配」与「配了」。
- 密钥值可以是任何标量：登录体里数字写法的口令、布尔写法的开关都算（此前只认字符串，数字口令
  原样下发、也不加密）。
- 加密：脱敏时被换成 MASK 的每一个值，写库时加密。

实现约束：全部是纯函数，输入输出都是普通容器。
"""
import re
from copy import deepcopy
from typing import Any

from .secret_box import is_sealed

MASK = "******"


class Secret:
    """配置模型里的密钥字段标注（schemas 的 Spec 模型里写 ``Annotated[Any, Secret()]``）。

    不参与脱敏与加密的实现——那仍走本模块的键名规则；标注是声明，测试拿它对账：
    每一个标注为密钥的字段都必须命中规则（谁往模型里加了新凭证字段、忘了改规则，测试会红）。
    """


SECRET = Secret()

# 环境上承载凭证的五个 JSON 列（与 EnvironmentOut 字段名一致）——下发脱敏按它遍历
SECRET_FIELDS = ("db_config", "login_config", "notify_config", "common_headers", "cipher_config")
# 落库加密的列：环境的五个，加步骤记录的请求头 / 响应头（登录后的 Authorization、X-Api-Key、Set-Cookie——
# 每执行一步都会把完整的头写进去）
ENCRYPTED_FIELDS = SECRET_FIELDS + ("request_headers", "response_headers")

_DB_SECRET_RE = re.compile(r"pass|pwd", re.I)
# login_config 顶层的 token_jsonpath / auth_header_name 等不是密钥，只拦明确的凭证名
_LOGIN_TOP_SECRET_RE = re.compile(r"pass|pwd|secret|credential|private[_-]?key|access[_-]?key|api[_-]?key", re.I)
# login_body 是被测系统登录接口的请求体，键名由对方决定，按常见口令字段名识别
_LOGIN_BODY_SECRET_RE = re.compile(r"pass|pwd|secret|credential|token", re.I)
_NOTIFY_TOP_SECRET_RE = re.compile(r"webhook|pass|pwd|secret|credential|token|auth[_-]?code", re.I)
_NOTIFY_EMAIL_SECRET_RE = re.compile(r"pass|pwd|secret|credential|token|auth[_-]?code|key", re.I)
_HEADER_SECRET_RE = re.compile(r"auth|cookie|token|secret|credential|sign|key", re.I)


def _is_set(value: Any) -> bool:
    """配了值的标量（空串、0、False、None 都算「没配」）"""
    return isinstance(value, (str, int, float, bool)) and value not in ("", None, 0, False)


def _is_secret_value(value: Any) -> bool:
    """密钥位置上「配了值」：一个标量，或者一段密文（解不开的密文下发时也要遮住，
    不能把密文对象原样交给前端）"""
    return _is_set(value) or is_sealed(value)


def _mask_by_key(value: Any, pattern: re.Pattern[str]) -> Any:
    """按键名把配了值的标量替换成占位符；返回新容器，不改入参。"""
    if isinstance(value, dict):
        return {
            k: (MASK if _is_secret_value(v) and pattern.search(str(k)) else _mask_by_key(v, pattern))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_mask_by_key(v, pattern) for v in value]
    return value


def mask_environment_config(field: str, value: Any) -> Any:
    """按列的脱敏规则处理一份配置，返回可安全下发的副本。"""
    if value is None:
        return None
    value = deepcopy(value)
    if field == "db_config":
        return _mask_by_key(value, _DB_SECRET_RE)
    if field == "login_config":
        out = _mask_by_key(value, _LOGIN_TOP_SECRET_RE)
        if isinstance(out, dict) and "login_body" in out:
            out["login_body"] = _mask_by_key(out.get("login_body"), _LOGIN_BODY_SECRET_RE)
        return out
    if field == "notify_config":
        out = _mask_by_key(value, _NOTIFY_TOP_SECRET_RE)
        if isinstance(out, dict) and isinstance(out.get("email"), dict):
            out["email"] = _mask_by_key(out["email"], _NOTIFY_EMAIL_SECRET_RE)
        return out
    if field in ("common_headers", "request_headers", "response_headers"):
        return _mask_by_key(value, _HEADER_SECRET_RE)
    if field == "cipher_config":
        if isinstance(value, dict):
            # 公钥不是密钥，原样保留；只遮私钥
            for pair in value.get("key_pairs") or []:
                if isinstance(pair, dict) and _is_secret_value(pair.get("private_key")):
                    pair["private_key"] = MASK
        return value
    return value


def transform_secrets(field: str, value: Any, fn) -> Any:
    """对一份配置里的每个密钥值调用 fn（脱敏时被换成 MASK 的那些），其余原样；返回新容器，不改入参。

    密钥位置上的密文对象也在其列（脱敏时同样被换成 MASK）：调用方自己认得出它是密文、不再套一层。"""
    if value is None:
        return None
    masked = mask_environment_config(field, value)

    def walk(original: Any, hidden: Any) -> Any:
        if hidden == MASK and original != MASK:
            return fn(original)
        if isinstance(original, dict) and isinstance(hidden, dict):
            return {key: walk(item, hidden.get(key)) for key, item in original.items()}
        if isinstance(original, list) and isinstance(hidden, list):
            return [walk(item, covered) for item, covered in zip(original, hidden)]
        return original

    return walk(value, masked)
