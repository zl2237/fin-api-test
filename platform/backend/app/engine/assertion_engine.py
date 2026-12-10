"""
断言引擎。

支持类型：
- json_path_equals              JSON Path 取值等于期望
- json_path_not_equals          JSON Path 取值不等于期望
- json_path_contains            JSON Path 取值包含期望（字符串/列表）
- json_path_exists              JSON Path 路径存在
- json_path_not_empty           JSON Path 取值非空
- json_path_match_regex         JSON Path 取值匹配正则
- json_path_type_equals         JSON Path 取值类型校验（string/int/bool/array/object/null）
- response_status_equals        HTTP 状态码等于期望
- response_time_less_than       响应时间小于期望(ms)
- db_query_equals               数据库查询指定字段等于期望（支持 field 参数取单值）
- db_query_not_equals           数据库查询指定字段不等于期望
- db_query_not_empty            数据库查询结果非空
- db_query_count_equals         数据库查询行数等于期望
- db_query_count_greater_than   数据库查询行数大于期望
- db_query_count_less_than      数据库查询行数小于期望
- db_vs_jsonpath_equals         DB查询值 等于 响应JSON Path取值（DB值与响应值交叉校验）
- db_vs_jsonpath_not_equals     DB查询值 不等于 响应JSON Path取值
- response_sign_verify          响应验签：按 Fastjson2 规则重建待签串，RSA2 公钥校验

DB 断言支持 retry_count / retry_interval 参数，用于应对异步落库场景。
response_sign_verify 的密钥材料来自环境 cipher_config（执行器注入 cipher_ctx），
密钥对名称解析顺序：断言 key > 接口加密配置的 key > 环境第一对。
"""
import re
from typing import Any

from jsonpath_ng import parse

from . import waits
from .param_resolver import render_placeholders, resolve_param
from .variables import ReferenceError, VariableRegistry

# 默认文案里一个值最多写这么多字符。文案本身要落进 500 字符的列（assertion_records.message）：
# 把整个列表 / 对象写进去，看报告的人用不上，MySQL 严格模式下这一步还会因为文案超长落不了库
_BRIEF_LIMIT = 200
_MESSAGE_MAX_CHARS = 500


def _brief(value: Any) -> str:
    """文案里一个值的写法：短的照写，长的只写开头并注明原长；空串写成 ''，免得文案以空白结尾"""
    text = value if isinstance(value, str) and value else repr(value)
    return text if len(text) <= _BRIEF_LIMIT else f"{text[:_BRIEF_LIMIT]}…（共 {len(text)} 字符）"



