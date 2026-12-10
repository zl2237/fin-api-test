"""把一份 JSON 值压到给定的字节数以内：步骤落库的上限靠它。

步骤的请求 / 响应体原样入库。查列表的接口返回 20 MB，这一行就有 20 MB，超过数据库
单行 / 单个报文的上限——这一步落库失败，执行被标成失败，这一步的记录还丢了（审计 R34）。
所以落库前先过这里：

- 放得下（按存库时实际发出的 JSON 报文算字节数）原样返回，是同一个对象；
- 放不下就保留结构和前面的内容：截掉超长的字符串、长列表的尾部、靠后的字段，
  并在截断的地方留标记（键名 __truncated__），顶层写明原来有多大。

断言和提取在这之前已经对完整的响应做完，不受影响。被截过的值只有前半截：不能拿来
重放（crud/executions.py 的 replay_snapshot_for），也不能当续跑 / 重放的上下文
（engine/report_context.py）——它们认的就是顶层标记。

这里只有纯函数，不认识数据库和业务模块。
"""
import json
from typing import Any, Callable

TRUNCATED_KEY = "__truncated__"

# 给「后面还有 N 个元素未保存」这类说明留的位置，和给顶层标记留的位置
_NOTE_ROOM = 140
_TOP_MARK_ROOM = 190
# 让位之后至少还塞得下这么多，才值得截短了放回去
_LEAST_USEFUL = 24


def _dumps(value: Any) -> str:
    """和存库时一模一样的写法：SQLAlchemy 没配序列化器，用的就是 json.dumps 的默认写法——
    逗号、冒号后面各带一个空格，中文等非 ASCII 字符转成 6 字节的转义序列（一个汉字 6 字节，不是 3 个）。
    上限按这个算，才和真正发给数据库的报文一致"""
    return json.dumps(value, default=str)


# 逗号、冒号各占多少字节：从实测得来，不手写
_COMMA = len(_dumps([0, 0])) - 2 * len(_dumps(0)) - 2
_COLON = len(_dumps({"k": 0})) - len(_dumps("k")) - len(_dumps(0)) - 2


def _nbytes(text: str) -> int:
    return len(text.encode("utf-8"))


def json_bytes(value: Any) -> int:
    """这份值存成 JSON 要占多少字节（上限按它算）"""
    return _nbytes(_dumps(value))


def _key_bytes(key: Any) -> int:
    """对象的一个键序列化后占多少字节（json.dumps 会把数字等非字符串的键也转成字符串）"""
    return _nbytes(_dumps({key: 0})) - 2 - _nbytes(_dumps(0)) - _COLON


def clip_text(text: str, limit: int, *, by_bytes: bool = False) -> str:
    """把一段文字截到 limit 以内，结尾写明原来多长；放得下原样返回。
    给定宽的文本列用：默认按字符数截（VARCHAR 按字符算），by_bytes 按 UTF-8 字节截（TEXT 按字节算）"""
    def size(part: str) -> int:
        return _nbytes(part) if by_bytes else len(part)

    if size(text) <= limit:
        return text
    note = f"…（共 {len(text)} 字符，已截断）"
    low, high = 0, len(text)
    while low < high:                       # 二分：连同结尾的说明一起放得下的最长前缀
        mid = (low + high + 1) // 2
        if size(text[:mid] + note) <= limit:
            low = mid
        else:
            high = mid - 1
    return text[:low] + note


def is_truncated(value: Any) -> bool:
    """这份落库的值是不是被截过：只看顶层——整份值被截过才有顶层标记，
    嵌在里面某个列表上的标记说明外层是完整的"""
    if isinstance(value, dict):
        return TRUNCATED_KEY in value
    if isinstance(value, list):
        return bool(value) and isinstance(value[-1], dict) and TRUNCATED_KEY in value[-1]
    return False


def fit_json(value: Any, limit: int) -> Any:
    """放得下原样返回（同一个对象）；放不下返回压到 limit 字节以内的副本。

    limit 至少 64 字节：再小的话标记本身就放不下，结果只保证带着标记。
    """
    original = json_bytes(value)
    if original <= limit:
        return value
    return _fit_top(value, limit, original)


