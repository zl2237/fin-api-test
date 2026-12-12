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


def _limited(e: LoginLimited) -> HTTPException:
    """限速的回应：403 / 429，带 Retry-After（还有几秒放行）"""
    return HTTPException(e.status_code, e.detail, headers={"Retry-After": str(e.retry_after)})


@router.post("/login", response_model=schemas.LoginResponse)
def login(data: schemas.LoginRequest, request: Request, db: Session = Depends(get_db)):
    """登录。限速按来源地址数（同一个来源登同一个账号 15 分钟内 5 次、整个来源 10 次），
    不锁账号：别人连错多少次都锁不到管理员。来源地址取连接对端的地址，不自己解析转发头
    """
    ip = request.client.host if request.client else ""
    try:
        stamp = throttle.admit(ip, data.username)      # 先记一笔失败再放行，验对了再撤
    except LoginLimited as e:
        raise _limited(e)
    try:
        user = auth_domain.authenticate_user(db, data.username, data.password)
    except HTTPException as e:
        if e.status_code != 401:
            raise
        try:
            throttle.check(ip, data.username)         # 这次失败刚好用满名额：回限速的提示
        except LoginLimited as limited:
            raise _limited(limited)
        raise
    throttle.cancel(ip, data.username, stamp)         # 登录成功的这一次不算失败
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
    # request 直接调用时可以省略：省略时不限速（没有来源地址）
    request: Request = None,  # type: ignore[assignment]
):
    """用户自助修改密码。

    要验当前密码；默认 admin 首次登录的强制改密除外（刚用初始密码登录，已验证身份）。
    当前密码不对的尝试和登录失败记在同一本账上（同样限速）：拿着会话的人不能在这里
    无限次试密码。改密成功后清空 must_change_password 标记，这个账号此前签发的令牌
    全部作废（别的设备要重新登录），响应里带一个新的令牌。
    """
    ip = request.client.host if request is not None and request.client else ""
    try:
        stamp = throttle.admit(ip, current.username)    # 先记一笔，当前密码对了再撤
    except LoginLimited as e:
        raise _limited(e)
    try:
        auth_domain.change_password(db, current, data.new_password, data.current_password)
    except HTTPException as e:
        if not isinstance(e, auth_domain.WrongCurrentPassword):
            throttle.cancel(ip, current.username, stamp)     # 新密码不够强之类，不是在试密码
        else:
            try:
                throttle.check(ip, current.username)         # 这次刚好用满名额：回限速的提示
            except LoginLimited as limited:
                raise _limited(limited)
        raise
    throttle.cancel(ip, current.username, stamp)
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
