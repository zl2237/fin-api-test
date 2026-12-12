from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from .. import crud, models, schemas
from ..auth import get_current_user, project_owner_id, require_project_manager
from ..core.errors import ResourceInUseError
from ..database import get_db
from ..services import deletion_service
from ..services.file_helpers import remove_physical_files

router = APIRouter(prefix="/api/projects", tags=["项目"])


@router.post("", response_model=schemas.ProjectOut)
def create(data: schemas.ProjectCreate, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    obj = crud.create_project(db, data, user.id)
    crud.fill_audit_names(db, obj)
    crud.log_operation(db, user, "create", "project", obj.id, obj.name)
    return obj


@router.get("", response_model=list[schemas.ProjectOut])
def list_all(created_by: int | None = None, updated_by: int | None = None, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    objs = crud.list_projects(db, created_by, updated_by)
    crud.fill_audit_names_batch(db, objs)
    return objs


@router.get("/{project_id}", response_model=schemas.ProjectOut)
def get_one(project_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    obj = crud.get_project(db, project_id)
    if not obj:
        raise HTTPException(404, "项目不存在")
    crud.fill_audit_names(db, obj)
    return obj


@router.put("/{project_id}", response_model=schemas.ProjectOut)
def update(project_id: int, data: schemas.ProjectUpdate, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """编辑项目。带 owner_id 且和现在的归属不同 = 移交归属，只有管理员能做：
    创建人离职、或要把项目换个人管时用（此前没有任何办法改归属）"""
    obj = crud.get_project(db, project_id)
    if not obj:
        raise HTTPException(404, "项目不存在")
    handed_over = False
    if data.owner_id is not None and data.owner_id != project_owner_id(obj):
        if user.role != "admin":
            raise HTTPException(403, "只有管理员能移交项目")
        handed_over = crud.transfer_owner(db, obj, data.owner_id)
    obj = crud.update_project(db, obj, data, user.id)
    crud.fill_audit_names(db, obj)
    crud.log_operation(db, user, "update", "project", obj.id, obj.name,
                       f"移交给用户 #{data.owner_id}" if handed_over else None)
    return obj


@router.delete("/{project_id}", response_model=schemas.MessageOut)
def delete(project_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """删除项目：只有管理员或项目的创建人能做（此前任何一个成员都能删任何项目）"""
    obj = crud.get_project(db, project_id)
    if not obj:
        raise HTTPException(404, "项目不存在")
    require_project_manager(user, obj, "删除项目")
    project_id, project_name = obj.id, obj.name
    try:
        result = deletion_service.delete_project(db, obj)
    except ResourceInUseError as e:
        # 被其它项目的用例节点引用：整笔拒绝，库中未做任何改动
        raise HTTPException(409, str(e))
    # 数据库已提交；下面两步不属于事务，失败只影响清理：
    # job 漏删时，定时任务下次触发会发现业务行已不存在而自愈移除
    from ..services.scheduler import scheduler_service
    for schedule_id in result.schedule_ids:
        scheduler_service.remove(schedule_id)
    remove_physical_files(result.orphan_files)
    crud.log_operation(db, user, "delete", "project", project_id, project_name)
    return {"message": "已删除"}


@router.post("/reorder", response_model=schemas.ReorderResultOut)
def reorder(data: schemas.ProjectReorderRequest, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    items = [it.model_dump() for it in data.items]
    updated = crud.reorder_projects(db, items, user.id)
    return {"message": f"已更新 {updated} 个项目排序", "updated": updated}
