"""方案域（执行方案）：查询与成员数聚合。

方案 = 执行配置组合（成员独立并行，语义见 services/plan_executor）；
业务校验在服务层，本模块只做数据访问。审计名回填复用 crud.fill_audit_names。
"""
from sqlalchemy import func
from sqlalchemy.orm import Session

from .. import models


def get_plan(db: Session, plan_id: int) -> models.ExecutionPlan | None:
    return db.query(models.ExecutionPlan).filter(models.ExecutionPlan.id == plan_id).first()


def list_plans(db: Session, project_id: int | None = None) -> list[models.ExecutionPlan]:
    """方案列表（新→旧），每项挂 item_count（数据库端聚合，展示字段非列）。"""
    q = db.query(models.ExecutionPlan)
    if project_id is not None:
        q = q.filter(models.ExecutionPlan.project_id == project_id)
    objs = q.order_by(models.ExecutionPlan.id.desc()).all()
    counts = {}
    if objs:
        rows = db.query(models.ExecutionPlanItem.plan_id, func.count()).filter(
            models.ExecutionPlanItem.plan_id.in_([o.id for o in objs])).group_by(
            models.ExecutionPlanItem.plan_id).all()
        counts = {r[0]: r[1] for r in rows}
    for o in objs:
        setattr(o, "item_count", counts.get(o.id, 0))
    return objs


def attach_env_names(db: Session, objs: list[models.ExecutionPlan]) -> None:
    """每项挂 env_names（成员用例绑定环境的去重名称，展示字段非列）。

    环境跟用例走（用例 env_id），方案本身不存环境；成员悬空或用例未绑环境
    时不贡献名称。三次批量查询（items/cases/envs），不给列表页添 N+1。"""
    if not objs:
        return
    items = db.query(models.ExecutionPlanItem).filter(
        models.ExecutionPlanItem.plan_id.in_([o.id for o in objs])).all()
    case_ids = {i.case_id for i in items}
    case_env = {}
    if case_ids:
        for c in db.query(models.TestCase).filter(models.TestCase.id.in_(case_ids)).all():
            if c.env_id:
                case_env[c.id] = c.env_id
    env_names = {}
    env_ids = set(case_env.values())
    if env_ids:
        for e in db.query(models.Environment).filter(models.Environment.id.in_(env_ids)).all():
            env_names[e.id] = e.name
    by_plan: dict[int, list[str]] = {}
    for i in items:
        name = env_names.get(case_env.get(i.case_id, -1))
        if name and name not in by_plan.setdefault(i.plan_id, []):
            by_plan[i.plan_id].append(name)
    for o in objs:
        setattr(o, "env_names", by_plan.get(o.id, []))
