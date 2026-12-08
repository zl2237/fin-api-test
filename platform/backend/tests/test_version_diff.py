"""版本对比不被快照格式升级干扰。

快照格式会演进：用例的 env_id、节点的 env_id / contract_template_id、接口的 templates 都是
2026-12-08 才加进快照的。升级前打的版本里没有这些键——拿它和升级后的版本对比，内容一模一样
的用例 / 接口也会全部被标成「已修改」，版本对比页整屏都是噪音。

纯函数测试，不连库。
"""
from types import SimpleNamespace

from app.crud import versions


def _old_case(name, *, description=None):
    """升级前的快照格式：用例没有 env_id，节点没有 env_id / contract_template_id"""
    return {
        "id": 1, "group_id": None, "name": name, "description": description,
        "dag_config": {"nodes": [{"id": "n1"}], "edges": []}, "sort_order": 0,
        "node_configs": [{"node_id": "n1", "api_id": 3, "post_extract": [],
                          "assertions": [], "wait_after_ms": 0}],
    }


def _new_case(name, *, description=None, env_id=7, node_env_id=None, template_id=None):
    case = _old_case(name, description=description)
    case["env_id"] = env_id
    case["node_configs"][0].update(env_id=node_env_id, contract_template_id=template_id)
    return case


def _old_api(code):
    """升级前的快照格式：接口没有 templates"""
    return {
        "id": 2, "group_id": None, "name": "下单", "code": code, "category": None, "method": "POST",
        "path": "/order", "description": None, "request_template": {}, "headers_template": {},
        "crypto_config": None, "sort_order": 0, "fields": [],
    }


def _new_api(code, templates=None):
    api = _old_api(code)
    api["templates"] = templates if templates is not None else [{"id": 5, "name": "精简", "field_keys": ["a"]}]
    return api


def _diff_cases(base_cases, target_cases):
    return versions.diff_project_versions(
        SimpleNamespace(snapshot={"cases": base_cases}),
        SimpleNamespace(snapshot={"cases": target_cases}),
    )["cases"]


class TestDiffAcrossSnapshotFormats:
    def test_identical_content_in_old_and_new_format_is_not_modified(self):
        result = _diff_cases([_old_case("下单链路")], [_new_case("下单链路")])

        assert result == {"added": [], "removed": [], "modified": []}

    def test_apis_identical_apart_from_templates_key(self):
        result = versions.diff_project_versions(
            SimpleNamespace(snapshot={"apis": [_old_api("order_create")]}),
            SimpleNamespace(snapshot={"apis": [_new_api("order_create")]}),
        )["apis"]

        assert result["modified"] == []

    def test_real_content_change_across_formats_is_still_reported(self):
        result = _diff_cases([_old_case("下单链路")], [_new_case("下单链路", description="改了描述")])

        assert [m["key"] for m in result["modified"]] == ["下单链路"]

    def test_binding_change_between_two_new_format_versions_is_reported(self):
        """剔除的是「一边没有的键」；两边都有的键照常比较——新格式版本之间的绑定变化不漏报"""
        result = _diff_cases([_new_case("下单链路", env_id=7)], [_new_case("下单链路", env_id=8)])

        assert [m["key"] for m in result["modified"]] == ["下单链路"]

    def test_node_binding_change_is_reported(self):
        result = _diff_cases([_new_case("下单链路", template_id=None)],
                             [_new_case("下单链路", template_id=9)])

        assert [m["key"] for m in result["modified"]] == ["下单链路"]

    def test_template_content_change_is_reported(self):
        result = versions.diff_project_versions(
            SimpleNamespace(snapshot={"apis": [_new_api("order_create")]}),
            SimpleNamespace(snapshot={"apis": [_new_api("order_create", templates=[
                {"id": 5, "name": "精简", "field_keys": ["a", "b"]}])]}),
        )["apis"]

        assert [m["key"] for m in result["modified"]] == ["order_create"]

    def test_node_added_or_removed_is_a_change(self):
        more_nodes = _new_case("下单链路")
        more_nodes["node_configs"].append({"node_id": "n2", "api_id": 4, "post_extract": [],
                                           "assertions": [], "wait_after_ms": 0, "env_id": None,
                                           "contract_template_id": None})

        assert [m["key"] for m in _diff_cases([_new_case("下单链路")], [more_nodes])["modified"]] == ["下单链路"]
        assert [m["key"] for m in _diff_cases([more_nodes], [_new_case("下单链路")])["modified"]] == ["下单链路"]

    def test_added_and_removed_entries_are_unaffected(self):
        result = _diff_cases([_old_case("旧用例")], [_new_case("新用例")])

        assert [a["key"] for a in result["added"]] == ["新用例"]
        assert [r["key"] for r in result["removed"]] == ["旧用例"]
