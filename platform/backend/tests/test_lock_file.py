"""依赖锁文件体检（scripts/check_lock.py）。

部署、CI、Render 镜像装的都是 requirements.lock（带哈希校验）；CI 装开发工具链用的
requirements-dev.lock 同样带哈希（OPS-14）。改了 requirements*.txt 忘了重新生成锁文件，
或者手改锁文件删了哈希，都会让「带哈希的安装」名存实亡——CI 的 backend-lint 用同一个
脚本挡住，这里锁住判定逻辑和仓库里的现状。

另一条：app/ 直接 import 的第三方包必须在 requirements.txt 里声明（见 TestDirectDependencies）。
"""
import ast
import importlib.metadata
import importlib.util
import sys
from pathlib import Path

import pytest
from packaging.utils import canonicalize_name

REPO_ROOT = Path(__file__).resolve().parents[3]
BACKEND = REPO_ROOT / "platform" / "backend"


def _load_script(name: str):
    spec = importlib.util.spec_from_file_location(f"_repo_script_{name}", REPO_ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check_lock = _load_script("check_lock")

SAMPLE_LOCK = """# header
alpha==1.2.3 \\
    --hash=sha256:aaaa \\
    --hash=sha256:bbbb
    # via -r platform/backend/requirements.txt
beta==2.0.0 ; sys_platform == 'linux' \\
    --hash=sha256:cccc
    # via alpha
pillow==13.0.0 \\
    --hash=sha256:dddd \\
    --hash=sha256:eeee
    # via -r platform/backend/requirements.txt
"""


class TestCheckLock:
    def test_the_committed_lock_covers_the_committed_requirements(self):
        problems = check_lock.check((BACKEND / "requirements.txt").read_text(encoding="utf-8"),
                                    (BACKEND / "requirements.lock").read_text(encoding="utf-8"),
                                    "requirements.txt")
        assert problems == []

    def test_the_committed_dev_lock_covers_the_committed_dev_requirements(self):
        problems = check_lock.check((BACKEND / "requirements-dev.txt").read_text(encoding="utf-8"),
                                    (BACKEND / "requirements-dev.lock").read_text(encoding="utf-8"),
                                    "requirements-dev.txt")
        assert problems == []

    def test_every_pinned_package_in_the_real_locks_is_hashed(self):
        for lock, floor in (("requirements.lock", 40), ("requirements-dev.lock", 30)):
            pins = check_lock.parse_lock((BACKEND / lock).read_text(encoding="utf-8"))
            assert len(pins) >= floor, lock
            assert all(pin.hashes >= 1 for pin in pins.values()), [p.name for p in pins.values() if not p.hashes]

    def test_overlapping_packages_agree_across_the_two_locks(self):
        """两份锁的重叠包版本必须一致：CI 先装主锁再装 dev 锁，不一致时重叠包被二次升级。"""
        problems = check_lock.cross_lock_problems(
            (BACKEND / "requirements.lock").read_text(encoding="utf-8"),
            (BACKEND / "requirements-dev.lock").read_text(encoding="utf-8"))
        assert problems == []

    @pytest.mark.parametrize("line", ["alpha>=1.0", "alpha==1.2.3", "alpha", "alpha<2,>=1", "Pillow>=10"])
    def test_satisfied_requirements_pass(self, line):
        assert check_lock.check(line + "\n", SAMPLE_LOCK, "requirements.txt") == []

    def test_requirement_not_satisfied_by_the_lock(self):
        problems = check_lock.check("alpha>=2.0\n", SAMPLE_LOCK, "requirements.txt")
        assert problems == ["requirements.txt 要求 alpha>=2.0，锁文件里是 1.2.3：请重新生成锁文件"]

    def test_requirement_missing_from_the_lock(self):
        problems = check_lock.check("gamma==1.0\n", SAMPLE_LOCK, "requirements.txt")
        assert problems == ["requirements.txt 里有 gamma，锁文件里没有：请重新生成锁文件"]

    def test_pin_without_hash_is_rejected(self):
        unhashed = SAMPLE_LOCK.replace("    --hash=sha256:cccc\n", "")
        assert check_lock.check("alpha\n", unhashed, "requirements.txt") == ["锁文件里 beta==2.0.0 没有哈希：请重新生成，不要手改"]

    def test_empty_lock_is_rejected(self):
        assert check_lock.check("alpha\n", "", "requirements.txt") == ["requirements.txt 对应的锁文件里没有解析到任何依赖项"]

    def test_all_problems_are_reported_together(self):
        problems = check_lock.check("gamma\nalpha>=2.0\n", SAMPLE_LOCK, "requirements.txt")
        assert len(problems) == 2

    def test_direct_requirements_skips_comments_and_option_lines(self):
        text = "# comment\n\n-r other.txt\n--index-url https://x\nalpha>=1.0  # trailing note\n"
        assert [r.name for r in check_lock.direct_requirements(text)] == ["alpha"]

    def test_names_are_normalised(self):
        pins = check_lock.parse_lock(SAMPLE_LOCK)
        assert set(pins) == {"alpha", "beta", "pillow"}


def _imported_roots(source: str) -> set[str]:
    """一个模块 import 到的顶层包名（相对 import 指向包内部，不算）"""
    roots: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".")[0])
    return roots


def _repo_root_names() -> set[str]:
    """仓库根上可能出现的 Python 模块与包（平台不依赖它们；算进「自己的名字」里，免得被当成第三方依赖）。
    根目录的包不一定有 __init__.py（命名空间包也能 import），所以按「目录下直接有 .py」算"""
    packages = {p.name for p in REPO_ROOT.iterdir() if p.is_dir() and any(p.glob("*.py"))}
    return {"app"} | packages | {p.stem for p in REPO_ROOT.glob("*.py")}


class TestDirectDependenciesAreDeclared:
    """app/ 里 import 的第三方包必须在 requirements.txt 里声明。

    锁文件收的是「声明过的依赖」的传递闭包。靠别的包顺手带进来的包，哪天上游不再依赖它，
    就只会在部署后才炸——python-dotenv 就是这样漏的：core/settings.py 直接 import 它，
    它却只是 uvicorn[standard] 的间接依赖（安全审计 SEC-14）。"""

    def test_every_third_party_package_imported_by_the_app_is_declared(self):
        declared = {canonicalize_name(r.name) for r in
                    check_lock.direct_requirements((BACKEND / "requirements.txt").read_text(encoding="utf-8"))}
        provides = importlib.metadata.packages_distributions()
        own = _repo_root_names() | set(sys.stdlib_module_names)
        undeclared: dict[str, list[str]] = {}
        for path in sorted((BACKEND / "app").rglob("*.py")):
            for root in sorted(_imported_roots(path.read_text(encoding="utf-8")) - own):
                if not any(canonicalize_name(d) in declared for d in provides.get(root, [])):
                    undeclared.setdefault(root, []).append(path.relative_to(BACKEND).as_posix())
        assert undeclared == {}, (
            f"这些包被 app/ 直接 import，却没有写进 platform/backend/requirements.txt: {undeclared}\n"
            f"（没装的话先 pip install，再声明进 requirements.txt 并重新生成锁文件）"
        )

    def test_import_root_detection(self):
        code = ("import os\n"
                "from typing import Mapping\n"
                "import app.models, sqlalchemy.exc\n"
                "from fastapi import APIRouter\n"
                "from . import models\n"
                "from ..core import settings\n")
        assert _imported_roots(code) == {"os", "typing", "app", "sqlalchemy", "fastapi"}
