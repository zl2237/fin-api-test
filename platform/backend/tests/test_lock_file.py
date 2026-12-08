"""依赖锁文件体检（scripts/check_lock.py）。

部署、CI、Render 镜像装的都是 requirements.lock（带哈希校验）。改了 requirements.txt 忘了重新
生成锁文件，或者手改锁文件删了哈希，都会让「带哈希的安装」名存实亡——CI 的 backend-lint
用同一个脚本挡住，这里锁住判定逻辑和仓库里的现状。
"""
import importlib.util
from pathlib import Path

import pytest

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
                                    (BACKEND / "requirements.lock").read_text(encoding="utf-8"))
        assert problems == []

    def test_every_pinned_package_in_the_real_lock_is_hashed(self):
        pins = check_lock.parse_lock((BACKEND / "requirements.lock").read_text(encoding="utf-8"))
        assert len(pins) >= 40
        assert all(pin.hashes >= 1 for pin in pins.values()), [p.name for p in pins.values() if not p.hashes]

    @pytest.mark.parametrize("line", ["alpha>=1.0", "alpha==1.2.3", "alpha", "alpha<2,>=1", "Pillow>=10"])
    def test_satisfied_requirements_pass(self, line):
        assert check_lock.check(line + "\n", SAMPLE_LOCK) == []

    def test_requirement_not_satisfied_by_the_lock(self):
        problems = check_lock.check("alpha>=2.0\n", SAMPLE_LOCK)
        assert problems == ["requirements.txt 要求 alpha>=2.0，锁文件里是 1.2.3：请重新生成锁文件"]

    def test_requirement_missing_from_the_lock(self):
        problems = check_lock.check("gamma==1.0\n", SAMPLE_LOCK)
        assert problems == ["requirements.txt 里有 gamma，锁文件里没有：请重新生成锁文件"]

    def test_pin_without_hash_is_rejected(self):
        unhashed = SAMPLE_LOCK.replace("    --hash=sha256:cccc\n", "")
        assert check_lock.check("alpha\n", unhashed) == ["锁文件里 beta==2.0.0 没有哈希：请重新生成，不要手改"]

    def test_empty_lock_is_rejected(self):
        assert check_lock.check("alpha\n", "") == ["锁文件里没有解析到任何依赖项"]

    def test_all_problems_are_reported_together(self):
        problems = check_lock.check("gamma\nalpha>=2.0\n", SAMPLE_LOCK)
        assert len(problems) == 2

    def test_direct_requirements_skips_comments_and_option_lines(self):
        text = "# comment\n\n-r other.txt\n--index-url https://x\nalpha>=1.0  # trailing note\n"
        assert [r.name for r in check_lock.direct_requirements(text)] == ["alpha"]

    def test_names_are_normalised(self):
        pins = check_lock.parse_lock(SAMPLE_LOCK)
        assert set(pins) == {"alpha", "beta", "pillow"}