class AssertionEngine:
    """断言引擎 v2（2026-09-30 参数模型）。

    - expected 四来源：{"source": constant|func|ref|sql, ...} spec 经 resolve_param
      求值；裸标量（数字/字符串字面量）按常量处理。期望求值失败 = 断言失败
      （message 带引用链），不让单条断言异常打断整个节点
    - DB 断言 SQL 的变量引用为 {{节点.变量}} 占位（旧 ${xxx} 废止），
      占位取值失败 = 断言失败（原因可见）
    - 每种断言都有默认文案：rule 里的 message 留空时写一句「期望什么、实际什么」，
      报告的消息列和失败通知不用人再去对比期望值 / 实际值两列
    """

    def __init__(self, registry: VariableRegistry, db_client=None, self_node: str = "",
                 cipher_ctx: dict | None = None):
        self.registry = registry
        self.db_client = db_client
        self.self_node = self_node
        # response_sign_verify 的密钥上下文：{"key_pairs": {名称: {public_key, private_key}},
        # "default_key": 接口加密配置引用的密钥名}；由执行器按节点生效环境构建注入
        self.cipher_ctx = cipher_ctx

    def _eval_expected(self, rule: dict, label: str):
        """期望值求值：spec → resolve_param；裸值常量。返回 (值, 失败原因)。"""
        raw = rule.get("expected")
        if isinstance(raw, dict) and raw.get("source"):
            try:
                return resolve_param(label, raw, registry=self.registry,
                                     self_node=self.self_node, db_client=self.db_client), None
            except (ReferenceError, ValueError, Exception) as e:
                return None, f"期望值解析失败: {e}"
        return raw, None

    def evaluate_all(
        self,
        response_body: Any,
        status_code: int,
        response_time_ms: int,
        rules: list[dict],
    ) -> list[dict]:
        results = []
        for rule in rules or []:
            results.append(self._evaluate(response_body, status_code, response_time_ms, rule))
        return results

    def _evaluate(self, response_body, status_code, response_time_ms, rule: dict) -> dict:
        rule_type = rule.get("type")
        message = rule.get("message", "")

        if rule_type == "json_path_equals":
            actual = self._jsonpath_get(response_body, rule.get("path") or "")
            expected, err = self._eval_expected(rule, "assertion:json_path_equals.expected")
            if err:
                return self._pack(False, rule_type, None, None, (message or rule.get("path") or "") + f" [{err}]")
            return self._pack(actual == expected, rule_type, actual, expected,
                              message or f"{rule.get('path')} 期望 {_brief(expected)}, 实际 {_brief(actual)}")

        if rule_type == "json_path_not_equals":
            actual = self._jsonpath_get(response_body, rule.get("path") or "")
            expected, err = self._eval_expected(rule, "assertion:json_path_not_equals.expected")
            if err:
                return self._pack(False, rule_type, None, None, (message or "") + f" [{err}]")
            return self._pack(actual != expected, rule_type, actual, expected,
                              message or f"{rule.get('path')} 不应等于 {_brief(expected)}, 实际 {_brief(actual)}")

        if rule_type == "json_path_contains":
            actual = self._jsonpath_get(response_body, rule.get("path") or "")
            expected, err = self._eval_expected(rule, "assertion:json_path_contains.expected")
            if err:
                return self._pack(False, rule_type, None, None, (message or "") + f" [{err}]")
            passed = expected in actual if actual is not None else False
            return self._pack(passed, rule_type, actual, expected,
                              message or f"{rule.get('path')} 期望包含 {_brief(expected)}, 实际 {_brief(actual)}")

        if rule_type == "json_path_exists":
            actual = self._jsonpath_get(response_body, rule.get("path") or "")
            passed = actual is not None
            return self._pack(passed, rule_type, actual, "exists",
                              message or f"{rule.get('path')} 应存在，实际{'存在' if passed else '不存在'}")

        if rule_type == "json_path_not_empty":
            actual = self._jsonpath_get(response_body, rule.get("path") or "")
            passed = bool(actual) or actual == 0 or actual is False
            return self._pack(passed, rule_type, actual, "not_empty",
                              message or f"{rule.get('path')} 应非空, 实际 {_brief(actual)}")

        if rule_type == "json_path_match_regex":
            actual = self._jsonpath_get(response_body, rule.get("path") or "")
            # 兼容两代配置：旧版 pattern 字段 / 新版期望值列（四来源 spec 或字面量正则）
            pattern = rule.get("pattern")
            if pattern in (None, ""):
                pattern, perr = self._eval_expected(rule, "assertion:json_path_match_regex.pattern")
                if perr:
                    return self._pack(False, rule_type, None, None, (message or "") + f" [{perr}]")
            passed = bool(re.search(str(pattern), str(actual))) if actual is not None else False
            return self._pack(passed, rule_type, actual, pattern,
                              message or f"{rule.get('path')} 期望匹配正则 /{pattern}/, 实际 {_brief(actual)}")

        if rule_type == "json_path_type_equals":
            actual = self._jsonpath_get(response_body, rule.get("path") or "")
            expected_type, terr = self._eval_expected(rule, "assertion:json_path_type_equals.expected")
            if terr:
                return self._pack(False, rule_type, None, None, (message or "") + f" [{terr}]")
            expected_type = str(expected_type) if expected_type not in (None, "") else "string"
            actual_type = self._python_type_name(actual)
            passed = actual_type == expected_type
            return self._pack(passed, rule_type, actual_type, expected_type, message or f"{rule.get('path')} 期望类型 {expected_type}, 实际类型 {actual_type}")

        if rule_type == "response_status_equals":
            expected, err = self._eval_expected(rule, "assertion:response_status_equals.expected")
            if err:
                return self._pack(False, rule_type, None, None, (message or "") + f" [{err}]")
            # HTTP 状态码为整数，expected 可能为字符串（前端表单输入），统一数值化比较
            try:
                passed = int(status_code) == int(expected or 0)
            except (TypeError, ValueError):
                passed = str(status_code) == str(expected)
            return self._pack(passed, rule_type, status_code, expected,
                              message or f"HTTP 状态码期望 {expected}, 实际 {status_code}")

        if rule_type == "response_time_less_than":
            expected, err = self._eval_expected(rule, "assertion:response_time_less_than.expected")
            if err:
                return self._pack(False, rule_type, None, None, (message or "") + f" [{err}]")
            try:
                threshold = float(expected)
            except (TypeError, ValueError):
                return self._pack(False, rule_type, response_time_ms, expected, message or f"期望值不是数字: {expected}")
            passed = response_time_ms < threshold
            return self._pack(passed, rule_type, response_time_ms, expected,
                              message or f"响应时间 {response_time_ms}ms {'未超过' if passed else '超过'} {expected}ms")

        if rule_type in ("db_query_equals", "db_query_not_equals", "db_query_not_empty",
                         "db_query_count_equals", "db_query_count_greater_than", "db_query_count_less_than"):
            return self._eval_db_with_retry(rule_type, rule, message)

        if rule_type in ("db_vs_jsonpath_equals", "db_vs_jsonpath_not_equals"):
            return self._eval_db_vs_jsonpath_with_retry(response_body, rule, message)

        if rule_type == "response_sign_verify":
            return self._eval_response_sign(response_body, rule, message)

        return self._pack(False, "unknown", None, None, "未知断言类型: " + str(rule_type))

    def _eval_db_with_retry(self, rule_type: str, rule: dict, message: str) -> dict:
        """DB 断言带重试：应对异步落库场景（如费用穿行）。
        retry_count 默认 0（不重试），retry_interval 默认 2 秒。
        """
        retry_count = int(rule.get("retry_count", 0))
        retry_interval = float(rule.get("retry_interval", 2))
        result = self._eval_db(rule_type, rule, message)
        for i in range(retry_count):
            if result.get("pass"):
                break
            if waits.pause(retry_interval):
                break  # 这条执行被取消：不再重试，按本次结果收尾
            result = self._eval_db(rule_type, rule, message)
        return result

    def _eval_db_vs_jsonpath_with_retry(self, response_body: Any, rule: dict, message: str) -> dict:
        """db_vs_jsonpath_equals 断言带重试。"""
        retry_count = int(rule.get("retry_count", 0))
        retry_interval = float(rule.get("retry_interval", 2))
        result = self._eval_db_vs_jsonpath(response_body, rule, message)
        for _ in range(retry_count):
            if result.get("pass"):
                break
            if waits.pause(retry_interval):
                break  # 这条执行被取消：不再重试，按本次结果收尾
            result = self._eval_db_vs_jsonpath(response_body, rule, message)
        return result

    def _eval_db(self, rule_type: str, rule: dict, message: str) -> dict:
        sql, inject_err = self._inject_extracted(rule.get("sql", ""))
        if inject_err:
            return self._pack(False, rule_type, None, rule.get("expected"), message or inject_err)
        rows: list | None = None
        actual: Any = None
        if self.db_client:
            try:
                rows = self.db_client.query(sql)
            except Exception as e:
                actual = f"DB Error: {e}"
                return self._pack(False, rule_type, actual, rule.get("expected"), message or f"SQL执行异常: {e}")
        if rule_type == "db_query_equals":
            # 支持 field 参数：从第一行取指定字段的标量值与 expected 比较
            field = rule.get("field")
            if rows:
                first = rows[0]
                if isinstance(first, dict) and field:
                    actual = first.get(field)
                elif isinstance(first, dict):
                    # 未指定 field → 取第一行第一列
                    actual = next(iter(first.values())) if first else None
                else:
                    actual = first
            expected, err = self._eval_expected(rule, "assertion:db_query_equals.expected")
            if err:
                return self._pack(False, rule_type, actual, None, (message or "") + f" [{err}]")
            return self._pack(self._loose_equals(actual, expected), rule_type, actual, expected, message or f"DB字段 {field or ''} 期望 {_brief(expected)}, 实际 {_brief(actual)}")
        if rule_type == "db_query_not_equals":
            # DB 字段不等于期望值（对应代码里的 not_equal）
            field = rule.get("field")
            if rows:
                first = rows[0]
                if isinstance(first, dict) and field:
                    actual = first.get(field)
                elif isinstance(first, dict):
                    actual = next(iter(first.values())) if first else None
                else:
                    actual = first
            expected, err = self._eval_expected(rule, "assertion:db_query_not_equals.expected")
            if err:
                return self._pack(False, rule_type, actual, None, (message or "") + f" [{err}]")
            return self._pack(not self._loose_equals(actual, expected), rule_type, actual, expected, message or f"DB字段 {field or ''} 不应等于 {_brief(expected)}, 实际 {_brief(actual)}")
        if rule_type == "db_query_not_empty":
            passed = bool(rows)
            return self._pack(passed, rule_type, rows, "not_empty",
                              message or f"SQL 查询应有结果，实际 {len(rows) if rows else 0} 行")
        if rule_type == "db_query_count_equals":
            actual = len(rows) if rows else 0
            expected, err = self._eval_expected(rule, "assertion:db_query_count_equals.expected")
            if err:
                return self._pack(False, rule_type, actual, None, (message or "") + f" [{err}]")
            expected = self._to_count(expected)
            return self._pack(actual == expected, rule_type, actual, expected, message or f"查询行数期望 {expected}, 实际 {actual}")
        if rule_type == "db_query_count_greater_than":
            actual = len(rows) if rows else 0
            expected, err = self._eval_expected(rule, "assertion:db_query_count_greater_than.expected")
            if err:
                return self._pack(False, rule_type, actual, None, (message or "") + f" [{err}]")
            expected = self._to_count(expected)
            return self._pack(actual > expected, rule_type, actual, expected, message or f"查询行数期望 > {expected}, 实际 {actual}")
        if rule_type == "db_query_count_less_than":
            actual = len(rows) if rows else 0
            expected, err = self._eval_expected(rule, "assertion:db_query_count_less_than.expected")
            if err:
                return self._pack(False, rule_type, actual, None, (message or "") + f" [{err}]")
            expected = self._to_count(expected)
            return self._pack(actual < expected, rule_type, actual, expected, message or f"查询行数期望 < {expected}, 实际 {actual}")
        return self._pack(False, rule_type, None, None, "未知DB断言")

    @staticmethod
    def _to_count(v: Any) -> int:
        """把期望值转为整数用于行数比较。兼容前端传入字符串 '3' / 表达式求值结果。"""
        if v is None:
            return 0
        if isinstance(v, bool):
            return int(v)
        if isinstance(v, (int, float)):
            return int(v)
        s = str(v).strip()
        if s == "":
            return 0
        try:
            return int(float(s))
        except (ValueError, TypeError):
            return 0

    @staticmethod
    def _loose_equals(actual: Any, expected: Any) -> bool:
        """松散相等比较：DB 查出的 int/float 与前端传入的字符串 '3' 能判等。
        两者都能转为数值时按数值比较，否则按原始值比较。"""
        if actual == expected:
            return True
        # 尝试数值比较：解决 DB 返回 int 3、expected 为字符串 "3" 的类型不匹配
        try:
            if isinstance(actual, (int, float)) and not isinstance(actual, bool):
                return float(actual) == float(expected)
            if isinstance(expected, (int, float)) and not isinstance(expected, bool):
                return float(actual) == float(expected)
        except (ValueError, TypeError):
            pass
        return False

    def _eval_db_vs_jsonpath(self, response_body: Any, rule: dict, message: str) -> dict:
        """DB查询值 vs 响应JSON Path取值 相等断言。

        规则格式：
        {
            "type": "db_vs_jsonpath_equals",
            "sql": "SELECT status FROM sys_order WHERE bl_no={{n_create.bl_no}}",
            "field": "status",
            "path": "$.data.status"
        }
        """
        sql, inject_err = self._inject_extracted(rule.get("sql", ""))
        if inject_err:
            return self._pack(False, rule.get("type", "db_vs_jsonpath_equals"), None, None, message or inject_err)
        field = rule.get("field")
        json_path = rule.get("path")

        db_value = None
        if self.db_client:
            try:
                rows = self.db_client.query(sql)
                if rows:
                    first = rows[0]
                    if isinstance(first, dict) and field:
                        db_value = first.get(field)
                    elif isinstance(first, dict):
                        db_value = next(iter(first.values())) if first else None
                    else:
                        db_value = first
            except Exception as e:
                return self._pack(False, "db_vs_jsonpath_equals", f"DB Error: {e}", None, message or f"SQL执行异常: {e}")

        json_value = self._jsonpath_get(response_body, json_path or "")
        rule_type = rule.get("type", "db_vs_jsonpath_equals")
        if rule_type == "db_vs_jsonpath_not_equals":
            passed = db_value != json_value
            return self._pack(
                passed, "db_vs_jsonpath_not_equals",
                {"db": db_value, "response": json_value},
                "not_equal",
                message or f"DB值({_brief(db_value)}) 与 响应值({_brief(json_value)}) 应不相等但一致",
            )
        passed = db_value == json_value
        return self._pack(
            passed, "db_vs_jsonpath_equals",
            {"db": db_value, "response": json_value},
            "equal",
            message or f"DB值({_brief(db_value)}) 与 响应值({_brief(json_value)}) 不一致",
        )

    def _eval_response_sign(self, response_body: Any, rule: dict, message: str) -> dict:
        """响应验签（第 18 种断言）：加密/签名协议响应解密后含 sign/signType，
        执行链路据实验签而非默认信任。

        规则格式：
        {
            "type": "response_sign_verify",
            "path": "$.data",        # 携带 sign/signType 的对象；缺省 $（整响应体）
            "key": "customs"         # 密钥对名称；缺省按 接口加密配置 → 环境第一对
        }
        失败原因带重建待签原串（截断），排障不必回工具页重放。
        """
        rule_type = "response_sign_verify"
        path = rule.get("path") or "$"
        target = self._jsonpath_get(response_body, path)
        if not isinstance(target, dict):
            return self._pack(False, rule_type, None, "验签通过",
                              message or f"路径 {path} 取到的不是 JSON 对象，无法重建待签原串")

        ctx = self.cipher_ctx or {}
        pairs = ctx.get("key_pairs") or {}
        if not pairs:
            return self._pack(False, rule_type, None, "验签通过",
                              message or "环境未配置加密密钥对，请到「环境编辑 → 加密配置」录入验签公钥")
        key_name = str(rule.get("key") or "").strip() or ctx.get("default_key") or next(iter(pairs))
        pair = pairs.get(key_name)
        if pair is None:
            return self._pack(False, rule_type, None, "验签通过",
                              message or f"环境未配置名为「{key_name}」的密钥对（断言 key / 接口加密配置"
                                         "引用），请到「环境编辑 → 加密配置」核对")
        public_material = pair.get("public_key")
        if not public_material:
            return self._pack(False, rule_type, None, "验签通过",
                              message or f"密钥对「{key_name}」缺少公钥（验签用公钥），请到环境编辑补录")

        sign = target.get("sign")
        if not isinstance(sign, str) or not sign.strip():
            return self._pack(False, rule_type, target.get("sign"), "验签通过",
                              message or f"路径 {path} 对象中没有 sign 字段（或不是字符串），无法验签")

        # 惰性导入：cipher_service 在 services 包，services.replay_service 反向引用本引擎，
        # 顶层互转会成环；验签是可选能力，惰性导入顺带让无加密场景零开销
        from ..services.cipher_service import canonicalize_callback, verify_callback_sign
        try:
            canonical, _ = canonicalize_callback(target)
            passed = verify_callback_sign(target, sign, public_material)
        except Exception as e:
            return self._pack(False, rule_type, None, "验签通过", message or f"验签执行异常: {e}")
        if passed:
            return self._pack(True, rule_type, "签名匹配", "验签通过",
                              message or f"RSA2 验签通过（密钥对「{key_name}」，待签对象 {path}）")
        clip = canonical if len(canonical) <= 600 else canonical[:600] + "…(截断)"
        return self._pack(False, rule_type, "签名不匹配", "验签通过",
                          message or f"验签不通过：签名与重建原串不匹配（密钥对「{key_name}」）。"
                                     f"待签原串: {clip}")

    def _inject_extracted(self, sql: str) -> tuple[str, str | None]:
        """{{节点.变量}} 占位渲染（旧 ${xxx} 废止）。失败返回 (sql, 失败原因)。"""
        try:
            return render_placeholders(sql, self.registry), None
        except ReferenceError as e:
            return sql, str(e)

    @staticmethod
    def _jsonpath_get(data: Any, path: str) -> Any:
        if not path:
            return None
        try:
            matches = parse(path).find(data)
            return matches[0].value if matches else None
        except Exception:
            return None

    @staticmethod
    def _python_type_name(val: Any) -> str:
        """Python 值映射为统一类型名（与前端字段类型对齐）"""
        if val is None:
            return "null"
        if isinstance(val, bool):
            return "bool"
        if isinstance(val, int):
            return "int"
        if isinstance(val, float):
            return "number"
        if isinstance(val, str):
            return "string"
        if isinstance(val, list):
            return "array"
        if isinstance(val, dict):
            return "object"
        return "unknown"

    @staticmethod
    def _pack(passed: bool, rule_type: str, actual: Any, expected: Any, message: str) -> dict:
        return {
            "pass": passed,
            "type": rule_type,
            "actual": actual,
            "expected": expected,
            # 文案落进 500 字符的列：不管是谁写的、有多长，都在这里截住，
            # 不让一步因为一句说明落不了库（严格模式下是整条执行被判失败、这一步的记录丢失）
            "message": message if len(message) <= _MESSAGE_MAX_CHARS else message[:_MESSAGE_MAX_CHARS - 1] + "…",
        }
