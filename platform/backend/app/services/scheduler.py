"""定时任务调度服务：APScheduler in-process 封装。

设计决策（2026-08 grilling 定稿）：
- 单进程假设：部署为单 worker uvicorn，APScheduler 进程内调度安全；
  启动时检测 WEB_CONCURRENCY>1 打警告（多 worker 会重复触发）
- 优雅降级：未安装 APScheduler 时调度功能整体关闭（available=False），
  路由层返回明确错误，其余功能不受影响（同 DBClient 降级模式）
- 重叠保护（两层）：APScheduler 的 max_instances=1 + coalesce=True 只约束触发函数本身
  （它把执行提交给执行主管就返回），真正防叠加的是触发函数里的执行级检查——
  用例还有「由定时触发、没结束」的执行时跳过本轮（2026-12-08 补，此前间隔小于执行时长
  会并发叠加）。按用例算、不分触发源（2026-12-10）：同一个用例既挂在单用例定时里、
  又出现在某个方案里时，两边的定时不会叠加执行。「检查 → 建记录」持用例级锁：
  同一个用例可以配多个定时任务，也可能与「立即执行」同时触发
- 错过不补跑：misfire_grace_time=60s，重启窗口内错过的触发直接丢弃
  （MeterSphere 同款语义）
- 时区固定 Asia/Shanghai，用户配置按本地时间理解
- 触发动作复用现有执行通道：execution_launcher（与手动执行同一条编排路径，
  TokenCache 共享锁统一生效），trigger_type="schedule" 落库可溯源
- 配置存 test_schedules / execution_plans 业务表，jobstore 用内存
  （重启时从表全量重建，不引入 SQLAlchemyJobStore 的 pickle 污染）

job id 规范：schedule-{schedule_id}（单用例定时）/ plan-{plan_id}（方案内嵌定时），
与业务表主键一一对应；reload 双源扫描两张业务表全量重建。
"""
import threading
import logging
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

try:
    from apscheduler.schedulers.background import BackgroundScheduler
    from apscheduler.triggers.cron import CronTrigger
    from apscheduler.triggers.interval import IntervalTrigger

    APSCHEDULER_AVAILABLE = True
except ImportError:
    APSCHEDULER_AVAILABLE = False

TZ = "Asia/Shanghai"
MISFIRE_GRACE = 60  # 秒：错过超过 60s 的触发直接丢弃，不补跑
# 由定时触发的两种来源：防重叠按用例算，两种一起算（见 _scheduled_run_in_flight）
SCHEDULED_TRIGGERS = ("schedule", "plan_schedule")

from .. import models
from ..core.settings import settings
from ..crud.executions import ACTIVE_STATUSES, _RUNNING_ZOMBIE_HOURS
from ..database import SessionLocal
from ..runtime.supervisor import QueueFull
from ..core.errors import TriggerSkipped
from .execution_launcher import LaunchMember, build_launch_plans, commit_launch, fail_unlaunched_records
from .plan_executor import run_plan

logger = logging.getLogger(__name__)


def _job_id(schedule_id: int) -> str:
    return f"schedule-{schedule_id}"


def _plan_job_id(plan_id: int) -> str:
    return f"plan-{plan_id}"


# 用例级发射锁（见 _run_schedule_job）：防叠加检查与建记录之间不能被同用例的另一个触发插进来。
# 单进程部署下进程内锁就够；条目数 = 配过定时任务的用例数，不回收
_launch_locks_guard = threading.Lock()
_launch_locks: dict[int, threading.Lock] = {}


def _case_launch_lock(case_id: int) -> threading.Lock:
    with _launch_locks_guard:
        lock = _launch_locks.get(case_id)
        if lock is None:
            lock = threading.Lock()
            _launch_locks[case_id] = lock
        return lock


