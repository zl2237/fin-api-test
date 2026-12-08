"""架构守卫（重构路线图批次 1）。

给「结构不许再变坏」立几条能失败的测试。分两类：

硬规则（没有基线，违反即失败）
- `app/core/` 不得依赖任何业务模块：它是基础设施包，被所有人依赖，一旦反向依赖就成环
- 只许 `app/path_setup.py` 改 `sys.path`
- 测试不得自己建 SQLite 引擎：一律走 conftest 的 `make_sqlite_engine`（外键约束默认打开）

棘轮规则（带基线）
- `print` 调用、函数内延迟 import：每个文件的数量必须与基线完全相等。变少时测试会失败
  并提示把基线调低——基线不跟着降，下次回涨就发现不了；变多直接失败
- 自己读环境变量的文件：只能变少，清零之后这条规则变成硬规则。环境变量散在各处读的话，
  配置项没有清单、改一个要在全仓库找，也测不了——统一收进 `app/core/settings.py`
"""
import ast
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
APP = BACKEND / "app"
TESTS = BACKEND / "tests"
SETTINGS = "app/core/settings.py"
PATH_SETUP = "app/path_setup.py"

# ---- 棘轮基线（2026-12-08）----
PRINT_BASELINE = {
    "app/crud/executions.py": 1,
    "app/engine/dag_executor.py": 10,
    "app/main.py": 6,
    "app/routers/files.py": 2,
    "app/services/dataset_service.py": 1,
    "app/services/file_helpers.py": 1,
    "app/services/notifier.py": 12,
    "app/services/request_sender.py": 1,
    "app/services/runtime_service.py": 13,
    "app/services/scheduler.py": 13,
}
DELAYED_IMPORT_BASELINE = {
    "app/auth.py": 1,
    "app/crud/executions.py": 1,
    "app/crud/legacy.py": 1,
    "app/database.py": 6,
    "app/engine/assertion_engine.py": 1,
    "app/engine/dag_executor.py": 1,
    "app/engine/events.py": 1,
    "app/engine/orchestration.py": 1,
    "app/engine/param_resolver.py": 1,
    "app/engine/runner.py": 2,
    "app/engine/validation.py": 1,
    "app/engine/variables.py": 1,
    "app/main.py": 1,
    "app/routers/apis.py": 4,
    "app/routers/datasets.py": 2,
    "app/routers/environments.py": 9,
    "app/routers/projects.py": 1,
    "app/routers/schedules.py": 1,
    "app/routers/testcases.py": 12,
    "app/routers/versions.py": 2,
    "app/services/case_combine_service.py": 5,
    "app/services/contract_sync.py": 1,
    "app/services/dataset_service.py": 1,
    "app/services/execution_launcher.py": 1,
    "app/services/notifier.py": 7,
    "app/services/plan_executor.py": 4,
    "app/services/replay_service.py": 1,
    "app/services/runtime_service.py": 4,
}

# 还在自己读环境变量的文件（位置：行号）。只能变少；清零后把这条规则改成硬规则。
# 散在各处读的话，配置项没有清单、改一个要在全仓库找，也测不了——统一收进 core/settings.py。
ENV_READ_BASELINE = {
    "app/auth.py": [24],
    "app/database.py": [23, 30, 32, 33, 34, 44],
    "app/main.py": [16, 67, 110, 131, 184],
    "app/routers/auth.py": [19],
    "app/routers/files.py": [31],
    "app/services/file_helpers.py": [9],
    "app/services/scheduler.py": [88],
}


def _py_files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*.py") if "__pycache__" not in p.parts)


def _abs_module(file: str, node: ast.ImportFrom) -> list[str]:
    """把一条 from-import 解析成绝对模块名（按文件在 app/ 下的位置推算相对层级）"""
    parts = file.split("/")
    if node.level == 0:
        base = []
    else:
        base = parts[:len(parts) - node.level]  # 文件所在包是 parts[:-1]；再往上 level-1 层
    module = ".".join(base + ([node.module] if node.module else []))
    return [f"{module}.{alias.name}" for alias in node.names]


def imports_outside_core(source: str, file: str) -> list[str]:
    """`app/core/` 下的文件里，所有指向 app 其它子包的 import（绝对 / 相对都算）"""
    tree = ast.parse(source)
    targets = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            targets += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            targets += _abs_module(file, node)
    return [
        t for t in targets
        if t == "app" or (t.startswith("app.") and not t.startswith("app.core"))
    ]


def env_reads(source: str) -> list[int]:
    """读环境变量的位置：os.getenv(...)、os.environ[...]、os.environ.get(...)、load_dotenv()"""
    tree = ast.parse(source)
    lines = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "load_dotenv":
            lines.append(node.lineno)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "os" \
                and node.attr in ("getenv", "environ"):
            lines.append(node.lineno)
    return sorted(lines)


