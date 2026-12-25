"""数据集 Excel 导出 / 导入 / 执行方案现场 Excel 解析。

文件格式（每个节点一个 sheet，sheet 名 = 节点显示名，同名节点按执行序加 -2/-3 后缀）：
- 表头行：说明 | 键 | 值 | 数据2 | 数据3 …（键/说明列按表头名定位——兼容旧格式
  键|值|说明 与说明列右移的变体，键右侧除说明列外都是数据列）
- 「值」列 = 第一套数据（数据集本身的常量值），往右每列再加一套（每列一笔单子）
- 可填字段 = constant + translate 来源（translate 导出/导入的是中文 value；
  说明列带映射候选「可选：报关/舱单/保险」）；ref/func/sql 是取值来源声明，不进 Excel
- 数组参数（键形如 put_amount.standard_list.{下标}.{字段}）不逐路径列行，导出为
  「明细区」（键列空 = 数据行，加行即加一条费用）：
      应付费用 | 明细:put_amount.standard_list   ← 标记行（A 列区块中文名）
      （空）   | #套 | 值 | 值 | …               ← 每字段一列，标明该列属于哪套数据
      （空）   | #字段 | cost_id | unit_price | …
      （空）   | #说明 | （费用id） | （单价） | …
      （空）   | （空） | 22     | 10        | …   ← 每行一条明细
  多套时在 #套 行按字段组复制列并改名（值 → 数据2 …）；导入按行数自动重建
  .{0}.{字段} 路径，rowIndex 类字段强制按行号生成（0 起，用户填的忽略——
  加删行后下标必须连续，手填必错）
- 说明列 = 字段字典（项目级 key→中文含义）优先，接口字段中文名兜底
- 非标量常量（object/array）序列化为 JSON 字符串，导入按接口字段类型还原

导入：每个数据列生成一个数据集（文件名-1/2/…），以用例第一个绑定数据集为底版
（Excel 覆盖出现键的值；底版是 translate 的字段继承其映射通道只换中文值；其余
ref/func/sql 保留），全部套先静态校验再创建（零记录失败），创建后自动绑定。
方案现场执行：sheet 按节点显示名匹配到成员用例，匹配的成员每套数据展开一次
执行（run_count 不叠加），未匹配的成员按原配置照常执行。
"""
import io
import json
import re
from copy import deepcopy
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from sqlalchemy.orm import Session

from .. import crud, models
from ..engine.validation import validate_case_configs
from . import dataset_service as svc

# 导入上限：文件 10MB、数据列 200 套（防误传大文件拖垮解析/建批）
MAX_IMPORT_BYTES = 10 * 1024 * 1024
MAX_IMPORT_SETS = 200

_HEADER_KEY = "键"
_ILLEGAL_SHEET_CHARS = re.compile(r"[\\/*?:\[\]]")
_SHEET_SUFFIX_RE = re.compile(r"(.+)-(\d+)")
_DETAIL_MARK = "明细:"
# 数组参数键：root.{数字下标}.{字段}（下标段为纯数字；root 可含任意段）
_ARRAY_KEY_RE = re.compile(r"^(?P<root>.+)\.(?P<idx>\d+)\.(?P<field>.+)$")
_ROW_INDEX_FIELD = "rowIndex"
_FILLABLE_SOURCES = ("constant", "translate")  # 会进 Excel 的来源（可填值字段）
# 明细区单元格留空的标记：与「这行没这一列」区分开——留空的字段合并时不从底版继承
_BLANK = object()


def check_import_size(content: bytes) -> None:
    if len(content) > MAX_IMPORT_BYTES:
        raise ValueError("Excel 文件超过 10MB 上限，请拆分后分批导入")


# ============ 节点 ↔ sheet 名映射 ============

def _node_label(n: dict) -> str:
    data = n.get("data")
    if not isinstance(data, dict):
        data = {}
    return str(data.get("label") or n.get("label") or n.get("id"))


def _sheet_safe(name: str) -> str:
    """sheet 名受 Excel 限制：不含 \\ / * ? : [ ]，≤31 字符。"""
    return _ILLEGAL_SHEET_CHARS.sub("_", str(name)).strip()[:31] or "节点"


def _sheet_names(nodes: list[dict]) -> dict[str, str]:
    """节点 id → sheet 名：显示名同名节点按执行序加 -2/-3 后缀（导入按同规则还原）。"""
    counts: dict[str, int] = {}
    used: set[str] = set()
    out: dict[str, str] = {}
    for n in nodes:
        label = _node_label(n)
        k = counts.get(label, 0) + 1
        counts[label] = k
        base = _sheet_safe(label)
        name = base if k == 1 else f"{base[:28]}-{k}"
        while name in used:  # 截断撞名的极端兜底：继续加序号直到不重名
            name = f"{base[:26]}-{len(used) + 1}"
        used.add(name)
        out[str(n["id"])] = name
    return out


