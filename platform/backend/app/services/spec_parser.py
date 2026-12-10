"""接口定义解析服务：从 Swagger/OpenAPI/HAR 提取字段、生成接口编码。

从 routers/apis.py 提取，消除路由层过载。被 apis.py 和 har_parser.py 共用。
"""
import json
from typing import Any

from .. import schemas


def path_to_code(path: str, method: str) -> str:
    """路径转接口编码：/api/order/create -> order_create_post

    取最后两段路径拼接，附加 method 后缀。跳过 {param} 形式的路径参数段。
    """
    parts = [p for p in path.strip("/").split("/") if p and not p.startswith("{")]
    if len(parts) >= 2:
        code = "_".join(parts[-2:])
    elif parts:
        code = parts[-1]
    else:
        code = "api"
    return f"{code}_{method.lower()}"


def unique_code(path: str, method: str, taken) -> str:
    """生成不冲突的接口编码：path_to_code 基线，被占用时逐级向前多取一段路径。

    同一系统常有「前缀不同、尾部相同」的接口（/api/Customer/Policy/policyPage
    与 /api/Home/Policy/policyPage 最后两段相同），基线编码相同；占用者是别的
    接口时向前多取一段区分（home_policy_policypage_post），全路径仍冲突则加
    数字后缀。taken：占用判断，set（in 判断）或 callable（code -> bool）。
    """
    if isinstance(taken, (set, frozenset)):
        def _taken(c: str) -> bool:
            return c in taken
    else:
        _taken = taken

    parts = [p for p in path.strip("/").split("/") if p and not p.startswith("{")]
    suffix = f"_{method.lower()}"
    for n in range(2, len(parts) + 1):  # 基线 = 最后两段，与 path_to_code 一致
        cand = "_".join(parts[-n:]) + suffix
        if not _taken(cand):
            return cand
    base = ("_".join(parts) if parts else "api") + suffix
    i = 2
    while _taken(f"{base}_{i}"):
        i += 1
    return f"{base}_{i}"


def resolve_ref(ref: str, spec: dict) -> dict:
    """解析 $ref 引用，支持 #/components/schemas、#/components/parameters、#/definitions"""
    if not ref:
        return {}
    parts = ref.lstrip("#/").split("/")
    cur: Any = spec
    for p in parts:
        if p in ("components", "schemas", "parameters", "definitions"):
            cur = cur.get(p, {}) if isinstance(cur, dict) else {}
            continue
        cur = cur.get(p, {}) if isinstance(cur, dict) else {}
    return cur if isinstance(cur, dict) else {}


def swagger_type_to_field_type(swagger_type: str) -> str:
    """Swagger type 映射到平台 field_type"""
    mapping = {
        "string": "string",
        "integer": "int",
        "number": "string",
        "boolean": "bool",
        "array": "array",
        "object": "object",
    }
    return mapping.get(swagger_type, "string")


def pick_default_value(node: Any) -> Any:
    """从 OpenAPI schema/parameter 节点按优先级提取默认值：
    default > example(单数) > examples(复数,取第一个value) > enum[0] > ""
    覆盖 OpenAPI 3.0 的多种示例写法。
    """
    if not isinstance(node, dict):
        return ""
    val: Any = node.get("default")
    if val is not None:
        return val
    val = node.get("example")
    if val is not None:
        return val
    # OpenAPI 3.0 examples（复数）：{"examples": {"foo": {"value": ...}}}
    examples = node.get("examples")
    if isinstance(examples, dict) and examples:
        first = next(iter(examples.values()))
        if isinstance(first, dict) and "value" in first:
            return first["value"]
        if first is not None:
            return first
    # 枚举类型取第一个值作为示例
    enum_vals = node.get("enum")
    if isinstance(enum_vals, list) and enum_vals:
        return enum_vals[0]
    return ""


def coerce_default(default_value: Any, field_type: str) -> str:
    """将默认值统一为字符串；array/object 用 JSON 序列化"""
    if default_value == "" or default_value is None:
        return ""
    if field_type in ("array", "object") and not isinstance(default_value, str):
        return json.dumps(default_value, ensure_ascii=False)
    return str(default_value)


