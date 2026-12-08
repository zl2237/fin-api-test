"""数据库 CRUD 操作（遗留平铺实现，逐步迁移至各域子模块，勿在此新增内容）"""
from datetime import datetime
from typing import TypeVar, cast

from sqlalchemy import or_
from sqlalchemy.orm import Session

from .. import models, schemas

T = TypeVar("T")


# ============ 用户名批量查询（审计字段填充） ============
def get_user_name_map(db: Session, user_ids: set) -> dict:
    """批量查询 user_id -> 显示名 映射，避免 N+1 查询"""
    if not user_ids:
        return {}
    ids = [i for i in user_ids if i is not None]
    if not ids:
        return {}
    rows = db.query(models.User.id, models.User.name, models.User.username).filter(models.User.id.in_(ids)).all()
    return {r[0]: (r[1] or r[2]) for r in rows}


def fill_audit_names(db: Session, obj) -> None:
    """给业务对象动态填充 created_by_name / updated_by_name（就地修改属性）"""
    ids = set()
    for f in ("created_by", "updated_by"):
        v = getattr(obj, f, None)
        if v is not None:
            ids.add(v)
    name_map = get_user_name_map(db, ids)
    obj.created_by_name = name_map.get(getattr(obj, "created_by", None))
    obj.updated_by_name = name_map.get(getattr(obj, "updated_by", None))


def fill_audit_names_batch(db: Session, objs: list) -> None:
    """批量填充审计名（一次查询）"""
    if not objs:
        return
    ids = set()
    for o in objs:
        for f in ("created_by", "updated_by"):
            v = getattr(o, f, None)
            if v is not None:
                ids.add(v)
    name_map = get_user_name_map(db, ids)
    for o in objs:
        o.created_by_name = name_map.get(getattr(o, "created_by", None))
        o.updated_by_name = name_map.get(getattr(o, "updated_by", None))


def fill_case_env_names(db: Session, objs) -> None:
    """给 TestCase 填充 env_name（绑定环境名，一次查询；支持单个对象或列表）"""
    if not objs:
        return
    single = not isinstance(objs, list)
    obj_list = [objs] if single else objs
    env_ids = {o.env_id for o in obj_list if getattr(o, "env_id", None)}
    env_map = {}
    if env_ids:
        rows = db.query(models.Environment.id, models.Environment.name).filter(
            models.Environment.id.in_(env_ids)).all()
        env_map = {r[0]: r[1] for r in rows}
    for o in obj_list:
        o.env_name = env_map.get(getattr(o, "env_id", None))


def fill_exec_names(db: Session, objs) -> None:
    """给 ExecutionRecord 填充 case_name / env_name / project_id / project_name / plan_name（支持单个对象或列表）"""
    if not objs:
        return
    single = not isinstance(objs, list)
    obj_list = [objs] if single else objs
    case_ids = {o.case_id for o in obj_list if getattr(o, "case_id", None)}
    env_ids = {o.env_id for o in obj_list if getattr(o, "env_id", None)}
    plan_ids = {o.plan_id for o in obj_list if getattr(o, "plan_id", None)}
    case_map = {}
    env_map = {}
    plan_map = {}  # plan_id -> plan_name（方案可删：查不到时前端回落「方案 #id」）
    project_map = {}  # case_id -> (project_id, project_name)
    if case_ids:
        # 一次联表查询拿到 case_name + project_id + project_name
        rows = db.query(
            models.TestCase.id, models.TestCase.name, models.TestCase.project_id, models.Project.name
        ).outerjoin(models.Project, models.TestCase.project_id == models.Project.id) \
         .filter(models.TestCase.id.in_(case_ids)).all()
        case_map = {r[0]: r[1] for r in rows}
        for r in rows:
            project_map[r[0]] = (r[2], r[3])
    if env_ids:
        env_rows = db.query(models.Environment.id, models.Environment.name).filter(models.Environment.id.in_(env_ids)).all()
        env_map = {r[0]: r[1] for r in env_rows}
    if plan_ids:
        plan_rows = db.query(models.ExecutionPlan.id, models.ExecutionPlan.name).filter(
            models.ExecutionPlan.id.in_(plan_ids)).all()
        plan_map = {r[0]: r[1] for r in plan_rows}
    for o in obj_list:
        cid = getattr(o, "case_id", None)
        o.case_name = case_map.get(cid)
        # 环境已删除时回落到删除时写入的环境名快照（services/deletion_service.delete_environment）
        o.env_name = env_map.get(getattr(o, "env_id", None)) or (getattr(o, "summary", None) or {}).get("env_name")
        o.plan_name = plan_map.get(getattr(o, "plan_id", None))
        proj_info = project_map.get(cid)
        o.project_id = proj_info[0] if proj_info else None
        o.project_name = proj_info[1] if proj_info else None


# ============ 操作日志 ============
def log_operation(
    db: Session,
    user,
    action: str,
    target_type: str,
    target_id: int | None = None,
    target_name: str | None = None,
    detail: str | None = None,
) -> None:
    """记录一条操作日志。失败不影响主业务，静默忽略。"""
    try:
        log = models.OperationLog(
            user_id=user.id if user else None,
            username=user.username if user else None,
            action=action,
            target_type=target_type,
            target_id=target_id,
            target_name=target_name,
            detail=detail,
        )
        db.add(log)
        db.commit()
    except Exception:
        db.rollback()


# ============ Project ============
def create_project(db: Session, data: schemas.ProjectCreate, user_id: int | None = None) -> models.Project:
    obj = models.Project(name=data.name, description=data.description, created_by=user_id, updated_by=user_id)
    db.add(obj)
    db.commit()
    db.refresh(obj)
    return obj


def get_project(db: Session, project_id: int) -> models.Project | None:
    return db.query(models.Project).filter(models.Project.id == project_id).first()


def list_projects(db: Session, created_by: int | None = None, updated_by: int | None = None) -> list[models.Project]:
    q = db.query(models.Project)
    if created_by is not None:
        q = q.filter(models.Project.created_by == created_by)
    if updated_by is not None:
        q = q.filter(models.Project.updated_by == updated_by)
    return q.order_by(models.Project.sort_order, models.Project.id.desc()).all()


