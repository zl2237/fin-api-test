from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from .. import crud, models, schemas
from ..auth import can_manage_project, get_current_user
from ..core.db_client import DBClient
from ..core.errors import ResourceInUseError
from ..core.exceptions import CipherError
from ..database import get_db
from ..services import deletion_service
# 环境里的凭证（数据库密码、登录口令、私钥等）不回显：下发一律走脱敏副本，
# 更新入参里的占位符按库中原值还原（见 services/environment_secrets.py）
from ..services.environment_secrets import masked_environment, restore_environment_update
# 配置类型校验（只警告不拦截）：警告清单随保存响应返回（R4）
from ..services.environment_config import environment_config_warnings

router = APIRouter(prefix="/api/environments", tags=["环境"])


@router.post("", response_model=schemas.EnvironmentOut)
def create(data: schemas.EnvironmentCreate, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    # 配置类型校验只警告不拦截：警告清单随这次保存的响应返回（先存后验，数据原样入库）
    warnings = environment_config_warnings(data.model_dump())
    obj = crud.create_environment(db, data, user.id)
    crud.fill_audit_names(db, obj)
    crud.log_operation(db, user, "create", "environment", obj.id, obj.name)
    return masked_environment(obj, config_warnings=warnings)


@router.get("", response_model=list[schemas.EnvironmentOut])
def list_all(project_id: int | None = None, created_by: int | None = None, updated_by: int | None = None, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    objs = crud.list_environments(db, project_id, created_by, updated_by)
    crud.fill_audit_names_batch(db, objs)
    return [masked_environment(obj) for obj in objs]


@router.get("/{env_id}", response_model=schemas.EnvironmentOut)
def get_one(env_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    obj = crud.get_environment(db, env_id)
    if not obj:
        raise HTTPException(404, "环境不存在")
    crud.fill_audit_names(db, obj)
    return masked_environment(obj)


@router.put("/{env_id}", response_model=schemas.EnvironmentOut)
def update(env_id: int, data: schemas.EnvironmentUpdate, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    obj = crud.get_environment(db, env_id)
    if not obj:
        raise HTTPException(404, "环境不存在")
    # 入参里的占位符（******）表示「保持不变」：按库中原值还原后再落库
    data = schemas.EnvironmentUpdate(**restore_environment_update(obj, data.model_dump(exclude_unset=True)))
    # 类型校验对还原后的整份入参做（占位符已还原成库中原值，警告的是真正会落库的内容）
    warnings = environment_config_warnings(
        {f: getattr(data, f) for f in ("db_config", "login_config", "notify_config", "cipher_config")}
    )
    obj = crud.update_environment(db, obj, data, user.id)
    # 登录配置可能变更：失效共享 token 缓存，下次执行重新登录
    from ..services.token_cache import EnvTokenCache
    EnvTokenCache.invalidate(env_id)
    crud.fill_audit_names(db, obj)
    crud.log_operation(db, user, "update", "environment", obj.id, obj.name)
    return masked_environment(obj, config_warnings=warnings)


@router.delete("/{env_id}", response_model=schemas.MessageOut)
def delete(env_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """删除环境：只有管理员或它所属项目的创建人能做（此前任何一个成员都能删任何环境）"""
    obj = crud.get_environment(db, env_id)
    if not obj:
        raise HTTPException(404, "环境不存在")
    project = crud.get_project(db, obj.project_id) if obj.project_id else None
    if not can_manage_project(user, project):
        raise HTTPException(403, "只有管理员或项目的创建人能删除环境")
    env_id, env_name = obj.id, obj.name
    try:
        # 定时任务、历史执行记录的外键、用例级绑定在同一个事务里处理。
        # 此前路由先把定时任务删掉并提交，再去删环境——环境删不掉时定时任务已经没了
        result = deletion_service.delete_environment(db, obj)
    except ResourceInUseError as e:
        raise HTTPException(409, str(e))
    # 数据库已提交后，再处理事务之外的两样东西：登录态缓存与调度器 job
    from ..services.scheduler import scheduler_service
    from ..services.token_cache import EnvTokenCache
    EnvTokenCache.invalidate(env_id)
    for schedule_id in result.schedule_ids:
        scheduler_service.remove(schedule_id)
    crud.log_operation(db, user, "delete", "environment", env_id, env_name)
    return {"message": "已删除"}


@router.post("/reorder", response_model=schemas.ReorderResultOut)
def reorder(data: schemas.EnvironmentReorderRequest, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    items = [it.model_dump() for it in data.items]
    updated = crud.reorder_environments(db, items, user.id)
    return {"message": f"已更新 {updated} 个环境排序", "updated": updated}


@router.post("/{env_id}/copy", response_model=schemas.EnvironmentOut)
def copy(env_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    obj = crud.get_environment(db, env_id)
    if not obj:
        raise HTTPException(404, "环境不存在")
    new_obj = crud.copy_environment(db, obj)
    new_obj.created_by = user.id
    new_obj.updated_by = user.id
    db.commit()
    db.refresh(new_obj)
    crud.fill_audit_names(db, new_obj)
    crud.log_operation(db, user, "copy", "environment", new_obj.id, new_obj.name)
    return masked_environment(new_obj)


@router.post("/{env_id}/test-db", response_model=schemas.EnvDbTestOut, response_model_exclude_unset=True)
def test_db(env_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """
    测试数据库连接：按 env 已保存的 db_config 尝试连接并执行 SELECT 1。
    DBClient 构建方式与 runtime_service.build_db_client 一致，但此处需显式报告连接错误，
    故直接构造而非使用 build_db_client（其失败时静默返回 None）。
    """
    env = crud.get_environment(db, env_id)
    if not env:
        raise HTTPException(404, "环境不存在")
    cfg = env.db_config or {}
    if not cfg.get("host"):
        return {"ok": False, "message": "未配置数据库 host，跳过测试"}

    # 端口类型不对时点名是哪一项（此前回的是 int() 的原文，前面还挂着「连接失败」）
    try:
        port = int(cfg.get("port", 3306))
    except (TypeError, ValueError):
        return {"ok": False, "message": f"数据库端口「{cfg.get('port')}」不是整数，请检查环境配置"}
    client = DBClient(
        host=cfg.get("host"),
        port=port,
        user=cfg.get("user", ""),
        password=cfg.get("password", ""),
        database=cfg.get("database", ""),
    )
    try:
        client.connect()
    except Exception as e:
        return {"ok": False, "message": f"连接失败：{e}"}
    try:
        # 执行简单查询验证连接
        result = client.query("SELECT 1 AS test")
    except Exception as e:
        # 连上了、查询出错：和「连不上」分开说（此前一律报「连接失败」）
        return {"ok": False, "message": f"数据库已连上，但测试查询失败：{e}"}
    finally:
        client.close()      # 查询出错也要关：此前只有成功路径才关，连接一直留着
    return {
        "ok": True,
        "message": f"连接成功：{cfg.get('host')}:{cfg.get('port', 3306)}/{cfg.get('database', '')}",
        "test_result": result,
    }


@router.post("/{env_id}/test-login", response_model=schemas.EnvLoginTestOut, response_model_exclude_unset=True)
def test_login(env_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """
    测试登录配置：按 env 已保存的 login_config 尝试登录并提取 token。
    复用 runtime_service 的 build_http_client + login 逻辑，保证测试与实际执行行为一致。
    响应只有一句结论（ok / message / base_url）：不回显被测系统的 token 或 Cookie 值。
    """
    env = crud.get_environment(db, env_id)
    if not env:
        raise HTTPException(404, "环境不存在")
    login_cfg = env.login_config or {}
    if not login_cfg.get("login_body"):
        return {"ok": False, "message": "未配置登录请求体，跳过测试"}
    # 免登录（login_config.enabled 显式关闭）时 login() 什么也不做——此前照样回「登录成功，token 已注入」
    if login_cfg.get("enabled") is False:
        return {"ok": False, "message": "本环境已关闭登录（免登录），跳过测试"}

    # 复用 runtime_service 的登录逻辑
    from ..services.runtime_service import build_http_client, login

    try:
        client = build_http_client(env)
        try:
            login(client, env)
            # session 模式：没有鉴权头，改为报保持了哪几个 Cookie（只报名字，不报值）
            if (login_cfg.get("login_mode") or "token") == "session":
                cookie_names = [c.name for c in client.session.cookies]
                preview = ", ".join(cookie_names[:5]) or "无"
                return {
                    "ok": True,
                    "message": f"登录成功（session 模式），已保持 {len(cookie_names)} 个 Cookie：{preview}",
                    "base_url": env.base_url,
                }
            # 只回结论。此前还带鉴权头的前 20 个字符（不到 20 个的 token 是整个回显的）：
            # 任何登录用户点一下「测试登录」就能拿到被测系统的 token（审计 SEC-13）
            return {
                "ok": True,
                "message": f"登录成功，token 已注入到 {login_cfg.get('auth_header_name', 'Authorization')} 头",
                "base_url": env.base_url,
            }
        finally:
            try:
                if client.session:
                    client.session.close()
            except Exception:
                pass
    except Exception as e:
        # login() 已包装"登录失败："前缀，此处不再重复
        return {"ok": False, "message": str(e)}


@router.post("/{env_id}/test-cipher", response_model=schemas.EnvCipherTestOut, response_model_exclude_unset=True)
def test_cipher(env_id: int, payload: schemas.CipherTestRequest | None = None,
                db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """
    测试加解密配置：对已保存密钥库中的指定密钥对（name 空=第一对）做
    配对校验 + 600 字节样本分段加密→解密往返自检（段长按密钥位数自适应，
    文案展示实际位数与段数——1024/2048 位钥匙均可自检）。
    """
    from ..services.cipher_service import key_pairs_from_config, verify_key_pair

    env = crud.get_environment(db, env_id)
    if not env:
        raise HTTPException(404, "环境不存在")
    pairs = key_pairs_from_config(env.cipher_config)
    if not pairs:
        return {"ok": False, "message": "未配置密钥对，请先在本页「加密配置」录入并保存"}
    name = (payload.name if payload else "") or ""
    name = name.strip()
    if not name:
        name = next(iter(pairs))
    if name not in pairs:
        return {"ok": False,
                "message": f"未找到名为「{name}」的密钥对，本环境已配置：{'、'.join(pairs)}"}
    pair = pairs[name]
    try:
        check = verify_key_pair(pair.get("public_key"), pair.get("private_key"))
        return {
            "ok": True,
            "message": (f"密钥对「{name}」自检通过：{check.key_size} 位密钥，"
                        f"600 字节样本每段 {check.segment_size} 字节、共 {check.segments} 段"
                        f"加密 → 解密还原一致，公私钥配对正确"
                        f"（密文 {check.sample_cipher_len} 字符 Base64）"),
            "sample_cipher_len": check.sample_cipher_len,
            "key_size": check.key_size,
        }
    except CipherError as e:
        return {"ok": False, "message": str(e)}
    except Exception as e:
        return {"ok": False, "message": f"加解密测试失败：{e}"}


@router.post("/{env_id}/verify-callback", response_model=schemas.EnvCallbackVerifyOut, response_model_exclude_unset=True)
def verify_callback(env_id: int, payload: schemas.CallbackVerifyRequest,
                    db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """
    回调验签工具：粘贴对方推送的完整回调报文（含 sign/signType），按对方
    Fastjson2 字典序规则重建待签原串，用本环境密钥库中指定公钥（key_name 空=
    第一对）做 SHA256withRSA 验签。返回重建原串供人工比对。
    """
    from ..services.cipher_service import canonicalize_callback, key_pairs_from_config, verify_callback_sign

    env = crud.get_environment(db, env_id)
    if not env:
        raise HTTPException(404, "环境不存在")
    pairs = key_pairs_from_config(env.cipher_config)
    if not pairs:
        return {"passed": False, "canonical_string": "", "reason":
                "本环境未配置密钥对，请先在「环境编辑 → 加密配置」录入验签公钥"}
    key_name = (payload.key_name or "").strip()
    if not key_name:
        key_name = next(iter(pairs))
    if key_name not in pairs:
        return {"passed": False, "canonical_string": "", "reason":
                f"未找到名为「{key_name}」的密钥对，本环境已配置：{'、'.join(pairs)}"}
    public_material = pairs[key_name].get("public_key")
    if not public_material:
        return {"passed": False, "canonical_string": "", "reason":
                f"密钥对「{key_name}」缺少公钥（验签用公钥），请到环境编辑补录"}
    try:
        canonical, items_json = canonicalize_callback(payload.payload)
    except CipherError as e:
        return {"passed": False, "canonical_string": "", "reason": str(e)}
    sign = payload.payload.get("sign")
    if not isinstance(sign, str) or not sign.strip():
        return {"passed": False, "canonical_string": canonical,
                "reason": "报文中没有 sign 字段（或不是字符串），无法验签"}
    try:
        passed = verify_callback_sign(payload.payload, sign, public_material)
    except CipherError as e:
        return {"passed": False, "canonical_string": canonical, "reason": str(e)}
    return {
        "passed": passed,
        "canonical_string": canonical,
        "items_json": items_json,
        "reason": "" if passed else
                  "验签不通过：签名与重建原串不匹配。请确认报文未被改动、"
                  f"密钥对「{key_name}」的公钥为对方最新交付版本",
    }
