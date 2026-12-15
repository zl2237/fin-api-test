"""健康检查（重构路线图批次 1）。

GET /api/health 免登录：部署脚本在重启后请求它，失败即判定部署失败；Render 的健康检查
路径也指向这里。

这个接口谁都能访问，所以响应里只放状态和计数——表名、列名只进日志，不进响应
（否则等于把库结构交给任何路过的人）。

状态：
- ok       数据库可用，模型与库结构一致
- executor：执行主管的排队 / 在跑条数（执行主管关闭时为 mode=legacy）
- degraded 数据库可用，但模型与库结构有出入（迁移没跑到最新）：返回 200，部署不算失败，
           但问题要在日志和监控里看得见
- down     数据库不可用：返回 503，部署判失败
"""
import logging

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from .. import schemas
from ..core import APP_VERSION
from ..core.settings import settings
from ..database import engine, last_schema_check
from ..runtime.launch import get_supervisor
from ..services.scheduler import scheduler_service

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["健康检查"])


def _db_state() -> str:
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except SQLAlchemyError as e:
        logger.error("健康检查：数据库不可用：%s", e)
        return "error"
    return "ok"


def _scheduler_state() -> str:
    if not scheduler_service.available:
        return "unavailable"  # 没装 APScheduler：定时功能整体关闭，其余功能不受影响
    return "running" if scheduler_service.running else "stopped"


def _pool_state() -> dict:
    pool = engine.pool
    size = getattr(pool, "size", None)
    checked_out = getattr(pool, "checkedout", None)
    return {"size": size() if callable(size) else None,
            "checked_out": checked_out() if callable(checked_out) else None}


def _executor_state() -> dict:
    """执行主管的排队 / 在跑计数。只给数字：健康检查免登录，不暴露具体是哪些用例"""
    if not settings.execution_supervisor:
        return {"mode": "legacy"}
    return {"mode": "supervisor", **get_supervisor().stats()}


@router.get("/health", response_model=schemas.HealthOut)
def health():
    db = _db_state()
    schema_ok = bool(last_schema_check.get("ok", True))
    status = "down" if db != "ok" else ("degraded" if not schema_ok else "ok")
    missing_columns = last_schema_check.get("missing_columns", {})
    return JSONResponse(
        status_code=503 if status == "down" else 200,
        content={
            "status": status,
            "version": APP_VERSION,
            "db": db,
            "scheduler": _scheduler_state(),
            "executor": _executor_state(),
            "pool": _pool_state(),
            "schema": {
                "ok": schema_ok,
                "missing_tables": len(last_schema_check.get("missing_tables", [])),
                "missing_columns": sum(len(columns) for columns in missing_columns.values()),
            },
        },
    )
