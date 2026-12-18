"""方案执行器：一键执行与方案定时的唯一编排入口。

并行组合（2026-11-12 B3 删链定案，串行链/轮次/相邻传参已废止）：
成员相互独立（无依赖、无变量传递、无阻断），各自「选中数据集 × run_count」
条记录按 plan.concurrency 平铺成一批提交。跨系统链路用融合用例编排
（跨项目接口 + 节点级环境绑定），不再由方案组织传参。

两阶段执行（run_plan 核心不变量，见 execution_launcher 模块注释的扩展约定）：
①预检全部成员——环境绑定 + plan_case_expansion 只读试算（数据集悬空、
  无数据行均在此报错），失败抛 ValueError，零记录产生；
②建记录——全部成员的记录在同一个事务里建成、执行队列放得下整批才一起提交
  （build_launch_plans，成员级多选数据集 + run_count），再一次 commit_launch 并行提交。
预检让报错点名是哪个成员；建记录整批一个事务，后面成员出问题时一条记录都不留。

API 平台数据集为单套语义（每个数据集恒第 1 行），成员记录数 = 选中数据集数 × run_count。
"""
import uuid
from datetime import datetime

from sqlalchemy.orm import Session

from .. import crud, models
from ..crud.executions import FINAL_STATUSES
from ..core.settings import settings
from . import dataset_service
from .dataset_excel import check_import_size, plan_excel_expansions
from .execution_launcher import LaunchMember, build_launch_plans, commit_launch, fail_unlaunched_records


def validate_plan_items(db, items: list) -> None:
    """保存时校验方案成员（全量校验，不落库；items 为 PlanItemIn 或同形对象）。

    - case 必须存在（可跨项目）
    - dataset_ids 非空时：各数据集存在且属于该成员用例（复用执行面板换绑同口径）
    - run_count 1~EXECUTION_MAX_RUN_COUNT（与执行路由的批量执行共用同一口径）
    """
    run_cap = settings.execution_max_run_count
    for i, item in enumerate(items, start=1):
        case = crud.get_testcase(db, item.case_id)
        if not case:
            raise ValueError(f"第 {i} 个成员的用例不存在（id={item.case_id}）")
        for ds_id in (item.dataset_ids or []):
            dataset_service.validate_binding(db, case, ds_id)
        if not 1 <= item.run_count <= run_cap:
            raise ValueError(f"第 {i} 个成员「{case.name}」执行次数须在 1~{run_cap} 之间")


def _ensure_item_env(db: Session, case) -> None:
    """现场 Excel 成员的环境预检（口径与 _validate_item_launchable 的环境段一致）。"""
    if not case.env_id:
        raise ValueError(f"成员「{case.name}」未绑定执行环境，请先在用例列表的「执行环境」列选择")
    if not crud.get_environment(db, case.env_id):
        raise ValueError(f"成员「{case.name}」绑定的环境已不存在（id={case.env_id}），请重新绑定")


def _validate_item_launchable(db: Session, item: models.ExecutionPlanItem, case) -> None:
    """执行预检（无副作用）：环境绑定 + 数据集展开试算，口径与真实执行 100% 一致。"""
    if not case.env_id:
        raise ValueError(f"成员「{case.name}」未绑定执行环境，请先在用例列表的「执行环境」列选择")
    if not crud.get_environment(db, case.env_id):
        raise ValueError(f"成员「{case.name}」绑定的环境已不存在（id={case.env_id}），请重新绑定")
    dataset_service.plan_case_expansion(db, case, dataset_ids=item.dataset_ids)


