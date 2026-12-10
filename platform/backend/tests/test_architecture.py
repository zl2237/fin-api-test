"""架构守卫（重构路线图批次 1）。

给「结构不许再变坏」立几条能失败的测试。分两类：

硬规则（没有基线，违反即失败）
- `app/core/` 不得依赖任何业务模块：它是基础设施包，被所有人依赖，一旦反向依赖就成环
- 环境变量只许 `app/core/settings.py` 读：散在各处读的话，配置项没有清单、改一个要在
  全仓库找，也测不了
- `app` 内不许改 `sys.path`：平台不依赖仓库根目录的任何模块，不需要把谁加进搜索路径
- `app` 与 `tests` 不得 import 不属于本仓库的本地模块（名单里的模块名历史上曾放在仓库根，批次 2 起不属于这里）
- 测试不得自己建 SQLite 引擎：一律走 conftest 的 `make_sqlite_engine`（外键约束默认打开）
- 执行引擎不直接碰配置表（用例、环境、接口定义、节点配置、契约模板）：配置只来自执行快照
- 引擎包不认识数据库：不 import sqlalchemy、模型、会话工厂和运行时；读写库经注入的出口
- 分层里现在已经是 0 的方向不许回潮：`models` / `schemas` 不依赖业务层；除 `main.py` 外
  谁都不 import `routers`；`crud` 不依赖 `engine`

棘轮规则（带基线）
- `print` 调用、函数内延迟 import：每个文件的数量必须与基线完全相等。变少时测试会失败
  并提示把基线调低——基线不跟着降，下次回涨就发现不了；变多直接失败
- 路由层直接写库的调用、逆向的层间依赖：同样按文件计基线，只许减少（清零排在批次 3、7）
"""
import ast
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
APP = BACKEND / "app"
TESTS = BACKEND / "tests"
SETTINGS = "app/core/settings.py"
# 不属于本仓库的本地模块名（历史上曾放在仓库根）。平台不依赖仓库外的任何本地模块，谁也不许 import 它们
OUTSIDE_REPO_MODULES = frozenset({"api", "config", "data", "db", "flows", "run", "steps", "testcases", "utils"})

# ---- 棘轮基线（2026-12-08 立，批次 2 时下调）----
PRINT_BASELINE = {
    "app/crud/executions.py": 1,
    "app/main.py": 2,  # 只剩初始管理员口令那两行：有意直接打印，不进日志
    "app/routers/files.py": 2,
    "app/services/dataset_service.py": 1,
    "app/services/file_helpers.py": 1,
    "app/services/request_sender.py": 1,
}
DELAYED_IMPORT_BASELINE = {
    "app/auth.py": 1,
    "app/crud/executions.py": 1,
    "app/crud/legacy.py": 1,
    "app/database.py": 5,
    "app/engine/assertion_engine.py": 1,
    "app/engine/param_resolver.py": 1,
    "app/engine/validation.py": 1,
    "app/engine/variables.py": 1,
    "app/runtime/launch.py": 1,
    "app/main.py": 1,
    "app/routers/apis.py": 4,
    "app/routers/datasets.py": 2,
    "app/routers/environments.py": 6,
    "app/routers/projects.py": 1,
    "app/routers/schedules.py": 1,
    "app/routers/testcases.py": 12,
    "app/routers/versions.py": 1,
    "app/services/case_combine_service.py": 5,
    "app/services/contract_sync.py": 1,
    "app/services/dataset_service.py": 1,
    "app/services/execution_launcher.py": 1,
    "app/services/notifier.py": 6,
    "app/services/plan_executor.py": 4,
    "app/services/runtime_service.py": 4,
}

# 路由层直接操作 ORM 会话的调用。路由只该做参数解析和调服务，写库收在 service / crud 里；
# 现有的 50 处留给批次 7（路由瘦身）清零，之前只许减少
ORM_WRITE_BASELINE = {
    "app/routers/api_keys.py": 5,
    "app/routers/apis.py": 10,
    "app/routers/auth.py": 2,
    "app/routers/datasets.py": 1,
    "app/routers/environments.py": 2,
    "app/routers/files.py": 2,
    "app/routers/operation_logs.py": 2,
    "app/routers/plans.py": 12,
    "app/routers/schedules.py": 9,
    "app/routers/testcases.py": 3,
}

