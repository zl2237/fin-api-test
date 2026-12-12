"""executions 域：执行记录的创建与清理。

router 只管 HTTP 语义与触发后台执行；记录创建/批量创建/清理收敛到此，
消除 router 内联 ORM 与 legacy 中无人调用的 create_execution 死代码。

状态（重构路线图批次 3）：queued（已受理、排队中）→ running（执行中）→ success / failed；
另有 terminated（用户终止）、interrupted（进程重启或停机时被中断，可续跑）。

一条执行在运行时的状态流转也在这里（排队结束 → 开跑 → 收尾，断点续跑前的清理与取材）：
每个函数一个短事务、写成带条件的 UPDATE，由 runtime/execution.py 按阶段调用。
"""
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from collections.abc import Sequence
from typing import Any

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from .. import models
from ..core.json_budget import is_truncated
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
    """执行中的用例禁止改编排/数据集。执行读的是开跑前的配置快照，此时保存不会影响正在跑的
    那一条——拦着是因为报告会和当前配置对不上，续跑时又要按新配置重新组装请求。
    命中抛 ValueError，由路由层转 409 提示。"""
    rec = running_execution_of(db, case_id)
    if rec:
        rid = f"#{rec.id}" if rec.id else ""
        raise ValueError(
            f"用例正在执行中{rid}：执行读的是开跑时的配置，此时保存会让报告和当前配置对不上，"
            f"{what}已被阻止；请等执行结束，或到执行记录中手动终止后再保存")


def unfinished_executions(db: Session, *, case_ids: Sequence[int] = (),
                          env_ids: Sequence[int] = ()) -> list[models.ExecutionRecord]:
    """这些用例上、这些环境上还没结束的执行（排队中或执行中，不含僵尸），最新的在前。
    用于删除拦截：删掉正在执行的用例 / 环境 / 项目，执行线程照常往下跑，结果和步骤却没处记了。"""
    conds = []
    if case_ids:
        conds.append(models.ExecutionRecord.case_id.in_(case_ids))
    if env_ids:
        conds.append(models.ExecutionRecord.env_id.in_(env_ids))
    if not conds:
        return []
    cutoff = datetime.now() - timedelta(hours=_RUNNING_ZOMBIE_HOURS)
    return (db.query(models.ExecutionRecord)
            .filter(or_(*conds),
                    models.ExecutionRecord.status.in_(ACTIVE_STATUSES),
                    # 没有开始时间的未结束记录（脏数据）同样算没结束：不能因为比不出先后就放行
                    or_(models.ExecutionRecord.started_at.is_(None),
                        models.ExecutionRecord.started_at >= cutoff))
            .order_by(models.ExecutionRecord.id.desc())
            .all())


def _chunks(values: list, size: int = 500):
    """分批：IN (...) 里的个数有上限（SQLite 默认 999 个变量）"""
    for index in range(0, len(values), size):
        yield values[index:index + size]


def cleanup_old_records(db: Session, cutoff: datetime, project_id: int | None = None) -> int:
    """删除 started_at 早于 cutoff 的执行记录（连同步骤和断言），返回实际删了几条。

    给了 project_id 只删这个项目的：执行记录靠它所属的用例归到项目上，用例已经没了的记录不算在内。
    按主键整批删除、看实际删了几行：管理员和项目创建人都能点清理，两次同时到达时后到的一方
    不会因为「要删的行已经被删掉」出错（MySQL 上逐个 ORM 删除会这样）
    """
    query = db.query(models.ExecutionRecord.id).filter(models.ExecutionRecord.started_at < cutoff)
    if project_id is not None:
        own_cases = db.query(models.TestCase.id).filter(models.TestCase.project_id == project_id)
        query = query.filter(models.ExecutionRecord.case_id.in_(own_cases))
    ids = [record_id for (record_id,) in query.all()]
    if not ids:
        return 0
    removed = 0
    for records in _chunks(ids):
        steps = [step_id for (step_id,) in db.query(models.StepRecord.id)
                 .filter(models.StepRecord.execution_id.in_(records)).all()]
        for batch in _chunks(steps):
            db.query(models.AssertionRecord).filter(models.AssertionRecord.step_id.in_(batch)).delete(
                synchronize_session=False)
        for batch in _chunks(steps):
            db.query(models.StepRecord).filter(models.StepRecord.id.in_(batch)).delete(synchronize_session=False)
        removed += (db.query(models.ExecutionRecord).filter(models.ExecutionRecord.id.in_(records))
                    .delete(synchronize_session=False))
    db.commit()
    return removed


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


# ---- 一条执行在运行时的状态流转（runtime/execution.py 调用；每个函数一个短事务） ----

def begin_execution(db: Session, execution_id: int) -> bool:
    """排队结束、真正开跑：queued → running，耗时起点写现在，立即提交（列表页马上从「排队中」
    变成「执行中」）。返回这条执行要不要继续：排队期间被终止的记录不再执行；记录已不存在也不继续。
    执行主管关着时记录一建就是 running，照常执行。

    写成带条件的 UPDATE（只改仍在排队中的行），并按实际改了几行来定：工作线程拿到执行之后、
    落「执行中」之前，终止接口 / 停机可能已经先写了终态——无条件写入会把它顶掉，
    接口回了「已终止」、执行却照常跑完。"""
    changed = (db.query(models.ExecutionRecord)
               .filter(models.ExecutionRecord.id == execution_id,
                       models.ExecutionRecord.status == "queued")
               .update({"status": "running", "started_at": datetime.now()}, synchronize_session=False))
    if changed:
        db.commit()
        return True
    status = (db.query(models.ExecutionRecord.status)
              .filter(models.ExecutionRecord.id == execution_id).scalar())
    db.rollback()
    return bool(status == "running")


