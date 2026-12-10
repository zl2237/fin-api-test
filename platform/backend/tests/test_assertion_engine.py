"""assertion_engine 模块单测：18 种断言类型（response_sign_verify 见 test_response_sign_assert.py）。"""
import pytest

from app.engine.assertion_engine import AssertionEngine


class FakeDBClient:
    """模拟 DB 客户端，按预设行数返回查询结果"""
    def __init__(self, rows=None):
        self.rows = rows or []

    def query(self, sql):
        return self.rows


def make_engine(context=None, db_rows=None):
    ctx = context or {"extracted": {}}
    db = FakeDBClient(db_rows) if db_rows is not None else None
    return AssertionEngine(ctx, db_client=db)


class TestJsonPathAssertions:
    def test_json_path_equals_pass(self):
        engine = make_engine()
        results = engine.evaluate_all({"data": {"status": 1}}, 200, 50,
                                     [{"type": "json_path_equals", "path": "$.data.status", "expected": 1}])
        assert results[0]["pass"] is True

    def test_json_path_equals_fail(self):
        engine = make_engine()
        results = engine.evaluate_all({"data": {"status": 2}}, 200, 50,
                                     [{"type": "json_path_equals", "path": "$.data.status", "expected": 1}])
        assert results[0]["pass"] is False

    def test_json_path_not_equals(self):
        engine = make_engine()
        results = engine.evaluate_all({"data": {"status": 2}}, 200, 50,
                                     [{"type": "json_path_not_equals", "path": "$.data.status", "expected": 1}])
        assert results[0]["pass"] is True

    def test_json_path_contains_string(self):
        engine = make_engine()
        results = engine.evaluate_all({"data": {"name": "hello world"}}, 200, 50,
                                     [{"type": "json_path_contains", "path": "$.data.name", "expected": "world"}])
        assert results[0]["pass"] is True

    def test_json_path_contains_list(self):
        engine = make_engine()
        results = engine.evaluate_all({"data": {"tags": ["a", "b", "c"]}}, 200, 50,
                                     [{"type": "json_path_contains", "path": "$.data.tags", "expected": "b"}])
        assert results[0]["pass"] is True

    def test_json_path_exists(self):
        engine = make_engine()
        results = engine.evaluate_all({"data": {"status": 1}}, 200, 50,
                                     [{"type": "json_path_exists", "path": "$.data.status"}])
        assert results[0]["pass"] is True

    def test_json_path_not_exists(self):
        engine = make_engine()
        results = engine.evaluate_all({"data": {}}, 200, 50,
                                     [{"type": "json_path_exists", "path": "$.data.missing"}])
        assert results[0]["pass"] is False

    def test_json_path_not_empty_value(self):
        engine = make_engine()
        results = engine.evaluate_all({"data": {"name": "abc"}}, 200, 50,
                                     [{"type": "json_path_not_empty", "path": "$.data.name"}])
        assert results[0]["pass"] is True

    def test_json_path_not_empty_zero(self):
        # 0 被视为非空（代码：bool(0) or 0 == 0 → True）
        engine = make_engine()
        results = engine.evaluate_all({"data": {"count": 0}}, 200, 50,
                                     [{"type": "json_path_not_empty", "path": "$.data.count"}])
        assert results[0]["pass"] is True

    def test_json_path_not_empty_empty_string(self):
        engine = make_engine()
        results = engine.evaluate_all({"data": {"name": ""}}, 200, 50,
                                     [{"type": "json_path_not_empty", "path": "$.data.name"}])
        assert results[0]["pass"] is False

    def test_json_path_match_regex(self):
        engine = make_engine()
        results = engine.evaluate_all({"data": {"code": "abc123"}}, 200, 50,
                                     [{"type": "json_path_match_regex", "path": "$.data.code", "pattern": "\\d+"}])
        assert results[0]["pass"] is True

    def test_json_path_match_regex_fail(self):
        engine = make_engine()
        results = engine.evaluate_all({"data": {"code": "abcdef"}}, 200, 50,
                                     [{"type": "json_path_match_regex", "path": "$.data.code", "pattern": "\\d+"}])
        assert results[0]["pass"] is False

    def test_json_path_type_equals_int(self):
        engine = make_engine()
        results = engine.evaluate_all({"data": {"count": 5}}, 200, 50,
                                     [{"type": "json_path_type_equals", "path": "$.data.count", "expected": "int"}])
        assert results[0]["pass"] is True

    def test_json_path_type_equals_string(self):
        engine = make_engine()
        results = engine.evaluate_all({"data": {"name": "abc"}}, 200, 50,
                                     [{"type": "json_path_type_equals", "path": "$.data.name", "expected": "string"}])
        assert results[0]["pass"] is True

    def test_json_path_type_equals_bool(self):
        engine = make_engine()
        results = engine.evaluate_all({"data": {"flag": True}}, 200, 50,
                                     [{"type": "json_path_type_equals", "path": "$.data.flag", "expected": "bool"}])
        assert results[0]["pass"] is True

    def test_json_path_type_equals_mismatch(self):
        engine = make_engine()
        results = engine.evaluate_all({"data": {"count": "5"}}, 200, 50,
                                     [{"type": "json_path_type_equals", "path": "$.data.count", "expected": "int"}])
        assert results[0]["pass"] is False


