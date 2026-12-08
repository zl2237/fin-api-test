"""接口文档入库与漂移检查（scripts/export_openapi.py）。

接口的请求 / 响应结构一变，前端类型、调用方、文档都受影响。导出结果提交进仓库，
接口变动就会出现在代码评审的 diff 里；忘了同步时这条测试和 CI 的 --check 都会失败。
"""
import importlib.util
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
BACKEND = REPO_ROOT / "platform" / "backend"


def _load_script(name: str):
    spec = importlib.util.spec_from_file_location(f"_repo_script_{name}", REPO_ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


export_openapi = _load_script("export_openapi")


class TestExportOpenapi:
    def test_render_is_stable_json_with_a_trailing_newline(self):
        assert export_openapi.render({"b": 1, "a": "中文"}) == '{\n  "b": 1,\n  "a": "中文"\n}\n'

    def test_change_description_names_added_and_removed_paths(self):
        before = json.dumps({"paths": {"/api/a": {}, "/api/old": {}}})
        after = json.dumps({"paths": {"/api/a": {}, "/api/new": {}}})
        description = export_openapi._describe_change(before, after)
        assert "新增接口 1 个（如 /api/new）" in description and "删除接口 1 个（如 /api/old）" in description

    def test_change_description_for_shape_only_changes(self):
        before = json.dumps({"paths": {"/api/a": {"get": {"x": 1}}}})
        after = json.dumps({"paths": {"/api/a": {"get": {"x": 2}}}})
        assert export_openapi._describe_change(before, after) == "接口的请求 / 响应结构有变动"

    def test_the_committed_document_matches_the_code(self):
        """接口有变动而没重新导出：这条测试和 CI 的 --check 都会失败"""
        committed = (BACKEND / "openapi.json").read_text(encoding="utf-8")
        assert export_openapi.render(export_openapi.build_schema()) == committed

    def test_check_mode_passes_when_in_sync(self, capsys):
        assert _run_main("--check") == 0
        assert "与代码一致" in capsys.readouterr().out

    def test_check_mode_fails_when_the_document_is_stale(self, monkeypatch, tmp_path):
        stale = tmp_path / "openapi.json"
        stale.write_text(json.dumps({"openapi": "3.1.0", "paths": {"/api/x": {}}}), encoding="utf-8")
        monkeypatch.setattr(export_openapi, "OUTPUT", stale)
        assert _run_main("--check") == 1

    def test_check_mode_message_tells_what_to_do(self, monkeypatch, tmp_path, capsys):
        stale = tmp_path / "openapi.json"
        stale.write_text(json.dumps({"openapi": "3.1.0", "paths": {"/api/removed": {}}}), encoding="utf-8")
        monkeypatch.setattr(export_openapi, "OUTPUT", stale)
        assert _run_main("--check") == 1
        out = capsys.readouterr().out
        assert "删除接口 1 个" in out and "python scripts/export_openapi.py" in out

    def test_write_mode_round_trips(self, monkeypatch, tmp_path, capsys):
        target = tmp_path / "openapi.json"
        monkeypatch.setattr(export_openapi, "OUTPUT", target)
        assert _run_main() == 0
        assert "已写入" in capsys.readouterr().out
        monkeypatch.setattr(export_openapi, "OUTPUT", target)
        assert _run_main("--check") == 0

    def test_document_keeps_the_trailing_newline_and_crlf_is_tolerated(self, monkeypatch, tmp_path):
        target = tmp_path / "openapi.json"
        target.write_text((BACKEND / "openapi.json").read_text(encoding="utf-8"), encoding="utf-8", newline="\r\n")
        monkeypatch.setattr(export_openapi, "OUTPUT", target)
        assert _run_main("--check") == 0


def _run_main(*argv: str) -> int:
    original = sys.argv
    try:
        sys.argv = ["export_openapi.py", *argv]
        return export_openapi.main()
    finally:
        sys.argv = original
