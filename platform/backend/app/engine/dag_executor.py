"""
DAG 拓扑执行引擎。

复用现有能力：
- core.http_client.HttpClient    （请求 + 401 自动重登 + 业务码校验 + 日志脱敏）
- core.db_client.DBClient        （MySQL 查询，用于 db_query_* 断言）
- engine/functions.py            （单号 / 唯一 ID 生成器，通过内置函数调用）

引擎只做计算，不认识数据库会话：
- 配置只读执行快照（engine/snapshot.py，开跑前由 runtime/snapshot.py 读出）：用例、节点配置、
  接口定义、环境、契约模板在开跑那一刻定格，执行途中改了也不影响这一条。
  例外是文件中心的记录：带文件字段的请求在发请求时才按文件 id 去取
- 和数据库打交道的只有三件事，都经注入的出口（engine/events.py 的 ExecutionIO，
  生产环境是 runtime/persistence.py 的 ExecutionStore，每个动作一个短会话）：
  落步骤、看库里的终止标志、取上传文件的记录
- execute() 只返回这次执行的结果（ExecutionOutcome）；写回执行记录、回写用例的最近执行、
  发通知都在 runtime/execution.py

执行流程：
1. 按 env 构建 HttpClient，按 variables 登录并注册 token 刷新回调
2. 按 env.db_config 构建 DBClient（可选）
3. 对 DAG 做拓扑排序，逐节点执行：
   前置处理 → 发请求 → 后置提取 → 断言 → 产出 StepResult 事件（经出口落库）
4. 默认失败即停止（断言失败或请求异常）
"""
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime
from types import SimpleNamespace
from typing import Any

# 复用现有项目代码（异常分类已收敛至 services.request_sender）
from ..core.http_client import HttpClient
from ..services.cipher_service import build_assertion_cipher_ctx
from ..services.contract_sync import node_contract_gaps
from ..services.request_sender import send_request
from ..services.runtime_service import build_db_client, build_http_client, login
from .assertion_engine import AssertionEngine
from .context import ExecutionContext
from .events import AssertionResult, ExecutionIO, StepResult
from .extractor import Extractor, is_extract_error, soften_optional_extracts
from .prepare_request import prepare_request
from .report_context import iter_replay_paths
from .snapshot import ApiSnapshot, ExecutionSnapshot
from .topo import topo_order
from . import waits
from .waits import Cancellation

logger = logging.getLogger(__name__)

# 失败尝试快照的响应体截断上限（字符）：保留可读原文供排查，防大列表响应随重试次数膨胀
_RETRY_SNAPSHOT_LIMIT = 2000


@dataclass(frozen=True)
class ResumePlan:
    """断点续跑的计划（runtime/execution.py 在开跑前定好）：从拓扑序的第几个节点起跑、
    起点节点上次留下的响应快照"""
    start_index: int                    # 之前的是已成功的前缀：不发请求，直接计入通过
    # 起点节点上次「请求已成功」时留的响应快照（response_body 等）：这次只重跑提取和断言、
    # 不重发请求；请求层失败过或是全新执行 → None
    replay: SimpleNamespace | None = None