def _match_sheets(sheet_names: list[str], nodes: list[dict]) -> tuple[dict[str, str], list[str]]:
    """sheet 名 → 节点 id。精确同名（唯一）优先；「名字-k」按同名节点第 k 次出现匹配。

    返回 (匹配表, 未匹配 sheet 名列表)；同名节点用裸名匹配视为歧义（进未匹配列表）。
    """
    by_label: dict[str, list[str]] = {}
    for n in nodes:
        by_label.setdefault(_node_label(n), []).append(str(n["id"]))
    matched: dict[str, str] = {}
    unmatched: list[str] = []
    for s in sheet_names:
        hits = by_label.get(s, [])
        if len(hits) == 1:
            matched[s] = hits[0]
            continue
        m = _SHEET_SUFFIX_RE.fullmatch(s)
        if m and m.group(1) in by_label and 1 <= int(m.group(2)) <= len(by_label[m.group(1)]):
            matched[s] = by_label[m.group(1)][int(m.group(2)) - 1]
            continue
        # 无命中 / 多命中（裸名对上多个同名节点）
        unmatched.append(s)
    return matched, unmatched


# ============ 字段说明与类型（字段字典 / 接口字段） ============

def _field_labels(db: Session, case) -> dict[str, dict[str, str]]:
    """节点 id → {字段路径: 中文名}（节点绑定接口的字段，说明列与候选值用）。"""
    struct = {c.node_id: c for c in db.query(models.CaseNodeConfig)
              .filter(models.CaseNodeConfig.case_id == case.id).all()}
    api_ids = {c.api_id for c in struct.values() if c.api_id}
    apis = {a.id: a for a in db.query(models.ApiDefinition)
            .filter(models.ApiDefinition.id.in_(api_ids)).all()} if api_ids else {}
    out: dict[str, dict[str, str]] = {}
    for nid, c in struct.items():
        api = apis.get(c.api_id) if (c and c.api_id) else None
        out[nid] = {f.key: (f.label or f.remark or "") for f in (api.fields or [])} if api else {}
    return out


def _field_types(db: Session, case) -> dict[str, dict[str, str]]:
    """节点 id → {字段路径: field_type}（来自节点绑定接口的字段字典）。"""
    struct = {c.node_id: c for c in db.query(models.CaseNodeConfig)
              .filter(models.CaseNodeConfig.case_id == case.id).all()}
    api_ids = {c.api_id for c in struct.values() if c.api_id}
    apis = {a.id: a for a in db.query(models.ApiDefinition)
            .filter(models.ApiDefinition.id.in_(api_ids)).all()} if api_ids else {}
    out: dict[str, dict[str, str]] = {}
    for nid, c in struct.items():
        api = apis.get(c.api_id) if (c and c.api_id) else None
        out[nid] = {f.key: (f.field_type or "string") for f in (api.fields or [])} if api else {}
    return out


def _lookup_field_type(types: dict[str, str], key: str) -> str | None:
    """字段类型查找：完整路径 → 数组通配形式（数字下标段换成 *）→ 无声明。"""
    if key in types:
        return types[key]
    return types.get(re.sub(r"\.\d+(?=\.|$)", ".*", key))


# ============ 导出 ============

def _style_header(ws, ncols: int) -> None:
    fill = PatternFill("solid", fgColor="F2F3F5")
    for col in range(1, ncols + 1):
        cell = ws.cell(row=1, column=col)
        cell.font = Font(bold=True)
        cell.fill = fill


def _split_array_key(key: str) -> tuple[str, str] | None:
    """数组参数键 → (root, field)；非数组键返回 None（下标段必须是纯数字）。"""
    m = _ARRAY_KEY_RE.match(key)
    return (m.group("root"), m.group("field")) if m else None


def _lookup_value_map(vmaps: dict[str, dict[str, str]], key: str) -> dict[str, str] | None:
    """值映射查找（字段字典的 key 是裸字段名）：完整路径 → 通配（数字段→*）→ 末段。"""
    if key in vmaps:
        return vmaps[key]
    wild = vmaps.get(re.sub(r"\.\d+(?=\.|$)", ".*", key))
    if wild:
        return wild
    return vmaps.get(key.rsplit(".", 1)[-1])


def _spec_desc(key: str, spec: dict, labels: dict[str, str], dict_map: dict[str, str],
               vmaps: dict[str, dict[str, str]]) -> str:
    """说明列：字段字典 / 接口中文名；translate 或配了值映射的字段附候选（照着填不会错）。"""
    desc = dict_map.get(key) or labels.get(key) or ""
    mapping: dict | None = None
    if spec.get("source") == "translate":
        m = spec.get("map")
        if isinstance(m, dict) and m:
            mapping = m
        elif isinstance(spec.get("ref"), dict):
            desc += ("；" if desc else "") + "填中文名，执行时查表翻译"
    if mapping is None:
        vm = _lookup_value_map(vmaps, key)
        if isinstance(vm, dict) and vm:
            mapping = vm  # 常量字段配了值映射：说明列同样给候选（导入时中文可识别）
    if mapping:
        desc += ("；" if desc else "") + "可选：" + "、".join(str(k) for k in mapping)
    return desc


