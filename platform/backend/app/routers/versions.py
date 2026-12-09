import logging

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from .. import crud, models, schemas
from ..auth import get_current_user
from ..core.errors import AppError, ResourceInUseError
from ..database import get_db

logger = logging.getLogger(__name__)

router = APIRouter(tags=["项目版本"])


class RollbackFailed(AppError):
    """回滚中途失败：重建那一笔已撤销，接口和用例还是回滚前的样子。
    只有「回滚前自动快照」留在了版本列表里——它在重建之前就已提交（并入同一笔事务排在批次 4，DATA-14）。
    数据库的原始报错只进服务端日志，响应里是通用文案和可检索的请求 ID（安全审计 REL-15）"""

    status_code = 500
    code = "rollback_failed"


@router.post("/api/projects/{project_id}/versions", response_model=schemas.ProjectVersionOut)
def create_version(
    project_id: int,
    data: schemas.ProjectVersionCreate,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """手动生成项目版本快照（接口+用例，不含环境）"""
    project = crud.get_project(db, project_id)
    if not project:
        raise HTTPException(404, "项目不存在")
    v = crud.create_project_version(db, project_id, data.name, data.description, user.id)
    crud.fill_version_audit_names(db, [v])
    crud.log_operation(db, user, "create", "project_version", v.id, f"{project.name} v{v.version_no}")
    return v


@router.get("/api/projects/{project_id}/versions")
def list_versions(
    project_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """项目版本列表（按版本号倒序，不含 snapshot 大字段以减小响应体积）"""
    project = crud.get_project(db, project_id)
    if not project:
        raise HTTPException(404, "项目不存在")
    versions = crud.list_project_versions(db, project_id)
    crud.fill_version_audit_names(db, versions)
    # 列表不返回 snapshot 大字段
    return [
        {
            "id": v.id,
            "project_id": v.project_id,
            "version_no": v.version_no,
            "name": v.name,
            "description": v.description,
            "created_by": v.created_by,
            "created_by_name": getattr(v, "created_by_name", None),
            "created_at": v.created_at,
        }
        for v in versions
    ]


@router.get("/api/project-versions/{version_id}", response_model=schemas.ProjectVersionOut)
def get_version(version_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    v = crud.get_project_version(db, version_id)
    if not v:
        raise HTTPException(404, "版本不存在")
    crud.fill_version_audit_names(db, [v])
    return v


@router.get("/api/project-versions/{version_id}/diff", response_model=schemas.ProjectVersionDiff)
def diff_version(
    version_id: int,
    target_id: int = Query(..., description="对比目标版本ID"),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """对比两个项目版本：返回各类资源的 added/removed/modified"""
    base = crud.get_project_version(db, version_id)
    if not base:
        raise HTTPException(404, "基础版本不存在")
    target = crud.get_project_version(db, target_id)
    if not target:
        raise HTTPException(404, "对比目标版本不存在")
    if base.project_id != target.project_id:
        raise HTTPException(400, "两个版本不属于同一项目，无法对比")
    crud.fill_version_audit_names(db, [base, target])
    diff = crud.diff_project_versions(base, target)
    return schemas.ProjectVersionDiff(
        base=schemas.ProjectVersionOut.model_validate(base),
        target=schemas.ProjectVersionOut.model_validate(target),
        diff=diff,
    )


@router.post("/api/project-versions/{version_id}/rollback", response_model=schemas.MessageOut)
def rollback_version(version_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """硬回滚项目到指定版本：删当前所有接口/用例/分组，用快照重建。
    回滚前自动打一个"回滚前快照"留痕，确保可恢复。"""
    v = crud.get_project_version(db, version_id)
    if not v:
        raise HTTPException(404, "版本不存在")
    project = crud.get_project(db, v.project_id)
    if not project:
        raise HTTPException(404, "项目不存在")
    try:
        crud.rollback_project_version(db, project, v, user.id)
    except ResourceInUseError as e:
        # 契约模板被其它项目的用例节点引用：整笔回滚已撤销
        db.rollback()
        raise HTTPException(409, str(e))
    except Exception as e:
        # 回滚中途失败（多半撞了数据约束）：整笔已撤销，项目数据保持原样。
        # 驱动报错和堆栈只进日志，不回给前端
        db.rollback()
        logger.exception("项目 %s 回滚到 v%s 失败", project.id, v.version_no)
        raise RollbackFailed("回滚失败：接口和用例仍是回滚前的样子（版本列表里会多出一个「回滚前自动快照」，"
                             "可以删掉）。如持续出现，请联系管理员并提供请求 ID") from e
    # 回滚会删掉定时任务、再用新 id 重建：调度器里的 job 还挂在旧 id 上（每次触发空转），
    # 新任务没有 job。整体重载一次（清孤儿 job、注册新任务），否则回滚后定时任务要等到重启才恢复
    from ..services.scheduler import scheduler_service
    scheduler_service.reload()
    crud.log_operation(db, user, "rollback", "project", project.id, f"回滚到 v{v.version_no}")
    return {"message": f"已回滚到 v{v.version_no}"}


@router.delete("/api/project-versions/{version_id}", response_model=schemas.MessageOut)
def delete_version(version_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    v = crud.get_project_version(db, version_id)
    if not v:
        raise HTTPException(404, "版本不存在")
    crud.delete_project_version(db, v)
    crud.log_operation(db, user, "delete", "project_version", v.id, f"v{v.version_no}")
    return {"message": "已删除"}
