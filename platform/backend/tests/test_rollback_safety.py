"""回滚不再丢数据：被别的项目引用的项目也能回滚、整笔回滚一个事务、改过名的用例保留执行历史
（RISK_BACKLOG DATA-13、DATA-14），以及回滚途中还有执行没结束时拒绝。

真实模型 + 开着外键约束的内存 SQLite，会话和应用一样关掉自动 flush；回滚走 crud 的真实实现。
改动前就有、此前没有测试的行为（数据集 / 定时任务 / 方案成员跟着用例走）在 tests/test_rollback_keeps.py。
"""
import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app import models
from app.core.errors import ResourceInUseError
from app.crud import versions
from tests import rollback_world as w


@pytest.fixture()
def db(make_sqlite_engine):
    engine = make_sqlite_engine()
    models.Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False)()
    yield session
    session.close()
    engine.dispose()


class TestProjectsThatOtherProjectsDependOn:
    """DATA-13：本项目的接口 / 模板被别的项目的用例节点绑着——此前整个项目不让回滚"""

    def test_the_project_can_roll_back_and_the_other_projects_nodes_stay_bound(self, db):
        home = w.project(db, "本系统")
        other = w.project(db, "对方系统")
        order = w.api(db, home, "order_create", path="/order")
        w.case(db, home, "下单链路", apis=(order,))
        version = w.snapshot(db, home)
        order.path = "/order/v2"                               # 快照之后接口改了
        outside = w.case(db, other, "外部用例", apis=(order,))   # 对方的用例绑了本项目的接口
        db.commit()

        versions.rollback_project_version(db, home, version)

        restored = w.by_code(db, "order_create")
        assert (restored.id, restored.path) == (order.id, "/order")        # 原地恢复：id 没换
        assert [n.api_id for n in outside.node_configs] == [order.id]
        assert [n.api_id for n in w.of_project(db, models.TestCase, home)[0].node_configs] == [order.id]

    def test_a_template_used_by_another_project_is_updated_in_place(self, db):
        home = w.project(db, "本系统")
        other = w.project(db, "对方系统")
        w.api(db, home, "order_create", keys=("bl_no",), templates=("精简",))
        version = w.snapshot(db, home)
        template = db.query(models.ApiContractTemplate).one()
        template.field_keys = ["bl_no", "后来加的"]                 # 快照之后模板改了
        outside = w.case(db, other, "外部用例", apis=(w.api(db, other, "their_api"),))
        outside.node_configs[0].contract_template_id = template.id
        db.commit()

        versions.rollback_project_version(db, home, version)

        restored = db.query(models.ApiContractTemplate).one()
        assert (restored.id, restored.field_keys) == (template.id, ["bl_no"])
        assert db.get(models.TestCase, outside.id).node_configs[0].contract_template_id == template.id

    def test_still_refused_when_a_referenced_api_is_not_in_the_version(self, db):
        """对方绑着的接口是快照之后才加的：回滚要删掉它，对方的节点会失效——仍然拒绝，什么都不动"""
        home = w.project(db, "本系统")
        other = w.project(db, "对方系统")
        w.api(db, home, "kept_api")
        version = w.snapshot(db, home)
        added = w.api(db, home, "added_api")
        w.case(db, other, "外部用例", apis=(added,))
        db.commit()

        with pytest.raises(ResourceInUseError) as exc:
            versions.rollback_project_version(db, home, version)

        assert "外部用例" in str(exc.value) and "added_api" in str(exc.value)
        db.rollback()
        assert sorted(a.code for a in w.of_project(db, models.ApiDefinition, home)) == ["added_api", "kept_api"]
        assert w.version_names(db, home) == ["v1"]  # 被拒不留「回滚前自动快照」

    def test_still_refused_when_a_referenced_template_is_not_in_the_version(self, db):
        home = w.project(db, "本系统")
        other = w.project(db, "对方系统")
        order = w.api(db, home, "order_create", keys=("bl_no",), templates=("精简",))
        version = w.snapshot(db, home)
        late = models.ApiContractTemplate(api_id=order.id, name="后来加的", field_keys=["bl_no"])
        db.add(late)
        db.flush()
        outside = w.case(db, other, "外部用例", apis=(w.api(db, other, "their_api"),))
        outside.node_configs[0].contract_template_id = late.id
        db.commit()

        with pytest.raises(ResourceInUseError) as exc:
            versions.rollback_project_version(db, home, version)

        assert "外部用例" in str(exc.value) and "后来加的" in str(exc.value)
        db.rollback()
        assert sorted(t.name for t in db.query(models.ApiContractTemplate)) == ["后来加的", "精简"]
        assert w.version_names(db, home) == ["v1"]


    def test_still_refused_when_a_template_of_a_removed_api_is_bound_from_another_project(self, db):
        """对方只绑了模板、没绑接口（接口是快照之后才加的，回滚要连模板一起删）：同样拒绝"""
        home = w.project(db, "本系统")
        other = w.project(db, "对方系统")
        w.api(db, home, "kept_api")
        version = w.snapshot(db, home)
        w.api(db, home, "late_api", keys=("k",), templates=("附带的",))
        template = db.query(models.ApiContractTemplate).one()
        outside = w.case(db, other, "外部用例", apis=(w.api(db, other, "their_api"),))
        outside.node_configs[0].contract_template_id = template.id
        db.commit()

        with pytest.raises(ResourceInUseError) as exc:
            versions.rollback_project_version(db, home, version)

        assert "附带的" in str(exc.value) and "外部用例" in str(exc.value)
        db.rollback()
        assert [t.name for t in db.query(models.ApiContractTemplate)] == ["附带的"]
        assert w.version_names(db, home) == ["v1"]


