"""删除完整性回归（质量与可靠性审计 D1 / D2 / D7，2026-12-08）。

在开启外键约束的真实 SQLite 上验证：删除项目 / 环境 / 接口 / 用例时，
既不在 ORM 级联链上、外键也没有 ON DELETE 的子表被显式处理，
并且整次删除只有一个事务（提交次数 = 1）、不满足条件时整笔拒绝。

此前这几种删除在线上直接撞外键约束（MySQL 1451 → 接口 500，用户只看到
Internal Server Error），而测试库默认不开外键约束，所以从来测不出来。
"""
import hashlib
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import event
from sqlalchemy.orm import sessionmaker

from app import models
from app.core.errors import ResourceInUseError
from app.crud import legacy
from app.routers import environments as env_router
from app.routers import projects as project_router
from app.routers import testcases as case_router
from app.services import deletion_service
from app.services.file_helpers import build_storage_path
from app.services.scheduler import scheduler_service

# 删除项目后应为空的表（User 与 OperationLog 不属于项目）
PROJECT_TABLES = [
    models.Environment, models.ApiGroup, models.ApiDefinition, models.ApiField,
    models.ApiContractTemplate, models.CaseGroup, models.TestCase, models.CaseNodeConfig,
    models.DataSet, models.DataSetRow, models.ExecutionRecord, models.StepRecord,
    models.AssertionRecord, models.ProjectVersion, models.FieldDictionary,
    models.FileCategory, models.TestFile, models.ExecutionPlan, models.ExecutionPlanItem,
    models.TestSchedule, models.ApiKey, models.CaseGroupOverride, models.CaseProjectEnv,
]


@pytest.fixture()
def db(make_sqlite_engine):
    engine = make_sqlite_engine()

    models.Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    session.info["commits"] = []
    event.listen(session, "after_commit", lambda _s: session.info["commits"].append(1))
    yield session
    session.close()


@pytest.fixture()
def user(db):
    u = models.User(username="alice", password_hash="x", name="Alice", role="admin")
    db.add(u)
    db.commit()
    return u


def _commits(db) -> int:
    return len(db.info["commits"])


def _remaining_rows(db) -> dict:
    """仍留有数据的（项目相关的）表 → 行数；用于断言「删干净了」或「什么都没动」"""
    return {t.__name__: n for t in PROJECT_TABLES if (n := db.query(t).count())}


def _sha(seed: str) -> str:
    return hashlib.sha256(seed.encode()).hexdigest()


