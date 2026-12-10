"""迁移增量与模型一致（重构路线图批次 3b 补）。

线上的库是「已经迁移过」的：发版时启动流程执行 `alembic upgrade head`，只应用新增的那一段迁移；
迁移完 check_schema 会比对模型与库结构，差了就报 degraded。此前没有任何测试验证「把一个停在
上一个版本的库升到最新之后，结构恰好等于模型」——新迁移漏一列、少一个索引，要等部署完看
健康检查才知道。

做法：先按当前模型建表并标记为最新（全新库的初始化路径就是 create_all + stamp head），
退一格回到上一个版本，再升回来，拿升回来的结构对模型。退一格用的是迁移自己的 downgrade，
所以这里顺带验证了它写得对；整条历史迁移链不能从空库跑通（init_db 的注释里有说明），
不在本测试范围内。

在内存 SQLite 上跑真实的迁移（env.py 取的是 app.database.engine，换成测试引擎即可）。
"""
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect

from app import database, models

HEAD = "c9d4e6f8a0b1"      # 执行记录的方案运行标识
PREVIOUS = "b7c8d9e0f1a2"


def _structure(engine):
    inspector = inspect(engine)
    tables = set(inspector.get_table_names()) - {"alembic_version"}
    columns = {table: {column["name"] for column in inspector.get_columns(table)} for table in tables}
    indexed = {table: {tuple(index["column_names"]) for index in inspector.get_indexes(table)} for table in tables}
    return tables, columns, indexed


def _model_structure():
    tables = {table.name for table in models.Base.metadata.sorted_tables}
    columns = {table.name: {column.name for column in table.columns} for table in models.Base.metadata.sorted_tables}
    indexed = {table.name: {tuple(column.name for column in index.columns)
                            for index in table.indexes} for table in models.Base.metadata.sorted_tables}
    return tables, columns, indexed


class TestMigrationIncrement:
    @pytest.fixture()
    def config(self, make_sqlite_engine, monkeypatch):
        engine = make_sqlite_engine()
        monkeypatch.setattr(database, "engine", engine)      # alembic/env.py 用的是 app.database.engine
        config = Config("alembic.ini")
        models.Base.metadata.create_all(engine)              # 全新库的初始化路径：建表 + 标记为最新
        command.stamp(config, "head")
        self.engine = engine
        return config

    def test_a_database_at_the_previous_version_upgrades_to_exactly_the_models(self, config):
        command.downgrade(config, PREVIOUS)
        tables, columns, indexed = _structure(self.engine)
        assert "plan_run_id" not in columns["execution_records"]      # 退回去确实少了这一列

        command.upgrade(config, HEAD)

        assert _structure(self.engine) == _model_structure()
