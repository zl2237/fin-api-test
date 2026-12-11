"""项目版本域：快照（snapshot）/ 对比（diff）/ 回滚（rollback）。

从 legacy.py 整族迁出（迁移策略见 crud/__init__.py），对外接口经 crud 包显式
re-export，旧引用 `crud.rollback_project_version` 等继续可用。

回滚是高风险操作，做法和理由见文件后半部分「回滚（原地恢复）」一节开头的说明。
"""
from typing import Any

from sqlalchemy import bindparam, inspect as sa_inspect, or_, text
from sqlalchemy.orm import Session

from .. import models
from ..core.errors import ResourceInUseError
from .executions import unfinished_executions
from .legacy import get_user_name_map

# ============ 快照构建 ============
def _snapshot_api_groups(db: Session, project_id: int) -> list[dict]:
    rows = db.query(models.ApiGroup).filter(models.ApiGroup.project_id == project_id)\
        .order_by(models.ApiGroup.sort_order, models.ApiGroup.id).all()
    return [{"id": g.id, "parent_id": g.parent_id, "name": g.name, "sort_order": g.sort_order} for g in rows]


def _snapshot_case_groups(db: Session, project_id: int) -> list[dict]:
    rows = db.query(models.CaseGroup).filter(models.CaseGroup.project_id == project_id)\
        .order_by(models.CaseGroup.sort_order, models.CaseGroup.id).all()
    return [{"id": g.id, "parent_id": g.parent_id, "name": g.name, "sort_order": g.sort_order} for g in rows]


def _snapshot_apis(db: Session, project_id: int) -> list[dict]:
    apis = db.query(models.ApiDefinition).filter(models.ApiDefinition.project_id == project_id)\
        .order_by(models.ApiDefinition.sort_order, models.ApiDefinition.id).all()
    # 契约模板是接口的子资源（外键无 ON DELETE）：不进快照的话，回滚时要么被外键挡住，
    # 要么随接口一起消失，节点的模板绑定也就无处可指
    templates_by_api: dict[int, list[dict]] = {}
    api_ids = [a.id for a in apis]
    if api_ids:
        for t in db.query(models.ApiContractTemplate).filter(models.ApiContractTemplate.api_id.in_(api_ids))\
                .order_by(models.ApiContractTemplate.id).all():
            if t.api_id is None:  # 查询条件已排除；类型收窄
                continue
            templates_by_api.setdefault(t.api_id, []).append(
                {"id": t.id, "name": t.name, "field_keys": t.field_keys or []})
    result = []
    for a in apis:
        result.append({
            "id": a.id,
            "group_id": a.group_id,
            "name": a.name,
            "code": a.code,
            "category": a.category,
            "method": a.method,
            "path": a.path,
            "description": a.description,
            "request_template": a.request_template if a.request_template is not None else {},
            "headers_template": a.headers_template or {},
            "crypto_config": a.crypto_config,
            "sort_order": a.sort_order,
            "fields": [
                {
                    "key": f.key, "label": f.label, "field_type": f.field_type,
                    "required": f.required, "default_value": f.default_value,
                    "remark": f.remark, "sort_order": f.sort_order,
                } for f in (a.fields or [])
            ],
            "templates": templates_by_api.get(a.id, []),
        })
    return result


def _snapshot_cases(db: Session, project_id: int) -> list[dict]:
    cases = db.query(models.TestCase).filter(models.TestCase.project_id == project_id)\
        .order_by(models.TestCase.sort_order, models.TestCase.id).all()
    result = []
    for c in cases:
        item = {
            "id": c.id,
            "group_id": c.group_id,
            "name": c.name,
            "description": c.description,
            "dag_config": c.dag_config or {"nodes": [], "edges": []},
            "sort_order": c.sort_order,
            # 执行环境是用例属性：不进快照的话，回滚出来的用例全部「未绑定环境」，一个都跑不了
            "env_id": c.env_id,
            "node_configs": [
                {
                    "node_id": nc.node_id, "api_id": nc.api_id,
                    "post_extract": nc.post_extract or [],
                    "assertions": nc.assertions or [],
                    "wait_after_ms": nc.wait_after_ms or 0,
                    # 跨系统编排的节点级环境绑定、契约模板绑定（2026-12-08 之前回滚即丢）
                    "env_id": nc.env_id,
                    "contract_template_id": nc.contract_template_id,
                } for nc in (c.node_configs or [])
            ],
        }
        result.append(item)
    return result


def _next_project_version_no(db: Session, project_id: int) -> int:
    latest = (
        db.query(models.ProjectVersion.version_no)
        .filter(models.ProjectVersion.project_id == project_id)
        .order_by(models.ProjectVersion.version_no.desc())
        .first()
    )
    return (latest[0] + 1) if latest else 1


