"""环境密钥落库加密（重构路线图 R3，审计 SEC-03）：把库里存量的明文密钥转成密文。

新写的密钥会自动加密（platform/backend/app/core/encrypted_json.py），存量行要等谁下次保存才轮得到——
这个脚本一次性全转掉。它直接读写库、不经过模型，所以应用的加密开着还是关着都能用。

    python scripts/encrypt_secrets.py                       # 试运行：只数一数有几处明文，不动库（默认）
    python scripts/encrypt_secrets.py --backup 备份文件.json     # 把五个列原样存一份（里面是明文，放在安全的地方）
    python scripts/encrypt_secrets.py --apply               # 加密（需要 SECRETS_KEY）
    python scripts/encrypt_secrets.py --decrypt             # 解回明文：回退到读不懂密文的旧代码之前必须先做
    python scripts/encrypt_secrets.py --restore 备份文件.json    # 用备份覆盖现在的行

在仓库根目录运行（读 platform/backend/.env）。动库的三个操作都会先核对口令能不能解开库里已有的密文，
对不上就什么都不改。
"""
import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "platform" / "backend"
COLUMNS = ("db_config", "login_config", "notify_config", "common_headers", "cipher_config")


def _load():
    """导入应用里的几样东西。先补上导入时必需的环境变量（真实的值由 .env 提供），再补路径"""
    os.environ.setdefault("JWT_SECRET_KEY", "only-for-import")
    os.environ.setdefault("DB_PASSWORD", "only-for-import")
    if str(BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(BACKEND_DIR))
    from sqlalchemy import text

    from app.core import secret_box
    from app.core.secret_box import is_sealed, walk_strings
    from app.core.secret_fields import transform_secrets
    from app.database import engine

    return SimpleNamespace(text=text, secret_box=secret_box, is_sealed=is_sealed, walk_strings=walk_strings,
                           transform_secrets=transform_secrets, app_engine=engine)


class SimpleNamespace:
    def __init__(self, **items):
        self.__dict__.update(items)


def _as_text(value):
    """库里存着的文本；驱动偶尔交回的不是字符串（None / 已解析的对象）时也接住"""
    if value is None or isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _read(app, engine) -> dict:
    """库里实际存着的五个列（没经过模型这一层）：{环境 id: {列名: 文本或 None}}"""
    columns = ", ".join(COLUMNS)
    with engine.connect() as connection:
        rows = connection.execute(app.text(f"SELECT id, {columns} FROM environments ORDER BY id")).all()
    return {row[0]: {column: _as_text(row[index + 1]) for index, column in enumerate(COLUMNS)} for row in rows}


def _write(app, engine, env_id: int, stored: dict) -> None:
    assignments = ", ".join(f"{column} = :{column}" for column in COLUMNS)
    with engine.begin() as connection:
        connection.execute(app.text(f"UPDATE environments SET {assignments} WHERE id = :id"), {**stored, "id": env_id})


def _config(raw):
    """一列在库里的内容 → (解析出的对象, 是不是完好的 JSON)"""
    if not raw:
        return None, False
    try:
        return json.loads(raw), True
    except ValueError:
        return None, False          # 存量行里本来就不是 JSON 的值：原样留着，不碰


def _secret_values(app, column: str, config) -> list:
    """这一份配置里所有的密钥值（明文的、密文的都在内），和下发脱敏遮掉的一一对应"""
    found: list = []
    app.transform_secrets(column, config, found.append)
    return found


def _count(app, column: str, config, sealed: bool) -> int:
    return sum(1 for secret in _secret_values(app, column, config) if app.is_sealed(secret) == sealed)


def _seal(app, column: str, config):
    return app.transform_secrets(column, config,
                                 lambda secret: secret if app.is_sealed(secret) else app.secret_box.seal(secret))


def _open(app, config):
    return app.walk_strings(config, lambda text, _path: app.secret_box.unseal(text) if app.is_sealed(text) else text)


def _check_key(app, engine) -> None:
    """动库之前先核对：口令配了，而且能解开库里已有的密文——免得两套口令的密文混在一起"""
    if not app.secret_box.box.enabled:
        raise RuntimeError("没有配置 SECRETS_KEY：不能加密，也解不开已有的密文。"
                           "配置方法见 docs/DEPLOYMENT.md「密钥落库加密」")
    for env_id, columns in _read(app, engine).items():
        for column in COLUMNS:
            config, ok = _config(columns.get(column))
            if not ok:
                continue
            for secret in _secret_values(app, column, config):
                if not app.is_sealed(secret):
                    continue
                try:
                    app.secret_box.unseal(secret)
                except ValueError as e:
                    raise RuntimeError(f"SECRETS_KEY 和库里已有的密文对不上（环境 #{env_id} 的 {column} 解不开），"
                                       "什么都没改。换成加密时用的那个口令再来") from e