def export_dataset_excel(db: Session, ds: models.DataSet,
                         selected: dict[str, list[str]] | None = None) -> bytes:
    """数据集 → Excel（每个节点一个 sheet，可填字段 + 明细区，说明列来自字段字典）。

    selected = {"节点ID": [字段路径或数组根, ...]} 自选导出清单：提供时只导出勾选的
    字段（数组根勾选 = 整组明细导出）；缺省 = 全部可填字段。"""
    case = crud.get_testcase(db, ds.case_id)
    if not case:
        raise ValueError(f"归属用例不存在: {ds.case_id}")
    nodes = svc.execution_order_nodes(case.dag_config)
    sheet_names = _sheet_names(nodes)
    node_labels = _field_labels(db, case)
    dict_map = crud.get_field_dict_map(db, case.project_id) if case.project_id else {}
    vmaps = crud.get_field_dict_value_maps(db, case.project_id) if case.project_id else {}
    nodes_cfg = svc.node_configs(svc.row_data(ds))

    # 每节点先算可填键（wanted 过滤后）：没有可导出参数的节点不生成 sheet
    # （查列表类节点参数全是 ref/func，Excel 里没东西可填，空 sheet 只碍眼）
    sheets_spec: list[tuple[str, str, dict, set[str] | None]] = []
    for n in nodes:
        nid = str(n["id"])
        wanted = set(selected.get(nid, [])) if selected is not None else None
        body = (nodes_cfg.get(nid) or {}).get("params", {}).get("body") or {}
        fillable = [k for k, s in body.items()
                    if isinstance(s, dict) and s.get("source") in _FILLABLE_SOURCES
                    and (wanted is None or k in wanted)]
        if fillable:
            sheets_spec.append((nid, sheet_names[nid], nodes_cfg.get(nid) or {}, wanted))
    if not sheets_spec:
        sheets_spec = [(str(nodes[0]["id"]) if nodes else "",
                        "数据集", {}, None)]  # 兜底：全节点无参数时保住「至少一个 sheet」

    wb = Workbook()
    wb.remove(wb.active)  # 默认空 sheet 全删，节点 sheet 逐个建
    for nid, sname, cfg, wanted in sheets_spec:
        ws = wb.create_sheet(sname)
        _fill_node_sheet(ws, nid, cfg, node_labels.get(nid) or {}, dict_map, wanted, vmaps)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _fill_node_sheet(ws, nid: str, node_cfg: dict, labels: dict[str, str],
                     dict_map: dict[str, str], wanted: set[str] | None,
                     vmaps: dict[str, dict[str, str]]) -> None:
    """单节点 sheet：键值区（标量可填字段）+ 明细区（数组参数一组一张表）。"""
    body = (node_cfg.get("params") or {}).get("body") or {}
    fillable = [(k, s) for k, s in body.items()
                if isinstance(s, dict) and s.get("source") in _FILLABLE_SOURCES
                and (wanted is None or k in wanted)]
    arrays: dict[str, dict[str, Any]] = {}  # root → {field: 首个下标的值（取值展示用）}
    scalars: list[tuple[str, dict]] = []
    for key, spec in fillable:
        arr = _split_array_key(key)
        if arr is None:
            scalars.append((key, spec))
        else:
            root, field = arr
            arrays.setdefault(root, {}).setdefault(field, spec.get("value"))
    # 有明细区的数组根：裸数组常量键（容器主值）不进键值区，由明细区权威重建
    scalars = [(k, s) for k, s in scalars if k not in arrays]
    arrays = {r: f for r, f in arrays.items()
              if wanted is None or r in wanted or any(f"{r}.{i}.{fl}" in wanted
                                                      for i in range(64) for fl in f)}

    ws.append(["说明", _HEADER_KEY, "值"])
    _style_header(ws, 3)
    ws.column_dimensions["A"].width = 30
    ws.column_dimensions["B"].width = 30
    ws.column_dimensions["C"].width = 34
    for key, spec in scalars:
        v = spec.get("value")
        if isinstance(v, (dict, list)):
            v = json.dumps(v, ensure_ascii=False)
        ws.append([_spec_desc(key, spec, labels, dict_map, vmaps), key, v])
    for root, fields in arrays.items():
        _append_detail_block(ws, root, fields, body, labels, dict_map, vmaps)


def _merge_detail_set_header(ws, set_row: int, n_fields: int) -> None:
    """#套 行按套合并：C 列（键右侧第一列）起每套（n_fields 列）合并一格，写套名。"""
    ws.merge_cells(start_row=set_row, start_column=3,
                   end_row=set_row, end_column=2 + n_fields)


