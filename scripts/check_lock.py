"""依赖锁文件体检：requirements.lock 必须覆盖 requirements.txt，且每一项都带哈希。

    python scripts/check_lock.py

部署与 CI 安装的都是锁文件。改了 requirements.txt 忘了重新生成锁文件，或者手改锁文件时
删了哈希，都会让「带哈希校验的安装」名存实亡——这里在流水线里挡住。

重新生成锁文件：
    pip install uv
    uv pip compile platform/backend/requirements.txt --python-version 3.12 --universal --generate-hashes \\
        --index-url https://mirrors.aliyun.com/pypi/simple/ --output-file platform/backend/requirements.lock \\
        --custom-compile-command "uv pip compile platform/backend/requirements.txt --python-version 3.12 --universal --generate-hashes --index-url https://mirrors.aliyun.com/pypi/simple/ --output-file platform/backend/requirements.lock"
"""
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

REPO_ROOT = Path(__file__).resolve().parents[1]
REQUIREMENTS = REPO_ROOT / "platform" / "backend" / "requirements.txt"
LOCK = REPO_ROOT / "platform" / "backend" / "requirements.lock"

# 锁文件的一个条目：首行「name==version [; marker] \」，其后若干行「    --hash=sha256:… \」
_ENTRY_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;\\]+)[^\n]*\\?\n((?:[ \t]+[^\n]*\\\n)*[ \t]+[^\n]*)", re.M)


@dataclass(frozen=True)
class Locked:
    name: str
    version: str
    hashes: int


def parse_lock(text: str) -> dict[str, Locked]:
    """解析 uv pip compile --generate-hashes 的输出。按名字规范化（Pillow / pillow 视为同一个）。"""
    locked: dict[str, Locked] = {}
    for match in _ENTRY_RE.finditer(text.replace("\r\n", "\n")):
        name, version, tail = match.group(1), match.group(2), match.group(3)
        locked[canonicalize_name(name)] = Locked(canonicalize_name(name), version, tail.count("--hash=sha256:"))
    return locked


def direct_requirements(text: str) -> list[Requirement]:
    """requirements.txt 里直接声明的依赖（忽略注释与空行；行尾注释去掉）。"""
    found = []
    for raw in text.replace("\r\n", "\n").split("\n"):
        line = re.split(r"\s+#", raw.strip(), maxsplit=1)[0].strip()
        if not line or line.startswith(("#", "-")):
            continue
        found.append(Requirement(line))
    return found


def check(requirements_text: str, lock_text: str) -> list[str]:
    """返回所有问题；空列表表示锁文件合格。"""
    problems: list[str] = []
    locked = parse_lock(lock_text)
    if not locked:
        return ["锁文件里没有解析到任何依赖项"]
    for pin in locked.values():
        if pin.hashes == 0:
            problems.append(f"锁文件里 {pin.name}=={pin.version} 没有哈希：请重新生成，不要手改")
    for requirement in direct_requirements(requirements_text):
        name = canonicalize_name(requirement.name)
        pin = locked.get(name)
        if pin is None:
            problems.append(f"requirements.txt 里有 {requirement.name}，锁文件里没有：请重新生成锁文件")
            continue
        if requirement.specifier:
            try:
                satisfies = requirement.specifier.contains(Version(pin.version), prereleases=True)
            except InvalidVersion:
                satisfies = False
            if not satisfies:
                problems.append(
                    f"requirements.txt 要求 {requirement.name}{requirement.specifier}，"
                    f"锁文件里是 {pin.version}：请重新生成锁文件")
    return problems


def main() -> int:
    found = check(REQUIREMENTS.read_text(encoding="utf-8"), LOCK.read_text(encoding="utf-8"))
    if found:
        print("[lock] 依赖锁文件与 requirements.txt 不一致：")
        for problem in found:
            print(f"  - {problem}")
        print("[lock] 重新生成方法见 scripts/check_lock.py 的文件头")
        return 1
    pins = parse_lock(LOCK.read_text(encoding="utf-8"))
    print(f"[lock] 锁文件覆盖 requirements.txt 的全部直接依赖，{len(pins)} 个依赖项都带哈希")
    return 0


if __name__ == "__main__":
    sys.exit(main())