def build_project_snapshot(db: Session, project_id: int) -> dict:
    """构建项目完整快照（接口分组/用例分组/接口+字段/用例+节点配置），不含环境"""
    return {
        "api_groups": _snapshot_api_groups(db, project_id),
        "case_groups": _snapshot_case_groups(db, project_id),
        "apis": _snapshot_apis(db, project_id),
        "cases": _snapshot_cases(db, project_id),
    }


def create_project_version(
    db: Session,
    project_id: int,
    name: str,
    description: str | None,
    user_id: int | None = None,
) -> models.ProjectVersion:
    """手动生成项目版本快照（version_no 自增）"""
    v = models.ProjectVersion(
        project_id=project_id,
        version_no=_next_project_version_no(db, project_id),
        name=name,
        description=description,
        snapshot=build_project_snapshot(db, project_id),
        created_by=user_id,
    )
    db.add(v)
    db.commit()
    db.refresh(v)
    return v


def list_project_versions(db: Session, project_id: int) -> list[models.ProjectVersion]:
    return (
        db.query(models.ProjectVersion)
        .filter(models.ProjectVersion.project_id == project_id)
        .order_by(models.ProjectVersion.version_no.desc())
        .all()
    )


def get_project_version(db: Session, version_id: int) -> models.ProjectVersion | None:
    return db.query(models.ProjectVersion).filter(models.ProjectVersion.id == version_id).first()


def fill_version_audit_names(db: Session, versions: list) -> None:
    """批量给 ProjectVersion 填充 created_by_name"""
    if not versions:
        return
    ids = {v.created_by for v in versions if v.created_by is not None}
    name_map = get_user_name_map(db, ids)
    for v in versions:
        v.created_by_name = name_map.get(v.created_by)


# ============ 版本对比 ============
# 值是「字典列表」的字段：列表元素按键的同一条规则再对比一层
_NESTED_DICT_LIST_KEYS = ("node_configs", "fields", "templates")


def _comparable(base: dict, target: dict) -> tuple[dict, dict]:
    """两个快照条目里参与对比的内容：两侧都有的键才算（id 不稳定，剔除）。

    快照格式会演进——用例的 env_id、节点的 env_id / contract_template_id、接口的 templates
    都是后来加进快照的。升级前打的版本里没有这些键，那是「当时没记录」，不是「内容不同」。
    不剔除的话，升级后拿旧版本和新版本对比，每个用例、每个接口都会被标成「已修改」。
    两侧都有的键照常逐值比较（新格式版本之间的绑定变化不会因此漏报）。"""
    keys = (base.keys() & target.keys()) - {"id"}
    b_cmp, t_cmp = {}, {}
    for k in keys:
        b_v, t_v = base[k], target[k]
        if k in _NESTED_DICT_LIST_KEYS and isinstance(b_v, list) and isinstance(t_v, list) \
                and len(b_v) == len(t_v):
            pairs = [_comparable(b_item, t_item) if isinstance(b_item, dict) and isinstance(t_item, dict)
                     else (b_item, t_item)
                     for b_item, t_item in zip(b_v, t_v)]
            b_cmp[k], t_cmp[k] = [p[0] for p in pairs], [p[1] for p in pairs]
        else:
            b_cmp[k], t_cmp[k] = b_v, t_v
    return b_cmp, t_cmp


def _diff_collection(base: list[dict], target: list[dict], key: str) -> dict:
    """对比两组快照列表，返回 added/removed/modified。
    匹配键：apis 用 code，cases/groups 用 name。modified 项附带字段级 diff。"""
    base_map = {item[key]: item for item in base}
    target_map = {item[key]: item for item in target}
    added = []
    removed = []
    modified = []
    for k, t in target_map.items():
        if k not in base_map:
            added.append({"key": k, "target": t})
        else:
            b_cmp, t_cmp = _comparable(base_map[k], t)
            if b_cmp != t_cmp:
                modified.append({"key": k, "base": base_map[k], "target": t})
    for k, b in base_map.items():
        if k not in target_map:
            removed.append({"key": k, "base": b})
    return {"added": added, "removed": removed, "modified": modified}


def diff_project_versions(base: models.ProjectVersion, target: models.ProjectVersion) -> dict:
    """对比两个项目版本快照，返回各类资源的 added/removed/modified"""
    b = base.snapshot or {}
    t = target.snapshot or {}
    return {
        "api_groups": _diff_collection(b.get("api_groups", []), t.get("api_groups", []), "name"),
        "case_groups": _diff_collection(b.get("case_groups", []), t.get("case_groups", []), "name"),
        "apis": _diff_collection(b.get("apis", []), t.get("apis", []), "code"),
        "cases": _diff_collection(b.get("cases", []), t.get("cases", []), "name"),
    }