def sys_path_mutations(source: str) -> list[int]:
    """改 sys.path 的位置：sys.path.insert/append/extend(...)、对 sys.path 赋值。只读不算"""
    tree = ast.parse(source)

    def is_sys_path(node: ast.AST) -> bool:
        return (isinstance(node, ast.Attribute) and node.attr == "path"
                and isinstance(node.value, ast.Name) and node.value.id == "sys")

    lines = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr in ("insert", "append", "extend") and is_sys_path(node.func.value):
            lines.append(node.lineno)
        if isinstance(node, (ast.Assign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(is_sys_path(t) for t in targets):
                lines.append(node.lineno)
    return sorted(lines)


def print_calls(source: str) -> int:
    tree = ast.parse(source)
    return sum(1 for n in ast.walk(tree)
               if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "print")


def delayed_imports(source: str) -> int:
    """不在模块顶层、也不在顶层 if/try 里的 import（函数、方法、类体、循环内部……）"""
    tree = ast.parse(source)
    found = 0

    def visit(node: ast.AST, at_top: bool) -> None:
        nonlocal found
        for child in ast.iter_child_nodes(node):
            top = at_top and isinstance(node, (ast.Module, ast.If, ast.Try))
            if isinstance(child, (ast.Import, ast.ImportFrom)) and not top:
                found += 1
            visit(child, top)

    visit(tree, True)
    return found


def _counts(func) -> dict[str, int]:
    return {p.relative_to(BACKEND).as_posix(): n
            for p in _py_files(APP) if (n := func(p.read_text(encoding="utf-8")))}


class TestHardRules:
    def test_core_does_not_depend_on_business_modules(self):
        offenders = {}
        for path in _py_files(APP / "core"):
            rel = path.relative_to(BACKEND).as_posix()
            hits = imports_outside_core(path.read_text(encoding="utf-8"), rel)
            if hits:
                offenders[rel] = hits
        assert offenders == {}, f"app/core 是基础设施包，不得反向依赖业务模块: {offenders}"

    def test_only_path_setup_touches_sys_path(self):
        offenders = {}
        for path in _py_files(APP):
            rel = path.relative_to(BACKEND).as_posix()
            lines = sys_path_mutations(path.read_text(encoding="utf-8"))
            if lines and rel != PATH_SETUP:
                offenders[rel] = lines
        assert offenders == {}, f"sys.path 只能在 {PATH_SETUP} 里改: {offenders}"

    def test_tests_do_not_build_their_own_sqlite_engines(self):
        offenders = [p.name for p in _py_files(TESTS)
                     if p.name != "test_architecture.py" and "create_engine(" in p.read_text(encoding="utf-8")]
        assert offenders == [], (
            f"测试建库请用 conftest 的 make_sqlite_engine 夹具（外键约束默认打开）: {offenders}")


class TestRatchets:
    @pytest.mark.parametrize("counter, baseline", [
        (print_calls, PRINT_BASELINE),
        (delayed_imports, DELAYED_IMPORT_BASELINE),
    ], ids=["print", "delayed_import"])
    def test_counts_match_the_baseline_exactly(self, counter, baseline):
        actual = _counts(counter)
        assert actual == baseline, (
            f"基线过期或出现新增。\n"
            f"  有新增：删掉它，或者先在 RISK_BACKLOG.md 登记再调基线。\n"
            f"  只是变少：把基线更新为\n{actual!r}"
        )

    def test_baseline_lists_real_files(self):
        known = set(PRINT_BASELINE) | set(DELAYED_IMPORT_BASELINE) | set(ENV_READ_BASELINE)
        missing = sorted(f for f in known if not (BACKEND / f).is_file())
        assert missing == [], "基线里有已经不存在的文件，删掉它们"

    def test_environment_reads_shrink_with_the_baseline(self):
        offenders = {}
        for path in _py_files(APP):
            rel = path.relative_to(BACKEND).as_posix()
            lines = env_reads(path.read_text(encoding="utf-8"))
            if lines and rel != SETTINGS:
                offenders[rel] = lines
        assert offenders == ENV_READ_BASELINE, (
            f"环境变量只应在 {SETTINGS} 里读。有新增：删掉它。只是变少：把基线更新为\n{offenders!r}"
            + ("\n（基线已清零：把这条规则并进上面的硬规则）" if not offenders else "")
        )


class TestTheGuardItselfCanFail:
    """守卫的判定逻辑也要能被验证：每条规则给一个最小的正例和一个反例"""

    def test_core_import_detection(self):
        bad = "from .. import models\nfrom app.crud import legacy\nfrom .errors import AppError\nimport os\n"
        assert imports_outside_core(bad, "app/core/logging.py") == ["app.models", "app.crud.legacy"]
        assert imports_outside_core("from . import errors\nfrom app.core.settings import settings", "app/core/x.py") == []

    def test_env_read_detection(self):
        bad = "import os\nx = os.getenv('A')\ny = os.environ['B']\nos.environ.get('C')\n"
        assert env_reads(bad) == [2, 3, 4]
        assert env_reads("import os\nos.path.join('a', 'b')\n") == []
        assert env_reads("from dotenv import load_dotenv\nload_dotenv()\n") == [2]

    def test_sys_path_mutation_detection(self):
        bad = "import sys\nsys.path.insert(0, 'x')\nsys.path.append('y')\n"
        assert sys_path_mutations(bad) == [2, 3]
        assert sys_path_mutations("import sys\nif 'x' not in sys.path:\n    pass\n") == []

    def test_delayed_import_detection(self):
        code = (
            "import os\n"                 # 顶层
            "try:\n    import json\n"      # 顶层 try：允许
            "except ImportError:\n    pass\n"
            "def f():\n    import re\n"   # 函数内：算
            "class C:\n    import ast\n"  # 类体：算
        )
        assert delayed_imports(code) == 2
        assert print_calls("print('a')\nx = print\n") == 1
