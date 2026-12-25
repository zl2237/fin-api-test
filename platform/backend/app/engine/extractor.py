"""后置提取器 v2：从响应或数据库提取变量到节点命名空间注册表。

规则格式：
1. 响应体提取（默认）：{"name": "order_id", "json_path": "$.data.order_id"}
2. 数据库提取：{"name": "order_id", "source": "db",
   "sql": "SELECT order_id FROM sys_order WHERE bl_no={{n_create.bl_no}}", "field": "order_id"}
   - SQL 变量引用为 {{节点.变量}} 占位（旧 ${xxx} 废止）
   - field 可选，未指定取首行首列
   - 查询无结果时按 retry/interval 重查（被测系统接口返回后异步落库，
     提取立即执行常查不到；SQL 错误/引用失败不重试——重试无意义）

提取结果实时写入注册表本节点命名空间：同节点后续规则可经 {{本节点.变量}} 引用。

未取到（jsonpath 未命中 / SQL 执行失败 / 查询无结果 / 值为 NULL 等）时结果值为
{"__error__": 原因}：DagExecutor 据此判节点失败，报告提取页与失败通知据此展示原因
（此前静默 None，SQL 写错也无从排查）。注册表仍写 None，下游 {{引用}} 口径不变。

可选提取（rule.optional，2026-11-16）：字段时有时无的容错口径——未取到不判
节点失败、不进失败通知，提取结果改标 {"__miss__": 原因, "optional": true}
（报告页灰显）；注册表仍写 None，下游引用/断言按「无值」自行消化。
默认 optional 未标记 = 维持硬失败语义，存量用例零变化。

列表转映射（source=list_match，2026-12-18）：{"name": "cost_dict", "source": "list_match",
  "json_path": "$.data.list", "key_field": "cost_name", "value_field": "cost_id"}
把列表响应转成 {key_field值: value_field值} 映射（如 中文费用名→cost_id），
供参数 translate 来源按中文查编码。查表接口由用例编排的节点发起（本规则只做
纯转换），重名条目后者覆盖；key/value 为空的条目跳过。

db 提取整列（all=true，2026-12-21）：{"name": "fee_ids", "source": "db",
  "sql": "SELECT ... WHERE order_id='{{n_q.order_id}}' ORDER BY id", "field": "order_self_fee_id", "all": true}
返回整列值列表（如按单据查 sys_order_self_fee 的费用 id / symbol）；field 必填
（单值口径的「首行首列」无法成列），查询无结果仍按 retry/interval 重查后报错。
同一查询的 id 列与 symbol 列各提取一条、排序一致即按下标一一对应。
"""
from typing import Any
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from jsonpath_ng import parse

from . import waits
from .param_resolver import render_placeholders
from .variables import ReferenceError, VariableRegistry

EXTRACT_ERROR_KEY = "__error__"
EXTRACT_MISS_KEY = "__miss__"


def _err(reason: str) -> dict[str, Any]:
    return {EXTRACT_ERROR_KEY: reason}


def _db_value(v: Any) -> Any:
    """DB 驱动还原的 Python 对象 → JSON 可序列化值。

    extracted_vars 与步骤记录落库都是 JSON：pymysql 会把 DECIMAL/DATETIME/DATE/TIME/BLOB
    还原成 Decimal/datetime/date/timedelta/bytes，原样塞进提取结果会在落库时
    「Object of type Decimal is not JSON serializable」（2026-12-25 费用更新实测踩中）。
    """
    if v is None or isinstance(v, (str, int, float, bool)):
        return v
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    if isinstance(v, (datetime, date, time)):
        return v.isoformat()
    if isinstance(v, timedelta):
        total = int(round(v.total_seconds()))
        h, rem = divmod(abs(total), 3600)
        m, s = divmod(rem, 60)
        return f"{'-' if total < 0 else ''}{h:02d}:{m:02d}:{s:02d}"
    if isinstance(v, (bytes, bytearray)):
        return v.decode("utf-8", errors="replace")
    return v


def is_extract_error(v: Any) -> bool:
    return isinstance(v, dict) and EXTRACT_ERROR_KEY in v


def is_extract_miss(v: Any) -> bool:
    return isinstance(v, dict) and EXTRACT_MISS_KEY in v


def soften_optional_extracts(extracted: dict[str, Any], rules: list[dict] | None) -> dict[str, Any]:
    """可选提取软化（就地改写）：optional 规则的 {__error__} 改标 {__miss__}。

    之后 is_extract_error 不再命中 → 节点不因它失败、失败通知不收录；
    报告页据 __miss__ 灰显「未取到（可选）」。提取成功/必选规则原样不动。
    """
    optional_names = {r.get("name") for r in rules or []
                      if r.get("optional") and r.get("name")}
    if not optional_names:
        return extracted
    for name, val in extracted.items():
        if name in optional_names and is_extract_error(val):
            extracted[name] = {EXTRACT_MISS_KEY: val.get(EXTRACT_ERROR_KEY),
                               "optional": True}
    return extracted


def _clip(s: Any, n: int = 300) -> str:
    t = str(s).strip()
    return t if len(t) <= n else t[:n] + "…"


