"""executions 域：执行记录的创建与清理。

router 只管 HTTP 语义与触发后台执行；记录创建/批量创建/清理收敛到此，
消除 router 内联 ORM 与 legacy 中无人调用的 create_execution 死代码。

状态（重构路线图批次 3）：queued（已受理、排队中）→ running（执行中）→ success / failed；
另有 terminated（用户终止）、interrupted（进程重启或停机时被中断，可续跑）。
"""
from datetime import datetime, timedelta

from sqlalchemy import func
from sqlalchemy.orm import Session

from .. import models
from ..core.settings import settings

# 还没结束的状态：排队中 + 执行中。保存拦截、定时防重叠、启动对账都按它算
ACTIVE_STATUSES = ("queued", "running")
# 终态：interrupted = 进程重启或停机时被中断（没跑完，可续跑）
FINAL_STATUSES = ("success", "failed", "terminated", "interrupted")
# 进程重启 / 停机时，未结束的记录等不到线程来收尾；原因分「已在跑」和「还在排队」两种写
INTERRUPTED_BY_RESTART = "服务重启，执行被中断；可在报告页「断点续跑」"
INTERRUPTED_IN_QUEUE = "服务重启时仍在排队，未开始执行；可重新执行"
STOPPED_IN_QUEUE = "服务停止时仍在排队，未开始执行；可重新执行"
STOPPED_WHILE_RUNNING = "服务停止时执行未结束，被中断；可在报告页「断点续跑」"


def create_execution(db: Session, case_id: int, env_id: int | None, user_id: int,
                     trigger_type: str = "manual",
                     dataset_id: int | None = None, dataset_row: dict | None = None,
                     plan_id: int | None = None, plan_run_id: str | None = None,
                     commit: bool = True) -> models.ExecutionRecord:
    """创建一条执行记录（触发执行前先落库，前端立即可轮询）。

    执行主管开着时初始状态是「排队中」，真正开跑才变「执行中」；关着时沿用「执行中」。
    commit=False 时只 flush 不提交：调用方（execution_launcher）建完一批记录后
    确认队列放得下再统一提交，被拒的请求一条记录都不留。
    dataset_id/dataset_row：数据驱动执行时的数据行快照（失败可溯源是哪行）。
    plan_id：执行方案来源（一键/方案定时/方案成员），纯溯源无外键。
    plan_run_id：方案运行标识，同一次方案执行产生的记录相同（终止成员时只连带这一次运行）。
    """
    record = models.ExecutionRecord(
        case_id=case_id, env_id=env_id, status="queued" if settings.execution_supervisor else "running",
        created_by=user_id, trigger_type=trigger_type, dataset_id=dataset_id, dataset_row=dataset_row,
        plan_id=plan_id, plan_run_id=plan_run_id,
    )
    db.add(record)
    db.flush()
    if commit:
        db.commit()
    return record


# 僵尸 running 判定阈值：进程重启会杀执行线程，记录永远停在 running（无结束回调）。
# 超过该时长的 running 视为僵尸，不再据此拦截保存（误拦会让用例永远无法修改）
_RUNNING_ZOMBIE_HOURS = 6


def running_execution_of(db: Session, case_id: int) -> models.ExecutionRecord | None:
    """用例当前未结束的记录：排队中或执行中（用于保存拦截）。僵尸记录（超时未结束）返回 None。"""
    cutoff = datetime.now() - timedelta(hours=_RUNNING_ZOMBIE_HOURS)
    return (db.query(models.ExecutionRecord)
            .filter(models.ExecutionRecord.case_id == case_id,
                    models.ExecutionRecord.status.in_(ACTIVE_STATUSES),
                    models.ExecutionRecord.started_at >= cutoff)
            .order_by(models.ExecutionRecord.id.desc())
            .first())


def ensure_case_not_running(db: Session, case_id: int, what: str = "保存") -> None:
    """执行中的用例禁止改编排/数据集（运行线程读的是库内配置，改了会串版本）。
    命中抛 ValueError，由路由层转 409 提示。"""
    rec = running_execution_of(db, case_id)
    if rec:
        rid = f"#{rec.id}" if rec.id else ""
        raise ValueError(
            f"用例正在执行中{rid}，为避免运行与编辑串版本，{what}已被阻止；"
            f"请等执行结束，或到执行记录中手动终止后再保存")


def cleanup_old_records(db: Session, cutoff: datetime) -> int:
    """删除 started_at 早于 cutoff 的执行记录（Step/Assertion 级联），返回删除数"""
    old_execs = db.query(models.ExecutionRecord).filter(
        models.ExecutionRecord.started_at < cutoff
    ).all()
    for exec_obj in old_execs:
        db.delete(exec_obj)
    db.commit()
    return len(old_execs)