class SchedulerService:
    """进程内单例调度器；APScheduler 缺失时所有方法降级为 no-op"""

    def __init__(self):
        self._scheduler: BackgroundScheduler | None = None
        self._lock = threading.Lock()

    @property
    def available(self) -> bool:
        return APSCHEDULER_AVAILABLE

    @property
    def running(self) -> bool:
        """调度器已启动（与 available 区分：装了但没启动 / 已关闭时为 False）"""
        return self._scheduler is not None

    def start(self) -> None:
        """启动调度器并从业务表全量加载启用中的定时任务（应用 startup 时调用）"""
        if not APSCHEDULER_AVAILABLE:
            logger.warning("[定时任务] 未安装 APScheduler，定时执行功能已关闭（pip install APScheduler 后重启启用）")
            return
        if not settings.single_worker:
            logger.warning("[定时任务] 检测到多 worker 部署，定时任务会重复触发！请保持单 worker 或将调度独立部署")
        with self._lock:
            if self._scheduler is not None:
                return
            self._scheduler = BackgroundScheduler(timezone=TZ)
            self._scheduler.start()
        # 先移除孤儿 job（上次运行遗留的已删任务），再加载当前启用项
        self.reload()

    def shutdown(self) -> None:
        with self._lock:
            if self._scheduler is not None:
                self._scheduler.shutdown(wait=False)
                self._scheduler = None

    # ---------- 业务表 ↔ 调度器 同步 ----------
    def reload(self) -> None:
        """按业务表全量重建 job（启动时用；运行期增删改走 add/remove 单点同步）。

        双源扫描：单用例定时（test_schedules）+ 方案内嵌定时
        （execution_plans：配置了 schedule_type 且双开关开）。
        """
        if self._scheduler is None:
            return
        db = SessionLocal()
        try:
            schedules = db.query(models.TestSchedule).filter(models.TestSchedule.enabled.is_(True)).all()
            plans = db.query(models.ExecutionPlan).filter(
                models.ExecutionPlan.enabled.is_(True),
                models.ExecutionPlan.schedule_enabled.is_(True),
                models.ExecutionPlan.schedule_type.isnot(None)).all()
            live_ids = {_job_id(s.id) for s in schedules} | {_plan_job_id(p.id) for p in plans}
            # 清理孤儿 job：调度器里有但业务表已删/已停用
            for job in self._scheduler.get_jobs():
                if job.id not in live_ids:
                    self._scheduler.remove_job(job.id)
            count = 0
            for s in schedules:
                before = len(self._scheduler.get_jobs())
                self._upsert_job(s)
                if len(self._scheduler.get_jobs()) > before:
                    count += 1
            plan_count = 0
            for p in plans:
                before = len(self._scheduler.get_jobs())
                self._upsert_plan_job(p)
                if len(self._scheduler.get_jobs()) > before:
                    plan_count += 1
            if schedules or plans:
                logger.info("[定时任务] 已加载 %s/%s 个用例定时、%s/%s 个方案定时",
                      count, len(schedules), plan_count, len(plans))
        finally:
            db.close()

    def _upsert_job(self, schedule: models.TestSchedule) -> None:
        """按 schedule 配置构建触发器并注册/替换 job；配置非法时跳过（不中断其他任务）"""
        assert self._scheduler is not None
        trigger = self._build_trigger(schedule.schedule_type, schedule.interval_minutes, schedule.daily_time)
        if trigger is None:
            logger.warning("[定时任务] schedule#%s 触发配置非法（type=%s），已跳过", schedule.id, schedule.schedule_type)
            return
        self._scheduler.add_job(
            _run_schedule_job,
            trigger=trigger,
            id=_job_id(schedule.id),
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=MISFIRE_GRACE,
            kwargs={"schedule_id": schedule.id},
        )
        self._sync_next_run(schedule.id)

    def _upsert_plan_job(self, plan: models.ExecutionPlan) -> None:
        """按方案内嵌定时构建触发器并注册/替换 job；配置非法时跳过"""
        assert self._scheduler is not None
        trigger = self._build_trigger(plan.schedule_type, plan.schedule_interval_minutes,
                                      plan.schedule_daily_time)
        if trigger is None:
            logger.warning("[方案定时] plan#%s 触发配置非法（type=%s），已跳过", plan.id, plan.schedule_type)
            return
        self._scheduler.add_job(
            _run_plan_job,
            trigger=trigger,
            id=_plan_job_id(plan.id),
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=MISFIRE_GRACE,
            kwargs={"plan_id": plan.id},
        )
        self._sync_next_run(plan.id, is_plan=True)

    @staticmethod
    def _build_trigger(schedule_type, interval_minutes, daily_time):
        """interval → IntervalTrigger；daily → CronTrigger；非法配置返回 None。
        单用例定时与方案内嵌定时共用（B 方案：字段名在调用方对齐）"""
        if schedule_type == "interval":
            minutes = interval_minutes or 0
            if minutes < 1:
                return None
            return IntervalTrigger(minutes=minutes, timezone=TZ)
        if schedule_type == "daily":
            hh, mm = _parse_daily_time(daily_time)
            if hh is None:
                return None
            return CronTrigger(hour=hh, minute=mm, timezone=TZ)
        return None

    def _sync_next_run(self, schedule_id: int, *, is_plan: bool = False) -> None:
        """把调度器计算的下次触发时间回写业务表（冗余展示字段；两源共用）"""
        assert self._scheduler is not None
        db = SessionLocal()
        try:
            jid = _plan_job_id(schedule_id) if is_plan else _job_id(schedule_id)
            job = self._scheduler.get_job(jid)
            if not job or not job.next_run_time:
                return
            # 分支查询而非二选一模型变量：mypy 无法对联合模型的 query 收窄属性
            if is_plan:
                prow = db.query(models.ExecutionPlan).filter(
                    models.ExecutionPlan.id == schedule_id).first()
                if prow:
                    prow.next_run_at = job.next_run_time.replace(tzinfo=None)
                    db.commit()
            else:
                srow = db.query(models.TestSchedule).filter(
                    models.TestSchedule.id == schedule_id).first()
                if srow:
                    srow.next_run_at = job.next_run_time.replace(tzinfo=None)
                    db.commit()
        finally:
            db.close()

    # ---------- 运行期单点同步（路由层调用） ----------
    def add_or_update(self, schedule: models.TestSchedule) -> None:
        """新增/更新定时任务：启用则注册 job，禁用则移除"""
        if self._scheduler is None:
            return
        if schedule.enabled:
            self._upsert_job(schedule)
        else:
            self.remove(schedule.id)

    def remove(self, schedule_id: int) -> None:
        if self._scheduler is None:
            return
        try:
            self._scheduler.remove_job(_job_id(schedule_id))
        except Exception:
            pass  # job 不存在（未启用/已移除）视为幂等成功

    # ---------- 方案内嵌定时（B 方案）：与单用例定时平行的同步入口 ----------
    def upsert_plan_job(self, plan: models.ExecutionPlan) -> None:
        """方案定时增改后的同步入口（plans 路由调用）：
        配置了 schedule_type 且方案/定时双开关开 → 注册，否则移除 job"""
        if self._scheduler is None:
            return
        if plan.schedule_type and plan.enabled and plan.schedule_enabled:
            self._upsert_plan_job(plan)
        else:
            self.remove_plan_job(plan.id)

    def remove_plan_job(self, plan_id: int) -> None:
        """方案删除/清定时/关开关时移除 job（幂等；执行记录 plan_id 无外键、历史存活）；
        连带清 next_run_at——job 已不在，残留的「下次」时间必不会到来，只会误导"""
        if self._scheduler is None:
            return
        try:
            self._scheduler.remove_job(_plan_job_id(plan_id))
        except Exception:
            pass
        db = SessionLocal()
        try:
            row = db.query(models.ExecutionPlan).filter(models.ExecutionPlan.id == plan_id).first()
            if row and row.next_run_at is not None:
                row.next_run_at = None
                db.commit()
        finally:
            db.close()

    def remove_by_case(self, case_id: int) -> None:
        """删除用例时连带清理其所有定时 job（业务表由路由层级联删）"""
        if self._scheduler is None:
            return
        db = SessionLocal()
        try:
            ids = [s.id for s in db.query(models.TestSchedule).filter(models.TestSchedule.case_id == case_id).all()]
            for sid in ids:
                self.remove(sid)
        finally:
            db.close()

    def remove_by_env(self, env_id: int) -> None:
        """删除环境时连带清理引用该环境的定时 job（业务表由路由层删）"""
        if self._scheduler is None:
            return
        db = SessionLocal()
        try:
            ids = [s.id for s in db.query(models.TestSchedule).filter(models.TestSchedule.env_id == env_id).all()]
            for sid in ids:
                self.remove(sid)
        finally:
            db.close()

    def trigger_now(self, schedule_id: int) -> bool:
        """立即触发一次（「立即执行」按钮）：直接执行任务函数，不走调度排队"""
        _run_schedule_job(schedule_id)
        return True