class Extractor:
    def __init__(self, db_client=None, retry: int = 0, interval: float = 1):
        self.db_client = db_client
        # DB 提取「查询无结果」的重查次数与间隔：复用环境级失败重试配置
        # （node_retry_count / node_retry_interval），与请求层重试同动机——
        # 被测系统异步落库导致的瞬时查不到，稍后重查即可恢复
        self.retry = max(0, retry)
        self.interval = max(0.1, interval)

    def extract(self, response: Any, rules: list[dict], registry: VariableRegistry,
                self_node: str) -> dict[str, Any]:
        """执行提取规则，产出 {变量名: 值} 并实时注册进本节点命名空间。

        未取到的变量值为 {"__error__": 原因}（is_extract_error 可判）；注册表写 None。
        """
        extracted: dict[str, Any] = {}
        for rule in rules or []:
            name = rule.get("name")
            if not name:
                continue
            if rule.get("source", "response") == "db":
                val = self._extract_from_db(rule, registry, self_node)
            elif rule.get("source") == "list_match":
                val = self._extract_list_match(response, rule)
            else:
                val = self._extract_from_response(response, rule)
            extracted[name] = val
            # 实时注册：同节点后续规则的 {{本节点.name}} 可引用刚提取的值；
            # 失败时写 None 而非错误对象，下游引用语义保持「无值」
            registry.write(self_node, name, None if is_extract_error(val) else val)
        return extracted

    def _extract_from_response(self, response: Any, rule: dict) -> Any:
        json_path = (rule.get("json_path") or "").strip()
        if not json_path:
            return _err("未配置 jsonpath")
        try:
            matches = parse(json_path).find(response)
        except Exception as e:
            return _err(f"jsonpath 语法错误：{_clip(e, 120)}")
        if not matches:
            return _err(f"jsonpath 未命中：{json_path}")
        # all=true：多命中全要（如 $.data[*].order_self_fee_id → 费用 id 列表）
        if rule.get("all"):
            return [m.value for m in matches]
        return matches[0].value

    def _extract_list_match(self, response: Any, rule: dict) -> Any:
        """列表转映射（{key_field值: value_field值}）：translate 来源的查表字典。"""
        json_path = (rule.get("json_path") or "").strip()
        key_field = (rule.get("key_field") or "").strip()
        value_field = (rule.get("value_field") or "").strip()
        if not json_path or not key_field or not value_field:
            return _err("list_match 需要配置 json_path、key_field、value_field")
        try:
            matches = parse(json_path).find(response)
        except Exception as e:
            return _err(f"jsonpath 语法错误：{_clip(e, 120)}")
        if not matches:
            return _err(f"jsonpath 未命中：{json_path}")
        items = matches[0].value
        if not isinstance(items, list):
            return _err(f"jsonpath 取到的不是数组（list_match 需要列表响应：{json_path}）")
        out: dict[str, Any] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            k, v = item.get(key_field), item.get(value_field)
            if k is None or v is None:
                continue  # key/value 缺失的条目不进映射（脏数据不拦截整表）
            out[str(k)] = v  # 重名条目后者覆盖
        if not out:
            return _err(f"列表 {len(items)} 项中没有可用的 {key_field}/{value_field} 对")
        return out

    def _extract_from_db(self, rule: dict, registry: VariableRegistry, self_node: str) -> Any:
        if not self.db_client:
            return _err("环境未配置数据库连接")
        sql = (rule.get("sql") or "").strip()
        if not sql:
            return _err("SQL 为空")
        try:
            rows = self.db_client.query(render_placeholders(sql, registry))
        except ReferenceError as e:
            return _err(f"引用取值失败：{_clip(e, 200)}")
        except Exception as e:
            return _err(f"SQL 执行失败：{_clip(e)}")
        # 查询无结果：被测系统接口返回后异步落库（如发起付款需求写 sys_pay_demand），
        # 按配置间隔重查；SQL 本身已执行成功，语法错误不会走到这里
        attempts = 0
        while not rows and attempts < self.retry:
            attempts += 1
            if waits.pause(self.interval):
                break  # 这条执行被取消：不再重查，按「查询无结果」收尾
            try:
                rows = self.db_client.query(render_placeholders(sql, registry))
            except Exception:
                rows = []
        if not rows:
            suffix = f"（含重查 {attempts} 次）" if attempts else ""
            return _err(f"查询无结果{suffix}")
        # field 去除首尾空格，避免配置 "audit_id " 带空格导致取不到值
        field = (rule.get("field") or "").strip() or None
        # all=true：整列全要（同一查询的 id 列 / symbol 列各提取一条、排序一致即按下标对齐）；
        # field 必填——单值口径的「首行首列」无法成列。查询无结果的重查逻辑对整列同样适用
        if rule.get("all"):
            if not field:
                return _err("db 提取 all=true 需要配置 field")
            first = rows[0]
            if not isinstance(first, dict):
                return _err("db 提取 all=true 需要 field（结果行不是字典）")
            if field not in first:
                cols = ", ".join(list(first)[:8])
                return _err(f"结果列无 {field}（可用列：{cols}）")
            return [_db_value(r.get(field)) for r in rows]
        first = rows[0]
        if isinstance(first, dict):
            if field:
                if field not in first:
                    cols = ", ".join(list(first)[:8])
                    return _err(f"结果列无 {field}（可用列：{cols}）")
                val = _db_value(first[field])
            else:
                val = _db_value(next(iter(first.values()))) if first else None
        else:
            val = _db_value(first)
        if val is None:
            return _err("结果值为 NULL")
        return val
