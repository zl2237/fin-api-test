"""pre-commit 前端单测运行器（跨平台）。

与 frontend_typecheck.py 同理：pre-commit 的 local hook 在 Windows 下没有 bash，
用 Python 切目录后调 `npm run test`（= vitest run，全量），与 CI frontend-lint 同口径。
"""
import subprocess
import sys
from pathlib import Path

FRONTEND_DIR = Path(__file__).resolve().parents[1] / "platform" / "frontend"

if __name__ == "__main__":
    ret = subprocess.call(
        ["npm", "run", "test"],
        cwd=str(FRONTEND_DIR),
        shell=False if sys.platform != "win32" else True,  # Windows 下 npm 是 .cmd，需 shell
    )
    sys.exit(ret)
