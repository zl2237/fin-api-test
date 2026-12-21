"""translate 参数来源 与 list_match 提取规则（engine 层，2026-12-18 增补）。

translate：中文查表翻译——value 填用户可读中文，map 内联映射 或 ref 引用上游
映射变量；查不到值必须显性失败（防中文写错静默发给被测系统）。
list_match：列表响应 → {key_field值: value_field值} 映射，translate 的查表字典。
"""
import pytest

from app.engine.extractor import Extractor, is_extract_error
from app.engine.param_resolver import resolve_param
from app.engine.variables import VariableRegistry, iter_spec_refs
from app.engine.validation import validate_case_configs

# ============ translate 来源 ============

class TestTranslateResolve:
    def test_inline_map_translates_chinese_to_code(self):
        spec = {"source": "translate", "value": "报关", "map": {"报关": "customs_clearance"}}
        out = resolve_param("service_project", spec, registry=VariableRegistry(),
                            self_node="n1", db_client=None)
        assert out == "customs_clearance"

    def test_value_is_trimmed_before_lookup(self):
        spec = {"source": "translate", "value": " 报关 ", "map": {"报关": "cc"}}
        out = resolve_param("p", spec, registry=VariableRegistry(), self_node="n1", db_client=None)
        assert out == "cc"

    def test_ref_lookup_reads_mapping_variable_from_upstream(self):
        registry = VariableRegistry()
        registry.write("n_dict", "cost_dict", {"报关费": 22, "仓储费": 23})
        spec = {"source": "translate", "value": "仓储费",
                "ref": {"node_id": "n_dict", "var_path": "cost_dict"}}
        out = resolve_param("put_amount.standard_list.0.cost_id", spec, registry=registry,
                            self_node="n_cost", db_client=None)
        assert out == 23

    def test_unknown_value_fails_loudly_with_available_options(self):
        spec = {"source": "translate", "value": "关报", "map": {"报关": "cc", "舱单": "mf"}}
        with pytest.raises(ValueError, match="不在映射表中（可用：报关、舱单）"):
            resolve_param("p", spec, registry=VariableRegistry(), self_node="n1", db_client=None)

    def test_missing_value_or_mapping_is_an_error(self):
        with pytest.raises(ValueError, match="缺少要翻译的中文值"):
            resolve_param("p", {"source": "translate", "map": {"a": 1}},
                          registry=VariableRegistry(), self_node="n1", db_client=None)
        with pytest.raises(ValueError, match="需要 map 映射或 ref"):
            resolve_param("p", {"source": "translate", "value": "报关"},
                          registry=VariableRegistry(), self_node="n1", db_client=None)

    def test_ref_to_non_mapping_variable_is_an_error(self):
        registry = VariableRegistry()
        registry.write("n_dict", "cost_dict", "not-a-map")
        spec = {"source": "translate", "value": "报关费",
                "ref": {"node_id": "n_dict", "var_path": "cost_dict"}}
        with pytest.raises(ValueError, match="映射变量不是对象"):
            resolve_param("p", spec, registry=registry, self_node="n1", db_client=None)

    def test_iter_spec_refs_covers_translate_ref(self):
        spec = {"source": "translate", "value": "x", "ref": {"node_id": "nd", "var_path": "m"}}
        assert list(iter_spec_refs(spec)) == [("nd", "m")]


# ============ list_match 提取 ============

RESPONSE = {"data": {"list": [
    {"cost_name": "报关费", "cost_id": 22},
    {"cost_name": "仓储费", "cost_id": 23},
    {"cost_name": "脏数据", "cost_id": None},   # value 缺失：跳过不拦截
    "not-a-dict",                                # 非对象：跳过
    {"cost_name": "重名", "cost_id": 99},
    {"cost_name": "重名", "cost_id": 100},       # 重名：后者覆盖
]}}


