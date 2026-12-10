"""项目 / 环境的删除编排（数据一致性止血，2026-12-08）。

删除失败的两类根因：
- 子表既不在 ORM 级联链上、外键也没有 ON DELETE：项目名下的字段字典、文件、
  文件分类、API 密钥、定时任务、执行方案、契约模板，以及引用了环境的定时任务——
  数据库直接拒绝（MySQL 1451），接口 500
- 多步操作各自提交：删环境时先把定时任务删掉并提交，环境本身却删不掉

本模块把删除收成一个事务：先做只读的引用检查（不满足就整笔拒绝，不留半成品），
再按外键依赖顺序清理子数据，最后一次提交。调度器 job 与磁盘文件不属于数据库
事务：提交成功后由调用方按返回值处理；job 漏删时，定时任务会在下一次触发时
发现业务行已不存在而自愈移除。
"""
from typing import NamedTuple

from sqlalchemy import or_
from sqlalchemy.orm import Session

from .. import models
from ..core.errors import ResourceInUseError
from ..crud.executions import unfinished_executions
from .file_helpers import build_storage_path

# 错误提示里最多列出的引用方名称数
_NAME_PREVIEW_LIMIT = 5


class DeleteResult(NamedTuple):
    schedule_ids: list[int]   # 提交成功后需要从调度器移除 job 的定时任务 id
    orphan_files: list[str]   # 提交成功后可以删除的物理文件（storage_path）


def _preview(names: list[str]) -> str:
    shown = names[:_NAME_PREVIEW_LIMIT]
    return "、".join(shown) + (f" 等 {len(names)} 个" if len(names) > _NAME_PREVIEW_LIMIT else "")


def _schedule_ids(db: Session, *, case_ids: list[int], env_ids: list[int]) -> list[int]:
    """引用了这些用例或环境的定时任务 id（环境列虽已废止，但非空外键仍在约束删除）。"""
    conds = []
    if case_ids:
        conds.append(models.TestSchedule.case_id.in_(case_ids))
    if env_ids:
        conds.append(models.TestSchedule.env_id.in_(env_ids))
    if not conds:
        return []
    return sorted({i for (i,) in db.query(models.TestSchedule.id).filter(or_(*conds)).all()})


def _refuse_while_executions_are_unfinished(db: Session, owner: str, *,
                                            case_ids: list[int] | None = None,
                                            env_ids: list[int] | None = None) -> None:
    """还有执行没结束（排队中或执行中）就拒绝删除：删掉之后执行线程照常往下跑，
    结果和步骤却没处记了。先等执行结束，或到执行记录里手动终止"""
    going = unfinished_executions(db, case_ids=case_ids or (), env_ids=env_ids or ())
    if not going:
        return
    names = sorted({name for (name,) in db.query(models.TestCase.name)
                    .filter(models.TestCase.id.in_({record.case_id for record in going})).all()})
    raise ResourceInUseError(
        f"{owner}正有 {len(going)} 条执行还没结束（{_preview(names)}）：删除后这些执行的结果和步骤就没处记了。"
        "请等执行结束，或到执行记录中手动终止后再删除")


def _orphan_files(db: Session, project_id: int) -> list[str]:
    """项目名下删除后不再被任何记录引用的物理文件。

    物理路径按内容全局共用：同一内容若还有其它项目的记录引用，文件必须保留
    （否则对方的记录会变成「物理文件已丢失」）。"""
    own = {s for (s,) in db.query(models.TestFile.sha256).filter(models.TestFile.project_id == project_id).all()}
    if not own:
        return []
    kept = {
        s for (s,) in db.query(models.TestFile.sha256).filter(
            models.TestFile.sha256.in_(own), models.TestFile.project_id != project_id).all()
    }
    return [build_storage_path(sha) for sha in sorted(own - kept)]