def _parse_daily_time(value: str | None):
    """解析 HH:MM；非法返回 (None, None)"""
    if not value or ":" not in value:
        return None, None
    try:
        parts = value.split(":", 1)
        hh, mm = int(parts[0]), int(parts[1])
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return hh, mm
    except (ValueError, IndexError):
        pass
    return None, None


def _validate_schedule_payload(schedule_type, interval_minutes, daily_time) -> None:
    """调度配置整体校验（单用例定时与方案内嵌定时共用口径）；非法抛 ValueError。

    路由层捕获转 400/503，错误信息直给前端。
    """
    if schedule_type not in ("interval", "daily"):
        raise ValueError("schedule_type 仅支持 interval / daily")
    if schedule_type == "interval":
        if not interval_minutes or interval_minutes < 1:
            raise ValueError("间隔分钟数必须 ≥ 1")
    else:
        hh, _ = _parse_daily_time(daily_time)
        if hh is None:
            raise ValueError("每日时刻格式应为 HH:MM（24小时制）")


def _scheduled_run_in_flight(db: Session, case_id: int) -> models.ExecutionRecord | None:
    """这个用例现在有没有「由定时触发、还没结束」的执行（排队中或执行中）；有就返回那条记录。

    不分触发源：用例定时（schedule）和方案定时（plan_schedule）一起算。此前各管各的——
    同一个用例既挂在单用例定时里、又出现在某个方案里（或出现在两个方案里）时，两边的定时
    各自查到「我这一路没有在跑」，同一条写接口被并发叠加执行。
    手动触发的执行不算：用户主动点的执行不该压住定时。

    只看僵尸阈值内开始的记录：更早的 running 是线程失联留下的僵尸，不该永久压住后续调度。"""
    window_start = datetime.now() - timedelta(hours=_RUNNING_ZOMBIE_HOURS)
    return (db.query(models.ExecutionRecord)
            .filter(models.ExecutionRecord.case_id == case_id,
                    models.ExecutionRecord.trigger_type.in_(SCHEDULED_TRIGGERS),
                    models.ExecutionRecord.status.in_(ACTIVE_STATUSES),
                    models.ExecutionRecord.started_at >= window_start)
            .first())