# ============ 回滚（原地恢复） ============
# 回滚把项目的接口、用例、分组恢复成某个版本快照里的样子。做法是原地恢复：还在的行就地改回去，
# id 不变；快照里没有的才删，快照里有而现在没有的才建。挂在接口 / 用例上的东西（数据集、定时任务、
# 方案成员、跨项目绑定、执行记录、别的项目用例的节点）因此不用再「删了重建、按名字重挂」。
# 此前是「删光重建、id 全换」：画布里记的接口 id 回滚后失效，被别的项目引用的接口删不掉所以
# 整个项目不让回滚，执行记录只能按用例名重挂——改过名的用例历史被删（审计 DATA-12、13、14）。
# 「回滚前自动快照」和恢复在同一笔事务里：中途失败就一起撤销，不留半截。
_HELD_CODE = "__rollback_{}__"      # 改回原编码之前先挪到的临时编码（编码全局唯一，直接改可能和别的行撞）


def _listed(names, limit: int = 5) -> str:
    names = sorted(set(names))
    return "、".join(names[:limit]) + (" 等" if len(names) > limit else "")


def _pair_up(items: list[dict], rows: list, row_key, item_key) -> tuple[dict[int, Any], list]:
    """快照里的条目 ↔ 现在的行。先按 id 配对（同一行就是同一个东西，哪怕改过名 / 编码），
    配不上的再按业务键配（接口的编码、用例的名字、模板的名字、节点的 node_id）——改动前的回滚
    会换 id，老快照里记的 id 和现在的行对不上，只能靠业务键认。
    返回 {快照条目的下标: 行} 和没有人认领的行（快照里没有的，回滚要删）"""
    by_id = {row.id: row for row in rows}
    pairs: dict[int, Any] = {}
    claimed: set[int] = set()
    for index, item in enumerate(items):
        row = by_id.get(item.get("id"))
        if row is not None and row.id not in claimed:
            pairs[index] = row
            claimed.add(row.id)
    for index, item in enumerate(items):
        if index in pairs:
            continue
        wanted = item_key(item)
        for row in rows:
            if row.id not in claimed and row_key(row) == wanted:
                pairs[index] = row
                claimed.add(row.id)
                break
    return pairs, [row for row in rows if row.id not in claimed]


def _depth_in_snapshot(item: dict, by_id: dict) -> int:
    """分组在快照里的层级（顶层 0）。存量数据里可能有环：见过的不再往上数"""
    depth, seen = 0, set()
    parent = item.get("parent_id")
    while parent is not None and parent in by_id and parent not in seen:
        seen.add(parent)
        depth += 1
        parent = by_id[parent].get("parent_id")
    return depth


def _restore_groups(db: Session, model, project_id, items: list[dict], pairs: dict) -> dict:
    """分组就地恢复，返回 {快照里的分组 id: 现在的行 id}。上级在快照里的 id 用这个映射换算；
    上级不在快照里的落到顶层。按层级从浅到深处理，上级先落定"""
    by_id = {item["id"]: item for item in items if item.get("id") is not None}
    mapping: dict = {}
    order = sorted(range(len(items)), key=lambda i: (_depth_in_snapshot(items[i], by_id), i))
    for index in order:
        item = items[index]
        row = pairs.get(index)
        if row is None:
            row = model(project_id=project_id)
            db.add(row)
        row.name = item["name"]
        row.sort_order = item.get("sort_order", 0)
        row.parent_id = mapping.get(item.get("parent_id"))
        db.flush()                                   # 下一层要引用它的 id
        if item.get("id") is not None:
            mapping[item["id"]] = row.id
    return mapping


def _drop_groups(db: Session, model, rows: list) -> None:
    """快照里没有的分组：先拆掉父子关系再删（和删除项目里的写法一致）"""
    ids = [row.id for row in rows]
    if not ids:
        return
    db.query(model).filter(model.id.in_(ids)).update({model.parent_id: None}, synchronize_session=False)
    db.query(model).filter(model.id.in_(ids)).delete(synchronize_session=False)