def _append_detail_block(ws, root: str, fields: dict[str, Any], body: dict,
                         labels: dict[str, str], dict_map: dict[str, str],
                         vmaps: dict[str, dict[str, str]]) -> None:
    """数组参数 → 明细区：标记行 + #套/#字段/#说明行 + 数据行（每行一条明细）。

    字段顺序按路径下标里的首次出现排（0 号条目的字段序），保证与接口文档一致；
    rowIndex 强制按行号生成，说明行注明（用户填的会被忽略）。"""
    # 该数组全部已写下标（spec 里 source 合法的键），按下标排序取字段序
    idx_fields: dict[int, list[str]] = {}
    for key, spec in body.items():
        if not isinstance(spec, dict) or spec.get("source") not in _FILLABLE_SOURCES:
            continue
        m = _ARRAY_KEY_RE.match(key)
        if m and m.group("root") == root:
            idx = int(m.group("idx"))
            idx_fields.setdefault(idx, [])
            if m.group("field") not in idx_fields[idx]:
                idx_fields[idx].append(m.group("field"))
    ordered: list[str] = []
    for _, fl in sorted(idx_fields.items()):
        for f in fl:
            if f not in ordered:  # 各下标字段并集（按首次出现排序），每字段一列
                ordered.append(f)
    if not ordered:
        return

    ws.append([labels.get(root) or "", f"{_DETAIL_MARK}{root}"])  # A 列：区块中文名
    ws.append([None, "#套"] + ["值"] * len(ordered))   # 导出单套；多套复制列组改名「数据N」，合并单元格见下
    ws.append([None, "#字段"] + ordered)
    descs = []
    for f in ordered:
        if f == _ROW_INDEX_FIELD:
            descs.append("（自动按行号生成）")
            continue
        # 用该字段任一下标的实际 spec（translate 的候选写在说明列里）
        spec = next((body[k] for k in sorted(body) if _split_array_key(k) == (root, f)
                     and isinstance(body[k], dict)), {"source": "constant"})
        descs.append(_spec_desc(f"{root}.0.{f}", spec, labels, dict_map, vmaps))
    ws.append([None, "#说明"] + descs)
    # #套 行每套合并成一块（值 跨全部字段列）——单子与列组的对齐一眼可读；
    # 解析按「左上角值 + 向左继承」读取，合并不影响导入
    _merge_detail_set_header(ws, ws.max_row - 2, len(ordered))  # 当前行=#说明，往上一行是 #套
    n_idx = (max(idx_fields) + 1) if idx_fields else 1
    for i in range(n_idx):
        row: list[Any] = [None, ""]
        for f in ordered:
            key = f"{root}.{i}.{f}"
            spec = body.get(key)
            v = spec.get("value") if isinstance(spec, dict) else None
            if f == _ROW_INDEX_FIELD:
                v = i  # rowIndex 强制行号：加删行后下标必须连续，用户填的不予采信
            elif isinstance(v, (dict, list)):
                v = json.dumps(v, ensure_ascii=False)
            row.append(v)
        ws.append(row)


# ============ 解析（键值区 + 明细区状态机） ============

def _read_sheets(content: bytes) -> dict[str, dict]:
    """解析工作簿：sheet 名 → {"kv": [(键, 行元组)], "details": [明细块]}。

    明细块 = {"root", "sets": [套号按列], "fields": [字段按列], "rows": [行元组]}；
    解析失败（损坏/伪造文件、表头/明细区格式不对）一律转 ValueError → 路由层 400。"""
    try:
        wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as e:
        raise ValueError("Excel 文件无法解析，请上传平台导出的 .xlsx 文件填写后再导入") from e
    try:
        out: dict[str, dict] = {}
        for ws in wb.worksheets:
            rows = list(ws.iter_rows(values_only=True))
            if not rows or all(c is None for c in rows[0]):
                continue
            header = [str(h or "").strip() for h in rows[0]]
            # 「键」「说明」列按表头名定位：兼容旧格式（键|值|说明）、「说明|键|值」（新格式，
            # 数据列在键右侧完全连续）以及说明列右移的中间变体（键|值|值|说明）
            key_col = next((c for c, h in enumerate(header) if h == _HEADER_KEY), None)
            if key_col is None:
                raise ValueError(f"sheet「{ws.title}」首行没有「键」列表头（请用平台导出的文件填写）")
            desc_col = next((c for c, h in enumerate(header) if h == "说明"), None)
            kv: list[tuple[str, tuple]] = []
            details: list[dict] = []
            cur: dict | None = None

            def _flush():
                nonlocal cur
                if cur is None:
                    return
                if not cur.get("fields"):
                    raise ValueError(f"sheet「{ws.title}」明细区「{cur['root']}」缺少 #字段 行"
                                     "（请用平台导出的文件填写）")
                if not cur.get("sets"):
                    raise ValueError(f"sheet「{ws.title}」明细区「{cur['root']}」缺少 #套 行")
                # 末尾连续的整行空行是手误拖出来的，不算费用条目（2866 事故）；
                # 中部的整行空行是刻意构造（条目仍在、条数不缩，执行期由 func 键补值），保留
                while cur["rows"] and all(v is None for v in cur["rows"][-1]):
                    cur["rows"].pop()
                cur["sets"] = _detail_set_row(tuple(cur["sets"]), ws.title)
                details.append(cur)
                cur = None

            for r in rows[1:]:
                a = "" if r is None or key_col >= len(r) or r[key_col] is None else str(r[key_col]).strip()
                tail = r[key_col + 1:]
                if a.startswith(_DETAIL_MARK):
                    _flush()
                    root = a[len(_DETAIL_MARK):].strip()
                    if not root:
                        raise ValueError(f"sheet「{ws.title}」明细标记行缺少数组路径（应为「明细:路径」）")
                    cur = {"root": root, "sets": [], "fields": [], "rows": []}
                elif cur is not None and a == "#套":
                    cur["sets"] = _detail_set_row(tail, ws.title)
                elif cur is not None and a == "#字段":
                    cur["fields"] = [str(f).strip() for f in tail if f is not None and str(f).strip()]
                elif cur is not None and a == "#说明":
                    pass  # 说明行仅供阅读
                elif cur is not None and a == "":
                    cur["rows"].append(tuple(tail))  # 明细数据行（键列空）
                elif not a:
                    continue  # 键值区空行 / 分隔行
                else:
                    _flush()  # 非空键行：明细区结束，回到键值行
                    kv.append((a, tuple(r)))
            _flush()
            if kv or details:
                out[ws.title] = {"kv": kv, "details": details,
                                 "key_col": key_col, "desc_col": desc_col}
        return out
    except ValueError:
        raise
    except Exception as e:
        raise ValueError("Excel 文件无法解析，请上传平台导出的 .xlsx 文件填写后再导入") from e
    finally:
        wb.close()


