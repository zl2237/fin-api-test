# -*- coding: utf-8 -*-
"""后置提取失败语义：未取到的变量值为 {__error__: 原因}，注册表写 None。

历史行为是静默 None（SQL 写错也无从排查），改为错误可见 + DagExecutor 判节点失败。
"""
import json
from datetime import date, datetime, timedelta
from decimal import Decimal

from app.engine.extractor import Extractor, is_extract_error
from app.engine.variables import VariableRegistry


def _rules(**kw):
    base = {"name": "v1", "source": "response", "json_path": "$.data.id"}
    base.update(kw)
    return [base]


class _DbStub:
    def __init__(self, rows=None, exc=None):
        self.rows, self.exc = rows, exc

    def query(self, sql):
        if self.exc:
            raise self.exc
        return self.rows


def test_response_jsonpath_miss_returns_error():
    reg = VariableRegistry()
    out = Extractor().extract({"data": {}}, _rules(), reg, "n1")
    assert is_extract_error(out["v1"]) and "未命中" in out["v1"]["__error__"]
    assert reg.read("n1", "v1") is None  # 注册表口径：无值


def test_response_success_value_passthrough():
    reg = VariableRegistry()
    out = Extractor().extract({"data": {"id": 42}}, _rules(), reg, "n1")
    assert out["v1"] == 42 and reg.read("n1", "v1") == 42


def test_db_sql_error_carries_reason():
    reg = VariableRegistry()
    ex = Extractor(db_client=_DbStub(exc=RuntimeError("(1064, 'syntax error near [\\'X\\']')")))
    out = ex.extract({}, [{"name": "v1", "source": "db", "sql": "SELECT 1"}], reg, "n1")
    assert is_extract_error(out["v1"]) and "SQL 执行失败" in out["v1"]["__error__"]


def test_db_no_rows_and_field_missing():
    reg = VariableRegistry()
    ex = Extractor(db_client=_DbStub(rows=[]))
    out = ex.extract({}, [{"name": "v1", "source": "db", "sql": "SELECT 1"}], reg, "n1")
    assert is_extract_error(out["v1"]) and "查询无结果" in out["v1"]["__error__"]

    ex2 = Extractor(db_client=_DbStub(rows=[{"a": 1}]))
    out2 = ex2.extract({}, [{"name": "v1", "source": "db", "sql": "SELECT 1", "field": "b"}],
                       reg, "n1")
    assert is_extract_error(out2["v1"]) and "结果列无 b" in out2["v1"]["__error__"]


def test_db_success_and_self_reference_chain():
    reg = VariableRegistry()
    ex = Extractor(db_client=_DbStub(rows=[{"id": 7}]))
    rules = [
        {"name": "pid", "source": "db", "sql": "SELECT id"},
        {"name": "audit", "source": "db", "sql": "SELECT audit_id WHERE id={{n1.pid}}"},
    ]
    # 第二条 SQL 引用第一条提取值：占位渲染取注册表 n1.pid
    ex.db_client = _DbStub(rows=[{"id": 7}])
    out = ex.extract({}, rules, reg, "n1")
    assert out["pid"] == 7 and reg.read("n1", "pid") == 7


class _DbLazyStub:
    """前 empty 次查询返回空（模拟异步落库延迟），之后返回数据"""

    def __init__(self, empty, rows):
        self.empty, self.rows = empty, rows
        self.calls = 0

    def query(self, sql):
        self.calls += 1
        return self.rows if self.calls > self.empty else []


def test_db_no_rows_retry_recovers():
    """查询无结果按 retry/interval 重查：异步落库场景重查后取到"""
    reg = VariableRegistry()
    stub = _DbLazyStub(2, [{"id": 9}])
    ex = Extractor(db_client=stub, retry=2, interval=0.01)
    out = ex.extract({}, [{"name": "v1", "source": "db", "sql": "SELECT 1"}], reg, "n1")
    assert out["v1"] == 9 and stub.calls == 3


def test_db_no_rows_retry_exhausted_reports_attempts():
    reg = VariableRegistry()
    stub = _DbLazyStub(9, [{"id": 9}])
    ex = Extractor(db_client=stub, retry=2, interval=0.01)
    out = ex.extract({}, [{"name": "v1", "source": "db", "sql": "SELECT 1"}], reg, "n1")
    assert is_extract_error(out["v1"]) and "查询无结果（含重查 2 次）" in out["v1"]["__error__"]
    assert reg.read("n1", "v1") is None


