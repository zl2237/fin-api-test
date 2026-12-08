"""复制 / 组合 / 拆分时的绑定与配置保全（质量与可靠性审计 D5，以及环境复制丢配置）。

节点级环境绑定（跨系统编排：节点指向接口所属项目的环境）与契约模板绑定，
此前在重建节点配置时只拷了 5 个字段而丢失：跨系统用例的副本里，原本指向
另一项目环境的节点会回落到用例环境 / 默认环境，请求打到错误的系统。
拆分更严重：原用例留驻节点的绑定也会被清空。

在开启外键约束的 SQLite 上验证（环境、模板都是外键，绑定必须指向真实存在的行）。
"""
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import models
from app.crud import legacy
from app.services.case_combine_service import combine_cases, split_case


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)

    @event.listens_for(engine, "connect")
    def _enforce_foreign_keys(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    models.Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


@pytest.fixture()
def user(db):
    u = models.User(username="alice", password_hash="x", name="Alice", role="admin")
    db.add(u)
    db.commit()
    return u


def _node_env_fixture(db):
    """本项目（原生环境 + 接口 + 模板）与另一个项目（节点级环境），以及一个跨系统用例。

    跨系统用例的两个节点：n1 绑定另一项目的环境，n2 绑定本项目的契约模板。"""
    home = models.Project(name="本系统")
    db.add(home)
    db.flush()
    native_env = models.Environment(project_id=home.id, name="test", base_url="http://home")
    api = models.ApiDefinition(project_id=home.id, name="下单", code="order_create", path="/order")
    db.add(native_env)
    db.add(api)
    db.flush()
    tpl = models.ApiContractTemplate(api_id=api.id, name="精简", field_keys=["bl_no"])
    db.add(tpl)
    db.flush()

    other = models.Project(name="对方系统")
    db.add(other)
    db.flush()
    other_env = models.Environment(project_id=other.id, name="prod", base_url="http://other")
    db.add(other_env)
    db.flush()

    case = models.TestCase(project_id=home.id, name="跨系统链路", env_id=native_env.id,
                           dag_config={"nodes": [{"id": "n1"}, {"id": "n2"}], "edges": []})
    db.add(case)
    db.flush()
    db.add(models.CaseNodeConfig(case_id=case.id, node_id="n1", api_id=api.id, env_id=other_env.id))
    db.add(models.CaseNodeConfig(case_id=case.id, node_id="n2", api_id=api.id, contract_template_id=tpl.id))
    db.commit()
    return SimpleNamespace(home=home, other_env_id=other_env.id, tpl_id=tpl.id, case=case)


def _bindings(db, case_id: int) -> dict:
    return {
        n.node_id: (n.env_id, n.contract_template_id)
        for n in db.query(models.CaseNodeConfig).filter(models.CaseNodeConfig.case_id == case_id)
    }


class TestCopyTestcase:
    def test_copy_keeps_node_env_and_contract_template_bindings(self, db):
        fx = _node_env_fixture(db)

        copied = legacy.copy_testcase(db, fx.case)

        assert _bindings(db, copied.id) == {"n1": (fx.other_env_id, None), "n2": (None, fx.tpl_id)}
        assert copied.env_id == fx.case.env_id  # 用例级绑定照旧


class TestCombineCases:
    def test_combined_nodes_keep_their_bindings(self, db, user):
        fx = _node_env_fixture(db)
        second = models.TestCase(project_id=fx.home.id, name="第二段",
                                 dag_config={"nodes": [{"id": "n1"}], "edges": []})
        db.add(second)
        db.flush()
        api_id = db.query(models.ApiDefinition).first().id
        db.add(models.CaseNodeConfig(case_id=second.id, node_id="n1", api_id=api_id,
                                     contract_template_id=fx.tpl_id))
        db.commit()

        combined = combine_cases(db, [fx.case.id, second.id], "组合用例", None, user.id)

        assert _bindings(db, combined.id) == {
            f"c{fx.case.id}_n1": (fx.other_env_id, None),
            f"c{fx.case.id}_n2": (None, fx.tpl_id),
            f"c{second.id}_n1": (None, fx.tpl_id),
        }


class TestSplitCase:
    def test_split_keeps_bindings_on_both_new_and_remaining_nodes(self, db, user):
        """抽走 n2：新用例的 n2 保留模板绑定；原用例留驻的 n1 保留节点环境绑定。"""
        fx = _node_env_fixture(db)

        new_case, updated = split_case(db, fx.case.id, ["n2"], "拆出的用例", None, user.id)

        assert _bindings(db, new_case.id) == {"n2": (None, fx.tpl_id)}
        assert _bindings(db, updated.id) == {"n1": (fx.other_env_id, None)}


class TestCopyEnvironment:
    def test_copy_carries_timeout_retry_and_success_codes(self, db):
        """副本静默回到默认值（15 秒 / 不重试 / 成功码 200）会让目标系统的请求全部被判业务失败"""
        env = models.Environment(project_id=None, name="prod", base_url="http://sut",
                                 success_codes="1", timeout=60, node_retry_count=2, node_retry_interval=3,
                                 is_default=True)
        db.add(env)
        db.commit()

        copied = legacy.copy_environment(db, env)

        assert (copied.success_codes, copied.timeout) == ("1", 60)
        assert (copied.node_retry_count, copied.node_retry_interval) == (2, 3)
        assert copied.is_default is False
        assert copied.name == "prod_copy"