def _restore_fields(db: Session, api_row, items: list[dict]) -> None:
    current = db.query(models.ApiField).filter_by(api_id=api_row.id).all()
    pairs, extra = _pair_up(items, current, lambda f: f.key, lambda i: i["key"])
    for index, item in enumerate(items):
        field = pairs.get(index)
        if field is None:
            field = models.ApiField(api_id=api_row.id, key=item["key"])
            db.add(field)
        field.label = item.get("label")
        field.field_type = item.get("field_type", "string")
        field.required = item.get("required", False)
        field.default_value = item.get("default_value")
        field.remark = item.get("remark")
        field.sort_order = item.get("sort_order", 0)
    for field in extra:
        db.delete(field)


def _restore_templates(db: Session, api_row, items: list[dict], pairs: dict) -> dict:
    """契约模板就地恢复，返回 {快照里的模板 id: 现在的行 id}"""
    mapping: dict = {}
    for index, item in enumerate(items):
        template = pairs.get(index)
        if template is None:
            template = models.ApiContractTemplate(api_id=api_row.id, name=item["name"])
            db.add(template)
            db.flush()
        template.field_keys = item.get("field_keys") or []
        template.name = item["name"]              # 快照之后改过名的：名字也改回去
        if item.get("id") is not None:
            mapping[item["id"]] = template.id
    return mapping


def _restore_apis(db: Session, project_id, items: list[dict], pairs: dict, template_pairs: dict,
                  group_map: dict, user_id) -> tuple[dict, dict, list, list]:
    """接口就地恢复（字段、契约模板跟着各自恢复）。
    返回 (接口 id 映射, 模板 id 映射, 快照里没有的契约模板, 改回原编码之前挪到临时编码上的 [(行, 编码)])"""
    api_map: dict = {}
    template_map: dict = {}
    spare_templates: list = []
    recodes: list = []
    # 先把「编码要改回去」的行都挪到临时编码上，再去建新的接口：新接口的编码此刻可能正被其中
    # 某一行占着（版本之后删了 a、把 b 改名叫 a——回滚要重建 a、把 b 改回 b，谁先谁后不能看运气）
    for index, item in enumerate(items):
        row = pairs.get(index)
        if row is not None and row.code != item["code"]:
            row.code = _HELD_CODE.format(row.id)
            recodes.append((row, item["code"]))
    db.flush()

    for index, item in enumerate(items):
        row = pairs.get(index)
        if row is None:
            row = models.ApiDefinition(project_id=project_id, code=item["code"], created_by=user_id)
            db.add(row)
        row.updated_by = user_id
        row.group_id = group_map.get(item.get("group_id"))
        row.name = item["name"]
        row.category = item.get("category")
        row.method = item.get("method", "POST")
        row.path = item["path"]
        row.description = item.get("description")
        row.request_template = item.get("request_template", {})
        row.headers_template = item.get("headers_template", {})
        row.crypto_config = item.get("crypto_config")
        row.sort_order = item.get("sort_order", 0)
        db.flush()                        # 字段、契约模板靠外键挂在这个接口上，先要有这一行
        if item.get("id") is not None:
            api_map[item["id"]] = row.id
        _restore_fields(db, row, item.get("fields") or [])
        known, spare = template_pairs.get(row.id, ({}, []))
        template_map.update(_restore_templates(db, row, item.get("templates") or [], known))
        spare_templates += spare
    return api_map, template_map, spare_templates, recodes


def _drop_apis(db: Session, project_id, spare_apis: list, spare_templates: list, recodes: list) -> None:
    """快照里没有的接口 / 契约模板删掉，再把临时编码改回原编码。
    可能还有节点绑着它们——本项目的用例已经按快照改写过了，剩下的是随后要删的用例的节点
    （包括绑着「要删的接口」名下模板的）：先解开，外键才放行。只动本项目用例的节点：
    别的项目的节点绑着的情况在开始之前就拒绝了；检查过了之后对方才绑上的，留给外键去挡
    （整笔撤销），不能悄悄把对方的节点解绑了再回「成功」"""
    api_ids = [row.id for row in spare_apis]
    gone_templates = []
    if api_ids:
        gone_templates.append(models.ApiContractTemplate.api_id.in_(api_ids))
    if spare_templates:
        gone_templates.append(models.ApiContractTemplate.id.in_([row.id for row in spare_templates]))
    unbind = []
    if api_ids:
        unbind.append((models.CaseNodeConfig.api_id, api_ids))
    if gone_templates:
        template_ids = [i for (i,) in db.query(models.ApiContractTemplate.id)
                        .filter(or_(*gone_templates)).all()]
        unbind.append((models.CaseNodeConfig.contract_template_id, template_ids))
    if unbind:
        own_cases = db.query(models.TestCase.id).filter(models.TestCase.project_id == project_id)
        for column, ids in unbind:
            db.query(models.CaseNodeConfig).filter(models.CaseNodeConfig.case_id.in_(own_cases),
                                                   column.in_(ids)) \
                .update({column: None}, synchronize_session=False)
    if gone_templates:
        db.query(models.ApiContractTemplate).filter(or_(*gone_templates)).delete(synchronize_session=False)
    if api_ids:
        db.query(models.ApiField).filter(models.ApiField.api_id.in_(api_ids)).delete(synchronize_session=False)
        db.query(models.ApiDefinition).filter(models.ApiDefinition.id.in_(api_ids)).delete(synchronize_session=False)
    for row, code in recodes:
        row.code = code