def _detail_set_row(cells: tuple, sheet: str) -> list[int]:
    """#套 行 → 每列套号。

    支持合并单元格（非左上角为 None，向左继承最近套名）与自定义套名（如「提单1费用」，
    按首次出现顺序编号）；兼容旧格式「值」= 0、「数据N」= N-1。"""
    names: list[str] = []
    cur = ""
    for v in cells:
        s = str(v).strip() if v is not None else ""
        if s:
            cur = s
        names.append(cur)
    if not names or not names[0]:
        raise ValueError(f"sheet「{sheet}」明细区 #套 行缺少套名")
    seq: dict[str, int] = {}
    out = []
    for s in names:
        if s == "值":
            idx = 0
        elif re.fullmatch(r"数据\d+", s):
            idx = int(s[2:]) - 1
        else:
            idx = seq.setdefault(s, len(seq))
        out.append(idx)
    return out


def _sets_from_sheets(sheets: dict[str, dict],
                      sheet_node: dict[str, str]) -> list[dict[str, dict[str, Any]]]:
    """解析结果 → N 套 {node_id: {字段路径: Excel 原始值}}（未做类型转换，空套跳过）。

    类型转换在合并期做（merge 时才知道底版字段是不是 translate——translate 的值
    是中文，按字段类型转换会把「报关费」往 int 转而误报）。"""
    sets: list[dict[str, dict[str, Any]]] = []

    def _put(nid: str, key: str, v: Any, k: int):
        if v is None:
            return
        while len(sets) <= k:
            sets.append({})
        sets[k].setdefault(nid, {})[key] = v

    for sname, sheet in sheets.items():
        nid = sheet_node[sname]
        # 键值区：键列右侧除说明列外都是数据列，套号按列位置编
        # （说明列在键右侧时，其右侧的列号整体左移一位；说明在键左侧则数据列天然连续）
        key_col = sheet.get("key_col", 0)
        desc_col = sheet.get("desc_col")
        for key, r in sheet["kv"]:
            width = len(r)
            for c in range(key_col + 1, width):
                if r[c] is None or c == desc_col:
                    continue
                shift = 1 if (desc_col is not None and desc_col > key_col and c > desc_col) else 0
                _put(nid, key, r[c], c - key_col - 1 - shift)
        # 明细区：按 #套/#字段 列映射收集，逐行展开为 root.{行号}.{字段}
        for d in sheet["details"]:
            fields, set_cols = d["fields"], d["sets"]
            per_set_rows: dict[int, list[dict[str, Any]]] = {}
            for cells in d["rows"]:
                entry: dict[int, dict[str, Any]] = {}
                for j, field in enumerate(fields):
                    if j >= len(set_cols):
                        break
                    v = cells[j] if j < len(cells) else None
                    if v is None:
                        v = _BLANK  # 留空 = 这条明细没有这个字段，合并期不得从底版继承
                    entry.setdefault(set_cols[j], {})[field] = v
                for k, e in entry.items():
                    per_set_rows.setdefault(k, []).append(e)
            for k, entries in per_set_rows.items():
                for i, e in enumerate(entries):
                    for field, v in e.items():
                        _put(nid, f"{d['root']}.{i}.{field}",
                             i if field == _ROW_INDEX_FIELD else v, k)
    return sets


