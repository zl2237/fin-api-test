"""执行编排（execution launcher）：单套值展开 → 建记录 → 批量提交的唯一入口。

- build_launch_plans：为一个或多个成员建执行记录。建记录的唯一入口：整批建成、
  执行队列放得下整批，才一起提交
- commit_launch：把若干 plan 平铺为一批 specs 交给执行主管

调用方只剩三类：executions 路由（手动/批量，concurrency 可配）、方案执行（plan_executor）
与 scheduler（定时触发，默认并发）。新触发来源只需调用这两个函数即可接入全部语义。

环境严格绑定（2026-10-15 定案）：执行环境是用例属性（case.env_id），
本模块不再接收环境参数——未绑定环境抛 ValueError，由调用方决定 4xx 或跳过。

提交（重构路线图批次 3）：整批记录在同一个事务里建成 → 确认执行队列放得下整批 → 提交事务
→ 交给执行主管（runtime/launch.py）。放不下抛 QueueFull（429），整批回滚，一条记录都不留。
"""
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import NamedTuple

from sqlalchemy.orm import Session

from .. import crud, models
from ..crud import executions as exec_domain
from ..runtime.execution import (
    DEFAULT_CONCURRENCY,
    ExecutionSpec,
    LaunchSubmitError,
)
from ..runtime.launch import discard_queued, ensure_capacity, submit_batch_execution
from . import dataset_service


@dataclass
class LaunchPlan:
    """一个用例（× run_count 轮）的发射计划。commit 前可与其他 plan 合并。"""

    records: list = field(default_factory=list)
    specs: list[ExecutionSpec] = field(default_factory=list)


class LaunchMember(NamedTuple):
    """要发射的一个成员：用例、选中的数据集（None = 用例自身绑定的全部数据集）、跑几轮

    explicit_items：自带展开条目（形状与 plan_case_expansion 一致）。非空时跳过数据集
    展开（环境校验保留）——执行方案现场 Excel 等按自备数据行发射的入口用。"""

    case: models.TestCase
    dataset_ids: list[int] | None = None
    run_count: int = 1
    explicit_items: list[dict] | None = None


def _ensure_case_env(db: Session, case) -> None:
    """发射前环境校验（严格绑定口径，数据集展开与否都要过）。"""
    if not getattr(case, "env_id", None):
        raise ValueError(f"用例「{case.name}」未绑定执行环境，请先在用例列表的「执行环境」列选择")
    if not crud.get_environment(db, case.env_id):
        raise ValueError(f"用例「{case.name}」绑定的环境已不存在（id={case.env_id}），请重新绑定")


def resolve_launch_items(db: Session, case, dataset_ids: list[int] | None = None) -> list[dict]:
    """发射前校验（只读、无副作用），返回按数据集展开后的条目。

    用例未绑定环境 / 绑定的环境已不存在 / 数据集不可执行：抛 ValueError，由调用方决定 4xx 或跳过。
    dataset_ids 缺省 = 用例全部 bound 数据集（各一套）。

    单独成函数是为了「先校验、后建记录」：调用方先对全部成员校验，报错能点名是哪个用例，
    也不必为注定失败的批次白建记录。方案执行与批量执行都先对全部成员调本函数，再统一建记录。"""
    _ensure_case_env(db, case)
    return dataset_service.plan_case_expansion(db, case, dataset_ids=dataset_ids)


def build_launch_plans(db: Session, user_id: int, members: Sequence[LaunchMember], *,
                       concurrency: int = DEFAULT_CONCURRENCY,
                       trigger_type: str = "manual", plan_id: int | None = None,
                       plan_run_id: str | None = None) -> list[LaunchPlan]:
    """为若干成员建执行记录，每个成员一个 plan（顺序与 members 一致）。建记录的唯一入口。

    所有成员的记录建在同一个事务里：全部建成、执行队列放得下整批，才一起提交。任何一步失败——
    后面的成员不可执行（ValueError）、整批放不下（QueueFull → 429）——整批回滚，一条记录都不留。
    此前逐个成员建记录并各自提交：后面的成员出问题时，前面成员的记录已经提交成「排队中」，
    却永远不会被提交执行。

    队列按整批的条数问，不逐个成员问：提交执行是整批一起提交的，队列快满时每个成员单独看
    都放得下、合起来放不下的批次，要在建记录之前就拒掉，而不是落库之后。
    """
    plans: list[LaunchPlan] = []
    try:
        # 先按「每个成员至少 run_count 条」粗问一次。放得下的条数随条数只减不增，所以粗算就放不下的
        # 批次真建完也放不下——两万条的批次不必逐条 INSERT、填完名称再回滚
        ensure_capacity(sum(max(1, member.run_count or 1) for member in members), concurrency)
        for member in members:
            plans.append(_build_plan(db, member.case, user_id, trigger_type=trigger_type,
                                     dataset_ids=member.dataset_ids, run_count=member.run_count,
                                     explicit_items=member.explicit_items,
                                     plan_id=plan_id, plan_run_id=plan_run_id))
        ensure_capacity(sum(len(plan.records) for plan in plans), concurrency)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return plans