class TestResponseAssertions:
    def test_response_status_equals_int(self):
        engine = make_engine()
        results = engine.evaluate_all({}, 200, 50,
                                     [{"type": "response_status_equals", "expected": 200}])
        assert results[0]["pass"] is True

    def test_response_status_equals_string(self):
        # 字符串 "200" 也能匹配
        engine = make_engine()
        results = engine.evaluate_all({}, 200, 50,
                                     [{"type": "response_status_equals", "expected": "200"}])
        assert results[0]["pass"] is True

    def test_response_status_equals_fail(self):
        engine = make_engine()
        results = engine.evaluate_all({}, 404, 50,
                                     [{"type": "response_status_equals", "expected": 200}])
        assert results[0]["pass"] is False

    def test_response_time_less_than_pass(self):
        engine = make_engine()
        results = engine.evaluate_all({}, 200, 100,
                                     [{"type": "response_time_less_than", "expected": 200}])
        assert results[0]["pass"] is True

    def test_response_time_less_than_fail(self):
        engine = make_engine()
        results = engine.evaluate_all({}, 200, 300,
                                     [{"type": "response_time_less_than", "expected": 200}])
        assert results[0]["pass"] is False


class TestDbAssertions:
    def test_db_query_equals_pass(self):
        engine = make_engine(db_rows=[{"status": 1}])
        results = engine.evaluate_all({}, 200, 50,
                                     [{"type": "db_query_equals", "sql": "SELECT status", "field": "status", "expected": 1}])
        assert results[0]["pass"] is True

    def test_db_query_equals_loose(self):
        # DB 返回 int 1，expected 为字符串 "1"，松散相等应通过
        engine = make_engine(db_rows=[{"status": 1}])
        results = engine.evaluate_all({}, 200, 50,
                                     [{"type": "db_query_equals", "sql": "SELECT status", "field": "status", "expected": "1"}])
        assert results[0]["pass"] is True

    def test_db_query_not_equals_pass(self):
        engine = make_engine(db_rows=[{"status": 2}])
        results = engine.evaluate_all({}, 200, 50,
                                     [{"type": "db_query_not_equals", "sql": "SELECT status", "field": "status", "expected": 1}])
        assert results[0]["pass"] is True

    def test_db_query_not_empty_pass(self):
        engine = make_engine(db_rows=[{"id": 1}])
        results = engine.evaluate_all({}, 200, 50,
                                     [{"type": "db_query_not_empty", "sql": "SELECT * FROM t"}])
        assert results[0]["pass"] is True

    def test_db_query_not_empty_fail(self):
        engine = make_engine(db_rows=[])
        results = engine.evaluate_all({}, 200, 50,
                                     [{"type": "db_query_not_empty", "sql": "SELECT * FROM t"}])
        assert results[0]["pass"] is False

    def test_db_query_count_equals(self):
        engine = make_engine(db_rows=[{"id": 1}, {"id": 2}, {"id": 3}])
        results = engine.evaluate_all({}, 200, 50,
                                     [{"type": "db_query_count_equals", "sql": "SELECT *", "expected": 3}])
        assert results[0]["pass"] is True

    def test_db_query_count_greater_than(self):
        engine = make_engine(db_rows=[{"id": 1}, {"id": 2}, {"id": 3}])
        results = engine.evaluate_all({}, 200, 50,
                                     [{"type": "db_query_count_greater_than", "sql": "SELECT *", "expected": 2}])
        assert results[0]["pass"] is True

    def test_db_query_count_less_than(self):
        engine = make_engine(db_rows=[{"id": 1}, {"id": 2}, {"id": 3}])
        results = engine.evaluate_all({}, 200, 50,
                                     [{"type": "db_query_count_less_than", "sql": "SELECT *", "expected": 5}])
        assert results[0]["pass"] is True


