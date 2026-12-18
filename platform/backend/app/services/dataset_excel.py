"""数据集 Excel 导出 / 导入 / 执行方案现场 Excel 解析。

文件格式（每个节点一个 sheet，sheet 名 = 节点显示名，同名节点按执行序加 -2/-3 后缀）：
- 表头行：键 | 值 | 说明 | 数据2 | 数据3 …
- 「值」列 = 第一套数据（数据集本身的常量值），往右每列再加一套（每列一笔单子）
- 仅收发 body 常量字段（source=constant；headers 由环境认证管理，不进 Excel）
- 说明列 = 字段字典（项目级 key→中文含义）优先，接口字段中文名兜底
- 非标量常量（object/array）序列化为 JSON 字符串，导入按接口字段类型还原

导入：每个数据列生成一个数据集（文件名-1/2/…），以用例第一个绑定数据集为底版
（Excel 只覆盖其中出现键的常量值，ref/func/sql 来源字段保留），全部套先静态校验
再创建（整批同口径），创建后自动绑定为用例执行集（替换原绑定）。
方案现场执行：sheet 按节点显示名匹配到成员用例，匹配到的成员每套数据展开一次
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


# ============ 工作簿读写 ============

def _style_header(ws, ncols: int) -> None:
    fill = PatternFill("solid", fgColor="F2F3F5")
    for col in range(1, ncols + 1):
        cell = ws.cell(row=1, column=col)
        cell.font = Font(bold=True)
        cell.fill = fill


def export_dataset_excel(db: Session, ds: models.DataSet,
                         selected: dict[str, list[str]] | None = None) -> bytes:
    """数据集 → Excel（每个节点一个 sheet，仅 body 常量字段，说明列来自字段字典）。

    selected = {"节点ID": [字段路径, ...]} 自选导出清单：提供时只导出勾选的常量键
    （未勾选/未提到的键不出现）；缺省 = 全部常量字段。"""
    case = crud.get_testcase(db, ds.case_id)
    if not case:
        raise ValueError(f"归属用例不存在: {ds.case_id}")
    nodes = svc.execution_order_nodes(case.dag_config)
    sheet_names = _sheet_names(nodes)

    struct = {c.node_id: c for c in db.query(models.CaseNodeConfig)
              .filter(models.CaseNodeConfig.case_id == case.id).all()}
    api_ids = {c.api_id for c in struct.values() if c.api_id}
    apis = {a.id: a for a in db.query(models.ApiDefinition)
            .filter(models.ApiDefinition.id.in_(api_ids)).all()} if api_ids else {}
    field_labels: dict[int, dict[str, str]] = {}
    for a in apis.values():
        field_labels[a.id] = {f.key: (f.label or f.remark or "") for f in (a.fields or [])}
    dict_map = crud.get_field_dict_map(db, case.project_id) if case.project_id else {}

    nodes_cfg = svc.node_configs(svc.row_data(ds))
    wb = Workbook()
    ws = wb.active  # 复用默认 sheet 作第一个节点的 sheet（用例无节点时保住「至少一个 sheet」约束）
    for i, n in enumerate(nodes):
        nid = str(n["id"])
        if i:
            ws = wb.create_sheet(sheet_names[nid])
        else:
            ws.title = sheet_names[nid]
        ws.append([_HEADER_KEY, "值", "说明"])
        _style_header(ws, 3)
        c = struct.get(nid)
        api = apis.get(c.api_id) if (c and c.api_id) else None
        labels = field_labels.get(api.id, {}) if api else {}
        body = (nodes_cfg.get(nid) or {}).get("params", {}).get("body") or {}
        wanted = set(selected.get(nid, [])) if selected is not None else None
        for key, spec in body.items():
            if not isinstance(spec, dict) or spec.get("source") != "constant":
                continue  # 仅导出常量字段（ref/func/sql 是取值来源声明，不是可填的值）
            if wanted is not None and key not in wanted:
                continue  # 自选清单外的键不导出（用户不关心的参数不进 Excel）
            v = spec.get("value")
            if isinstance(v, (dict, list)):
                v = json.dumps(v, ensure_ascii=False)
            desc = dict_map.get(key) or labels.get(key) or ""
            ws.append([key, v, desc])
        ws.column_dimensions["A"].width = 30
        ws.column_dimensions["B"].width = 34
        ws.column_dimensions["C"].width = 24
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _read_sheets(content: bytes) -> dict[str, list[tuple[str, list[Any]]]]:
    """解析工作簿：sheet 名 → [(键, [第1套值, 第2套值, ...]), ...]（空单元格跳过）。
    解析失败（损坏/伪造文件、非 xlsx）一律转 ValueError → 路由层 400。"""
    try:
        wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as e:
        raise ValueError("Excel 文件无法解析，请上传平台导出的 .xlsx 文件填写后再导入") from e
    try:
        out: dict[str, list[tuple[str, list[Any]]]] = {}
        for ws in wb.worksheets:
            rows = list(ws.iter_rows(values_only=True))
            if not rows or all(c is None for c in rows[0]):
                continue
            header = rows[0]
            if str(header[0] or "").strip() != _HEADER_KEY:
                raise ValueError(f"sheet「{ws.title}」首行不是「键 | 值 | 说明」表头（请用平台导出的文件填写）")
            # 数据列：第 2 列（值 = 第 1 套）+ 第 4 列起（数据2…）；第 3 列是说明，跳过
            data_cols = [1] + list(range(3, max(len(r) for r in rows)))
            sheet_rows = []
            for r in rows[1:]:
                if r is None or r[0] is None or not str(r[0]).strip():
                    continue  # 空行 / 分隔行
                sheet_rows.append((str(r[0]).strip(), [r[i] if i < len(r) else None for i in data_cols]))
            if sheet_rows:
                out[ws.title] = sheet_rows
        return out
    except ValueError:
        raise
    except Exception as e:
        raise ValueError("Excel 文件无法解析，请上传平台导出的 .xlsx 文件填写后再导入") from e
    finally:
        wb.close()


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


def _field_types(db: Session, case) -> dict[str, dict[str, str]]:
    """节点 id → {字段路径: field_type}（来自节点绑定接口的字段字典）。"""
    struct = {c.node_id: c for c in db.query(models.CaseNodeConfig)
              .filter(models.CaseNodeConfig.case_id == case.id).all()}
    api_ids = {c.api_id for c in struct.values() if c.api_id}
    apis = {a.id: a for a in db.query(models.ApiDefinition)
            .filter(models.ApiDefinition.id.in_(api_ids)).all()} if api_ids else {}
    out: dict[str, dict[str, str]] = {}
    for nid, c in struct.items():
        api = apis.get(c.api_id) if c.api_id else None
        out[nid] = {f.key: (f.field_type or "string") for f in (api.fields or [])} if api else {}
    return out


def _sets_from_sheets(sheets: dict[str, list[tuple[str, list[Any]]]],
                      sheet_node: dict[str, str],
                      ftmap: dict[str, dict[str, str]]) -> list[dict[str, dict[str, Any]]]:
    """已匹配的 sheet → N 套 {node_id: {字段路径: 转换后的常量值}}（空套跳过）。"""
    n_sets = max((len(vals) for rows in sheets.values() for _, vals in rows), default=0)
    out: list[dict[str, dict[str, Any]]] = []
    for k in range(n_sets):
        st: dict[str, dict[str, Any]] = {}
        for sname, rows in sheets.items():
            nid = sheet_node[sname]
            types = ftmap.get(nid, {})
            for key, vals in rows:
                v = vals[k] if k < len(vals) else None
                if v is None:
                    continue  # 空单元格 = 该套不填此字段
                where = f"sheet「{sname}」字段 {key} 第 {k + 1} 套"
                st.setdefault(nid, {})[key] = _convert_value(v, types.get(key), where)
        if st:
            out.append(st)
        if len(out) >= MAX_IMPORT_SETS:
            break
    return out


def _merge_set(base: dict | None, st: dict[str, dict[str, Any]]) -> dict:
    """一套 Excel 数据并入底版行数据：Excel 出现的键覆盖为常量，其余字段原样保留。"""
    data = deepcopy(base) if base else {"nodes": {}}
    nodes = dict(data.get("nodes") or {})
    for nid, fields in st.items():
        cfg = dict(nodes.get(nid) or {})
        params = dict(cfg.get("params") or {})
        body = dict(params.get("body") or {})
        for key, v in fields.items():
            body[key] = {"source": "constant", "value": v}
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
    sets = _sets_from_sheets(sheets, sheet_node, _field_types(db, case))
    if not sets:
        raise ValueError("Excel 中没有可导入的数据（在「值」或「数据N」列填写常量值）")

    # 底版：第一个绑定数据集的行数据（Excel 只覆盖常量，ref/func/sql 字段保留）
    bounds = crud.list_bound_datasets(db, case.id)
    base = dict(bounds[0].rows[0].data or {}) if bounds and bounds[0].rows else None

    # 先全量校验再创建：任何一套不通过都不产生数据集
    stem = _import_stem(filename, len(sets))
    merged: list[dict] = []
    for k, st in enumerate(sets, 1):
        data = _merge_set(base, st)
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
        sets = _sets_from_sheets({s: sheets[s] for s in matched}, matched, _field_types(db, case))
        if not sets:
            continue
        bounds = crud.list_bound_datasets(db, case.id)
        base = dict(bounds[0].rows[0].data or {}) if bounds and bounds[0].rows else None
        expansions[case.id] = [
            {"dataset_id": None,
             "row": {"row_index": 1, "data": _merge_set(base, st), "label": f"{stem}-第{k}套"}}
            for k, st in enumerate(sets, 1)
        ]
    return expansions
