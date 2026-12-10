"""把 JSON 值压到给定的字节数以内（core/json_budget.py）：步骤落库的上限靠它。

真实场景（审计 R34）：查列表的接口返回 20 MB，步骤这一行就有 20 MB，超过数据库单行 /
单个报文的上限——这一步落库失败，执行被标成失败，这一步的记录还丢了。
"""
import json

import pytest

from app.core.json_budget import TRUNCATED_KEY, clip_text, fit_json, is_truncated, json_bytes


def _list_body(count):
    return {"code": 200, "msg": "ok", "data": {"total": count, "list": [
        {"id": i, "name": f"订单{i:06d}", "amount": 100 + i} for i in range(count)]}}


class TestWhatFitsIsLeftAlone:
    def test_a_value_within_the_limit_is_the_same_object(self):
        body = _list_body(50)
        assert fit_json(body, 8192) is body
        assert is_truncated(body) is False

    def test_the_limit_is_measured_in_bytes_of_the_stored_json(self):
        """按存库时实际发出的报文算：SQLAlchemy 用 json.dumps 的默认写法序列化，
        中文转成 6 字节的转义序列——一个汉字算 6 字节，不是 3 个"""
        body = {"msg": "中文"}
        assert json_bytes(body) == len(json.dumps(body).encode("utf-8")) > len(json.dumps(body, ensure_ascii=False).encode("utf-8"))
        assert fit_json(body, json_bytes(body)) is body
        assert is_truncated(fit_json(body, json_bytes(body) - 1)) is True

    def test_none_and_small_scalars(self):
        assert fit_json(None, 64) is None
        assert fit_json(3, 64) == 3 and fit_json("abc", 64) == "abc"


class TestOversizedValues:
    def test_a_long_list_keeps_its_head_and_says_how_much_was_dropped(self):
        body = _list_body(5000)

        fitted = fit_json(body, 4096)

        assert json_bytes(fitted) <= 4096
        assert (fitted["code"], fitted["msg"], fitted["data"]["total"]) == (200, "ok", 5000)
        kept = fitted["data"]["list"]
        assert kept[:-1] == body["data"]["list"][:len(kept) - 1]      # 前面的元素一个字节都没变
        # 截断处写明还有多少没保存；保存下来的 + 没保存的 = 原来的条数
        assert kept[-1] == {TRUNCATED_KEY: f"后面还有 {5000 - (len(kept) - 1)} 个"}
        assert fitted[TRUNCATED_KEY] == {"original_bytes": json_bytes(body)}    # 顶层写明原来多大
        assert is_truncated(fitted) is True

    def test_a_top_level_list(self):
        body = [{"id": i} for i in range(2000)]

        fitted = fit_json(body, 1024)

        assert isinstance(fitted, list) and json_bytes(fitted) <= 1024
        assert fitted[0] == {"id": 0}
        assert TRUNCATED_KEY in fitted[-1] and "original_bytes" in fitted[-1][TRUNCATED_KEY]
        assert is_truncated(fitted) is True

    def test_an_overlong_string_is_cut_and_says_how_long_it_was(self):
        fitted = fit_json({"msg": "x" * 5000, "code": 200}, 1024)

        assert json_bytes(fitted) <= 1024
        assert fitted["code"] == 200
        assert fitted["msg"].startswith("xxxxx") and "5000" in fitted["msg"] and fitted["msg"].endswith("字符）")
        assert is_truncated(fitted) is True

    def test_a_top_level_string_is_wrapped_with_a_mark(self):
        fitted = fit_json("y" * 5000, 256)

        assert json_bytes(fitted) <= 256
        assert fitted["text"].startswith("yyyy") and fitted[TRUNCATED_KEY]["original_bytes"] == json_bytes("y" * 5000)
        assert is_truncated(fitted) is True

    def test_whats_dropped_is_named_and_what_fits_in_part_is_cut_not_dropped(self):
        body = {"first": "a" * 600, "second": "b" * 600, "third": "c" * 600}

        fitted = fit_json(body, 1000)

        assert json_bytes(fitted) <= 1000
        assert fitted["first"] == "a" * 600                       # 放得下的一个字节不动
        assert fitted["second"].startswith("bbb") and fitted["second"].endswith("字符）")   # 放了一部分：截短了留着
        assert "third" not in fitted                              # 塞不下的：不保存，名字留在说明里
        assert fitted[TRUNCATED_KEY] == {"original_bytes": json_bytes(body), "note": "未保存的字段：third"}

    def test_the_note_names_what_comes_right_after_what_was_kept(self):
        """说明和实际保存的要一致：没保存的从哪一个起，说明里就是哪一个"""
        body = {f"k{i:03d}": "v" * 100 for i in range(60)}

        fitted = fit_json(body, 2400)

        kept = [key for key in fitted if key != TRUNCATED_KEY]
        assert kept == [f"k{i:03d}" for i in range(len(kept))]             # 从头连续保存
        assert all(fitted[key] == "v" * 100 for key in kept)                # 保存下来的一个字节没变
        assert kept[-1] == "k018"
        assert fitted[TRUNCATED_KEY]["note"] == "未保存的字段：k019 等"    # 说明里的名字紧接在保存下来的后面

    def test_a_field_that_makes_way_and_cannot_come_back_is_named_too(self):
        """为了让说明放得下，最后放进去的字段让了位；让出地方后连一小截都放不回去，
        它也算进「没保存的」——说明里第一个名字就是它"""
        body = {"a": 1, "b": "x" * 300, "c": 3}

        fitted = fit_json(body, 210)

        assert json_bytes(fitted) <= 210
        assert fitted == {TRUNCATED_KEY: {"original_bytes": json_bytes(body), "note": "未保存的字段：a 等"}}

    def test_a_list_item_that_makes_way_comes_back_cut_shorter(self):
        """说明放不下时让位的元素，腾出地方后还塞得下一小截就截短了放回去"""
        body = ["x" * 200, "y" * 200, "z" * 200]

        fitted = fit_json(body, 400)

        assert json_bytes(fitted) <= 400
        kept, mark = fitted
        assert kept.startswith("xxxx") and kept.endswith("字符）") and len(kept) < 150   # 截短了留着
        assert mark == {TRUNCATED_KEY: {"original_bytes": json_bytes(body), "note": "后面还有 2 个"}}

    def test_a_short_list_of_long_strings_cuts_every_element_instead_of_dropping_one(self):
        """只有两个元素、都放得下一部分：各截各的，一个都不丢，也就不需要「后面还有 N 个」"""
        body = ["x" * 300, "y" * 300]

        fitted = fit_json(body, 500)

        assert json_bytes(fitted) <= 500
        first, second, mark = fitted
        assert (first.startswith("xxx"), second.startswith("yyy")) == (True, True)
        assert first.endswith("字符）") and second.endswith("字符）")
        assert mark == {TRUNCATED_KEY: {"original_bytes": json_bytes(body)}}

    def test_nested_containers_mark_where_they_were_cut(self):
        body = {"data": {"tags": [f"t{i}" for i in range(500)], "meta": {"x": 1, "big": "z" * 3000}},
                "page": 3}

        fitted = fit_json(body, 900)

        assert json_bytes(fitted) <= 900
        assert fitted["page"] == 3 and fitted["data"]["meta"]["x"] == 1
        assert TRUNCATED_KEY in fitted["data"]["tags"][-1]   # 列表在哪截的，就在哪里写明
        assert is_truncated(fitted) is True

    @pytest.mark.parametrize("value", [
        None, 3, "abc", [], {}, [1], {"a": [1, 2]}, {"a": "中" * 50}, _list_body(300),
        [{"id": i, "note": "n" * 40} for i in range(300)], "s" * 4000,
        {"k" + "长" * 30 + str(i): "v" * 200 for i in range(40)},
    ])
    @pytest.mark.parametrize("limit", [64, 65, 71, 100, 333, 1024])
    def test_whatever_the_shape_the_result_fits_and_says_so(self, value, limit):
        """各种形状 × 各种上限：要么放得下，要么带着截断标记放得下"""
        fitted = fit_json(value, limit)

        assert json_bytes(fitted) <= limit
        assert (fitted is value) == (json_bytes(value) <= limit)
        assert is_truncated(fitted) == (json_bytes(value) > limit)


    def test_a_number_on_top_is_wrapped_like_a_string(self):
        """顶层的标量放不下（比如一个很长的整数）：也包一层、带上标记，不抛错"""
        fitted = fit_json(int("9" * 70), 64)

        assert json_bytes(fitted) <= 64 and is_truncated(fitted)
        assert fitted["text"].startswith("999")

    def test_keys_that_are_not_strings_are_counted_as_written(self):
        """json.dumps 把数字键也写成带引号的字符串：字节数要按写出去的样子算，不然会超限"""
        body = {i: "v" * 27 for i in range(111)}

        fitted = fit_json(body, 4096)

        assert json_bytes(fitted) <= 4096 and is_truncated(fitted)