class TestOneTransaction:
    """DATA-14 ①：「回滚前自动快照」和恢复放进同一笔事务——失败就什么都不留"""

    def test_a_failure_halfway_through_leaves_no_auto_snapshot_and_changes_nothing(self, db):
        home = w.project(db)
        order = w.api(db, home, "order_create")
        w.case(db, home, "版本里的用例", apis=(order,))
        version = w.snapshot(db, home)
        w.case(db, home, "版本之后新增的用例", apis=(order,))     # 回滚要删它：删到一半出错
        db.commit()
        stop = w.fail_on_delete_of(db, models.TestCase)
        try:
            with pytest.raises(RuntimeError, match="磁盘满了"):
                versions.rollback_project_version(db, home, version)
        finally:
            stop()
            db.rollback()

        assert w.names(db, models.TestCase, home) == ["版本里的用例", "版本之后新增的用例"]
        assert w.version_names(db, home) == ["v1"]

    def test_a_code_taken_by_another_project_is_refused_before_anything_changes(self, db):
        """快照之后本项目的接口删了，编码被别的项目占用（编码全局唯一）：恢复不出这个接口。
        此前是撞唯一约束，回 500，还留下一个「回滚前自动快照」"""
        home = w.project(db, "本系统")
        other = w.project(db, "对方系统")
        order = w.api(db, home, "order_create")
        w.case(db, home, "下单链路", apis=(order,))
        version = w.snapshot(db, home)
        w.drop_case(db, db.query(models.TestCase).one())
        w.drop_api(db, order)                                    # 快照之后本项目把它删了
        w.api(db, other, "order_create", name="对方的下单")
        db.commit()

        with pytest.raises(ResourceInUseError) as exc:
            versions.rollback_project_version(db, home, version)

        assert "order_create" in str(exc.value)
        db.rollback()
        assert w.version_names(db, home) == ["v1"]
        assert w.by_code(db, "order_create").project_id == other.id

    def test_the_safety_copy_holds_what_it_looked_like_right_before(self, db):
        home = w.project(db)
        order = w.api(db, home, "order_create", path="/order")
        w.case(db, home, "下单链路", apis=(order,))
        version = w.snapshot(db, home)
        order.path = "/order/v2"
        w.case(db, home, "后来加的", apis=(order,))
        db.commit()

        versions.rollback_project_version(db, home, version)

        versions_after = db.query(models.ProjectVersion).order_by(models.ProjectVersion.version_no).all()
        assert [(v.version_no, v.name) for v in versions_after] == [(1, "v1"), (2, "回滚前自动快照 v1")]
        safety = versions_after[1].snapshot
        assert ([c["name"] for c in safety["cases"]], [a["path"] for a in safety["apis"]]) == (
            ["下单链路", "后来加的"], ["/order/v2"])


    def test_a_removed_case_bound_to_a_template_of_a_removed_api_does_not_block_the_rollback(self, db):
        """版本之后加的接口带着契约模板，又加了一个用例绑着这个接口和这个模板：回滚要把它们一起删掉。
        此前删模板时那个用例的节点还绑着它——撞外键，回 500，而且每次重试都失败，项目从此回滚不了"""
        home = w.project(db)
        order = w.api(db, home, "order_create")
        w.case(db, home, "下单链路", apis=(order,))
        version = w.snapshot(db, home)
        late_api = w.api(db, home, "late_api", keys=("k",), templates=("附带的",))
        template = db.query(models.ApiContractTemplate).one()
        extra_case = w.case(db, home, "后来加的用例", apis=(late_api,))
        w.node_config(db, extra_case, "n1").contract_template_id = template.id
        db.commit()

        versions.rollback_project_version(db, home, version)

        assert w.names(db, models.TestCase, home) == ["下单链路"]
        assert [a.code for a in w.of_project(db, models.ApiDefinition, home)] == ["order_create"]
        assert db.query(models.ApiContractTemplate).count() == 0
        assert [n.contract_template_id for n in db.query(models.CaseNodeConfig)] == [None]

    def test_a_binding_made_by_another_project_after_the_checks_passed_is_not_silently_cleared(
            self, db, monkeypatch):
        """「别的项目绑着要删的接口」只在开始时查一次。检查过了之后、还没开始删之前，对方又保存了一条用例、
        绑了本项目版本之后才加的接口：不能悄悄把对方的节点解绑了再回「成功」——留给外键去挡，整笔撤销"""
        home = w.project(db, "本系统")
        other = w.project(db, "对方系统")
        w.api(db, home, "kept_api")
        version = w.snapshot(db, home)
        late_api = w.api(db, home, "late_api")
        db.commit()
        restore = versions._restore_cases

        def racing(*args, **kwargs):
            restore(*args, **kwargs)
            w.case(db, other, "外部用例", apis=(late_api,))      # 对方在这段时间里保存的

        monkeypatch.setattr(versions, "_restore_cases", racing)
        with pytest.raises(IntegrityError):
            versions.rollback_project_version(db, home, version)
        db.rollback()
        assert sorted(a.code for a in w.of_project(db, models.ApiDefinition, home)) == ["kept_api", "late_api"]
        assert w.names(db, models.TestCase, other) == []            # 同一笔事务里的，一起撤销
        assert w.version_names(db, home) == ["v1"]