class TestListMatchExtract:
    def _extract(self, rule):
        extracted = Extractor().extract(RESPONSE, [rule], VariableRegistry(), "n_dict")
        return extracted

    def test_list_to_mapping(self):
        out = self._extract({"name": "cost_dict", "source": "list_match",
                             "json_path": "$.data.list", "key_field": "cost_name",
                             "value_field": "cost_id"})
        assert out["cost_dict"] == {"报关费": 22, "仓储费": 23, "重名": 100}

    def test_missing_config_or_non_list_is_an_extract_error(self):
        out = self._extract({"name": "m", "source": "list_match", "json_path": "",
                             "key_field": "a", "value_field": "b"})
        assert is_extract_error(out["m"])
        out = self._extract({"name": "m", "source": "list_match", "json_path": "$.data",
                             "key_field": "a", "value_field": "b"})
        assert is_extract_error(out["m"]) and "不是数组" in out["m"]["__error__"]

    def test_miss_marks_node_failed_but_registry_writes_none(self):
        registry = VariableRegistry()
        extracted = Extractor().extract({"data": {}}, [
            {"name": "cost_dict", "source": "list_match", "json_path": "$.data.list",
             "key_field": "k", "value_field": "v"}], registry, "n_dict")
        assert is_extract_error(extracted["cost_dict"])
        assert registry.read("n_dict", "cost_dict") is None


# ============ all：多命中全要（响应体提取的列表形式） ============

ALL_RESPONSE = {"data": [{"order_self_fee_id": "f1"},
                         {"order_self_fee_id": "f2"},
                         {"order_self_fee_id": "f3"}]}


class TestAllMatchExtract:
    def _extract(self, rule):
        return Extractor().extract(ALL_RESPONSE, [rule], VariableRegistry(), "n1")

    def test_all_returns_list_of_every_match(self):
        out = self._extract({"name": "fee_ids", "source": "response",
                             "json_path": "$.data[*].order_self_fee_id", "all": True})
        assert out["fee_ids"] == ["f1", "f2", "f3"]

    def test_default_takes_first_match_only(self):
        out = self._extract({"name": "fee_ids", "source": "response",
                             "json_path": "$.data[*].order_self_fee_id"})
        assert out["fee_ids"] == "f1"

    def test_all_without_match_is_an_extract_error(self):
        out = self._extract({"name": "fee_ids", "source": "response",
                             "json_path": "$.data[*].ghost", "all": True})
        assert is_extract_error(out["fee_ids"])


# ============ 静态校验 ============

def _case(nodes=("n_dict", "n_cost")):
    return {"nodes": [{"id": n, "data": {"label": n}} for n in nodes],
            "edges": [{"id": "e", "source": "n_dict", "target": "n_cost"}]}


class TestTranslateValidation:
    def _configs(self, body):
        return [
            {"node_id": "n_dict", "params": {"body": {}},
             "post_extract": [{"name": "cost_dict", "source": "list_match",
                               "json_path": "$.data.list", "key_field": "k",
                               "value_field": "v"}]},
            {"node_id": "n_cost", "params": {"body": body}},
        ]

    def test_legal_translate_with_ref_passes(self):
        body = {"put_amount.standard_list.0.cost_id": {
            "source": "translate", "value": "报关费",
            "ref": {"node_id": "n_dict", "var_path": "cost_dict"}}}
        assert validate_case_configs(_case(), self._configs(body)) == []

    def test_translate_without_map_or_ref_is_rejected(self):
        body = {"service_project": {"source": "translate", "value": "报关"}}
        errs = validate_case_configs(_case(), self._configs(body))
        assert any("需要 map 映射或 ref" in e for e in errs)

    def test_dangling_ref_variable_is_rejected_like_ref(self):
        body = {"p": {"source": "translate", "value": "x",
                      "ref": {"node_id": "n_dict", "var_path": "ghost"}}}
        errs = validate_case_configs(_case(), self._configs(body))
        assert any("悬空引用" in e for e in errs)