@contextmanager
def _case_launch_locks(case_ids: Iterable[int]) -> Iterator[None]:
    """同时持有几个用例的发射锁：按 id 升序依次拿，谁都不会等着对方手里的那把（不会死锁）。"""
    with ExitStack() as stack:
        for case_id in sorted(set(case_ids)):
            stack.enter_context(_case_launch_lock(case_id))
        yield


def _run_schedule_job(schedule_id: int, *, raise_errors: bool = False) -> None:
    """定时触发动作：加载 schedule → 校验用例存在 → 创建执行记录 → 提交执行。

    与手动执行同一条编排路径（execution_launcher），TokenCache 共享登录统一生效。
    环境严格绑定：执行环境取 case.env_id（schedule 上的 env_id 已废止）。
    自愈（不报错刷屏）：定时任务行已不存在 → 移除 job；用例已被删除 → 禁用该 schedule 并移除 job。

    「检查 → 建记录」持用例级锁（_launch_scheduled_case）：同一个用例可以配多个定时任务
    （两个任务的触发时刻对得上时天天同时触发），也可能与「立即执行」撞车。不加锁的话两个
    触发各自查到「没有在跑」再分别建记录，防重叠检查就形同虚设。

    调度线程里跑（默认）：失败只记日志、自愈，不让一次异常拖垮调度器。手动「立即执行」
    （run_schedule_now）传 raise_errors=True：被拒 / 跳过的原因要回给点按钮的人。
    """
    db = SessionLocal()
    try:
        schedule = db.query(models.TestSchedule).filter(models.TestSchedule.id == schedule_id).first()
        if not schedule:
            # 业务行已删而 job 漏删（删除流程在事务提交后才移除 job，中间进程退出就会留下）
            scheduler_service.remove(schedule_id)
            return
        with _case_launch_lock(schedule.case_id):
            _launch_scheduled_case(db, schedule_id, raise_errors=raise_errors)
    except Exception:
        if raise_errors:
            raise
        logger.exception("[定时任务] schedule#%s 触发失败", schedule_id)
    finally:
        db.close()


