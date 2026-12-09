"""执行进度：一条执行记录「跑到哪了」（纯函数，不碰数据库）。

执行线程自己收尾时会写好 passed / failed / leftover；执行被外力打断（服务停止、进程重启）时
线程来不及写，由停机流程与启动对账按已落库的步骤补算——续跑的起点、首页卡片的「通过数/总数」、
报告页的「未执行节点」都靠这份摘要。
"""
from .topo import topo_order


def execution_progress(dag_config: dict | None, succeeded_node_ids) -> dict:
    """按执行顺序（拓扑序）对照已成功的节点，返回 {total, passed, failed, leftover}。

    leftover：还没有成功步骤的节点（正在跑的那一个也在内）加上排不进拓扑序的节点，顺序即执行顺序，
    续跑从它的第一个起跑。failed 与执行线程收尾时同口径：没通过的节点数（失败步骤 + 未执行）。"""
    order, unordered = topo_order(dag_config or {})
    succeeded = set(succeeded_node_ids)
    leftover = list(unordered) + [node_id for node_id in order if node_id not in succeeded]
    passed = sum(1 for node_id in order if node_id in succeeded)
    return {"total": len(order) + len(unordered), "passed": passed,
            "failed": len(order) - passed + len(unordered), "leftover": leftover}
