"""报告页重放与断点续跑（从 routers/executions 迁出的执行编排层）。

两类动作共用的口径（详见各函数注释）：
- 定位与前置校验（404/400 语义与迁移前一致）
- 报告虚拟上下文（前缀成功步骤的提取值按节点命名空间还原）
- 规则取当前节点配置（参数配置可变原则），发送/提取/断言与执行链路同口径

路由层只做参数解析与鉴权；无 HTTP 之外的调用方时本模块不感知路由存在，
但沿用 HTTPException 表达校验失败（FastAPI 任意层抛出均生效）。
"""
import time
import uuid
from copy import deepcopy
from datetime import datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy.orm import Session

from .. import crud, models
from ..crud.executions import claim_for_resume, node_bindings_of
from ..core.json_budget import is_truncated
from ..engine.assertion_engine import AssertionEngine
from ..engine.extractor import Extractor, soften_optional_extracts
from ..engine.orchestration import compute_structure_fingerprint
from ..engine.report_context import build_report_context
from ..runtime.execution import ExecutionSpec
from ..engine.type_coercer import apply_field_types, coerce_json_strings
from ..engine.variables import VariableRegistry
from ..services.body_builder import pop_file_fields_from_body
from ..services.cipher_service import build_assertion_cipher_ctx
from ..services.request_sender import send_request
from ..runtime.launch import ensure_capacity, submit_batch_execution
from ..services.runtime_service import build_db_client, build_http_client, login


def replay_step_once(db: Session, user: models.User, step_id: int,
                     body_override: Any) -> dict:
    """报告页节点重放：按步骤快照定位接口（path+method+项目），用原执行环境重发一次。

    body_override（编辑后的请求体）优先，否则用原快照请求体。
    断点续跑配套（同口径验证）：
    - 上下文 = 报告虚拟上下文（该节点之前各成功步骤的提取值）
    - 发送后同口径跑后置提取与断言（规则优先取当前节点配置，无配置回退步骤快照）
    - 断言全过且请求成功 → 步骤打 replay_passed_at（「已重放通过」徽标），
      供用户同步数据集后从此节点续跑；步骤内容不改动（报告只认真实执行）
    """
    step = db.get(models.StepRecord, step_id)
    if not step:
        raise HTTPException(404, f"步骤不存在: {step_id}")
    execution = db.get(models.ExecutionRecord, step.execution_id)
    if not execution or not execution.env_id or not execution.case_id:
        raise HTTPException(400, "原执行记录缺失或无环境/用例信息，无法重放")
    case = crud.get_testcase(db, execution.case_id)
    api_query = (db.query(models.ApiDefinition)
                 .filter(models.ApiDefinition.path == step.api_path,
                         models.ApiDefinition.method == (step.api_method or "GET").upper()))
    if case:
        api_query = api_query.filter(models.ApiDefinition.project_id == case.project_id)
    api = api_query.first()
    if not api:
        raise HTTPException(404, f"接口已不存在或已改路径: {step.api_path}")
    env = crud.get_environment(db, execution.env_id)
    if not env:
        raise HTTPException(404, f"环境不存在: {execution.env_id}")
    # 存下来的请求体超过落库上限、只有前半截：不能原样重放（半截请求体会连标记一起发给被测系统，
    # 「重放通过」之后同步进数据集的也是半截）。改写了请求体的不受影响
    if body_override is None and is_truncated(step.request_body):
        raise HTTPException(400, "这一步的请求体过大，报告里没有完整保存，不能原样重放；请改写请求体后再重放")

    # 当前节点配置（断言/提取规则优先取当前值——参数配置可变原则）
    config = (db.query(models.CaseNodeConfig)
              .filter(models.CaseNodeConfig.case_id == execution.case_id,
                      models.CaseNodeConfig.node_id == step.node_id)
              .first()) if step.node_id else None
    extract_rules = (config.post_extract if config and config.post_extract else step.post_extract)
    assertion_rules = (config.assertions if config and config.assertions else None)

    # 报告虚拟注册表：前缀成功步骤提取值按节点命名空间还原
    # （重放口径 = 续跑 seed 口径；{{节点.变量}} 引用链保持完整。
    # 数据集行现为 per-node 入参配置（非键值），不再注入注册表）
    steps = sorted(execution.steps, key=lambda s: s.id)
    replay_registry = VariableRegistry()
    for nid, vars_ in build_report_context(steps, before_node=step.node_id).items():
        replay_registry.inject(nid, vars_)

    start_ts = time.time()
    client = build_http_client(env)
    try:
        try:
            login(client, env)
        except Exception as e:
            return {"status_code": 0, "response_body": {"error": str(e)},
                    "error": "登录失败", "elapsed_ms": int((time.time() - start_ts) * 1000),
                    "request_body": body_override, "passed": False}
        client.headers = {**(client.headers or {}),
                          **(deepcopy(api.headers_template) or {})}
        client.headers = {k: v for k, v in client.headers.items() if v is not None}
        body = deepcopy(body_override) if body_override is not None \
            else deepcopy(step.request_body or {})
        # 重放 body 不做表达式求值：快照/手改值原样发送（${} 语法已废止），
        # 类型还原与字段强转保持与执行链路同口径
        body = coerce_json_strings(body)
        body = apply_field_types(body, api)
        body, file_fields = pop_file_fields_from_body(body, api)
        req_timeout = getattr(env, "timeout", None) or 15
        # cipher_box 收集重放时实际生成的密文（明文快照按接口加密配置重新加密——
        # PKCS1v1.5 填充随机，重放密文与原执行必然不同）
        cipher_box: dict = {}
        status_code, response_data, error_msg = send_request(
            db, client, api, body, file_fields=file_fields, timeout=req_timeout,
            cipher_out=cipher_box)
        elapsed = int((time.time() - start_ts) * 1000)
        crud.log_operation(db, user, "execute", "api", api.id,
                           f"replay step#{step_id} ({api.name})")

        # 同口径后置提取（产出注册进本节点命名空间，供断言 {{}} 引用与结果展示；
        # 可选提取软化同执行链路——重放展示与报告口径一致）
        extracted: dict = {}
        if extract_rules and response_data is not None:
            extractor = Extractor()
            extractor.db_client = build_db_client(env)
            extracted = soften_optional_extracts(
                extractor.extract(response_data, extract_rules,
                                  replay_registry, step.node_id or ""),
                extract_rules)

        # 同口径断言（规则取当前节点配置；验签断言的密钥上下文与执行链路同源）
        assertion_results: list[dict] = []
        if assertion_rules:
            engine = AssertionEngine(replay_registry, build_db_client(env),
                                     self_node=step.node_id or "",
                                     cipher_ctx=build_assertion_cipher_ctx(env, api))
            assertion_results = engine.evaluate_all(response_data, status_code, elapsed, assertion_rules)
        passed = (error_msg is None) and all(r["pass"] for r in assertion_results)

        # 验证通过打点（徽标数据源）；步骤内容不动——报告只认真实执行
        if passed and step.status != "success":
            step.replay_passed_at = datetime.now()
            db.commit()

        return {"status_code": status_code, "response_body": response_data,
                "error": error_msg,
                "elapsed_ms": elapsed,
                "request_body": body,
                "passed": passed,
                "assertions": assertion_results,
                "extracted": extracted,
                "cipher": cipher_box or None}
    finally:
        try:
            if client.session:
                client.session.close()
        except Exception:
            pass


