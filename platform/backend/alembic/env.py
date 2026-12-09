import logging
from logging.config import fileConfig


from alembic import context

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Interpret the config file for Python logging.
# 只在「进程里还没有别的日志配置」时才做——也就是单独用命令行跑 alembic 的场合。
# 应用启动时 init_db() 会在本进程内走到这里，那时日志已经由 core/logging.setup_logging 配好：
# fileConfig 会把根 logger 的 handler 整个换成这里的（stderr、不脱敏、WARNING 起步），
# 上线之后访问日志一条都不出、带凭证的告警原文落盘（tests/test_startup.py 守着）。
# disable_existing_loggers=False：避免 fileConfig 禁用 uvicorn 等已创建的 logger，
# 否则 startup 调用 init_db() 后 uvicorn 的 access log 不再输出
if config.config_file_name is not None and not logging.getLogger().handlers:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# 复用项目的 database.py 和 models，保证 Alembic 与应用使用同一份连接配置和 Base.metadata
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 加载 .env（与 main.py 一致）
from dotenv import load_dotenv
load_dotenv()

from app.database import engine, Base
from app import models  # noqa: F401  触发所有模型注册到 Base.metadata

target_metadata = Base.metadata

# 使用项目自身的 engine，而不是从 alembic.ini 读 sqlalchemy.url
config.set_main_option("sqlalchemy.url", str(engine.url))


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    connectable = engine

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