class SpecShapeError(ValueError):
    """OpenAPI 文档里某一项不是它该有的形状。调用方（导入端点）转成 400，说清是哪里。"""


def kind_of(value: Any) -> str:
    """这个值是什么形状（拼进给用户看的话里）"""
    if value is None:
        return "空"
    if isinstance(value, dict):
        return "对象"
    if isinstance(value, list):
        return "列表"
    if isinstance(value, str):
        return "字符串"
    return type(value).__name__


def _mapping(value: Any, what: str) -> dict:
    """这一项应当是对象（或空）：是就原样返回，不是就报格式不对"""
    if value is None or value == "":
        return {}
    if not isinstance(value, dict):
        raise SpecShapeError(f"{what} 应是对象，实际是{kind_of(value)}")
    return value


def _type_name(value: Any) -> str:
    """schema 的 type：OpenAPI 3.1 可以写成列表（可空类型 ["string", "null"]），取第一个"""
    if isinstance(value, list):
        value = value[0] if value else "string"
    return value if isinstance(value, str) else "string"


LABEL_MAX = 100      # api_fields.label 的列宽


def _text(value: Any) -> str:
    """文档里的文本项：不是字符串的（数字、对象）转成字符串，不让它一路炸到 500"""
    if value is None:
        return ""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _label(*candidates: Any) -> str:
    """字段的中文名：取第一个非空的候选，转成文本、截到列宽。它直接取自文档里的 description，
    正常的 OpenAPI 里超过 100 字符的很常见——原样入库的话，MySQL 严格模式下整批导入失败，
    而用户改不了文档（全文留在备注里）"""
    for candidate in candidates:
        text = _text(candidate).strip()
        if text:
            return text[:LABEL_MAX]
    return ""