def _interrupt(db: Session, records, *, running: str, queued: str, summarize=None) -> int:
    """把一批未结束的记录标成 interrupted，返回实际改动的条数。

    原因按每条记录当时的状态写：还在排队的写 queued（一步都没跑，可重新执行），在跑的写 running
    （可断点续跑）。调用方交进来的「阶段」只是它那一眼的判断——已经出队、线程还没把记录改成
    执行中的那几条，实际上还在排队。在跑过的记录由 summarize 补上「跑到哪了」的统计（None = 补不了）。

    写入是带条件的 UPDATE（只改状态没变的行），并按实际改了几行算：查询与写入之间记录刚好跑完的话，
    它的 success 不会被改成 interrupted。"""
    changed = 0
    for record in records:
        was_queued = record.status == "queued"
        summary = {**(record.summary or {}), "error": queued if was_queued else running}
        extra = summarize(db, record) if (summarize and not was_queued) else None
        if extra:
            summary = {**summary, **extra}
        changed += (db.query(models.ExecutionRecord)
                    .filter(models.ExecutionRecord.id == record.id,
                            models.ExecutionRecord.status == record.status)
                    .update({"status": "interrupted", "ended_at": datetime.now(), "summary": summary},
                            synchronize_session=False))
    if changed:
        db.commit()
    for record in records:
        touch_case_last_exec(db, record)
    return changed


def fail_stale_running_executions(db: Session, summarize=None) -> int:
    """启动对账：把上一个进程遗留的「排队中 / 执行中」记录收尾成 interrupted，返回处理条数。

    进程重启会杀掉执行线程，这些记录永远等不到线程的收尾写入。此前它们一直停在
    running：报告页永远「执行中」，用例在僵尸阈值内被保存拦截，定时任务也被
    「上一轮尚未结束」压住。原因写进 summary.error；在跑过的记录由 summarize 补上进度
    （通过数、未执行的节点），编排指纹仍在的可以续跑。

    只应在单 worker 部署的启动流程里调用——多 worker 时别的进程可能真有执行在跑。"""
    stale = db.query(models.ExecutionRecord).filter(models.ExecutionRecord.status.in_(ACTIVE_STATUSES)).all()
    if stale:
        _interrupt(db, stale, running=INTERRUPTED_BY_RESTART, queued=INTERRUPTED_IN_QUEUE, summarize=summarize)
    return len(stale)


def interrupt_executions(db: Session, execution_ids: list[int], *, running: str, queued: str,
                         summarize=None) -> int:
    """优雅停机时用：把一批未结束的记录标成 interrupted，返回实际改动的条数。
    已经是终态的（执行自己先结束了、或被终止）不动。参数含义见 _interrupt。"""
    records = (db.query(models.ExecutionRecord)
               .filter(models.ExecutionRecord.id.in_(execution_ids),
                       models.ExecutionRecord.status.in_(ACTIVE_STATUSES)).all()) if execution_ids else []
    if not records:
        return 0
    return _interrupt(db, records, running=running, queued=queued, summarize=summarize)


def plan_run_siblings(db: Session, record: models.ExecutionRecord) -> list[models.ExecutionRecord]:
    """同一次方案运行里其余未结束的记录——终止一个成员时连带终止的范围。

    按运行标识（plan_run_id）算：同一个方案跑了两遍，终止其中一遍的成员不该把另一遍也停掉。
    运行标识出现之前的记录没有它：只连带同样没有标识的记录（部署那一刻还没跑完的那一批），
    不波及之后带着标识的新运行。排队中的成员也算——批量执行时多数成员都在排队。"""
    if not record.plan_id:
        return []
    query = (db.query(models.ExecutionRecord)
             .filter(models.ExecutionRecord.plan_id == record.plan_id,
                     models.ExecutionRecord.id != record.id,
                     models.ExecutionRecord.status.in_(ACTIVE_STATUSES)))
    if record.plan_run_id:
        query = query.filter(models.ExecutionRecord.plan_run_id == record.plan_run_id)
    else:
        query = query.filter(models.ExecutionRecord.plan_run_id.is_(None))
    return query.all()