def _resolved(old_id, mapping: dict, foreign_ids: set):
    """快照里节点绑的接口 / 契约模板在回滚之后是哪一行：本项目的按映射换算，别的项目的原样保留
    （对方的东西不被重建，id 不变），已经不存在的当没绑"""
    if old_id is None:
        return None
    if old_id in mapping:
        return mapping[old_id]
    return old_id if old_id in foreign_ids else None


def _canvas_follows_the_apis(dag: Any, api_map: dict, foreign_ids: set, api_meta: dict) -> Any:
    """画布节点上记的接口 id 跟着指向恢复后的接口（此前回滚后全部失效：运行时按节点配置取接口，
    不受影响；编排页按画布里的 id 找接口，对不上）。接口名 / 方法 / 路径是显示用的副本，
    按恢复后的接口刷新。api_meta：接口 id → {label, api_method, api_path}"""
    if not isinstance(dag, dict):
        return {"nodes": [], "edges": []}
    stored_nodes = dag.get("nodes")
    if not isinstance(stored_nodes, list):
        return dag                  # 不是前端写出来的形状：原样留着，不去猜怎么改
    nodes = []
    for node in stored_nodes:
        data = node.get("data") if isinstance(node, dict) else None
        if isinstance(data, dict) and data.get("api_id") is not None:
            new_id = _resolved(data["api_id"], api_map, foreign_ids)
            meta = api_meta.get(new_id) or {}
            node = {**node, "data": {**data, "api_id": new_id, **meta}}
            if meta:
                node["label"] = meta["label"]
        nodes.append(node)
    return {**dag, "nodes": nodes}


def _restore_nodes(db: Session, case_row, items: list[dict], api_map: dict, foreign_ids: set,
                   template_map: dict, foreign_template_ids: set, existing_envs: set) -> None:
    """用例的节点配置就地恢复（按 node_id 对上）。快照里没有的节点删掉"""
    current = db.query(models.CaseNodeConfig).filter_by(case_id=case_row.id).all()
    pairs, extra = _pair_up(items, current, lambda n: n.node_id, lambda i: i["node_id"])
    for index, cfg in enumerate(items):
        node = pairs.get(index)
        if node is None:
            node = models.CaseNodeConfig(case_id=case_row.id, node_id=cfg["node_id"])
            db.add(node)
        node.api_id = _resolved(cfg.get("api_id"), api_map, foreign_ids)
        node.post_extract = cfg.get("post_extract") or []
        node.assertions = cfg.get("assertions") or []
        node.wait_after_ms = cfg.get("wait_after_ms", 0) or 0
        # 回滚期间环境可能已被删除：快照里的环境 id 只在仍然存在时才恢复绑定
        node.env_id = cfg.get("env_id") if cfg.get("env_id") in existing_envs else None
        # 跨系统节点绑的对方模板和对方接口一样原样保留（此前一律被清成未绑定）
        node.contract_template_id = _resolved(cfg.get("contract_template_id"), template_map, foreign_template_ids)
    for node in extra:
        db.delete(node)


def _restore_cases(db: Session, project_id, items: list[dict], pairs: dict, group_map: dict, api_map: dict,
                   template_map: dict, foreign_ids: set, foreign_template_ids: set, api_meta: dict,
                   user_id) -> None:
    existing_envs = {e_id for (e_id,) in db.query(models.Environment.id).all()}
    for index, item in enumerate(items):
        row = pairs.get(index)
        if row is None:
            row = models.TestCase(project_id=project_id, created_by=user_id)
            db.add(row)
        row.updated_by = user_id
        row.group_id = group_map.get(item.get("group_id"))
        row.name = item["name"]
        row.description = item.get("description")
        row.sort_order = item.get("sort_order", 0)
        row.env_id = item.get("env_id") if item.get("env_id") in existing_envs else None
        dag = item.get("dag_config")
        row.dag_config = _canvas_follows_the_apis(
            dag if dag is not None else {"nodes": [], "edges": []}, api_map, foreign_ids, api_meta)
        db.flush()                        # 节点配置靠外键挂在这个用例上，先要有这一行
        _restore_nodes(db, row, item.get("node_configs") or [], api_map, foreign_ids, template_map,
                       foreign_template_ids, existing_envs)
    db.flush()


