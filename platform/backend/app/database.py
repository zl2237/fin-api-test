"""
SQLAlchemy 引擎与会话工厂（仅支持 MySQL）。

连接参数来自 core/settings.py（DB_HOST / DB_PORT / DB_USER / DB_PASSWORD / DB_NAME / DB_SSL），
本文件不再自己读环境变量。
"""
from sqlalchemy import URL, create_engine, inspect
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .core.settings import settings


def _build_mysql_url() -> URL:
    """MySQL 连接 URL，使用 PyMySQL 驱动（utf8mb4 支持完整 Unicode 与 emoji）。

    URL.create 以结构化字段传参，无需手动 URL 编码——用户名/密码中的
    特殊字符（空格、@、:、%、/ 等）由 SQLAlchemy 正确处理。
    """
    if not settings.db_password:
        raise RuntimeError(
            "[database] 未设置 DB_PASSWORD 环境变量，请配置后重启"
        )
    return URL.create(
        "mysql+pymysql",
        username=settings.db_user,
        password=settings.db_password,  # 原始字符串直接传入，无需转义
        host=settings.db_host,
        port=settings.db_port,
        database=settings.db_name,
        query={"charset": "utf8mb4"},
    )


DATABASE_URL = _build_mysql_url()


def _connect_args() -> dict:
    """TiDB Cloud 等 TLS-only 云数据库：DB_SSL=true 时启用系统 CA 校验的 TLS 连接"""
    if settings.db_ssl:
        import ssl

        return {"ssl": ssl.create_default_context()}
    return {}


# MySQL 连接池配置：避免长连接被 server 端断开（wait_timeout 默认 8h，这里 1h 主动回收）
engine = create_engine(
    DATABASE_URL,
    connect_args=_connect_args(),
    pool_pre_ping=True,      # 取连接前 ping 一下，失效则重建
    pool_recycle=3600,       # 1 小时回收
    pool_size=10,            # 连接池大小
    max_overflow=20,         # 突发可额外创建的连接数
    echo=False,
)

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


class Base(DeclarativeBase):
    """所有 ORM 模型的基类"""


def get_db():
    """FastAPI 依赖：提供数据库会话，请求结束自动关闭"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _register_models() -> None:
    """把全部 ORM 模型注册到 Base.metadata。models 反向依赖本模块的 Base，只能延迟导入。"""
    from . import models  # noqa: F401


def init_db():
    """数据库初始化：智能 Alembic 迁移。

    三种场景自动处理：
    - 旧库（有表无 alembic_version 表）：自动 stamp head，标记当前 schema 到位，不执行 DDL
    - 全新库（无表）：执行 alembic upgrade head，create_all 建表
    - 已迁移库（有 alembic_version 表）：执行 alembic upgrade head，应用增量迁移
    """
    from pathlib import Path

    from alembic.config import Config

    from alembic import command

    _register_models()
    alembic_cfg = Config(str(Path(__file__).parent.parent / "alembic.ini"))
    existing_tables = set(inspect(engine).get_table_names())

    if not existing_tables:
        # 全新库：初始迁移本身即 create_all 全量建表（等于当前模型），
        # 后续增量迁移对其必然重复加列，因此直接建表并 stamp head 跳过迁移链
        Base.metadata.create_all(engine)
        command.stamp(alembic_cfg, "head")
    elif "alembic_version" not in existing_tables:
        # 旧库迁移：已有表但未纳入 Alembic 管理，标记当前为 head，不执行 DDL
        command.stamp(alembic_cfg, "head")
    else:
        # 已迁移库：执行增量迁移
        command.upgrade(alembic_cfg, "head")


# 最近一次结构对账的结果。启动时算一次（迁移跑完之后），/api/health 读它
last_schema_check: dict = {"ok": True, "missing_tables": [], "missing_columns": {}}


def check_schema() -> dict:
    """比对模型与库结构，只找「模型里有、库里没有」的表和列；结果写进 last_schema_check 并返回。

    模型改了却没写迁移时，服务照常启动，要到第一个触达新列的接口才 500（审计 REL-16）。
    启动时对一次账：有出入就记警告日志（带表名、列名）。库里有、模型里没有的表和列
    不算问题（退役列、遗留表）。"""
    _register_models()
    inspector = inspect(engine)
    existing = set(inspector.get_table_names())
    missing_tables: list[str] = []
    missing_columns: dict[str, list[str]] = {}
    for table in Base.metadata.sorted_tables:
        if table.name not in existing:
            missing_tables.append(table.name)
            continue
        db_columns = {column["name"] for column in inspector.get_columns(table.name)}
        absent = sorted(column.name for column in table.columns if column.name not in db_columns)
        if absent:
            missing_columns[table.name] = absent
    result = {"ok": not missing_tables and not missing_columns,
              "missing_tables": missing_tables, "missing_columns": missing_columns}
    last_schema_check.update(result)
    return result