def update_project(db: Session, project: models.Project, data: schemas.ProjectUpdate, user_id: int | None = None) -> models.Project:
    for k, v in data.model_dump(exclude_unset=True).items():
        setattr(project, k, v)
    if user_id is not None:
        project.updated_by = user_id
    db.commit()
    db.refresh(project)
    return project


def _clear_datasets(db: Session, project_id: int | None = None, case_id: int | None = None):
    """删除指定范围的数据集及行（外键安全顺序）：
    1) 删行（data_set_rows.dataset_id → data_sets）
    2) 删数据集本体（绑定标志 bound 随行消失，无 test_cases 侧引用需解绑）"""
    q = db.query(models.DataSet)
    if project_id is not None:
        q = q.filter(models.DataSet.project_id == project_id)
    else:
        q = q.filter(models.DataSet.case_id == case_id)
    ds_ids = [i for (i,) in q.with_entities(models.DataSet.id).all()]
    if not ds_ids:
        return
    db.query(models.DataSetRow).filter(
        models.DataSetRow.dataset_id.in_(ds_ids)).delete(synchronize_session=False)
    db.query(models.DataSet).filter(
        models.DataSet.id.in_(ds_ids)).delete(synchronize_session=False)


# delete_project 已迁至 services/deletion_service.delete_project（2026-12-08）：
# 项目名下还有字段字典、文件、文件分类、API 密钥、定时任务、执行方案、契约模板
# 不在 ORM 级联链上，只清数据集远远不够——外键直接拒绝，项目删不掉。


def reorder_projects(db: Session, items: list[dict], user_id: int | None = None) -> int:
    """批量更新项目的 sort_order（拖拽排序），同步记录更新人"""
    if not items:
        return 0
    audit: dict = {}
    if user_id is not None:
        audit = {models.Project.updated_by: user_id}
    updated = 0
    for it in items:
        updated += db.query(models.Project).filter(
            models.Project.id == it["id"]
        ).update({models.Project.sort_order: it["sort_order"], **audit}, synchronize_session=False)
    db.commit()
    return updated


# ============ Environment ============
def create_environment(db: Session, data: schemas.EnvironmentCreate, user_id: int | None = None) -> models.Environment:
    payload = data.model_dump()
    payload["created_by"] = user_id
    payload["updated_by"] = user_id
    obj = models.Environment(**payload)
    db.add(obj)
    db.commit()
    db.refresh(obj)
    return obj


def get_environment(db: Session, env_id: int) -> models.Environment | None:
    return db.query(models.Environment).filter(models.Environment.id == env_id).first()


def list_environments(db: Session, project_id: int | None = None, created_by: int | None = None, updated_by: int | None = None) -> list[models.Environment]:
    q = db.query(models.Environment)
    if project_id is not None:
        q = q.filter(models.Environment.project_id == project_id)
    if created_by is not None:
        q = q.filter(models.Environment.created_by == created_by)
    if updated_by is not None:
        q = q.filter(models.Environment.updated_by == updated_by)
    return q.order_by(models.Environment.sort_order, models.Environment.id.desc()).all()


def update_environment(db: Session, env: models.Environment, data: schemas.EnvironmentUpdate, user_id: int | None = None) -> models.Environment:
    for k, v in data.model_dump(exclude_unset=True).items():
        setattr(env, k, v)
    if user_id is not None:
        env.updated_by = user_id
    db.commit()
    db.refresh(env)
    return env


# delete_environment 已迁至 services/deletion_service.delete_environment（2026-12-08）：
# 历史执行记录与节点级环境绑定都以外键引用环境，只解绑用例级绑定会撞外键约束。


def reorder_environments(db: Session, items: list[dict], user_id: int | None = None) -> int:
    """批量更新环境的 sort_order（拖拽排序），同步记录更新人"""
    if not items:
        return 0
    audit: dict = {}
    if user_id is not None:
        audit = {models.Environment.updated_by: user_id}
    updated = 0
    for it in items:
        updated += db.query(models.Environment).filter(
            models.Environment.id == it["id"]
        ).update({models.Environment.sort_order: it["sort_order"], **audit}, synchronize_session=False)
    db.commit()
    return updated


def copy_environment(db: Session, env: models.Environment) -> models.Environment:
    """复制环境，name 加 _copy 后缀，code 冲突时加数字"""
    base_name = env.name + "_copy"
    new_name = base_name
    n = 1
    while db.query(models.Environment).filter(
        models.Environment.project_id == env.project_id,
        models.Environment.name == new_name
    ).first():
        n += 1
        new_name = f"{base_name}_{n}"
    # 超时 / 重试 / 业务成功码必须一并带过去：此前漏拷，副本静默回到默认值
    # （15 秒、不重试、成功码 200），目标系统约定不同的请求会全部被判业务失败
    obj = models.Environment(
        project_id=env.project_id,
        name=new_name,
        base_url=env.base_url,
        db_config=env.db_config or {},
        login_config=env.login_config or {},
        notify_config=env.notify_config or {},
        common_headers=env.common_headers or {},
        cipher_config=env.cipher_config,
        success_codes=env.success_codes or "200",
        timeout=env.timeout or 15,
        node_retry_count=getattr(env, "node_retry_count", 0) or 0,
        node_retry_interval=getattr(env, "node_retry_interval", 1) or 1,
        is_default=False,
    )
    db.add(obj)
    db.commit()
    db.refresh(obj)
    return obj