def _remove_cases(db: Session, rows: list) -> int:
    """快照里没有的用例（版本之后才加的）：连同它的数据集、定时任务、方案成员、执行记录一起删，
    范围和用户手动删用例一致。返回删掉的定时任务数（调度器里的 job 要跟着清，调用方据此决定
    要不要重载调度器）"""
    case_ids = [row.id for row in rows]
    if not case_ids:
        return 0
    dataset_ids = [i for (i,) in db.query(models.DataSet.id)
                   .filter(models.DataSet.case_id.in_(case_ids)).all()]
    if dataset_ids:
        db.query(models.DataSetRow).filter(models.DataSetRow.dataset_id.in_(dataset_ids)) \
            .delete(synchronize_session=False)
        db.query(models.DataSet).filter(models.DataSet.id.in_(dataset_ids)).delete(synchronize_session=False)
    removed_schedules = db.query(models.TestSchedule).filter(models.TestSchedule.case_id.in_(case_ids)) \
        .delete(synchronize_session=False)
    for model in (models.ExecutionPlanItem, models.CaseGroupOverride, models.CaseProjectEnv,
                  models.CaseNodeConfig):
        db.query(model).filter(model.case_id.in_(case_ids)).delete(synchronize_session=False)
    execution_ids = [i for (i,) in db.query(models.ExecutionRecord.id)
                     .filter(models.ExecutionRecord.case_id.in_(case_ids)).all()]
    if execution_ids:
        step_ids = [i for (i,) in db.query(models.StepRecord.id)
                    .filter(models.StepRecord.execution_id.in_(execution_ids)).all()]
        if step_ids:
            db.query(models.AssertionRecord).filter(models.AssertionRecord.step_id.in_(step_ids)) \
                .delete(synchronize_session=False)
        db.query(models.StepRecord).filter(models.StepRecord.execution_id.in_(execution_ids)) \
            .delete(synchronize_session=False)
        db.query(models.ExecutionRecord).filter(models.ExecutionRecord.id.in_(execution_ids)) \
            .delete(synchronize_session=False)
    # suite_members 遗留死表（旧「套件」功能残留，无 ORM 模型 / 无代码引用）：两个外键都指向用例，
    # 不清行会挡住用例删除。它只存在于走过旧迁移的存量库里；按当前模型新建的库（全新部署走
    # create_all）没有这张表，无条件执行会报「表不存在」。用会话自己的连接去查：另开连接会
    # 打断当前事务
    if sa_inspect(db.connection()).has_table("suite_members"):
        db.execute(
            text("DELETE FROM suite_members WHERE suite_case_id IN :ids OR member_case_id IN :ids")
            .bindparams(bindparam("ids", expanding=True)),
            {"ids": case_ids},
        )
    db.flush()                # 会话里等着删的节点配置先落下去，再用批量语句删用例
    db.expire_all()           # 这些行马上要被删掉：会话里别留着它们的旧状态
    db.query(models.TestCase).filter(models.TestCase.id.in_(case_ids)).delete(synchronize_session=False)
    return removed_schedules


def _bound_from_other_projects(db: Session, project_id, api_ids, template_ids) -> tuple[set, set, set]:
    """别的项目的用例节点绑了本项目的哪些接口 / 契约模板，以及是哪些用例（跨系统编排）"""
    conditions = []
    if api_ids:
        conditions.append(models.CaseNodeConfig.api_id.in_(api_ids))
    if template_ids:
        conditions.append(models.CaseNodeConfig.contract_template_id.in_(template_ids))
    if not conditions:
        return set(), set(), set()
    rows = (db.query(models.CaseNodeConfig.api_id, models.CaseNodeConfig.contract_template_id, models.TestCase.name)
            .join(models.TestCase, models.TestCase.id == models.CaseNodeConfig.case_id)
            .filter(models.TestCase.project_id != project_id, or_(*conditions)).all())
    return ({a for a, _t, _n in rows if a is not None}, {t for _a, t, _n in rows if t is not None},
            {n for _a, _t, n in rows})