# 逆向的层间依赖（按 import 语句计）。目标方向：routers → services → crud → models，
# engine 是被 services 编排的内核。执行器只剩「建运行时、发请求、加解密上下文、契约出入」四处
# engine → services，留给批次 7（内核边界 / 节点执行器）；
# crud → services 留给批次 4（数据访问层）；之前只许减少
LAYERING_BASELINE = {
    "app/crud/legacy.py": 1,
    "app/engine/assertion_engine.py": 1,
    "app/engine/dag_executor.py": 4,
    "app/engine/har_parser.py": 1,
    "app/engine/prepare_request.py": 1,
}

# 哪个包不许依赖哪些包（见 LAYERING_BASELINE）。已经是 0 的组合不在这里，由硬规则守着
FORBIDDEN_FROM = {
    "app/engine": ("services", "crud", "routers"),
    "app/crud": ("services", "routers", "engine"),
}

# 数据定义层不依赖任何业务层
DATA_LAYERS = ("services", "crud", "engine", "routers", "auth")

_SESSION_WRITES = {"add", "add_all", "delete", "commit", "flush", "merge", "refresh", "expunge"}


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


def print_calls(source: str, _file: str = "") -> int:
    tree = ast.parse(source)
    return sum(1 for n in ast.walk(tree)
               if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "print")


def orm_writes(source: str, file: str = "") -> int:
    """路由里直接操作 ORM 会话的调用：db.add / db.delete / db.commit / db.flush / db.refresh …，
    以及 db.query(...).delete(...) / .update(...) 这类批量写。会话变量按惯例叫 db；
    `@router.delete(...)` 是装饰器，普通集合的 `.add` 不是写库，都不算。
    只管路由包：service / crud 里写库是它们的本职"""
    if not file.startswith("app/routers/"):
        return 0
    tree = ast.parse(source)
    count = 0
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        method, receiver = node.func.attr, node.func.value
        on_session = isinstance(receiver, ast.Name) and receiver.id == "db"
        on_query = method in ("delete", "update") and not isinstance(receiver, ast.Name)
        if (on_session and method in _SESSION_WRITES) or on_query:
            count += 1
    return count


def import_statements(source: str, file: str) -> list[tuple[str, ...]]:
    """每条 import 语句引入的绝对模块名（相对 import 按文件在 app/ 下的位置换算）"""
    tree = ast.parse(source)
    statements = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            statements.append(tuple(alias.name for alias in node.names))
        elif isinstance(node, ast.ImportFrom):
            statements.append(tuple(_abs_module(file, node)))
    return statements


def _reaches(names: tuple[str, ...], packages) -> bool:
    return any(name == f"app.{package}" or name.startswith(f"app.{package}.")
               for name in names for package in packages)


# 配置表的模型：用例、环境、接口定义与字段、节点配置、契约模板、按项目的环境绑定。
# 执行引擎的配置只来自快照（engine/snapshot.py），不许在执行期直接读这些表
CONFIG_MODELS = frozenset({"TestCase", "Environment", "ApiDefinition", "ApiField", "CaseNodeConfig",
                           "ApiContractTemplate", "CaseProjectEnv"})
EXECUTOR = "app/engine/dag_executor.py"


def config_model_reads(source: str) -> list[str]:
    """源码里直接碰配置表模型的地方（models.TestCase / models.Environment / …）"""
    return [f"{node.value.id}.{node.attr}" for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Attribute) and node.attr in CONFIG_MODELS
            and isinstance(node.value, ast.Name) and node.value.id == "models"]


# 引擎包不许认识的东西：数据库会话（sqlalchemy）、模型、会话工厂、运行时
ENGINE_OFF_LIMITS = ("sqlalchemy", "app.models", "app.database", "app.runtime")


def database_imports(source: str, file: str) -> list[str]:
    """一个文件里 import 到引擎不许认识的那几样的语句（按解析出来的模块名计，函数内 import 也算）"""
    tree = ast.parse(source)
    targets: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            targets += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            targets += _abs_module(file, node)
    return sorted({target for target in targets
                   if any(target == limit or target.startswith(limit + ".") for limit in ENGINE_OFF_LIMITS)})


def upward_imports(source: str, file: str = "") -> int:
    """违反分层方向的 import 语句数（见 FORBIDDEN_FROM）。不在清单里的文件一律是 0"""
    packages = next((p for prefix, p in FORBIDDEN_FROM.items() if file.startswith(prefix + "/")), ())
    return sum(1 for names in import_statements(source, file) if _reaches(names, packages))


