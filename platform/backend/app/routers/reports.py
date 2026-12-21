from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy.orm import Session

from .. import crud, models, schemas
from ..auth import get_current_user
from ..database import get_db
from ..services.report_export import (BATCH_MAX, REPORT_FIELDS, export_batch_excel,
                                      export_report_html, export_steps_csv)

router = APIRouter(prefix="/api/reports", tags=["报告"])

XLSX_MEDIA = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _parse_fields(raw: str | None, list_fields: list[str] | None) -> list[str] | None:
    """要素自选解析与白名单校验：单条导出走逗号分隔字符串，批量走列表；非法值 400。"""
    if list_fields is None and not raw:
        return None
    parts = list_fields if list_fields is not None else [p.strip() for p in (raw or "").split(",") if p.strip()]
    unknown = [p for p in parts if p not in REPORT_FIELDS]
    if unknown:
        raise HTTPException(400, f"不支持的导出要素：{'、'.join(unknown)}（可选：{'、'.join(REPORT_FIELDS)}）")
    return parts or None


@router.get("/executions/{exec_id}", response_model=schemas.ExecutionRecordOut)
def get_report(exec_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """获取完整执行报告（含 steps + assertions）"""
    obj = crud.get_execution(db, exec_id)
    if not obj:
        raise HTTPException(404, "执行记录不存在")
    crud.fill_audit_names(db, obj)
    crud.fill_exec_names(db, obj)
    return obj


@router.get("/executions/{exec_id}/export")
def export_report(exec_id: int, format: str = Query("csv", pattern="^(csv|html)$"),
                  fields: str = Query("", description="要素自选（逗号分隔）：request,response,assertions,extract；空=全量"),
                  db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """导出执行报告（csv=Excel 兼容表格；html=自包含单文件报告）。
    fields 控制表格列（base 列恒在），HTML 报告恒为全量。"""
    obj = crud.get_execution(db, exec_id)
    if not obj:
        raise HTTPException(404, "执行记录不存在")
    crud.fill_audit_names(db, obj)
    crud.fill_exec_names(db, obj)
    field_list = _parse_fields(fields, None)
    if format == "html":
        content = export_report_html(obj, obj.steps or []).encode("utf-8")
        media, ext = "text/html; charset=utf-8", "html"
    else:
        content = export_steps_csv(obj.steps or [], field_list).encode("utf-8")
        media, ext = "text/csv; charset=utf-8", "csv"
    filename = f"report_{exec_id}.{ext}"
    return Response(
        content=content,
        media_type=media,
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@router.post("/executions/export-batch")
def export_batch(data: schemas.ReportBatchExportIn,
                 db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """批量导出执行报告为一个 xlsx：首个 sheet「汇总」每条执行一行统计，
    其后每条执行一个明细 sheet（列随 fields 自选，与单条 CSV 同规格）。"""
    if not data.ids:
        raise HTTPException(400, "请先勾选要导出的执行记录")
    if len(data.ids) > BATCH_MAX:
        raise HTTPException(400, f"一次最多导出 {BATCH_MAX} 条执行记录，请分批导出")
    field_list = _parse_fields(None, data.fields)
    records = []
    missing = []
    for eid in data.ids:
        obj = crud.get_execution(db, eid)
        if not obj:
            missing.append(eid)
            continue
        crud.fill_audit_names(db, obj)
        crud.fill_exec_names(db, obj)
        records.append(obj)
    if missing:
        raise HTTPException(404, f"执行记录不存在：{'、'.join(map(str, missing))}")
    content = export_batch_excel(records, field_list)
    filename = f"report_batch_{datetime.now():%Y%m%d_%H%M%S}.xlsx"
    return Response(
        content=content,
        media_type=XLSX_MEDIA,
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )
