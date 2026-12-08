"""版本回滚回归（质量与可靠性审计 D3 / D6）。

回滚此前有三处会失败或丢数据：
- `DELETE FROM suite_members`：死表只存在于走过旧迁移的存量库里。按当前模型新建的库
  （全新部署走 create_all 后直接 stamp）没有这张表，回滚一律报「表不存在」而失败
- 契约模板不在快照里，删除接口前也不处理：项目里只要有任何一个契约模板，
  外键就挡住整次回滚
- 快照不含用例的执行环境、节点的环境绑定与模板绑定：回滚出来的用例全部「未绑定环境」，
  跨系统节点回落到默认环境

全部在开启外键约束的 SQLite 上验证。

跨系统编排（别的项目的用例节点引用了本项目的接口 / 模板，或本项目的节点引用了别项目的接口）：
- 被引用的项目不能回滚：要删掉全部接口再重建。此前撞外键报 500，还先留下一个「回滚前自动快照」
- 本项目节点绑定的对方接口：回滚不重建对方接口，绑定原样保留。此前一律被置成「未绑定接口」
"""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event, inspect as sa_inspect, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import models
from app.core.errors import ResourceInUseError
from app.crud import versions
from app.routers import versions as versions_router
from app.services.deletion_service import delete_environment
from app.services.scheduler import scheduler_service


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


def _seed(db):
    """项目里有 1 个用例时打了版本 v1，之后又新增了一个用例"""
    project = models.Project(name="订单系统")
    db.add(project)
    db.flush()
    kept = models.TestCase(project_id=project.id, name="版本里的用例",
                           dag_config={"nodes": [{"id": "n1"}], "edges": []})
    db.add(kept)
    db.flush()
    db.add(models.CaseNodeConfig(case_id=kept.id, node_id="n1"))
    db.commit()
    version = versions.create_project_version(db, project.id, "v1", "首个版本")
    db.add(models.TestCase(project_id=project.id, name="版本之后新增的用例",
                           dag_config={"nodes": [], "edges": []}))
    db.commit()
    return project, version


def _rich_project(db):
    """接口 + 契约模板；用例绑定了执行环境，两个节点分别绑定了另一个环境、契约模板；另有定时任务。
    打完版本 v1 后把模板删掉、绑定全部解除、定时任务删掉——回滚应当把这些都恢复回来。"""
    home = models.Project(name="本系统")
    db.add(home)
    db.flush()
    native = models.Environment(project_id=home.id, name="test", base_url="http://home")
    api = models.ApiDefinition(project_id=home.id, name="下单", code="order_create", path="/order")
    db.add(native)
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
    case = models.TestCase(project_id=home.id, name="跨系统链路", env_id=native.id,
                           dag_config={"nodes": [{"id": "n1"}, {"id": "n2"}], "edges": []})
    db.add(case)
    db.flush()
    db.add(models.CaseNodeConfig(case_id=case.id, node_id="n1", api_id=api.id, env_id=other_env.id))
    db.add(models.CaseNodeConfig(case_id=case.id, node_id="n2", api_id=api.id, contract_template_id=tpl.id))
    schedule = models.TestSchedule(case_id=case.id, env_id=native.id, schedule_type="daily",
                                   daily_time="08:30", created_by=1)
    db.add(schedule)
    db.commit()
    ids = dict(home_id=home.id, native_env_id=native.id, other_env_id=other_env.id,
               tpl_id=tpl.id, schedule_id=schedule.id)
    version = versions.create_project_version(db, home.id, "v1", "完整状态")

    case.env_id = None
    for node in db.query(models.CaseNodeConfig).filter(models.CaseNodeConfig.case_id == case.id):
        node.env_id = None
        node.contract_template_id = None
    db.flush()
    # 节点的模板绑定先解除才能删模板（外键约束正是开着的原因）
    db.query(models.ApiContractTemplate).filter(models.ApiContractTemplate.id == tpl.id).delete()
    db.query(models.TestSchedule).filter(models.TestSchedule.id == schedule.id).delete()
    db.commit()
    project = db.query(models.Project).filter(models.Project.id == home.id).one()
    return project, version, ids


def _two_projects(db):
    """本系统、对方系统各有一个接口（用例由各测试自己建）"""
    home = models.Project(name="本系统")
    other = models.Project(name="对方系统")
    db.add_all([home, other])
    db.flush()
    home_api = models.ApiDefinition(project_id=home.id, name="下单", code="order_create", path="/order")
    other_api = models.ApiDefinition(project_id=other.id, name="查询汇率", code="fx_rate", path="/fx")
    db.add_all([home_api, other_api])
    db.flush()
    return SimpleNamespace(home=home, other=other, home_api=home_api, other_api=other_api)