def _check_other_projects_bindings(db: Session, project, spare_apis: list, spare_templates: list,
                                   current_apis: list, current_templates: list) -> tuple[set, set]:
    """别的项目的用例绑着本项目的接口 / 模板：它们还在这个版本里的，原地恢复、id 不变，对方的绑定
    不受影响（此前不管在不在都整笔拒绝）；不在这个版本里、回滚要删掉的，仍然拒绝——删掉之后
    对方的节点就无处可指。返回被绑着的接口 id、契约模板 id（都是留得下来的）"""
    spare_api_ids = {row.id for row in spare_apis}
    gone_template_ids = {t.id for t in spare_templates} | {t.id for t in current_templates
                                                          if t.api_id in spare_api_ids}
    bound_apis, bound_templates, names = _bound_from_other_projects(
        db, project.id, [row.id for row in current_apis], [t.id for t in current_templates])
    lost_apis = [row for row in spare_apis if row.id in bound_apis]
    lost_templates = [t for t in current_templates if t.id in bound_templates and t.id in gone_template_ids]
    if lost_apis or lost_templates:
        what = []
        if lost_apis:
            what.append(f"接口「{_listed(row.name or row.code for row in lost_apis)}」")
        if lost_templates:
            what.append(f"契约模板「{_listed(t.name for t in lost_templates)}」")
        raise ResourceInUseError(
            f"项目「{project.name}」的{'、'.join(what)}不在要回滚到的版本里，而别的项目的用例"
            f"（{_listed(names)}）正绑着它们：回滚会删掉它们，那些用例的节点会随之失效")
    return bound_apis, bound_templates


def _check_no_execution_is_unfinished(db: Session, project, cases: list) -> None:
    """回滚会改动这些用例：还有执行没结束（排队中 / 执行中）就拒绝，口径和删除拦截一致"""
    going = unfinished_executions(db, case_ids=[row.id for row in cases])
    if not going:
        return
    running = {record.case_id for record in going}
    names = [row.name for row in cases if row.id in running]
    raise ResourceInUseError(
        f"项目「{project.name}」里正有 {len(going)} 条执行还没结束（{_listed(names)}）：回滚会改动这些用例。"
        "请等执行结束，或到执行记录中手动终止后再回滚")


def _check_codes_are_free(db: Session, project, snap_apis: list[dict], pairs: dict) -> None:
    """接口编码全局唯一：快照里的编码在别的项目里已经被占用，恢复不出这个接口。
    开始之前就说清楚（此前是重建时撞唯一约束，回 500）"""
    wanted = [item for index, item in enumerate(snap_apis)
              if pairs.get(index) is None or pairs[index].code != item["code"]]
    if not wanted:
        return
    taken = {code for (code,) in db.query(models.ApiDefinition.code)
             .filter(models.ApiDefinition.code.in_([item["code"] for item in wanted]),
                     models.ApiDefinition.project_id != project.id).all()}
    if taken:
        raise ResourceInUseError(
            f"接口编码「{_listed(taken)}」在别的项目里已经被占用，恢复不出这个版本里的接口"
            f"（{_listed(item['name'] for item in wanted if item['code'] in taken)}）")


