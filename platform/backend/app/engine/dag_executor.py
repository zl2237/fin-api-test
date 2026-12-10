"""
DAG 拓扑执行引擎。

复用现有能力：
- core.http_client.HttpClient    （请求 + 401 自动重登 + 业务码校验 + 日志脱敏）
- core.db_client.DBClient        （MySQL 查询，用于 db_query_* 断言）
- engine/functions.py            （单号 / 唯一 ID 生成器，通过内置函数调用）

执行流程：
1. 按 env 构建 HttpClient，按 variables 登录并注册 token 刷新回调
2. 按 env.db_config 构建 DBClient（可选）
3. 对 DAG 做拓扑排序，逐节点执行：
   前置处理 → 发请求 → 后置提取 → 断言 → 落库 StepRecord/AssertionRecord
4. 默认失败即停止（断言失败或请求异常）
"""
import json
import re
import time
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Dict, cast

from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import ObjectDeletedError

# 复用现有项目代码（异常分类已收敛至 services.request_sender）
from ..core.http_client import HttpClient

from .. import models
from ..crud.executions import touch_case_last_exec
from ..services.cipher_service import build_assertion_cipher_ctx
from ..services.contract_sync import node_contract_gaps
from ..services.notifier import send_notify
from ..services.request_sender import send_request
from ..services.runtime_service import build_db_client, build_http_client, login
from .assertion_engine import AssertionEngine
from .context import ExecutionContext
from .events import AssertionResult, DbSink, ExecutionSink, StepResult
from .extractor import Extractor, is_extract_error, soften_optional_extracts
from .prepare_request import prepare_request
from .report_context import iter_replay_paths
from .topo import topo_order
from . import waits
from .waits import Cancellation

# 失败尝试快照的响应体截断上限（字符）：保留可读原文供排查，防大列表响应随重试次数膨胀
_RETRY_SNAPSHOT_LIMIT = 2000


def _clip_response(response: Any, limit: int = _RETRY_SNAPSHOT_LIMIT) -> Any:
    """失败尝试的响应体截断：≤limit 原样返回（dict/list 保留结构），超限存
    {"__truncated__": True, "text": 前 limit 字符}——快照求可读不求全量。"""
    if isinstance(response, (dict, list)):
        try:
            text = json.dumps(response, ensure_ascii=False)
        except Exception:
            text = str(response)
        return response if len(text) <= limit else {"__truncated__": True, "text": text[:limit]}
    if response is None:
        return None
    text = str(response)
    return text if len(text) <= limit else {"__truncated__": True, "text": text[:limit]}


def _assertion_events(assertion_results: list[dict]) -> list[AssertionResult]:
    """断言求值结果（dict）→ 事件（AssertionResult）：两处产出点共享的转换。"""
    return [AssertionResult(
        type=ar["type"], rule_config=ar, passed=ar["pass"],
        actual=ar.get("actual"), expected=ar.get("expected"),
        message=ar.get("message", ""),
    ) for ar in assertion_results]