def delayed_imports(source: str, _file: str = "") -> int:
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
    return {rel: n for path in _py_files(APP)
            if (n := func(path.read_text(encoding="utf-8"), rel := path.relative_to(BACKEND).as_posix()))}


class TestHardRules:
    def test_core_does_not_depend_on_business_modules(self):
        offenders = {}
        for path in _py_files(APP / "core"):
            rel = path.relative_to(BACKEND).as_posix()
            hits = imports_outside_core(path.read_text(encoding="utf-8"), rel)
            if hits:
                offenders[rel] = hits
        assert offenders == {}, f"app/core 是基础设施包，不得反向依赖业务模块: {offenders}"

    def test_lower_layers_never_import_upwards(self):
        """已经是 0 的分层方向不留基线：出现即失败"""
        offenders = {}
        for path in _py_files(APP):
            rel = path.relative_to(BACKEND).as_posix()
            forbidden = set(DATA_LAYERS) if rel in ("app/models.py", "app/schemas.py") else set()
            if rel.startswith("app/crud/"):
                forbidden |= {"routers", "engine"}
            # 路由只由 main.py 装配；路由包内部互相引用不算
            if rel != "app/main.py" and not rel.startswith("app/routers/"):
                forbidden.add("routers")
            hits = [names for names in import_statements(path.read_text(encoding="utf-8"), rel)
                    if _reaches(names, forbidden)]
            if hits:
                offenders[rel] = hits
        assert offenders == {}, f"分层方向被破坏（下层 import 了上层）: {offenders}"

    def test_only_settings_reads_environment_variables(self):
        offenders = {}
        for path in _py_files(APP):
            rel = path.relative_to(BACKEND).as_posix()
            lines = env_reads(path.read_text(encoding="utf-8"))
            if lines and rel != SETTINGS:
                offenders[rel] = lines
        assert offenders == {}, f"环境变量只能在 {SETTINGS} 里读: {offenders}"

    def test_nothing_in_app_touches_sys_path(self):
        offenders = {}
        for path in _py_files(APP):
            rel = path.relative_to(BACKEND).as_posix()
            lines = sys_path_mutations(path.read_text(encoding="utf-8"))
            if lines:
                offenders[rel] = lines
        assert offenders == {}, (
            f"app 内不许改 sys.path：平台不依赖仓库根目录的任何模块，要用的模块收进 app 里: {offenders}")

    def test_nothing_imports_modules_outside_the_repo(self):
        """批次 2：平台后端和它的测试都不得 import 不属于本仓库的本地模块"""
        offenders = {}
        for path in _py_files(APP) + _py_files(TESTS):
            rel = path.relative_to(BACKEND).as_posix()
            roots = {name.split(".")[0]
                     for names in import_statements(path.read_text(encoding="utf-8"), rel) for name in names}
            outside = sorted(roots & OUTSIDE_REPO_MODULES)
            if outside:
                offenders[rel] = outside
        assert offenders == {}, (
            f"这些文件 import 了不属于本仓库的本地模块；需要的代码在 app 里自己留一份: {offenders}")

    def test_tests_do_not_build_their_own_sqlite_engines(self):
        offenders = [p.name for p in _py_files(TESTS)
                     if p.name != "test_architecture.py" and "create_engine(" in p.read_text(encoding="utf-8")]
        assert offenders == [], (
            f"测试建库请用 conftest 的 make_sqlite_engine 夹具（外键约束默认打开）: {offenders}")

    def test_the_executor_reads_no_config_tables(self):
        """执行引擎的配置只来自快照：dag_executor.py 里不许出现配置表的模型（用例、环境、接口定义
        与字段、节点配置、契约模板）。绕过快照去读库，审计 REL-12 就回来了——而节点级的单元测试
        用的是替身数据库，执行器偷偷去查库也发现不了"""
        offenders = config_model_reads((BACKEND / EXECUTOR).read_text(encoding="utf-8"))
        assert offenders == [], (
            f"{EXECUTOR} 直接引用了配置表 {offenders}：配置读快照（engine/snapshot.py），"
            f"要用新的字段先加进快照")

    def test_the_engine_knows_no_database(self):
        """引擎包只做计算：不 import sqlalchemy、模型、会话工厂，也不 import 运行时。它和数据库
        打交道的唯一方式是注入的出口（engine/events.py 的 ExecutionIO）。此前执行器直接持有会话，
        一条执行从开跑到收尾一直占着一个连接"""
        offenders = {}
        for path in _py_files(APP / "engine"):
            rel = path.relative_to(BACKEND).as_posix()
            hits = database_imports(path.read_text(encoding="utf-8"), rel)
            if hits:
                offenders[rel] = hits
        assert offenders == {}, (
            f"引擎包不得认识数据库（会话、模型、会话工厂、运行时）："
            f"读写库的事交给调用方经出口注入，见 runtime/persistence.py: {offenders}")


