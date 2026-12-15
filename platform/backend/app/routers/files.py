"""文件中心路由：文件上传 / 列表 / 详情 / 下载 / 预览 / 改名改分类 / 删除 / 批量删除 + 分类 CRUD。

存储约定：
- 物理目录：{UPLOAD_ROOT}/files/{sha256前2位}/{sha256}（默认 backend/uploads/files）
- 去重：同项目同 sha256 复用物理文件，引用计数 +1
- 删除：删的是一份引用。计数大于 1 时只减计数；最后一份删掉时删记录，
  物理文件要到全库再没有记录指向它时才删（别的项目还留着同一份内容的记录时保留）
- 预览：位图图片/PDF 直接流式返回，其他类型仅下载（SVG 只下载）
- 类型：按扩展名定，不信客户端声明的 Content-Type；网页、SVG 不收

路由只解析入参、调 crud、动磁盘；数据库的读写都在 crud/files_center.py。
"""
import logging

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from .. import crud, models, schemas
from ..auth import get_current_user
from ..core.settings import settings
from ..database import get_db
from ..services.file_helpers import (
    FileTooLarge,
    UnsupportedFileType,
    build_storage_path as _build_storage_path,
    digest_and_size as _digest_and_size,
    content_type_for as _content_type_for,
    is_previewable as _is_previewable,
    remove_physical_files as _remove_physical_files,
    resolve_physical_path as _resolve_physical_path,
    store_physical_file as _store_physical_file,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/files", tags=["文件中心"])

_MAX_UPLOAD_SIZE_MB = settings.max_upload_size_mb  # MAX_UPLOAD_SIZE_MB
_MB = 1024 * 1024


# ============ 文件上传 ============
@router.post("/upload", response_model=schemas.FileOut)
def upload_file(
    project_id: int = Query(..., description="所属项目ID"),
    file: UploadFile = File(...),
    category_id: int | None = Query(None, description="分类ID"),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """上传单个文件，sha256 去重，同项目同内容复用物理文件。

    类型按扩展名定，不信客户端声明的 Content-Type：网页和 SVG 不收；认识的扩展名记标准类型，
    其余（含没有扩展名的）按二进制流存。单个文件的大小上限是 MAX_UPLOAD_SIZE_MB（默认 50），
    整个请求体另有一道上限，超了在解析表单时就被拦下（core/body_limit.py）。
    """
    original_name = (file.filename or "").strip() or "unnamed"
    try:
        content_type = _content_type_for(original_name, file.content_type or "")
    except UnsupportedFileType as e:
        raise HTTPException(400, f"不支持上传网页或 SVG 文件（{e.extension}）")

    max_bytes = _MAX_UPLOAD_SIZE_MB * _MB
    if file.size is not None and file.size > max_bytes:      # 已经知道太大：一个字节都不读
        raise HTTPException(400, f"文件过大（超过 {_MAX_UPLOAD_SIZE_MB}MB）")
    try:
        sha256, size = _digest_and_size(file.file, max_bytes)   # 边读边算：不把整个文件读进内存
    except FileTooLarge:
        raise HTTPException(400, f"文件过大（超过 {_MAX_UPLOAD_SIZE_MB}MB）")
    if size == 0:
        raise HTTPException(400, "文件为空")

    # 项目内同 sha256 已存在：引用计数 + 1，不重新落盘
    existing = crud.get_file_by_sha256(db, project_id, sha256)
    if existing:
        crud.register_another_copy(db, existing, user.id)
        crud.fill_audit_names(db, existing)
        return existing

    storage_path = _build_storage_path(sha256)
    physical = _resolve_physical_path(storage_path)

    def write_physical():
        file.file.seek(0)
        _store_physical_file(file.file, physical)

    # 记录写进事务 → 落盘 → 最后提交：项目 / 分类不对时磁盘上还什么都没写
    obj = crud.store_upload(
        db, project_id=project_id, category_id=category_id, name=original_name,
        content_type=content_type, size=size, sha256=sha256,
        storage_path=storage_path, user_id=user.id, write_physical=write_physical,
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
    """预览文件：位图图片/PDF 内嵌展示，其他类型（含 SVG）返回 415 不支持"""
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
    """删一份引用。还有副本时只减计数（消息里说还剩几份）；最后一份删掉时记录消失，
    物理文件在没有别的项目再用它时一并删除"""
    obj = crud.get_file(db, file_id)
    if not obj:
        raise HTTPException(404, "文件不存在")
    name = obj.name
    removal = crud.delete_file(db, obj)

    if removal.copies_left:
        message, physical_removed = f"已删除 1 份副本（还剩 {removal.copies_left} 份）", False
    elif removal.physical_path is None:
        # 记录已经删了，但别的项目还有同一份内容的记录：物理文件留给它
        message, physical_removed = "已删除；别的项目还在用同一份文件，服务器上的文件保留", False
    else:
        message, physical_removed = "已删除", bool(_remove_physical_files([removal.physical_path]))
    crud.log_operation(db, user, "delete", "file", file_id, name)
    return {"message": message, "physical_removed": physical_removed}


# ============ 批量删除（多条件组合：ID/时间/名称/类型/上传人/分类） ============
@router.post("/batch-delete", response_model=schemas.FileBatchDeleteOut,
             response_model_exclude_unset=True)
def batch_delete_files(
    data: schemas.FileBatchDeleteRequest,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """按条件批量删除（AND 组合）。dry_run=True 仅返回命中数与样例（预览）；
    执行删除走与单删相同的引用计数语义：还有副本的只减一份副本（decremented），
    没有副本的删记录（deleted）。physical_removed 是真正从磁盘删掉的文件数。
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

    result = crud.delete_files(db, rows)
    physical_removed = _remove_physical_files(result["physical_paths"])
    crud.log_operation(db, user, "delete", "file", 0,
                       f"批量删除 {result['deleted']} 个文件（条件: {data.model_dump(exclude={'project_id'})}）")
    return {"dry_run": False, "deleted": result["deleted"], "decremented": result["decremented"],
            "physical_removed": physical_removed}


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
    """删除分类，连同子分类。分类里（含子分类）还有文件时拒绝（409）。"""
    obj = crud.get_file_category(db, category_id)
    if not obj:
        raise HTTPException(404, "分类不存在")
    category_id, name = obj.id, obj.name
    crud.delete_file_category(db, obj)
    crud.log_operation(db, user, "delete", "file_category", category_id, name)
    return {"message": "已删除"}