def fill_involved_projects(db: Session, cases: list) -> None:
    """批量回填 TestCaseOut.involved_project_ids（派生归属，2026-11-12）。

    归属 = 原生 project_id ∪ 节点引用接口所属项目（case_node_configs.api_id
    → api_definitions.project_id，现成索引链）。两查询固定开销，用例列表量级无忧。
    """
    if not cases:
        return
    case_ids = [c.id for c in cases]
    rows = (db.query(models.CaseNodeConfig.case_id, models.ApiDefinition.project_id)
            .join(models.ApiDefinition, models.CaseNodeConfig.api_id == models.ApiDefinition.id)
            .filter(models.CaseNodeConfig.case_id.in_(case_ids),
                    models.ApiDefinition.project_id.isnot(None))
            .distinct().all())
    by_case: dict[int, set[int]] = {}
    for case_id, pid in rows:
        by_case.setdefault(case_id, set()).add(pid)
    for c in cases:
        ids = {c.project_id} if c.project_id else set()
        ids |= by_case.get(c.id, set())
        c.involved_project_ids = sorted(ids)


def fill_bound_datasets(db: Session, cases: list) -> None:
    """批量回填 TestCaseOut.bound_dataset_ids（绑定多选，2026-11-12 B3 定案）。

    绑定 = data_sets.bound 标志（用例私有 1:N，多选）；一次查询回填，
    用例无 bound 数据集时为空列表（执行强绑定由展开层报错）。
    """
    if not cases:
        return
    case_ids = [c.id for c in cases]
    rows = (db.query(models.DataSet.case_id, models.DataSet.id)
            .filter(models.DataSet.case_id.in_(case_ids),
                    models.DataSet.bound.is_(True))
            .order_by(models.DataSet.id).all())
    by_case: dict[int, list[int]] = {}
    for case_id, ds_id in rows:
        by_case.setdefault(case_id, []).append(ds_id)
    for c in cases:
        c.bound_dataset_ids = by_case.get(c.id, [])


# ============ ApiGroup ============
def create_api_group(db: Session, data: schemas.ApiGroupCreate) -> models.ApiGroup:
    obj = models.ApiGroup(**data.model_dump())
    db.add(obj)
    db.commit()
    db.refresh(obj)
    return obj


def get_api_group(db: Session, group_id: int) -> models.ApiGroup | None:
    return db.query(models.ApiGroup).filter(models.ApiGroup.id == group_id).first()


def list_api_groups(db: Session, project_id: int) -> list[models.ApiGroup]:
    return db.query(models.ApiGroup).filter(
        models.ApiGroup.project_id == project_id
    ).order_by(models.ApiGroup.sort_order, models.ApiGroup.id).all()


def update_api_group(db: Session, group: models.ApiGroup, data: schemas.ApiGroupUpdate) -> models.ApiGroup:
    for k, v in data.model_dump(exclude_unset=True).items():
        setattr(group, k, v)
    db.commit()
    db.refresh(group)
    return group


def delete_api_group(db: Session, group: models.ApiGroup):
    # 阻止删除非空分组：有子分组或有接口时拒绝，强制用户先移走
    if group.children:
        raise ValueError(f"分组「{group.name}」下还有 {len(group.children)} 个子分组，请先删除子分组")
    if group.apis:
        raise ValueError(f"分组「{group.name}」下还有 {len(group.apis)} 个接口，请先移走后再删除")
    db.delete(group)
    db.commit()


def batch_move_apis(db: Session, api_ids: list[int], group_id: int | None, user_id: int | None = None) -> int:
    """批量更新接口的 group_id，返回受影响行数。移动分组属于接口更新，须记录更新人"""
    if not api_ids:
        return 0
    values: dict = {models.ApiDefinition.group_id: group_id}
    if user_id is not None:
        values.update({models.ApiDefinition.updated_by: user_id})
    updated = db.query(models.ApiDefinition).filter(
        models.ApiDefinition.id.in_(api_ids)
    ).update(values, synchronize_session=False)
    db.commit()
    return updated


def reorder_apis(db: Session, items: list[dict], user_id: int | None = None) -> int:
    """批量更新接口的 sort_order（组内拖拽排序），同步记录更新人"""
    if not items:
        return 0
    audit: dict = {}
    if user_id is not None:
        audit = {models.ApiDefinition.updated_by: user_id}
    updated = 0
    for it in items:
        updated += db.query(models.ApiDefinition).filter(
            models.ApiDefinition.id == it["id"]
        ).update({models.ApiDefinition.sort_order: it["sort_order"], **audit}, synchronize_session=False)
    db.commit()
    return updated


# ============ CaseGroup ============
def create_case_group(db: Session, data: schemas.CaseGroupCreate) -> models.CaseGroup:
    obj = models.CaseGroup(**data.model_dump())
    db.add(obj)
    db.commit()
    db.refresh(obj)
    return obj


def get_case_group(db: Session, group_id: int) -> models.CaseGroup | None:
    return db.query(models.CaseGroup).filter(models.CaseGroup.id == group_id).first()


def list_case_groups(db: Session, project_id: int) -> list[models.CaseGroup]:
    return db.query(models.CaseGroup).filter(
        models.CaseGroup.project_id == project_id
    ).order_by(models.CaseGroup.sort_order, models.CaseGroup.id).all()


def update_case_group(db: Session, group: models.CaseGroup, data: schemas.CaseGroupUpdate) -> models.CaseGroup:
    for k, v in data.model_dump(exclude_unset=True).items():
        setattr(group, k, v)
    db.commit()
    db.refresh(group)
    return group


def delete_case_group(db: Session, group: models.CaseGroup):
    # 阻止删除非空分组：有子分组或有用例时拒绝，强制用户先移走
    if group.children:
        raise ValueError(f"分组「{group.name}」下还有 {len(group.children)} 个子分组，请先删除子分组")
    if group.cases:
        raise ValueError(f"分组「{group.name}」下还有 {len(group.cases)} 个用例，请先移走后再删除")
    n_override = (db.query(models.CaseGroupOverride)
                  .filter(models.CaseGroupOverride.group_id == group.id).count())
    if n_override:
        raise ValueError(f"分组「{group.name}」被 {n_override} 个跨系统用例在本项目下引用，请先移走这些用例")
    db.delete(group)
    db.commit()


# ============ ApiDefinition ============
def create_api(db: Session, data: schemas.ApiCreate, user_id: int | None = None) -> models.ApiDefinition:
    payload = data.model_dump()
    fields = payload.pop("fields", [])
    payload["created_by"] = user_id
    payload["updated_by"] = user_id
    obj = models.ApiDefinition(**payload)
    db.add(obj)
    db.commit()
    db.refresh(obj)
    _sync_api_fields(db, obj.id, fields)
    db.refresh(obj)
    return obj


