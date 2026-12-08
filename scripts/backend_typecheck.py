"""pre-commit 后端类型检查运行器（跨平台、UTF-8）。

pre-commit 的 local hook entry 需要可执行命令，而：
- Windows 下没有 bash，不能用 `bash -c 'cd … && mypy app'`
- Windows 下 Python 默认按系统代码页（GBK）读 mypy.ini，配置里的非 ASCII 内容
  会让 mypy 直接抛 UnicodeDecodeError——以前钩子带 `|| true`，这种失败是静默的
所以用 Python 切目录、设好 UTF-8 再调 mypy，退出码原样返回（与 CI backend-check 同口径）。
"""
import os
import subprocess
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1] / "platform" / "backend"

if __name__ == "__main__":
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    sys.exit(subprocess.call([sys.executable, "-m", "mypy", "app"], cwd=str(BACKEND_DIR), env=env))