def _build_plan(db: Session, case, user_id: int, *, trigger_type: str = "manual",
                dataset_ids: list[int] | None = None, run_count: int = 1,
                explicit_items: list[dict] | None = None,
                plan_id: int | None = None, plan_run_id: str | None = None) -> LaunchPlan:
    """一个成员的发射计划：校验并展开 → 建记录（在调用方的事务里，不提交）→ 组装 specs。

    校验规则见 resolve_launch_items（同样抛 ValueError）。
    run_count>1 时整组重复（记录数 = 数据集数 × run_count，批量造数口径）。
    explicit_items 非空时跳过数据集展开（环境校验保留），条目由调用方自备。"""
    if explicit_items is not None:
        _ensure_case_env(db, case)
        plan_items = explicit_items
    else:
        plan_items = resolve_launch_items(db, case, dataset_ids=dataset_ids)

    # 执行记录与 spec 的环境：用例绑定环境（严格绑定）
    launch_env_id = case.env_id

    launch = LaunchPlan()
    for _ in range(run_count):
        for item in plan_items:
            record = exec_domain.create_execution(db, case_id=case.id, env_id=launch_env_id,
                                                  user_id=user_id, trigger_type=trigger_type,
                                                  dataset_id=item["dataset_id"],
                                                  dataset_row=item["row"],
                                                  plan_id=plan_id, plan_run_id=plan_run_id, commit=False)
            launch.records.append(record)
            launch.specs.append(ExecutionSpec(
                execution_id=record.id,
                case_id=case.id,
                env_id=launch_env_id,
                dataset_row=(item["row"] or {}).get("data"),
            ))

    for record in launch.records:
        crud.fill_audit_names(db, record)
        crud.fill_exec_names(db, record)
    return launch


def commit_launch(plans: list[LaunchPlan],
                  concurrency: int = DEFAULT_CONCURRENCY) -> None:
    """提交若干 plan（非阻塞）：全部 specs 平铺成一批交给执行主管，
    concurrency 是这一批自己的并发上限（1 串行、>1 并行；环境为每 spec 自带，批次可混环境）。"""
    specs = [spec for plan in plans for spec in plan.specs]
    if specs:
        submit_batch_execution(specs, concurrency=concurrency)


def release_queued(execution_ids: list[int]) -> None:
    """终止接口用：这些执行里还在排队的，从等待队列里摘掉，名额立刻还给后面的提交。"""
    discard_queued(execution_ids)


def fail_unlaunched_records(db: Session, plans: list[LaunchPlan], error: Exception) -> None:
    """提交失败后的收尾：记录已经落库为「排队中」，却没有线程会执行它们。

    不收尾的话它们会一直停在排队里（直到下次重启被对账成已中断），用例在这期间还被保存拦截。
    当场标成失败并写明原因，用例的「最近执行」统计一并更新。

    执行主管关着（退路）时提交可能进行到一半失败（LaunchSubmitError）：失败前已提交的记录
    有线程在跑，把它们标成失败，一个正在执行的用例就会在报告页显示失败，「执行中禁止保存」
    的拦截也跟着失效。这些记录不动，由执行线程自己收尾。"""
    from datetime import datetime

    # 已提交的条数在最前面（记录顺序与提交顺序一致）
    skip = error.submitted if isinstance(error, LaunchSubmitError) else 0
    db.rollback()  # 丢开提交失败时留下的会话状态，再逐条改写
    reason = f"执行提交失败：{error}"
    for plan in plans:
        for record in plan.records:
            if skip > 0:
                skip -= 1
                continue
            record.status = "failed"
            record.ended_at = datetime.now()
            record.summary = {**(record.summary or {}), "error": reason}
    db.commit()
    for plan in plans:
        for record in plan.records:
            exec_domain.touch_case_last_exec(db, record)
