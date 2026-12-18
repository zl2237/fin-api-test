"""数据集路由：入参配置中心（2026-09-30 入参收敛定案）。

每个数据集 = 各节点入参配置的一套完整取值（多数据集 = 多场景）：
- GET /{id}/params-view：按用例 DAG 节点组织（节点 tab 数据源）
- PUT /{id}/node-config：保存单节点 params（整体替换，含静态校验）
- DELETE /{id}/node-config/{node_id}：清理悬空节点配置（画布节点已删）
- POST /{id}/export-excel：节点常量参数导出 Excel（每节点一个 sheet，键/值/说明，可自选导出键）
- POST /import-excel：Excel 多套数据导入（每个数据列一个数据集，自动绑定）

服务层校验（dataset_service / dataset_excel）抛 ValueError → 400 直给前端；
权限与项目内资源一致：登录即可管理，project_id 隔离由查询参数保证。
"""
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, UploadFile
from fastapi.responses import Response
from sqlalchemy import or_
from sqlalchemy.orm import Session

from .. import crud, models, schemas
from ..auth import get_current_user
from ..crud.executions import ensure_case_not_running
from ..database import get_db
from ..engine.validation import validate_case_configs
from ..services import dataset_excel, dataset_service as svc

router = APIRouter(prefix="/api/datasets", tags=["数据集"])


def _fill_extra(db: Session, obj: models.DataSet) -> models.DataSet:
    """补齐列表/详情展示字段：审计名（bound 标志为数据集自身列，直接随 ORM 返回）"""
    crud.fill_audit_names(db, obj)
    return obj


def _svc_call(fn, *args, **kwargs):
    """服务层 ValueError → 400（错误文案已面向用户）"""
    try:
        return fn(*args, **kwargs)
    except ValueError as e:
        raise HTTPException(400, str(e))


def _get_or_404(db: Session, dataset_id: int) -> models.DataSet:
    obj = crud.get_dataset(db, dataset_id)
    if not obj:
        raise HTTPException(404, f"数据集不存在: {dataset_id}")
    return obj


def _owner_case(db: Session, obj: models.DataSet) -> models.TestCase:
    case = crud.get_testcase(db, obj.case_id)
    if not case:
        raise HTTPException(404, f"归属用例不存在: {obj.case_id}")
    return case


def _ensure_owner_not_running(db: Session, obj: models.DataSet, what: str) -> None:
    """归属用例执行中 → 禁止改数据集（执行读的是开跑时的配置，此时保存会让报告和当前配置对不上）。"""
    if obj.case_id:
        _svc_call(ensure_case_not_running, db, obj.case_id, what)


def _dag_nodes(dag: dict | None) -> list[dict]:
    return [n for n in (dag or {}).get("nodes", []) if isinstance(n, dict) and n.get("id")]


def _build_validation_payload(db: Session, case, ds: models.DataSet,
                              override: dict | None = None) -> list[dict]:
    """组装静态校验载荷：行内 per-node params（可含本次保存覆盖）× 节点结构配置。"""
    nodes_cfg = svc.node_configs(svc.row_data(ds))
    if override:
        nodes_cfg = {**nodes_cfg, **override}
    return svc.validation_payload(db, case, nodes_cfg)