def extract_fields_from_spec(info: dict, spec: dict, is_v3: bool) -> tuple:
    """从 OpenAPI/Swagger 操作定义中提取字段：
    1. parameters（query/path/cookie/formData，跳过 header）→ 有默认值才导入
    2. requestBody body schema 的 properties → 有默认值才导入
    默认值来源优先级：
      property 自身: default > example(单数) > examples(复数) > enum[0]
      body 字段额外回退: schema 顶层 example（完整请求体示例对象）中对应 key 的值
    无默认值（空字符串/None）的字段不导入。
    返回 (fields, is_array_body)：is_array_body 标记请求体本身是否为数组类型。
    """
    fields: list = []
    sort_order = 0
    seen_keys: set = set()
    is_array_body = False

    # ---- 1. 提取 parameters（query/path/cookie/formData，跳过 header）----
    parameters = info.get("parameters")
    if parameters is not None and not isinstance(parameters, list):
        raise SpecShapeError(f"parameters 应是列表，实际是{kind_of(parameters)}")
    for param in parameters or []:
        if not isinstance(param, dict):
            continue
        # v3: parameter 可能 $ref 引用 #/components/parameters/{name}
        if "$ref" in param:
            param = resolve_ref(param["$ref"], spec)
            if not param:
                continue
        loc = param.get("in", "query")
        # 跳过 header 参数（由环境配置/headers_template 管理，不作为业务字段导入）
        if loc == "header":
            continue
        name = param.get("name")
        if not name or name in seen_keys:
            continue
        # schema 来源：v3 在 param.schema（可能 $ref），v2 直接平铺在 param 上
        if is_v3:
            pschema = _mapping(param.get("schema") or {}, f"参数 {name} 的 schema")
            if "$ref" in pschema:
                pschema = resolve_ref(pschema["$ref"], spec)
            swagger_type = _type_name(pschema.get("type", "string"))
            # 默认值：优先 parameter 顶层 example/examples，再回退 schema
            default_value = pick_default_value(param)
            if default_value == "":
                default_value = pick_default_value(pschema)
        else:
            # Swagger 2.0: type/default/example 直接在 param 上
            swagger_type = _type_name(param.get("type", "string"))
            default_value = pick_default_value(param)
        field_type = swagger_type_to_field_type(swagger_type)
        coerced = coerce_default(default_value, field_type)
        # 只导入有默认值的参数
        if not coerced:
            continue
        description = _text(param.get("description"))
        fields.append(schemas.ApiFieldIn(
            key=name,
            label=_label(description, param.get("title")),
            field_type=field_type,
            required=bool(param.get("required", False)),
            default_value=coerced,
            remark=f"{loc}参数" + (f"：{description}" if description else ""),
            sort_order=sort_order,
        ))
        seen_keys.add(name)
        sort_order += 1

    # ---- 2. 提取 requestBody body 字段 ----
    schema = None
    json_content = None
    if is_v3:
        request_body = _mapping(info.get("requestBody"), "requestBody")
        content = _mapping(request_body.get("content"), "requestBody.content")
        # 优先 application/json，回退第一个 media type
        json_content = content.get("application/json")
        if not json_content:
            for _mc in content.values():
                json_content = _mc
                break
        if json_content is not None and not isinstance(json_content, dict):
            raise SpecShapeError(f"requestBody 的内容定义应是对象，实际是{kind_of(json_content)}")
        if json_content:
            schema = _mapping(json_content.get("schema"), "requestBody 的 schema")
    else:
        for param in parameters or []:
            if isinstance(param, dict) and param.get("in") == "body":
                schema = _mapping(param.get("schema"), "请求体的 schema")
                break

    if schema:
        if "$ref" in schema:
            schema = resolve_ref(schema["$ref"], spec)
        # body 本身是数组时（type=array），字段定义在 items.properties 中
        # 例如：POST /api/finance/receiveInvoice/invoiceAdd 的 body 是 [{...}]
        if schema.get("type") == "array" and "items" in schema:
            is_array_body = True
            items = _mapping(schema.get("items"), "请求体数组的 items")
            if "$ref" in items:
                items = resolve_ref(items["$ref"], spec)
            schema = items
        properties = _mapping(schema.get("properties"), "schema.properties")
        required = schema.get("required")
        required_keys = set(required) if isinstance(required, list) else set()
        # schema 顶层 example（完整请求体示例对象）作为字段默认值回退源
        # body 是数组时，example 也可能是数组，取第一个元素作为回退源
        schema_example = schema.get("example")
        if not isinstance(schema_example, dict):
            schema_example = {}
        # v3 media type 级别的 example 也作为回退源，同样处理数组情况
        media_example = json_content.get("example") if json_content else None
        if isinstance(media_example, list) and media_example:
            media_example = media_example[0] if isinstance(media_example[0], dict) else {}
        elif not isinstance(media_example, dict):
            media_example = {}
        for key, prop in properties.items():
            if key in seen_keys:
                continue
            if prop is True:                       # OpenAPI 3.1 的布尔 schema：true 表示什么类型都行
                prop = {}
            if prop is False:                      # false 表示这个属性不该出现
                continue
            if not isinstance(prop, dict):
                raise SpecShapeError(f"属性 {key} 应是对象，实际是{kind_of(prop)}")
            if "$ref" in prop:
                prop = resolve_ref(prop["$ref"], spec)
            # 3.1 的可空类型写法是列表（["string", "null"]）：和参数一样先取第一个
            field_type = swagger_type_to_field_type(_type_name(prop.get("type", "string")))
            # 默认值：property 自身 > schema 顶层 example[key] > media type example[key]
            default_value = pick_default_value(prop)
            if default_value == "" and key in schema_example:
                default_value = schema_example[key]
            if default_value == "" and key in media_example:
                default_value = media_example[key]
            coerced = coerce_default(default_value, field_type)
            # body 字段是请求体核心结构，无论是否有默认值都导入（默认值可空）；
            # query/path 等参数才适用"有默认值才导入"规则
            description = _text(prop.get("description"))
            fields.append(schemas.ApiFieldIn(
                key=key,
                label=_label(description, prop.get("title")),
                field_type=field_type,
                required=key in required_keys,
                default_value=coerced,
                remark=description,
                sort_order=sort_order,
            ))
            seen_keys.add(key)
            sort_order += 1

    return fields, is_array_body