def get_api(db: Session, api_id: int) -> models.ApiDefinition | None:
    return db.query(models.ApiDefinition).filter(models.ApiDefinition.id == api_id).first()


def get_api_by_code(db: Session, code: str) -> models.ApiDefinition | None:
    return db.query(models.ApiDefinition).filter(models.ApiDefinition.code == code).first()


def list_apis(db: Session, project_id: int | None = None, created_by: int | None = None, updated_by: int | None = None) -> list[models.ApiDefinition]:
    q = db.query(models.ApiDefinition)
    if project_id is not None:
        q = q.filter(models.ApiDefinition.project_id == project_id)
    if created_by is not None:
        q = q.filter(models.ApiDefinition.created_by == created_by)
    if updated_by is not None:
        q = q.filter(models.ApiDefinition.updated_by == updated_by)
    # 组内按 sort_order 排序，未设置的（0/同值）再按 id 倒序保持稳定
    return q.order_by(models.ApiDefinition.sort_order, models.ApiDefinition.id.desc()).all()


def update_api(db: Session, api: models.ApiDefinition, data: schemas.ApiUpdate, user_id: int | None = None) -> models.ApiDefinition:
    payload = data.model_dump(exclude_unset=True)
    fields = payload.pop("fields", None)
    for k, v in payload.items():
        setattr(api, k, v)
    if user_id is not None:
        api.updated_by = user_id
    db.commit()
    if fields is not None:
        _sync_api_fields(db, api.id, fields)
    db.refresh(api)
    return api


def delete_api(db: Session, api: models.ApiDefinition):
    # 阻止删除被用例引用的接口：CaseNodeConfig.api_id 指向该接口时拒绝
    ref_count = db.query(models.CaseNodeConfig).filter(models.CaseNodeConfig.api_id == api.id).count()
    if ref_count > 0:
        # 查出引用该接口的用例名称，便于定位
        case_ids = db.query(models.CaseNodeConfig.case_id).filter(
            models.CaseNodeConfig.api_id == api.id
        ).distinct().all()
        case_id_list = [c[0] for c in case_ids]
        cases = db.query(models.TestCase).filter(models.TestCase.id.in_(case_id_list)).all() if case_id_list else []
        case_names = "、".join(c.name for c in cases) if cases else f"用例ID: {case_id_list}"
        raise ValueError(f"接口「{api.name}」被 {len(case_id_list)} 个用例引用（{case_names}），请先移除用例中的该节点后再删除")
    # 契约模板是接口的子资源，随接口一并删除：外键没有 ON DELETE，不删会撞约束（接口删不掉）
    template_ids = [t.id for t in db.query(models.ApiContractTemplate.id)
                    .filter(models.ApiContractTemplate.api_id == api.id).all()]
    if template_ids:
        bound = db.query(models.CaseNodeConfig).filter(
            models.CaseNodeConfig.contract_template_id.in_(template_ids)).count()
        if bound:
            raise ValueError(f"接口「{api.name}」的契约模板仍被 {bound} 个节点绑定，请先解除绑定后再删除")
        db.query(models.ApiContractTemplate).filter(models.ApiContractTemplate.api_id == api.id) \
            .delete(synchronize_session=False)
    db.delete(api)
    db.commit()


def copy_api(db: Session, api: models.ApiDefinition) -> models.ApiDefinition:
    """复制接口，code 加 _copy 后缀（冲突时加数字），同时复制字段"""
    base_code = api.code + "_copy"
    new_code = base_code
    n = 1
    while db.query(models.ApiDefinition).filter(models.ApiDefinition.code == new_code).first():
        n += 1
        new_code = f"{base_code}_{n}"
    obj = models.ApiDefinition(
        project_id=api.project_id,
        group_id=api.group_id,
        name=api.name + "_copy",
        code=new_code,
        category=api.category,
        method=api.method,
        path=api.path,
        description=api.description,
        request_template=api.request_template or {},
        headers_template=api.headers_template or {},
        crypto_config=api.crypto_config,  # 加密配置随接口复制（丢配会导致副本静默明文发送）
    )
    db.add(obj)
    db.commit()
    db.refresh(obj)
    # 复制字段
    for f in (api.fields or []):
        nf = models.ApiField(
            api_id=obj.id,
            key=f.key,
            label=f.label,
            field_type=f.field_type,
            required=f.required,
            default_value=f.default_value,
            remark=f.remark,
            sort_order=f.sort_order,
        )
        db.add(nf)
    db.commit()
    db.refresh(obj)
    return obj


def _sync_api_fields(db: Session, api_id: int, fields: list[dict]):
    """全量覆盖接口的请求字段"""
    db.query(models.ApiField).filter(models.ApiField.api_id == api_id).delete()
    for idx, f in enumerate(fields):
        obj = models.ApiField(
            api_id=api_id,
            key=f["key"],
            label=f.get("label"),
            field_type=f.get("field_type", "string"),
            required=f.get("required", False),
            default_value=f.get("default_value"),
            remark=f.get("remark"),
            sort_order=f.get("sort_order", idx),
        )
        db.add(obj)
    db.commit()


# ============ TestCase + NodeConfig ============
def create_testcase(db: Session, data: schemas.TestCaseCreate, user_id: int | None = None) -> models.TestCase:
    payload = data.model_dump()
    node_configs = payload.pop("node_configs", [])
    payload["created_by"] = user_id
    payload["updated_by"] = user_id
    case = models.TestCase(**payload)
    db.add(case)
    db.commit()
    db.refresh(case)
    _sync_node_configs(db, case.id, node_configs)
    db.refresh(case)
    return case


def get_testcase(db: Session, case_id: int) -> models.TestCase | None:
    return db.query(models.TestCase).filter(models.TestCase.id == case_id).first()


