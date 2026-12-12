"""迁移增量与模型一致（重构路线图批次 3b 补）。

线上的库是「已经迁移过」的：发版时启动流程执行 `alembic upgrade head`，只应用新增的那一段迁移；
迁移完 check_schema 会比对模型与库结构，差了就报 degraded。此前没有任何测试验证「把一个停在
上一个版本的库升到最新之后，结构恰好等于模型」——新迁移漏一列、少一个索引，要等部署完看
健康检查才知道。

做法：先按当前模型建表并标记为最新（全新库的初始化路径就是 create_all + stamp head），
退一格回到上一个版本，再升回来，拿升回来的结构对模型。退一格用的是迁移自己的 downgrade，
所以这里顺带验证了它写得对；整条历史迁移链不能从空库跑通（init_db 的注释里有说明），
不在本测试范围内。

「最新一格 / 上一格」从迁移目录里读，不写死版本号：写死的话每加一格迁移都要来改一次，
忘了的话测的还是上一格。结构与模型比对时带上「是否可空」——迁移里把可空列写成 NOT NULL，
只比列名看不出来，上线后旧代码写不带这一列的行就直接报错。

在内存 SQLite 上跑真实的迁移（env.py 取的是 app.database.engine，换成测试引擎即可）。
"""
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import inspect

from app import database, models

BACKEND = Path(__file__).resolve().parents[1]
# 批次 3b 加的这一列必须可空：发版那一刻旧代码还在往执行记录里写不带这一列的行，回滚时更是
PLAN_RUN_ID = ("plan_run_id", True)
# 最新迁移加的这一列带服务端默认值（NOT NULL + DEFAULT 0）：旧代码（发版那一刻还在跑、重启之前）
# 新建用户时不写这一列——没有默认值的话那一笔插入直接报错
TOKEN_VERSION_DEFAULT = "0"


def _structure(engine):
    """库里的结构：表、列（列名 + 是否可空）、索引（按列）"""
    inspector = inspect(engine)
    tables = set(inspector.get_table_names()) - {"alembic_version"}
    columns = {table: {(column["name"], column["nullable"]) for column in inspector.get_columns(table)}
               for table in tables}
    indexed = {table: {tuple(index["column_names"]) for index in inspector.get_indexes(table)}
               for table in tables}
    return tables, columns, indexed


def _model_structure():
    tables = {table.name for table in models.Base.metadata.sorted_tables}
    columns = {table.name: {(column.name, column.nullable) for column in table.columns}
               for table in models.Base.metadata.sorted_tables}
    indexed = {table.name: {tuple(column.name for column in index.columns)
                            for index in table.indexes} for table in models.Base.metadata.sorted_tables}
    return tables, columns, indexed


def _latest_step(config) -> tuple[str, str]:
    """最新一格迁移和它的上一格。迁移链必须只有一个头——`upgrade head` 遇到分叉是报错的，
    发版就会卡在启动流程上"""
    script = ScriptDirectory.from_config(config)
    heads = script.get_heads()
    assert len(heads) == 1, f"迁移链有多个头，升级时会报错：{heads}"
    head = script.get_revision(heads[0])
    assert isinstance(head.down_revision, str), "最新一格是合并点，本测试要跟着改"
    return head.revision, head.down_revision


class TestMigrationIncrement:
    @pytest.fixture()
    def config(self, make_sqlite_engine, monkeypatch):
        engine = make_sqlite_engine()
        monkeypatch.setattr(database, "engine", engine)      # alembic/env.py 用的是 app.database.engine
        # 配置文件按绝对路径找：从哪个目录起 pytest 都一样
        config = Config(str(BACKEND / "alembic.ini"))
        models.Base.metadata.create_all(engine)              # 全新库的初始化路径：建表 + 标记为最新
        command.stamp(config, "head")
        self.engine = engine
        return config

    def test_a_database_at_the_previous_version_upgrades_to_exactly_the_models(self, config):
        head, previous = _latest_step(config)

        command.downgrade(config, previous)
        downgraded = _structure(self.engine)
        model = _model_structure()
        assert downgraded != model                           # 退回去确实少了东西（downgrade 不是空转）
        # 退一格只做减法：表、列、索引都不多出来
        assert downgraded[0] <= model[0]
        assert all(downgraded[1][table] <= model[1][table] for table in downgraded[0])
        assert all(downgraded[2][table] <= model[2][table] for table in downgraded[0])

        command.upgrade(config, head)

        upgraded = _structure(self.engine)
        assert upgraded == model
        assert PLAN_RUN_ID in upgraded[1]["execution_records"]  # 可空：向前兼容，旧代码不写这一列
        token_version = next(c for c in inspect(self.engine).get_columns("users") if c["name"] == "token_version")
        assert (token_version["nullable"], str(token_version["default"])) == (False, TOKEN_VERSION_DEFAULT)

    def test_existing_projects_get_an_owner_on_upgrade(self, config):
        """加「项目创建人」那一格迁移：有创建人的归创建人，没有的（创建人已经不在了的也算）归第一个管理员"""
        from sqlalchemy import text

        command.downgrade(config, "d0e1f2a3b4c5")          # 加归属之前
        with self.engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO users (id, username, password_hash, role, must_change_password, failed_count) VALUES "
                "(1, 'boss', 'x', 'admin', 0, 0), (3, 'later-admin', 'x', 'admin', 0, 0), (2, 'member', 'x', 'member', 0, 0)"))
            connection.execute(text(
                "INSERT INTO projects (id, name, sort_order, created_by) VALUES "
                "(1, '甲', 0, 2), (2, '乙', 0, NULL), (3, '丙', 0, 99)"))
        command.upgrade(config, "e1f2a3b4c5d6")
        with self.engine.connect() as connection:
            owners = dict(connection.execute(text("SELECT id, owner_id FROM projects")).all())

        assert owners == {1: 2, 2: 1, 3: 1}