class DagExecutor:
    def __init__(self, db: Session, case: models.TestCase, env: models.Environment,
                 execution_record: models.ExecutionRecord | None = None,
                 sink: ExecutionSink | None = None,
                 dataset_row: dict[str, Any] | None = None,
                 suppress_notify: bool = False,
                 start_node: str | None = None,
                 context_seed: dict[str, Any] | None = None,
                 cancellation: Cancellation | None = None):
        self.db = db
        self.case = case
        self.env = env
        # 参数模型 v2：节点命名空间注册表。数据集行数据（各节点入参配置）由
        # context.dataset_vars 承载（不进注册表）；断点续跑 seed 注入各节点命名空间
        self.context = ExecutionContext(dataset_vars=dataset_row,
                                        resume_seed=context_seed)
        # 数据驱动批量执行时抑制逐条通知（由聚合器等全部完成后发一条汇总）
        self.suppress_notify = suppress_notify
        # DB 提取「查询无结果」重查配置同环境级失败重试（node_retry_count/interval）：
        # 被测系统异步落库（如发起付款需求返回后写 sys_pay_demand）瞬时查不到，重查即恢复
        self.extractor = Extractor(
            retry=max(0, getattr(env, "node_retry_count", 0) or 0),
            interval=max(1, getattr(env, "node_retry_interval", 1) or 1))
        self.http_client: HttpClient | None = None
        self.db_client: Any = None
        # 节点级环境绑定（跨系统编排，2026-11-12）：env_id → (env, client, db_client)
        # 按需惰性构建并缓存（各自登录/401 重登互不影响）；默认=用例环境不进缓存
        self._extra_runtimes: dict[int, tuple[Any, HttpClient, Any]] = {}
        # 并发执行场景下由外部预先创建 record 并传入，避免后台线程重复创建
        self._precreated_record = execution_record
        # 事件出口：默认落库；测试/dry-run 注入内存 sink（持久化接缝）
        self.sink: ExecutionSink = sink or DbSink(db)
        # 断点续跑：从 start_node（首个未成功节点）起执行，其前缀为已成功节点
        # （不发请求直接计入 passed）；context_seed 为报告虚拟上下文（前缀成功
        # 步骤的提取值），注入 ${} 统一池供后续节点引用
        self.start_node = start_node
        self.context_seed = context_seed or None
        self._resume_mode = start_node is not None
        # 取消信号的读取端：由执行主管注入（进程内，等待也能被打断）。不注入时退回查库里的
        # 终止标志——退路的旧线程池、单元测试走这条
        self._cancellation = cancellation
        # 节点配置/接口定义预载缓存（execute() 起跑时一次性加载，消执行期
        # 每节点 2 次查询的 N+1）。None = 未预载（直接调 _execute_node 的测试
        # 替身路径），此时逐节点查库，与旧行为一致
        self._node_cache: dict[str, Any] | None = None
        self._api_cache: dict[int, Any] | None = None
        # 契约出入收集（Q3 只标注不阻断）：节点 id → {missing/extra}，
        # 执行收尾聚合进 record.summary.contract_gaps 供报告黄条展示
        self._contract_gaps: dict[str, Any] = {}
        # 契约模板缓存（节点绑定 → key 集，同模板只查一次；None=未绑定/查询失败）
        self._template_cache: dict[int, set[str] | None] = {}
        # 节点 id → 画布中文名：错误消息可读性（node_xxx → 「审核」）
        dag = case.dag_config if isinstance(case.dag_config, dict) else {}
        self._node_labels: dict[str, str] = {
            n.get("id", ""): ((n.get("data") or {}).get("label") or n.get("label") or n.get("id", ""))
            for n in (dag.get("nodes") or [])
            if isinstance(n, dict)
        }

    def _pretty_err(self, msg: str) -> str:
        """错误文本里的 node_xxx 引用替换为「中文名(node_xxx)」，报告一眼可读。"""
        return re.sub(r"node_[A-Za-z0-9_]+",
                      lambda m: f"{self._node_labels.get(m.group(0), m.group(0))}({m.group(0)})",
                      msg)

    # ---------- 请求发送 ----------
    def _send_request(self, api: models.ApiDefinition, body: Any, headers: dict,
                      file_fields: list[tuple[str, str]] | None = None, *,
                      client: HttpClient | None = None,
                      env: Any = None,
                      cipher_out: dict | None = None) -> tuple[int, Any, str | None]:
        """委托共享发送器（与单接口调试同一实现），返回 (status_code, response_body, error_msg)。

        headers 为 prepare_request 组装产物（环境公共头 + 接口 headers_template 覆盖 +
        ${} 求值），发送期间临时替换 client.headers 使接口级 Content-Type 真正生效
        （表单接口据此走表单编码），发完恢复。
        cipher_out 为加密传输密文收集盒（接口 crypto_config 开启时 send_request 填
        "request"/"response"），调用方落 step_records.cipher_snapshot。
        """
        # 超时时间取环境配置（向后兼容：未配置时默认 15 秒）；
        # 跨系统节点传各自运行时（client/env），缺省回落用例环境
        _client = client if client is not None else self.http_client
        _env = env if env is not None else self.env
        timeout = getattr(_env, "timeout", None) or 15
        return send_request(self.db, _client, api, body,
                            file_fields=file_fields, timeout=timeout, headers=headers,
                            cipher_out=cipher_out)

    def _finalize(self, record: models.ExecutionRecord) -> None:
        """收尾落库。终态只在记录仍未结束时写入：终止接口、优雅停机可能已经先写了
        terminated / interrupted（各带原因），不能被这里的汇总覆盖（审计 REL-10）。

        「仍未结束」不看读出来的状态：执行会话自开跑起、到第一步落库之前一直是同一个读事务，
        MySQL / TiDB 的可重复读下读到的还是开跑时的快照，看不到这期间别人写的终态。
        所以写成带条件的 UPDATE（只改仍在排队 / 执行中的行），按实际改了几行来定——
        UPDATE 读的是最新提交的版本。例外是执行途中自己看到了终止标记：那时库里和内存里
        都是 terminated，把统计补上。"""
        try:
            state = sa_inspect(record)
            pending: dict[str, Any] = {key: state.attrs[key].value
                                       for key in models.ExecutionRecord.__table__.columns.keys()
                                       if state.attrs[key].history.has_changes()}
            if not pending:
                self.db.commit()
                return
            allowed = ["queued", "running"] + (["terminated"] if pending.get("status") == "terminated" else [])
            record_id = record.id     # 回滚会让对象过期，到时再读就要查库（记录若已被删就抛错）
        except ObjectDeletedError:
            self.db.rollback()        # 记录在执行期间被删了：没有谁会被覆盖
            return
        # 丢开内存里的改动和开跑以来的读事务：下面按条件重新写
        self.db.rollback()
        #（键是列名；类型标注只过了 dict 不变性的关卡，运行时就是一张「列名 → 值」的表）
        changed = (self.db.query(models.ExecutionRecord)
                   .filter(models.ExecutionRecord.id == record_id,
                           models.ExecutionRecord.status.in_(allowed))
                   .update(cast(Dict[Any, Any], pending), synchronize_session=False))
        if changed:
            self.db.commit()
        else:
            self.db.rollback()      # 已经是别人写的终态：保住它
        try:
            self.db.refresh(record)  # 交还给调用方的也是库里的状态
        except ObjectDeletedError:
            pass                     # 记录已被删除：没有谁会被覆盖

    # ---------- 执行入口 ----------
    def _terminated(self, execution_id: int) -> bool:
        """查询手动终止标记（每步后 sink 已 commit，本查询开新事务能看到
        terminate API 的跨会话提交；REPEATABLE READ 下同事务快照不可见）。"""
        status = (self.db.query(models.ExecutionRecord.status)
                  .filter(models.ExecutionRecord.id == execution_id).scalar())
        return bool(status == "terminated")

    def _signalled(self) -> str | None:
        """只看进程内的取消信号（不查库）：有信号通道时才有值。"""
        return self._cancellation.reason() if self._cancellation is not None else None

    def _stop_reason(self, record: models.ExecutionRecord) -> str | None:
        """这条执行被要求停下了吗：返回原因（写进摘要），没有返回 None。

        先看进程内的取消信号——不用查库，等待重试的途中也能知道；没有信号时再看库里的终止标志。
        信号只在进程内，库里的标志才是全量的：终止接口刚落库、还没来得及发信号的那一瞬间，
        别的进程写的终止、运维手工改库，都只能从库里看到。"""
        signalled = self._signalled()
        if signalled is not None:
            return signalled
        return "手动终止" if self._terminated(record.id) else None

    def execute(self) -> models.ExecutionRecord:
        if self._precreated_record is not None:
            # 并发执行：复用外部已创建的 record（已在请求线程中落库）
            record = self._precreated_record
            if record not in self.db:
                record = self.db.merge(record)
        else:
            record = models.ExecutionRecord(case_id=self.case.id, env_id=self.env.id, status="running")
            self.db.add(record)
            self.db.commit()
            self.db.refresh(record)

        # 耗时口径：started_at 取真正开始执行的时刻，而非批量提交时创建 record 的
        # 时刻——排队等待不计入用例耗时（报告/通知的 duration = ended_at - started_at）
        record.started_at = datetime.now()
        # 取消信号绑到本线程：执行里的等待（重试间隔、节点间等待）由此可以被打断（见 engine/waits.py）
        waits.bind(self._cancellation)

        # 断点续跑 seed 已在 ExecutionContext 构造时注入 __resume__ 命名空间

        # 编排结构指纹：执行时写入（结构级：节点/边/接口绑定，不含参数配置），
        # 供续跑前重算比对；查询失败（测试替身无 all）时跳过不阻塞执行
        try:
            from .orchestration import collect_node_bindings, compute_structure_fingerprint
            record.orchestration_fingerprint = compute_structure_fingerprint(
                self.case.dag_config, collect_node_bindings(self.db, self.case.id))
        except Exception as e:
            print(f"[指纹写入] 跳过（查询失败）: {e}")

        self.http_client = build_http_client(self.env)
        self.db_client = build_db_client(self.env)
        # extractor / assertion_engine 共享 db_client，供 source=db 提取与 db_* 断言使用
        self.extractor.db_client = self.db_client

        total_passed = 0
        total_failed = 0
        error_msg = None
        try:
            # 登录在 try 内，失败时记为执行失败而非 500
            login(self.http_client, self.env)
            dag = self.case.dag_config or {"nodes": [], "edges": []}
            order, leftover = topo_order(dag)
            nodes_map = {n["id"]: n for n in dag.get("nodes", [])}
            # 预载节点配置/接口定义：后续逐节点执行全部走内存（消 N+1）
            self._prime_node_cache()

            # 断点续跑：首个未成功节点之前的步骤都已成功——跳过不发请求，
            # 计入 passed；同时清掉该节点起的旧失败记录（本次续跑重新生成，
            # 报告时间线收敛为「成功前缀 + 续跑段」）
            start_idx = 0
            resume_replay = None
            if self._resume_mode:
                if self.start_node in order:
                    start_idx = order.index(self.start_node)
                    # 起点节点上次「请求已成功」时取响应快照：本次仅重跑提取/断言不发请求
                    resume_replay = self._pick_resume_replay(record.id, self.start_node)
                    self._prune_stale_steps(record.id)
                else:
                    # 节点已不在编排中（结构变更被端点拦截后的防御）：按新编排从头跑
                    print(f"[断点续跑] 起点节点 {self.start_node} 不在编排中，改为全量执行")
                total_passed = start_idx

            terminated = False
            stop_reason = None
            for idx, node_id in enumerate(order):
                if idx < start_idx:
                    continue  # 续跑前缀：已成功，跳过
                # 取消检查点：这条执行被要求停下（终止接口已把记录标成 terminated）→ 剩余节点
                # 并入 leftover，同口径统计；汇总经带条件的写入落库，不会盖掉 terminated 和它的原因
                stop_reason = self._stop_reason(record)
                if stop_reason:
                    terminated = True
                    leftover = leftover + order[idx:]
                    break
                step_passed, wait_ms = self._execute_node(
                    record.id, node_id, nodes_map.get(node_id, {"id": node_id}),
                    replay=resume_replay if (resume_replay is not None and idx == start_idx) else None)
                if step_passed:
                    total_passed += 1
                else:
                    total_failed += 1
                    # 默认失败即停止：后续节点未执行，并入 leftover（与环节点同口径：
                    # 计入失败总数、不落步骤记录，通知里展示"未执行：N 个节点"）
                    leftover = leftover + order[idx + 1:]
                if not step_passed:
                    # 失败是因为这条执行被取消了（等重试时收到信号）：按终止收尾，不算执行失败
                    stop_reason = self._signalled()
                    terminated = stop_reason is not None
                    break
                # 节点间等待：当前节点成功且仍有后续节点时，按配置等待若干毫秒，
                # 给后端处理事务/数据落库留出时间，避免下游接口读到未提交数据。
                # 等待期间被取消就不再往下走
                if idx < len(order) - 1 and wait_ms and wait_ms > 0 and waits.pause(wait_ms / 1000.0):
                    terminated = True
                    stop_reason = self._signalled() or "手动终止"
                    leftover = leftover + order[idx + 1:]         # 等待被取消打断：后面的不跑了
                    break

            if leftover:
                # 未执行的节点计入失败统计但不落步骤记录
                total_failed += len(leftover)

            if terminated:
                record.status = "terminated"
                record.summary = {
                    "total": total_passed + total_failed, "passed": total_passed,
                    "failed": total_failed, "leftover": leftover, "error": stop_reason,
                }
            else:
                record.status = "failed" if total_failed > 0 else "success"
                record.summary = {
                    "total": total_passed + total_failed,
                    "passed": total_passed,
                    "failed": total_failed,
                    "leftover": leftover,
                }
            if self._contract_gaps:
                record.summary["contract_gaps"] = self._contract_gaps
        except Exception as e:
            error_msg = str(e)
            record.status = "failed"
            record.summary = {"total": total_passed + total_failed, "passed": total_passed, "failed": total_failed, "error": error_msg}
            if self._contract_gaps:
                record.summary["contract_gaps"] = self._contract_gaps
        finally:
            waits.release()     # 取消信号随这条执行结束解绑（线程不复用，留着也只是脏状态）
            record.ended_at = datetime.now()
            self._finalize(record)
            # 用例列表「最近执行」回写（统计列，失败静默不影响收尾）
            touch_case_last_exec(self.db, record)
            if self.db_client:
                try:
                    self.db_client.close()
                except Exception as e:
                    print(f"[资源清理] DBClient 关闭失败（忽略）: {e}")
            # 关闭 HTTP session，避免连续执行多个用例时连接池累积导致后续请求超时
            if self.http_client and self.http_client.session:
                try:
                    self.http_client.session.close()
                except Exception as e:
                    print(f"[资源清理] HTTP session 关闭失败（忽略）: {e}")
            # 跨系统节点的独立运行时（若曾构建）：session 与 DB 连接同样关闭
            for _eid, (_e, _client, _db) in getattr(self, "_extra_runtimes", {}).items():
                if _db:
                    try:
                        _db.close()
                    except Exception as e:
                        print(f"[资源清理] 节点环境 #{_eid} DBClient 关闭失败（忽略）: {e}")
                if _client and _client.session:
                    try:
                        _client.session.close()
                    except Exception as e:
                        print(f"[资源清理] 节点环境 #{_eid} HTTP session 关闭失败（忽略）: {e}")
            # 发送执行通知（取数与门控都在 notifier，见其模块注释）
            if getattr(record, "plan_id", None):
                # 方案成员不逐条通知：plan_executor 收尾发一条方案聚合通知（combo 看门狗/chain 链尾）
                print("[通知发送] 跳过逐条通知：方案执行由方案聚合通知汇总发送")
            elif self.suppress_notify:
                print("[通知发送] 跳过逐条通知：数据驱动批量执行由聚合器汇总发送")
            else:
                send_notify(self.db, self.env, self.case, record)
        return record

    # ---------- 单节点执行 ----------
    def _prune_stale_steps(self, execution_id: int) -> int:
        """断点续跑前清理旧记录：首个非成功步骤起的所有步骤（含其断言）删除。

        失败即停语义下通常只有一条失败记录；多次续跑/人工标记失败场景下，
        首个非成功之后可能残留上次续跑段的 success 步骤（exec 1571：僵尸
        步骤与新重跑步骤并存致报告重复）——它们将被本次重跑覆盖，一并删除。
        ORM 逐条 delete 走 cascade 清掉关联 AssertionRecord，避免批量 delete
        绕过级联留孤儿。
        """
        steps = (self.db.query(models.StepRecord)
                 .filter(models.StepRecord.execution_id == execution_id)
                 .order_by(models.StepRecord.id).all())
        removed = 0
        stale = False
        for s in steps:
            stale = stale or s.status != "success"
            if stale:
                self.db.delete(s)
                removed += 1
        if removed:
            self.db.commit()
        return removed

    def _pick_resume_replay(self, execution_id: int, node_id: str) -> SimpleNamespace | None:
        """续跑起点的响应快照提取：上次失败仅因提取/断言（请求层已成功）时，
        返回响应快照供本次仅重跑提取/断言；请求层失败（组装失败/HTTP 错误/
        业务码失败/超时）返回 None——仍需真实重发。

        判定口径：响应码 2xx/3xx 且响应体 dict 不含 error 键（请求层失败时
        步骤响应体固定为 {"error": 原因}，见 _execute_node 各失败分支）。
        """
        s = (self.db.query(models.StepRecord)
             .filter(models.StepRecord.execution_id == execution_id,
                     models.StepRecord.node_id == node_id,
                     models.StepRecord.status != "success")
             .order_by(models.StepRecord.id.desc())
             .first())
        if not s:
            return None
        rb = s.response_body
        if isinstance(rb, str):
            try:
                rb = json.loads(rb)
            except Exception:
                rb = None
        ok_status = isinstance(s.response_status, int) and 200 <= s.response_status < 400
        if not (ok_status and isinstance(rb, dict) and "error" not in rb):
            return None
        return SimpleNamespace(response_body=rb, response_status=s.response_status,
                               response_time_ms=s.response_time_ms or 0,
                               request_headers=s.request_headers or {},
                               request_body=s.request_body or {})

    def _resolve_node_config(self, node_id: str):
        """节点结构配置来源：用例当前 CaseNodeConfig（编排唯一来源，无快照覆盖）。
        仅承载结构层（接口绑定/后置提取/断言/等待）；入参配置见 _resolve_param_config。"""
        if self._node_cache is not None:
            # execute() 已预载全量配置：缓存未命中即该节点确实无配置行
            return self._node_cache.get(node_id)
        return self.db.query(models.CaseNodeConfig).filter(
            models.CaseNodeConfig.case_id == self.case.id,
            models.CaseNodeConfig.node_id == node_id,
        ).first()

    def _resolve_api(self, api_id: int):
        """接口定义：预载缓存命中直接取，否则逐条查库（测试替身路径）。"""
        if self._api_cache is not None:
            return self._api_cache.get(api_id)
        return self.db.query(models.ApiDefinition).filter(
            models.ApiDefinition.id == api_id).first()

    def _prime_node_cache(self) -> None:
        """一次性预载本用例全部节点配置与涉企接口定义。

        消执行期 N+1（每节点 CaseNodeConfig + ApiDefinition 各一次查询）：
        N 节点用例从 2N 次查询降为固定 2 次。查询失败（测试替身无 all）时
        缓存保持 None，_resolve_* 回退逐节点查询，行为不变。
        """
        try:
            rows = (self.db.query(models.CaseNodeConfig)
                    .filter(models.CaseNodeConfig.case_id == self.case.id).all())
            api_ids = sorted({r.api_id for r in rows if r.api_id is not None})
            apis = (self.db.query(models.ApiDefinition)
                    .filter(models.ApiDefinition.id.in_(api_ids)).all()) if api_ids else []
            self._node_cache = {r.node_id: r for r in rows}
            self._api_cache = {a.id: a for a in apis}
        except Exception as e:
            self._node_cache = None
            self._api_cache = None
            print(f"[配置预载] 跳过（查询失败，回退逐节点查询）: {e}")

    def _resolve_param_config(self, node_id: str):
        """节点入参配置来源：数据集行内 per-node 配置（入参收敛到数据集，
        2026-09-30 定案）。行数据 {"nodes": {节点ID: {params}}}。"""
        nodes = self.context.dataset_vars.get("nodes")
        if not isinstance(nodes, dict):
            return None
        rc = nodes.get(node_id)
        if not isinstance(rc, dict):
            return None
        return SimpleNamespace(params=rc.get("params") or {})

    def _template_keys(self, config: Any) -> set[str] | None:
        """节点绑定的契约模板 key 集（契约出入检测口径）；未绑定 → None。

        模板行按 id 缓存（同模板多节点只查一次）；查询失败（测试替身）
        返回 None 退回隐式全量，不阻塞执行。
        """
        tpl_id = getattr(config, "contract_template_id", None)
        if not tpl_id:
            return None
        if tpl_id not in self._template_cache:
            try:
                tpl = (self.db.query(models.ApiContractTemplate)
                       .filter(models.ApiContractTemplate.id == tpl_id).first())
                keys = {k for k in (tpl.field_keys or []) if isinstance(k, str)} if tpl else None
                self._template_cache[tpl_id] = keys or None
            except Exception as e:
                print(f"[契约模板] 读取失败（退回全量字段口径）: {e}")
                self._template_cache[tpl_id] = None
        return self._template_cache[tpl_id]

    def _step_event(self, execution_id: int, node_id: str, api_name: str, api_path: str,
                    api_method: str, started_at: datetime, config,
                    **over: Any) -> StepResult:
        """StepResult 样板收口：失败骨架为默认（空请求/状态 0/耗时 0），
        成功与重放路径的差异字段以 over 覆盖。"""
        fields: dict[str, Any] = dict(
            execution_id=execution_id, node_id=node_id,
            api_name=api_name, api_path=api_path, api_method=api_method,
            request_headers={}, request_body={},
            response_status=0, response_body={},
            response_time_ms=0, started_at=started_at, ended_at=datetime.now(),
            status="failed",
            post_extract=(config.post_extract if config else None) or None,
            extracted_vars={},
            resumed=self._resume_mode,
        )
        fields.update(over)
        return StepResult(**fields)

    def _extract_and_assert(self, node_id: str, config, response_data,
                            status_code: int, elapsed: int, db_client: Any = None,
                            cipher_ctx: dict | None = None,
                            ) -> tuple[dict, list[dict], bool]:
        """后置提取 → 断言（正常执行与续跑重放两条路径共享的收尾）。

        返回 (extracted, assertion_results, tail_passed)。tail_passed 为提取/
        断言口径的通过位——提取未取到的变量（值为 {__error__: 原因}）判节点
        失败：原因在报告提取页与失败通知可见，不在本节点静默放行 None 向下游
        扩散（下游引用会在组装期以更模糊的「取值失败」报错）；与断言失败同
        口径：不触发请求重试。请求层成败由调用方另行合入。
        可选提取（rule.optional）例外：未取到改标 __miss__，不判失败不阻塞
        （字段时有时无的容错口径，见 soften_optional_extracts），仅断言失败
        阻塞用例；注册表仍写 None，下游引用/断言按「无值」消化。
        """
        extracted: dict = {}
        assertion_results: list[dict] = []
        # 跨系统节点：source=db 提取与 db_* 断言查节点所属系统的库；缺省=用例环境
        eff_db = db_client if db_client is not None else self.db_client
        if config and config.post_extract and response_data is not None:
            self.extractor.db_client = eff_db
            extracted = self.extractor.extract(response_data, config.post_extract,
                                               self.context.registry, node_id)
            soften_optional_extracts(extracted, config.post_extract)
        extract_failed = any(is_extract_error(v) for v in extracted.values())
        if config and config.assertions:
            engine = AssertionEngine(self.context.registry, eff_db, self_node=node_id,
                                     cipher_ctx=cipher_ctx)
            assertion_results = engine.evaluate_all(response_data, status_code, elapsed,
                                                    config.assertions)
        tail_passed = not extract_failed and all(r["pass"] for r in assertion_results)
        return extracted, assertion_results, tail_passed

    def _project_binding_env_id(self, project_id: int) -> int | None:
        """跨项目节点未显式绑环境时：项目环境绑定（case_project_envs）→ 该项目默认环境。
        绑定与默认环境映射各查一次并缓存（执行期改绑定不影响进行中的执行）。"""
        if not hasattr(self, "_proj_env_cache"):
            self._proj_env_cache: dict[int, int | None] = {}
            rows = (self.db.query(models.CaseProjectEnv.case_id, models.CaseProjectEnv.project_id,
                                  models.CaseProjectEnv.env_id)
                    .filter(models.CaseProjectEnv.case_id == self.case.id).all())
            self._proj_env_cache = {p: e for _, p, e in rows}
        if project_id in self._proj_env_cache:
            return self._proj_env_cache[project_id]
        env = (self.db.query(models.Environment)
               .filter(models.Environment.project_id == project_id)
               .order_by(models.Environment.sort_order, models.Environment.id.desc()).all())
        default = next((e for e in env if e.is_default), env[0] if env else None)
        env_id = default.id if default else None
        self._proj_env_cache[project_id] = env_id
        return env_id

    def _resolve_node_runtime(self, config, api=None) -> tuple[Any, HttpClient, Any]:
        """节点生效运行时（2026-11-13 优先级重定义）：
        节点显式 env_id > 接口所属项目的环境绑定（跨项目节点）> 该项目默认环境
        > 用例环境（原生节点缺省）。跨项目项目无任何环境时报错——不能静默落到
        用例环境域名上打偏请求。

        额外环境按 env_id 惰性构建（HttpClient+DBClient+login）并缓存复用：
        各环境登录态/401 重登互不影响（EnvTokenCache 本就按 env 隔离）。
        环境被删/登录失败抛异常，由 _execute_node 记为节点失败（下游照常阻断）。
        """
        env_id = getattr(config, "env_id", None) if config is not None else None
        if not env_id:
            api_project = getattr(api, "project_id", None) if api is not None else None
            if api_project is not None and api_project != self.case.project_id:
                env_id = self._project_binding_env_id(api_project)
                if not env_id:
                    raise RuntimeError(
                        f"接口所属项目 #{api_project} 未配置任何环境，无法执行该跨系统节点")
        if not env_id or env_id == getattr(self.env, "id", None):
            if self.http_client is None:
                raise RuntimeError("用例环境客户端未初始化（execute 前）")
            return self.env, self.http_client, self.db_client
        rt = self._extra_runtimes.get(env_id)
        if rt is not None:
            return rt
        env = self.db.get(models.Environment, env_id)
        if env is None:
            raise RuntimeError(f"节点绑定的环境 #{env_id} 不存在（可能已被删除）")
        client = build_http_client(env)
        node_db = build_db_client(env)
        login(client, env)
        rt = (env, client, node_db)
        self._extra_runtimes[env_id] = rt
        return rt

    def _execute_node(self, execution_id: int, node_id: str, node: dict,
                      replay: SimpleNamespace | None = None) -> tuple[bool, int]:
        """执行单个节点。返回 (是否通过, 节点配置的 wait_after_ms)。
        wait_after_ms 表示当前节点执行完后到下一节点请求前的等待毫秒数，由调用方在节点间应用。
        replay 非空 = 断点续跑·提取重放：上次请求已成功，本次不发请求，
        直接用响应快照按当前配置重跑后置提取与断言（改提取/断言配置的核心场景，
        也避免写接口重复建单）。
        """
        config = self._resolve_node_config(node_id)
        param_cfg = self._resolve_param_config(node_id)

        api = None
        if config and config.api_id:
            api = self._resolve_api(config.api_id)

        # 契约出入检测（与接口字段比对；只标注不阻断，不改变任何取值行为）。
        # 节点绑定契约模板时按模板 key 集判（check/submit 等同接口不同形态）
        if api is not None:
            gaps = node_contract_gaps(
                getattr(api, "fields", None),
                (param_cfg.params if param_cfg is not None else {}).get("body"),
                template_keys=self._template_keys(config))
            if gaps:
                self._contract_gaps[node_id] = gaps

        started_at = datetime.now()
        start_ts = time.time()

        # 无配置或无接口定义 → 产出失败事件
        if not api:
            label = node.get("data", {}).get("label") if isinstance(node.get("data"), dict) else node_id
            self.sink.record_step(self._step_event(
                execution_id, node_id, label, "", "", started_at, config,
                response_body={"error": "节点未绑定接口或配置缺失"},
            ))
            return False, 0

        # 节点生效运行时（节点显式绑定 > 项目绑定 > 项目默认 > 用例环境）。
        # 环境被删/登录失败/跨项目无环境记为节点失败（下游照常阻断），不冒泡拖垮整条执行
        try:
            node_env, node_client, node_db = self._resolve_node_runtime(config, api)
        except Exception as e:
            label = node.get("data", {}).get("label") if isinstance(node.get("data"), dict) else node_id
            self.sink.record_step(self._step_event(
                execution_id, node_id, label, "", "", started_at, config,
                response_body={"error": f"节点环境解析/登录失败: {self._pretty_err(str(e))}"},
            ))
            return False, 0

        # 响应验签断言的密钥上下文：按节点生效环境（跨系统节点用其系统环境的密钥库）
        # + 接口加密配置的默认密钥名构建；环境无密钥对 → None（断言按配置缺失报指引）
        cipher_ctx = build_assertion_cipher_ctx(node_env, api)

        # 0. 断点续跑·提取重放：上次请求已成功（响应快照可用），本次不发请求，
        #    直接用快照响应 + 当前配置重跑后置提取与断言；本节点入参也按快照
        #    回放进命名空间（执行期注册发生在组装请求，重放跳过了该步）
        if replay is not None:
            body, headers = replay.request_body, replay.request_headers
            status_code, response_data = replay.response_status, replay.response_body
            elapsed = replay.response_time_ms
            for path, val in iter_replay_paths(body):
                self.context.registry.write(node_id, path, val)
            extracted, assertion_results, tail_passed = self._extract_and_assert(
                node_id, config, response_data, status_code, elapsed, db_client=node_db,
                cipher_ctx=cipher_ctx)
            self.sink.record_step(self._step_event(
                execution_id, node_id, api.name, api.path, api.method, started_at, config,
                request_headers=headers, request_body=body,
                response_status=status_code, response_body=response_data,
                response_time_ms=elapsed,
                status="success" if tail_passed else "failed",
                extracted_vars=extracted, resumed=True,
                assertions=_assertion_events(assertion_results),
            ))
            wait_ms = getattr(config, "wait_after_ms", 0) or 0 if config else 0
            return tail_passed, wait_ms

        # 1. 组装请求（优先级与编排顺序统一在 prepare_request，见其模块注释）；
        # 组装期异常（引用取值失败/SQL 执行失败等）在这里兜底为失败步骤（原因可见），
        # 避免异常冒泡到 execute() 导致本节点无步骤记录
        try:
            parts = prepare_request(api, param_cfg, context=self.context,
                                    self_node=node_id,
                                    base_headers=node_client.headers,
                                    db_client=node_db)
        except Exception as e:
            self.sink.record_step(self._step_event(
                execution_id, node_id, api.name, api.path, api.method, started_at, config,
                response_body={"error": f"请求组装/前置处理失败: {self._pretty_err(str(e))}"},
            ))
            return False, 0
        body, headers, file_fields = parts.body, parts.headers, parts.file_fields

        # 2~4. 发送请求 → 后置提取 → 断言；请求层失败（err 非空：HTTP 状态码/
        # 业务码失败、超时、连接异常）按环境配置自动重试同一请求——被测系统
        # 异步同步（如 ES 分钟级延迟）导致的瞬时失败，稍后原样重发即可恢复，
        # 与报告页手工重放语义一致。断言失败不重试：避免掩盖真实断言问题，
        # 也降低写接口重复提交风险。
        # 重试配置随节点环境（跨系统节点用其系统环境的风控参数）
        retry_limit = max(0, getattr(node_env, "node_retry_count", 0) or 0)
        retry_interval = max(1, getattr(node_env, "node_retry_interval", 1) or 1)
        status_code, response_data, err = 0, None, None
        extracted, assertion_results = {}, []
        step_passed = False
        retry_count = 0
        # 被后续尝试顶替的失败快照：重试成功后主行只留最终响应，首次失败
        # 原因若不留存将永久丢失（报告 1306 提交订单节点的教训）
        retry_history: list[dict[str, Any]] = []
        # 加密传输密文收集盒：接口开启 crypto_config 时 send_request 填入实际
        # 密文（PKCS1v1.5 填充随机，每次 attempt 覆盖——与 retry_history「主行=
        # 最终尝试」语义一致）；未开启则保持空盒，落库时归 None
        cipher_box: dict[str, Any] = {}
        for attempt in range(retry_limit + 1):
            if attempt:
                # 等重试间隔时被取消：不再重发，按上一次的失败结果收尾
                if waits.pause(retry_interval):
                    break
                retry_count = attempt
            attempt_start = time.time()
            # 2. 发送请求（file_fields 非空时走 multipart 通道）
            status_code, response_data, err = self._send_request(
                api, body, headers, file_fields, client=node_client, env=node_env,
                cipher_out=cipher_box)
            attempt_elapsed = int((time.time() - attempt_start) * 1000)
            elapsed = int((time.time() - start_ts) * 1000)
            if err is not None and attempt < retry_limit:
                # 请求层失败且仍有重试额度：快照本次失败后原样重发。
                # 每次尝试各自记耗时（首试超时/重试即恢复的判别证据）
                retry_history.append({
                    "attempt": attempt + 1,
                    "ts": datetime.now().isoformat(timespec="seconds"),
                    "elapsed_ms": attempt_elapsed,
                    "status_code": status_code,
                    "error": self._pretty_err(err),
                    "response": _clip_response(response_data),
                })
                continue
            # 成功 / 断言路径 / 重试额度耗尽：提取与断言后收尾
            # 3~4. 后置提取 → 断言（与续跑重放共享收尾；提取失败判负口径见其注释）
            extracted, assertion_results, tail_passed = self._extract_and_assert(
                node_id, config, response_data, status_code, elapsed, db_client=node_db,
                cipher_ctx=cipher_ctx)
            step_passed = (err is None) and tail_passed
            break

        # 5. 产出步骤事件（落库/收集交给 sink）
        self.sink.record_step(self._step_event(
            execution_id, node_id, api.name, api.path, api.method, started_at, config,
            request_headers=headers, request_body=body,
            response_status=status_code,
            # 请求异常（超时/连接失败等）时 err 有值但响应体可能为 None，
            # 落 {"error": err} 让步骤记录（及失败通知）可读到具体原因
            response_body=(
                {"error": self._pretty_err(err)} if err is not None
                else response_data if isinstance(response_data, (dict, list))
                else {"text": str(response_data)}
            ),
            response_time_ms=elapsed,
            status="success" if step_passed else "failed",
            extracted_vars=extracted,
            retry_count=retry_count,
            retry_history=retry_history or None,
            cipher_snapshot=dict(cipher_box) or None,
            assertions=_assertion_events(assertion_results),
        ))

        # 节点配置的等待时间（ms），由调用方在节点间应用
        wait_ms = getattr(config, "wait_after_ms", 0) or 0 if config else 0
        return step_passed, wait_ms
