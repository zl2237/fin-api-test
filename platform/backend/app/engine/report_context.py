"""报告虚拟上下文 v2：从报告步骤拼装节点命名空间 seed（重放/续跑共用口径）。

消费方：
- 重放：前缀成功步骤的产出按 node_id 分组注入注册表（断言/提取 {{}} 引用）
- 续跑：DagExecutor 的 context_seed（ExecutionContext.resume_seed 嵌套注入）

口径：同 node 多条成功（重跑替换）按步骤顺序后者覆盖——「最新成功步骤」生效；
失败步骤的产出不进 seed（该节点重跑时会重新产出）。
产出两类：
- 后置提取值（extracted_vars）
- 入参解析结果（request_body 快照回放）——续跑前缀节点被跳过不再真实执行，
  执行期 prepare_request._register 的入参注册不会发生，下游 {{节点.入参}}
  引用会断链（如 915：n_create 的 bl_no 入参）；用请求体快照按执行期同口径
  （完整路径 + 末段别名）还原。数组请求体锚定首元素字段（与配置路径口径一致）。
数据集行为 per-node 入参配置（非键值），不在此打底（执行侧 dataset_vars 消费）。
落库时超过上限被截断的请求体 / 提取值只有前半截：不进 seed（顶层标记见 core/json_budget.py）。
"""
import json
from typing import Any, Iterator

from ..core.json_budget import is_truncated


def iter_body_paths(obj: Any, prefix: str = "", *, top: bool = True) -> Iterator[tuple[str, Any]]:
    """展开请求体的字段路径（dict 键 / list 元素下标）。

    顶层 list（数组请求体）取首元素展开——入参配置路径以元素字段为锚
    （currency 而非 0.currency），回放口径与其一致。
    """
    if top and isinstance(obj, list):
        obj = obj[0] if obj else None
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = f"{prefix}.{k}" if prefix else str(k)
            yield p, v
            yield from iter_body_paths(v, p, top=False)
    elif isinstance(obj, list) and not top:
        for i, v in enumerate(obj):
            p = f"{prefix}.{i}"
            yield p, v
            yield from iter_body_paths(v, p, top=False)


def iter_replay_paths(body: Any, extracted: dict[str, Any] | None = None) -> Iterator[tuple[str, Any]]:
    """入参回放路径：完整路径 + 末段别名（a.b.c 附带 c），供注册表/seed 写入。

    别名补位规则（exec 1571 错单根因修复）：**精确路径优先，别名不覆盖精确键**，
    多个同名别名先到先得。请求体快照里的嵌套同尾字段（如 order_sub.0.order_id
    的录制残留字面值、supplier.1.order_id 的空串）不得顶掉顶层同名人参——
    正常执行期 prepare_request._register 只注册参数键本身，嵌套值从不产生
    别名，回放口径与其对齐而不是「后写覆盖」。
    extracted 非空时同名路径跳过——后置提取名优先于同名入参快照。
    消费方：build_report_context（seed 拼装）与续跑重放的入参回放注册。
    """
    paths = [(p, v) for p, v in iter_body_paths(body)
             if extracted is None or p not in extracted]
    # 精确键全量先出（消费方盲写覆盖时，精确键成为最终值）；
    # blocked = 精确键名 + 提取名 —— 别名只能填补真空位
    blocked: set[str] = {p for p, _ in paths} | set(extracted or [])
    yield from paths
    for path, val in paths:
        tail = path.rsplit(".", 1)[-1]
        if tail != path and tail not in blocked:
            blocked.add(tail)
            yield tail, val


def build_report_context(steps: list[Any], before_node: str | None = None) -> dict[str, dict[str, Any]]:
    """拼装报告虚拟上下文（节点命名空间 seed）。

    :param steps: 按执行顺序（id 升序）排列的步骤记录
                  （取 .node_id / .status / .extracted_vars / .request_body）
    :param before_node: 重放场景传被重放节点 id——只拼该节点之前的成功步骤
    :return: {node_id: {变量名: 值}}（ExecutionContext.resume_seed 同构）
    """
    seed: dict[str, dict[str, Any]] = {}
    for step in steps:
        if before_node is not None and getattr(step, "node_id", None) == before_node:
            break
        if getattr(step, "status", None) != "success":
            continue
        node_id = getattr(step, "node_id", None)
        if not node_id:
            continue
        ns = seed.setdefault(node_id, {})
        # 落库时超过上限被截断的请求体 / 提取值只有前半截，不能当上下文（后面的节点会悄悄用到
        # 半截数据）：被截的那一样不进 seed，引用它的节点会明确报取值失败；没截的照常
        vars_ = getattr(step, "extracted_vars", None)
        extracted = vars_ if isinstance(vars_, dict) and not is_truncated(vars_) else {}
        ns.update(extracted)
        # 入参回放：本步骤后置提取名优先于同名入参路径；历史值被最新成功覆盖
        body = getattr(step, "request_body", None)
        if isinstance(body, str):
            try:
                body = json.loads(body)
            except Exception:
                body = None
        if isinstance(body, (dict, list)) and not is_truncated(body):
            for path, val in iter_replay_paths(body, extracted):
                ns[path] = val
    return seed