@router.get("", response_model=list[schemas.DataSetOut])
def list_datasets(case_id: int | None = None, project_id: int | None = None, with_rows: bool = False,
                  db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """列表：按用例维度（case_id 必传语义，用例间隔离）；with_rows=1 时带行（详情页复用）"""
    q = db.query(models.DataSet)
    if case_id:
        q = q.filter(models.DataSet.case_id == case_id)
    if project_id:
        # 派生归属（2026-11-13）：项目下可见 = 原生数据集 ∪ 跨系统用例
        #（该项目可见）名下的数据集——跨系统用例的数据集在涉及项目可编辑
        visible_ids = [c.id for c in crud.list_testcases(db, project_id)]
        q = q.filter(or_(models.DataSet.project_id == project_id,
                         models.DataSet.case_id.in_(visible_ids)))
    objs = q.order_by(models.DataSet.id.desc()).all()
    out = []
    for o in objs:
        if not with_rows:
            o.rows = []
        out.append(_fill_extra(db, o))
    return out


@router.post("", response_model=schemas.DataSetOut)
def create(data: schemas.DataSetCreate, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    case = crud.get_testcase(db, data.case_id)
    if not case:
        raise HTTPException(404, f"用例不存在: {data.case_id}")
    if case.project_id != data.project_id:
        raise HTTPException(400, "project_id 与用例所属项目不一致")
    obj = _svc_call(svc.create_dataset, db, project_id=data.project_id, case_id=data.case_id,
                    name=data.name, user_id=user.id, description=data.description)
    crud.log_operation(db, user, "create", "dataset", obj.id, obj.name)
    return _fill_extra(db, obj)


@router.post("/{dataset_id}/copy", response_model=schemas.DataSetOut)
def copy(dataset_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """复制数据集：行内全部节点入参配置深拷贝，归属同用例（多场景复用方式）"""
    obj = _svc_call(svc.copy_dataset, db, dataset_id, user_id=user.id)
    crud.log_operation(db, user, "create", "dataset", obj.id, f"copy from #{dataset_id}")
    return _fill_extra(db, obj)


@router.get("/{dataset_id}", response_model=schemas.DataSetOut)
def get(dataset_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    return _fill_extra(db, _get_or_404(db, dataset_id))


@router.put("/{dataset_id}", response_model=schemas.DataSetOut)
def update(dataset_id: int, data: schemas.DataSetUpdate, db: Session = Depends(get_db),
           user: models.User = Depends(get_current_user)):
    obj = _get_or_404(db, dataset_id)
    obj = _svc_call(svc.update_dataset, db, dataset_id, name=data.name, description=data.description)
    obj.updated_by = user.id
    db.commit()
    crud.log_operation(db, user, "update", "dataset", obj.id, obj.name)
    return _fill_extra(db, obj)


@router.delete("/{dataset_id}", response_model=schemas.MessageOut)
def delete(dataset_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    obj = _get_or_404(db, dataset_id)
    _svc_call(svc.delete_dataset, db, dataset_id)
    crud.log_operation(db, user, "delete", "dataset", obj.id, obj.name)
    return {"message": "已删除"}


def _nodes_in_execution_order(dag: dict | None) -> list[dict]:
    """画布节点，按用例实际执行的顺序排（数据集页的节点页签）。
    实现在 dataset_service（与 Excel 导出 sheet、方案 Excel 解析共用同一份顺序）。"""
    return svc.execution_order_nodes(dag)


@router.get("/{dataset_id}/params-view", response_model=schemas.DatasetParamsViewOut)
def params_view(dataset_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """参数视图：按归属用例 DAG 节点组织（数据集页节点 tab 数据源）。

    - nodes：画布节点 × 接口字段定义（fields）× 行内现值（params）
      × 静态产出（productions：参数路径 ∪ 末段别名 ∪ 提取名——引用下拉数据源）；
      顺序 = 用例实际执行的顺序（由连线决定）
    - edges：画布连线（前端计算各节点上游引用分组）
    - orphan_node_ids：行内已配置但画布已删的节点（提示清理）
    """
    from ..engine.validation import _productions

    ds = _get_or_404(db, dataset_id)
    case = _owner_case(db, ds)
    dag_nodes = _nodes_in_execution_order(case.dag_config)
    dag_node_ids = {n["id"] for n in dag_nodes}

    struct = {c.node_id: c for c in db.query(models.CaseNodeConfig)
              .filter(models.CaseNodeConfig.case_id == case.id).all()}
    api_ids = {c.api_id for c in struct.values() if c.api_id}
    apis = {a.id: a for a in db.query(models.ApiDefinition)
            .filter(models.ApiDefinition.id.in_(api_ids)).all()} if api_ids else {}
    tpl_ids = {c.contract_template_id for c in struct.values() if c.contract_template_id}
    templates = {t.id: t.name for t in db.query(models.ApiContractTemplate)
                 .filter(models.ApiContractTemplate.id.in_(tpl_ids)).all()} if tpl_ids else {}
    nodes_cfg = svc.node_configs(svc.row_data(ds))

    nodes_out: list[schemas.DatasetNodeView] = []
    for n in dag_nodes:
        nid = n["id"]
        c = struct.get(nid)
        rc = nodes_cfg.get(nid) or {}
        api = apis.get(c.api_id) if (c and c.api_id) else None
        # ORM ApiField → dict（fields 声明为 list[dict]，直接传 ORM 对象序列化会 500）
        api_fields = [schemas.ApiFieldOut.model_validate(f).model_dump()
                      for f in (api.fields or [])] if api else []
        prods = _productions({"params": rc.get("params") or {},
                              "post_extract": (c.post_extract if c else None) or []})
        label = nid
        if isinstance(n.get("data"), dict) and n["data"].get("label"):
            label = str(n["data"]["label"])
        nodes_out.append(schemas.DatasetNodeView(
            node_id=nid, label=label,
            api_id=(c.api_id if c else None),
            api_name=(f"{api.method} {api.path}" if api else ""),
            fields=api_fields,
            params=rc.get("params") or {},
            productions=sorted(prods),
            contract_template_id=(c.contract_template_id if c else None),
            contract_template_name=(templates.get(c.contract_template_id)
                                    if c and c.contract_template_id else None),
        ))

    edges = [{"source": e.get("source"), "target": e.get("target")}
             for e in (case.dag_config or {}).get("edges", []) if isinstance(e, dict)]
    orphan = sorted(nid for nid in nodes_cfg if nid not in dag_node_ids)
    return schemas.DatasetParamsViewOut(
        dataset_id=ds.id, case_id=case.id, nodes=nodes_out, edges=edges,
        orphan_node_ids=orphan,
    )


@router.put("/{dataset_id}/node-config", response_model=schemas.DataSetOut)
def save_node_config(dataset_id: int, data: schemas.DataSetNodeConfigSave,
                     db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """保存单节点入参配置（整体替换该节点的 params，含静态校验）。"""
    ds = _get_or_404(db, dataset_id)
    _ensure_owner_not_running(db, ds, "保存节点入参配置")
    case = _owner_case(db, ds)
    dag_node_ids = {n["id"] for n in _dag_nodes(case.dag_config)}
    if data.node_id not in dag_node_ids:
        raise HTTPException(400, f"节点 {data.node_id} 不在用例编排中（可能已被删除，请刷新页面）")
    # 静态校验：行内其他节点现值 + 本节点新值 组装全量载荷（引用拓扑/悬空/依赖环）
    payload = _build_validation_payload(db, case, ds,
                                        override={data.node_id: {"params": data.params}})
    errs = validate_case_configs(case.dag_config, payload)
    if errs:
        raise HTTPException(400, "；".join(errs[:20]))
    obj = _svc_call(svc.save_node_config, db, dataset_id, data.node_id,
                    data.params, user_id=user.id)
    crud.log_operation(db, user, "update", "dataset", dataset_id,
                       f"node-config {data.node_id} ({len(data.params.get('body') or {})} 参数)")
    return _fill_extra(db, obj)


@router.delete("/{dataset_id}/node-config/{node_id}", response_model=schemas.DataSetOut)
def remove_node_config(dataset_id: int, node_id: str,
                       db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """清理悬空节点配置（画布节点已删，行内配置不再被执行）。"""
    ds = _get_or_404(db, dataset_id)
    _ensure_owner_not_running(db, ds, "清理节点入参配置")
    obj = _svc_call(svc.remove_node_config, db, dataset_id, node_id, user_id=user.id)
    crud.log_operation(db, user, "update", "dataset", dataset_id, f"remove node-config {node_id}")
    return _fill_extra(db, obj)


# ============ Excel 导出 / 导入（常量参数多套录入） ============

_XLSX_MEDIA = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@router.post("/{dataset_id}/export-excel")
def export_excel(dataset_id: int, data: schemas.DataSetExcelExportIn | None = None,
                 db: Session = Depends(get_db),
                 user: models.User = Depends(get_current_user)):
    """导出数据集常量参数 Excel：每个节点一个 sheet（键 | 值 | 说明），说明列来自字段字典。
    body 传 selected = {"节点ID": [字段路径]} 时只导出勾选的键（前端记住上次勾选）；
    缺省导出全部常量字段。往右加「数据N」列即可多套录入。"""
    ds = _get_or_404(db, dataset_id)
    try:
        content = dataset_excel.export_dataset_excel(db, ds, selected=data.selected if data else None)
    except ValueError as e:
        raise HTTPException(400, str(e))
    crud.log_operation(db, user, "export", "dataset", ds.id, f"{ds.name} Excel")
    # Content-Disposition 头只能 latin-1：中文名走 RFC 5987 的 filename*，回退名用固定 ASCII
    return Response(
        content=content,
        media_type=_XLSX_MEDIA,
        headers={"Content-Disposition":
                 f'attachment; filename="dataset.xlsx"; '
                 f"filename*=UTF-8''{quote(ds.name)}.xlsx"},
    )


@router.post("/import-excel", response_model=list[schemas.DataSetOut])
async def import_excel(case_id: int, file: UploadFile,
                       db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """Excel 多套数据导入：每个数据列（值 / 数据2…）生成一个数据集（文件名-1/2/…），
    以第一个绑定数据集为底版（Excel 覆盖常量、动态来源保留），全量静态校验后自动绑定。"""
    case = crud.get_testcase(db, case_id)
    if not case:
        raise HTTPException(404, f"用例不存在: {case_id}")
    _svc_call(ensure_case_not_running, db, case_id, "导入数据集")
    content = await file.read()
    try:
        dataset_excel.check_import_size(content)
        objs = dataset_excel.import_datasets_excel(db, case, file.filename, content, user.id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    crud.log_operation(db, user, "import", "dataset", None,
                       f"{file.filename} → {len(objs)} 个数据集（用例 {case.name}）")
    return [_fill_extra(db, o) for o in objs]
