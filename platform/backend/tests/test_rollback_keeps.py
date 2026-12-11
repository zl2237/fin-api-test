"""回滚本来就保住的行为（此前没有测试，R1 第三批重写回滚之前先钉住现状）。

- 快照里的用例：数据集和行跟着用例走，绑定标志不变
- 定时任务、执行方案成员跟着用例走
- 版本之后才加的用例被移除时，连同它的数据集、定时任务、方案成员、执行记录（含步骤、断言）一起删

真实模型 + 开着外键约束的内存 SQLite，会话和应用一样关掉自动 flush。
"""
import pytest
from sqlalchemy.orm import sessionmaker

from app import models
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


class TestWhatRollbackKeeps:

    def test_datasets_follow_their_case_with_their_rows_and_binding_flag(self, db):
        home = w.project(db)
        order = w.api(db, home, "order_create")
        kept = w.case(db, home, "下单链路", apis=(order,))
        w.dataset(db, kept, "场景A", bound=True)
        w.dataset(db, kept, "备用的", bound=False)
        version = w.snapshot(db, home)

        versions.rollback_project_version(db, home, version)

        restored = w.of_project(db, models.TestCase, home)[0]
        datasets = {d.name: d for d in db.query(models.DataSet)}
        assert set(datasets) == {"场景A", "备用的"}
        assert {name: (d.case_id, d.bound) for name, d in datasets.items()} == {
            "场景A": (restored.id, True), "备用的": (restored.id, False)}
        assert [row.data for row in datasets["场景A"].rows] == [
            {"nodes": {"n1": {"params": {"body": {"bl_no": "BL1"}}}}}]

    def test_schedules_and_plan_members_follow_their_case(self, db):
        home = w.project(db)
        test_env = w.env(db, home)
        order = w.api(db, home, "order_create")
        kept = w.case(db, home, "下单链路", apis=(order,), env=test_env)
        w.schedule(db, kept, test_env, enabled=False)
        w.plan_item(db, home, kept, run_count=3, sort_order=2)
        version = w.snapshot(db, home)

        versions.rollback_project_version(db, home, version)

        restored = w.of_project(db, models.TestCase, home)[0]
        job = db.query(models.TestSchedule).one()
        assert (job.case_id, job.interval_minutes, job.enabled) == (restored.id, 10, False)
        member = db.query(models.ExecutionPlanItem).one()
        assert (member.case_id, member.run_count, member.sort_order) == (restored.id, 3, 2)

    def test_a_case_added_after_the_snapshot_is_removed_with_its_data(self, db):
        home = w.project(db)
        test_env = w.env(db, home)
        order = w.api(db, home, "order_create")
        w.case(db, home, "版本里的用例", apis=(order,))
        version = w.snapshot(db, home)
        extra = w.case(db, home, "版本之后新增的用例", apis=(order,), env=test_env)
        w.dataset(db, extra, "临时的")
        w.schedule(db, extra, test_env)
        w.plan_item(db, home, extra)
        w.execution(db, extra)

        versions.rollback_project_version(db, home, version)

        assert w.names(db, models.TestCase, home) == ["版本里的用例"]
        assert [db.query(model).count() for model in (
            models.DataSet, models.DataSetRow, models.TestSchedule, models.ExecutionPlanItem,
            models.ExecutionRecord, models.StepRecord, models.AssertionRecord)] == [0] * 7
        assert [n.node_id for n in w.of_project(db, models.TestCase, home)[0].node_configs] == ["n1"]
