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
    """回滚中途失败：恢复那一笔已撤销，接口和用例还是回滚前的样子，版本列表也没有多出东西
    （「回滚前自动快照」和恢复在同一笔事务里）。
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


@router.get("/api/projects/{project_id}/versions", response_model=list[schemas.ProjectVersionSummaryOut])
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
    """把项目的接口、用例、分组恢复成这个版本的样子：还在的原地改回去（id 不变），
    版本之后新增的移除。回滚前自动打一个「回滚前快照」留痕。"""
    v = crud.get_project_version(db, version_id)
    if not v:
        raise HTTPException(404, "版本不存在")
    project = crud.get_project(db, v.project_id)
    if not project:
        raise HTTPException(404, "项目不存在")
    try:
        result = crud.rollback_project_version(db, project, v, user.id)
    except ResourceInUseError as e:
        # 开始之前的检查没过（别的项目的用例绑着这个版本里没有的接口 / 模板、还有执行没结束、
        # 接口编码被别的项目占用）：什么都还没动
        db.rollback()
        raise HTTPException(409, str(e))
    except Exception as e:
        # 回滚中途失败：整笔已撤销（连「回滚前自动快照」一起），项目数据保持原样。
        # 驱动报错和堆栈只进日志，不回给前端
        db.rollback()
        logger.exception("项目 %s 回滚到 v%s 失败", project.id, v.version_no)
        raise RollbackFailed("回滚失败：接口和用例仍是回滚前的样子，版本列表也没有多出东西。"
                             "如持续出现，请联系管理员并提供请求 ID") from e
    # 版本之后新增的用例被移除时，它的定时任务一起删了：调度器里对应的 job 要清掉——整体重载一次，
    # 否则那个 job 每次触发都空转。没有定时任务被删就不重载（重载会让全系统的间隔计时重新开始）
    if result["removed_schedules"]:
        from ..services.scheduler import scheduler_service
        scheduler_service.reload()
    summary = _summary(result)
    crud.log_operation(db, user, "rollback", "project", project.id, f"回滚到 v{v.version_no}：{summary}")
    return {"message": f"已回滚到 v{v.version_no}：{summary}"}


def _summary(result: dict) -> str:
    """回滚结果的一句话：恢复了多少、移除了多少、有没有被别的项目绑着的接口 / 模板"""
    parts = [f"恢复 {result['apis']} 个接口、{result['cases']} 个用例"]
    removed = [f"{result[key]} 个{what}"
               for key, what in (("removed_apis", "接口"), ("removed_cases", "用例")) if result[key]]
    if removed:
        parts.append("移除了版本之后新增的 " + "、".join(removed))
    shared = [f"{result[key]} 个{what}"
              for key, what in (("shared_apis", "接口"), ("shared_templates", "契约模板")) if result[key]]
    if shared:
        parts.append(f"其中 {'、'.join(shared)}被别的项目的用例绑着，对方下次执行即用回滚后的定义")
    return "；".join(parts)


@router.delete("/api/project-versions/{version_id}", response_model=schemas.MessageOut)
def delete_version(version_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    v = crud.get_project_version(db, version_id)
    if not v:
        raise HTTPException(404, "版本不存在")
    crud.delete_project_version(db, v)
    crud.log_operation(db, user, "delete", "project_version", v.id, f"v{v.version_no}")
    return {"message": "已删除"}
