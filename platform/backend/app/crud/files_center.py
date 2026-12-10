"""文件中心域：文件记录与分类的读写。

物理文件按内容全局共用（files/{sha256 前两位}/{sha256}），记录按「项目 + 内容」各一条：
- 同一项目再传同一份内容：不新建记录，引用计数 +1
- 删除是删一份引用：计数大于 1 时只减计数，记录和物理文件都留着；最后一份被删时删记录——
  物理文件要到全库再没有记录指向它时才删（别的项目还留着同一份内容的记录时必须保留）

此前不是这样（审计 DATA-08）：各项目只看自己这一条，项目 A 删掉一份文件，项目 B 里同一内容的
文件立刻变成「物理文件已丢失」；同一项目重复上传的（计数 2）第一次删除就把记录整条删了，
物理文件成了没人管的孤儿。"""
from collections.abc import Callable
from typing import Any, NamedTuple

from sqlalchemy.orm import Session

from .. import models, schemas
from ..core.errors import AppError, DuplicateError, ResourceInUseError
from .tree import check_parent, descendant_ids

# 两张表名称列的列宽
NAME_MAX = 255
CATEGORY_NAME_MAX = 100


# ============ 查询 ============
def get_file(db: Session, file_id: int) -> models.TestFile | None:
    return db.query(models.TestFile).filter(models.TestFile.id == file_id).first()


def get_file_by_sha256(db: Session, project_id: int, sha256: str) -> models.TestFile | None:
    """按项目 + sha256 查找文件记录（项目内去重）"""
    return db.query(models.TestFile).filter(
        models.TestFile.project_id == project_id,
        models.TestFile.sha256 == sha256,
    ).first()


def list_files(db: Session, project_id: int, category_id: int | None = None,
               keyword: str | None = None) -> list[models.TestFile]:
    """列出项目下的文件，支持按分类 / 名称过滤。"""
    q = db.query(models.TestFile).filter(models.TestFile.project_id == project_id)
    if category_id is not None:
        if category_id == 0:
            # 哨兵值 0 表示「未分类」（category_id IS NULL）
            q = q.filter(models.TestFile.category_id.is_(None))
        else:
            q = q.filter(models.TestFile.category_id == category_id)
    if keyword:
        q = q.filter(models.TestFile.name.like(f"%{keyword}%"))
    return q.order_by(models.TestFile.created_at.desc()).all()


def get_file_category(db: Session, category_id: int) -> models.FileCategory | None:
    return db.query(models.FileCategory).filter(models.FileCategory.id == category_id).first()


def list_file_categories(db: Session, project_id: int) -> list[models.FileCategory]:
    return db.query(models.FileCategory).filter(
        models.FileCategory.project_id == project_id
    ).order_by(models.FileCategory.sort_order, models.FileCategory.id).all()


# ============ 上传 ============
def register_another_copy(db: Session, existing: models.TestFile,
                          user_id: int | None = None) -> models.TestFile:
    """同一项目又传了一份相同内容：引用计数 +1，不新建记录、不重新落盘"""
    existing.ref_count += 1
    if user_id is not None:
        existing.updated_by = user_id
    db.commit()
    return existing


def store_upload(db: Session, *, project_id: int, category_id: int | None, name: str, content_type: str,
                 size: int, sha256: str, storage_path: str, user_id: int | None,
                 write_physical: Callable[[], None]) -> models.TestFile:
    """新内容的上传：记录写进事务 → 落盘 → 最后提交。

    项目、分类不对（不存在，或分类属于别的项目）在第一步就被拦下，磁盘上还什么都没写；
    落盘失败则整体回滚、不留记录。此前先落盘再建记录：项目不存在时回了 409，文件却留在了磁盘上"""
    if category_id is not None:
        category = get_file_category(db, category_id)
        if category is not None and category.project_id != project_id:
            raise AppError("分类不属于这个项目")
    obj = models.TestFile(
        project_id=project_id,
        category_id=category_id,
        name=name,
        original_name=name,
        content_type=content_type,
        size=size,
        sha256=sha256,
        storage_path=storage_path,
        ref_count=1,
        created_by=user_id,
        updated_by=user_id,
    )
    db.add(obj)
    db.flush()                                  # 项目 / 分类不存在：外键在这里报错，还没碰磁盘
    try:
        write_physical()
        db.commit()
    except Exception:
        db.rollback()
        raise
    return obj


# ============ 删除 ============
class FileRemoval(NamedTuple):
    copies_left: int              # 这次删的是一份副本：还剩几份（记录留着）；记录已删时是 0
    physical_path: str | None     # 记录已删、全库再没有记录指向它：可以删的物理路径；否则 None