def _full_project(db, user, name="订单系统", tag="a"):
    """一个「什么都有」的项目：项目名下每一类子数据各造一条。
    tag 用于让各唯一键（接口编码、密钥哈希、文件指纹）互不冲突。"""
    now = datetime.now()
    p = models.Project(name=name)
    db.add(p)
    db.flush()
    env = models.Environment(project_id=p.id, name=f"test-{tag}", base_url="http://sut")
    db.add(env)
    db.flush()
    group = models.ApiGroup(project_id=p.id, name="订单")
    db.add(group)
    db.flush()
    sub = models.ApiGroup(project_id=p.id, parent_id=group.id, name="下单")
    db.add(sub)
    db.flush()
    api = models.ApiDefinition(project_id=p.id, group_id=sub.id, name="创建订单",
                               code=f"order_create_{tag}", path="/order")
    db.add(api)
    db.flush()
    db.add(models.ApiField(api_id=api.id, key="bl_no", field_type="string"))
    tpl = models.ApiContractTemplate(api_id=api.id, name="精简", field_keys=["bl_no"])
    db.add(tpl)
    db.flush()
    cg = models.CaseGroup(project_id=p.id, name="冒烟")
    db.add(cg)
    db.flush()
    case = models.TestCase(project_id=p.id, group_id=cg.id, name=f"{name}-下单链路",
                           dag_config={"nodes": [], "edges": []}, env_id=env.id)
    db.add(case)
    db.flush()
    db.add(models.CaseNodeConfig(case_id=case.id, node_id="n1", api_id=api.id, contract_template_id=tpl.id))
    ds = models.DataSet(project_id=p.id, case_id=case.id, name="场景A", bound=True)
    db.add(ds)
    db.flush()
    db.add(models.DataSetRow(dataset_id=ds.id, row_index=1, data={"nodes": {"n1": {"params": {}}}}))
    ex = models.ExecutionRecord(case_id=case.id, env_id=env.id, status="failed",
                                started_at=now, ended_at=now, summary={"total": 1, "passed": 0, "failed": 1})
    db.add(ex)
    db.flush()
    step = models.StepRecord(execution_id=ex.id, node_id="n1", status="failed", request_headers={},
                             request_body={}, pre_process={}, post_extract=[], extracted_vars={},
                             response_body={}, started_at=now, ended_at=now)
    db.add(step)
    db.flush()
    db.add(models.AssertionRecord(step_id=step.id, rule_type="json_path_equals", rule_config={}, result=False))
    db.add(models.ProjectVersion(project_id=p.id, version_no=1, name="v1", snapshot={"apis": [], "cases": []}))
    db.add(models.FieldDictionary(project_id=p.id, key="bl_no", label="提单号"))
    cat = models.FileCategory(project_id=p.id, name="证件")
    db.add(cat)
    db.flush()
    file_sha = _sha(f"file-{tag}")
    file_row = models.TestFile(project_id=p.id, category_id=cat.id, name="a.png", original_name="a.png",
                               sha256=file_sha, storage_path=build_storage_path(file_sha), size=1)
    db.add(file_row)
    db.add(models.ApiKey(project_id=p.id, name="ci", key_hash=_sha(f"key-{tag}"), key_prefix="fin_aaaaaaaa",
                         created_by=user.id))
    schedule = models.TestSchedule(case_id=case.id, env_id=env.id, schedule_type="daily", daily_time="08:00")
    db.add(schedule)
    plan = models.ExecutionPlan(project_id=p.id, name="夜间")
    db.add(plan)
    db.flush()
    db.add(models.ExecutionPlanItem(plan_id=plan.id, case_id=case.id))
    db.commit()
    # 行被（批量）删除后 ORM 实例不能再取属性：把断言要用的标量先存下来
    return SimpleNamespace(project=p, env=env, api=api, tpl=tpl, case=case, schedule=schedule,
                           plan=plan, file_sha=file_sha, group=group,
                           project_id=p.id, env_id=env.id, case_id=case.id, case_name=case.name,
                           schedule_id=schedule.id)


def _plain_project(db, name, tag):
    """只有环境 + 一个带数据集的用例的最小项目"""
    p = models.Project(name=name)
    db.add(p)
    db.flush()
    env = models.Environment(project_id=p.id, name=f"test-{tag}", base_url="http://sut")
    db.add(env)
    db.flush()
    case = models.TestCase(project_id=p.id, name=f"{name}-用例", dag_config={"nodes": [], "edges": []},
                           env_id=env.id)
    db.add(case)
    db.flush()
    db.add(models.CaseNodeConfig(case_id=case.id, node_id="n1"))
    db.commit()
    return SimpleNamespace(project=p, env=env, case=case, project_id=p.id, env_id=env.id,
                           case_id=case.id, case_name=case.name)


