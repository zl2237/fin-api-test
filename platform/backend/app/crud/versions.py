"""项目版本域：快照（snapshot）/ 对比（diff）/ 回滚（rollback）。

从 legacy.py 整族迁出（迁移策略见 crud/__init__.py）——回滚是高风险机制
（删当前全部接口/用例/分组后按快照重建，执行记录分离再重关联），独立成域
后本文件内自洽可读，可在此用假 Session 补测试。对外接口经 crud 包显式
re-export，旧引用 `crud.rollback_project_version` 等继续可用。
"""
from sqlalchemy import bindparam, inspect as sa_inspect, or_, text
from sqlalchemy.orm import Session

from .. import models
from ..core.errors import ResourceInUseError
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


# ============ 回滚（高风险：删当前全部接口/用例/分组后按快照重建） ============
def _referring_case_names(db: Session, project_id: int) -> list[str]:
    """其它项目的用例里，节点引用了本项目接口或契约模板的用例名（跨系统编排）。"""
    api_ids = [i for (i,) in db.query(models.ApiDefinition.id)
               .filter(models.ApiDefinition.project_id == project_id).all()]
    if not api_ids:
        return []
    refs = [models.CaseNodeConfig.api_id.in_(api_ids)]
    template_ids = [i for (i,) in db.query(models.ApiContractTemplate.id)
                    .filter(models.ApiContractTemplate.api_id.in_(api_ids)).all()]
    if template_ids:
        refs.append(models.CaseNodeConfig.contract_template_id.in_(template_ids))
    rows = db.query(models.TestCase.name).join(
        models.CaseNodeConfig, models.CaseNodeConfig.case_id == models.TestCase.id,
    ).filter(models.TestCase.project_id != project_id, or_(*refs)).distinct().all()
    return sorted({n for (n,) in rows})


