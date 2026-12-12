"""auth 域：登录安全策略 / 注册 / 自助改密 / 头像校验。

不变量（从 routers/auth.py 下沉）：
- 登录：密码不对一律 401，不说是用户名还是密码错；不存在的账号也走一遍同样的密码计算。
  限速不在这里（按来源地址数，在 core/login_throttle.py）
- 注册：首个用户自动 admin，其余 member；重名拒绝
- 改密：要验当前密码（强制改密除外）；新密码不得与当前相同；成功清除 must_change_password、
  令牌版本加一（此前签发的令牌全部作废，校验在 app/auth.py）
- 头像：base64 data URL（jpeg/png/webp），上限 200KB
"""
import re

from fastapi import HTTPException
from sqlalchemy.orm import Session

from .. import models
from ..auth import hash_password, validate_password_strength, verify_password

# 不存在的账号也拿它算一遍密码：和「密码错了」花同样的时间，从响应时间上分不出账号存不存在
DUMMY_PASSWORD_HASH = hash_password("not-a-real-password")

class WrongCurrentPassword(HTTPException):
    """当前密码不对。单独成一个类型：路由要把它和「新密码不够强」区分开——前者是一次没猜中的
    密码尝试，要记进限速；后者不是"""

    def __init__(self):
        super().__init__(400, "当前密码不正确")


# 头像校验：base64 data URL，支持 jpeg/png/webp，上限 200KB（base64 后约 270KB 字符）
_AVATAR_DATA_URL_RE = re.compile(r"^data:image/(jpeg|png|webp);base64,([A-Za-z0-9+/=]+)$")
_AVATAR_MAX_BYTES = 200 * 1024


def get_user_by_username(db: Session, username: str) -> models.User | None:
    return db.query(models.User).filter(models.User.username == username).first()


def get_user_by_id(db: Session, user_id: int) -> models.User | None:
    return db.query(models.User).filter(models.User.id == user_id).first()


def authenticate_user(db: Session, username: str, password: str) -> models.User:
    """校验用户名密码。通过返回 user，否则抛 HTTPException（401）。不往库里写任何东西。

    此前这里是账号级的硬锁定（连续失败 5 次锁 15 分钟、计数不衰减）：任何人对着 admin
    连错 5 次就能把管理员反复锁在外面，而且只有真实存在的账号才会被锁（403）、不存在的
    永远 401——账号名可以被枚举出来（审计 SEC-08）。限速改按来源地址数，由路由调用
    core/login_throttle.py；旧机制留在库里的 failed_count / locked_until 不再读。
    """
    user = get_user_by_username(db, username)
    if user is None:
        verify_password(password, DUMMY_PASSWORD_HASH)
        raise HTTPException(401, "用户名或密码错误")
    if not verify_password(password, user.password_hash):
        raise HTTPException(401, "用户名或密码错误")
    return user


def register_user(db: Session, data) -> models.User:
    """注册新用户。首个用户自动成为 admin，其余为 member。"""
    if get_user_by_username(db, data.username):
        raise HTTPException(400, "用户名已存在")
    ok, msg = validate_password_strength(data.password)
    if not ok:
        raise HTTPException(400, msg)
    is_first = db.query(models.User).count() == 0
    user = models.User(
        username=data.username,
        password_hash=hash_password(data.password),
        name=data.name or data.username,
        role="admin" if is_first else "member",
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def change_password(db: Session, user: models.User, new_password: str,
                    current_password: str | None = None) -> None:
    """自助修改密码：验当前密码 + 强度校验 + 不得与当前相同。

    要验当前密码是防「拿走会话的人把密码改掉、把账号占为己有」（审计 SEC-07：此前只填新密码
    就能改）。强制改密（must_change_password）的除外——刚用初始密码登录，已经验证过身份。
    成功后清除 must_change_password、令牌版本加一：这个账号此前签发的令牌全部作废，
    调用方要给用户签一个新的。
    """
    ok, msg = validate_password_strength(new_password)
    if not ok:
        raise HTTPException(400, msg)
    if not user.must_change_password:
        if not current_password:
            raise HTTPException(400, "请输入当前密码")
        if not verify_password(current_password, user.password_hash):
            raise WrongCurrentPassword()
    if verify_password(new_password, user.password_hash):
        raise HTTPException(400, "新密码不能与当前密码相同")
    user.password_hash = hash_password(new_password)
    user.must_change_password = False
    # 版本在数据库侧加一（不是读出来加一再写回）：两次改密撞在一起时，后写的不会把先写的盖掉
    user.token_version = models.User.token_version + 1
    db.commit()
    db.refresh(user)          # 调用方要按新版本签发令牌


def validate_avatar(data_url: str) -> None:
    """校验 base64 头像 data URL：格式 + 大小"""
    m = _AVATAR_DATA_URL_RE.match(data_url or "")
    if not m:
        raise HTTPException(400, "头像格式不正确，需为 jpeg/png/webp 的 base64 data URL")
    b64 = m.group(2)
    # base64 字符串长度估算原始字节数：len * 3/4
    if len(b64) * 3 // 4 > _AVATAR_MAX_BYTES:
        raise HTTPException(400, f"头像过大（超过 {_AVATAR_MAX_BYTES // 1024}KB），请先压缩")