class TestRollbackOnFreshDatabase:
    def test_fresh_database_has_no_retired_table(self, db):
        assert "suite_members" not in sa_inspect(db.get_bind()).get_table_names()

    def test_rollback_succeeds_and_restores_snapshot(self, db):
        project, version = _seed(db)

        versions.rollback_project_version(db, project, version)

        names = sorted(c.name for c in db.query(models.TestCase).filter(models.TestCase.project_id == project.id))
        assert names == ["版本里的用例"]
        assert db.query(models.CaseNodeConfig).count() == 1  # 节点配置随用例重建

    def test_rollback_still_cleans_rows_when_legacy_table_exists(self, db):
        """存量库：死表还在并且引用着用例——回滚要先清掉这些行，再删用例"""
        db.connection().execute(text(
            "CREATE TABLE suite_members (id INTEGER PRIMARY KEY, suite_case_id INTEGER, member_case_id INTEGER)"))
        db.connection().execute(text(
            "INSERT INTO suite_members (suite_case_id, member_case_id) VALUES (1, 1)"))
        db.commit()
        project, version = _seed(db)

        versions.rollback_project_version(db, project, version)

        remaining = db.connection().execute(text("SELECT COUNT(*) FROM suite_members")).scalar()
        assert remaining == 0
        assert db.query(models.TestCase).filter(models.TestCase.name == "版本里的用例").count() == 1


