"""接口定义域：接口与接口分组的写入——单个新增、批量新增、更新、批量移动、字段的全量覆盖。

批量新增整批一个事务、一次提交：任何一个出错，整批都不保存。此前批量导入是逐个新增、
逐个提交——第 2 个出错时第 1 个已经入库，接口导入了一半，还不告诉用户（审计 DATA-10）。

接口的分组、分组的上级都必须属于同一个项目（外键拦不下「存在但属于别的项目」，此前照收：
接口挂到了别的项目的分组下，分组树里看不到它）。"""
from sqlalchemy.orm import Session

from .. import models, schemas
from ..core.errors import AppError
from .tree import check_parent


def _own_group(db: Session, group_id: int | None, project_id: int | None) -> None:
    """接口的分组必须是接口所在项目的分组"""
    if group_id is None:
        return
    group = db.get(models.ApiGroup, group_id)
    if group is not None and group.project_id != project_id:
        raise AppError("分组不属于接口所在的项目")       # 不存在的分组留给外键拦（409）


def set_api_fields(db: Session, api_id: int, fields: list[dict]) -> None:
    """全量覆盖接口的请求字段。不提交，由调用方的事务决定"""
    db.query(models.ApiField).filter(models.ApiField.api_id == api_id).delete()
    for idx, f in enumerate(fields):
        db.add(models.ApiField(
            api_id=api_id,
            key=f["key"],
            label=f.get("label"),
            field_type=f.get("field_type", "string"),
            required=f.get("required", False),
            default_value=f.get("default_value"),
            remark=f.get("remark"),
            sort_order=f.get("sort_order", idx),
        ))


def add_api(db: Session, data: schemas.ApiCreate, user_id: int | None = None) -> models.ApiDefinition:
    """把一个接口（定义 + 字段）加进当前事务，不提交"""
    _own_group(db, data.group_id, data.project_id)
    payload = data.model_dump()
    fields = payload.pop("fields", [])
    payload["created_by"] = user_id
    payload["updated_by"] = user_id
    obj = models.ApiDefinition(**payload)
    db.add(obj)
    db.flush()                              # 取 obj.id 给字段行关联
    set_api_fields(db, obj.id, fields)
    return obj


def create_api(db: Session, data: schemas.ApiCreate, user_id: int | None = None) -> models.ApiDefinition:
    """新增一个接口（定义 + 字段），一次提交。此前定义先提交一次、字段再提交一次"""
    obj = add_api(db, data, user_id)
    db.commit()
    return obj


def create_apis(db: Session, datas: list[schemas.ApiCreate],
                user_id: int | None = None) -> list[models.ApiDefinition]:
    """批量新增接口：整批一个事务、一次提交。任何一个出错，整批都不保存（回滚后把异常原样抛出）"""
    try:
        objs = [add_api(db, data, user_id) for data in datas]
        db.commit()
    except Exception:
        db.rollback()
        raise
    return objs


def update_api(db: Session, api: models.ApiDefinition, data: schemas.ApiUpdate,
               user_id: int | None = None) -> models.ApiDefinition:
    """更新接口：带的字段才改；带了 fields 就全量覆盖字段。"""
    payload = data.model_dump(exclude_unset=True)
    fields = payload.pop("fields", None)
    _own_group(db, payload.get("group_id"), api.project_id)
    for k, v in payload.items():
        setattr(api, k, v)
    if user_id is not None:
        api.updated_by = user_id
    db.commit()
    if fields is not None:
        set_api_fields(db, api.id, fields)
        db.commit()
    db.refresh(api)
    return api


def batch_move_apis(db: Session, api_ids: list[int], group_id: int | None,
                    user_id: int | None = None) -> int:
    """批量移动接口到指定分组，返回受影响行数。移动是更新，记更新人。

    目标分组必须属于这些接口所在的项目。此前不查——接口照移，挂到了别的项目的分组下"""
    if not api_ids:
        return 0
    if group_id is not None:
        group = db.get(models.ApiGroup, group_id)
        if group is not None:
            moved = (db.query(models.ApiDefinition.id, models.ApiDefinition.project_id)
                     .filter(models.ApiDefinition.id.in_(api_ids)).all())
            # 在 Python 里比较：没有项目的接口（project_id 为空）同样不属于任何一个项目的分组
            if any(project_id != group.project_id for _, project_id in moved):
                raise AppError("目标分组不属于接口所在的项目")
    values: dict = {models.ApiDefinition.group_id: group_id}
    if user_id is not None:
        values[models.ApiDefinition.updated_by] = user_id
    updated = (db.query(models.ApiDefinition).filter(models.ApiDefinition.id.in_(api_ids))
               .update(values, synchronize_session=False))     # 分组不存在：外键在这里报（409）
    db.commit()
    return updated


# ============ 接口分组 ============
def create_api_group(db: Session, data: schemas.ApiGroupCreate) -> models.ApiGroup:
    check_parent(db, models.ApiGroup, project_id=data.project_id, node_id=None,
                 parent_id=data.parent_id, kind="分组")
    obj = models.ApiGroup(**data.model_dump())
    db.add(obj)
    db.commit()
    db.refresh(obj)
    return obj


def update_api_group(db: Session, group: models.ApiGroup,
                     data: schemas.ApiGroupUpdate) -> models.ApiGroup:
    """上级必须是同一个项目的分组，不能是自己或自己的后代。此前都照收"""
    payload = data.model_dump(exclude_unset=True)
    if "parent_id" in payload:
        check_parent(db, models.ApiGroup, project_id=group.project_id, node_id=group.id,
                     parent_id=payload["parent_id"], kind="分组")
    for k, v in payload.items():
        setattr(group, k, v)
    db.commit()
    db.refresh(group)
    return group