def case_project_visible(db: Session, project_id: int):
    """派生归属过滤谓词（原生 ∪ 节点引用该项目接口），供已联/主查 TestCase 的
    查询复用——用例、执行记录、统计、工作台同一口径，避免视角自相矛盾
    （2026-11-13：跨系统用例的执行记录在涉及项目共享）。"""
    cross = (db.query(models.CaseNodeConfig.id)
             .join(models.ApiDefinition, models.CaseNodeConfig.api_id == models.ApiDefinition.id)
             .filter(models.CaseNodeConfig.case_id == models.TestCase.id,
                     models.ApiDefinition.project_id == project_id)
             .exists())
    return or_(models.TestCase.project_id == project_id, cross)


def list_testcases(db: Session, project_id: int | None = None, created_by: int | None = None, updated_by: int | None = None) -> list[models.TestCase]:
    q = db.query(models.TestCase)
    if project_id is not None:
        # 派生归属（2026-11-12 跨系统编排定案）：项目下可见 = 原生项目命中
        # ∪ 节点引用了该项目接口（跨系统用例在涉及的两个项目下都可见）
        q = q.filter(case_project_visible(db, project_id))
    if created_by is not None:
        q = q.filter(models.TestCase.created_by == created_by)
    if updated_by is not None:
        q = q.filter(models.TestCase.updated_by == updated_by)
    # 组内按 sort_order 排序，未设置的（0/同值）再按 id 倒序保持稳定
    return q.order_by(models.TestCase.sort_order, models.TestCase.id.desc()).all()


def case_visible_in_project(db: Session, case: models.TestCase, project_id: int) -> bool:
    """项目视角可见性（派生归属）：原生命中 ∪ 节点引用了该项目接口。

    与 list_testcases 的 SQL exists 同语义，供逐例判定（批量移动分流等）。
    """
    if case.project_id == project_id:
        return True
    hit = (db.query(models.CaseNodeConfig.id)
           .join(models.ApiDefinition, models.CaseNodeConfig.api_id == models.ApiDefinition.id)
           .filter(models.CaseNodeConfig.case_id == case.id,
                   models.ApiDefinition.project_id == project_id)
           .first())
    return hit is not None


def group_overrides_for(db: Session, case_ids: list[int], project_id: int) -> dict[int, int]:
    """查 (case_id → group_id) 分组覆写映射（项目视角批量回填用，一次查询）。"""
    if not case_ids:
        return {}
    rows = (db.query(models.CaseGroupOverride.case_id, models.CaseGroupOverride.group_id)
            .filter(models.CaseGroupOverride.case_id.in_(case_ids),
                    models.CaseGroupOverride.project_id == project_id).all())
    return {c: g for c, g in rows}


def get_project_default_env(db: Session, project_id: int) -> models.Environment | None:
    """项目默认环境：is_default 优先，否则按列表序（sort_order, id 倒序）第一个。"""
    envs = (db.query(models.Environment)
            .filter(models.Environment.project_id == project_id)
            .order_by(models.Environment.sort_order, models.Environment.id.desc()).all())
    for e in envs:
        if e.is_default:
            return e
    return envs[0] if envs else None


def project_env_bindings_for(db: Session, case_ids: list[int], project_id: int) -> dict[int, int]:
    """查 (case_id → env_id) 项目环境绑定映射（项目视角批量回填用，一次查询）。"""
    if not case_ids:
        return {}
    rows = (db.query(models.CaseProjectEnv.case_id, models.CaseProjectEnv.env_id)
            .filter(models.CaseProjectEnv.case_id.in_(case_ids),
                    models.CaseProjectEnv.project_id == project_id).all())
    return {c: e for c, e in rows}


def fill_project_env_bindings(db: Session, objs) -> None:
    """给 TestCase 填充 project_env_bindings（各项目显式绑定行，详情页回填用）。"""
    if not objs:
        return
    single = not isinstance(objs, list)
    obj_list = [objs] if single else objs
    ids = [o.id for o in obj_list]
    if not ids:
        return
    rows = (db.query(models.CaseProjectEnv.case_id, models.CaseProjectEnv.project_id,
                     models.CaseProjectEnv.env_id)
            .filter(models.CaseProjectEnv.case_id.in_(ids)).all())
    by_case: dict[int, list] = {}
    for c, p, e in rows:
        by_case.setdefault(c, []).append({"project_id": p, "env_id": e})
    for o in obj_list:
        o.project_env_bindings = by_case.get(o.id, [])


def set_project_env_binding(db: Session, case: models.TestCase, project_id: int,
                            env_id: int | None, user_id: int | None = None) -> None:
    """设置跨系统用例在非原生项目视角的执行环境绑定（2026-11-13）。

    解析优先级：节点显式 env_id > 本绑定 > 该项目默认环境；env_id None = 删行
    回退默认环境。校验：project_id 须为该用例派生归属的非原生项目（节点引用了
    该项目接口）；env 须存在且属于该项目（防跨项目 env id 串写）。
    """
    if project_id == case.project_id:
        raise ValueError("原生项目的执行环境请直接编辑用例绑定环境（本接口只管跨项目视角）")
    if not case_visible_in_project(db, case, project_id):
        raise ValueError(f"用例「{case.name}」在当前项目不可见（未引用本项目接口），无法绑定本项目环境")
    row = (db.query(models.CaseProjectEnv)
           .filter(models.CaseProjectEnv.case_id == case.id,
                   models.CaseProjectEnv.project_id == project_id).first())
    if env_id is None:
        if row:
            db.delete(row)
    else:
        env = get_environment(db, env_id)
        if not env or env.project_id != project_id:
            raise ValueError(f"环境 #{env_id} 不存在或不属于当前项目（环境按项目隔离）")
        if row:
            row.env_id = env_id
            row.updated_at = datetime.now()
        else:
            db.add(models.CaseProjectEnv(case_id=case.id, project_id=project_id, env_id=env_id))
    if user_id is not None:
        case.updated_by = user_id
    case.updated_at = datetime.now()
    db.commit()