def run_schedule_now(schedule_id: int) -> None:
    """手动「立即执行」：与定时触发同一条路径，但不吞错——队列已满（429）、数据集不可执行（400）、
    任务已停用或上一轮尚未结束（409）都如实回给调用方。此前一律回「已触发执行」，
    实际这一轮什么也没跑。"""
    _run_schedule_job(schedule_id, raise_errors=True)


def _launch_scheduled_case(db: Session, schedule_id: int, *, raise_errors: bool = False) -> None:
    """持用例级锁发射一轮：重新读任务与用例 → 防重叠检查 → 建记录 → 提交执行。

    raise_errors 的含义见 _run_schedule_job：为真时，下面每个「跳过本轮」的出口都改成抛出原因。"""
    # 等锁期间别的触发可能已经提交了执行记录。MySQL / TiDB 的一致性读是快照读：本会话读
    # 任务行时已经取了快照，沿用它看不到之后提交的记录——先结束读事务，再重新读。
    db.commit()
    schedule = db.query(models.TestSchedule).filter(models.TestSchedule.id == schedule_id).first()
    if not schedule:
        scheduler_service.remove(schedule_id)
        if raise_errors:
            raise TriggerSkipped("定时任务已被删除")
        return
    if not schedule.enabled:
        scheduler_service.remove(schedule_id)
        if raise_errors:
            raise TriggerSkipped("该定时任务已停用：请先启用，或直接到用例列表执行")
        return
    case = db.query(models.TestCase).filter(models.TestCase.id == schedule.case_id).first()
    if not case:
        # 引用用例已删除：自愈——禁用并移除
        schedule.enabled = False
        schedule.next_run_at = None
        db.commit()
        scheduler_service.remove(schedule_id)
        logger.warning("[定时任务] schedule#%s 引用的用例已删除，已自动禁用", schedule_id)
        if raise_errors:
            raise TriggerSkipped("定时任务引用的用例已删除，任务已自动停用")
        return
    # 防重叠：这个用例上一轮由定时触发的执行还没结束就跳过本轮。
    # APScheduler 的 max_instances=1 管不到这里——本函数把执行提交给执行主管就返回了，
    # 真正耗时的执行在别的线程里，间隔小于执行时长时同一个用例会被并发叠加执行
    # （写接口重复提交）。由哪个定时任务触发的都算（见 _scheduled_run_in_flight）
    busy = _scheduled_run_in_flight(db, case.id)
    if busy:
        logger.info("[定时任务] schedule#%s 用例「%s」上一轮定时执行（#%s）尚未结束，跳过本轮",
                    schedule_id, case.name, busy.id)
        if raise_errors:
            raise TriggerSkipped("上一轮定时执行尚未结束，本次未触发：可到执行记录里查看或终止")
        return
    # 数据驱动（周期8）：绑定数据集的用例按行展开，每行一条 trigger_type=schedule 记录；
    # 多行批量失败聚合成一条通知（与手动执行同策略，编排统一在 execution_launcher）
    try:
        assert schedule.created_by is not None  # 定时任务必由用户创建
        plan = build_launch_plans(db, schedule.created_by, [LaunchMember(case)],
                                  trigger_type="schedule")[0]
    except ValueError as e:
        logger.warning("[定时任务] schedule#%s 数据集不可执行，跳过本轮: %s", schedule_id, e)
        if raise_errors:
            raise
        return
    except QueueFull as e:
        # 执行队列已满：建记录之前就被拒，一条记录都没留。下一轮到点再试
        logger.warning("[定时任务] schedule#%s 执行队列已满，跳过本轮: %s", schedule_id, e)
        if raise_errors:
            raise
        return
    try:
        commit_launch([plan])
    except Exception as e:
        # 记录已经落库成「排队中」，却没有线程会执行它们（「检查放得下」与「提交」之间队列刚好
        # 被别的提交占满、线程起不来）：当场收尾成失败。不收尾的话它们一直停在排队中——
        # 用例在僵尸阈值内不能保存，这个用例的定时任务也被「上一轮尚未结束」压住
        fail_unlaunched_records(db, [plan], e)
        if isinstance(e, QueueFull):
            logger.warning("[定时任务] schedule#%s 执行队列在提交时被占满，跳过本轮（记录已标成失败）: %s",
                           schedule_id, e)
        else:
            logger.exception("[定时任务] schedule#%s 提交执行失败（记录已标成失败）", schedule_id)
        if raise_errors:
            raise
        return
    # 真的触发出去了才记「最近触发时间」：被拒 / 跳过的那一轮不算
    schedule.last_run_at = datetime.now()
    db.commit()