def _drop_reference(db: Session, obj: models.TestFile) -> tuple[int, str | None]:
    """删一份引用，不提交：还有副本就只减计数；最后一份删记录，交回它的存储路径。
    物理文件删不删，要等记录提交之后再看全库"""
    if (obj.ref_count or 1) > 1:
        obj.ref_count -= 1
        return obj.ref_count, None
    storage_path = obj.storage_path
    db.delete(obj)
    return 0, storage_path


def _paths_nobody_uses(db: Session, storage_paths: list[str]) -> list[str]:
    """这些存储路径里，记录删掉之后全库再没有记录指向的（去重）。调用前先 flush"""
    unique = [path for path in dict.fromkeys(storage_paths) if path]
    if not unique:
        return []
    # 按数据库的口径判「还在用」：MySQL 比较字符串不区分大小写、不看结尾的空格，SQL 认为相等的都算还在用。
    # 回到 Python 再用精确比较筛一遍的话，写法只差大小写 / 空格的记录会被当成没人用——那一步是删盘，宁可保守
    used = {(path or "").strip().lower() for (path,) in db.query(models.TestFile.storage_path)
            .filter(models.TestFile.storage_path.in_(unique)).all()}
    return [path for path in unique if path.strip().lower() not in used]


def delete_file(db: Session, obj: models.TestFile) -> FileRemoval:
    """删一份引用。物理文件由调用方在提交之后删"""
    copies_left, storage_path = _drop_reference(db, obj)
    db.flush()                                  # 记录先从库里拿掉，再看全库还剩谁指向同一个物理文件
    unused = _paths_nobody_uses(db, [storage_path] if storage_path else [])
    db.commit()
    return FileRemoval(copies_left, unused[0] if unused else None)


def delete_files(db: Session, rows: list[models.TestFile]) -> dict:
    """批量删除，与单删同一语义，整批一个事务：任何一条写不进去，整批都不删——不留
    「记录删了一半、已删的物理文件没人清」的状态（此前逐条提交）。
    返回：删掉的记录数、只减了一份副本的记录数、可以删的物理路径（去重）"""
    deleted = decremented = 0
    storage_paths: list[str] = []
    for obj in rows:
        copies_left, storage_path = _drop_reference(db, obj)
        if copies_left:
            decremented += 1
        else:
            deleted += 1
            if storage_path:
                storage_paths.append(storage_path)
    db.flush()
    unused = _paths_nobody_uses(db, storage_paths)
    db.commit()
    return {"deleted": deleted, "decremented": decremented, "physical_paths": unused}


def query_files_for_batch(db: Session, data: schemas.FileBatchDeleteRequest) -> list[models.TestFile]:
    """批量删除候选查询：项目强约束 + 条件 AND 组合（至少一个条件由路由层校验）。"""
    q = db.query(models.TestFile).filter(models.TestFile.project_id == data.project_id)
    if data.ids:
        q = q.filter(models.TestFile.id.in_(data.ids))
    if data.category_id is not None:
        q = q.filter(models.TestFile.category_id == data.category_id)
    if data.name_contains:
        q = q.filter(models.TestFile.name.like(f"%{data.name_contains}%"))
    if data.content_type_prefix:
        q = q.filter(models.TestFile.content_type.like(f"{data.content_type_prefix}%"))
    if data.created_by is not None:
        q = q.filter(models.TestFile.created_by == data.created_by)
    if data.created_after is not None:
        q = q.filter(models.TestFile.created_at >= data.created_after)
    if data.created_before is not None:
        q = q.filter(models.TestFile.created_at <= data.created_before)
    return q.order_by(models.TestFile.id).all()


# ============ 更新 ============
def update_file(db: Session, obj: models.TestFile, data: schemas.FileUpdateRequest,
                user_id: int | None = None) -> models.TestFile:
    """更新文件元数据：改名 / 改分类。

    category_id 通过 model_fields_set 区分两种情况：
    - 请求未携带该字段 → 跳过更新（保持原分类）
    - 显式传 null → 更新为未分类（category_id IS NULL）
    因为 Optional[int]=None 下，未传与传 null 反序列化后都是 None，无法用 is not None 区分。
    """
    if data.name is not None:
        name = data.name.strip()
        if not name:
            raise AppError("文件名不能是空白")
        if len(name) > NAME_MAX:
            raise AppError(f"文件名最长 {NAME_MAX} 个字符")
        obj.name = name
    if "category_id" in data.model_fields_set:
        if data.category_id is not None:
            category = get_file_category(db, data.category_id)
            if category is not None and category.project_id != obj.project_id:
                raise AppError("分类不属于文件所在的项目")     # 挂到别的项目的分类下，分类树里就看不到它了
        obj.category_id = data.category_id                # 分类不存在：外键拦下（409）
    if user_id is not None:
        obj.updated_by = user_id
    db.commit()
    return obj


