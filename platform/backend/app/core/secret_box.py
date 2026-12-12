"""密钥的封与解（AES-GCM）：环境里的数据库密码、登录口令、SMTP 授权码、企微 webhook、RSA 私钥，
以及步骤记录的请求头 / 响应头里的凭证，写进库之前先封上，读出来时解开（审计 SEC-03：此前它们
以明文 JSON 落在表里）。

口令来自环境变量 SECRETS_KEY：
- 没配：加密关着——新写的还是明文，存量照样读得出来（不会因为换了版本把服务卡死）
- 配了：口令本身经 SHA-256 得到 AES 密钥，所以任何足够长的随机串都行（至少 16 个字符，
  由配置校验把关；建议 token_urlsafe(32)）。口令要保管好：丢了或换了，库里已经加密的密钥
  就解不开，只能重新填

密文在 JSON 里是一个对象 {"enc": "v1", "n": <nonce>, "c": <密文>}，两段都是 urlsafe base64；
每次加密的 nonce 都是新的，同一个明文每次封出来的密文都不一样。明文可以是任何标量
（登录体里数字写法的口令很常见），解出来还是原来的类型。用对象而不是字符串前缀：真实口令
恰好以某个前缀开头时，字符串前缀分不清它是密文还是口令。

解不开的值（口令没配 / 不对 / 密文被改过）交回原样并记一条错误——每个位置只记一次。
不抛异常是因为它发生在读 ORM 对象的时候：抛出去会让整条环境读不出来。哪些环境受影响，
启动时的自查和 scripts/encrypt_secrets.py --check 会按环境列出来。
"""
import base64
import hashlib
import json
import logging
import os
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .settings import settings

MIN_KEY_LENGTH = 16             # 至少这么多字符（配置校验把关）；建议 token_urlsafe(32)
_NONCE_BYTES = 12
_SEALED_KEYS = frozenset({"enc", "n", "c"})

logger = logging.getLogger(__name__)


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class SecretBox:
    def __init__(self) -> None:
        self._aes: AESGCM | None = None
        self._reported: set[str] = set()

    def configure(self, secret: str) -> None:
        """口令为空 = 关闭加密"""
        self._aes = AESGCM(hashlib.sha256(secret.encode("utf-8")).digest()) if secret else None

    @property
    def enabled(self) -> bool:
        return self._aes is not None

    def seal(self, plain: Any) -> dict:
        """封上一个标量（字符串、数字、布尔）"""
        if self._aes is None:
            raise RuntimeError("没有配置 SECRETS_KEY，不能加密")
        nonce = os.urandom(_NONCE_BYTES)
        sealed = self._aes.encrypt(nonce, json.dumps(plain, ensure_ascii=False).encode("utf-8"), None)
        return {"enc": "v1", "n": _b64encode(nonce), "c": _b64encode(sealed)}

    def unseal(self, token: dict) -> Any:
        """解开一段密文，交回原来的值。解不开（口令不对、密文被改过、不是密文）抛 ValueError"""
        if self._aes is None:
            raise ValueError("没有配置 SECRETS_KEY")
        try:
            opened = self._aes.decrypt(_b64decode(token["n"]), _b64decode(token["c"]), None)
            return json.loads(opened.decode("utf-8"))
        except InvalidTag as e:
            raise ValueError("口令不对或密文被改过") from e
        except (ValueError, TypeError, KeyError, UnicodeDecodeError) as e:
            raise ValueError("不是一段完整的密文") from e

    def open_or_report(self, token: dict, where: str) -> Any:
        """读 ORM 对象时用：解不开就原样交回，记一条错误（同一个位置只记一次）"""
        try:
            return self.unseal(token)
        except ValueError:
            if where not in self._reported:
                self._reported.add(where)
                logger.error("[安全] 库里的密钥解不开（%s）：SECRETS_KEY 没配，或者和加密时用的不是同一个。"
                             "这个值原样交回，下发时照样是 ******；受影响的环境见启动自查或 "
                             "scripts/encrypt_secrets.py --check", where)
            return token


box = SecretBox()


def is_sealed(value: Any) -> bool:
    """是不是一段密文：认形状，不认前缀"""
    return isinstance(value, dict) and value.keys() == _SEALED_KEYS and value.get("enc") == "v1"


def seal(plain: Any) -> dict:
    return box.seal(plain)


def unseal(token: dict) -> Any:
    return box.unseal(token)


def configure(secret: str) -> None:
    """设置口令（空 = 关闭加密）。模块导入时按配置调一次；测试里换口令也用它"""
    box.configure(secret)
    box._reported.clear()


box.configure(settings.secrets_key)