def _run_plan_job(plan_id: int) -> None:
    """方案定时触发动作：加载方案 → 双开关校验 → run_plan（trigger_type=plan_schedule）。

    与手动一键同一条编排路径（plan_executor），成员失败互不影响；
    方案已删除 → 移除 job（自愈）；预检失败（成员用例/数据集不可执行）→
    打印跳过本轮（自愈语义，同单用例定时对 ValueError 的处理）。
    last_run_at 由 run_plan 回写；执行人归属方案创建者（审计可追溯）。
    """
    db = SessionLocal()
    try:
        plan = db.query(models.ExecutionPlan).filter(models.ExecutionPlan.id == plan_id).first()
        if not plan:
            scheduler_service.remove_plan_job(plan_id)
            return
        if not plan.enabled or not plan.schedule_enabled:
            logger.info("[方案定时] plan#%s 方案/定时开关已关，跳过本轮", plan_id)
            return
        # 防重叠：任何一个成员用例还有「由定时触发、没结束」的执行，本轮整个方案都不跑
        #（成员是并行执行的，只跑一部分等于换了一个方案）。成员用例的发射锁一并持有：
        # 另一个方案或单用例定时和本方案共用成员时，「检查 → 建记录」之间不能被它插进来
        with _case_launch_locks(item.case_id for item in plan.items):
            # 等锁期间别的触发可能已经提交了执行记录、或者改了方案的开关。MySQL / TiDB 的一致性读是
            # 快照读：本会话读方案行时已经取了快照，沿用它看不到之后提交的记录——先结束读事务，
            # 再重新读方案和成员（同单用例定时那一路）
            db.commit()
            plan = db.query(models.ExecutionPlan).filter(models.ExecutionPlan.id == plan_id).first()
            if plan is None or not plan.enabled or not plan.schedule_enabled:
                logger.info("[方案定时] plan#%s 方案已删除或方案/定时开关已关，跳过本轮", plan_id)
                return
            busy = next(((item.case_id, record) for item in plan.items
                         if (record := _scheduled_run_in_flight(db, item.case_id))), None)
            if busy is not None:
                logger.info("[方案定时] plan#%s 成员用例 #%s 上一轮定时执行（#%s）尚未结束，跳过本轮",
                            plan_id, busy[0], busy[1].id)
                return
            assert plan.created_by is not None  # 方案必由用户创建
            run_plan(db, plan, plan.created_by, trigger_type="plan_schedule")
    except ValueError as e:
        logger.warning("[方案定时] plan#%s 成员预检失败，跳过本轮: %s", plan_id, e)
    except QueueFull as e:
        logger.warning("[方案定时] plan#%s 执行队列已满，跳过本轮: %s", plan_id, e)
    except Exception:
        logger.exception("[方案定时] plan#%s 触发失败", plan_id)
    finally:
        db.close()


scheduler_service = SchedulerService()