# ============ 文件分类 ============
def _category_name(name: Any) -> str:
    """分类名称：去掉首尾空白；空白、超过列宽的不要"""
    text = str(name or "").strip()
    if not text:
        raise AppError("分类名称不能是空白")
    if len(text) > CATEGORY_NAME_MAX:
        raise AppError(f"分类名称最长 {CATEGORY_NAME_MAX} 个字符")
    return text


def _check_name_free(db: Session, project_id: int, parent_id: int | None, name: str,
                     *, exclude_id: int | None = None) -> None:
    """同一个项目、同一个上级下不能重名。表上的唯一约束对空的上级不生效（NULL 互不相等），
    顶层分类重名只能在这里拦；它仍是并发创建时的兜底"""
    taken = db.query(models.FileCategory.id).filter(
        models.FileCategory.project_id == project_id,
        models.FileCategory.parent_id.is_(None) if parent_id is None else models.FileCategory.parent_id == parent_id,
        models.FileCategory.name == name,
    )
    if exclude_id is not None:
        taken = taken.filter(models.FileCategory.id != exclude_id)
    if taken.first() is not None:
        raise DuplicateError(f"分类「{name}」已经存在（同一个上级下不能重名）")


def create_file_category(db: Session, data: schemas.FileCategoryCreate,
                         user_id: int | None = None) -> models.FileCategory:
    name = _category_name(data.name)
    check_parent(db, models.FileCategory, project_id=data.project_id, node_id=None,
                 parent_id=data.parent_id, kind="分类")
    _check_name_free(db, data.project_id, data.parent_id, name)
    obj = models.FileCategory(
        project_id=data.project_id,
        parent_id=data.parent_id,
        name=name,
        sort_order=data.sort_order,
        created_by=user_id,
    )
    db.add(obj)
    db.commit()
    return obj


def update_file_category(db: Session, obj: models.FileCategory,
                         data: schemas.FileCategoryUpdate) -> models.FileCategory:
    payload = data.model_dump(exclude_unset=True)
    name = _category_name(payload["name"]) if "name" in payload else obj.name
    parent_id = payload["parent_id"] if "parent_id" in payload else obj.parent_id
    check_parent(db, models.FileCategory, project_id=obj.project_id, node_id=obj.id,
                 parent_id=parent_id, kind="分类")
    if (name, parent_id) != (obj.name, obj.parent_id):
        _check_name_free(db, obj.project_id, parent_id, name, exclude_id=obj.id)
    if "name" in payload:
        obj.name = name
    if "parent_id" in payload:
        obj.parent_id = parent_id
    if "sort_order" in payload:
        obj.sort_order = payload["sort_order"]
    db.commit()
    return obj


def delete_file_category(db: Session, obj: models.FileCategory) -> None:
    """删除分类，连同它的子分类。

    分类里（含子分类）还有文件时拒绝。此前照删：文件记录跟着级联消失，物理文件成了没人管的孤儿，
    引用这些文件的入参也随之失效（审计 DATA-16）"""
    descendants = descendant_ids(db, models.FileCategory, obj.id)
    used = (db.query(models.TestFile.id)
            .filter(models.TestFile.category_id.in_([obj.id, *descendants])).count())
    if used:
        scope = "或它的子分类" if descendants else ""
        raise ResourceInUseError(f"分类「{obj.name}」{scope}里还有 {used} 个文件，请先把这些文件移走或删除")
    # 两条批量语句，不走 ORM 级联：存量里可能有自己指向自己的分类（改动前的接口写得出来），
    # ORM 级联在环上会报循环依赖。先拆掉父子关系再删，和删除项目里的写法一致
    ids = [obj.id, *descendants]
    db.expire_all()                                  # 这些行马上要被删掉：会话里别留着它们的旧状态
    db.query(models.FileCategory).filter(models.FileCategory.id.in_(ids)) \
        .update({models.FileCategory.parent_id: None}, synchronize_session=False)
    db.query(models.FileCategory).filter(models.FileCategory.id.in_(ids)) \
        .delete(synchronize_session=False)
    db.commit()
