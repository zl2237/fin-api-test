"""从库里读出一条执行的配置快照（数据类型见 engine/snapshot.py）。

开跑前调一次 load_execution_snapshot：只读、一个事务、固定几条查询。读完之后调用方的会话里
不留任何被快照引用的东西——JSON 列的值都深拷贝过，之后库里怎么改都不影响这一条执行。

跨项目节点（接口属于别的项目）用哪个环境：节点显式绑定的优先——这一条由执行器落实；
没显式绑定时用哪个环境在这里解析定——用例在该项目上的环境绑定（case_project_envs）优先，
没有绑定就用该项目的默认环境；都没有就是 None，执行到那个节点时按「项目未配置任何环境」
失败——不能静默落到用例环境的域名上打偏请求。

不在快照里的：文件中心的记录。带文件字段的请求在发请求时才按文件 id 去库里取
（services/request_sender.py），所以文件中心的改动对正在跑的执行也是即时生效的。
"""
from copy import deepcopy
from typing import Any

from sqlalchemy.orm import Session, selectinload

from .. import models
from ..engine.snapshot import (
    ApiFieldSnapshot,
    ApiSnapshot,
    CaseSnapshot,
    EnvSnapshot,
    ExecutionSnapshot,
    NodeConfigSnapshot,
    snapshot_of,
)


def _rows_by_id(db: Session, model, ids) -> list[Any]:
    wanted = sorted({item for item in ids if item is not None})
    if not wanted:
        return []
    return list(db.query(model).filter(model.id.in_(wanted)).all())


def _case(row) -> CaseSnapshot:
    return CaseSnapshot(id=row.id, project_id=row.project_id, name=row.name,
                        dag_config=deepcopy(row.dag_config or {}))


def _env(row) -> EnvSnapshot:
    """原值照搬（列值可能为 NULL，取默认值是使用方的事——和以前读 ORM 对象时一样）"""
    return EnvSnapshot(
        id=row.id, project_id=row.project_id, name=row.name, base_url=row.base_url,
        db_config=deepcopy(row.db_config), login_config=deepcopy(row.login_config),
        notify_config=deepcopy(row.notify_config), common_headers=deepcopy(row.common_headers),
        cipher_config=deepcopy(row.cipher_config), timeout=row.timeout,
        node_retry_count=row.node_retry_count, node_retry_interval=row.node_retry_interval,
        success_codes=row.success_codes,
    )


def _api(row) -> ApiSnapshot:
    fields = tuple(ApiFieldSnapshot(key=f.key, field_type=f.field_type, default_value=f.default_value)
                   for f in (row.fields or []))
    return ApiSnapshot(
        id=row.id, project_id=row.project_id, name=row.name, method=row.method, path=row.path,
        description=row.description, fields=fields,
        request_template=deepcopy(row.request_template), headers_template=deepcopy(row.headers_template),
        crypto_config=deepcopy(row.crypto_config),
    )


def _node_config(row) -> NodeConfigSnapshot:
    return NodeConfigSnapshot(
        node_id=row.node_id, api_id=row.api_id, env_id=row.env_id,
        post_extract=deepcopy(row.post_extract or []), assertions=deepcopy(row.assertions or []),
        wait_after_ms=row.wait_after_ms or 0, contract_template_id=row.contract_template_id,
    )


def _template_keys(row) -> frozenset[str] | None:
    """模板的 key 集；模板没有字段 → None（按接口全量字段算，同未绑定）"""
    return frozenset(k for k in (row.field_keys or []) if isinstance(k, str)) or None


def _default_env_by_project(db: Session, project_ids: list[int]) -> dict[int, int]:
    """各项目的默认环境：第一个 is_default 的；没有就排最前面的那个（排序同环境列表）"""
    if not project_ids:
        return {}
    rows = (db.query(models.Environment)
            .filter(models.Environment.project_id.in_(project_ids))
            .order_by(models.Environment.sort_order, models.Environment.id.desc()).all())
    first: dict[int, int] = {}
    default: dict[int, int] = {}
    for row in rows:
        if row.project_id is None:       # 进不了上面的 IN 过滤，类型上过不了关而已
            continue
        first.setdefault(row.project_id, row.id)
        if row.is_default:
            default.setdefault(row.project_id, row.id)
    return {project_id: default.get(project_id, env_id) for project_id, env_id in first.items()}


def _project_envs(db: Session, case, apis: list[ApiSnapshot]) -> dict[int, int | None]:
    """跨项目节点（接口所属项目不是用例的原生项目）未显式绑环境时各用哪个环境"""
    foreign = sorted({api.project_id for api in apis
                      if api.project_id is not None and api.project_id != case.project_id})
    if not foreign:
        return {}
    bound: dict[int, int] = {
        project_id: env_id for project_id, env_id in
        db.query(models.CaseProjectEnv.project_id, models.CaseProjectEnv.env_id)
        .filter(models.CaseProjectEnv.case_id == case.id).all()}
    defaults = _default_env_by_project(db, [project_id for project_id in foreign if project_id not in bound])
    return {project_id: bound.get(project_id, defaults.get(project_id)) for project_id in foreign}


def load_execution_snapshot(db: Session, case_id: int, env_id: int | None) -> ExecutionSnapshot | None:
    """读出一条执行的配置快照。用例或用例环境不存在 → None（原因由调用方分辨、写进记录）。"""
    case = db.get(models.TestCase, case_id)
    environment = db.get(models.Environment, env_id) if env_id else None
    if case is None or environment is None:
        return None

    node_rows = db.query(models.CaseNodeConfig).filter(models.CaseNodeConfig.case_id == case_id).all()
    nodes = [_node_config(row) for row in node_rows]
    api_ids = sorted({node.api_id for node in nodes if node.api_id is not None})
    apis = []
    if api_ids:
        # 字段表随接口一次取齐（不然每个接口各查一次）
        rows = (db.query(models.ApiDefinition)
                .options(selectinload(models.ApiDefinition.fields))
                .filter(models.ApiDefinition.id.in_(api_ids)).all())
        apis = [_api(row) for row in rows]
    templates = {template.id: _template_keys(template) for template in
                 _rows_by_id(db, models.ApiContractTemplate, [node.contract_template_id for node in nodes])}
    project_envs = _project_envs(db, case, apis)
    env_ids = {node.env_id for node in nodes} | set(project_envs.values())
    case_env = _env(environment)
    envs = [case_env] + [_env(row) for row in _rows_by_id(db, models.Environment, env_ids)
                         if row.id != environment.id]
    return snapshot_of(case=_case(case), env=case_env, nodes=nodes, apis=apis, envs=envs,
                       project_envs=project_envs, templates=templates,
                       # 按行、不去重：同一节点有两行配置时 nodes 里只剩后一行，指纹的输入要和
                       # 续跑前重算的逐字一致（那边也是按行数）
                       bindings=[(row.node_id, row.api_id) for row in node_rows])
