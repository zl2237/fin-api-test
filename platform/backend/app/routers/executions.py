from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from .. import crud, models, schemas
from ..auth import get_current_user, require_project_manager
from ..crud import executions as exec_domain
from ..database import get_db
from ..core.settings import settings
from ..services.execution_launcher import (
    LaunchMember,
    build_launch_plans,
    commit_launch,
    fail_unlaunched_records,
    release_queued,
    resolve_launch_items,
)
from ..runtime.launch import cancel_executions
from ..services import replay_service

router = APIRouter(prefix="/api", tags=["执行"])


# 并发数与单用例执行次数的上限配置在 core/settings.py
# （EXECUTION_MAX_CONCURRENCY / EXECUTION_MAX_RUN_COUNT），批量执行与方案共用同一口径


def _validate_concurrency(concurrency: int) -> None:
    cap = settings.execution_max_concurrency
    if concurrency < 1 or concurrency > cap:
        raise HTTPException(400, f"并发数须在 1~{cap} 之间")


@router.post("/testcases/{case_id}/execute", response_model=schemas.ExecutionRecordOut)
def execute(case_id: int, data: schemas.ExecutionCreate, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """触发用例执行（异步）：立即创建执行记录并返回（排队中），后台线程执行。
    执行队列放不下时回 429，一条记录都不留。
    前端通过 GET /executions/{id} 轮询执行状态。
    环境严格绑定：一律用用例绑定的环境（case.env_id），请求里的 env_id 兼容忽略。
    数据集（绑定多选语义）：dataset_id 显式指定 → 该套；缺省 → 用例唯一 bound 数据集；
    绑定多套且未指定 → 400（请用执行确认面板/批量执行/方案）。"""
    if data.case_id != case_id:
        raise HTTPException(400, "case_id 不一致")
    # 并发数要在建记录之前校验：build_launch_plans 一执行，记录就已落库，
    # 放在它后面校验的话，回 400 的同时会留下一条没有线程执行的记录（批量执行那一路就是这样修的）
    _validate_concurrency(data.concurrency)
    case = crud.get_testcase(db, case_id)
    if not case:
        raise HTTPException(404, f"用例不存在: {case_id}")

    dataset_ids: list[int] | None
    if data.dataset_id is not None:
        dataset_ids = [data.dataset_id]
    else:
        bounds = crud.list_bound_datasets(db, case.id)
        if not bounds:
            raise HTTPException(400, "用例未绑定数据集：请先在用例列表「绑定数据集」勾选")
        if len(bounds) > 1:
            raise HTTPException(400, f"用例绑定了 {len(bounds)} 个数据集，单次执行请显式指定 dataset_id"
                                     "（或用批量执行/方案多套并行）")
        dataset_ids = [bounds[0].id]
    try:
        plan = build_launch_plans(db, user.id, [LaunchMember(case, dataset_ids)],
                                  concurrency=data.concurrency)[0]
    except ValueError as e:
        raise HTTPException(400, str(e))
    try:
        commit_launch([plan], concurrency=data.concurrency)
    except Exception as e:
        # 提交失败：记录已落库却不会有线程执行，当场收尾（队列已满时请求本身也被拒，见 QueueFull）
        fail_unlaunched_records(db, [plan], e)
        raise
    # 线程起不来的记录已被后台当场收尾：响应里给库里的真实状态，而不是提交前的「排队中」
    db.expire_all()
    return plan.records[0]


@router.post("/testcases/batch-execute", response_model=list[schemas.ExecutionRecordOut])
def batch_execute(data: schemas.BatchExecutionCreate, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """批量执行多个用例：为每个用例创建执行记录（排队中）并立即返回，
    后台线程执行，并发数可配（concurrency=1 逐个串行，一个结束再下一个；
    缺省 4 并行，同环境共享登录 token 防互踢）。前端可轮询各 record 状态。
    环境严格绑定：每个用例各自用绑定环境（case.env_id），批次可混环境。
    数据集（绑定多选语义）：每个用例按其全部 bound 数据集各展开一条记录，
    与其他条目一并平铺提交。
    执行次数：counts 与 case_ids 一一对应（缺省全 1），如 A×3、B×1、C×2，
    记录数 = Σ(各用例 bound 数据集数 × 次数)。"""
    if not data.case_ids:
        raise HTTPException(400, "请至少选择一个用例")
    _validate_concurrency(data.concurrency)
    # 次数参数校验：长度对齐 + 下界 1（上限仅防手滑，正常压测循环也够用）
    if data.counts is None:
        counts = [1] * len(data.case_ids)
    else:
        if len(data.counts) != len(data.case_ids):
            raise HTTPException(400, "counts 长度必须与 case_ids 一致")
        run_cap = settings.execution_max_run_count
        if any(c < 1 or c > run_cap for c in data.counts):
            raise HTTPException(400, f"执行次数须在 1~{run_cap} 之间")
        counts = data.counts

    # 先校验、后建记录。此前逐个用例「建记录 → 下一个校验失败」，前面用例的记录
    # 已经建成 running 却永远不会被提交执行，还会让这些用例在僵尸阈值内被保存拦截
    launches: list[tuple] = []
    for case_id, run_count in zip(data.case_ids, counts):
        case = crud.get_testcase(db, case_id)
        if not case:
            raise HTTPException(404, f"用例不存在: {case_id}")
        try:
            resolve_launch_items(db, case)
        except ValueError as e:
            raise HTTPException(400, f"用例 {case.name}: {e}")
        launches.append((case, run_count))

    # 整批记录建在同一个事务里，队列按整批的条数问：后面的用例不可执行、或整批放不下（429）时
    # 一条记录都不留。逐个用例建记录并各自提交的话，前面用例的记录会留下来
    try:
        plans = build_launch_plans(db, user.id,
                                   [LaunchMember(case, None, run_count) for case, run_count in launches],
                                   concurrency=data.concurrency)
    except ValueError as e:
        raise HTTPException(400, str(e))

    # 全部用例平铺成一批交给执行主管（这一批的并发上限 = concurrency，1 即串行）
    try:
        commit_launch(plans, concurrency=data.concurrency)
    except Exception as e:
        # 提交失败（如线程数耗尽）：记录已经落库却没有线程会执行，当场收尾
        fail_unlaunched_records(db, plans, e)
        raise
    # 线程起不来的记录已被后台当场收尾：响应里给库里的真实状态，而不是提交前的「排队中」
    db.expire_all()
    return [record for plan in plans for record in plan.records]


@router.get("/executions", response_model=schemas.ExecutionListOut)
def list_executions(case_id: int | None = None, project_id: int | None = None, created_by: int | None = None,
                    limit: int = 50, offset: int = 0, case_name: str | None = None, status: str | None = None,
                    start_time: datetime | None = None, end_time: datetime | None = None,
                    plan_id: int | None = None, env_id: int | None = None,
                    sort_by: str = "id", order: str = "desc",
                    db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """筛选（状态/时间范围/执行方案/环境）与排序全部服务端处理，返回 {items, total} 信封：
    分页组件翻页/整页排序口径才正确；total 与列表同口径过滤"""
    if sort_by not in crud.EXECUTION_SORT_FIELDS:
        raise HTTPException(400, f"不支持的排序字段: {sort_by}")
    if order not in ("asc", "desc"):
        raise HTTPException(400, "order 仅支持 asc / desc")
    objs = crud.list_executions(db, case_id=case_id, project_id=project_id, created_by=created_by,
                                limit=limit, offset=offset, case_name=case_name, status=status,
                                start_time=start_time, end_time=end_time, plan_id=plan_id,
                                env_id=env_id, sort_by=sort_by, order=order)
    total = crud.count_executions(db, case_id=case_id, project_id=project_id, created_by=created_by,
                                  case_name=case_name, status=status, start_time=start_time,
                                  end_time=end_time, plan_id=plan_id, env_id=env_id)
    crud.fill_audit_names_batch(db, objs)
    crud.fill_exec_names(db, objs)
    return {"items": objs, "total": total}


@router.get("/executions/stats", response_model=schemas.ExecutionStatsOut)
def execution_stats(days: int = 7, project_id: int | None = None,
                    db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """近 N 天执行统计（工作台用）：全量聚合口径，不受列表 200 条截断影响。
    聚合实现收敛在 crud.executions.aggregate_stats（与工作台 summary 共用口径）。
    需注册在 /executions/{exec_id} 之前。"""
    if days < 1 or days > 365:
        raise HTTPException(400, "天数须在 1~365 之间")
    return exec_domain.aggregate_stats(db, project_id, days)


@router.delete("/executions/cleanup", response_model=schemas.CleanupResultOut)
def cleanup_executions(days: int = 30, project_id: int | None = None, db: Session = Depends(get_db),
                       user: models.User = Depends(get_current_user)):
    """手动清理指定天数前的执行记录（含步骤和断言）。需在 /{exec_id} 之前注册。

    不带 project_id：清理所有项目，仅管理员可操作。
    带 project_id：只清理这个项目的记录（按执行记录所属的用例归到项目上），管理员或项目的创建人可操作。
    """
    if project_id is None:
        if user.role != "admin":
            raise HTTPException(403, "需要管理员权限")
    else:
        project = crud.get_project(db, project_id)
        if project is None:
            raise HTTPException(404, "项目不存在")
        require_project_manager(user, project, "清理这个项目的执行记录")
    if days < 1:
        raise HTTPException(400, "天数必须大于 0")
    cutoff = datetime.now() - timedelta(days=days)
    count = exec_domain.cleanup_old_records(db, cutoff, project_id=project_id)
    return {"message": f"已清理 {count} 条 {days} 天前的执行记录", "deleted": count, "days": days}


@router.post("/executions/steps/{step_id}/replay", response_model=schemas.StepReplayOut,
             response_model_exclude_unset=True)
def replay_step(step_id: int, data: schemas.StepReplayRequest,
                db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """报告页节点重放：按步骤快照定位接口，用原执行环境重发一次并同口径跑
    提取与断言（编排与口径详见 services/replay_service.replay_step_once）"""
    return replay_service.replay_step_once(db, user, step_id, data.body_override)


@router.post("/executions/{exec_id}/resume", response_model=schemas.ExecutionRecordOut)
def resume_execution(exec_id: int, db: Session = Depends(get_db),
                     user: models.User = Depends(get_current_user)):
    """断点续跑：从首个未成功节点起，用当前配置 + 当前数据集重新真实执行
    （校验与线程编排详见 services/replay_service.resume_execution_async）"""
    return replay_service.resume_execution_async(db, user, exec_id)


@router.get("/executions/{exec_id}", response_model=schemas.ExecutionRecordOut)
def get_execution(exec_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    obj = crud.get_execution(db, exec_id)
    if not obj:
        raise HTTPException(404, "执行记录不存在")
    crud.fill_audit_names(db, obj)
    crud.fill_exec_names(db, obj)
    return obj


@router.post("/executions/{exec_id}/terminate", response_model=schemas.ExecutionRecordOut)
def terminate_execution(exec_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """手动终止执行（排队中或执行中的记录）。

    - 活动执行：执行线程收到取消信号后提前退出——最多再把当前这一个请求跑完，不再进入
      下一次重试；剩余节点并入未执行统计。排队中的记录轮到它时不再执行，
      占着的队列名额当场释放
    - 僵尸记录（进程重启致后台线程丢失）：直接落 terminated
    - 方案成员：连带终止**同一次**方案运行里其余排队 / 执行中的成员——同一个方案跑了两遍，
      终止其中一遍不影响另一遍（运行标识上线之前的记录按方案整体算）
    - 这条执行在处理期间自己跑完了：它的成功 / 失败原样保留，不会被改成已终止
    """
    obj = crud.get_execution(db, exec_id)
    if not obj:
        raise HTTPException(404, "执行记录不存在")
    if obj.status not in exec_domain.ACTIVE_STATUSES:
        raise HTTPException(400, "仅排队中或执行中的记录可终止")
    reasons = {exec_id: f"用户 {user.username} 手动终止"}
    for child in exec_domain.plan_run_siblings(db, obj):
        reasons[child.id] = "方案成员执行被手动终止，连带终止"
    done, touched = exec_domain.terminate_executions(db, reasons)
    # 落库之后先发信号，再做别的：正在跑的线程越早看到越好。排队中的先从等待队列里摘掉，
    # 名额立刻还给后面的提交；在跑的发取消信号，线程尽快收尾
    release_queued(done)
    cancel_executions({execution_id: reasons[execution_id] for execution_id in done})
    exec_domain.touch_cases(db, touched)       # 用例「最近执行」的回写：逐条往返数据库，放在信号之后
    db.expire_all()
    obj = crud.get_execution(db, exec_id)
    if obj is None:      # 处理期间记录被清理了
        raise HTTPException(404, "执行记录不存在")
    crud.fill_audit_names(db, obj)
    crud.fill_exec_names(db, obj)
    cascaded = len(done) - (exec_id in done)   # 目标自己在处理期间跑完了的话，done 里没有它
    if cascaded:
        obj.summary = {**(obj.summary or {}), "cascaded": cascaded}
    return obj
