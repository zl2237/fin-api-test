"""环境密钥落库加密（重构路线图 R3，审计 SEC-03）：查看、转换、备份、恢复库里存量的密钥。

新写的密钥会自动加密（platform/backend/app/core/encrypted_json.py），存量行要等谁下次保存才轮得到——
--apply 一次性全转掉。它直接读写库、不经过模型，所以应用的加密开着还是关着都能用。
在仓库根目录、用后端的虚拟环境运行（读 platform/backend/.env）：

    venv/bin/python scripts/encrypt_secrets.py                       # 试运行（默认）：数明文、列解不开的，不动库
    venv/bin/python scripts/encrypt_secrets.py --check               # 只列「密文解不开」的环境
    venv/bin/python scripts/encrypt_secrets.py --backup 备份文件.json     # 把五个配置列原样存一份（明文！放在安全的地方）
    venv/bin/python scripts/encrypt_secrets.py --apply               # 加密（需要 SECRETS_KEY）
    venv/bin/python scripts/encrypt_secrets.py --decrypt             # 解回明文：回退到读不懂密文的旧代码之前必须先做
    venv/bin/python scripts/encrypt_secrets.py --restore 备份文件.json    # 用备份覆盖现在的行

动库的几个操作都会先核对口令能不能解开库里已有的密文，对不上就什么都不改。--apply / --decrypt
写回时，只在这一行从读出到写回之间没人动过时才生效（有人同时在界面上保存了这条环境就跳过它、提示重跑）。
备份文件已存在时拒绝覆盖。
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


class SimpleNamespace:
    def __init__(self, **items):
        self.__dict__.update(items)


def _load():
    """导入应用里的几样东西。

    运行配置就是仓库里的 platform/backend/.env：先把它原样读进来，再导入应用。不预置任何环境变量——
    预置过的变量 .env 覆盖不了，脚本会拿着占位值去连库。读完把应用自己的那次 .env 查找关掉，
    免得它再从别处读进来一份"""
    if str(BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(BACKEND_DIR))
    try:
        from dotenv import load_dotenv

        load_dotenv(BACKEND_DIR / ".env")
        os.environ["PYTHON_DOTENV_DISABLED"] = "1"          # 应用的配置已经读进来了，别再找
        from sqlalchemy import text

        from app.core import secret_box
        from app.core.secret_fields import transform_secrets
        from app.database import engine
    except Exception as e:
        raise RuntimeError(f"读不到运行配置：用后端的虚拟环境运行，并确认 {BACKEND_DIR / '.env'} 存在（{e}）") from e
    return SimpleNamespace(text=text, secret_box=secret_box, is_sealed=secret_box.is_sealed,
                           transform_secrets=transform_secrets, app_engine=engine)


def _as_text(value):
    """库里存着的文本；驱动偶尔交回的不是字符串（None / 已解析的对象）时也接住"""
    if value is None or isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _read(app, engine) -> dict:
    """库里实际存着的五个配置列（没经过模型这一层）：{环境 id: {列名: 文本或 None}}"""
    columns = ", ".join(COLUMNS)
    with engine.connect() as connection:
        rows = connection.execute(app.text(f"SELECT id, {columns} FROM environments ORDER BY id")).all()
    return {row[0]: {column: _as_text(row[index + 1]) for index, column in enumerate(COLUMNS)} for row in rows}


def _write(app, engine, env_id: int, stored: dict, expect: dict | None = None) -> bool:
    """写回五个配置列。给了 expect（{列名: 读到时的原文}）就只在这些列没被别人动过时才写；返回是否写了"""
    assignments = ", ".join(f"{column} = :{column}" for column in COLUMNS)
    params = {**stored, "id": env_id}
    guards = ""
    if expect:
        guards = " AND " + " AND ".join(f"{column} = :read_{column}" for column in expect)
        params.update({f"read_{column}": raw for column, raw in expect.items()})
    with engine.begin() as connection:
        changed = connection.execute(app.text(f"UPDATE environments SET {assignments} WHERE id = :id{guards}"),
                                     params).rowcount
    return changed == 1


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
    """把配置里的密文全部解开（解不开会抛 ValueError）"""
    def walk(node):
        if app.is_sealed(node):
            return app.secret_box.unseal(node)
        if isinstance(node, dict):
            return {key: walk(item) for key, item in node.items()}
        if isinstance(node, list):
            return [walk(item) for item in node]
        return node
    return walk(config)


def unopenable(engine) -> dict:
    """密文解不开的环境：{环境 id: {列名: 解不开的处数}}。口令没配、换了、或库里换进了别人的备份时会用到。
    应用照常启动、下发时照样是 ******，只有这里和启动自查能看到是哪几条。不动库"""
    app = _load()
    broken = {}
    for env_id, columns in _read(app, engine).items():
        counts = {}
        for column in COLUMNS:
            config, ok = _config(columns.get(column))
            if not ok:
                continue
            stuck = 0
            for secret in _secret_values(app, column, config):
                if not app.is_sealed(secret):
                    continue
                try:
                    app.secret_box.unseal(secret)
                except ValueError:
                    stuck += 1
            if stuck:
                counts[column] = stuck
        if counts:
            broken[env_id] = counts
    return broken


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


def _check_key(app, engine) -> None:
    """动库之前先核对：口令配了，而且能解开库里已有的密文——免得两套口令的密文混在一起"""
    if not app.secret_box.box.enabled:
        raise RuntimeError("没有配置 SECRETS_KEY：不能加密，也解不开已有的密文。"
                           "配置方法见 docs/DEPLOYMENT.md「密钥落库加密」")
    stuck = unopenable(engine)
    if stuck:
        listed = "，".join(f"#{env_id}（{'、'.join(columns)}）" for env_id, columns in stuck.items())
        raise RuntimeError(f"SECRETS_KEY 和库里已有的密文对不上：环境 {listed} 解不开，什么都没改。"
                           "换成加密时用的那个口令再来")


def _convert(engine, *, sealed: bool) -> dict:
    """sealed=False 加密，sealed=True 解密。返回 {环境 id: {列名: 处数}}（只列改动过的环境）"""
    app = _load()
    _check_key(app, engine)
    changed, skipped = {}, []
    for env_id, columns in _read(app, engine).items():
        updated, counts = dict(columns), {}
        for column in COLUMNS:
            config, ok = _config(columns.get(column))
            if ok and (count := _count(app, column, config, sealed=sealed)):
                converted = _open(app, config) if sealed else _seal(app, column, config)
                updated[column] = json.dumps(converted, ensure_ascii=False)
                counts[column] = count
        if not counts:
            continue
        if _write(app, engine, env_id, updated, expect={column: columns[column] for column in counts}):
            changed[env_id] = counts
        else:
            skipped.append(env_id)
    if skipped:
        print(f"  环境 {'、#'.join(str(env_id) for env_id in skipped)} 在脚本运行期间被别人保存过，没有动它："
              "等没人在用的时候重跑一次", file=sys.stderr)
    return changed


def apply(engine) -> dict:
    """把明文密钥加密。返回 {环境 id: {列名: 加密了几处}}（只列改动过的环境）"""
    return _convert(engine, sealed=False)


def decrypt(engine) -> dict:
    """把密文解回明文。返回 {环境 id: {列名: 解开了几处}}（只列改动过的环境）"""
    return _convert(engine, sealed=True)


def backup(engine, path) -> int:
    """把五个配置列原样存一份（加密之前就是明文：文件要放在安全的地方，只给当前用户读）。
    文件已存在时拒绝覆盖——明文备份被一份密文快照悄悄盖掉的话，口令丢了就什么都找不回来。
    返回备份了几个环境"""
    app = _load()
    target = Path(path)
    rows = _read(app, engine)
    payload = {
        "version": 1,
        "taken_at": datetime.now().isoformat(timespec="seconds"),
        "environments": {str(env_id): {column: _config(raw)[0] for column, raw in columns.items()}
                         for env_id, columns in rows.items()},
    }
    if target.exists():
        raise RuntimeError(f"{target} 已经存在，没有覆盖：换一个文件名，或先把旧备份挪走")
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False, indent=2))
    return len(rows)


def restore(engine, path) -> int:
    """用备份里的五个配置列覆盖现在的行（环境已经删了就跳过）。返回恢复了几个环境"""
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
    parser = argparse.ArgumentParser(description="查看 / 转换库里存量的密钥（默认只试运行，不动库）")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--apply", action="store_true", help="把明文密钥加密")
    action.add_argument("--decrypt", action="store_true", help="把密文解回明文")
    action.add_argument("--check", action="store_true", help="只列密文解不开的环境")
    parser.add_argument("--backup", metavar="FILE", help="动手之前把五个配置列原样存一份（文件已存在则拒绝）")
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
        elif args.check:
            stuck = unopenable(engine)
            print(_report("密文解不开（口令没配或不对）", stuck))
            return 1 if stuck else 0
        else:
            print(_report("明文密钥（试运行，没有改动）", scan(engine)))
            stuck = unopenable(engine)
            print(_report("解不开的密文", stuck) if stuck else "密文都能解开")
            return 1 if stuck else 0
    except RuntimeError as e:
        print(f"没有改动：{e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