def run_plan(db: Session, plan: models.ExecutionPlan, user_id: int, *,
             trigger_type: str = "plan",
             excel_filename: str | None = None, excel_content: bytes | None = None) -> list[models.ExecutionRecord]:
    """执行方案：预检 → 建记录 → 并行提交（concurrency=方案配置）。

    trigger_type：'plan'（一键）/ 'plan_schedule'（方案定时）。
    excel_content 非空 = 现场 Excel 执行：sheet 按节点显示名匹配成员用例，匹配到的成员
    每套数据（每个数据列）展开一条记录（run_count 不叠加），未匹配的成员按原配置照常执行。
    任何成员不可执行、Excel 无法匹配、或整批放不进执行队列（QueueFull）：
    抛 ValueError / QueueFull（调用方转 400 / 429 或定时跳过本轮），零记录产生。
    返回本次产生的全部执行记录。
    """
    items = sorted(plan.items, key=lambda x: x.sort_order)
    if not items:
        raise ValueError("方案未配置成员，请先在方案编辑中添加用例")

    # 现场 Excel：解析并按节点名匹配成员（无任何匹配 → 报错，零记录产生）
    expansions: dict[int, list[dict]] = {}
    if excel_content:
        check_import_size(excel_content)
        expansions = plan_excel_expansions(db, plan, excel_filename, excel_content)
        if not expansions:
            raise ValueError("Excel 内容与方案成员用例的节点均不匹配"
                             "（sheet 名须为成员用例的节点显示名，请用数据集页导出的文件填写）")

    # 阶段 1：全量预检（只读）——任何失败在产生记录前抛出
    members: list[LaunchMember] = []
    for item in items:
        case = crud.get_testcase(db, item.case_id)
        if not case:
            raise ValueError(f"成员用例已不存在（id={item.case_id}），请移除后重试")
        if case.id in expansions:
            # 现场 Excel 成员：环境校验保留，数据集展开换成 Excel 自备条目（每套一条）
            _ensure_item_env(db, case)
            members.append(LaunchMember(case, explicit_items=expansions[case.id]))
        else:
            _validate_item_launchable(db, item, case)
            members.append(LaunchMember(case, item.dataset_ids, item.run_count))

    # 阶段 2：建记录（成员级多选数据集 + 次数）——整批一个事务，放得下才一起提交
    # 运行标识：这一次产生的全部记录相同。终止其中一个成员时只连带这一次运行
    plans = build_launch_plans(db, user_id, members, concurrency=plan.concurrency,
                               trigger_type=trigger_type, plan_id=plan.id,
                               plan_run_id=uuid.uuid4().hex)
    try:
        commit_launch(plans, concurrency=plan.concurrency)
    except Exception as e:
        # 提交失败：记录已落库为「排队中」却没有线程会执行，当场收尾成失败
        fail_unlaunched_records(db, plans, e)
        raise

    plan.last_run_at = datetime.now()
    db.commit()

    records = [record for plan in plans for record in plan.records]
    _spawn_plan_notify_watcher(plan.id, [r.id for r in records])
    return records


# ============ 方案聚合通知（方案成员不逐条通知，全量结束后一条汇总） ============

def _spawn_plan_notify_watcher(plan_id: int, record_ids: list) -> None:
    """批次线程池无统一收尾点，起后台线程轮询至全部终态。

    5s 粒度轮询（通知延迟可接受）；24h 上限后仍发（带未结束计数）。
    """
    import threading
    from ..database import SessionLocal

    threading.Thread(target=_watch_and_notify, args=(SessionLocal, plan_id, record_ids),
                     name=f"plan-notify-{plan_id}", daemon=True).start()


def _watch_and_notify(SessionLocal, plan_id: int, record_ids: list) -> None:
    import time
    from .notifier import send_plan_notify

    def _all_terminal(db) -> bool:
        rows = (db.query(models.ExecutionRecord.status)
                .filter(models.ExecutionRecord.id.in_(record_ids)).all())
        return bool(rows) and all(s in FINAL_STATUSES for (s,) in rows)

    for _ in range(12 * 60 * 24):  # 24h @ 5s
        time.sleep(5)
        db = SessionLocal()
        try:
            if _all_terminal(db):
                send_plan_notify(db, plan_id, record_ids)
                return
        finally:
            db.close()
    db = SessionLocal()  # 超时兜底：仍发聚合（含未结束计数）
    try:
        send_plan_notify(db, plan_id, record_ids)
    finally:
        db.close()