# ==================== 项目 ====================
class TestDeleteProject:
    def test_full_project_deleted_in_one_transaction(self, db, user):
        """项目名下每一类子数据都有时也能删；整次删除只提交一次；返回待清理的调度任务"""
        seeded = _full_project(db, user)
        # 两个 DB 级级联的跨系统覆写表没有造数据，其余每张表都有
        assert len(_remaining_rows(db)) == len(PROJECT_TABLES) - 2
        db.info["commits"].clear()

        result = deletion_service.delete_project(db, seeded.project)

        assert _remaining_rows(db) == {}
        assert _commits(db) == 1
        assert result.schedule_ids == [seeded.schedule_id]

    @pytest.mark.parametrize("kind", [
        "field_dictionary", "file", "file_category", "api_key",
        "schedule", "contract_template", "plan", "version",
    ])
    def test_project_having_only_this_kind_is_deletable(self, db, user, kind):
        """审计里逐类离线复现过的 8 种失败场景，任何一类单独存在都不再撞外键"""
        seeded = _full_project(db, user)
        keep = {
            "field_dictionary": models.FieldDictionary, "file": models.TestFile,
            "file_category": models.FileCategory, "api_key": models.ApiKey,
            "schedule": models.TestSchedule, "contract_template": models.ApiContractTemplate,
            "plan": models.ExecutionPlan, "version": models.ProjectVersion,
        }[kind]
        assert db.query(keep).count() == 1
        deletion_service.delete_project(db, seeded.project)
        assert db.query(keep).count() == 0
        assert db.query(models.Project).count() == 0

    @pytest.mark.parametrize("status", ["running", "queued"])
    def test_project_with_an_execution_still_going_is_refused(self, db, user, status):
        """项目里有用例正在执行（排队中或执行中）：整笔拒绝，什么都没动。
        此前项目连同执行记录一起被删掉——执行线程照常往下跑，结果没处记"""
        seeded = _full_project(db, user)
        db.add(models.ExecutionRecord(case_id=seeded.case_id, env_id=seeded.env_id, status=status,
                                      started_at=datetime.now(), summary={}))
        db.commit()
        before = _remaining_rows(db)

        with pytest.raises(ResourceInUseError) as exc:
            deletion_service.delete_project(db, seeded.project)

        assert seeded.case_name in str(exc.value) and "手动终止" in str(exc.value)
        assert _remaining_rows(db) == before

    @pytest.mark.parametrize("ref", ["api", "env", "template"])
    def test_project_referenced_by_other_projects_node_is_refused(self, db, user, ref):
        """跨系统编排：别的项目的用例节点引用了本项目的接口 / 环境 / 契约模板 → 整笔拒绝"""
        a = _full_project(db, user, "A系统", tag="a")
        b = _plain_project(db, "B系统", tag="b")
        db.add(models.CaseNodeConfig(case_id=b.case.id, node_id="nx", api_id=a.api.id,
                                     env_id=a.env.id if ref == "env" else None,
                                     contract_template_id=a.tpl.id if ref == "template" else None))
        db.commit()
        before = _remaining_rows(db)
        db.info["commits"].clear()

        with pytest.raises(ResourceInUseError) as exc:
            deletion_service.delete_project(db, a.project)

        assert b.case.name in str(exc.value)  # 点名引用方
        assert _remaining_rows(db) == before  # 什么都没删
        assert _commits(db) == 0  # 整笔拒绝：没有任何提交

    def test_cases_of_other_projects_bound_to_this_env_get_unbound(self, db, user):
        """用例级环境绑定（严格绑定）：环境没了，别的项目的用例解绑，执行入口会提示重新绑定"""
        a = _full_project(db, user, "A系统", tag="a")
        b = _plain_project(db, "B系统", tag="b")
        b.case.env_id = a.env.id
        db.commit()

        deletion_service.delete_project(db, a.project)

        db.expire_all()
        survived = db.query(models.TestCase).filter(models.TestCase.id == b.case.id).one()
        assert survived.env_id is None

    def test_datasets_owned_by_cases_are_cleared_even_if_project_id_differs(self, db, user):
        """数据集归属以 case_id 为准（project_id 只是冗余列）：两个口径都清"""
        seeded = _full_project(db, user)
        other = _plain_project(db, "别的项目", tag="b")
        stray = models.DataSet(project_id=other.project_id, case_id=seeded.case.id, name="归属漂移")
        db.add(stray)
        db.flush()
        db.add(models.DataSetRow(dataset_id=stray.id, row_index=1, data={}))
        db.commit()
        stray_id = stray.id

        deletion_service.delete_project(db, seeded.project)

        assert db.query(models.DataSet).filter(models.DataSet.id == stray_id).count() == 0
        assert db.query(models.DataSetRow).filter(models.DataSetRow.dataset_id == stray_id).count() == 0

    def test_physical_file_shared_with_other_project_is_kept(self, db, user):
        """物理文件按内容全局共用：别的项目还有记录指向同一份内容时不能删盘"""
        a = _full_project(db, user, "A系统", tag="a")
        b = _plain_project(db, "B系统", tag="b")
        db.add(models.TestFile(project_id=b.project.id, name="copy.png", original_name="copy.png",
                               sha256=a.file_sha, storage_path=build_storage_path(a.file_sha), size=1))
        own_sha = _sha("only-a")
        db.add(models.TestFile(project_id=a.project.id, name="own.png", original_name="own.png",
                               sha256=own_sha, storage_path=build_storage_path(own_sha), size=1))
        db.commit()

        result = deletion_service.delete_project(db, a.project)

        assert result.orphan_files == [build_storage_path(own_sha)]
        assert db.query(models.TestFile).filter(models.TestFile.sha256 == a.file_sha).count() == 1

    def test_route_reports_409_and_cleans_up_after_commit(self, db, user, monkeypatch):
        """路由层：被引用时 409 且不清理；删成功后移除调度任务 job、删除孤儿文件、记操作日志"""
        removed_jobs, removed_files = [], []
        monkeypatch.setattr(scheduler_service, "remove", lambda schedule_id: removed_jobs.append(schedule_id))
        monkeypatch.setattr(project_router, "remove_physical_files", lambda paths: removed_files.extend(paths))

        seeded = _full_project(db, user)
        other = _plain_project(db, "B系统", tag="b")
        db.add(models.CaseNodeConfig(case_id=other.case.id, node_id="nx", api_id=seeded.api.id))
        db.commit()
        with pytest.raises(HTTPException) as exc:
            project_router.delete(seeded.project_id, db, user)
        assert exc.value.status_code == 409
        assert db.query(models.Project).count() == 2
        assert removed_jobs == [] and removed_files == []

        db.query(models.CaseNodeConfig).filter(models.CaseNodeConfig.case_id == other.case.id).delete()
        db.commit()
        assert project_router.delete(seeded.project_id, db, user) == {"message": "已删除"}
        assert db.query(models.Project).filter(models.Project.id == seeded.project_id).count() == 0
        assert removed_jobs == [seeded.schedule_id]
        assert removed_files == [build_storage_path(seeded.file_sha)]
        assert db.query(models.OperationLog).filter(models.OperationLog.action == "delete",
                                                    models.OperationLog.target_type == "project").count() == 1


