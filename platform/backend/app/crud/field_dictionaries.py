"""字段字典域：项目级「英文字段名 → 中文含义」的读写。"""
from sqlalchemy.orm import Session

from .. import models, schemas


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
    """批量覆盖式写入：同 key 更新 label，新 key 插入。返回落库的条数（按 key 去重后）。

    一批里同一个 key 出现多次时按后者为准。此前会话不自动 flush，循环里认不出这一批刚加进去的行：
    同一个新 key 出现两次就插两条，撞上唯一约束，整批 409「数据不满足约束条件」"""
    count = 0
    latest = {item.key: item for item in items}
    for item in latest.values():
        existing = get_field_dictionary_by_key(db, project_id, item.key)
        if existing:
            existing.label = item.label
            existing.value_map = item.value_map
            if user_id is not None:
                existing.updated_by = user_id
        else:
            obj = models.FieldDictionary(
                project_id=project_id,
                key=item.key,
                label=item.label,
                value_map=item.value_map,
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


def get_field_dict_value_maps(db: Session, project_id: int) -> dict:
    """返回 {key: value_map}（仅配置了值映射的条目），供参数编辑器内联 translate 映射"""
    rows = db.query(models.FieldDictionary.key, models.FieldDictionary.value_map).filter(
        models.FieldDictionary.project_id == project_id,
        models.FieldDictionary.value_map.isnot(None),
    ).all()
    return {r[0]: r[1] for r in rows if r[1]}