class TestExecutionHistory:
    """DATA-14 ②：执行记录此前按用例名重挂——快照之后改过名的用例，历史（含步骤、断言）回滚时被删"""

    def test_a_case_renamed_after_the_snapshot_keeps_its_history(self, db):
        home = w.project(db)
        order = w.api(db, home, "order_create")
        kept = w.case(db, home, "旧名字", apis=(order,))
        w.execution(db, kept)
        w.execution(db, kept, status="failed")
        version = w.snapshot(db, home)
        kept.name = "新名字"                                    # 快照之后改了名
        w.execution(db, kept)
        db.commit()

        versions.rollback_project_version(db, home, version)

        (restored,) = w.of_project(db, models.TestCase, home)
        assert (restored.id, restored.name) == (kept.id, "旧名字")
        records = db.query(models.ExecutionRecord).order_by(models.ExecutionRecord.id).all()
        assert [r.case_id for r in records] == [kept.id] * 3
        assert [r.status for r in records] == ["success", "failed", "success"]
        assert db.query(models.StepRecord).count() == 3 and db.query(models.AssertionRecord).count() == 3

    def test_a_case_whose_code_counterpart_changed_still_keeps_its_history(self, db):
        """快照之后改名又新建了一个同名用例：按 id 认出原来那一条，历史跟着它走；新建的那条被移除"""
        home = w.project(db)
        order = w.api(db, home, "order_create")
        kept = w.case(db, home, "下单链路", apis=(order,))
        first = w.execution(db, kept, status="success")
        version = w.snapshot(db, home)
        kept.name = "改过名的"
        newcomer = w.case(db, home, "下单链路", apis=(order,))
        w.execution(db, newcomer, status="failed")
        db.commit()
        first_id = first.id

        versions.rollback_project_version(db, home, version)

        (restored,) = w.of_project(db, models.TestCase, home)
        assert restored.id == kept.id
        # 留下的是原来那条用例的执行记录（成功的那条），不是后来那条用例的
        records = db.query(models.ExecutionRecord).all()
        assert [(r.id, r.case_id, r.status) for r in records] == [(first_id, kept.id, "success")]


class TestRollbackWhileExecuting:
    """回滚会改动这些用例：还有执行没结束时拒绝，口径和删除拦截一致"""

    @pytest.mark.parametrize("status", ["running", "queued"])
    def test_refused_while_an_execution_has_not_finished(self, db, status):
        home = w.project(db)
        order = w.api(db, home, "order_create")
        kept = w.case(db, home, "下单链路", apis=(order,))
        w.execution(db, kept, status=status)
        version = w.snapshot(db, home)
        order.path = "/order/v2"
        db.commit()

        with pytest.raises(ResourceInUseError) as exc:
            versions.rollback_project_version(db, home, version)

        assert "还没结束" in str(exc.value) and "下单链路" in str(exc.value)
        db.rollback()
        assert w.by_code(db, "order_create").path == "/order/v2"    # 没动
        assert w.version_names(db, home) == ["v1"]

    @pytest.mark.parametrize("status", ["success", "failed", "terminated", "interrupted"])
    def test_once_the_execution_has_ended_the_rollback_goes_ahead(self, db, status):
        home = w.project(db)
        order = w.api(db, home, "order_create")
        kept = w.case(db, home, "下单链路", apis=(order,))
        w.execution(db, kept, status=status)
        version = w.snapshot(db, home)

        versions.rollback_project_version(db, home, version)

        assert w.version_names(db, home) == ["v1", "回滚前自动快照 v1"]