def scan(engine) -> dict:
    """每个环境、每一列有几处明文密钥：{环境 id: {列名: 处数}}。不动库"""
    app = _load()
    found = {}
    for env_id, columns in _read(app, engine).items():
        counts = {}
        for column in COLUMNS:
            config, ok = _config(columns.get(column))
            if ok and (count := _count(app, column, config, sealed=False)):
                counts[column] = count
        if counts:
            found[env_id] = counts
    return found


def apply(engine) -> dict:
    """把明文密钥加密。返回 {环境 id: {列名: 加密了几处}}（只列改动过的环境）"""
    app = _load()
    _check_key(app, engine)
    changed = {}
    for env_id, columns in _read(app, engine).items():
        updated, counts = dict(columns), {}
        for column in COLUMNS:
            config, ok = _config(columns.get(column))
            if ok and (count := _count(app, column, config, sealed=False)):
                updated[column] = json.dumps(_seal(app, column, config), ensure_ascii=False)
                counts[column] = count
        if counts:
            _write(app, engine, env_id, updated)
            changed[env_id] = counts
    return changed


def decrypt(engine) -> dict:
    """把密文解回明文。返回 {环境 id: {列名: 解开了几处}}（只列改动过的环境）"""
    app = _load()
    _check_key(app, engine)
    changed = {}
    for env_id, columns in _read(app, engine).items():
        updated, counts = dict(columns), {}
        for column in COLUMNS:
            config, ok = _config(columns.get(column))
            if ok and (count := _count(app, column, config, sealed=True)):
                updated[column] = json.dumps(_open(app, config), ensure_ascii=False)
                counts[column] = count
        if counts:
            _write(app, engine, env_id, updated)
            changed[env_id] = counts
    return changed


def backup(engine, path) -> int:
    """把五个列原样存一份（加密之前就是明文：文件要放在安全的地方）。返回备份了几个环境"""
    app = _load()
    rows = _read(app, engine)
    payload = {
        "version": 1,
        "taken_at": datetime.now().isoformat(timespec="seconds"),
        "environments": {str(env_id): {column: _config(raw)[0] for column, raw in columns.items()}
                         for env_id, columns in rows.items()},
    }
    Path(path).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return len(rows)


def restore(engine, path) -> int:
    """用备份里的五个列覆盖现在的行（环境已经删了就跳过）。返回恢复了几个环境"""
    app = _load()
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    alive = set(_read(app, engine))
    restored = 0
    for env_id, columns in payload["environments"].items():
        env_id = int(env_id)
        if env_id in alive:
            _write(app, engine, env_id, {column: _as_text(columns.get(column)) for column in COLUMNS})
            restored += 1
    return restored


def _report(title: str, per_environment: dict) -> str:
    total = sum(sum(counts.values()) for counts in per_environment.values())
    if not total:
        return f"{title}：没有需要处理的"
    lines = [f"{title}：{total} 处"]
    for env_id, counts in per_environment.items():
        lines.append(f"  环境 #{env_id}：" + "，".join(f"{column} {count} 处" for column, count in counts.items()))
    return "\n".join(lines)


def main(argv=None, engine=None) -> int:
    parser = argparse.ArgumentParser(description="把库里存量的明文密钥转成密文（默认只试运行，不动库）")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--apply", action="store_true", help="把明文密钥加密")
    action.add_argument("--decrypt", action="store_true", help="把密文解回明文")
    parser.add_argument("--backup", metavar="FILE", help="动手之前把五个列原样存一份")
    parser.add_argument("--restore", metavar="FILE", help="用备份覆盖现在的行")
    args = parser.parse_args(argv)
    app = _load()
    engine = engine or app.app_engine
    try:
        if args.backup:
            print(f"已备份 {backup(engine, args.backup)} 个环境 → {args.backup}（里面是明文，放在安全的地方）")
        if args.restore:
            print(f"已恢复 {restore(engine, args.restore)} 个环境")
        elif args.apply:
            print(_report("已加密", apply(engine)))
        elif args.decrypt:
            print(_report("已解回明文", decrypt(engine)))
        else:
            print(_report("明文密钥（试运行，没有改动）", scan(engine)))
    except RuntimeError as e:
        print(f"没有改动：{e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
