"""导出 OpenAPI 文档到 platform/backend/openapi.json。

    python scripts/export_openapi.py          写入文件（接口有变动后运行，并把结果一起提交）
    python scripts/export_openapi.py --check  只比对不写，有出入就失败（CI 用）

为什么要入库：接口的请求 / 响应结构一变，前端类型、调用方、文档都受影响。把导出结果提交进
仓库，任何接口变动都会出现在代码评审的 diff 里；忘了同步时 CI 会失败。

文档入口（DOCS_ENABLED）关着也能导出：这里直接从路由表生成，不依赖 /openapi.json 是否开放。
"""
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "platform" / "backend"
OUTPUT = BACKEND_DIR / "openapi.json"


def build_schema() -> dict:
    """导入应用并生成 OpenAPI 文档。导入 app 需要的环境变量只在这里补上（不连库）。"""
    os.environ.setdefault("JWT_SECRET_KEY", "openapi-export")
    os.environ.setdefault("DB_PASSWORD", "openapi-export")
    os.environ.setdefault("PYTHON_DOTENV_DISABLED", "1")
    sys.path.insert(0, str(BACKEND_DIR))
    from app.main import app  # noqa: E402  先补环境变量再导入

    schema = app.openapi()
    assert schema is not None, "应用没有生成 OpenAPI 文档"
    return schema


def render(schema: dict) -> str:
    return json.dumps(schema, indent=2, ensure_ascii=False) + "\n"


def _display(path: Path) -> str:
    """仓库内的路径显示成相对路径；仓库外的（比如测试里的临时文件）显示绝对路径"""
    try:
        return path.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return str(path)


def _describe_change(before: str, after: str) -> str:
    try:
        old_paths = set(json.loads(before).get("paths", {}))
        new_paths = set(json.loads(after).get("paths", {}))
    except ValueError:
        return ""
    added = sorted(new_paths - old_paths)
    removed = sorted(old_paths - new_paths)
    parts = []
    if added:
        parts.append(f"新增接口 {len(added)} 个（如 {added[0]}）")
    if removed:
        parts.append(f"删除接口 {len(removed)} 个（如 {removed[0]}）")
    return "；".join(parts) or "接口的请求 / 响应结构有变动"


def main() -> int:
    check_only = "--check" in sys.argv[1:]
    content = render(build_schema())
    if check_only:
        current = OUTPUT.read_text(encoding="utf-8") if OUTPUT.is_file() else ""
        if current.replace("\r\n", "\n") != content:
            print(f"[openapi] {_display(OUTPUT)} 与代码不一致：{_describe_change(current, content)}")
            print("[openapi] 请运行 python scripts/export_openapi.py 重新生成并提交")
            return 1
        print(f"[openapi] 与代码一致（{len(json.loads(content).get('paths', {}))} 个接口）")
        return 0
    OUTPUT.write_text(content, encoding="utf-8", newline="\n")
    print(f"[openapi] 已写入 {_display(OUTPUT)}"
          f"（{len(json.loads(content).get('paths', {}))} 个接口）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