# ==================== 环境 ====================
class TestDeleteEnvironment:
    def test_environment_with_execution_history_is_deletable_and_keeps_env_name(self, db, user):
        """跑过用例的环境可以删；历史执行记录的环境名以快照保留，报告照常显示"""
        seeded = _full_project(db, user)
        db.info["commits"].clear()

        result = deletion_service.delete_environment(db, seeded.env)

        record = db.query(models.ExecutionRecord).one()
        assert record.env_id is None
        assert record.summary["env_name"] == "test-a"
        assert record.summary["failed"] == 1  # 原有摘要字段不被覆盖
        legacy.fill_exec_names(db, record)
        assert record.env_name == "test-a"
        assert db.query(models.Environment).count() == 0
        assert result.schedule_ids == [seeded.schedule_id]
        assert db.query(models.TestSchedule).count() == 0
        assert _commits(db) == 1

    def test_cases_bound_to_environment_get_unbound(self, db, user):
        seeded = _full_project(db, user)
        deletion_service.delete_environment(db, seeded.env)
        db.expire_all()
        assert db.query(models.TestCase).one().env_id is None

    def test_environment_bound_at_node_level_is_refused(self, db, user):
        """节点级绑定：解绑会让节点回落到别的环境，请求可能悄悄打偏——必须由用户先解除"""
        seeded = _full_project(db, user)
        db.add(models.CaseNodeConfig(case_id=seeded.case.id, node_id="n2", env_id=seeded.env.id))
        db.commit()
        before = _remaining_rows(db)

        with pytest.raises(ResourceInUseError) as exc:
            deletion_service.delete_environment(db, seeded.env)

        assert seeded.case.name in str(exc.value)
        assert _remaining_rows(db) == before
        assert db.query(models.TestSchedule).count() == 1  # 整笔拒绝：定时任务也还在

    @pytest.mark.parametrize("status", ["running", "queued"])
    def test_environment_an_execution_is_still_going_on_is_refused(self, db, user, status):
        """用例级绑定的环境上正有执行在跑（排队中或执行中）：整笔拒绝。此前只拦节点级绑定——
        这样的环境随时能删，正在跑的那一条照快照跑完，结果却记回一个已经不存在的环境"""
        seeded = _full_project(db, user)
        db.add(models.ExecutionRecord(case_id=seeded.case.id, env_id=seeded.env.id, status=status,
                                      started_at=datetime.now(), summary={}))
        db.commit()
        before = _remaining_rows(db)

        with pytest.raises(ResourceInUseError) as exc:
            deletion_service.delete_environment(db, seeded.env)

        assert seeded.case.name in str(exc.value) and "手动终止" in str(exc.value)
        assert _remaining_rows(db) == before
        assert db.query(models.TestSchedule).count() == 1      # 整笔拒绝：定时任务也还在

    def test_environment_whose_execution_was_lost_long_ago_is_still_deletable(self, db, user):
        """线程失联留下的 running（超过僵尸阈值）不能让环境永远删不掉"""
        seeded = _full_project(db, user)
        db.add(models.ExecutionRecord(case_id=seeded.case.id, env_id=seeded.env.id, status="running",
                                      started_at=datetime.now() - timedelta(hours=7), summary={}))
        db.commit()

        deletion_service.delete_environment(db, seeded.env)

        assert db.query(models.Environment).count() == 0

    def test_route_no_longer_loses_schedules_when_environment_cannot_be_deleted(self, db, user, monkeypatch):
        """回归：此前路由先把该环境的定时任务删掉并提交，再去删环境——环境删不掉时任务已经没了"""
        removed_jobs = []
        monkeypatch.setattr(scheduler_service, "remove", lambda schedule_id: removed_jobs.append(schedule_id))
        seeded = _full_project(db, user)
        db.add(models.CaseNodeConfig(case_id=seeded.case.id, node_id="n2", env_id=seeded.env.id))
        db.commit()

        with pytest.raises(HTTPException) as exc:
            env_router.delete(seeded.env_id, db, user)

        assert exc.value.status_code == 409
        assert db.query(models.Environment).count() == 1
        assert db.query(models.TestSchedule).count() == 1
        assert removed_jobs == []

    def test_route_removes_scheduler_jobs_after_commit(self, db, user, monkeypatch):
        removed_jobs = []
        monkeypatch.setattr(scheduler_service, "remove", lambda schedule_id: removed_jobs.append(schedule_id))
        seeded = _full_project(db, user)

        assert env_router.delete(seeded.env_id, db, user) == {"message": "已删除"}
        assert db.query(models.Environment).count() == 0
        assert removed_jobs == [seeded.schedule_id]