class TestClipText:
    """给定宽的文本列用的裁剪：断言记录的文案列是 500 字符，实际值 / 期望值列是 TEXT（按字节算）"""

    def test_what_fits_is_left_alone(self):
        assert clip_text("abc", 3) == "abc" and clip_text("订单", 2) == "订单"
        assert clip_text("订单", 6, by_bytes=True) == "订单"                 # TEXT 按字节算：两个汉字是 6 字节

    def test_cuts_by_characters_or_by_bytes_and_says_how_long_it_was(self):
        cut = clip_text("字" * 800, 500)
        assert len(cut) == 500 and cut.endswith("…（共 800 字符，已截断）")
        cut = clip_text("字" * 800, 100, by_bytes=True)
        assert len(cut.encode("utf-8")) <= 100 and cut.endswith("已截断）")
        assert clip_text("a" * 900, 64, by_bytes=True).encode("utf-8")[64:] == b""


class TestTheMark:
    def test_is_truncated_only_looks_at_the_top_level(self):
        """顶层有标记才算（对象看键，列表看最后一个元素）；嵌在里面某个列表上的标记说明外层是完整的"""
        assert is_truncated({"a": 1, TRUNCATED_KEY: {"original_bytes": 9}}) is True
        assert is_truncated([1, 2, {TRUNCATED_KEY: "后面还有 3 个"}]) is True
        assert is_truncated(fit_json({"a": {"tags": [1, 2, 3], "big": "x" * 5000}}, 300)) is True

        assert is_truncated({"a": 1}) is False
        assert is_truncated({"a": {TRUNCATED_KEY: "x"}}) is False
        assert is_truncated([1, {TRUNCATED_KEY: "x"}, 2]) is False             # 不在最后一个位置上：是普通数据
        assert is_truncated([1, 2]) is False
        assert is_truncated(None) is False and is_truncated("x") is False and is_truncated(7) is False