def delete_project(db: Session, project: models.Project) -> DeleteResult:
    """删除项目及其全部子数据，一个事务。

    Project 上的 ORM 级联只覆盖 环境 / 接口分组 / 接口 / 用例分组 / 用例 / 版本；
    其余子表在这里按外键依赖顺序显式清理。两种情况拒绝，什么都不动：
    被其它项目的用例节点引用（跨系统编排引用了本项目的接口、环境或契约模板）；
    项目里还有执行没结束（删掉之后执行线程照常往下跑，结果和步骤没处记了）。"""
    pid = project.id
    case_ids = [i for (i,) in db.query(models.TestCase.id).filter(models.TestCase.project_id == pid).all()]
    api_ids = [i for (i,) in db.query(models.ApiDefinition.id).filter(models.ApiDefinition.project_id == pid).all()]
    env_ids = [i for (i,) in db.query(models.Environment.id).filter(models.Environment.project_id == pid).all()]
    template_ids: list[int] = []
    if api_ids:
        template_ids = [i for (i,) in db.query(models.ApiContractTemplate.id)
                        .filter(models.ApiContractTemplate.api_id.in_(api_ids)).all()]

    # 1) 只读检查：其它项目的用例节点是否引用了本项目（不满足则整笔拒绝，尚未改动任何数据）
    refs = []
    if api_ids:
        refs.append(models.CaseNodeConfig.api_id.in_(api_ids))
    if env_ids:
        refs.append(models.CaseNodeConfig.env_id.in_(env_ids))
    if template_ids:
        refs.append(models.CaseNodeConfig.contract_template_id.in_(template_ids))
    if refs:
        foreign = db.query(models.TestCase.name).join(
            models.CaseNodeConfig, models.CaseNodeConfig.case_id == models.TestCase.id,
        ).filter(models.TestCase.project_id != pid, or_(*refs)).distinct().all()
        if foreign:
            names = sorted({n for (n,) in foreign})
            raise ResourceInUseError(
                f"项目「{project.name}」被其它项目的用例引用（{_preview(names)}），"
                "请先在这些用例的编排里移除引用本项目的接口、环境或契约模板的节点")
    _refuse_while_executions_are_unfinished(db, f"项目「{project.name}」里", case_ids=case_ids)

    # 2) 清理不在 ORM 级联链上的子数据（同一事务，不提交）
    schedule_ids = _schedule_ids(db, case_ids=case_ids, env_ids=env_ids)
    if schedule_ids:
        db.query(models.TestSchedule).filter(models.TestSchedule.id.in_(schedule_ids)) \
            .delete(synchronize_session=False)
    db.query(models.ApiKey).filter(models.ApiKey.project_id == pid).delete(synchronize_session=False)
    db.query(models.FieldDictionary).filter(models.FieldDictionary.project_id == pid).delete(synchronize_session=False)

    orphan_files = _orphan_files(db, pid)
    db.query(models.TestFile).filter(models.TestFile.project_id == pid).delete(synchronize_session=False)
    # 分类树自关联（parent_id）：先置空父子关系再删，避免外键约束
    db.query(models.FileCategory).filter(models.FileCategory.project_id == pid) \
        .update({models.FileCategory.parent_id: None}, synchronize_session=False)
    db.query(models.FileCategory).filter(models.FileCategory.project_id == pid).delete(synchronize_session=False)

    # 数据集为用例私有、不在 ORM 级联链上：归属以 case_id 为准，project_id 冗余，两者都清
    ds_conds = [models.DataSet.project_id == pid]
    if case_ids:
        ds_conds.append(models.DataSet.case_id.in_(case_ids))
    ds_ids = [i for (i,) in db.query(models.DataSet.id).filter(or_(*ds_conds)).all()]
    if ds_ids:
        db.query(models.DataSetRow).filter(models.DataSetRow.dataset_id.in_(ds_ids)) \
            .delete(synchronize_session=False)
        db.query(models.DataSet).filter(models.DataSet.id.in_(ds_ids)).delete(synchronize_session=False)

    plan_ids = [i for (i,) in db.query(models.ExecutionPlan.id)
                .filter(models.ExecutionPlan.project_id == pid).all()]
    if plan_ids:
        db.query(models.ExecutionPlanItem).filter(models.ExecutionPlanItem.plan_id.in_(plan_ids)) \
            .delete(synchronize_session=False)
        db.query(models.ExecutionPlan).filter(models.ExecutionPlan.id.in_(plan_ids)).delete(synchronize_session=False)

    # 节点配置先于它引用的契约模板与接口（外键无 ON DELETE）
    if case_ids:
        db.query(models.CaseNodeConfig).filter(models.CaseNodeConfig.case_id.in_(case_ids)) \
            .delete(synchronize_session=False)
    if api_ids:
        db.query(models.ApiContractTemplate).filter(models.ApiContractTemplate.api_id.in_(api_ids)) \
            .delete(synchronize_session=False)

    # 环境被执行记录 / 其它项目的用例引用：先解引用（历史记录随项目整体消失；
    # 其它项目的用例解绑后执行入口会提示重新绑定）
    if env_ids:
        db.query(models.ExecutionRecord).filter(models.ExecutionRecord.env_id.in_(env_ids)) \
            .update({models.ExecutionRecord.env_id: None}, synchronize_session=False)
        db.query(models.TestCase).filter(models.TestCase.env_id.in_(env_ids)) \
            .update({models.TestCase.env_id: None}, synchronize_session=False)

    # 3) 项目本体：环境 / 分组 / 接口（含字段）/ 用例（含执行记录、步骤、断言）/ 版本走 ORM 级联
    db.delete(project)
    db.commit()
    return DeleteResult(schedule_ids, orphan_files)


