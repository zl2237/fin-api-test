"""执行事件与引擎的数据库出口（接缝）。

设计：
- 执行主链路（_execute_node）只产出 StepResult 事件，不直接落库；
- 落库/收集作为可替换的出口注入 DagExecutor；生产环境用 runtime/persistence.py 的
  ExecutionStore（每个动作一个短会话），测试用内存替身。

这让执行主链路（请求发送、变量注入、断言、提取）脱离 Session 可测，引擎里也没有 Session。
"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol


@dataclass
class AssertionResult:
    """单条断言的求值结果"""
    type: str
    rule_config: dict[str, Any]
    passed: bool
    actual: Any = None
    expected: Any = None
    message: str = ""


@dataclass
class StepResult:
    """单节点执行的完整产出（事件）"""
    execution_id: int
    node_id: str
    api_name: str
    api_path: str
    api_method: str
    request_headers: dict[str, Any]
    request_body: Any
    response_status: int
    response_body: Any
    response_time_ms: int
    started_at: datetime
    ended_at: datetime
    status: str  # success / failed
    assertions: list[AssertionResult] = field(default_factory=list)
    post_extract: list[dict[str, Any]] | None = None  # 后置提取规则快照
    extracted_vars: dict[str, Any] | None = None  # 后置提取实际结果 {name: value}
    retry_count: int = 0  # 环境级失败重试实际发生的次数（重试后成功时 >0）
    # 重试途中被顶替的失败尝试快照 [{attempt, ts, elapsed_ms, status_code, error, response}]；
    # 重试成功后主行响应为成功态，首次失败原因只在此留存（最终失败仍在主行）
    retry_history: list[dict[str, Any]] | None = None
    resumed: bool = False  # 断点续跑段产出的步骤（同 node 重跑成功后顶替旧失败记录）
    # 加密传输密文快照 {request, response}（整体 Base64 串；重试时每次 attempt
    # 覆盖，留最终尝试）。明文在 request_body/response_body，重放按配置重新加密。
    cipher_snapshot: dict[str, Any] | None = None


class ExecutionIO(Protocol):
    """执行引擎与数据库之间的全部出口。引擎只认这个协议，不认识 Session：
    它要落步骤、看库里的终止标志、取上传文件的记录，都经这里。"""

    def record_step(self, result: StepResult) -> None: ...
    def terminated_in_db(self) -> bool: ...
    def upload_record(self, file_id: int) -> Any: ...