def _current_dataset_row(db: Session, execution: models.ExecutionRecord) -> dict | None:
    """执行记录绑定数据集的当前行数据（首行，per-node 入参配置）：续跑共用
    「数据集取当前」口径。数据集被用户修改后此处取到新配置（与 dataset_row
    快照解耦）；无绑定/无行返回 None（执行强绑定下续跑被拒）。"""
    if not execution.dataset_id:
        return None
    row = (db.query(models.DataSetRow)
           .filter(models.DataSetRow.dataset_id == execution.dataset_id)
           .order_by(models.DataSetRow.row_index)
           .first())
    return dict(row.data) if row and isinstance(row.data, dict) else None


def fully_stored(step) -> bool:
    """这一步的提取值和请求体是不是完整落了库：超过落库上限的只存了前半截
    （带顶层标记，见 core/json_budget.py），不能拿来当续跑的上下文"""
    return not (is_truncated(step.extracted_vars) or is_truncated(step.request_body))


def resume_execution_async(db: Session, user: models.User, exec_id: int) -> models.ExecutionRecord:
    """断点续跑：从首个未成功节点起，用当前配置 + 当前数据集重新真实执行。

    调试闭环（重放验证 → 手动同步数据集 → 续跑）：
    - 前置校验：仅 failed / interrupted 报告可续；编排结构指纹一致
      （指纹只锁节点/边/接口绑定，参数配置与数据集允许变——续跑用当前值，
      正是「改完参数不用整个重跑」的核心场景）
    - 上下文：前缀成功步骤提取值 + 当前数据集行值拼成虚拟上下文注入 ${} 池
    - 时间线：首个非成功步骤起的旧记录删除，续跑段重新生成（报告只认真实执行）
    - 完成不发企微通知（调试动作，避免打扰）
    """
    record = crud.get_execution(db, exec_id)
    if not record:
        raise HTTPException(404, f"执行记录不存在: {exec_id}")
    # 失败，或进程重启 / 停机时被中断（interrupted）：两种都是「没跑完」，都可以从这里续
    if record.status not in ("failed", "interrupted"):
        raise HTTPException(400, f"仅失败或已中断的报告可续跑（当前状态: {record.status}），成功/执行中请直接执行")
    if not record.case_id:
        raise HTTPException(400, "记录缺少用例信息，无法续跑")
    case = crud.get_testcase(db, record.case_id)
    if not case:
        raise HTTPException(404, f"用例不存在: {record.case_id}")
    if not record.env_id:
        raise HTTPException(400, "记录缺少环境信息，无法续跑")
    env = crud.get_environment(db, record.env_id)
    if not env:
        raise HTTPException(404, f"环境不存在: {record.env_id}")

    if not record.orchestration_fingerprint:
        raise HTTPException(400, "该报告产生于续跑功能上线前（无编排指纹），请重新执行一次后再续跑")
    current_fp = compute_structure_fingerprint(case.dag_config,
                                               node_bindings_of(db, case.id))
    if current_fp != record.orchestration_fingerprint:
        raise HTTPException(400, "编排结构已变更（节点/连线/接口绑定与报告时不一致），请重新执行")

    # 起点节点：首个非成功步骤；无失败步骤（异常中断）回退 leftover 首节点
    steps = sorted(record.steps, key=lambda s: s.id)
    first_unsuccess = next((s for s in steps if s.status != "success"), None)
    if first_unsuccess and first_unsuccess.node_id:
        start_node = first_unsuccess.node_id
    else:
        leftover = (record.summary or {}).get("leftover") or []
        if not leftover:
            raise HTTPException(400, "报告中无可续跑的失败节点（异常中断且无未执行节点），请重新执行")
        start_node = leftover[0]

    # 续跑靠前面成功步骤的提取值和入参当上下文。哪一步的内容过大、报告里只存了前半截，
    # 后面引用它的节点就会取不到值：这里提前说清，不让它跑到一半才失败
    cut = next((s for s in steps if s.status == "success" and not fully_stored(s)), None)
    if cut is not None:
        raise HTTPException(400, f"步骤「{cut.api_name or cut.node_id}」的请求或提取结果过大，报告里没有完整保存，"
                                 "续跑时后面的节点引用不到它的值；请重新执行整条用例")

    dataset_row = _current_dataset_row(db, record)
    if dataset_row is None:
        raise HTTPException(400, "原执行未绑定数据集（或数据集已无数据行），续跑需绑定数据集，请重新执行")
    context_seed = build_report_context(steps)

    # 和普通执行一样交给执行主管：计入并发上限，队列放不下回 429（此时什么都不改）。
    # 此前自己起线程——不计入上限、停机时也不在等待之列；线程里发现用例 / 环境没了直接返回，
    # 记录永远停在「执行中」
    ensure_capacity(1, 1)
    # 运行标识出现之前的方案成员记录：续跑是它新的一次尝试，给它一个新的运行标识——
    # 不带标识的话，终止它会连带同方案的另一次运行
    if record.plan_id and not record.plan_run_id:
        record.plan_run_id = uuid.uuid4().hex
    previous = (record.status, record.started_at, record.ended_at, dict(record.summary or {}),
                record.plan_run_id)
    # 置排队中（执行主管关着时是执行中）：前端轮询立即感知，真正开跑才变执行中。
    # 带条件的 UPDATE：两个标签页同时点续跑时，第二个改 0 行
    if not claim_for_resume(db, record.id):
        db.rollback()
        raise HTTPException(409, "这条报告已经在续跑中，请到执行记录查看")
    crud.log_operation(db, user, "execute", "case", case.id,
                       f"resume execution#{exec_id} from node {start_node}")

    spec = ExecutionSpec(execution_id=record.id, case_id=case.id, env_id=env.id,
                         dataset_row=dataset_row,
                         resume={"start_node": start_node, "context_seed": context_seed,
                                   "suppress_notify": True})   # 调试动作，不发企微通知
    try:
        submit_batch_execution([spec], concurrency=1)
    except Exception:
        # 记录已经落库却没有线程会执行它（队列刚好被占满、线程起不来）：恢复成续跑之前的样子——
        # 状态和原因都还在，可以再点一次。这条记录带着历史，不能当成新建的记录标成失败
        db.rollback()
        status, started_at, ended_at, summary, run_id = previous
        fresh = crud.get_execution(db, record.id)
        if fresh:
            fresh.status, fresh.started_at, fresh.ended_at = status, started_at, ended_at
            fresh.summary, fresh.plan_run_id = summary, run_id
            db.commit()
        raise
    db.refresh(record)
    return record