def _convert_value(value: Any, field_type: str | None, where: str) -> Any:
    """Excel 单元格 → 参数常量值：按接口字段类型还原（object/array 是 JSON 字符串）。"""
    if field_type == "int":
        if isinstance(value, bool):
            raise ValueError(f"{where}：布尔值不是整数")
        if isinstance(value, int):
            return value
        if isinstance(value, float) and value.is_integer():
            return int(value)
        s = str(value).strip()
        try:
            return int(s)
        except ValueError:
            raise ValueError(f"{where}：值「{s}」不是整数")
    if field_type == "bool":
        if isinstance(value, bool):
            return value
        s = str(value).strip().lower()
        if s in ("true", "1"):
            return True
        if s in ("false", "0"):
            return False
        raise ValueError(f"{where}：值「{value}」不是布尔（true/false/1/0）")
    if field_type in ("object", "array"):
        if isinstance(value, (dict, list)):
            return value
        s = str(value).strip()
        try:
            parsed = json.loads(s)
        except (json.JSONDecodeError, TypeError):
            raise ValueError(f"{where}：值不是合法 JSON（该字段是 {field_type} 类型）")
        if field_type == "array" and not isinstance(parsed, list):
            raise ValueError(f"{where}：应为 JSON 数组")
        if field_type == "object" and not isinstance(parsed, dict):
            raise ValueError(f"{where}：应为 JSON 对象")
        return parsed
    # string / 其余类型：字符串原样；数字单元格转文本（避免 123.0 形态）
    if isinstance(value, str):
        return value
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (int, bool)):
        return str(value) if field_type == "string" else value
    return value


def _wild(key: str) -> str:
    """数组键的下标段 → *（put_amount.standard_list.0.cost_id → put_amount.standard_list.*.cost_id）"""
    return re.sub(r"\.\d+(?=\.|$)", ".*", key)


def _lookup_base_spec(base: dict | None, nid: str, key: str) -> dict | None:
    """底版行里该字段的 spec：完整路径优先，其次按下标通配匹配（明细条数可能与底版不同：
    底版只有 .0 的 translate 配置，Excel 填了 3 条 → .1/.2 也要继承到映射通道）。"""
    body = (((base or {}).get("nodes") or {}).get(nid) or {}).get("params", {}).get("body") or {}
    spec = body.get(key)
    if isinstance(spec, dict):
        return spec
    wild = _wild(key)
    for k, s in body.items():
        if isinstance(s, dict) and _wild(k) == wild:
            return s
    return None