def delete_environment(db: Session, env: models.Environment) -> DeleteResult:
    """删除环境，一个事务。返回待调度器移除 job 的定时任务 id。

    - 用例级绑定该环境的用例：解绑（执行入口会提示重新绑定）
    - 节点级绑定该环境的节点：拒绝。节点解绑后会回落到「接口所属项目的默认环境」，
      请求可能悄悄打到另一个环境，必须由用户先在编排里解除
    - 这个环境上还有执行没结束：拒绝（此前只拦节点级绑定，用例级绑定的环境随时能删，
      正在跑的那一条照快照跑完，结果却记回一个已经不存在的环境）
    - 历史执行记录：外键置空，环境名写进 summary.env_name 快照，报告照常显示环境名
      （此前这里有外键约束，任何跑过用例的环境都删不掉）
    - 引用该环境的定时任务：一并删除"""
    bound = db.query(models.TestCase.name).join(
        models.CaseNodeConfig, models.CaseNodeConfig.case_id == models.TestCase.id,
    ).filter(models.CaseNodeConfig.env_id == env.id).distinct().all()
    if bound:
        names = sorted({n for (n,) in bound})
        raise ResourceInUseError(
            f"环境「{env.name}」被 {len(names)} 个用例的节点绑定（{_preview(names)}），"
            "请先在这些用例的编排里解除节点的环境绑定")
    _refuse_while_executions_are_unfinished(db, f"环境「{env.name}」上", env_ids=[env.id])

    schedule_ids = _schedule_ids(db, case_ids=[], env_ids=[env.id])
    if schedule_ids:
        db.query(models.TestSchedule).filter(models.TestSchedule.id.in_(schedule_ids)) \
            .delete(synchronize_session=False)

    for record in db.query(models.ExecutionRecord).filter(models.ExecutionRecord.env_id == env.id).all():
        record.env_id = None
        record.summary = {**(record.summary or {}), "env_name": env.name}
    db.query(models.TestCase).filter(models.TestCase.env_id == env.id) \
        .update({models.TestCase.env_id: None}, synchronize_session=False)

    db.delete(env)
    db.commit()
    return DeleteResult(schedule_ids, [])
