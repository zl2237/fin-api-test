"""承载密钥的 JSON 列的列类型：写库时把密钥值加密，读出来时解开（审计 SEC-03）。

用在环境的五个配置列（数据库密码、登录口令、SMTP 授权码、企微 webhook、RSA 私钥）和步骤记录的
请求头 / 响应头（登录后的 Authorization、X-Api-Key、Set-Cookie 等）上。挂在列类型上，读写这些列的
代码不用改：
- 写（process_bind_param）：哪些值算密钥按 core/secret_fields.py 的规则（和下发脱敏同一份）；
  已经是密文的不再套一层；SECRETS_KEY 没配时原样写（明文）
- 读（process_result_value）：哪里出现了密文就解开哪里；存量明文原样交回，所以新旧两种行能共存，
  存量行谁下次保存时就自动变成密文

注意：JSON 列不追踪深层改动——`env.db_config["x"] = 1` 再 commit 不会落库（改了要整列重新赋值），
这是原有行为。整列重新赋值时这一列里的密钥都会被（重新）加密。

步骤记录只管「新写的」：存量记录里的明文请求头不会自动转换（量大，也没有谁会去重新保存一条旧记录）。
"""
from typing import Any

from sqlalchemy import JSON
from sqlalchemy.types import TypeDecorator

from . import secret_box
from .secret_fields import transform_secrets


def protect(field: str, value: Any) -> Any:
    """写库之前：把密钥值换成密文（加密关着、或者 value 是 None 时原样返回）"""
    if value is None or not secret_box.box.enabled:
        return value
    return transform_secrets(field, value,
                             lambda secret: secret if secret_box.is_sealed(secret) else secret_box.box.seal(secret))


def unprotect(field: str, value: Any, path: str = "") -> Any:
    """读出来之后：把密文解开；解不开的原样交回并记错误（见 core/secret_box.py）。path 是日志里的位置"""
    if secret_box.is_sealed(value):
        return secret_box.box.open_or_report(value, f"{field}.{path}" if path else field)
    if isinstance(value, dict):
        return {key: unprotect(field, item, f"{path}.{key}" if path else str(key)) for key, item in value.items()}
    if isinstance(value, list):
        return [unprotect(field, item, f"{path}.{index}") for index, item in enumerate(value)]
    return value


class EncryptedJSON(TypeDecorator):
    impl = JSON
    cache_ok = True

    def __init__(self, field: str):
        super().__init__()
        self.field = field

    def process_bind_param(self, value: Any, dialect: Any) -> Any:
        return protect(self.field, value)

    def process_result_value(self, value: Any, dialect: Any) -> Any:
        if value is None:
            return None
        return unprotect(self.field, value)