def _merge_set(base: dict | None, st: dict[str, dict[str, Any]], ftmap: dict[str, dict[str, str]],
               where_prefix: str, vmaps: dict[str, dict[str, str]] | None = None) -> dict:
    """一套 Excel 数据并入底版行数据（Excel 原始值在此做类型转换）。

    - 底版该字段是 translate → 继承其映射通道（map/ref）只换中文值（Excel 全程只填中文）；
      底版 translate 没带通道时用项目值映射兜底
    - 常量字段配了值映射（字段字典 value_map）→ 中文值升级为 translate（执行期查表换
      编码）；填的已是编码则原样常量；两边都不匹配直接报错并列出可选项
    - 其余字段按接口字段类型转换后写成常量；底版其他键（ref/func/sql…）原样保留
    """
    data = deepcopy(base) if base else {"nodes": {}}
    nodes = dict(data.get("nodes") or {})
    vmaps = vmaps or {}
    for nid, fields in st.items():
        types = ftmap.get(nid, {})
        cfg = dict(nodes.get(nid) or {})
        params = dict(cfg.get("params") or {})
        body = dict(params.get("body") or {})
        # 明细区是权威：Excel 定义了某数组根的条目，底版同数组根的旧「可填键」整体让位
        # （func/ref/sql 是取值逻辑，保留——如逐行 uuid 的 unique_id）；
        # 标量键不受影响——未出现的仍保留底版。让位前按「数组根+字段+同下标」捕获底版
        # 可填规格：Excel 没覆盖到的 (下标, 字段) 继承回来（见下方裸数组重建），
        # 否则底版 translate 点路径被删后，裸容器里的中文名会原样发出
        roots = {arr[0] for key in fields if (arr := _split_array_key(key))}
        base_fillable: dict[tuple[str, int, str], dict] = {}
        for k, s in body.items():
            m0 = _ARRAY_KEY_RE.match(k)
            if m0 and m0.group("root") in roots and isinstance(s, dict) \
                    and s.get("source") in _FILLABLE_SOURCES:
                base_fillable[(m0.group("root"), int(m0.group("idx")), m0.group("field"))] = s
        for k in list(body):
            m2 = _ARRAY_KEY_RE.match(k)
            if m2 and m2.group("root") in roots and body[k].get("source") in _FILLABLE_SOURCES:
                del body[k]
        for key, raw in fields.items():
            if raw is _BLANK:
                continue  # 明细区留空：这条没有该字段，不写点路径；继承/兜底按 blank_cells 排除
            base_spec = _lookup_base_spec(base, nid, key)
            if base_spec and base_spec.get("source") == "translate":
                spec = {"source": "translate", "value": raw}
                if isinstance(base_spec.get("map"), dict) and base_spec["map"]:
                    spec["map"] = base_spec["map"]
                if isinstance(base_spec.get("ref"), dict) and base_spec["ref"].get("node_id"):
                    spec["ref"] = base_spec["ref"]
                if "map" not in spec and "ref" not in spec:
                    vm = _lookup_value_map(vmaps, key)
                    if isinstance(vm, dict) and vm:  # 底版 translate 没带通道：项目值映射兜底
                        spec["map"] = vm
            else:
                vm = _lookup_value_map(vmaps, key)
                if isinstance(vm, dict) and vm and isinstance(raw, str) and raw.strip():
                    val = raw.strip()
                    if val in vm:
                        # 中文值 + 值映射 → 升级为 translate，执行期查表换编码
                        spec = {"source": "translate", "value": val, "map": vm}
                    elif val in set(vm.values()):
                        v = _convert_value(val, _lookup_field_type(types, key),
                                           f"{where_prefix} 字段 {key}")
                        spec = {"source": "constant", "value": v}  # 已是编码，原样常量
                    else:
                        raise ValueError(
                            f"{where_prefix} 字段 {key} 的值「{raw}」不在值映射里"
                            f"（可选：{'、'.join(str(k) for k in vm)}）；"
                            "请改填可选值，或先在字段字典补上该值的映射")
                else:
                    v = _convert_value(raw, _lookup_field_type(types, key),
                                       f"{where_prefix} 字段 {key}")
                    spec = {"source": "constant", "value": v}
            body[key] = spec
        # Excel 没覆盖到的 (下标, 字段)：继承底版「同数组根+同下标+同字段」的可填规格
        # （translate 带通道，执行期翻译覆盖裸容器里的中文名；常量原值兜底）。
        # 只按精确下标继承，不跨行推测——Excel 行数就是权威
        excel_cells: dict[str, set[tuple[int, str]]] = {}
        excel_rows: dict[str, set[int]] = {}
        blank_cells: set[tuple[int, str]] = set()
        for key, raw in fields.items():
            m_i = _ARRAY_KEY_RE.match(key)
            if not m_i:
                continue
            cell = (int(m_i.group("idx")), m_i.group("field"))
            excel_rows.setdefault(m_i.group("root"), set()).add(cell[0])
            if raw is _BLANK:
                blank_cells.add(cell)
            else:
                excel_cells.setdefault(m_i.group("root"), set()).add(cell)
        for root, cells in excel_cells.items():
            idx_set = excel_rows[root]
            for (b_root, idx, field), spec in base_fillable.items():
                if b_root == root and idx in idx_set and (idx, field) not in cells \
                        and (idx, field) not in blank_cells:
                    body.setdefault(f"{root}.{idx}.{field}", deepcopy(spec))
        # 重建裸数组常量键（容器主值）：接口字段表没有数组字段时骨架不建占位，
        # 请求体容器靠它提供——按转换后的点路径条目组装，base 裸键同下标元素兜底
        # Excel 未填的字段（unique_id 等非可填键由 func 点路径在执行期补）；
        # 留空的格子同样从 base 元素里剔除，条数按 Excel 展开的行号为准
        for r in sorted(roots):
            bare = body.get(r)
            if not (isinstance(bare, dict) and bare.get("source") == "constant"):
                continue
            bare_val = bare.get("value")
            base_entries: list[Any] = bare_val if isinstance(bare_val, list) else []
            by_idx: dict[int, dict[str, Any]] = {}
            for k, spec in body.items():
                m3 = _ARRAY_KEY_RE.match(k)
                if m3 and m3.group("root") == r and spec.get("source") in _FILLABLE_SOURCES:
                    by_idx.setdefault(int(m3.group("idx")), {})[m3.group("field")] = spec.get("value")
            out: list[Any] = []
            for i in sorted(excel_rows.get(r, set()) | set(by_idx)):
                base_e = dict(base_entries[i]) if i < len(base_entries) and isinstance(base_entries[i], dict) else {}
                for b_idx, b_field in blank_cells:
                    if b_idx == i:
                        base_e.pop(b_field, None)
                e = {**base_e, **by_idx.get(i, {})}
                out.append(e)
            body[r] = {"source": "constant", "value": out}
        params["body"] = body
        cfg["params"] = params
        nodes[nid] = cfg
    data["nodes"] = nodes
    return data


def _import_stem(filename: str | None, n_sets: int) -> str:
    """导入生成的数据集名主干：文件名去扩展名，多套时预留 -N 后缀宽度。"""
    stem = (filename or "导入数据集").rsplit(".", 1)[0].strip() or "导入数据集"
    stem = re.sub(r"[\r\n\t]", " ", stem)
    budget = 100 if n_sets <= 1 else 100 - (len(str(n_sets)) + 1)
    return stem[:budget]


# ============ 数据集导入（每套数据一个数据集，自动绑定） ============