def mark_execution_started(db: Session, execution_id: int, fingerprint: str) -> None:
    """真正开始执行的这一刻写耗时起点和编排结构指纹（只改仍在执行中的行）。

    耗时不包含排队等待（旧做法下串行批次里排在后面的记录，一建就是提交时刻）。指纹从开跑起
    就在记录上：第一步还没落库就被停机打断的，续跑也找得到结构依据（续跑入口要求记录带指纹）"""
    (db.query(models.ExecutionRecord)
     .filter(models.ExecutionRecord.id == execution_id, models.ExecutionRecord.status == "running")
     .update({"started_at": datetime.now(), "orchestration_fingerprint": fingerprint},
             synchronize_session=False))
    db.commit()


def write_outcome(db: Session, execution_id: int, status: str, summary: dict, ended_at: datetime) -> bool:
    """执行收尾：把结果写进记录，返回是否写进去了。

    只在记录仍未结束时写：终止接口、优雅停机可能已经先写了 terminated / interrupted（各带原因），
    不能被这里的结果覆盖。例外是执行途中自己看到了终止：那时交上来的就是 terminated，
    要把「执行到哪」的统计补进那条记录（审计 REL-10）。

    条件写「仍未结束」而不是「等于读到的状态」：UPDATE 读的是最新提交的版本，
    不受本会话旧快照的影响"""
    allowed = ACTIVE_STATUSES + (("terminated",) if status == "terminated" else ())
    changed = (db.query(models.ExecutionRecord)
               .filter(models.ExecutionRecord.id == execution_id,
                       models.ExecutionRecord.status.in_(allowed))
               .update({"status": status, "summary": summary, "ended_at": ended_at},
                       synchronize_session=False))
    db.commit()
    return bool(changed)


# ---- 断点续跑前对旧步骤的清理与取材 ----

def node_bindings_of(db: Session, case_id: int) -> list[tuple[str, Any]]:
    """用例各节点配置行的结构级绑定 (node_id, api_id)，按行、不去重——续跑前重算编排结构指纹的输入
    （无配置节点 api_id=None）。开跑前读快照时写进报告的指纹用的是同一批行、同一个式子
    （runtime/snapshot.py 的 bindings）：两边必须逐字同口径，否则报告里存的指纹对不上、续跑被拒"""
    return [(row.node_id, row.api_id) for row in
            db.query(models.CaseNodeConfig).filter(models.CaseNodeConfig.case_id == case_id).all()]


def prune_steps_from_first_unfinished(db: Session, execution_id: int) -> int:
    """断点续跑清理旧步骤：首个非成功步骤起的所有步骤（含其断言）删除，返回删除条数。不提交。

    调用方是 runtime/persistence.py 的 ResumingStore：清旧步骤和落这一轮的第一步在同一个事务里——
    新步骤没落成，旧步骤就还在，报告仍找得到续跑的起点。

    失败即停语义下通常只有一条失败记录；多次续跑 / 人工标记失败场景下，首个非成功之后
    可能残留上次续跑段的 success 步骤（僵尸步骤与新重跑步骤并存致报告重复）——
    它们将被本次重跑覆盖，一并删除。
    ORM 逐条 delete 走 cascade 清掉关联 AssertionRecord，避免批量 delete 绕过级联留孤儿。
    """
    steps = (db.query(models.StepRecord)
             .filter(models.StepRecord.execution_id == execution_id)
             .order_by(models.StepRecord.id).all())
    removed = 0
    stale = False
    for step in steps:
        stale = stale or step.status != "success"
        if stale:
            db.delete(step)
            removed += 1
    db.flush()
    return removed


def replay_snapshot_for(db: Session, execution_id: int, node_id: str):
    """续跑起点的响应快照（response_body / response_status / response_time_ms / request_headers /
    request_body）；没有可用的快照返回 None。

    上次失败仅因提取 / 断言（请求层已成功）时，续跑用这份快照重跑提取和断言、不重发请求；
    请求层失败（组装失败 / HTTP 错误 / 业务码失败 / 超时）返回 None——仍需真实重发。

    判定口径：响应码 2xx/3xx 且响应体 dict 不含 error 键（请求层失败时步骤响应体
    固定为 {"error": 原因}，见 DagExecutor._execute_node 各失败分支）。
    落库时超过上限被截断的响应、请求体同样不可用：它们只是前半截——拿半截响应重跑提取和
    断言会得到错的结果，半截请求体回放进变量池后会被下游节点当成完整值用。这种情况真实重发。
    """
    step = (db.query(models.StepRecord)
            .filter(models.StepRecord.execution_id == execution_id,
                    models.StepRecord.node_id == node_id,
                    models.StepRecord.status != "success")
            .order_by(models.StepRecord.id.desc())
            .first())
    if not step:
        return None
    body = step.response_body
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except Exception:
            body = None
    ok_status = isinstance(step.response_status, int) and 200 <= step.response_status < 400
    if not (ok_status and isinstance(body, dict) and "error" not in body and not is_truncated(body)):
        return None
    if is_truncated(step.request_body):
        return None
    return SimpleNamespace(response_body=body, response_status=step.response_status,
                           response_time_ms=step.response_time_ms or 0,
                           request_headers=step.request_headers or {},
                           request_body=step.request_body or {})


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
