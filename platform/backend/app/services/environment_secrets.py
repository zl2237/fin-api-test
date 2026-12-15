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
from typing import Any

from .. import schemas

# 哪些字段算密钥、下发时怎么遮，规则在 core/secret_fields.py——落库加密用的是同一份。
# 这里原样转出去，调用方的导入不用改
from .. import models
from ..core import secret_box
from ..core.secret_fields import MASK, SECRET_FIELDS, mask_environment_config  # noqa: F401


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


def _has_sealed(value: Any) -> bool:
    if secret_box.is_sealed(value):
        return True
    if isinstance(value, dict):
        return any(_has_sealed(item) for item in value.values())
    if isinstance(value, list):
        return any(_has_sealed(item) for item in value)
    return False


def environments_with_unopenable_secrets(db) -> list[tuple[int, str, list[str]]]:
    """读出来之后配置里还留着密文的环境：[(环境 id, 环境名, [列名, …])]。

    口令没配、换了、或库里换进了别人的备份时会用到。应用照常启动、下发时照样是 ******，
    从界面上看不出来——启动自查按它报出是哪几条环境（scripts/encrypt_secrets.py --check 同样）"""
    columns = [getattr(models.Environment, name) for name in SECRET_FIELDS]
    broken = []
    for env_id, name, *configs in db.query(models.Environment.id, models.Environment.name, *columns).all():
        left = [field for field, config in zip(SECRET_FIELDS, configs) if _has_sealed(config)]
        if left:
            broken.append((env_id, name, left))
    return broken


def masked_environment(obj: Any, config_warnings: list[str] | None = None) -> "schemas.EnvironmentOut":
    """由环境 ORM 对象构造脱敏后的 EnvironmentOut 副本（不触碰 ORM 对象本身）。

    config_warnings：刚保存的那次响应带上类型校验的警告清单（services/environment_config.py）；
    列表 / 详情查询不带，为空。"""
    data = schemas.EnvironmentOut.model_validate(obj).model_dump()
    for field in SECRET_FIELDS:
        data[field] = mask_environment_config(field, data[field])
    if config_warnings:
        data["config_warnings"] = config_warnings
    return schemas.EnvironmentOut(**data)
