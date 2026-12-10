"""执行快照：一条执行开跑之前，把它会用到的配置读成一份不再变化的纯数据。

引擎只读快照，不持有 ORM 对象（审计 REL-12）。此前的做法是把查出来的 ORM 对象当配置用：
每一步落库提交之后这些对象就过期，下一次读属性又从库里重新加载——执行途中改接口定义、
环境配置，后面的节点就用上了新配置，同一次执行混用两个版本。快照在开跑那一刻定格，
之后库里怎么改都不影响这一条执行；要生效就重新执行。

「不再变化」的含义：
- 几张查找表是只读视图，不能增删条目；
- JSON 列的值在构建时深拷贝过，和 ORM 对象不再共享任何一个 dict / list。
  里面的 dict / list 本身仍可被改，约定不改。

这里只有数据类型，不认识数据库。从库里读出快照的是 runtime/snapshot.py。
"""
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any


@dataclass(frozen=True)
class CaseSnapshot:
    id: int
    project_id: int | None
    name: str
    dag_config: dict[str, Any]


@dataclass(frozen=True)
class EnvSnapshot:
    """环境配置里执行会用到的全部字段（发请求、登录、业务库连接、加密、重试都用它）。
    值照搬库里的列：可能为 NULL 的就是 None，取默认值是使用方的事"""
    id: int
    project_id: int | None
    name: str
    base_url: str
    db_config: dict[str, Any] | None
    login_config: dict[str, Any] | None
    notify_config: dict[str, Any] | None
    common_headers: dict[str, Any] | None
    cipher_config: dict[str, Any] | None
    timeout: int | None
    node_retry_count: int | None
    node_retry_interval: int | None
    success_codes: str | None


@dataclass(frozen=True)
class ApiFieldSnapshot:
    key: str
    label: str | None
    field_type: str
    required: bool
    default_value: str | None
    remark: str | None
    sort_order: int


@dataclass(frozen=True)
class ApiSnapshot:
    id: int
    project_id: int | None
    name: str
    method: str
    path: str
    description: str | None
    fields: tuple[ApiFieldSnapshot, ...]
    request_template: Any
    headers_template: dict[str, Any] | None
    crypto_config: dict[str, Any] | None


@dataclass(frozen=True)
class NodeConfigSnapshot:
    node_id: str
    api_id: int | None
    env_id: int | None
    post_extract: list[dict[str, Any]]
    assertions: list[dict[str, Any]]
    wait_after_ms: int
    contract_template_id: int | None


@dataclass(frozen=True)
class ExecutionSnapshot:
    """一条执行的完整配置。envs 里是它可能用到的全部环境：用例环境、节点显式绑定的、
    跨项目节点按项目绑定或项目默认解析出来的。"""
    case: CaseSnapshot
    env: EnvSnapshot
    nodes: Mapping[str, NodeConfigSnapshot]
    apis: Mapping[int, ApiSnapshot]
    envs: Mapping[int, EnvSnapshot]
    project_envs: Mapping[int, int | None]          # 跨项目节点未显式绑环境时：接口所属项目 → 环境
    templates: Mapping[int, frozenset[str] | None]  # 契约模板 id → 字段 key 集（查不到或为空 → None）

    def node_config(self, node_id: str) -> NodeConfigSnapshot | None:
        return self.nodes.get(node_id)

    def api(self, api_id: int | None) -> ApiSnapshot | None:
        return self.apis.get(api_id) if api_id is not None else None

    def env_by_id(self, env_id: int | None) -> EnvSnapshot | None:
        return self.envs.get(env_id) if env_id is not None else None

    def bound_env_id(self, project_id: int) -> int | None:
        return self.project_envs.get(project_id)

    def template_keys(self, template_id: int | None) -> frozenset[str] | None:
        """节点绑定的契约模板的 key 集；没绑定、模板不存在或没有字段 → None（按接口全量字段算）"""
        return self.templates.get(template_id) if template_id is not None else None

    def node_bindings(self) -> list[tuple[str, Any]]:
        """各节点的结构级绑定 (node_id, api_id)，编排结构指纹的输入"""
        return [(node_id, node.api_id) for node_id, node in self.nodes.items()]


def _frozen_map(items: Mapping | Iterable, key_of) -> Mapping:
    """映射或可迭代对象 → 只读视图（传映射就用它的键，传可迭代对象就按 key_of 取键）"""
    pairs = items.items() if isinstance(items, Mapping) else ((key_of(item), item) for item in items)
    return MappingProxyType(dict(pairs))


def snapshot_of(*, case, env, nodes=(), apis=(), envs=(), project_envs=None, templates=None) -> ExecutionSnapshot:
    """把现成的对象归拢成一份快照。nodes / apis / envs 既可以给映射（键是 node_id / id / id），
    也可以给可迭代对象（按各自的 id 归拢）。测试里直接拿属性齐全的替身对象来建；
    生产环境由 runtime/snapshot.py 从库里读出来再调它。"""
    return ExecutionSnapshot(
        case=case, env=env,
        nodes=_frozen_map(nodes, lambda node: node.node_id),
        apis=_frozen_map(apis, lambda api: api.id),
        envs=_frozen_map(envs, lambda environment: environment.id),
        project_envs=MappingProxyType(dict(project_envs or {})),
        templates=MappingProxyType(dict(templates or {})),
    )
