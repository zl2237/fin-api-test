"""环境配置的类型校验（R4：先只警告不拦截）。

环境的五个 JSON 配置列照旧按 dict 原样存取；这里只在保存时把配置对照
schemas 里的 Spec 模型（_EnvConfigSpec 一族）验一遍，产出人话警告清单，
随保存响应（EnvironmentOut.config_warnings）返回。类型不对的值原样入库，
由使用处兜底——test-db 点名端口不是整数、引擎对端口各有兜底。

口径（与 schemas._EnvConfigSpec 的注释同一份约定）：
- extra="allow"：未认识的键不报错、原样保留；顶层未认识的键进警告
  （键名写错的值引擎根本不读，存进去是个安静的大坑）
- login_body / common_headers 的键由被测系统决定：不做未知键警告，值不校验
- 密钥字段（标注 Secret()）不参与类型校验：口令可以是任何标量（数字写法的
  口令是既有事实），密钥识别走 core/secret_fields 的键名规则，对账靠测试
"""
from typing import Any, Mapping

from pydantic import BaseModel, ValidationError

from .. import schemas

# 每个配置列：Spec 模型 + 免做未知键警告的子键（键名由被测系统决定的部分）
_SPECS: dict[str, tuple[type[BaseModel], frozenset[str]]] = {
    "db_config": (schemas.DbConfigSpec, frozenset()),
    "login_config": (schemas.LoginConfigSpec, frozenset({"login_body"})),
    "notify_config": (schemas.NotifyConfigSpec, frozenset()),
    "cipher_config": (schemas.CipherConfigSpec, frozenset()),
}

# pydantic 错误 type → 一句中文（只收会出现的几类，其余给原文兜底措辞）
_TYPE_TEXT = {
    "int_type": "应为整数",
    "int_parsing": "应为整数",
    "bool_type": "应为布尔值",
    "bool_parsing": "应为布尔值",
    "string_type": "应为字符串",
    "list_type": "应为数组",
    "dict_type": "应为对象",
}


def _error_text(err: Mapping[str, Any]) -> str:
    text = _TYPE_TEXT.get(err.get("type", ""))
    if not text:
        text = str(err.get("msg") or "值不合法")
    ctx = err.get("ctx") or {}
    if ctx:
        detail = "、".join(f"{k}={v}" for k, v in ctx.items())
        text = f"{text}（{detail}）"
    return text


def _loc_label(err: Mapping[str, Any], base: str) -> str:
    label = base
    for seg in err["loc"]:
        label += f"[{seg}]" if isinstance(seg, int) else f".{seg}"
    return label


def environment_config_warnings(payload: dict) -> list[str]:
    """对照 Spec 模型验一份环境配置入参，返回人话警告清单（不抛错、不拦保存）。"""
    warnings: list[str] = []
    for field, (spec, exempt) in _SPECS.items():
        value = payload.get(field)
        if value in (None, {}):
            continue
        if not isinstance(value, dict):
            warnings.append(f"{field} 应该是对象（现在是 {type(value).__name__}），保存的值按原样入库")
            continue
        try:
            spec.model_validate(value)
        except ValidationError as e:
            for err in e.errors():
                warnings.append(f"{_loc_label(err, field)}：{_error_text(err)}")
        for key in value:
            if key not in spec.model_fields and key not in exempt:
                warnings.append(f"{field} 里未认识的键「{key}」：引擎不读它，请确认是否拼写有误")
    return warnings