def terminate_executions(db: Session, reasons: dict[int, str]) -> tuple[list[int], list[models.ExecutionRecord]]:
    """终止接口用：把一批未结束的记录标成 terminated（reasons：id → 写进摘要的原因）。
    返回 (实际改到的 id, 查到的未结束记录)。已经是终态的不动。

    每条都是带条件的 UPDATE（只改仍未结束的行）：查询与写入之间执行刚好跑完的话，
    它的成功 / 失败不被改成已终止——此前无条件写入，偶尔把刚跑完的成功记成「已终止」。

    用例「最近执行」的回写不在这里做：接口要先给正在跑的线程发取消信号（越早越好），
    而回写要逐条往返数据库——由调用方放在信号之后（touch_cases）。"""
    records = (db.query(models.ExecutionRecord)
               .filter(models.ExecutionRecord.id.in_(list(reasons)),
                       models.ExecutionRecord.status.in_(ACTIVE_STATUSES)).all())
    return _terminate_records(db, records, reasons), records


def _terminate_records(db: Session, records, reasons: dict[int, str]) -> list[int]:
    """逐条做带条件的 UPDATE，返回实际改到的 id（records 是查询时看到的未结束记录）。

    条件是「仍未结束」，不限「等于查询时读到的状态」：终止的原因不依赖状态是排队中还是执行中，
    而记录完全可能在查询之后、写入之前开跑——限定状态没变的话这一条就改不到：
    接口回了已终止，信号也没发，执行却照常跑完。"""
    done: list[int] = []
    for record in records:
        changed = (db.query(models.ExecutionRecord)
                   .filter(models.ExecutionRecord.id == record.id,
                           models.ExecutionRecord.status.in_(ACTIVE_STATUSES))
                   .update({"status": "terminated", "ended_at": datetime.now(),
                            "summary": {**(record.summary or {}), "error": reasons[record.id]}},
                           synchronize_session=False))
        if changed:
            done.append(record.id)
    if done:
        db.commit()
    return done


def touch_cases(db: Session, records) -> None:
    """一批记录终结之后回写用例的「最近执行」列（统计列，失败静默，见 touch_case_last_exec）。"""
    for record in records:
        touch_case_last_exec(db, record)


def claim_for_resume(db: Session, record_id: int) -> bool:
    """把一条失败 / 已中断的记录改成排队中（退路下是执行中），返回是否改到了。

    带条件的 UPDATE：改到了才算数。两个标签页同时点续跑时第二个改 0 行——不带条件的话，
    两个线程会各自把这条记录跑一遍。"""
    changed = (db.query(models.ExecutionRecord)
               .filter(models.ExecutionRecord.id == record_id,
                       models.ExecutionRecord.status.in_(("failed", "interrupted")))
               .update({"status": "queued" if settings.execution_supervisor else "running",
                        "started_at": datetime.now(), "ended_at": None},
                       synchronize_session=False))
    db.commit()
    return bool(changed)


def touch_case_last_exec(db: Session, record: models.ExecutionRecord) -> None:
    """执行终结后回写用例最近执行时间/结果（列表排序与一眼判读用）。

    幂等，失败静默：统计列不在执行关键路径上，回写异常不得影响执行收尾。
    批量执行下多行并发回写同一用例时最后写者胜——各行 started_at 同批近同，
    语义仍是「最近一次执行」。
    """
    if record.status in ACTIVE_STATUSES:
        return
    cid = getattr(record, "case_id", None)
    if cid is None:
        return
    try:
        db.query(models.TestCase).filter(models.TestCase.id == cid).update(
            {models.TestCase.last_exec_at: record.started_at,
             models.TestCase.last_exec_status: record.status},
            synchronize_session=False,
        )
        db.commit()
    except Exception as e:  # noqa: BLE001
        print(f"[最近执行回写] case#{cid} 回写失败（忽略）: {e}")


def aggregate_stats(db: Session, project_id: int | None, days: int) -> dict:
    """近 N 天执行统计（数据库端 group_by 聚合）：{count, passed, rate, days}。

    rate=None 表示窗口内无执行记录；工作台与 /executions/stats 共用口径。
    项目过滤走派生归属（2026-11-13）：跨系统用例的执行计入每个涉及项目。
    """
    from .legacy import case_project_visible
    since = datetime.now() - timedelta(days=days)
    # ExecutionRecord 无 created_at，时间口径用 started_at（default=now）
    q = db.query(models.ExecutionRecord).filter(models.ExecutionRecord.started_at >= since)
    if project_id is not None:
        q = q.join(models.TestCase, models.ExecutionRecord.case_id == models.TestCase.id) \
             .filter(case_project_visible(db, project_id))
    rows = q.with_entities(models.ExecutionRecord.status, func.count()) \
            .group_by(models.ExecutionRecord.status).all()
    by_status = {s: c for s, c in rows}
    total = sum(by_status.values())
    passed = by_status.get("success", 0)
    return {"count": total, "passed": passed,
            "rate": round(passed * 100 / total) if total else None, "days": days}