class TestDbVsJsonPathAssertions:
    def test_db_vs_jsonpath_equals_pass(self):
        engine = make_engine(db_rows=[{"status": 1}])
        results = engine.evaluate_all({"data": {"status": 1}}, 200, 50,
                                     [{"type": "db_vs_jsonpath_equals", "sql": "SELECT status", "field": "status", "path": "$.data.status"}])
        assert results[0]["pass"] is True

    def test_db_vs_jsonpath_equals_fail(self):
        engine = make_engine(db_rows=[{"status": 2}])
        results = engine.evaluate_all({"data": {"status": 1}}, 200, 50,
                                     [{"type": "db_vs_jsonpath_equals", "sql": "SELECT status", "field": "status", "path": "$.data.status"}])
        assert results[0]["pass"] is False

    def test_db_vs_jsonpath_not_equals_pass(self):
        engine = make_engine(db_rows=[{"status": 2}])
        results = engine.evaluate_all({"data": {"status": 1}}, 200, 50,
                                     [{"type": "db_vs_jsonpath_not_equals", "sql": "SELECT status", "field": "status", "path": "$.data.status"}])
        assert results[0]["pass"] is True


class TestSpecExpectedRegression:
    """回归：期望值经四来源弹层保存为 spec（{"source":"constant","value":...}）后，
    各断言类型必须先经 _eval_expected 求值再比较（生产 record 1011：count 常量4 被判成 0）。"""

    def test_count_equals_constant_spec(self):
        # 生产事故场景：4 行 vs 常量 spec 4，旧实现 _to_count(dict) 兜底 0 → 误报失败
        engine = make_engine(db_rows=[{"id": 1}, {"id": 2}, {"id": 3}, {"id": 4}])
        results = engine.evaluate_all({}, 200, 50,
                                     [{"type": "db_query_count_equals", "sql": "SELECT *",
                                       "expected": {"source": "constant", "value": 4}}])
        assert results[0]["pass"] is True
        assert results[0]["expected"] == 4

    def test_count_greater_than_constant_spec(self):
        engine = make_engine(db_rows=[{"id": 1}, {"id": 2}])
        results = engine.evaluate_all({}, 200, 50,
                                     [{"type": "db_query_count_greater_than", "sql": "SELECT *",
                                       "expected": {"source": "constant", "value": "1"}}])
        assert results[0]["pass"] is True

    def test_count_less_than_constant_spec(self):
        engine = make_engine(db_rows=[{"id": 1}])
        results = engine.evaluate_all({}, 200, 50,
                                     [{"type": "db_query_count_less_than", "sql": "SELECT *",
                                       "expected": {"source": "constant", "value": 3}}])
        assert results[0]["pass"] is True

    def test_response_status_constant_spec(self):
        engine = make_engine()
        results = engine.evaluate_all({}, 200, 50,
                                     [{"type": "response_status_equals",
                                       "expected": {"source": "constant", "value": 200}}])
        assert results[0]["pass"] is True

    def test_response_time_constant_spec(self):
        engine = make_engine()
        results = engine.evaluate_all({}, 200, 50,
                                     [{"type": "response_time_less_than",
                                       "expected": {"source": "constant", "value": 100}}])
        assert results[0]["pass"] is True

    def test_type_equals_constant_spec(self):
        engine = make_engine()
        results = engine.evaluate_all({"data": {"n": 1}}, 200, 50,
                                     [{"type": "json_path_type_equals", "path": "$.data.n",
                                       "expected": {"source": "constant", "value": "int"}}])
        assert results[0]["pass"] is True

    def test_regex_from_expected_field(self):
        # 新前端把正则存进期望值列（spec），后端旧实现只读 pattern（空正则恒匹配）
        engine = make_engine()
        results = engine.evaluate_all({"data": {"phone": "13800138000"}}, 200, 50,
                                     [{"type": "json_path_match_regex", "path": "$.data.phone",
                                       "expected": {"source": "constant", "value": r"^1\d{10}$"}}])
        assert results[0]["pass"] is True
        bad = engine.evaluate_all({"data": {"phone": "abc"}}, 200, 50,
                                  [{"type": "json_path_match_regex", "path": "$.data.phone",
                                    "expected": {"source": "constant", "value": r"^1\d{10}$"}}])
        assert bad[0]["pass"] is False

    def test_regex_legacy_pattern_field_still_works(self):
        engine = make_engine()
        results = engine.evaluate_all({"data": {"n": "42"}}, 200, 50,
                                     [{"type": "json_path_match_regex", "path": "$.data.n",
                                       "pattern": r"^\d+$"}])
        assert results[0]["pass"] is True

    def test_expected_ref_failure_marks_fail_not_crash(self):
        # 引用来源解析失败 = 断言失败（message 带原因），不抛异常
        engine = make_engine()
        results = engine.evaluate_all({}, 200, 50,
                                     [{"type": "db_query_count_equals", "sql": "SELECT *",
                                       "expected": {"source": "ref", "node_id": "n_x", "var_path": "cnt"}}])
        assert results[0]["pass"] is False
        assert "解析失败" in results[0]["message"]


