"""鉴权路由：登录 / 注册 / 获取当前用户 / 头像管理

首管理员规则 / 改密不变量 / 头像校验在 app.crud.auth 域模块；登录限速在 core/login_throttle.py；
本层只管 HTTP 语义。
"""
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from .. import models, schemas
from ..auth import create_token, get_current_user
from ..core.login_throttle import LoginLimited, throttle
from ..core.settings import settings
from ..crud import auth as auth_domain
from ..database import get_db

router = APIRouter(prefix="/api/auth", tags=["鉴权"])

# 自助注册开关 REGISTER_ENABLED（默认关闭，见 core/settings.py）：账号统一由管理员在「用户管理」开通；
# 需要临时开放（如新环境初始化首账号）时在 .env 置 REGISTER_ENABLED=1 并重启


def _refuse_if_limited(ip: str, username: str) -> None:
    """这个来源登这个账号失败太多次：窗口空出名额之前不受理（403 / 429，带 Retry-After）"""
    try:
        throttle.check(ip, username)
    except LoginLimited as e:
        raise HTTPException(e.status_code, e.detail, headers={"Retry-After": str(e.retry_after)})


@router.post("/login", response_model=schemas.LoginResponse)
def login(data: schemas.LoginRequest, request: Request, db: Session = Depends(get_db)):
    """登录。限速按来源地址数（同一个来源登同一个账号 15 分钟内 5 次、整个来源 10 次），
    不锁账号：别人连错多少次都锁不到管理员。来源地址取连接对端的地址，不自己解析转发头
    """
    ip = request.client.host if request.client else ""
    _refuse_if_limited(ip, data.username)
    try:
        user = auth_domain.authenticate_user(db, data.username, data.password)
    except HTTPException as e:
        if e.status_code != 401:
            raise
        throttle.record_failure(ip, data.username)
        _refuse_if_limited(ip, data.username)      # 这次失败刚好用满名额：回限速的提示
        raise
    token = create_token(user)
    return schemas.LoginResponse(
        token=token,
        user=schemas.UserOut.model_validate(user),
    )


@router.post("/register", response_model=schemas.LoginResponse)
def register(data: schemas.RegisterRequest, db: Session = Depends(get_db)):
    """注册新用户（受 REGISTER_ENABLED 开关控制，默认关闭）。首个用户自动成为 admin，其余为 member。"""
    if not settings.register_enabled:
        raise HTTPException(403, "自助注册已关闭，请联系管理员开通账号")
    user = auth_domain.register_user(db, data)
    token = create_token(user)
    return schemas.LoginResponse(
        token=token,
        user=schemas.UserOut.model_validate(user),
    )


@router.get("/me", response_model=schemas.UserOut)
def me(current: models.User = Depends(get_current_user)):
    return current


@router.post("/change-password", response_model=schemas.ChangePasswordOut)
def change_password(
    data: schemas.ChangePasswordRequest,
    current: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """用户自助修改密码。

    要验当前密码；默认 admin 首次登录的强制改密除外（刚用初始密码登录，已验证身份）。
    改密成功后清空 must_change_password 标记，这个账号此前签发的令牌全部作废
    （别的设备要重新登录），响应里带一个新的令牌。
    """
    auth_domain.change_password(db, current, data.new_password, data.current_password)
    return {"message": "密码修改成功", "token": create_token(current)}


# ============ 头像管理 ============
@router.put("/avatar", response_model=schemas.MessageOut)
def update_avatar(
    data: schemas.AvatarUpdate,
    current: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """上传/更新当前用户头像（前端 canvas 压缩后的 base64 data URL）"""
    auth_domain.validate_avatar(data.avatar)
    current.avatar = data.avatar
    db.commit()
    return {"message": "头像已更新"}


@router.delete("/avatar", response_model=schemas.MessageOut)
def remove_avatar(
    current: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """删除当前用户头像"""
    current.avatar = None
    db.commit()
    return {"message": "头像已删除"}


@router.get("/avatar/{user_id}", response_model=schemas.AvatarOut)
def get_avatar(
    user_id: int,
    db: Session = Depends(get_db),
    _current: models.User = Depends(get_current_user),
):
    """按用户 ID 获取头像。未设置返回 null。"""
    user = auth_domain.get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(404, "用户不存在")
    return {"avatar": user.avatar, "name": user.name or user.username}
