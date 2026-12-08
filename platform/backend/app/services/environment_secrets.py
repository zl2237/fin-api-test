"""环境密钥的「读取脱敏 / 写入保持不变」约定。

背景（2026-12-08 安全审计 S3）：环境的数据库密码、登录口令、SMTP 授权码、
企微 webhook、RSA 私钥以明文 JSON 落库，并经 EnvironmentOut 原样下发给每一个
登录用户。本模块在下发前把这些值替换成占位符，更新时把入参里的占位符按原
路径还原成库里的值——前端不持有密钥原值也能改其它字段。

约定：
- 下发：非空的密钥值 → MASK（"******"）；空值原样返回（区分「没配」与「配了」）。
- 写入：入参某路径的值等于 MASK，且库中同路径存在非空值 → 沿用库中值；
  否则按入参字面处理（用户新填的值、清空都照常生效）。

实现约束：全部是纯函数，输入输出都是普通容器。禁止为了脱敏去改 ORM 对象上的
JSON 列——会话随后一旦再 commit（例如紧随其后的 log_operation），占位符就会被
写进库，密钥当场丢失。需要下发脱敏结果时一律用 masked_environment() 构造副本。
"""
import re
from copy import deepcopy
from typing import Any

from .. import schemas

MASK = "******"

# 环境上承载凭证的五个 JSON 列（与 EnvironmentOut 字段名一致）
SECRET_FIELDS = ("db_config", "login_config", "notify_config", "common_headers", "cipher_config")

_DB_SECRET_RE = re.compile(r"pass|pwd", re.I)
# login_config 顶层的 token_jsonpath / auth_header_name 等不是密钥，只拦明确的凭证名
_LOGIN_TOP_SECRET_RE = re.compile(r"pass|pwd|secret|credential|private[_-]?key|access[_-]?key|api[_-]?key", re.I)
# login_body 是被测系统登录接口的请求体，键名由对方决定，按常见口令字段名识别
_LOGIN_BODY_SECRET_RE = re.compile(r"pass|pwd|secret|credential|token", re.I)
_NOTIFY_TOP_SECRET_RE = re.compile(r"webhook|pass|pwd|secret|credential|token|auth[_-]?code", re.I)
_NOTIFY_EMAIL_SECRET_RE = re.compile(r"pass|pwd|secret|credential|token|auth[_-]?code|key", re.I)
_HEADER_SECRET_RE = re.compile(r"auth|cookie|token|secret|credential|sign|key", re.I)


def _mask_by_key(value: Any, pattern: re.Pattern[str]) -> Any:
    """按键名把非空字符串值替换成占位符；返回新容器，不改入参。"""
    if isinstance(value, dict):
        return {
            k: (MASK if isinstance(v, str) and v and pattern.search(str(k)) else _mask_by_key(v, pattern))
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
    if field == "common_headers":
        return _mask_by_key(value, _HEADER_SECRET_RE)
    if field == "cipher_config":
        if isinstance(value, dict):
            # 公钥不是密钥，原样保留；只遮私钥
            for pair in value.get("key_pairs") or []:
                if isinstance(pair, dict) and pair.get("private_key"):
                    pair["private_key"] = MASK
        return value
    return value


def restore_masked(current: Any, incoming: Any) -> Any:
    """把入参里的占位符按同路径还原成库中的值，返回新值。

    dict 按键对齐；list 逐项对齐，元素是带 name 的对象时按 name 对齐
    （密钥对列表增删、调序后仍能对上各自的原值）。库中没有对应非空值时，
    占位符按字面保留。"""
    if isinstance(incoming, str):
        if incoming == MASK and isinstance(current, str) and current:
            return current
        return incoming
    if isinstance(incoming, dict):
        cur_dict: dict[str, Any] = current if isinstance(current, dict) else {}
        return {k: restore_masked(cur_dict.get(k), v) for k, v in incoming.items()}
    if isinstance(incoming, list):
        cur_list: list[Any] = current if isinstance(current, list) else []
        out: list[Any] = []
        for item in incoming:
            prior = None
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                name = item["name"]
                prior = next(
                    (c for c in cur_list if isinstance(c, dict) and c.get("name") == name),
                    None,
                )
            elif len(out) < len(cur_list):
                prior = cur_list[len(out)]
            out.append(restore_masked(prior, item))
        return out
    return incoming


def restore_environment_update(current: Any, payload: dict[str, Any]) -> dict[str, Any]:
    """给 EnvironmentUpdate 的 model_dump 结果补回占位符对应的原值（只处理出现的列）。"""
    out = dict(payload)
    for field in SECRET_FIELDS:
        if field in out and out[field] is not None:
            out[field] = restore_masked(getattr(current, field, None), out[field])
    return out


def masked_environment(obj: Any) -> "schemas.EnvironmentOut":
    """由环境 ORM 对象构造脱敏后的 EnvironmentOut 副本（不触碰 ORM 对象本身）。"""
    data = schemas.EnvironmentOut.model_validate(obj).model_dump()
    for field in SECRET_FIELDS:
        data[field] = mask_environment_config(field, data[field])
    return schemas.EnvironmentOut(**data)