# ---------------- 按字节预算逐层裁剪 ----------------

def _fit(value: Any, budget: int) -> tuple[Any, int]:
    """把 value 压进 budget 字节。返回 (结果, 结果的字节数)；字节数大于 budget 表示
    放不下（连截断标记都放不进去），由上一层决定丢弃并留标记。"""
    size = _nbytes(_dumps(value))
    if size <= budget:
        return value, size
    if isinstance(value, str):
        return _cut_string(value, budget)
    if isinstance(value, list):
        return _fit_list(value, budget)
    if isinstance(value, dict):
        return _fit_dict(value, budget)
    return value, size            # 数字 / 布尔 / None 本来就小


def _cut_string(text: str, budget: int) -> tuple[str, int]:
    """截到 budget 字节以内，结尾写明原来多长。连这句结尾都放不下就不截（交上一层丢弃）"""
    suffix = f"…（已截断，共 {len(text)} 字符）"
    suffix_cost = _nbytes(_dumps(suffix))
    if suffix_cost > budget:
        return text, _nbytes(_dumps(text))
    cut = text[:_longest_prefix(text, budget - suffix_cost)] + suffix
    return cut, _nbytes(_dumps(cut))


def _longest_prefix(text: str, budget: int) -> int:
    """放得下（序列化后不超过 budget 字节）的最长前缀长度"""
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if _nbytes(_dumps(text[:mid])) <= budget:
            low = mid
        else:
            high = mid - 1
    return low