class TestUnknownAssertion:
    def test_unknown_type(self):
        engine = make_engine()
        results = engine.evaluate_all({}, 200, 50,
                                     [{"type": "unknown_type", "expected": 1}])
        assert results[0]["pass"] is False
        assert "未知" in results[0]["message"]


class TestDefaultMessages:
    """没填「失败消息」时，18 种断言都有一句「期望什么、实际什么」的默认文案。
    此前有 6 种没有（不应等于、期望包含、应存在、应非空、HTTP 状态码、SQL 应有结果），报告的消息列
    是空的；响应时间那条在通过时也写成了「超过」。这里逐个钉住（响应验签的在 test_response_sign_assert.py）"""

    def _message(self, rule, body=None, status_code=200, elapsed=50, db_rows=None):
        (result,) = make_engine(db_rows=db_rows).evaluate_all(body, status_code, elapsed, [rule])
        return result["message"]

    @pytest.mark.parametrize("rule, body, message", [
        ({"type": "json_path_equals", "path": "$.data.status", "expected": 1}, {"data": {"status": 2}},
         "$.data.status 期望 1, 实际 2"),
        ({"type": "json_path_not_equals", "path": "$.data.status", "expected": 1}, {"data": {"status": 2}},
         "$.data.status 不应等于 1, 实际 2"),
        ({"type": "json_path_contains", "path": "$.data.name", "expected": "world"}, {"data": {"name": "hello"}},
         "$.data.name 期望包含 world, 实际 hello"),
        ({"type": "json_path_exists", "path": "$.data.missing"}, {"data": {}},
         "$.data.missing 应存在，实际不存在"),
        ({"type": "json_path_exists", "path": "$.data.id"}, {"data": {"id": 7}},
         "$.data.id 应存在，实际存在"),
        ({"type": "json_path_not_empty", "path": "$.data.name"}, {"data": {"name": ""}},
         "$.data.name 应非空, 实际 ''"),
        ({"type": "json_path_match_regex", "path": "$.data.code", "pattern": "\\d+"}, {"data": {"code": "abc"}},
         "$.data.code 期望匹配正则 /\\d+/, 实际 abc"),
        ({"type": "json_path_type_equals", "path": "$.data.count", "expected": "int"}, {"data": {"count": "5"}},
         "$.data.count 期望类型 int, 实际类型 string"),
    ])
    def test_json_path_kinds_say_what_was_expected_and_what_came_back(self, rule, body, message):
        assert self._message(rule, body) == message

    def test_status_code(self):
        assert self._message({"type": "response_status_equals", "expected": 200}, status_code=404) == (
            "HTTP 状态码期望 200, 实际 404")

    def test_response_time_over_the_limit(self):
        assert self._message({"type": "response_time_less_than", "expected": 200}, elapsed=300) == (
            "响应时间 300ms 超过 200ms")

    def test_response_time_within_the_limit(self):
        """通过时也写一句——旧文案在这种情况下同样写成「超过」"""
        assert self._message({"type": "response_time_less_than", "expected": 200}, elapsed=100) == (
            "响应时间 100ms 未超过 200ms")

    def test_a_query_that_should_return_rows(self):
        assert self._message({"type": "db_query_not_empty", "sql": "select 1"}, db_rows=[]) == (
            "SQL 查询应有结果，实际 0 行")
        assert self._message({"type": "db_query_not_empty", "sql": "select 1"}, db_rows=[{"n": 1}]) == (
            "SQL 查询应有结果，实际 1 行")

    def test_db_values(self):
        assert self._message({"type": "db_query_equals", "sql": "select 1", "field": "n", "expected": 1},
                             db_rows=[{"n": 2}]) == "DB字段 n 期望 1, 实际 2"
        assert self._message({"type": "db_query_not_equals", "sql": "select 1", "field": "n", "expected": 1},
                             db_rows=[{"n": 1}]) == "DB字段 n 不应等于 1, 实际 1"

    @pytest.mark.parametrize("kind, sign", [("db_query_count_equals", ""), ("db_query_count_greater_than", "> "),
                                             ("db_query_count_less_than", "< ")])
    def test_row_counts(self, kind, sign):
        assert self._message({"type": kind, "sql": "select 1", "expected": 3}, db_rows=[{"n": 1}]) == (
            f"查询行数期望 {sign}3, 实际 1")

    @pytest.mark.parametrize("kind, message", [
        ("db_vs_jsonpath_equals", "DB值(2) 与 响应值(1) 不一致"),
        ("db_vs_jsonpath_not_equals", "DB值(2) 与 响应值(1) 应不相等但一致"),
    ])
    def test_db_value_against_the_response(self, kind, message):
        rule = {"type": kind, "sql": "select status from t", "field": "status", "path": "$.data.status"}
        assert self._message(rule, {"data": {"status": 1}}, db_rows=[{"status": 2}]) == message

    def test_a_huge_value_is_summarised_so_the_message_stays_short(self):
        """文案要落进 500 字符的列。列表接口上最常见的是「应非空」断言：实际值是整个列表，
        整个写进去，MySQL 严格模式下这一步落不了库——用例通过了也会被判失败，这一步的记录还丢了。
        所以值只写开头并注明原长"""
        rows = [{"id": i, "name": f"订单{i:06d}"} for i in range(200)]
        rules = [
            {"type": "json_path_not_empty", "path": "$.data.list"},
            {"type": "json_path_equals", "path": "$.data.list", "expected": rows[:3]},
            {"type": "json_path_contains", "path": "$.data.list", "expected": "nope"},
            {"type": "db_vs_jsonpath_equals", "sql": "select 1", "field": "n", "path": "$.data.list"},
        ]
        for rule in rules:
            message = self._message(rule, {"data": {"list": rows}}, db_rows=[{"n": rows[:2]}])
            assert len(message) <= 450 and "共 " in message and "字符）" in message, (rule["type"], message)

    def test_no_message_gets_past_the_column_width(self):
        """兜底：路径很长、或者自己填的消息很长，超过 500 字符就在这里截住"""
        rule = {"type": "json_path_equals", "path": "$.data." + "a." * 300 + "x", "expected": "e" * 250}
        assert len(self._message(rule, {"data": {}})) == 500
        own = {"type": "json_path_exists", "path": "$.a", "message": "字" * 800}
        assert len(self._message(own, {"data": {}})) == 500

    def test_a_message_of_your_own_wins(self):
        """填了失败消息就用填的，默认文案只在没有时补上"""
        rule = {"type": "json_path_exists", "path": "$.data.id", "message": "订单号必须返回"}
        assert self._message(rule, {"data": {}}) == "订单号必须返回"
