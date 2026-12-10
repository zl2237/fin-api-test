"""接口定义域：接口的写入——单个新增、批量新增、字段的全量覆盖。

批量新增整批一个事务、一次提交：任何一个出错，整批都不保存。此前批量导入是逐个新增、
逐个提交——第 2 个出错时第 1 个已经入库，接口导入了一半，还不告诉用户（审计 DATA-10）。"""
from sqlalchemy.orm import Session

from .. import models, schemas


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