@dataclass(frozen=True)
class ExecutionOutcome:
    """一次执行的结果：状态（success / failed / terminated）、写进报告的摘要、结束时刻"""
    status: str
    summary: dict[str, Any]
    ended_at: datetime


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
    def __init__(self, snapshot: ExecutionSnapshot, io: ExecutionIO, *,
                 dataset_row: dict[str, Any] | None = None,
                 resume: ResumePlan | None = None,
                 context_seed: dict[str, Any] | None = None,
                 cancellation: Cancellation | None = None):
        # 配置只读快照（engine/snapshot.py）：用例、节点配置、接口定义、环境、契约模板在开跑那一刻
        # 定格。此前的「预载缓存」里放的是 ORM 对象，每步落库提交后过期、再读又重新查库——
        # 执行途中改了接口定义或环境配置，后面的节点就用上了新配置（审计 REL-12）
        self.snapshot = snapshot
        self.case = snapshot.case
        self.env = snapshot.env
        # 与数据库之间的全部出口：落步骤、库里的终止标志、上传文件的记录。引擎不持有会话
        self.io = io
        # 参数模型 v2：节点命名空间注册表。数据集行数据（各节点入参配置）由
        # context.dataset_vars 承载（不进注册表）；断点续跑 seed 注入各节点命名空间
        self.context = ExecutionContext(dataset_vars=dataset_row,
                                        resume_seed=context_seed)
        # DB 提取「查询无结果」重查配置同环境级失败重试（node_retry_count/interval）：
        # 被测系统异步落库（如发起付款需求返回后写 sys_pay_demand）瞬时查不到，重查即恢复
        self.extractor = Extractor(
            retry=max(0, getattr(self.env, "node_retry_count", 0) or 0),
            interval=max(1, getattr(self.env, "node_retry_interval", 1) or 1))
        self.http_client: HttpClient | None = None
        self.db_client: Any = None
        # 节点级环境绑定（跨系统编排，2026-11-12）：env_id → (env, client, db_client)
        # 按需惰性构建并缓存（各自登录/401 重登互不影响）；默认=用例环境不进缓存
        self._extra_runtimes: dict[int, tuple[Any, HttpClient, Any]] = {}
        # 断点续跑：从首个未成功的节点起执行，其前缀为已成功节点（不发请求直接计入 passed）；
        # context_seed 为报告虚拟上下文（前缀成功步骤的提取值），注入 ${} 统一池供后续节点引用
        self.resume = resume
        self._resume_mode = resume is not None
        # 取消信号的读取端：由执行主管注入（进程内，等待也能被打断）。不注入时退回查库里的
        # 终止标志——退路的旧线程池、单元测试走这条
        self._cancellation = cancellation
        # 契约出入收集（Q3 只标注不阻断）：节点 id → {missing/extra}，
        # 执行收尾聚合进 summary.contract_gaps 供报告黄条展示
        self._contract_gaps: dict[str, Any] = {}
        # 节点 id → 画布中文名：错误消息可读性（node_xxx → 「审核」）
        dag = self.case.dag_config if isinstance(self.case.dag_config, dict) else {}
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
    def _send_request(self, api: ApiSnapshot, body: Any, headers: dict,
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
        带文件字段时把「按文件 id 取记录」的出口交给发送器：引擎不持有会话。
        """
        # 超时时间取环境配置（向后兼容：未配置时默认 15 秒）；
        # 跨系统节点传各自运行时（client/env），缺省回落用例环境
        _client = client if client is not None else self.http_client
        _env = env if env is not None else self.env
        timeout = getattr(_env, "timeout", None) or 15
        return send_request(self.io.upload_record if file_fields else None, _client, api, body,
                            file_fields=file_fields, timeout=timeout, headers=headers,
                            cipher_out=cipher_out)

    # ---------- 执行入口 ----------
    def _signalled(self) -> str | None:
        """只看进程内的取消信号（不查库）：有信号通道时才有值。"""
        return self._cancellation.reason() if self._cancellation is not None else None

    def _stop_reason(self) -> str | None:
        """这条执行被要求停下了吗：返回原因（写进摘要），没有返回 None。

        先看进程内的取消信号——不用查库，等待重试的途中也能知道；没有信号时再看库里的终止标志
        （出口每次新开会话读，看得到别的会话提交的终止）。
        信号只在进程内，库里的标志才是全量的：终止接口刚落库、还没来得及发信号的那一瞬间，
        别的进程写的终止、运维手工改库，都只能从库里看到。"""
        signalled = self._signalled()
        if signalled is not None:
            return signalled
        return "手动终止" if self.io.terminated_in_db() else None

    def execute(self, execution_id: int) -> ExecutionOutcome:
        """跑完这条用例，返回结果。写回执行记录、回写用例的最近执行、发通知都不在这里
        （runtime/execution.py）。"""
        # 取消信号绑到本线程：执行里的等待（重试间隔、节点间等待）由此可以被打断（见 engine/waits.py）
        waits.bind(self._cancellation)

        self.http_client = build_http_client(self.env)
        self.db_client = build_db_client(self.env)
        # extractor / assertion_engine 共享 db_client，供 source=db 提取与 db_* 断言使用
        self.extractor.db_client = self.db_client

        total_passed = 0
        total_failed = 0
        try:
            # 登录在 try 内，失败时记为执行失败
            login(self.http_client, self.env)
            dag = self.case.dag_config or {"nodes": [], "edges": []}
            order, leftover = topo_order(dag)
            # 断点续跑：首个未成功节点之前的步骤都已成功——跳过不发请求，计入 passed。
            # 起点响应快照的取材在开跑前由运行时做完（ResumePlan）；旧的失败步骤更晚才清——
            # 和这一轮的第一步在同一个事务里落库（runtime/persistence.py 的 ResumingStore），
            # 没能跑起来的续跑不会把报告的续跑起点抹掉
            start_idx = self.resume.start_index if self.resume is not None else 0
            resume_replay = self.resume.replay if self.resume is not None else None
            total_passed = start_idx
            nodes_map = {n["id"]: n for n in dag.get("nodes", [])}

            terminated = False
            stop_reason = None
            for idx, node_id in enumerate(order):
                if idx < start_idx:
                    continue  # 续跑前缀：已成功，跳过
                # 取消检查点：这条执行被要求停下（终止接口已把记录标成 terminated）→ 剩余节点
                # 并入 leftover，同口径统计；结果经带条件的写入落库，不会盖掉 terminated 和它的原因
                stop_reason = self._stop_reason()
                if stop_reason:
                    terminated = True
                    leftover = leftover + order[idx:]
                    break
                step_passed, wait_ms = self._execute_node(
                    execution_id, node_id, nodes_map.get(node_id, {"id": node_id}),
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
                status = "terminated"
                summary = {
                    "total": total_passed + total_failed, "passed": total_passed,
                    "failed": total_failed, "leftover": leftover, "error": stop_reason,
                }
            else:
                status = "failed" if total_failed > 0 else "success"
                summary = {
                    "total": total_passed + total_failed,
                    "passed": total_passed,
                    "failed": total_failed,
                    "leftover": leftover,
                }
            if self._contract_gaps:
                summary["contract_gaps"] = self._contract_gaps
        except Exception as e:
            status = "failed"
            summary = {"total": total_passed + total_failed, "passed": total_passed, "failed": total_failed,
                       "error": str(e)}
            if self._contract_gaps:
                summary["contract_gaps"] = self._contract_gaps
        finally:
            ended_at = datetime.now()
            waits.release()     # 取消信号随这条执行结束解绑（线程不复用，留着也只是脏状态）
            self._close_resources()
        return ExecutionOutcome(status=status, summary=summary, ended_at=ended_at)

    def _close_resources(self) -> None:
        """关掉这条执行用过的连接：业务库连接、HTTP 会话（含跨系统节点各自的）。
        关不掉只记日志，不影响已经算出来的结果"""
        closers = []
        if self.db_client:
            closers.append(("DBClient", self.db_client.close))
        if self.http_client and self.http_client.session:
            # 关闭 HTTP session，避免连续执行多个用例时连接池累积导致后续请求超时
            closers.append(("HTTP session", self.http_client.session.close))
        for env_id, (_env, client, db_client) in getattr(self, "_extra_runtimes", {}).items():
            if db_client:
                closers.append((f"节点环境 #{env_id} DBClient", db_client.close))
            if client and client.session:
                closers.append((f"节点环境 #{env_id} HTTP session", client.session.close))
        for what, close in closers:
            try:
                close()
            except Exception as e:
                logger.warning("[资源清理] %s 关闭失败（忽略）: %s", what, e)

    def _resolve_node_config(self, node_id: str):
        """节点结构配置：快照里这个节点的 CaseNodeConfig（开跑那一刻的值，编排唯一来源）。
        仅承载结构层（接口绑定/后置提取/断言/等待）；入参配置见 _resolve_param_config。"""
        return self.snapshot.node_config(node_id)

    def _resolve_api(self, api_id):
        """接口定义：取自快照。"""
        return self.snapshot.api(api_id)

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

    def _template_keys(self, config: Any) -> frozenset[str] | None:
        """节点绑定的契约模板 key 集（契约出入检测口径）；未绑定 → None。取自快照。"""
        return self.snapshot.template_keys(getattr(config, "contract_template_id", None))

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

    def _resolve_node_runtime(self, config, api=None) -> tuple[Any, HttpClient, Any]:
        """节点生效运行时（2026-11-13 优先级重定义）：
        节点显式 env_id > 接口所属项目的环境绑定（跨项目节点）> 该项目默认环境
        > 用例环境（原生节点缺省）。跨项目项目无任何环境时报错——不能静默落到
        用例环境域名上打偏请求。

        「项目绑定 / 项目默认」在加载快照时就解析定了（runtime/snapshot.py），
        这里只按快照给出的环境 id 取环境。额外环境按 env_id 惰性构建
        （HttpClient+DBClient+login）并缓存复用：各环境登录态/401 重登互不影响
        （EnvTokenCache 本就按 env 隔离）。登录失败抛异常，由 _execute_node 记为节点失败
        （下游照常阻断）。
        """
        env_id = getattr(config, "env_id", None) if config is not None else None
        if not env_id:
            api_project = getattr(api, "project_id", None) if api is not None else None
            if api_project is not None and api_project != self.case.project_id:
                env_id = self.snapshot.bound_env_id(api_project)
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
        env = self.snapshot.env_by_id(env_id)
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
            self.io.record_step(self._step_event(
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
            self.io.record_step(self._step_event(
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
            self.io.record_step(self._step_event(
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
            self.io.record_step(self._step_event(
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

        # 5. 产出步骤事件（落库 / 收集交给出口）
        self.io.record_step(self._step_event(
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