def _reserve(budget: int, used: int) -> int:
    """放每个元素之前，给「后面还有…」的说明预留的位置：最多是剩余预算的四分之一，
    免得第一个元素就把地方占满，后面的元素和说明都放不下"""
    return min(_NOTE_ROOM, max(0, budget - used) // 4)


def _fit_list(items: list, budget: int) -> tuple[list, int]:
    kept: list = []                # 放进去的（裁剪后）
    raws: list = []                # 它们裁剪前的样子
    used = 2                       # []
    for index, item in enumerate(items):
        sep = _COMMA if kept else 0
        reserve = _reserve(budget, used) if index < len(items) - 1 else 0
        room = budget - used - sep - reserve
        fitted, size = _fit(item, room)
        if size > room:
            # 这一个放不下了：从它起都不保存
            return _close(kept, raws, budget, len(items) - index, keyed=False)
        kept.append(fitted)
        raws.append(item)
        used += size + sep
    return kept, used


def _fit_dict(mapping: dict, budget: int) -> tuple[dict, int]:
    kept: dict = {}                # 键 → 放进去的值（裁剪后）
    raws: dict = {}                # 键 → 裁剪前的值
    used = 2                       # {}
    items = list(mapping.items())
    for index, (key, item) in enumerate(items):
        sep = _COMMA if kept else 0
        key_cost = _key_bytes(key) + _COLON
        reserve = _reserve(budget, used) if index < len(items) - 1 else 0
        room = budget - used - sep - key_cost - reserve
        fitted, size = _fit(item, room)
        if size > room:
            # 这个字段的值放不下了：从它起的字段都不保存，名字留在说明里
            return _close(kept, raws, budget, [name for name, _ in items[index:]], keyed=True)
        kept[key] = fitted
        raws[key] = item
        used += key_cost + size + sep
    return kept, used


def _describe(dropped: Any, *, keyed: bool, short: bool) -> str:
    """「没保存的是哪些」：列表说还有几个，对象说字段名（最多列 10 个）"""
    if not keyed:
        return f"后面还有 {dropped} 个" if short else f"后面还有 {dropped} 个元素未保存"
    if short:
        return f"未保存的字段：{dropped[0]}" + (" 等" if len(dropped) > 1 else "")
    names = "、".join(str(name)[:30] for name in dropped[:10])
    return f"未保存的字段：{names}" + (f" 等 {len(dropped)} 个" if len(dropped) > 10 else "")


def _close(kept: Any, raws: Any, budget: int, dropped: Any, *, keyed: bool) -> tuple[Any, int]:
    """没保存的部分是 dropped（列表：个数；对象：字段名），写一句说明，长的放不下换短的。
    说明放不下就先换短句；再放不下，让最后放进去的那一个让位——它腾出来的地方要是还
    塞得下它的一小截，就截短了放回去（值自己带截断标记）；放不回去它也算进没保存的部分。
    预算极小时可能只剩说明。"""
    short, readded = False, False
    while True:
        text = _describe(dropped, keyed=keyed, short=short)
        candidate = _with_note(kept, text, keyed=keyed)
        size = json_bytes(candidate)
        if size <= budget:
            return candidate, size
        if not short:
            short = True
            continue
        if not kept:
            return candidate, size            # 说明本身都放不下：交上一层处理
        # 让出最后一个。刚放回去的那一截不再放第二次，保证每轮都在让位
        if keyed:
            last_key = next(reversed(kept))
            last_raw, key_cost = raws[last_key], _key_bytes(last_key) + _COLON
            kept = dict(list(kept.items())[:-1])
            raws = dict(list(raws.items())[:-1])
        else:
            last_raw, key_cost, last_key = raws[-1], 0, None
            kept, raws = kept[:-1], raws[:-1]
        note_cost = _nbytes(_dumps(text)) + _nbytes(_dumps(TRUNCATED_KEY)) + _COLON + _COMMA   # 说明这一项连同它前面的逗号
        room = budget - json_bytes(kept) - (_COMMA if kept else 0) - note_cost - key_cost
        smaller, small = (_fit(last_raw, room) if not readded and room >= _LEAST_USEFUL else (None, room + 1))
        readded = small <= room
        if readded:
            if keyed:
                kept[last_key], raws[last_key] = smaller, last_raw
            else:
                kept.append(smaller)
                raws.append(last_raw)
        elif keyed:
            dropped.insert(0, last_key)
        else:
            dropped += 1


def _with_note(kept: Any, text: str, *, keyed: bool) -> Any:
    return {**kept, TRUNCATED_KEY: text} if keyed else [*kept, {TRUNCATED_KEY: text}]


# ---------------- 顶层：加标记，写明原来多大 ----------------

def _fit_top(value: Any, limit: int, original: int) -> Any:
    if not isinstance(value, (dict, list)):      # 字符串、数字等标量：包一层
        return _wrap_string(value if isinstance(value, str) else str(value), limit, original)
    note = None
    if isinstance(value, dict):
        fitted, _ = _fit_dict(value, limit - _TOP_MARK_ROOM)
        body: Any = {key: item for key, item in fitted.items() if key != TRUNCATED_KEY}
        if isinstance(fitted.get(TRUNCATED_KEY), str):
            note = fitted[TRUNCATED_KEY]
        return _top_mark(body, note, limit, original,
                         lambda items, mark: {**items, TRUNCATED_KEY: mark})
    kept, _ = _fit_list(value, limit - _TOP_MARK_ROOM)
    body = kept
    if kept and isinstance(kept[-1], dict) and isinstance(kept[-1].get(TRUNCATED_KEY), str):
        note, body = kept[-1][TRUNCATED_KEY], kept[:-1]
    return _top_mark(body, note, limit, original,
                     lambda items, mark: [*items, {TRUNCATED_KEY: mark}])


def _top_mark(body: Any, note: str | None, limit: int, original: int,
              join: Callable[[Any, dict], Any]) -> Any:
    """顶层标记写明原来多大；本层自己的「后面还有…」说明放得下就一并带上。
    body 最多占 limit - _TOP_MARK_ROOM，不带说明的标记一定放得下"""
    result = join(body, {"original_bytes": original, "note": note} if note else {"original_bytes": original})
    if json_bytes(result) <= limit:
        return result
    return join(body, {"original_bytes": original})


def _wrap_string(text: str, limit: int, original: int) -> dict:
    """顶层是一个超长字符串：包一层，前半截放 text，标记写明原来多大、多长"""
    mark: dict = {"original_bytes": original, "original_chars": len(text)}
    room = limit - json_bytes({"text": "", TRUNCATED_KEY: mark})
    if room < 0:                                    # 上限极小：标记里只留「原来多大」
        mark = {"original_bytes": original}
        room = limit - json_bytes({"text": "", TRUNCATED_KEY: mark})
    return {"text": text[:_longest_prefix(text, room)], TRUNCATED_KEY: mark}