class TestRollbackKeepsBindings:
    def test_rollback_restores_env_bindings_contract_templates_and_schedules(self, db):
        project, version, ids = _rich_project(db)

        versions.rollback_project_version(db, project, version)

        case = db.query(models.TestCase).filter(models.TestCase.name == "跨系统链路").one()
        assert case.env_id == ids["native_env_id"]
        template = db.query(models.ApiContractTemplate).one()
        assert (template.name, template.field_keys) == ("精简", ["bl_no"])
        nodes = {n.node_id: (n.env_id, n.contract_template_id) for n in case.node_configs}
        assert nodes == {"n1": (ids["other_env_id"], None), "n2": (None, template.id)}

    def test_schedules_present_at_rollback_time_follow_the_rebuilt_case(self, db):
        """定时任务不进版本快照（既有设计：只随用例重挂，不随版本回退）。
        回滚时还在的任务要挂到重建后的新用例上，id 换新——所以路由要重载调度器。"""
        project, version, ids = _rich_project(db)
        case = db.query(models.TestCase).filter(models.TestCase.name == "跨系统链路").one()
        live = models.TestSchedule(case_id=case.id, env_id=ids["native_env_id"], schedule_type="interval",
                                   interval_minutes=10, created_by=1)
        db.add(live)
        db.commit()
        live_id = live.id

        versions.rollback_project_version(db, project, version)

        rebuilt_case = db.query(models.TestCase).filter(models.TestCase.name == "跨系统链路").one()
        schedule = db.query(models.TestSchedule).one()
        # 任务行保留、挂到重建后的用例上（MySQL 自增主键下用例 id 必然换新；SQLite 可能复用行号，不断言）
        assert (schedule.id, schedule.case_id, schedule.interval_minutes) == (live_id, rebuilt_case.id, 10)

    def test_rollback_refused_while_other_projects_bind_this_projects_templates(self, db):
        project, version, _ids = _rich_project(db)
        versions.rollback_project_version(db, project, version)  # 先让模板回来
        template = db.query(models.ApiContractTemplate).one()
        other_project = db.query(models.Project).filter(models.Project.name == "对方系统").one()
        foreign_case = models.TestCase(project_id=other_project.id, name="外部用例",
                                       dag_config={"nodes": [{"id": "nx"}], "edges": []})
        db.add(foreign_case)
        db.flush()
        db.add(models.CaseNodeConfig(case_id=foreign_case.id, node_id="nx", contract_template_id=template.id))
        db.commit()
        target = versions.create_project_version(db, project.id, "v2", "被引用时的版本")
        before_cases = sorted(c.name for c in db.query(models.TestCase))
        versions_before = db.query(models.ProjectVersion).count()

        with pytest.raises(ResourceInUseError) as exc:
            versions.rollback_project_version(db, project, target)

        assert "外部用例" in str(exc.value)
        assert db.query(models.ProjectVersion).count() == versions_before  # 被拒不留「回滚前自动快照」
        db.rollback()  # 路由层会做同样的事：整次回滚撤销
        assert sorted(c.name for c in db.query(models.TestCase)) == before_cases
        assert db.query(models.ApiContractTemplate).count() == 1

    def test_rollback_refused_while_other_projects_bind_this_projects_apis(self, db):
        """本项目的接口被别的项目的节点绑着：回滚要删掉全部接口，删不掉——整笔拒绝，不动任何数据"""
        ids = _two_projects(db)
        db.add(models.TestCase(project_id=ids.home.id, name="本系统用例", dag_config={"nodes": [], "edges": []}))
        db.flush()
        version = versions.create_project_version(db, ids.home.id, "v1", "首个版本")
        foreign = models.TestCase(project_id=ids.other.id, name="外部用例",
                                  dag_config={"nodes": [{"id": "nx"}], "edges": []})
        db.add(foreign)
        db.flush()
        db.add(models.CaseNodeConfig(case_id=foreign.id, node_id="nx", api_id=ids.home_api.id))
        db.commit()
        versions_before = db.query(models.ProjectVersion).count()

        with pytest.raises(ResourceInUseError) as exc:
            versions.rollback_project_version(db, ids.home, version)

        assert "外部用例" in str(exc.value)
        assert db.query(models.ProjectVersion).count() == versions_before
        db.rollback()
        assert db.query(models.ApiDefinition).filter(models.ApiDefinition.code == "order_create").count() == 1
        assert sorted(c.name for c in db.query(models.TestCase)) == ["外部用例", "本系统用例"]

    def test_rollback_keeps_nodes_bound_to_other_projects_apis(self, db):
        """本项目的跨系统用例里，绑了对方接口的节点：对方接口不被重建、id 不变，绑定原样保留"""
        ids = _two_projects(db)
        case = models.TestCase(project_id=ids.home.id, name="跨系统链路",
                               dag_config={"nodes": [{"id": "n1"}, {"id": "n2"}], "edges": []})
        db.add(case)
        db.flush()
        db.add_all([
            models.CaseNodeConfig(case_id=case.id, node_id="n1", api_id=ids.home_api.id),
            models.CaseNodeConfig(case_id=case.id, node_id="n2", api_id=ids.other_api.id),
        ])
        db.commit()
        version = versions.create_project_version(db, ids.home.id, "v1", "跨系统用例")

        versions.rollback_project_version(db, ids.home, version)

        rebuilt = db.query(models.TestCase).filter(models.TestCase.name == "跨系统链路").one()
        home_api_id = db.query(models.ApiDefinition.id).filter(models.ApiDefinition.code == "order_create").scalar()
        assert {n.node_id: n.api_id for n in rebuilt.node_configs} == {"n1": home_api_id, "n2": ids.other_api.id}

    def test_old_snapshots_without_the_new_keys_still_roll_back(self, db):
        """升级前打的版本快照里没有 env_id / templates：照常回滚，只是恢复不出绑定"""
        project, version, _ids = _rich_project(db)
        stripped = versions.build_project_snapshot(db, project.id)
        for api in stripped["apis"]:
            api.pop("templates", None)
        for case in stripped["cases"]:
            case.pop("env_id", None)
            for cfg in case["node_configs"]:
                cfg.pop("env_id", None)
                cfg.pop("contract_template_id", None)
        legacy = versions.create_project_version(db, project.id, "旧格式", "模拟升级前的快照")
        legacy.snapshot = stripped
        db.commit()

        versions.rollback_project_version(db, project, legacy)

        case = db.query(models.TestCase).filter(models.TestCase.name == "跨系统链路").one()
        assert case.env_id is None
        assert all(n.env_id is None and n.contract_template_id is None for n in case.node_configs)
        assert db.query(models.ApiContractTemplate).count() == 0  # 旧快照里没有模板，不凭空造

    def test_rollback_succeeds_when_a_bound_environment_was_deleted_since(self, db):
        """快照里的环境在打完版本后被删了：恢复不出绑定，但回滚本身不能因此失败"""
        project, version, ids = _rich_project(db)
        native = db.query(models.Environment).filter(models.Environment.id == ids["native_env_id"]).one()
        db.query(models.TestSchedule).delete()
        db.query(models.CaseNodeConfig).filter(models.CaseNodeConfig.env_id == native.id) \
            .update({models.CaseNodeConfig.env_id: None})
        db.commit()
        delete_environment(db, native)

        versions.rollback_project_version(db, project, version)

        case = db.query(models.TestCase).filter(models.TestCase.name == "跨系统链路").one()
        assert case.env_id is None
        assert {n.node_id: n.env_id for n in case.node_configs} == {"n1": ids["other_env_id"], "n2": None}


class TestRollbackRoute:
    @pytest.fixture()
    def user(self, db):
        u = models.User(username="boss", password_hash="x", name="Boss", role="admin")
        db.add(u)
        db.commit()
        return u

    def test_route_reloads_scheduler_after_rollback(self, db, user, monkeypatch):
        """回滚后定时任务换了 id：路由负责让调度器整体重载，否则要等到重启才恢复"""
        _project, version, _ids = _rich_project(db)
        reloaded = []
        monkeypatch.setattr(scheduler_service, "reload", lambda: reloaded.append(1))

        assert versions_router.rollback_version(version.id, db, user) == {"message": "已回滚到 v1"}

        assert reloaded == [1]
        assert db.query(models.OperationLog).filter(models.OperationLog.action == "rollback").count() == 1

    def test_route_maps_in_use_to_409(self, db, user, monkeypatch):
        _project, version, _ids = _rich_project(db)

        def refuse(*_args, **_kwargs):
            raise ResourceInUseError("项目的契约模板被其它项目的用例引用")

        monkeypatch.setattr(versions_router.crud, "rollback_project_version", refuse)
        with pytest.raises(HTTPException) as exc:
            versions_router.rollback_version(version.id, db, user)

        assert exc.value.status_code == 409
