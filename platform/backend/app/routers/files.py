"""文件中心路由：文件上传/下载/预览/重命名/删除 + 分类 CRUD

存储约定：
- 物理目录：{UPLOAD_ROOT}/files/{sha256前2位}/{sha256}（默认 backend/uploads/files）
- 去重：同项目同 sha256 复用物理文件，ref_count 累加
- 删除：ref_count - 1，归零时删除物理文件
- 预览：图片/PDF 直接流式返回，其他类型仅下载
"""
import hashlib

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from .. import crud, models, schemas
from ..auth import get_current_user
from ..core.settings import settings
from ..database import get_db
from ..services.file_helpers import (
    build_storage_path as _build_storage_path,
)
from ..services.file_helpers import (
    is_previewable as _is_previewable,
)
from ..services.file_helpers import (
    resolve_physical_path as _resolve_physical_path,
)

router = APIRouter(prefix="/api/files", tags=["文件中心"])

_MAX_UPLOAD_SIZE_MB = settings.max_upload_size_mb  # MAX_UPLOAD_SIZE_MB


# ============ 文件上传 ============
@router.post("/upload", response_model=schemas.FileOut)
async def upload_file(
    project_id: int = Query(..., description="所属项目ID"),
    file: UploadFile = File(...),
    category_id: int | None = Query(None, description="分类ID"),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """上传单个文件，sha256 去重，同项目同内容复用物理文件"""
    content = await file.read()
    size = len(content)
    if size > _MAX_UPLOAD_SIZE_MB * 1024 * 1024:
        raise HTTPException(400, f"文件过大（超过 {_MAX_UPLOAD_SIZE_MB}MB）")
    if size == 0:
        raise HTTPException(400, "文件为空")

    sha256 = hashlib.sha256(content).hexdigest()
    content_type = file.content_type or "application/octet-stream"
    original_name = file.filename or "unnamed"

    # 项目内同 sha256 已存在：ref_count + 1，不重新落盘
    existing = crud.get_file_by_sha256(db, project_id, sha256)
    if existing:
        existing.ref_count += 1
        if user is not None:
            existing.updated_by = user.id
        db.commit()
        db.refresh(existing)
        crud.fill_audit_names(db, existing)
        return existing

    # 落盘
    storage_path = _build_storage_path(sha256)
    physical = _resolve_physical_path(storage_path)
    physical.parent.mkdir(parents=True, exist_ok=True)
    if not physical.exists():
        physical.write_bytes(content)

    obj = crud.create_file_record(
        db,
        project_id=project_id,
        name=original_name,
        original_name=original_name,
        content_type=content_type,
        size=size,
        sha256=sha256,
        storage_path=storage_path,
        category_id=category_id,
        user_id=user.id,
    )
    crud.fill_audit_names(db, obj)
    crud.log_operation(db, user, "upload", "file", obj.id, obj.name)
    return obj


# ============ 文件列表/详情 ============
@router.get("", response_model=list[schemas.FileOut])
def list_files(
    project_id: int = Query(..., description="所属项目ID"),
    category_id: int | None = Query(None, description="按分类过滤"),
    keyword: str | None = Query(None, description="按名称模糊搜索"),
    db: Session = Depends(get_db),
    _user: models.User = Depends(get_current_user),
):
    objs = crud.list_files(db, project_id, category_id, keyword)
    crud.fill_audit_names_batch(db, objs)
    return objs


@router.get("/{file_id}", response_model=schemas.FileOut)
def get_file_detail(
    file_id: int,
    db: Session = Depends(get_db),
    _user: models.User = Depends(get_current_user),
):
    obj = crud.get_file(db, file_id)
    if not obj:
        raise HTTPException(404, "文件不存在")
    crud.fill_audit_names(db, obj)
    return obj


# ============ 下载 / 预览 ============
@router.get("/{file_id}/download")
def download_file(
    file_id: int,
    db: Session = Depends(get_db),
    _user: models.User = Depends(get_current_user),
):
    """下载文件：返回原文件名"""
    obj = crud.get_file(db, file_id)
    if not obj:
        raise HTTPException(404, "文件不存在")
    physical = _resolve_physical_path(obj.storage_path)
    if not physical.exists():
        raise HTTPException(404, "物理文件已丢失")
    return FileResponse(
        path=str(physical),
        filename=obj.name,
        media_type=obj.content_type,
    )


@router.get("/{file_id}/preview")
def preview_file(
    file_id: int,
    db: Session = Depends(get_db),
    _user: models.User = Depends(get_current_user),
):
    """预览文件：图片/PDF 内嵌展示，其他类型返回 415 不支持"""
    obj = crud.get_file(db, file_id)
    if not obj:
        raise HTTPException(404, "文件不存在")
    if not _is_previewable(obj.content_type):
        raise HTTPException(415, f"不支持预览的类型：{obj.content_type}")
    physical = _resolve_physical_path(obj.storage_path)
    if not physical.exists():
        raise HTTPException(404, "物理文件已丢失")
    return FileResponse(
        path=str(physical),
        media_type=obj.content_type,
        filename=obj.name,
    )


# ============ 重命名 / 改分类 ============
@router.put("/{file_id}", response_model=schemas.FileOut)
def update_file(
    file_id: int,
    data: schemas.FileUpdateRequest,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    obj = crud.get_file(db, file_id)
    if not obj:
        raise HTTPException(404, "文件不存在")
    obj = crud.update_file(db, obj, data, user.id)
    crud.fill_audit_names(db, obj)
    crud.log_operation(db, user, "update", "file", obj.id, obj.name)
    return obj


# ============ 删除 ============
@router.delete("/{file_id}", response_model=schemas.FileDeleteResultOut)
def delete_file(
    file_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    obj = crud.get_file(db, file_id)
    if not obj:
        raise HTTPException(404, "文件不存在")
    name = obj.name
    storage_path = obj.storage_path
    deleted_physical = crud.delete_file(db, obj)
    if deleted_physical:
        physical = _resolve_physical_path(storage_path)
        try:
            if physical.exists():
                physical.unlink()
        except Exception as e:
            print(f"[文件清理] 删除物理文件失败（忽略）: {e}")
    crud.log_operation(db, user, "delete", "file", file_id, name)
    return {"message": "已删除", "physical_removed": deleted_physical}


# ============ 批量删除（多条件组合：ID/时间/名称/类型/上传人/分类） ============
@router.post("/batch-delete")
def batch_delete_files(
    data: schemas.FileBatchDeleteRequest,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """按条件批量删除（AND 组合）。dry_run=True 仅返回命中数与样例（预览）；
    执行删除走与单删相同的引用计数语义（ref_count-1，归零才清物理文件）。
    至少需要一个过滤条件，防止误清整个项目。"""
    has_cond = any([data.ids, data.category_id is not None, data.name_contains,
                    data.content_type_prefix, data.created_by is not None,
                    data.created_after is not None, data.created_before is not None])
    if not has_cond:
        raise HTTPException(400, "至少需要一个过滤条件（ID/时间/名称/类型/上传人/分类）")

    rows = crud.query_files_for_batch(db, data)
    if data.dry_run:
        return {
            "dry_run": True,
            "count": len(rows),
            "sample": [{"id": r.id, "name": r.name, "content_type": r.content_type,
                        "created_at": str(r.created_at or ""), "ref_count": r.ref_count}
                       for r in rows[:10]],
        }

    result = crud.batch_delete_files(db, rows)
    for storage_path in result["physical_paths"]:
        physical = _resolve_physical_path(storage_path)
        try:
            if physical.exists():
                physical.unlink()
        except Exception as e:  # noqa: BLE001 物理清理失败不阻断批量流程
            print(f"[文件清理] 删除物理文件失败（忽略）: {e}")
    crud.log_operation(db, user, "delete", "file", 0,
                       f"批量删除 {result['deleted']} 个文件（条件: {data.model_dump(exclude={'project_id'})}）")
    return {"dry_run": False, "deleted": result["deleted"],
            "physical_removed": len(result["physical_paths"])}


# ============ 文件分类 CRUD ============
category_router = APIRouter(prefix="/api/file-categories", tags=["文件中心"])


@category_router.get("", response_model=list[schemas.FileCategoryOut])
def list_categories(
    project_id: int = Query(...),
    db: Session = Depends(get_db),
    _user: models.User = Depends(get_current_user),
):
    objs = crud.list_file_categories(db, project_id)
    crud.fill_audit_names_batch(db, objs)
    return objs


@category_router.post("", response_model=schemas.FileCategoryOut)
def create_category(
    data: schemas.FileCategoryCreate,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    obj = crud.create_file_category(db, data, user.id)
    crud.fill_audit_names(db, obj)
    crud.log_operation(db, user, "create", "file_category", obj.id, obj.name)
    return obj


@category_router.put("/{category_id}", response_model=schemas.FileCategoryOut)
def update_category(
    category_id: int,
    data: schemas.FileCategoryUpdate,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    obj = crud.get_file_category(db, category_id)
    if not obj:
        raise HTTPException(404, "分类不存在")
    obj = crud.update_file_category(db, obj, data)
    crud.fill_audit_names(db, obj)
    crud.log_operation(db, user, "update", "file_category", obj.id, obj.name)
    return obj


@category_router.delete("/{category_id}", response_model=schemas.MessageOut)
def delete_category(
    category_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    obj = crud.get_file_category(db, category_id)
    if not obj:
        raise HTTPException(404, "分类不存在")
    crud.log_operation(db, user, "delete", "file_category", obj.id, obj.name)
    crud.delete_file_category(db, obj)
    return {"message": "已删除"}