def rollback_project_version(
    db: Session,
    project: models.Project,
    version: models.ProjectVersion,
    user_id: int | None = None,
) -> None:
    """硬回滚项目到指定版本：删当前所有接口/用例/分组，用快照重建。
    回滚前会自动打一个"回滚前快照"留痕，确保可恢复。

    本项目的接口被其它项目的用例节点引用（跨系统编排）时整笔拒绝（ResourceInUseError）：
    回滚要删掉全部接口再重建（id 换新），被引用的接口删不掉，对方节点的引用也无处可指。
    检查放在打「回滚前快照」之前——否则每次被拒都多出一个版本。"""
    foreign = _referring_case_names(db, project.id)
    if foreign:
        raise ResourceInUseError(
            f"项目「{project.name}」的接口被其它项目的用例引用（{'、'.join(foreign[:5])}），无法回滚："
            "回滚会删除并重建本项目的全部接口，这些用例的节点会随之失效")

    # 1. 回滚前留痕
    create_project_version(
        db, project.id,
        name=f"回滚前自动快照 v{version.version_no}",
        description=f"回滚到 v{version.version_no} 前的自动留痕",
        user_id=user_id,
    )

    snap = version.snapshot or {}

    # 2. 分离执行记录（不删除，回滚后重新关联到新用例）+ 删除其他数据
    # 执行记录含 steps/assertions 子表，直接删除会导致回滚后历史执行记录丢失，
    # 改为：先分离（case_id 置空），重建用例后再重新关联。
    # 归属对齐一律按「用例名」：回滚重建用例会换 id（且可能已被上一轮回滚换过），
    # id 在快照与当前状态之间没有稳定对应；名字是项目内稳定标识（2026-10-29 修复：
    # 旧实现按 id join，首次回滚成功后当前 id 全部换新，二次回滚起数据集被丢弃→1452）
    cur_cases = db.query(models.TestCase).filter(models.TestCase.project_id == project.id).all()
    case_ids = [c.id for c in cur_cases]
    # 键类型放宽到 int | None：execution_records.case_id 可空，.get(None) 返回 None 由下游跳过
    case_name_by_id: dict[int | None, str] = {c.id: c.name for c in cur_cases}
    exec_case_map: dict = {}  # exec_id → 当前归属用例名
    # 定时任务/数据集快照缓存（case_ids 为空的项目也需要初始化，供重建阶段引用）
    sched_rows: list[dict] = []
    ds_snap: list[dict] = []
    ds_rows_map: dict = {}
    plan_item_rows: list[dict] = []
    if case_ids:
        # 定时任务/数据集同为 NOT NULL 外键引用用例：整行收集后删除，重建用例后
        # 按归属用例名恢复（配置与数据资产不丢；数据集按原 id 重建，绑定无需转换）
        sched_rows = [
            {"case_name": case_name_by_id.get(s.case_id), "env_id": s.env_id,
             "schedule_type": s.schedule_type,
             "interval_minutes": s.interval_minutes, "daily_time": s.daily_time,
             "enabled": s.enabled, "created_by": s.created_by}
            for s in db.query(models.TestSchedule)
            .filter(models.TestSchedule.case_id.in_(case_ids)).all()
        ]
        db.query(models.TestSchedule).filter(models.TestSchedule.case_id.in_(case_ids))\
            .delete(synchronize_session=False)
        ds_ids = [row[0] for row in db.query(models.DataSet.id)
                  .filter(models.DataSet.case_id.in_(case_ids)).all()]
        if ds_ids:
            for r in db.query(models.DataSetRow).filter(models.DataSetRow.dataset_id.in_(ds_ids))\
                    .order_by(models.DataSetRow.dataset_id, models.DataSetRow.row_index).all():
                ds_rows_map.setdefault(r.dataset_id, []).append(
                    {"row_index": r.row_index, "data": r.data})
            ds_snap = [
                {"id": d.id, "case_name": case_name_by_id.get(d.case_id), "name": d.name,
                 "description": d.description, "bound": bool(d.bound),
                 "project_id": d.project_id}
                for d in db.query(models.DataSet).filter(models.DataSet.id.in_(ds_ids)).all()
            ]
            # 绑定是数据集自身 bound 标志（2026-11-12 B3 定案），随数据集行快照走，
            # 无 test_cases.dataset_id 外键引用需要先行解绑
            db.query(models.DataSetRow).filter(models.DataSetRow.dataset_id.in_(ds_ids))\
                .delete(synchronize_session=False)
            db.query(models.DataSet).filter(models.DataSet.id.in_(ds_ids))\
                .delete(synchronize_session=False)
        execs = db.query(models.ExecutionRecord).filter(models.ExecutionRecord.case_id.in_(case_ids)).all()
        for e in execs:
            exec_case_map[e.id] = case_name_by_id.get(e.case_id)
        # 分离执行记录，避免删除用例时外键约束冲突
        db.query(models.ExecutionRecord).filter(models.ExecutionRecord.case_id.in_(case_ids)).update(
            {models.ExecutionRecord.case_id: None}, synchronize_session=False
        )
        # CaseNodeConfig 属于用例配置，需随用例一起从快照重建
        db.query(models.CaseNodeConfig).filter(models.CaseNodeConfig.case_id.in_(case_ids)).delete(synchronize_session=False)
        # 方案成员（execution_plan_items.case_id 外键指向用例，DB 为 CASCADE）：
        # 整行收集后删除，重建用例后按归属用例名恢复——否则级联静默清空执行方案成员
        plan_item_rows = [
            {"plan_id": p.plan_id, "case_name": case_name_by_id.get(p.case_id),
             "dataset_ids": p.dataset_ids,
             "run_count": p.run_count, "sort_order": p.sort_order}
            for p in db.query(models.ExecutionPlanItem)
            .filter(models.ExecutionPlanItem.case_id.in_(case_ids)).all()
        ]
        db.query(models.ExecutionPlanItem).filter(models.ExecutionPlanItem.case_id.in_(case_ids))\
            .delete(synchronize_session=False)
        # suite_members 遗留死表（旧「套件」功能残留，无 ORM 模型/无代码引用）：
        # 两个外键均 RESTRICT 指向用例，不清行会挡住用例删除（1451）。
        # 它只存在于走过旧迁移的存量库里；按当前模型新建的库（全新部署走 create_all）
        # 没有这张表，无条件执行会报「表不存在」，整个回滚失败——先判断表在不在。
        # 用会话自己的连接去查：另开连接既多占一个连接池名额，也会打断当前事务
        if sa_inspect(db.connection()).has_table("suite_members"):
            db.execute(
                text("DELETE FROM suite_members WHERE suite_case_id IN :ids OR member_case_id IN :ids")
                .bindparams(bindparam("ids", expanding=True)),
                {"ids": case_ids},
            )

    api_ids = [a.id for a in db.query(models.ApiDefinition).filter(models.ApiDefinition.project_id == project.id).all()]
    # 旧模板 id → 新模板 id（重建节点配置时转换 contract_template_id）
    template_id_map: dict = {}
    if api_ids:
        # 契约模板是接口的子资源，随接口一起删、一起按快照重建。它的外键没有 ON DELETE：
        # 不先删，下面删接口时会撞外键约束——项目里有任何一个契约模板，回滚就整体失败。
        # 被其它项目的节点引用的情况已在开头整笔拒绝
        db.query(models.ApiContractTemplate).filter(models.ApiContractTemplate.api_id.in_(api_ids)) \
            .delete(synchronize_session=False)
        db.query(models.ApiField).filter(models.ApiField.api_id.in_(api_ids)).delete(synchronize_session=False)

    db.query(models.TestCase).filter(models.TestCase.project_id == project.id).delete(synchronize_session=False)
    db.query(models.ApiDefinition).filter(models.ApiDefinition.project_id == project.id).delete(synchronize_session=False)
    # 分组有自引用外键(parent_id)，批量删除前先置空 parent_id 避免约束冲突
    db.query(models.CaseGroup).filter(models.CaseGroup.project_id == project.id).update({models.CaseGroup.parent_id: None}, synchronize_session=False)
    db.query(models.ApiGroup).filter(models.ApiGroup.project_id == project.id).update({models.ApiGroup.parent_id: None}, synchronize_session=False)
    db.query(models.CaseGroup).filter(models.CaseGroup.project_id == project.id).delete(synchronize_session=False)
    db.query(models.ApiGroup).filter(models.ApiGroup.project_id == project.id).delete(synchronize_session=False)
    # 不在此处 commit：让删除+重建+重新关联执行记录在同一事务中完成，
    # 若重建失败可整体回滚，避免执行记录 case_id 被永久置空

    # 3. 重建分组（建立 old_id -> new_id 映射；parent_id 在全部分组创建后回填）
    api_group_map: dict = {}
    api_group_rows: list = []
    for g in snap.get("api_groups", []):
        old_id = g.get("id")
        ng = models.ApiGroup(project_id=project.id, name=g["name"], sort_order=g.get("sort_order", 0))
        db.add(ng)
        db.flush()
        if old_id is not None:
            api_group_map[old_id] = ng.id
        api_group_rows.append((ng, g.get("parent_id")))

    # 回填 parent_id（old_parent_id → new_parent_id）
    for ng, old_parent_id in api_group_rows:
        if old_parent_id is not None and old_parent_id in api_group_map:
            ng.parent_id = api_group_map[old_parent_id]
    db.flush()

    case_group_map: dict = {}
    case_group_rows: list = []
    for g in snap.get("case_groups", []):
        old_id = g.get("id")
        cg = models.CaseGroup(project_id=project.id, name=g["name"], sort_order=g.get("sort_order", 0))
        db.add(cg)
        db.flush()
        if old_id is not None:
            case_group_map[old_id] = cg.id
        case_group_rows.append((cg, g.get("parent_id")))

    for ng, old_parent_id in case_group_rows:
        if old_parent_id is not None and old_parent_id in case_group_map:
            ng.parent_id = case_group_map[old_parent_id]
    db.flush()

    # 4. 重建接口（建立 old_api_id -> new_api_id 映射，转换 group_id）
    api_id_map: dict = {}
    for a in snap.get("apis", []):
        old_id = a.get("id")
        old_group_id = a.get("group_id")
        new_group_id = api_group_map.get(old_group_id) if old_group_id else None
        na = models.ApiDefinition(
            project_id=project.id,
            group_id=new_group_id,
            name=a["name"],
            code=a["code"],
            category=a.get("category"),
            method=a.get("method", "POST"),
            path=a["path"],
            description=a.get("description"),
            request_template=a.get("request_template", {}),
            headers_template=a.get("headers_template", {}),
            crypto_config=a.get("crypto_config"),
            sort_order=a.get("sort_order", 0),
            created_by=user_id,
            updated_by=user_id,
        )
        db.add(na)
        db.flush()
        if old_id is not None:
            api_id_map[old_id] = na.id
        # 重建字段
        for f in a.get("fields", []):
            db.add(models.ApiField(
                api_id=na.id,
                key=f["key"],
                label=f.get("label"),
                field_type=f.get("field_type", "string"),
                required=f.get("required", False),
                default_value=f.get("default_value"),
                remark=f.get("remark"),
                sort_order=f.get("sort_order", 0),
            ))
        # 重建契约模板（旧版本快照没有 templates 键：按空处理）
        for t in a.get("templates") or []:
            nt = models.ApiContractTemplate(api_id=na.id, name=t["name"], field_keys=t.get("field_keys") or [])
            db.add(nt)
            db.flush()
            if t.get("id") is not None:
                template_id_map[t["id"]] = nt.id

    # 回滚期间环境可能已被删除：快照里的环境 id 只在仍然存在时才恢复绑定
    existing_env_ids = {e_id for (e_id,) in db.query(models.Environment.id).all()}

    # 跨系统节点引用的是其它项目的接口：回滚只重建本项目的接口，对方接口的 id 不变，原样保留。
    # 不在本项目映射里就置空的话，回滚后跨系统节点全部「未绑定接口」。
    snapshot_api_refs = {cfg.get("api_id") for c in snap.get("cases", [])
                         for cfg in c.get("node_configs", [])} - {None}
    kept_foreign_api_ids: set[int] = set()
    outside_refs = snapshot_api_refs - set(api_id_map)
    if outside_refs:
        kept_foreign_api_ids = {
            i for (i,) in db.query(models.ApiDefinition.id).filter(
                models.ApiDefinition.id.in_(outside_refs),
                models.ApiDefinition.project_id != project.id).all()}

    # 5. 重建用例（转换 group_id，node_configs 的 api_id 用映射转换）
    # 同时建立 name → new_case_id 映射：数据集/定时/方案成员/执行记录的归属
    # 都按用例名对齐（id 会被历次回滚换掉，名字稳定——见第 2 步注释）
    case_name_map: dict = {}
    for c in snap.get("cases", []):
        old_group_id = c.get("group_id")
        new_group_id = case_group_map.get(old_group_id) if old_group_id else None
        case_env_id = c.get("env_id")
        nc = models.TestCase(
            project_id=project.id,
            group_id=new_group_id,
            name=c["name"],
            description=c.get("description"),
            dag_config=c.get("dag_config", {"nodes": [], "edges": []}),
            sort_order=c.get("sort_order", 0),
            env_id=case_env_id if case_env_id in existing_env_ids else None,
            created_by=user_id,
            updated_by=user_id,
        )
        db.add(nc)
        db.flush()
        case_name_map[c["name"]] = nc.id
        for cfg in c.get("node_configs", []):
            old_api_id = cfg.get("api_id")
            new_api_id = api_id_map.get(old_api_id) if old_api_id else None
            if new_api_id is None and old_api_id in kept_foreign_api_ids:
                new_api_id = old_api_id  # 其它项目的接口：没被重建，id 不变
            node_env_id = cfg.get("env_id")
            db.add(models.CaseNodeConfig(
                case_id=nc.id,
                node_id=cfg["node_id"],
                api_id=new_api_id,
                post_extract=cfg.get("post_extract", []),
                assertions=cfg.get("assertions", []),
                wait_after_ms=cfg.get("wait_after_ms", 0) or 0,
                env_id=node_env_id if node_env_id in existing_env_ids else None,
                contract_template_id=template_id_map.get(cfg.get("contract_template_id")),
            ))

    # 5.1 重建数据集（原 id 复用 → data_set_rows.dataset_id 引用零转换）：
    # 归属按用例名对齐；归属用例不在快照中的数据集丢弃（回到快照时刻）。
    # 绑定 = 数据集自身 bound 标志，随行快照原样恢复
    for d in ds_snap:
        new_cid = case_name_map.get(d["case_name"])
        if new_cid is None:
            continue
        db.add(models.DataSet(
            id=d["id"], project_id=d.get("project_id") or project.id, case_id=new_cid,
            name=d["name"], description=d.get("description"),
            bound=bool(d.get("bound")),
        ))
        for r in ds_rows_map.get(d["id"], []):
            db.add(models.DataSetRow(dataset_id=d["id"], row_index=r["row_index"], data=r["data"]))
    db.flush()

    # 5.3 重建定时任务（配置跟随新用例；用例不在快照中的任务丢弃）
    for s in sched_rows:
        new_cid = case_name_map.get(s["case_name"])
        if new_cid is None:
            continue
        db.add(models.TestSchedule(
            case_id=new_cid, env_id=s["env_id"], schedule_type=s["schedule_type"],
            interval_minutes=s["interval_minutes"], daily_time=s["daily_time"],
            enabled=s["enabled"], created_by=s["created_by"],
        ))

    # 5.4 重建方案成员（归属按用例名对齐；用例不在快照中的成员丢弃——同定时任务语义）
    for p in plan_item_rows:
        new_cid = case_name_map.get(p["case_name"])
        if new_cid is None:
            continue
        db.add(models.ExecutionPlanItem(
            plan_id=p["plan_id"], case_id=new_cid, dataset_ids=p.get("dataset_ids"),
            run_count=p["run_count"], sort_order=p["sort_order"],
        ))

    # 6. 重新关联执行记录到新用例（按用例名对齐）
    # 快照中存在的用例：更新 case_id 到新 ID；不在快照中的用例（快照后新建）：删除其执行记录及子表
    for exec_id, case_name in exec_case_map.items():
        new_cid = case_name_map.get(case_name)
        if new_cid is not None:
            db.query(models.ExecutionRecord).filter(models.ExecutionRecord.id == exec_id).update(
                {models.ExecutionRecord.case_id: new_cid}, synchronize_session=False
            )
        else:
            # 用例不在快照中，清理其执行记录及子表
            step_ids = [s.id for s in db.query(models.StepRecord).filter(models.StepRecord.execution_id == exec_id).all()]
            if step_ids:
                db.query(models.AssertionRecord).filter(models.AssertionRecord.step_id.in_(step_ids)).delete(synchronize_session=False)
            db.query(models.StepRecord).filter(models.StepRecord.execution_id == exec_id).delete(synchronize_session=False)
            db.query(models.ExecutionRecord).filter(models.ExecutionRecord.id == exec_id).delete(synchronize_session=False)

    db.commit()


def delete_project_version(db: Session, version: models.ProjectVersion):
    db.delete(version)
    db.commit()