class TestRatchets:
    @pytest.mark.parametrize("counter, baseline", [
        (print_calls, PRINT_BASELINE),
        (delayed_imports, DELAYED_IMPORT_BASELINE),
        (orm_writes, ORM_WRITE_BASELINE),
        (upward_imports, LAYERING_BASELINE),
    ], ids=["print", "delayed_import", "orm_writes", "layering"])
    def test_counts_match_the_baseline_exactly(self, counter, baseline):
        actual = _counts(counter)
        assert actual == baseline, (
            f"基线过期或出现新增。\n"
            f"  有新增：删掉它；确实要留，先写明原因再调基线。\n"
            f"  只是变少：把基线更新为\n{actual!r}"
        )

    def test_baseline_lists_real_files(self):
        known = (set(PRINT_BASELINE) | set(DELAYED_IMPORT_BASELINE)
                 | set(ORM_WRITE_BASELINE) | set(LAYERING_BASELINE))
        missing = sorted(f for f in known if not (BACKEND / f).is_file())
        assert missing == [], "基线里有已经不存在的文件，删掉它们"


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

    def test_orm_write_detection(self):
        code = (
            "db.add(obj)\n"                                   # 会话写：算
            "db.commit()\n"                                    # 算
            "db.query(User).filter(User.id == 1).delete()\n"  # 查询对象上的批量写：算
            "@router.delete('/{id}')\ndef d(): pass\n"        # 装饰器：不算
            "used.add(code)\n"                                # 普通集合：不算
            "db.query(User).all()\n"                          # 读：不算
        )
        assert orm_writes(code, "app/routers/x.py") == 3
        assert orm_writes(code, "app/crud/x.py") == 0  # 数据访问层写库是本职

    def test_upward_import_detection(self):
        engine = "from ..services import notifier\nfrom ..crud.executions import x\nimport app.services.y\n"
        assert upward_imports(engine, "app/engine/dag_executor.py") == 3
        assert upward_imports("from ..services import x\n", "app/routers/plans.py") == 0  # 路由依赖服务是正向
        assert upward_imports("from ..services.dataset_service import x\n", "app/crud/legacy.py") == 1
        assert upward_imports("from . import models\n", "app/engine/snapshot.py") == 0

    def test_config_table_detection(self):
        code = (
            "db.get(models.Environment, env_id)\n"           # 读环境表：算
            "db.query(models.ApiDefinition).filter_by(id=1).first()\n"   # 读接口表：算
            "models.ExecutionRecord(id=1)\n"                 # 执行记录不是配置：不算
            "snapshot.env_by_id(env_id)\n"                   # 读快照：不算
            "row.models.Environment.id\n"                    # 不叫 models 的对象：不算
        )
        assert config_model_reads(code) == ["models.Environment", "models.ApiDefinition"]
        assert config_model_reads("x = 1\n") == []

    def test_engine_database_import_detection(self):
        code = (
            "from sqlalchemy.orm import Session\n"            # 会话：算
            "from .. import models\n"                          # 模型：算
            "from ..database import SessionLocal\n"           # 会话工厂：算
            "from ..runtime.persistence import ExecutionStore\n"   # 运行时：算
            "import sqlalchemy\n"                             # 算
            "from ..services.request_sender import send_request\n"  # 引擎现在还依赖的服务：不算（另有棘轮）
            "from .snapshot import ExecutionSnapshot\n"
            "def f():\n    from ..runtime import cancel\n"                     # 函数内 import 也算
        )
        assert database_imports(code, "app/engine/dag_executor.py") == [
            "app.database.SessionLocal", "app.models", "app.runtime.cancel",
            "app.runtime.persistence.ExecutionStore", "sqlalchemy", "sqlalchemy.orm.Session"]