class TestDbAllColumn:
    """db 提取 all=true：整列全要（费用 id ↔ symbol 两条同排序规则按下标对齐）"""

    def _rule(self, **kw):
        base = {"name": "v1", "source": "db", "sql": "SELECT order_self_fee_id, symbol FROM t",
                "field": "order_self_fee_id", "all": True}
        base.update(kw)
        return [base]

    ROWS = [{"order_self_fee_id": "f1", "symbol": "1"}, {"order_self_fee_id": "f2", "symbol": "0"}]

    def test_all_returns_whole_column(self):
        reg = VariableRegistry()
        ex = Extractor(db_client=_DbStub(rows=self.ROWS))
        out = ex.extract({}, self._rule(), reg, "n1")
        assert out["v1"] == ["f1", "f2"]
        assert reg.read("n1", "v1") == ["f1", "f2"]

    def test_all_requires_field(self):
        reg = VariableRegistry()
        ex = Extractor(db_client=_DbStub(rows=self.ROWS))
        out = ex.extract({}, self._rule(field=""), reg, "n1")
        assert is_extract_error(out["v1"]) and "all=true 需要配置 field" in out["v1"]["__error__"]

    def test_all_field_missing_reports_columns(self):
        reg = VariableRegistry()
        ex = Extractor(db_client=_DbStub(rows=[{"a": 1}]))
        out = ex.extract({}, self._rule(field="b"), reg, "n1")
        assert is_extract_error(out["v1"]) and "结果列无 b" in out["v1"]["__error__"]

    def test_all_no_rows_still_errors_after_retry(self):
        reg = VariableRegistry()
        ex = Extractor(db_client=_DbLazyStub(9, []), retry=2, interval=0.01)
        out = ex.extract({}, self._rule(), reg, "n1")
        assert is_extract_error(out["v1"]) and "查询无结果（含重查 2 次）" in out["v1"]["__error__"]


class TestDbValuesJsonSafe:
    """db 提取结果必须 JSON 可序列化：pymysql 把 DECIMAL/DATETIME/DATE/TIME/BLOB
    还原成 Python 对象，原样进 extracted_vars 会在步骤记录落库时炸
    （实测：unit_price 是 DECIMAL → Object of type Decimal is not JSON serializable）。"""

    ROWS = [{"unit_price": Decimal("88.00"), "created": datetime(2026, 12, 25, 9, 0, 0),
             "day": date(2026, 12, 25), "elapsed": timedelta(seconds=90), "blob": b"ab"},
            {"unit_price": Decimal("66.50"), "created": datetime(2026, 12, 25, 9, 1, 0),
             "day": date(2026, 12, 25), "elapsed": timedelta(seconds=30), "blob": None}]

    def test_all_column_decimal_becomes_number(self):
        reg = VariableRegistry()
        ex = Extractor(db_client=_DbStub(rows=self.ROWS))
        rule = {"name": "v1", "source": "db", "sql": "SELECT unit_price FROM t",
                "field": "unit_price", "all": True}
        out = ex.extract({}, [rule], reg, "n1")
        assert out["v1"] == [88, 66.5]
        json.dumps(out["v1"])  # 不抛 TypeError

    def test_single_value_decimal_becomes_number(self):
        reg = VariableRegistry()
        ex = Extractor(db_client=_DbStub(rows=[{"unit_price": Decimal("88.00")}]))
        rule = {"name": "v1", "source": "db", "sql": "SELECT unit_price FROM t", "field": "unit_price"}
        out = ex.extract({}, [rule], reg, "n1")
        assert out["v1"] == 88 and json.dumps(out["v1"]) == "88"

    def test_datetime_date_time_become_iso_and_blob_decoded(self):
        reg = VariableRegistry()
        ex = Extractor(db_client=_DbStub(rows=self.ROWS))
        for field, expect in (("created", "2026-12-25T09:00:00"), ("day", "2026-12-25"),
                              ("elapsed", "00:01:30"), ("blob", "ab")):
            rule = {"name": "v1", "source": "db", "sql": "SELECT 1", "field": field, "all": True}
            out = ex.extract({}, [rule], reg, "n1")
            assert out["v1"][0] == expect, field
            json.dumps(out)  # 整包可序列化

    def test_none_and_plain_values_untouched(self):
        reg = VariableRegistry()
        rows = [{"specs": None, "num": 1, "name": "x"}]
        ex = Extractor(db_client=_DbStub(rows=rows))
        rule = {"name": "v1", "source": "db", "sql": "SELECT specs FROM t", "field": "specs", "all": True}
        out = ex.extract({}, [rule], reg, "n1")
        assert out["v1"] == [None]