def rollback_project_version(
    db: Session,
    project: models.Project,
    version: models.ProjectVersion,
    user_id: int | None = None,
) -> dict:
    """把项目的接口、用例、分组恢复成这个版本快照里的样子（原地恢复，见本节开头的说明）。
    回滚前自动打一个「回滚前自动快照」留痕，和恢复在同一笔事务里。

    开始之前先拒绝三种会伤到别人的情况，什么都不动：别的项目的用例绑着这个版本里没有的接口 / 模板、
    本项目还有执行没结束、快照里的接口编码被别的项目占用。
    返回 {apis, cases, removed_apis, removed_cases, removed_schedules, shared_apis, shared_templates}：
    恢复了多少、移除了多少，其中几个接口 / 模板被别的项目的用例绑着（removed_schedules 供路由
    决定要不要重载调度器）"""
    snap = version.snapshot or {}
    snap_api_groups = snap.get("api_groups") or []
    snap_case_groups = snap.get("case_groups") or []
    snap_apis = snap.get("apis") or []
    snap_cases = snap.get("cases") or []

    current_api_groups = db.query(models.ApiGroup).filter(models.ApiGroup.project_id == project.id).all()
    current_case_groups = db.query(models.CaseGroup).filter(models.CaseGroup.project_id == project.id).all()
    current_apis = db.query(models.ApiDefinition).filter(models.ApiDefinition.project_id == project.id).all()
    current_cases = db.query(models.TestCase).filter(models.TestCase.project_id == project.id).all()
    templates_of = {
        api.id: db.query(models.ApiContractTemplate).filter(models.ApiContractTemplate.api_id == api.id).all()
        for api in current_apis}
    current_templates = [t for templates in templates_of.values() for t in templates]

    api_pairs, spare_apis = _pair_up(snap_apis, current_apis, lambda a: a.code, lambda i: i["code"])
    template_pairs = {
        api.id: _pair_up(snap_apis[index].get("templates") or [], templates_of[api.id],
                         lambda t: t.name, lambda i: i["name"])
        for index, api in api_pairs.items()}
    spare_templates = [t for _known, spare in template_pairs.values() for t in spare]
    case_pairs, spare_cases = _pair_up(snap_cases, current_cases, lambda c: c.name, lambda i: i["name"])

    bound_apis, bound_templates = _check_other_projects_bindings(
        db, project, spare_apis, spare_templates, current_apis, current_templates)
    _check_no_execution_is_unfinished(db, project, current_cases)
    _check_codes_are_free(db, project, snap_apis, api_pairs)

    # 1. 回滚前留痕：和恢复同一笔事务，中途失败一起撤销
    db.add(models.ProjectVersion(
        project_id=project.id,
        version_no=_next_project_version_no(db, project.id),
        name=f"回滚前自动快照 v{version.version_no}",
        description=f"回滚到 v{version.version_no} 前的自动留痕",
        snapshot=build_project_snapshot(db, project.id),
        created_by=user_id,
    ))

    # 2. 分组（先于接口和用例：它们的分组要指向恢复后的分组）
    pairs, spare_api_groups = _pair_up(snap_api_groups, current_api_groups,
                                       lambda g: g.name, lambda i: i["name"])
    api_group_map = _restore_groups(db, models.ApiGroup, project.id, snap_api_groups, pairs)
    pairs, spare_case_groups = _pair_up(snap_case_groups, current_case_groups,
                                        lambda g: g.name, lambda i: i["name"])
    case_group_map = _restore_groups(db, models.CaseGroup, project.id, snap_case_groups, pairs)

    # 3. 接口（字段、契约模板跟着恢复）
    api_map, template_map, spare_templates, recodes = _restore_apis(
        db, project.id, snap_apis, api_pairs, template_pairs, api_group_map, user_id)

    # 跨系统节点引用的是别的项目的接口：回滚不重建对方接口，id 不变、原样保留；对方接口已经删了的当没绑
    referenced = {cfg.get("api_id") for item in snap_cases for cfg in item.get("node_configs") or []}
    for item in snap_cases:
        dag = item.get("dag_config")
        for node in (dag.get("nodes") or []) if isinstance(dag, dict) else []:
            if isinstance(node, dict) and isinstance(node.get("data"), dict):
                referenced.add(node["data"].get("api_id"))
    referenced.discard(None)
    outside = referenced - set(api_map)
    foreign_rows = (db.query(models.ApiDefinition)
                    .filter(models.ApiDefinition.id.in_(outside),
                            models.ApiDefinition.project_id != project.id).all()) if outside else []
    foreign_ids = {row.id for row in foreign_rows}
    # 画布节点上接口名 / 方法 / 路径的显示副本按恢复后的接口刷新
    api_meta = {api_map[item["id"]]: {"label": item["name"], "api_method": item.get("method", "POST"),
                                      "api_path": item["path"]}
                for item in snap_apis if item.get("id") is not None}
    api_meta.update({row.id: {"label": row.name, "api_method": row.method, "api_path": row.path}
                     for row in foreign_rows})
    # 跨系统节点绑的对方模板同理：对方的模板不被重建，还在的就原样保留
    referenced_templates = {cfg.get("contract_template_id") for item in snap_cases
                            for cfg in item.get("node_configs") or []} - {None}
    outside_templates = referenced_templates - set(template_map) - {t.id for t in current_templates}
    foreign_template_ids = (
        {i for (i,) in db.query(models.ApiContractTemplate.id)
         .filter(models.ApiContractTemplate.id.in_(outside_templates)).all()}) if outside_templates else set()

    # 4. 用例（节点配置跟着恢复）
    _restore_cases(db, project.id, snap_cases, case_pairs, case_group_map, api_map, template_map,
                   foreign_ids, foreign_template_ids, api_meta, user_id)

    # 5. 快照里没有的删掉：先接口（用例的节点已经不再绑着它们），再用例，最后空出来的分组
    _drop_apis(db, project.id, spare_apis, spare_templates, recodes)
    removed_schedules = _remove_cases(db, spare_cases)
    _drop_groups(db, models.ApiGroup, spare_api_groups)
    _drop_groups(db, models.CaseGroup, spare_case_groups)

    db.commit()
    return {"apis": len(snap_apis), "cases": len(snap_cases),
            "removed_apis": len(spare_apis), "removed_cases": len(spare_cases),
            "removed_schedules": removed_schedules,
            "shared_apis": len(bound_apis), "shared_templates": len(bound_templates)}


def delete_project_version(db: Session, version: models.ProjectVersion):
    db.delete(version)
    db.commit()