def batch_move_testcases(db: Session, case_ids: list[int], group_id: int | None,
                         user_id: int | None = None, project_id: int | None = None) -> int:
    """批量移动用例到指定分组，返回受影响数。移动分组属于用例更新，须记录更新人。

    project_id 给定时按「项目视角」分流（2026-11-13 跨系统分组覆写）：
    - 原生成员（case.project_id == project_id）：照旧更新 group_id（经典语义）
    - 跨系统成员（原生 ≠ project_id 且在该项目可见）：写/删 (case_id, project_id)
      覆写行——group_id 非 null 落行，null 删行回退未分组；两项目分组互不连坐
    目标分组必须属于 project_id（分组按项目隔离，防跨项目分组 id 串写）。
    缺省 project_id = 全部按经典语义（旧调用兼容）。"""
    if not case_ids:
        return 0
    if project_id is None:
        values: dict = {models.TestCase.group_id: group_id}
        if user_id is not None:
            values.update({models.TestCase.updated_by: user_id, models.TestCase.updated_at: datetime.now()})
        updated = db.query(models.TestCase).filter(
            models.TestCase.id.in_(case_ids)
        ).update(values, synchronize_session=False)
        db.commit()
        return updated

    if group_id is not None:
        grp = db.query(models.CaseGroup).filter(models.CaseGroup.id == group_id).first()
        if not grp or grp.project_id != project_id:
            raise ValueError("目标分组不存在或不属于当前项目（分组按项目隔离）")

    cases = db.query(models.TestCase).filter(models.TestCase.id.in_(case_ids)).all()
    updated = 0
    now = datetime.now()
    for c in cases:
        if c.project_id == project_id:
            c.group_id = group_id
        else:
            if not case_visible_in_project(db, c, project_id):
                raise ValueError(f"用例「{c.name}」在当前项目不可见（未引用本项目接口），不能移入本项目分组")
            row = (db.query(models.CaseGroupOverride)
                   .filter(models.CaseGroupOverride.case_id == c.id,
                           models.CaseGroupOverride.project_id == project_id).first())
            if group_id is None:
                if row:
                    db.delete(row)  # 移回未分组 = 删覆写行回退（本项目视角即未分组）
            elif row:
                row.group_id = group_id
                row.updated_at = now
            else:
                db.add(models.CaseGroupOverride(case_id=c.id, project_id=project_id, group_id=group_id))
        if user_id is not None:
            c.updated_by = user_id
        c.updated_at = now
        updated += 1
    db.commit()
    return updated


def reorder_testcases(db: Session, items: list[dict], user_id: int | None = None) -> int:
    """批量更新用例的 sort_order（组内拖拽排序），同步记录更新人"""
    if not items:
        return 0
    audit: dict = {}
    if user_id is not None:
        audit = {models.TestCase.updated_by: user_id, models.TestCase.updated_at: datetime.now()}
    updated = 0
    for it in items:
        updated += db.query(models.TestCase).filter(
            models.TestCase.id == it["id"]
        ).update({models.TestCase.sort_order: it["sort_order"], **audit}, synchronize_session=False)
    db.commit()
    return updated


def update_testcase(db: Session, case: models.TestCase, data: schemas.TestCaseUpdate, user_id: int | None = None) -> models.TestCase:
    payload = data.model_dump(exclude_unset=True)
    node_configs = payload.pop("node_configs", None)
    for k, v in payload.items():
        setattr(case, k, v)
    if user_id is not None:
        case.updated_by = user_id
    # 显式刷新更新时间：MySQL 建表语句未必生成 ON UPDATE CURRENT_TIMESTAMP，
    # ORM 的 onupdate 也可能因字段未变而不触发，这里强制覆盖确保列表更新时间变化
    case.updated_at = datetime.now()
    db.commit()
    if node_configs is not None:
        _sync_node_configs(db, case.id, node_configs)
    db.refresh(case)
    return case


def delete_testcase(db: Session, case: models.TestCase) -> list[int]:
    """删除用例：其私有数据集与定时任务随宿主一并删除，同一个事务。
    返回需要调度器移除 job 的定时任务 id（由路由层在提交成功后处理）——
    此前路由层先把定时任务删掉并提交，再删用例，两步不在一个事务里。"""
    schedule_ids = [i for (i,) in db.query(models.TestSchedule.id)
                    .filter(models.TestSchedule.case_id == case.id).all()]
    if schedule_ids:
        db.query(models.TestSchedule).filter(models.TestSchedule.id.in_(schedule_ids)) \
            .delete(synchronize_session=False)
    _clear_datasets(db, case_id=case.id)
    db.delete(case)
    db.commit()
    return schedule_ids


def copy_testcase(db: Session, case: models.TestCase) -> models.TestCase:
    """复制用例，name 加 _copy 后缀（冲突时加数字），同时复制节点配置与数据集资产"""
    base_name = case.name + "_copy"
    new_name = base_name
    n = 1
    while db.query(models.TestCase).filter(
        models.TestCase.project_id == case.project_id,
        models.TestCase.name == new_name
    ).first():
        n += 1
        new_name = f"{base_name}_{n}"
    obj = models.TestCase(
        project_id=case.project_id,
        group_id=case.group_id,
        name=new_name,
        description=case.description,
        case_type=getattr(case, "case_type", "normal"),
        env_id=getattr(case, "env_id", None),
        dag_config=case.dag_config or {"nodes": [], "edges": []},
    )
    db.add(obj)
    db.commit()
    db.refresh(obj)
    # 复制节点配置（结构层；入参配置随数据集行克隆）。
    # 节点级环境绑定与契约模板绑定必须带上：此前漏拷，跨系统用例的副本里
    # 原本指向另一项目环境的节点会回落到用例环境 / 默认环境，请求打到错误的系统
    for nc in (case.node_configs or []):
        nnc = models.CaseNodeConfig(
            case_id=obj.id,
            node_id=nc.node_id,
            api_id=nc.api_id,
            post_extract=nc.post_extract or [],
            assertions=nc.assertions or [],
            wait_after_ms=nc.wait_after_ms or 0,
            env_id=nc.env_id,
            contract_template_id=nc.contract_template_id,
        )
        db.add(nnc)
    db.commit()
    db.refresh(obj)
    # 数据集资产随迁：名下全部池深拷贝（保持原名），绑定标志照搬
    # （静态值已收口进池，不同步则新用例执行 400「未绑定数据集」）
    from ..services.dataset_service import clone_dataset_to_case
    ds_map: dict[int, int] = {}
    for ds in (db.query(models.DataSet)
               .filter(models.DataSet.case_id == case.id)
               .order_by(models.DataSet.id).all()):
        new_id = clone_dataset_to_case(db, ds, obj.id).id
        ds_map[ds.id] = new_id
        if ds.bound:
            nd = db.query(models.DataSet).get(new_id)
            if nd:
                nd.bound = True
    if ds_map:
        db.commit()
        db.refresh(obj)
    return obj