# ==================== 接口 ====================
class TestDeleteApi:
    @staticmethod
    def _standalone_api(db, seeded):
        """项目里另起一个没有被任何节点引用的接口，带一个契约模板"""
        api = models.ApiDefinition(project_id=seeded.project_id, name="查询订单",
                                   code=f"order_query_{seeded.project_id}", path="/order/query")
        db.add(api)
        db.flush()
        tpl = models.ApiContractTemplate(api_id=api.id, name="精简", field_keys=["bl_no"])
        db.add(tpl)
        db.commit()
        return api, tpl

    def test_api_with_contract_template_is_deletable(self, db, user):
        """契约模板随接口一并删除（外键没有 ON DELETE：不删它，接口就删不掉）"""
        seeded = _full_project(db, user)
        api, tpl = self._standalone_api(db, seeded)
        tpl_id = tpl.id

        legacy.delete_api(db, api)

        assert db.query(models.ApiDefinition).filter(models.ApiDefinition.id == api.id).count() == 0
        assert db.query(models.ApiContractTemplate).filter(models.ApiContractTemplate.id == tpl_id).count() == 0

    def test_api_whose_template_is_bound_by_a_node_is_refused(self, db, user):
        """节点绑定的是本接口的契约模板、但 api_id 不是本接口（异常数据）→ 不能连带把模板删掉"""
        seeded = _full_project(db, user)
        api, tpl = self._standalone_api(db, seeded)
        db.add(models.CaseNodeConfig(case_id=seeded.case.id, node_id="nx", contract_template_id=tpl.id))
        db.commit()

        with pytest.raises(ValueError, match="契约模板"):
            legacy.delete_api(db, api)

        assert db.query(models.ApiDefinition).filter(models.ApiDefinition.id == api.id).count() == 1
        assert db.query(models.ApiContractTemplate).filter(models.ApiContractTemplate.id == tpl.id).count() == 1


# ==================== 用例 ====================
class TestDeleteTestcase:
    def test_schedules_deleted_in_same_transaction(self, db, user):
        """定时任务随用例在同一个事务里删除，并把 id 交给调用方去移除调度器 job"""
        seeded = _full_project(db, user)
        db.info["commits"].clear()

        schedule_ids = legacy.delete_testcase(db, seeded.case)

        assert schedule_ids == [seeded.schedule_id]
        assert db.query(models.TestCase).count() == 0
        assert db.query(models.TestSchedule).count() == 0
        assert db.query(models.DataSet).count() == 0
        assert db.query(models.ExecutionRecord).count() == 0
        assert _commits(db) == 1

    def test_route_removes_scheduler_jobs_after_commit(self, db, user, monkeypatch):
        removed_jobs = []
        monkeypatch.setattr(scheduler_service, "remove", lambda schedule_id: removed_jobs.append(schedule_id))
        seeded = _full_project(db, user)

        assert case_router.delete(seeded.case_id, db, user) == {"message": "已删除"}
        assert removed_jobs == [seeded.schedule_id]
        assert db.query(models.OperationLog).filter(models.OperationLog.target_type == "testcase").count() == 1