def import_datasets_excel(db: Session, case, filename: str | None,
                          content: bytes, user_id: int | None) -> list[models.DataSet]:
    """Excel → 多个数据集（每个数据列一套）：先全量解析+静态校验（零记录失败），
    再逐个创建并自动绑定为用例执行集（替换原绑定）。"""
    nodes = svc.execution_order_nodes(case.dag_config)
    sheets = _read_sheets(content)
    if not sheets:
        raise ValueError("Excel 中没有可识别的数据 sheet")
    sheet_node, unmatched = _match_sheets(list(sheets), nodes)
    if unmatched:
        raise ValueError(f"以下 sheet 与用例「{case.name}」的节点不匹配：{'、'.join(unmatched[:8])}"
                         "（sheet 名须为节点显示名，请用平台导出的文件填写）")
    sets = _sets_from_sheets(sheets, sheet_node)
    if not sets:
        raise ValueError("Excel 中没有可导入的数据（在「值」或「数据N」列填写常量值）")
    if len(sets) > MAX_IMPORT_SETS:
        raise ValueError(f"数据套数超过 {MAX_IMPORT_SETS} 上限，请拆分后分批导入")

    # 底版：第一个绑定数据集的行数据（Excel 只覆盖出现键；translate 继承映射通道）
    bounds = crud.list_bound_datasets(db, case.id)
    base = dict(bounds[0].rows[0].data or {}) if bounds and bounds[0].rows else None

    # 先全量校验再创建：任何一套不通过都不产生数据集
    ftmap = _field_types(db, case)
    vmaps = crud.get_field_dict_value_maps(db, case.project_id) if case.project_id else {}
    stem = _import_stem(filename, len(sets))
    merged: list[dict] = []
    for k, st in enumerate(sets, 1):
        data = _merge_set(base, st, ftmap, f"第 {k} 套", vmaps)
        errs = validate_case_rows(db, case, data)
        if errs:
            raise ValueError(f"第 {k} 套数据未通过静态校验：{'；'.join(errs[:10])}")
        merged.append(data)

    created = []
    for k, data in enumerate(merged, 1):
        name = stem if len(merged) == 1 else f"{stem}-{k}"
        obj = svc.create_dataset(db, project_id=case.project_id, name=name, user_id=user_id,
                                 case_id=case.id, rows_data=[data])
        created.append(obj)
    svc.set_case_binding(db, case, [o.id for o in created])
    return created


def validate_case_rows(db: Session, case, row_data: dict) -> list[str]:
    """行数据的静态校验（引用拓扑/悬空/依赖环，与保存节点配置同口径）。"""
    return validate_case_configs(case.dag_config,
                                 svc.validation_payload(db, case, svc.node_configs(row_data)))


# ============ 执行方案现场 Excel：按节点名匹配成员用例，生成展开条目 ============

def plan_excel_expansions(db: Session, plan, filename: str | None,
                          content: bytes) -> dict[int, list[dict]]:
    """现场 Excel → {case_id: [展开条目]}，条目形状与 plan_case_expansion 一致
    （dataset_id=None 溯源、row.data = 底版+Excel 覆盖、label 标明第几套）。

    sheet 按节点显示名匹配成员用例；同名 sheet 被多个成员命中 → ValueError（歧义，
    请重命名节点区分）；没有任何 sheet 匹配任何成员 → ValueError。
    """
    sheets = _read_sheets(content)
    if not sheets:
        raise ValueError("Excel 中没有可识别的数据 sheet")
    stem = _import_stem(filename, 99)[:40]
    expansions: dict[int, list[dict]] = {}
    claimed: dict[str, str] = {}  # sheet 名 → 已认领的成员用例名（防跨成员同名节点歧义覆盖）
    for item in sorted(plan.items, key=lambda x: x.sort_order):
        case = crud.get_testcase(db, item.case_id)
        if not case:
            continue  # 用例已删的成员由 run_plan 的预检点名报错
        nodes = svc.execution_order_nodes(case.dag_config)
        matched, _ = _match_sheets(list(sheets), nodes)
        for s in matched:
            if s in claimed and claimed[s] != case.name:
                raise ValueError(f"sheet「{s}」同时匹配到成员「{claimed[s]}」和「{case.name}」的同名节点，"
                                 "无法判定归属，请重命名节点后重试")
        if not matched:
            continue
        for s in matched:
            claimed[s] = case.name
        sets = _sets_from_sheets({s: sheets[s] for s in matched}, matched)
        if not sets:
            continue
        bounds = crud.list_bound_datasets(db, case.id)
        base = dict(bounds[0].rows[0].data or {}) if bounds and bounds[0].rows else None
        ftmap = _field_types(db, case)
        vmaps = crud.get_field_dict_value_maps(db, case.project_id) if case.project_id else {}
        expansions[case.id] = [
            {"dataset_id": None,
             "row": {"row_index": 1, "data": _merge_set(base, st, ftmap, f"第 {k} 套", vmaps),
                     "label": f"{stem}-第{k}套"}}
            for k, st in enumerate(sets, 1)
        ]
    return expansions