def _sync_node_configs(db: Session, case_id: int, node_configs: list[dict]):
    """全量覆盖用例的节点配置（结构层：接口绑定/提取/断言/等待；
    入参配置在数据集行，不随编排保存）"""
    db.query(models.CaseNodeConfig).filter(models.CaseNodeConfig.case_id == case_id).delete()
    for nc in node_configs:
        obj = models.CaseNodeConfig(
            case_id=case_id,
            node_id=nc["node_id"],
            api_id=nc.get("api_id"),
            post_extract=nc.get("post_extract", []),
            assertions=nc.get("assertions", []),
            wait_after_ms=nc.get("wait_after_ms", 0) or 0,
            contract_template_id=nc.get("contract_template_id"),
            env_id=nc.get("env_id"),
        )
        db.add(obj)
    db.commit()


# ============ Execution ============
def get_execution(db: Session, exec_id: int) -> models.ExecutionRecord | None:
    return db.query(models.ExecutionRecord).filter(models.ExecutionRecord.id == exec_id).first()


def _execution_filter_query(db: Session, case_id: int | None = None, project_id: int | None = None,
                            created_by: int | None = None, case_name: str | None = None,
                            status: str | None = None, start_time: datetime | None = None,
                            end_time: datetime | None = None, plan_id: int | None = None):
    """执行记录过滤查询管道：list / count 共用，保证总数与列表口径一致"""
    q = db.query(models.ExecutionRecord)
    if case_id is not None:
        q = q.filter(models.ExecutionRecord.case_id == case_id)
    if project_id is not None or case_name:
        # 联表 TestCase 过滤 project_id / 用例名模糊匹配
        q = q.join(models.TestCase, models.ExecutionRecord.case_id == models.TestCase.id)
        if project_id is not None:
            # 派生归属口径（2026-11-13）：跨系统用例的执行记录在涉及项目共享
            q = q.filter(case_project_visible(db, project_id))
        if case_name:
            q = q.filter(models.TestCase.name.like(f"%{case_name}%"))
    if created_by is not None:
        q = q.filter(models.ExecutionRecord.created_by == created_by)
    if status:
        q = q.filter(models.ExecutionRecord.status == status)
    if start_time is not None:
        q = q.filter(models.ExecutionRecord.started_at >= start_time)
    if end_time is not None:
        q = q.filter(models.ExecutionRecord.started_at <= end_time)
    if plan_id is not None:
        q = q.filter(models.ExecutionRecord.plan_id == plan_id)
    return q


# 服务端排序白名单：防任意字段名拼进 order_by
EXECUTION_SORT_FIELDS = {"id": models.ExecutionRecord.id, "started_at": models.ExecutionRecord.started_at}


def list_executions(db: Session, case_id: int | None = None, project_id: int | None = None,
                    created_by: int | None = None, limit: int = 50, offset: int = 0,
                    case_name: str | None = None, status: str | None = None,
                    start_time: datetime | None = None, end_time: datetime | None = None,
                    plan_id: int | None = None,
                    sort_by: str = "id", order: str = "desc") -> list[models.ExecutionRecord]:
    """执行记录列表：支持按用例、项目（联表 case.project_id）、执行人、用例名（模糊）、状态、
    开始时间范围、执行方案过滤（ExecutionRecord 无 created_at，时间口径用 started_at）；
    offset/limit 服务端翻页 + sort_by/order 服务端排序（分页组件的整页排序口径）"""
    q = _execution_filter_query(db, case_id, project_id, created_by, case_name, status, start_time, end_time, plan_id)
    col = EXECUTION_SORT_FIELDS.get(sort_by, models.ExecutionRecord.id)
    q = q.order_by(col.asc() if order == "asc" else col.desc())
    return cast(list[models.ExecutionRecord], q.offset(offset).limit(limit).all())


def count_executions(db: Session, case_id: int | None = None, project_id: int | None = None,
                     created_by: int | None = None, case_name: str | None = None,
                     status: str | None = None, start_time: datetime | None = None,
                     end_time: datetime | None = None, plan_id: int | None = None) -> int:
    """执行记录总数（与 list 同口径过滤）：分页组件 total 用"""
    return cast(int, _execution_filter_query(db, case_id, project_id, created_by, case_name, status,
                                   start_time, end_time, plan_id).count())


# ============ FieldDictionary 字段字典 ============
def create_field_dictionary(db: Session, data: schemas.FieldDictionaryCreate, user_id: int | None = None) -> models.FieldDictionary:
    payload = data.model_dump()
    payload["created_by"] = user_id
    payload["updated_by"] = user_id
    obj = models.FieldDictionary(**payload)
    db.add(obj)
    db.commit()
    db.refresh(obj)
    return obj


def get_field_dictionary(db: Session, dict_id: int) -> models.FieldDictionary | None:
    return db.query(models.FieldDictionary).filter(models.FieldDictionary.id == dict_id).first()


def get_field_dictionary_by_key(db: Session, project_id: int, key: str) -> models.FieldDictionary | None:
    return db.query(models.FieldDictionary).filter(
        models.FieldDictionary.project_id == project_id,
        models.FieldDictionary.key == key,
    ).first()


