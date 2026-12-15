import json
import time

import pydantic
from copy import deepcopy
from datetime import datetime

from fastapi import APIRouter, Depends, File, HTTPException, Response, UploadFile
from sqlalchemy.orm import Session

from .. import crud, models, schemas
from ..auth import get_current_user
from ..database import get_db
from ..engine.curl_parser import parse_curl_to_previews
from ..engine.har_parser import API_NAME_MAX, HarShapeError, parse_har_to_previews, previews_to_api_create
from ..services.contract_sync import api_contract_impact, sync_api_contract
from ..services.request_sender import send_request
from ..services.spec_parser import SpecShapeError, extract_fields_from_spec, kind_of, path_to_code, unique_code

router = APIRouter(prefix="/api/apis", tags=["接口定义"])

# 注意：分组路由单独前缀，避免和 /api/apis/{api_id} 冲突
group_router = APIRouter(prefix="/api/api-groups", tags=["接口分组"])


# ============ 接口分组 ============
@group_router.post("", response_model=schemas.ApiGroupOut)
def create_group(data: schemas.ApiGroupCreate, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    obj = crud.create_api_group(db, data)
    crud.log_operation(db, user, "create", "api_group", obj.id, obj.name)
    return obj


@group_router.get("", response_model=list[schemas.ApiGroupOut])
def list_groups(project_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    return crud.list_api_groups(db, project_id)


@group_router.put("/{group_id}", response_model=schemas.ApiGroupOut)
def update_group(group_id: int, data: schemas.ApiGroupUpdate, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    obj = crud.get_api_group(db, group_id)
    if not obj:
        raise HTTPException(404, "接口分组不存在")
    obj = crud.update_api_group(db, obj, data)
    crud.log_operation(db, user, "update", "api_group", obj.id, obj.name)
    return obj


@group_router.delete("/{group_id}", response_model=schemas.MessageOut)
def delete_group(group_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    obj = crud.get_api_group(db, group_id)
    if not obj:
        raise HTTPException(404, "接口分组不存在")
    try:
        crud.delete_api_group(db, obj)
    except ValueError as e:
        # 组非空时阻止删除，前端提示用户先移走接口
        raise HTTPException(400, str(e))
    crud.log_operation(db, user, "delete", "api_group", obj.id, obj.name)
    return {"message": "已删除"}


# ============ 接口定义 ============
@router.post("", response_model=schemas.ApiOut)
def create(data: schemas.ApiCreate, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    if crud.get_api_by_code(db, data.code):
        raise HTTPException(400, f"接口编码已存在: {data.code}")
    obj = crud.create_api(db, data, user.id)
    crud.fill_audit_names(db, obj)
    crud.log_operation(db, user, "create", "api", obj.id, obj.name)
    return obj


@router.get("", response_model=list[schemas.ApiOut])
def list_all(project_id: int | None = None, created_by: int | None = None, updated_by: int | None = None, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    objs = crud.list_apis(db, project_id, created_by, updated_by)
    crud.fill_audit_names_batch(db, objs)
    return objs


@router.get("/export")
def export_list(
    project_id: int,
    format: str = "excel",
    ids: str | None = None,
    created_by: int | None = None,
    updated_by: int | None = None,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """接口列表导出：Excel 简表（人看）/ JSON 全量（备份/迁移）/ OpenAPI 3.0（Postman/Apifox 导入）。
    ids 为勾选导出（逗号分隔，优先于筛选条件）；未传 ids 时筛选口径与列表页一致。
    注意：此路由需在 /{api_id} 之前注册，否则 GET /export 会被 path 参数拦截。"""
    if format not in ("excel", "json", "openapi"):
        raise HTTPException(400, "format 仅支持 excel / json / openapi")

    if ids:
        id_list = [int(x) for x in ids.split(",") if x.strip().isascii() and x.strip().isdigit()]
        if not id_list:
            raise HTTPException(400, "ids 参数无效")
        objs = (db.query(models.ApiDefinition)
                .filter(models.ApiDefinition.id.in_(id_list),
                        models.ApiDefinition.project_id == project_id)
                .all())
        # 按勾选顺序返回（in_ 查询不保序）
        order = {i: n for n, i in enumerate(id_list)}
        objs.sort(key=lambda a: order.get(a.id, len(order)))
    else:
        objs = crud.list_apis(db, project_id, created_by, updated_by)
    if not objs:
        raise HTTPException(400, "当前筛选条件下没有可导出的接口")
    crud.fill_audit_names_batch(db, objs)

    groups = crud.list_api_groups(db, project_id) if project_id else []
    group_names = {g.id: g.name for g in groups}
    project = crud.get_project(db, project_id)
    project_name = project.name if project else ""
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    from ..services.export_service import export_apis_excel, export_apis_json, export_apis_openapi
    # 审计在分支前统一记录（json/openapi 分支提前 return，放分支内会漏记）
    crud.log_operation(db, user, "export", "api", None, f"导出{len(objs)}个接口（{format}）")
    if format == "json":
        content = export_apis_json(objs, group_names, project_name)
        return Response(
            content=content,
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="apis_{stamp}.json"'},
        )
    if format == "openapi":
        content = export_apis_openapi(objs, group_names, project_name)
        return Response(
            content=content,
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="openapi_{stamp}.json"'},
        )
    content = export_apis_excel(objs, group_names)
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="apis_{stamp}.xlsx"'},
    )


@router.get("/{api_id}", response_model=schemas.ApiOut)
def get_one(api_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    obj = crud.get_api(db, api_id)
    if not obj:
        raise HTTPException(404, "接口不存在")
    crud.fill_audit_names(db, obj)
    return obj


@router.put("/{api_id}", response_model=schemas.ApiOut)
def update(api_id: int, data: schemas.ApiUpdate, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    obj = crud.get_api(db, api_id)
    if not obj:
        raise HTTPException(404, "接口不存在")
    # code 变更时校验唯一性，避免触发数据库 unique 约束的 500 错误
    if data.code is not None and data.code != obj.code:
        existing = crud.get_api_by_code(db, data.code)
        if existing and existing.id != api_id:
            raise HTTPException(400, f"接口编码已存在: {data.code}")
    obj = crud.update_api(db, obj, data, user.id)
    crud.fill_audit_names(db, obj)
    crud.log_operation(db, user, "update", "api", obj.id, obj.name)
    return obj


@router.get("/{api_id}/contract-impact", response_model=list[schemas.ApiContractImpactItemOut],
            response_model_exclude_unset=True)
def contract_impact(api_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """接口契约变更影响面：所有引用该接口的数据集节点及参数出入（同步弹窗预览数据）。"""
    if not crud.get_api(db, api_id):
        raise HTTPException(404, "接口不存在")
    return api_contract_impact(db, api_id)


@router.post("/{api_id}/contract-sync", response_model=schemas.ApiContractSyncOut)
def contract_sync(api_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """按接口当前字段契约同步所有引用数据集（用户在预览弹窗许可后调用）。

    红线：非 constant 来源（ref/func/sql）参数一律不动，仅计入跳过统计。
    节点绑定契约模板时只补模板内字段、只清模板外 extra。
    """
    obj = crud.get_api(db, api_id)
    if not obj:
        raise HTTPException(404, "接口不存在")
    result = sync_api_contract(db, api_id, user_id=user.id)
    crud.log_operation(db, user, "update", "api", obj.id,
                       f"{obj.name}：契约同步 {result['total']['nodes']} 个数据集节点")
    return result


# ============ 契约模板（字段 key 清单的命名视图；api_fields 仍是唯一字段权威） ============
def _validate_template(db: Session, api_id: int, name: str, field_keys: list[str],
                       exclude_id: int | None = None):
    """模板保存校验：名字非空且接口内唯一；key 清单非空且 ⊆ 接口现存字段。"""
    name = (name or "").strip()
    if not name:
        raise HTTPException(400, "模板名不能为空")
    if not field_keys:
        raise HTTPException(400, "模板至少包含一个字段")
    api = crud.get_api(db, api_id)
    if not api:
        raise HTTPException(404, "接口不存在")
    known = {f.key for f in (api.fields or []) if getattr(f, "key", None)}
    unknown = [k for k in field_keys if k not in known]
    if unknown:
        raise HTTPException(400, f"模板包含接口不存在的字段：{'、'.join(unknown[:10])}")
    q = db.query(models.ApiContractTemplate).filter(
        models.ApiContractTemplate.api_id == api_id,
        models.ApiContractTemplate.name == name)
    if exclude_id is not None:
        q = q.filter(models.ApiContractTemplate.id != exclude_id)
    if q.first() is not None:
        raise HTTPException(400, f"模板名已存在：{name}")
    return name


@router.get("/{api_id}/contract-templates", response_model=list[schemas.ApiContractTemplateOut])
def list_contract_templates(api_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """接口的契约模板清单（画布节点绑定下拉数据源）。"""
    if not crud.get_api(db, api_id):
        raise HTTPException(404, "接口不存在")
    return (db.query(models.ApiContractTemplate)
            .filter(models.ApiContractTemplate.api_id == api_id)
            .order_by(models.ApiContractTemplate.id).all())


@router.post("/{api_id}/contract-templates", response_model=schemas.ApiContractTemplateOut)
def create_contract_template(api_id: int, data: schemas.ApiContractTemplateIn,
                             db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    name = _validate_template(db, api_id, data.name, data.field_keys)
    obj = models.ApiContractTemplate(api_id=api_id, name=name,
                                     field_keys=list(dict.fromkeys(data.field_keys)))
    db.add(obj)
    db.commit()
    db.refresh(obj)
    crud.log_operation(db, user, "create", "api", api_id, f"新建契约模板「{name}」（{len(obj.field_keys)} 字段）")
    return obj


@router.put("/contract-templates/{tpl_id}", response_model=schemas.ApiContractTemplateOut)
def update_contract_template(tpl_id: int, data: schemas.ApiContractTemplateIn,
                             db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    obj = db.query(models.ApiContractTemplate).filter(models.ApiContractTemplate.id == tpl_id).first()
    if not obj or obj.api_id is None:
        raise HTTPException(404, "契约模板不存在")
    name = _validate_template(db, obj.api_id, data.name, data.field_keys, exclude_id=tpl_id)
    obj.name = name
    obj.field_keys = list(dict.fromkeys(data.field_keys))
    db.commit()
    db.refresh(obj)
    crud.log_operation(db, user, "update", "api", obj.api_id, f"更新契约模板「{name}」（{len(obj.field_keys)} 字段）")
    return obj


@router.delete("/contract-templates/{tpl_id}", response_model=schemas.MessageOut)
def delete_contract_template(tpl_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    obj = db.query(models.ApiContractTemplate).filter(models.ApiContractTemplate.id == tpl_id).first()
    if not obj:
        raise HTTPException(404, "契约模板不存在")
    # 先解绑引用该模板的节点（删除后节点退回隐式全量字段口径）
    n = (db.query(models.CaseNodeConfig)
         .filter(models.CaseNodeConfig.contract_template_id == tpl_id)
         .update({models.CaseNodeConfig.contract_template_id: None}))
    db.delete(obj)
    db.commit()
    crud.log_operation(db, user, "delete", "api", obj.api_id,
                       f"删除契约模板「{obj.name}」（解绑 {n} 个节点）")
    return {"message": f"已删除模板「{obj.name}」，{n} 个绑定节点退回全量字段口径"}


@router.delete("/{api_id}", response_model=schemas.MessageOut)
def delete(api_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    obj = crud.get_api(db, api_id)
    if not obj:
        raise HTTPException(404, "接口不存在")
    try:
        crud.delete_api(db, obj)
    except ValueError as e:
        # 接口被用例引用时阻止删除，前端提示用户先移除用例中的该节点
        raise HTTPException(400, str(e))
    crud.log_operation(db, user, "delete", "api", obj.id, obj.name)
    return {"message": "已删除"}


@router.post("/{api_id}/copy", response_model=schemas.ApiOut)
def copy(api_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    obj = crud.get_api(db, api_id)
    if not obj:
        raise HTTPException(404, "接口不存在")
    new_obj = crud.copy_api(db, obj)
    new_obj.created_by = user.id
    new_obj.updated_by = user.id
    db.commit()
    db.refresh(new_obj)
    crud.fill_audit_names(db, new_obj)
    crud.log_operation(db, user, "copy", "api", new_obj.id, new_obj.name)
    return new_obj


@router.post("/batch-move", response_model=schemas.ReorderResultOut)
def batch_move(data: schemas.ApiBatchMove, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """批量移动接口到指定分组"""
    # 注意：此路由需在 /{api_id} 之前注册，否则会被 path 参数拦截
    updated = crud.batch_move_apis(db, data.api_ids, data.group_id, user.id)
    crud.log_operation(db, user, "update", "api", None, f"批量移动{updated}个接口")
    return {"message": f"已移动 {updated} 个接口", "updated": updated}


@router.post("/reorder", response_model=schemas.ReorderResultOut)
def reorder(data: schemas.ApiReorderRequest, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """批量重排序接口（组内拖拽排序）"""
    # 注意：此路由需在 /{api_id} 之前注册，否则会被 path 参数拦截
    items = [{"id": it.id, "sort_order": it.sort_order} for it in data.items]
    updated = crud.reorder_apis(db, items, user.id)
    return {"message": f"已更新 {updated} 个接口排序", "updated": updated}


def _text_of(value) -> str:
    """文档里的文本项（summary、description）：不是字符串的转成字符串，不让它一路炸到 500"""
    if value is None:
        return ""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _bad_spec(detail: str) -> HTTPException:
    return HTTPException(400, f"OpenAPI 文档格式不对：{detail}；没有导入任何接口")


def _api_or_400(where: str, **values) -> schemas.ApiCreate:
    """导入时组装接口数据：名称超长这类校验不过的回 400，说清是哪一个接口（此前是 500）"""
    try:
        return schemas.ApiCreate(**values)
    except pydantic.ValidationError as e:
        reasons = "；".join(f"{'.'.join(str(p) for p in err['loc'])} {err['msg']}" for err in e.errors())
        raise HTTPException(400, f"{where} 导入不了：{reasons}；这一批都没有导入")


@router.post("/import", response_model=schemas.ApiImportResultOut)
def import_apis(data: schemas.ApiImportRequest, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """从 Swagger/OpenAPI JSON 导入接口定义，自动生成字段。
    文档的形状不对（paths / 操作 / 请求体定义不是对象）回 400，说清是哪里，整批不导入"""
    spec = data.spec or {}
    # 兼容 OpenAPI 3.0 和 Swagger 2.0
    is_v3 = "openapi" in spec
    paths = spec.get("paths")
    if paths is None:
        paths = {}
    if not isinstance(paths, dict):
        raise _bad_spec(f"paths 应是对象（路径 → 方法 → 操作），实际是{kind_of(paths)}")

    skipped = []
    used_codes: set[str] = set()  # 本批已用编码（批内两个不同接口编码撞车时逐级改名）
    # (接口数据, 方法, 路径, 字段数)。先全部解析完，最后整批一次提交：中途有任何一个是坏的，整批都不保存
    to_create: list[tuple[schemas.ApiCreate, str, str, int]] = []

    def _code_taken(code: str) -> bool:
        return code in used_codes or bool(crud.get_api_by_code(db, code))

    for path, methods in paths.items():
        if str(path).startswith("x-"):        # 规范允许的扩展键（x- 开头，值可以是任意类型），不是路径
            continue
        if not isinstance(methods, dict):
            raise _bad_spec(f"路径 {path} 的内容应是对象（方法 → 操作），实际是{kind_of(methods)}")
        for method, info in methods.items():
            method = str(method).upper()
            if method not in ("GET", "POST", "PUT", "DELETE", "PATCH"):
                continue
            where = f"路径 {path} 的 {method}"
            if not isinstance(info, dict):
                raise _bad_spec(f"{where} 应是对象，实际是{kind_of(info)}")
            # 接口名：优先 summary，其次 operationId，最后 path
            # 接口名取自 summary / operationId / 路径：截到列宽（100）。超长时整批拒绝的话，用户改不了文档
            name = _text_of(info.get("summary") or info.get("operationId") or path)[:API_NAME_MAX]
            # 编码冲突处理：占用者是同一接口（重复导入）→ 跳过；
            # 是不同接口（前缀不同、尾部相同的路径）→ 改名导入：
            # - operationId 生成的编码是显式标识，冲突时加数字后缀
            # - 路径生成的编码逐级向前多取一段（customer_policy_policypage_post）
            operation_id = _text_of(info.get("operationId"))
            base_code = operation_id or path_to_code(path, method)
            holder = crud.get_api_by_code(db, base_code)
            # 按方法比较不分大小写：库里可能存着小写的方法（统一存大写之前的旧数据），
            # 分大小写的话同一个接口会被当成不同接口再导入一遍
            if holder is not None and holder.path == path and str(holder.method).upper() == method:
                skipped.append(f"{method} {path}（已导入过，编码 {base_code}）")
                continue
            if operation_id:
                code = operation_id
                i = 2
                while _code_taken(code):
                    code = f"{operation_id}_{i}"
                    i += 1
            else:
                code = unique_code(path, method, _code_taken)
            used_codes.add(code)

            # 解析请求参数（query/path/header）+ 请求体 schema -> 字段
            try:
                fields, is_array_body = extract_fields_from_spec(info, spec, is_v3)
            except SpecShapeError as e:
                raise _bad_spec(f"{where}：{e}")

            api_data = _api_or_400(
                where,
                project_id=data.project_id,
                group_id=data.group_id,
                name=name,
                code=code,
                method=method,
                path=path,
                description=_text_of(info.get("description", "")),
                # 数组请求体用 [] 标记，build_request_body 据此组装为 [{...}]
                request_template=[] if is_array_body else {},
                headers_template={},
                fields=fields,
            )
            to_create.append((api_data, method, path, len(fields)))

    objs = crud.create_apis(db, [api_data for api_data, *_ in to_create], user.id)
    imported = [{"id": obj.id, "name": obj.name, "method": method, "path": path, "fields": n_fields}
                for obj, (_, method, path, n_fields) in zip(objs, to_create)]

    crud.log_operation(db, user, "create", "api", None, f"批量导入{len(imported)}个接口")
    return {
        "message": f"已导入 {len(imported)} 个接口" + (f"，跳过 {len(skipped)} 个" if skipped else ""),
        "imported": imported,
        "skipped": skipped,
    }


def _previews_to_api_create(data, occupied):
    """勾选的预览项 → 待创建的接口数据。校验不过的回 400，说清是哪一个接口（此前是 500）"""
    too_long = next((preview for preview in data.previews if len(preview.name or "") > API_NAME_MAX), None)
    if too_long is not None:
        raise HTTPException(400, f"{too_long.method} {too_long.path} 的名称超过 {API_NAME_MAX} 个字符"
                                 f"（「{too_long.name[:20]}…」），在预览表里改短后再导入；这一批都没有导入")
    try:
        return previews_to_api_create([preview.model_dump(by_alias=True) for preview in data.previews],
                                     data.project_id, data.group_id, occupied)
    except pydantic.ValidationError as e:
        reasons = "；".join(f"{'.'.join(str(p) for p in err['loc'])} {err['msg']}" for err in e.errors())
        raise HTTPException(400, f"导入不了：{reasons}；这一批都没有导入")


@router.post("/import-har/preview", response_model=schemas.HarPreviewResponse)
async def preview_har(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """上传 HAR 文件并返回接口预览列表，不落库。
    前端展示预览列表供用户勾选，勾选后调 /import-har 导入。"""
    if not file.filename or not file.filename.lower().endswith(".har"):
        raise HTTPException(400, "请上传 .har 文件")

    content = await file.read()
    if len(content) > 50 * 1024 * 1024:  # 50MB 上限
        raise HTTPException(400, "HAR 文件过大（超过 50MB）")

    try:
        har_data = json.loads(content.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise HTTPException(400, f"HAR 文件解析失败：{e}")

    try:
        previews = parse_har_to_previews(har_data)
    except HarShapeError as e:
        raise HTTPException(400, str(e))
    return {"total": len(previews), "previews": previews}


@router.post("/import-har", response_model=schemas.ApiImportResultOut)
def import_har(
    data: schemas.HarImportRequest,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """导入用户勾选的 HAR 接口预览项，落库。"""
    if not data.previews:
        raise HTTPException(400, "请至少勾选一个接口")

    # 编码占用查询（绑定 db）：占用的编码由 previews_to_api_create 判定——
    # 同一接口跳过（重复导入），不同接口（尾部路径相同的撞车编码）改名导入
    def occupied(code: str):
        return crud.get_api_by_code(db, code)

    to_create, skipped = _previews_to_api_create(data, occupied)

    # 整批一次提交：中途有任何一个是坏的，整批都不保存
    objs = crud.create_apis(db, [api_data for api_data, _ in to_create], user.id)
    imported = [
        {"id": obj.id, "name": obj.name, "method": obj.method, "path": obj.path, "fields": len(api_data.fields)}
        for obj, (api_data, _) in zip(objs, to_create)
    ]

    crud.log_operation(db, user, "create", "api", None, f"HAR 导入{len(imported)}个接口")
    return {
        "message": f"已导入 {len(imported)} 个接口" + (f"，跳过 {len(skipped)} 个" if skipped else ""),
        "imported": imported,
        "skipped": skipped,
    }


@router.post("/import-curl/preview", response_model=schemas.CurlPreviewResponse)
def preview_curl(
    data: schemas.CurlPreviewRequest,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """解析 cURL 命令文本并返回接口预览列表，不落库。
    前端展示预览列表供用户勾选，勾选后调 /import-curl 导入。"""
    if not data.text or not data.text.strip():
        raise HTTPException(400, "请粘贴 cURL 命令")

    previews, errors = parse_curl_to_previews(data.text)
    return {"total": len(previews), "previews": previews, "errors": errors}


@router.post("/import-curl", response_model=schemas.ApiImportResultOut)
def import_curl(
    data: schemas.CurlImportRequest,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """导入用户勾选的 cURL 接口预览项，落库。
    预览项结构与 HAR 完全一致，复用 previews_to_api_create 落库逻辑。"""
    if not data.previews:
        raise HTTPException(400, "请至少勾选一个接口")

    # 编码占用查询（绑定 db）：与 HAR 导入同一套冲突规则（同接口跳过/异接口改名）
    def occupied(code: str):
        return crud.get_api_by_code(db, code)

    to_create, skipped = _previews_to_api_create(data, occupied)

    # 整批一次提交：中途有任何一个是坏的，整批都不保存
    objs = crud.create_apis(db, [api_data for api_data, _ in to_create], user.id)
    imported = [
        {"id": obj.id, "name": obj.name, "method": obj.method, "path": obj.path, "fields": len(api_data.fields)}
        for obj, (api_data, _) in zip(objs, to_create)
    ]

    crud.log_operation(db, user, "create", "api", None, f"cURL 导入{len(imported)}个接口")
    return {
        "message": f"已导入 {len(imported)} 个接口" + (f"，跳过 {len(skipped)} 个" if skipped else ""),
        "imported": imported,
        "skipped": skipped,
    }


@router.post("/{api_id}/import-fields", response_model=schemas.ApiImportFieldsResponse)
def import_fields_from_swagger(
    api_id: int,
    data: schemas.ApiImportFieldsRequest,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """用 Swagger 覆盖指定接口的字段：只解析返回字段列表，不落库。
    前端拿到字段后展示新旧对比，用户确认后再调 PUT /apis/{id} 覆盖。"""
    api = crud.get_api(db, api_id)
    if not api:
        raise HTTPException(404, "接口不存在")

    spec = data.spec or {}
    is_v3 = "openapi" in spec
    paths = spec.get("paths") or {}
    if not isinstance(paths, dict):
        raise _bad_spec(f"paths 应是对象（路径 → 方法 → 操作），实际是{kind_of(paths)}")

    # 用 method + path 定位 spec 中的 operation（支持大小写、前导斜杠差异）
    target_method = (data.method or api.method).upper()
    target_path = (data.path or api.path).lstrip("/")
    matched_path = None
    matched_method = None
    matched_info = None
    for p, methods in paths.items():
        if not isinstance(methods, dict):
            continue
        p_norm = p.lstrip("/")
        if p_norm != target_path:
            continue
        for m, info in methods.items():
            if m.upper() == target_method:
                matched_path = p
                matched_method = m.upper()
                matched_info = info
                break
        if matched_info:
            break

    if not matched_info or not isinstance(matched_info, dict):
        return schemas.ApiImportFieldsResponse(
            matched=False,
            method=target_method,
            path=data.path or api.path,
            operation_summary=None,
            fields=[],
        )

    try:
        fields, _is_array_body = extract_fields_from_spec(matched_info, spec, is_v3)
    except SpecShapeError as e:
        # 和 /import 同口径：说清是哪里不对。此前这里没接住——文档形状不对是 500
        raise _bad_spec(f"路径 {matched_path} 的 {matched_method}：{e}")
    summary = _text_of(matched_info.get("summary") or matched_info.get("operationId") or matched_path)
    return schemas.ApiImportFieldsResponse(
        matched=True,
        method=matched_method or "",
        path=matched_path or "",
        operation_summary=summary,
        fields=fields,
    )


@router.post("/{api_id}/debug", response_model=schemas.ApiDebugOut)
def debug_api(
    api_id: int,
    data: schemas.ApiDebugRequest,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """
    单接口调试：指定环境执行一次接口，返回请求/响应详情。
    按接口自己的 HTTP 方法发（GET / POST / PUT / DELETE / PATCH 等），与执行引擎一致。
    登录、请求逻辑复用 runtime_service / body_builder，保证调试与实际执行行为一致。
    """
    api = crud.get_api(db, api_id)
    if not api:
        raise HTTPException(404, "接口不存在")
    env = crud.get_environment(db, data.env_id)
    if not env:
        raise HTTPException(404, "环境不存在")

    method = (api.method or "GET").upper()

    started_at = datetime.now()
    start_ts = time.time()

    # 复用 runtime_service 的客户端构建与登录逻辑，保证调试行为与实际执行一致
    from ..services.body_builder import build_request_body, evaluate_function_calls, pop_file_fields_from_body
    from ..services.runtime_service import build_http_client, login
    client = build_http_client(env)
    try:
        try:
            login(client, env)
        except Exception as e:
            # login() 已包装"登录失败："前缀，此处只透传原文，避免双重前缀
            return _debug_response(api, method, {}, {}, 0, None, started_at, start_ts,
                                   error=str(e), login_failed=True)

        # 接口 headers_template 覆盖环境公共头（curl/HAR 导入的 Content-Type 在调试
        # 时同样生效，表单接口走表单编码——与 DAG 执行链路口径一致）
        client.headers = {**(client.headers or {}),
                          **(deepcopy(api.headers_template) or {})}

        # 构建请求体：body_override 优先，否则用 fields 组装。
        # 示例值/覆写值支持内置函数调用（如 timestamp_ms()，2026-11-13）——
        # 在此求值后发送；执行链路取值以数据集入参（func spec）为准，口径独立。
        # ${} 旧表达式语法仍废止；类型还原与字段强转保持与执行链路同口径
        try:
            if data.body_override is not None:
                body = evaluate_function_calls(deepcopy(data.body_override))
            else:
                body = build_request_body(api)
        except ValueError as e:
            return _debug_response(api, method, {}, {}, 0, None, started_at, start_ts, error=str(e))

        from ..engine.type_coercer import apply_field_types, coerce_json_strings
        body = coerce_json_strings(body)
        body = apply_field_types(body, api)

        # 剥离 file 类型字段：file 字段不参与 JSON body，单独组装到 multipart files
        body, file_fields = pop_file_fields_from_body(body, api)

        # 发送请求（与 DAG 执行同一实现：services.request_sender）；
        # cipher_box 收集加密传输实际密文（接口 crypto_config 开启时），调试弹窗展示
        cipher_box: dict = {}
        req_timeout = getattr(env, "timeout", None) or 15
        status_code, response_data, error_msg = send_request(
            db, client, api, body, file_fields=file_fields, timeout=req_timeout,
            cipher_out=cipher_box
        )
        headers = deepcopy(client.headers or {})

        return _debug_response(api, method, headers, body, status_code, response_data, started_at, start_ts, error=error_msg, cipher=cipher_box or None)
    finally:
        try:
            if client.session:
                client.session.close()
        except Exception:
            pass


def _debug_response(api, method, headers, body, status_code, response_data, started_at, start_ts, error=None, login_failed=False, cipher=None):
    elapsed = int((time.time() - start_ts) * 1000)
    return {
        "api_id": api.id,
        "api_name": api.name,
        "method": method,
        "path": api.path,
        "request_headers": headers,
        "request_body": body,
        "response_status": status_code,
        "response_body": response_data,
        "response_time_ms": elapsed,
        "started_at": started_at.strftime("%Y-%m-%d %H:%M:%S"),
        "ok": error is None and not login_failed,
        "login_failed": login_failed,
        "error": error,
        # 加密传输实际密文快照 {request, response}（未开启加密为 None）
        "cipher": cipher,
    }