def list_field_dictionaries(db: Session, project_id: int, keyword: str | None = None) -> list[models.FieldDictionary]:
    q = db.query(models.FieldDictionary).filter(models.FieldDictionary.project_id == project_id)
    if keyword:
        kw = f"%{keyword}%"
        q = q.filter(
            (models.FieldDictionary.key.like(kw)) | (models.FieldDictionary.label.like(kw))
        )
    return q.order_by(models.FieldDictionary.key.asc()).all()


def update_field_dictionary(db: Session, obj: models.FieldDictionary, data: schemas.FieldDictionaryUpdate, user_id: int | None = None) -> models.FieldDictionary:
    payload = data.model_dump(exclude_unset=True)
    for k, v in payload.items():
        setattr(obj, k, v)
    if user_id is not None:
        obj.updated_by = user_id
    db.commit()
    db.refresh(obj)
    return obj


def delete_field_dictionary(db: Session, obj: models.FieldDictionary):
    db.delete(obj)
    db.commit()


def batch_upsert_field_dictionaries(db: Session, project_id: int, items: list[schemas.FieldDictItemIn], user_id: int | None = None) -> int:
    """批量覆盖式写入：同 key 更新 label，新 key 插入。返回 upsert 条数。"""
    count = 0
    for item in items:
        existing = get_field_dictionary_by_key(db, project_id, item.key)
        if existing:
            existing.label = item.label
            if user_id is not None:
                existing.updated_by = user_id
        else:
            obj = models.FieldDictionary(
                project_id=project_id,
                key=item.key,
                label=item.label,
                created_by=user_id,
                updated_by=user_id,
            )
            db.add(obj)
        count += 1
    db.commit()
    return count


def get_field_dict_map(db: Session, project_id: int) -> dict:
    """返回 {key: label} 映射，供前端运行时查询"""
    rows = db.query(models.FieldDictionary.key, models.FieldDictionary.label).filter(
        models.FieldDictionary.project_id == project_id
    ).all()
    return {r[0]: r[1] for r in rows}


# ============ FileCategory 文件分类 ============
def create_file_category(db: Session, data: schemas.FileCategoryCreate, user_id: int | None = None) -> models.FileCategory:
    obj = models.FileCategory(
        project_id=data.project_id,
        parent_id=data.parent_id,
        name=data.name,
        sort_order=data.sort_order,
        created_by=user_id,
    )
    db.add(obj)
    db.commit()
    db.refresh(obj)
    return obj


def list_file_categories(db: Session, project_id: int) -> list[models.FileCategory]:
    return db.query(models.FileCategory).filter(
        models.FileCategory.project_id == project_id
    ).order_by(models.FileCategory.sort_order, models.FileCategory.id).all()


def update_file_category(db: Session, obj: models.FileCategory, data: schemas.FileCategoryUpdate) -> models.FileCategory:
    payload = data.model_dump(exclude_unset=True)
    for k, v in payload.items():
        setattr(obj, k, v)
    db.commit()
    db.refresh(obj)
    return obj


def delete_file_category(db: Session, obj: models.FileCategory):
    """删除分类：子分类和文件由 cascade=all,delete-orphan 级联处理"""
    db.delete(obj)
    db.commit()


def get_file_category(db: Session, category_id: int) -> models.FileCategory | None:
    return db.query(models.FileCategory).filter(models.FileCategory.id == category_id).first()


# ============ TestFile 测试文件 ============
def get_file(db: Session, file_id: int) -> models.TestFile | None:
    return db.query(models.TestFile).filter(models.TestFile.id == file_id).first()


def get_file_by_sha256(db: Session, project_id: int, sha256: str) -> models.TestFile | None:
    """按项目 + sha256 查找文件（项目内去重）"""
    return db.query(models.TestFile).filter(
        models.TestFile.project_id == project_id,
        models.TestFile.sha256 == sha256,
    ).first()


def list_files(
    db: Session,
    project_id: int,
    category_id: int | None = None,
    keyword: str | None = None,
) -> list[models.TestFile]:
    """列出项目下的文件，支持按分类/名称过滤。"""
    q = db.query(models.TestFile).filter(models.TestFile.project_id == project_id)
    if category_id is not None:
        if category_id == 0:
            # 哨兵值 0 表示"未分类"（category_id IS NULL）
            q = q.filter(models.TestFile.category_id.is_(None))
        else:
            q = q.filter(models.TestFile.category_id == category_id)
    if keyword:
        q = q.filter(models.TestFile.name.like(f"%{keyword}%"))
    return q.order_by(models.TestFile.created_at.desc()).all()


def create_file_record(
    db: Session,
    project_id: int,
    name: str,
    original_name: str,
    content_type: str,
    size: int,
    sha256: str,
    storage_path: str,
    category_id: int | None,
    user_id: int | None,
) -> models.TestFile:
    obj = models.TestFile(
        project_id=project_id,
        category_id=category_id,
        name=name,
        original_name=original_name,
        content_type=content_type,
        size=size,
        sha256=sha256,
        storage_path=storage_path,
        ref_count=1,
        created_by=user_id,
        updated_by=user_id,
    )
    db.add(obj)
    db.commit()
    db.refresh(obj)
    return obj


def update_file(db: Session, obj: models.TestFile, data: schemas.FileUpdateRequest, user_id: int | None = None) -> models.TestFile:
    """更新文件元数据：重命名 / 改分类。

    category_id 通过 model_fields_set 区分两种情况：
    - 请求未携带该字段 → 跳过更新（保持原分类）
    - 显式传 null → 更新为未分类（category_id IS NULL）
    因为 Optional[int]=None 下，未传与传 null 反序列化后都是 None，无法用 is not None 区分。
    """
    if data.name is not None:
        obj.name = data.name
    if "category_id" in data.model_fields_set:
        obj.category_id = data.category_id
    if user_id is not None:
        obj.updated_by = user_id
    db.commit()
    db.refresh(obj)
    return obj


def delete_file(db: Session, obj: models.TestFile) -> bool:
    """删除文件记录：ref_count - 1，归零时删除物理文件。返回是否删除了物理文件。"""
    obj.ref_count -= 1
    delete_physical = obj.ref_count <= 0
    db.delete(obj)
    db.commit()
    return delete_physical
