"""Pydantic V2 schemas：请求/响应数据模型"""
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .core.secret_fields import Secret


# ============ 通用 ============
class ORMBase(BaseModel):
    model_config = ConfigDict(from_attributes=True)


def _text(value: Any) -> str:
    """去掉首尾空白；空白的不收。请求里的名称类字段都过一遍"""
    text = str(value if value is not None else "").strip()
    if not text:
        raise ValueError("不能为空白")
    return text


class MessageOut(BaseModel):
    """通用消息响应：删除/重置/触发等只回一句话的端点"""
    message: str


class ReorderItem(BaseModel):
    """重排序单项：这一项的 id + 新的 sort_order（项目 / 环境 / 接口 / 用例的排序共用）"""
    id: int
    sort_order: int


class ReorderResultOut(MessageOut):
    """reorder / batch-move 家族：消息 + 实际更新条数"""
    updated: int = 0


class CleanupResultOut(MessageOut):
    """清理类端点：消息 + 删除条数（+ 天数口径）"""
    deleted: int = 0
    days: int | None = None


class BatchImportResultOut(MessageOut):
    """批量导入类端点：消息 + 导入条数"""
    count: int = 0


class FileDeleteResultOut(MessageOut):
    """文件删除：消息 + 是否物理删除了磁盘文件"""
    physical_removed: bool = False


class AuditMixin(BaseModel):
    """审计字段单一事实来源：Out schema 混入即获得创建审计三字段。

    之前这组字段在 7 个 Out 类中逐字段重复声明，任何调整需改 7 处。
    updated_* 变体按需在各 Out 单独声明（并非所有实体都有更新人语义）。
    """
    created_at: datetime | None = None
    created_by: int | None = None
    created_by_name: str | None = None


# ============ User / Auth ============
class LoginRequest(BaseModel):
    # 账号名最长 50（列宽），留一点余量给首尾空白。不设上限的话，超长的账号名会整条进登录限速表、
    # 每个来源留 10 条、各留 15 分钟
    username: str = Field(max_length=100)
    password: str


def _username(value: str) -> str:
    """登录用户名：首尾空白去掉后 2~50 个字符（列宽）——与「编辑用户」同一个口径。
    此前自助注册和管理员新建都照收空串 / 空白（账号名叫空白，登录页没法输入）；
    单个字符的注册得进来，之后却过不了「编辑用户」的 2 个字符"""
    text = value.strip()
    if len(text) < 2:
        raise ValueError("用户名至少 2 个字符")
    return text


class RegisterRequest(BaseModel):
    """自助注册（受 REGISTER_ENABLED 开关控制）"""
    username: str = Field(max_length=50)
    password: str
    name: str | None = None

    @field_validator("username")
    @classmethod
    def _usable_username(cls, value: str) -> str:
        return _username(value)


class UserOut(ORMBase):
    id: int
    username: str
    name: str | None = None
    role: str = "member"
    must_change_password: bool = False
    has_avatar: bool = False
    phone: str | None = None
    email: str | None = None
    department: str | None = None
    created_at: datetime | None = None
    created_by: int | None = None
    created_by_name: str | None = None
    updated_by: int | None = None
    updated_by_name: str | None = None


class LoginResponse(BaseModel):
    token: str
    user: UserOut


class UserCreateRequest(BaseModel):
    """管理员新建用户（用户名的规矩与自助注册相同）"""
    username: str = Field(max_length=50)
    password: str
    name: str | None = None
    role: str = "member"
    department: str | None = Field(default=None, max_length=50)

    @field_validator("username")
    @classmethod
    def _usable_username(cls, value: str) -> str:
        return _username(value)


class UserRoleUpdate(BaseModel):
    role: str


class UserInfoUpdate(BaseModel):
    """编辑用户整抽屉提交：用户名/显示名/手机号/邮箱/部门/角色一次保存"""
    username: str = Field(min_length=2, max_length=50)
    name: str | None = Field(default=None, max_length=50)
    phone: str | None = Field(default=None, max_length=20)
    email: str | None = Field(default=None, max_length=100)
    department: str | None = Field(default=None, max_length=50)
    role: str


class UserPasswordReset(BaseModel):
    password: str


class ChangePasswordRequest(BaseModel):
    """用户自助改密：新密码 + 当前密码。强制改密（刚用初始密码登录，已验证身份）时不要当前密码，
    所以 schema 层只管可选，要不要由接口按账号状态定"""
    new_password: str
    current_password: str | None = None


class ChangePasswordOut(MessageOut):
    """自助改密：改完之前签发的令牌全部作废，这里带回一个新的"""
    token: str


class AvatarUpdate(BaseModel):
    """上传头像：前端 canvas 压缩后的 base64 data URL"""
    avatar: str = Field(..., description="data:image/(jpeg|png|webp);base64,xxx")


class OperationLogOut(ORMBase):
    id: int
    user_id: int | None = None
    username: str | None = None
    action: str
    target_type: str
    target_id: int | None = None
    target_name: str | None = None
    detail: str | None = None
    created_at: datetime | None = None


# ============ Project ============
class ProjectCreate(BaseModel):
    name: str
    description: str | None = None


class ProjectUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    # 移交归属：只有管理员能改（判断在路由）。和现在的归属相同则什么都不做
    owner_id: int | None = None


class ProjectReorderRequest(BaseModel):
    """批量重排序项目（拖拽排序）。排序项缺 id / sort_order 是 422——此前是裸 dict，取键时才炸，回 500"""
    items: list[ReorderItem]


class ProjectOut(ORMBase, AuditMixin):
    id: int
    name: str
    description: str | None = None
    sort_order: int = 0
    # 项目创建人：删除项目 / 环境、管理本项目的 API 密钥和执行记录，只有管理员或他能做
    owner_id: int | None = None
    # 归属人的显示名（fill_audit_names 填充）；界面「创建人」列 = owner 优先、created_by 兜底，
    # 与 can_manage_project 同口径——编辑里移交归属后列表立刻能对上
    owner_name: str | None = None
    updated_by: int | None = None
    updated_by_name: str | None = None


# ============ Environment ============
# ---- 环境配置的类型说明（R4：先只警告不拦截）----
# 五个 JSON 配置列照旧按 dict 原样存取（不转换、不强改值的类型）；这组 Spec 模型只在
# 保存时校验「认识的键的类型」，产出 config_warnings 随保存响应返回——类型不对的值
# 原样入库，由使用处兜底（test-db 会点名端口不是整数，执行时引擎各有兜底）。
# 约定：
# - extra="allow"：未认识的键不报错、原样保留（兼容存量数据）；但顶层未认识的键会进
#   警告——键名写错的值引擎根本不读，存进去是个安静的大坑
# - login_body / common_headers 的键由被测系统决定：不做未知键警告，值不校验
# - 标注 Secret() 的字段是凭证：核对账测试保证它们都命中 core/secret_fields 的
#   脱敏 / 加密键名规则（模型是声明的唯一来源，规则漏了测试会红）
class _EnvConfigSpec(BaseModel):
    model_config = ConfigDict(extra="allow")


class DbConfigSpec(_EnvConfigSpec):
    host: str | None = None
    port: int | None = None
    user: str | None = None
    password: Annotated[Any | None, Secret()] = None
    database: str | None = None


class LoginConfigSpec(_EnvConfigSpec):
    enabled: bool | None = None
    login_mode: str | None = None            # token（默认）/ session
    login_path: str | None = None
    login_body: dict[str, Any] | None = None  # 被测系统决定键名，不校验
    token_jsonpath: str | None = None
    auth_header_name: str | None = None
    auth_header_value_template: str | None = None
    token_share_mode: str | None = None      # shared（默认）/ isolated
    login_content_type: str | None = None    # json（默认）/ form
    login_check_jsonpath: str | None = None
    login_check_value: str | None = None
    captcha_url: str | None = None
    captcha_field: str | None = None
    captcha_retry: int | None = None
    auth_expire_codes: list[int | str] | None = None


class NotifyEmailSpec(_EnvConfigSpec):
    smtp_host: str | None = None
    smtp_port: int | None = None
    use_ssl: bool | None = None
    from_addr: str | None = None
    auth_code: Annotated[Any | None, Secret()] = None
    recipients: list[str] | None = None
    enable_on_success: bool | None = None
    enable_on_failure: bool | None = None


class NotifyConfigSpec(_EnvConfigSpec):
    wecom_webhook: Annotated[Any | None, Secret()] = None
    enable_on_success: bool | None = None
    enable_on_failure: bool | None = None
    email: NotifyEmailSpec | None = None


class CipherKeyPairSpec(_EnvConfigSpec):
    name: str | None = None
    public_key: str | None = None
    private_key: Annotated[Any | None, Secret()] = None


class CipherConfigSpec(_EnvConfigSpec):
    key_pairs: list[CipherKeyPairSpec] | None = None


class EnvironmentCreate(BaseModel):
    project_id: int
    name: str
    base_url: str
    db_config: dict[str, Any] = {}
    login_config: dict[str, Any] = {}
    notify_config: dict[str, Any] = {}
    common_headers: dict[str, Any] = {}
    cipher_config: dict[str, Any] | None = None
    success_codes: str = "200"
    timeout: int = 15
    node_retry_count: int = 0
    node_retry_interval: int = 1
    is_default: bool = False


class EnvironmentUpdate(BaseModel):
    name: str | None = None
    base_url: str | None = None
    db_config: dict[str, Any] | None = None
    login_config: dict[str, Any] | None = None
    notify_config: dict[str, Any] | None = None
    common_headers: dict[str, Any] | None = None
    cipher_config: dict[str, Any] | None = None
    success_codes: str | None = None
    timeout: int | None = None
    node_retry_count: int | None = None
    node_retry_interval: int | None = None
    is_default: bool | None = None


class EnvironmentReorderRequest(BaseModel):
    """批量重排序环境（拖拽排序）。排序项缺 id / sort_order 是 422——此前是裸 dict，取键时才炸，回 500"""
    items: list[ReorderItem]


class CipherTestRequest(BaseModel):
    """环境「测试加解密」：对已保存密钥对做配对校验 + 分段加解密往返自检。
    name 为空时取第一对（同 test-db/test-login 口径：只测已保存值）"""
    name: str = ""


class CallbackVerifyRequest(BaseModel):
    """回调验签工具：粘贴海关推送的完整回调报文，用环境密钥库中指定公钥验签。
    key_name 为空时取第一对"""
    key_name: str = ""
    payload: dict[str, Any]


# ---- 环境工具类端点的响应（结论 + 可选明细；失败时只回结论，路由用 exclude_unset 保持原键集）----
class EnvDbTestOut(BaseModel):
    """环境「测试数据库连接」：结论一句；test_result 仅成功时有值（SELECT 1 的行）"""
    model_config = ConfigDict(extra="allow")

    ok: bool
    message: str
    test_result: list[dict[str, Any]] | None = None


class EnvLoginTestOut(BaseModel):
    """环境「测试登录」：只回结论与 base_url，不回显被测系统的 token / Cookie 值（审计 SEC-13）"""
    model_config = ConfigDict(extra="allow")

    ok: bool
    message: str
    base_url: str | None = None


class EnvCipherTestOut(BaseModel):
    """环境「测试加解密」：自检结论；密钥位数 / 样本密文长度仅成功时有值"""
    model_config = ConfigDict(extra="allow")

    ok: bool
    message: str
    sample_cipher_len: int | None = None
    key_size: int | None = None


class EnvCallbackVerifyOut(BaseModel):
    """回调验签工具：验签结论 + 重建的待签原串（人工比对用）；items_json 仅成功时有值"""
    model_config = ConfigDict(extra="allow")

    passed: bool
    canonical_string: str
    reason: str
    items_json: str | None = None


class EnvironmentOut(ORMBase, AuditMixin):
    id: int
    project_id: int
    name: str
    base_url: str
    db_config: dict[str, Any] = {}
    login_config: dict[str, Any] = {}
    notify_config: dict[str, Any] = {}
    common_headers: dict[str, Any] = {}
    # 加密密钥库 {key_pairs:[{name,public_key,private_key}]}（接口级传输加解密用）
    cipher_config: dict[str, Any] | None = None
    success_codes: str = "200"
    timeout: int = 15
    # 历史环境迁移前列为 NULL，响应容忍 None（getattr 侧引擎有兜底）
    node_retry_count: int | None = 0
    node_retry_interval: int | None = 1
    is_default: bool = False
    sort_order: int = 0
    updated_by: int | None = None
    updated_by_name: str | None = None
    # 配置类型校验的警告（只警告不拦截，见 _EnvConfigSpec）：只在刚保存的那次响应里有值，
    # 列表 / 详情查询不重算，恒为空
    config_warnings: list[str] = []


# ============ ApiGroup ============
class ApiGroupCreate(BaseModel):
    project_id: int
    parent_id: int | None = None
    name: str = Field(max_length=100)       # 列宽；空白名称在验证器里拦
    sort_order: int = 0

    @field_validator("name")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("分组名称不能为空白")
        return text


class ApiGroupUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=100)
    parent_id: int | None = None
    sort_order: int | None = None

    @field_validator("name")
    @classmethod
    def _not_blank(cls, value: str | None) -> str | None:
        text = None if value is None else str(value).strip()
        if value is not None and not text:
            raise ValueError("分组名称不能为空白")
        return text


class ApiGroupOut(ORMBase):
    id: int
    project_id: int
    parent_id: int | None = None
    name: str
    sort_order: int = 0
    created_at: datetime | None = None


# ============ ApiField ============
class ApiFieldIn(BaseModel):
    """接口的一个请求字段。key / label / field_type 的列宽照着 api_fields 的列（200 / 100 / 20）：
    超了在这里就是 422（此前到 MySQL 严格模式下是 500）"""
    key: str = Field(max_length=200)
    label: str | None = Field(default=None, max_length=100)
    field_type: str = Field(default="string", max_length=20)
    required: bool = False
    default_value: str | None = None
    remark: str | None = None
    sort_order: int = 0


class ApiFieldOut(ORMBase):
    id: int
    api_id: int
    key: str
    label: str | None = None
    field_type: str = "string"
    required: bool = False
    default_value: str | None = None
    remark: str | None = None
    sort_order: int = 0


# ============ ApiDefinition ============
class ApiCreate(BaseModel):
    """新建接口。名称 / 编码 / 路径有列宽上限、不能空白（超了到 MySQL 严格模式下是 500）；
    方法统一存大写——导入的去重按方法比较，库里混着小写时同一个接口会被重复导入"""
    project_id: int
    group_id: int | None = None
    name: str = Field(max_length=100)
    code: str = Field(max_length=100)
    category: str | None = None
    method: str = "POST"
    path: str = Field(max_length=500)
    description: str | None = None
    request_template: Any = {}
    headers_template: dict[str, Any] = {}
    fields: list[ApiFieldIn] = []
    crypto_config: dict[str, Any] | None = None

    @field_validator("name", "code", "path")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        return _text(value)

    @field_validator("method")
    @classmethod
    def _upper(cls, value: str) -> str:
        return _text(value).upper()


class ApiUpdate(BaseModel):
    """更新接口：没带的字段不动。

    name / code / method / path 这几列不允许为空：显式传 null 或空白在这里就是 422。
    此前一路落到数据库的非空约束上，没被归类，回 500"""
    group_id: int | None = None
    name: str | None = Field(default=None, max_length=100)
    code: str | None = Field(default=None, max_length=100)
    category: str | None = None
    method: str | None = None
    path: str | None = Field(default=None, max_length=500)
    description: str | None = None
    request_template: Any | None = None
    headers_template: dict[str, Any] | None = None
    fields: list[ApiFieldIn] | None = None
    crypto_config: dict[str, Any] | None = None

    @field_validator("name", "code", "path")
    @classmethod
    def _not_blank(cls, value: str | None) -> str | None:
        return None if value is None else _text(value)

    @field_validator("method")
    @classmethod
    def _upper(cls, value: str | None) -> str | None:
        return None if value is None else _text(value).upper()

    @model_validator(mode="after")
    def _required_columns_cannot_be_null(self) -> "ApiUpdate":
        for column in ("name", "code", "method", "path"):
            if column in self.model_fields_set and getattr(self, column) is None:
                raise ValueError(f"{column} 不能为空")
        return self


class ApiBatchMove(BaseModel):
    """批量移动接口到指定分组（group_id 为 null 表示移到未分组）"""
    api_ids: list[int]
    group_id: int | None = None


class ApiReorderRequest(BaseModel):
    """批量重排序接口（组内拖拽排序）"""
    items: list[ReorderItem]


class CaseReorderRequest(BaseModel):
    """批量重排序用例（组内拖拽排序）"""
    items: list[ReorderItem]


class ApiImportRequest(BaseModel):
    """Swagger/OpenAPI 接口导入请求"""
    project_id: int
    group_id: int | None = None
    spec: dict[str, Any]  # 完整的 Swagger/OpenAPI JSON


class ApiImportFieldsRequest(BaseModel):
    """用 Swagger 覆盖指定接口的字段：只解析返回字段列表，不落库。
    前端拿到字段后展示新旧对比，用户确认后再调 PUT /apis/{id} 覆盖。"""
    method: str  # 目标接口方法（GET/POST/...），用于定位 spec 中对应 operation
    path: str  # 目标接口路径，用于定位 spec 中对应 operation
    spec: dict[str, Any]  # 完整的 Swagger/OpenAPI JSON


class ApiImportFieldsResponse(BaseModel):
    """Swagger 解析后的字段列表 + 操作定位信息"""
    matched: bool  # spec 中是否找到 method+path 对应的 operation
    method: str
    path: str
    operation_summary: str | None = None  # operation 的 summary/operationId，便于确认匹配
    fields: list[ApiFieldIn] = []


class HarPreviewField(BaseModel):
    """HAR 预览中的单个字段"""
    key: str
    field_type: str = "string"
    default_value: str = ""
    in_: str = Field("body", alias="in")  # query/body
    required: bool = False
    model_config = ConfigDict(populate_by_name=True)


class HarPreviewItem(BaseModel):
    """HAR 解析后的单个接口预览"""
    method: str
    path: str
    url: str
    name: str
    field_count: int
    fields: list[dict[str, Any]] = []  # 原始字段 dict（前端展示用）
    is_array_body: bool = False
    content_type: str = ""


class HarPreviewResponse(BaseModel):
    """HAR 文件解析预览响应"""
    total: int  # 解析出的接口总数
    previews: list[HarPreviewItem] = []


class ImportPreviewFieldIn(BaseModel):
    """导入预览项里的一个字段（与 HAR 预览的结构一致）"""
    model_config = ConfigDict(populate_by_name=True)

    key: str
    field_type: str = "string"
    default_value: Any = ""
    in_: str = Field(default="body", alias="in")     # in 是关键字：字段名换一个，进出都用别名
    required: bool = False


class ImportPreviewIn(BaseModel):
    """导入的预览项（与 HAR 预览的结构一致）。method / path、字段的 key 必须有：
    此前类型是裸 dict，缺了一项到解析时才炸，回 500"""
    method: str
    path: str
    name: str | None = None
    fields: list[ImportPreviewFieldIn] = []
    is_array_body: bool = False
    content_type: str = ""


class HarImportRequest(BaseModel):
    """HAR 导入请求：用户勾选的接口列表"""
    project_id: int
    group_id: int | None = None
    previews: list[ImportPreviewIn]  # 用户勾选的预览项（含 method/path/name/fields/is_array_body）


class CurlPreviewRequest(BaseModel):
    """cURL 命令预览请求：粘贴一条或多条 cURL 命令文本"""
    text: str  # cURL 命令文本（多条以空行分隔）


class CurlPreviewResponse(BaseModel):
    """cURL 解析预览响应"""
    total: int  # 成功解析的接口总数
    previews: list[HarPreviewItem] = []  # 复用 HAR 预览结构
    errors: list[str] = []  # 解析失败的命令及原因


class CurlImportRequest(BaseModel):
    """cURL 导入请求：用户勾选的接口列表"""
    project_id: int
    group_id: int | None = None
    previews: list[ImportPreviewIn]  # 用户勾选的预览项（结构与 HAR 一致）


class ApiDebugRequest(BaseModel):
    """单接口调试请求：指定环境执行一次接口，返回请求/响应详情"""
    env_id: int
    body_override: dict[str, Any] | None = None  # 覆盖字段默认值；为空则用 fields 组装


class ApiOut(ORMBase):
    id: int
    project_id: int
    group_id: int | None = None
    name: str
    code: str
    category: str | None = None
    method: str
    path: str
    description: str | None = None
    sort_order: int = 0  # 组内排序（拖拽手序）；前端分组表按此稳定排序
    request_template: Any = {}
    headers_template: dict[str, Any] = {}
    fields: list[ApiFieldOut] = []
    # 接口级加密配置 {request:{enabled,key,wrapper_field,segment_size},
    # response:{enabled,key,mode(body|field),field}}（requestCipher 协议）
    crypto_config: dict[str, Any] | None = None
    created_at: datetime | None = None
    created_by: int | None = None
    updated_by: int | None = None
    created_by_name: str | None = None
    updated_by_name: str | None = None


# ---- 接口导入 / 调试 / 契约同步的响应（原裸 dict 出参定型；明细形状由数据决定，一律 extra=allow）----
class ApiImportItemOut(BaseModel):
    """导入结果里的单个接口：id / 名称 / 方法 / 路径 / 字段数"""
    model_config = ConfigDict(extra="allow")

    id: int
    name: str
    method: str
    path: str
    fields: int


class ApiImportResultOut(BaseModel):
    """Swagger / HAR / cURL 三路导入的共同结果：消息 + 导入明细 + 跳过原因"""
    model_config = ConfigDict(extra="allow")

    message: str
    imported: list[ApiImportItemOut] = []
    skipped: list[str] = []


class ApiContractImpactItemOut(BaseModel):
    """契约变更影响面条目：一个（数据集, 节点）引用点及其出入；节点绑定了契约模板时带模板名"""
    model_config = ConfigDict(extra="allow")

    dataset_id: int
    dataset_name: str
    case_id: int
    case_name: str
    node_id: str
    node_label: str
    gaps: dict[str, Any] = {}


class ApiContractSyncStatsOut(BaseModel):
    """契约同步总计：落库节点数与补 / 清 / 跳过的参数条数"""
    nodes: int = 0
    added: int = 0
    removed: int = 0
    skipped_dynamic: int = 0


class ApiContractSyncDetailOut(BaseModel):
    """契约同步逐数据集明细（实际无变化的数据集不落库不计数，不在列表里）"""
    model_config = ConfigDict(extra="allow")

    dataset_id: int
    dataset_name: str
    node_id: str
    added: int = 0
    removed: int = 0
    skipped_dynamic: int = 0


class ApiContractSyncOut(BaseModel):
    """契约同步结果：总计 + 逐数据集明细"""
    total: ApiContractSyncStatsOut
    details: list[ApiContractSyncDetailOut] = []


class ApiDebugOut(BaseModel):
    """单接口调试：请求 / 响应详情快照（请求体、响应体的形状由被测系统决定）"""
    model_config = ConfigDict(extra="allow")

    api_id: int
    api_name: str
    method: str
    path: str
    request_headers: dict[str, Any] = {}
    request_body: Any = None
    response_status: int
    response_body: Any = None
    response_time_ms: int
    started_at: str
    ok: bool
    login_failed: bool = False
    error: str | None = None
    cipher: dict[str, Any] | None = None


# ============ CaseGroup ============
class CaseGroupCreate(BaseModel):
    project_id: int
    parent_id: int | None = None
    name: str
    sort_order: int = 0


class CaseGroupUpdate(BaseModel):
    name: str | None = None
    parent_id: int | None = None
    sort_order: int | None = None


class CaseGroupOut(ORMBase):
    id: int
    project_id: int
    parent_id: int | None = None
    name: str
    sort_order: int = 0
    created_at: datetime | None = None


# ============ CaseNodeConfig ============
# 入参配置（params/前置动作）已收敛到数据集行（2026-09-30 定案），
# 节点配置只承载结构层：接口绑定 / 后置提取 / 断言 / 等待
class NodeConfigIn(BaseModel):
    node_id: str
    api_id: int | None = None
    post_extract: list[dict[str, Any]] = []
    assertions: list[dict[str, Any]] = []
    wait_after_ms: int = 0
    contract_template_id: int | None = None  # 契约模板绑定；null = 隐式全量字段
    env_id: int | None = None  # 节点级环境绑定（跨系统编排）；null = 沿用用例环境


class NodeConfigOut(ORMBase):
    id: int
    case_id: int
    node_id: str
    api_id: int | None = None
    post_extract: list[dict[str, Any]] = []
    assertions: list[dict[str, Any]] = []
    wait_after_ms: int = 0
    contract_template_id: int | None = None
    env_id: int | None = None  # 节点级环境绑定（跨系统编排）；null = 沿用用例环境


# ============ ApiContractTemplate ============
# 接口契约模板：字段 key 清单的命名视图（api_fields 仍是唯一字段权威）。
# 节点绑定后契约校验（missing/extra）按模板 key 集判，适配 check/submit
# 等同接口不同入参形态的场景；未绑定节点不受影响（隐式全量）。
class ApiContractTemplateIn(BaseModel):
    name: str
    field_keys: list[str]


class NodeTemplateBindIn(BaseModel):
    """节点契约模板绑定：template_id=null 解绑（退回隐式全量字段）。"""
    template_id: int | None = None


class ApiContractTemplateOut(ORMBase):
    id: int
    api_id: int | None = None
    name: str
    field_keys: list[str] = []
    created_at: Any = None


# ============ TestCase ============
class TestCaseCreate(BaseModel):
    project_id: int
    group_id: int | None = None
    name: str
    description: str | None = None
    env_id: int | None = None  # 绑定的执行环境（严格绑定；必填由路由校验）
    dag_config: dict[str, Any]
    node_configs: list[NodeConfigIn] = []


class TestCaseUpdate(BaseModel):
    group_id: int | None = None
    name: str | None = None
    description: str | None = None
    env_id: int | None = None  # 绑定的执行环境；显式传 null 解绑
    dag_config: dict[str, Any] | None = None
    node_configs: list[NodeConfigIn] | None = None


class DatasetBindingIn(BaseModel):
    """用例绑定数据集（多选整体替换；空列表 = 全部解绑，2026-11-12 B3 定案）"""
    dataset_ids: list[int] = []


class ProjectEnvBindingOut(BaseModel):
    """跨系统用例的项目环境绑定（详情页回填：设计器提示各项目生效环境用）"""
    project_id: int
    env_id: int


class TestCaseOut(ORMBase):
    id: int
    project_id: int
    group_id: int | None = None
    name: str
    description: str | None = None
    env_id: int | None = None  # 绑定的执行环境（严格绑定）；非原生项目视角=该项目生效环境（绑定/默认）
    env_name: str | None = None  # 绑定环境名（冗余展示）
    env_source: str | None = None  # 非原生项目视角生效环境来源："binding"=显式绑定 / "default"=项目默认 / None=原生视角
    sort_order: int = 0  # 组内排序（拖拽手序）
    dag_config: dict[str, Any]
    node_configs: list[NodeConfigOut] = []
    bound_dataset_ids: list[int] = []  # 绑定的数据集（多选 bound 标志；执行 = 全部各展开一次）
    involved_project_ids: list[int] = []  # 派生归属：原生项目 ∪ 节点引用接口的项目（跨系统用例>1）
    project_env_bindings: list[ProjectEnvBindingOut] = []  # 跨系统用例的各项目环境绑定（详情回填）
    last_exec_at: datetime | None = None  # 最近一次执行开始时间（终结回写；NULL=从未执行）
    last_exec_status: str | None = None   # 最近一次执行终态：success/failed/terminated/interrupted
    created_at: datetime | None = None
    updated_at: datetime | None = None
    created_by: int | None = None
    updated_by: int | None = None
    created_by_name: str | None = None
    updated_by_name: str | None = None


class CaseBatchMove(BaseModel):
    """批量移动用例到指定分组（group_id 为 null 表示移到未分组）。

    project_id：发起移动的项目视角。跨系统用例（原生项目 ≠ project_id）不写
    group_id 列，改写 (case_id, project_id) 分组覆写——两项目分组互不连坐；
    原生项目成员照旧更新 group_id。缺省 = 全部按原生语义（兼容旧调用）。"""
    case_ids: list[int]
    group_id: int | None = None
    project_id: int | None = None


class CaseProjectEnvIn(BaseModel):
    """设置跨系统用例在指定项目视角的执行环境（2026-11-13）。

    env_id 为 null = 清除绑定回退该项目默认环境；project_id 须为该用例派生
    归属的非原生项目，env 须属于该项目。生效范围：仅该用例内属于该项目的
    节点（节点显式绑定的环境不受影响）。"""
    project_id: int
    env_id: int | None = None


class CaseCombineRequest(BaseModel):
    """多用例组合（拼接成新用例），case_ids 顺序即拼接顺序"""
    case_ids: list[int]
    name: str
    group_id: int | None = None


class CaseSplitRequest(BaseModel):
    """用例拆分：抽离 node_ids 到新用例（scan-split 阶段只需 node_ids，执行阶段才要新用例名）"""
    node_ids: list[str]
    new_name: str | None = None
    new_group_id: int | None = None


class CaseImportRequest(BaseModel):
    """用例导入（导出 v2 迁移包）：payload 为导出 JSON 解析后的完整对象"""
    payload: dict[str, Any]
    project_id: int
    group_id: int | None = None  # 导入用例统一分组（None=未分组）
    env_id: int | None = None    # 统一环境绑定（None=不绑定，执行前需在编辑页配置）
    dry_run: bool = False        # 预演：只统计将创建/复用资产，不落库


class CaseImportResultOut(BaseModel):
    """用例导入结果：dry_run 预演与整批重建是两种形状（其余键随 extra 原样带出）"""
    model_config = ConfigDict(extra="allow")

    dry_run: bool
    case_count: int
    warnings: list[str] = []


class CaseSplitRefOut(BaseModel):
    """拆分跨界引用：变量（产出节点）+ 引用方节点"""
    model_config = ConfigDict(extra="allow")

    var: str
    providers: list[str] = []
    consumer: str


class CaseScanSplitOut(BaseModel):
    """拆分前置扫描：抽离节点后的跨界引用清单（确认弹窗数据源）"""
    model_config = ConfigDict(extra="allow")

    node_ids: list[str]
    outgoing_count: int
    incoming_count: int
    outgoing: list[CaseSplitRefOut] = []
    incoming: list[CaseSplitRefOut] = []


class CaseSplitOut(BaseModel):
    """执行拆分：新用例与收缩后的原用例"""
    message: str
    new_case: TestCaseOut
    origin_case: TestCaseOut


# ============ ProjectVersion 项目版本快照 ============
class ProjectVersionCreate(BaseModel):
    """手动创建版本快照"""
    name: str
    description: str | None = None


class ProjectVersionOut(ORMBase):
    """项目版本输出（列表/详情通用，列表时 snapshot 可选省略）"""
    id: int
    project_id: int
    version_no: int
    name: str
    description: str | None = None
    snapshot: dict[str, Any] | None = None
    created_by: int | None = None
    created_by_name: str | None = None
    created_at: datetime | None = None


class ProjectVersionSummaryOut(BaseModel):
    """版本列表项：不含 snapshot 大字段（列表接口刻意不返回整个快照）"""
    id: int
    project_id: int
    version_no: int
    name: str
    description: str | None = None
    created_by: int | None = None
    created_by_name: str | None = None
    created_at: datetime | None = None


class ProjectVersionDiff(BaseModel):
    """两个项目版本对比结果：各类资源的 added/removed/modified"""
    base: ProjectVersionOut
    target: ProjectVersionOut
    diff: dict[str, Any]


# ============ Execution ============
class ExecutionCreate(BaseModel):
    case_id: int
    env_id: int | None = None  # 已废止：环境为用例属性（case.env_id），此处兼容旧客户端忽略
    dataset_id: int | None = None  # 执行时临时换数据集（不改用例绑定；单套语义，执行一次）
    # 并发执行数：1=逐个串行（一个结束再下一个，避免并发问题），默认 4
    concurrency: int = 4


class StepReplayRequest(BaseModel):
    """报告页节点重放：body_override 为编辑后的请求体（null=用原快照请求体）"""
    body_override: Any = None


class StepReplayOut(BaseModel):
    """报告页节点重放：重发一次的结论与快照；assertions / extracted / cipher 仅真正发过请求时有值
    （登录失败提前返回时只有结论六键，路由用 exclude_unset 保持原键集）"""
    model_config = ConfigDict(extra="allow")

    status_code: int
    response_body: Any = None
    error: str | None = None
    elapsed_ms: int
    request_body: Any = None
    passed: bool
    assertions: list[dict[str, Any]] | None = None
    extracted: dict[str, Any] | None = None
    cipher: dict[str, Any] | None = None


class BatchExecutionCreate(BaseModel):
    """批量执行：多个用例并行执行，并发数可配（1=串行，一个结束再下一个）"""
    case_ids: list[int]
    env_id: int | None = None  # 已废止：环境为用例属性（case.env_id），此处兼容旧客户端忽略
    # 每个用例的执行次数（与 case_ids 一一对应，缺省全部为 1）；如 A 跑 3 次、B 跑 1 次
    counts: list[int] | None = None
    # 并发执行数：1=逐个串行（避免并发问题）；>1 按需并行，默认 4
    concurrency: int = 4


class AssertionRecordOut(ORMBase):
    id: int
    step_id: int
    rule_type: str
    rule_config: dict[str, Any] | None = None
    result: bool | None = None
    actual_value: str | None = None
    expected_value: str | None = None
    message: str | None = None


class StepRecordOut(ORMBase):
    id: int
    execution_id: int
    node_id: str | None = None
    api_name: str | None = None
    api_path: str | None = None
    api_method: str | None = None
    request_headers: dict[str, Any] | None = None
    request_body: Any | None = None  # 兼容数组请求体 [{...}]
    response_status: int | None = None
    response_body: Any | None = None
    response_time_ms: int | None = None
    retry_count: int | None = None  # 失败自动重试实际次数（0/空=未重试）
    # 重试途中被顶替的失败尝试快照（重试成功后首次失败原因只在此；最终失败仍在主行）
    retry_history: list[dict[str, Any]] | None = None
    # 加密传输密文快照 {request,response}（整体 Base64；明文在 request_body/response_body）
    cipher_snapshot: dict[str, Any] | None = None
    resumed: bool = False  # 断点续跑段产出的步骤（顶替旧失败记录）
    replay_passed_at: datetime | None = None  # 重放验证通过时间（「已重放通过」徽标）
    started_at: datetime | None = None
    ended_at: datetime | None = None
    status: str | None = None
    pre_process: list[dict[str, Any]] | None = None  # 前置处理快照（历史遗留：仅老报告回显，新步骤恒 null）
    post_extract: list[dict[str, Any]] | None = None  # 后置提取规则快照
    extracted_vars: dict[str, Any] | None = None  # 后置提取实际结果
    assertions: list[AssertionRecordOut] = []


class ExecutionRecordOut(ORMBase):
    id: int
    case_id: int
    env_id: int | None = None
    case_name: str | None = None
    env_name: str | None = None
    project_id: int | None = None
    project_name: str | None = None
    status: str
    trigger_type: str = "manual"
    started_at: datetime | None = None
    ended_at: datetime | None = None
    summary: dict[str, Any] = {}
    dataset_id: int | None = None
    dataset_row: dict[str, Any] | None = None  # 数据驱动行快照 {row_index, data, label}
    plan_id: int | None = None  # 方案来源：非空=方案（一键/定时/方案成员）触发；方案可删，plan_name 尽力回查
    plan_name: str | None = None
    steps: list[StepRecordOut] = []
    created_by: int | None = None
    created_by_name: str | None = None


class ExecutionListOut(BaseModel):
    """执行记录分页信封：items 当前页数据 + total 过滤后总数（el-pagination 计算 total 用）"""
    items: list[ExecutionRecordOut]
    total: int


class ExecutionStatsOut(BaseModel):
    """近 N 天执行统计（工作台）：全量聚合口径，不受列表截断影响"""
    count: int
    passed: int
    rate: int | None = None  # 通过率（%）；无执行记录时为 null
    days: int


class ReportBatchExportIn(BaseModel):
    """批量导出报告入参：ids 勾选的执行记录；fields 要素自选（空=全量：请求/响应/断言/提取）"""
    ids: list[int]
    fields: list[str] | None = None


class HomeRecentExecOut(BaseModel):
    """工作台最近执行条目（轻量：列表页只用的字段，不带请求快照等重列）"""
    id: int
    case_id: int
    case_name: str | None = None
    env_id: int | None = None
    env_name: str | None = None
    status: str
    summary: dict[str, Any] | None = None
    started_at: datetime | None = None


class HomeRecentCaseOut(BaseModel):
    """快速执行候选：最近执行过的用例（按最近一次执行倒序去重）"""
    id: int
    name: str


class HomeSummaryOut(BaseModel):
    """工作台聚合（一次请求喂饱首页，替代 4 个重列表接口的全量拉取）"""
    api_count: int
    case_count: int
    stats: ExecutionStatsOut
    recent_execs: list[HomeRecentExecOut] = []
    recent_cases: list[HomeRecentCaseOut] = []


# ============ TestSchedule 定时任务 ============
class TestScheduleCreate(BaseModel):
    case_id: int
    env_id: int | None = None  # 已废止：环境为用例属性（case.env_id），兼容旧客户端忽略
    schedule_type: Literal["interval", "daily"]  # interval 固定间隔 / daily 每日定时
    interval_minutes: int | None = None
    daily_time: str | None = None  # HH:MM
    enabled: bool = True


class TestScheduleUpdate(BaseModel):
    env_id: int | None = None  # 已废止：环境为用例属性，忽略
    schedule_type: Literal["interval", "daily"] | None = None
    interval_minutes: int | None = None
    daily_time: str | None = None
    enabled: bool | None = None


class TestScheduleOut(ORMBase):
    id: int
    case_id: int
    env_id: int | None = None  # 快照保留（实际执行环境以 case.env_id 为准）
    case_name: str | None = None
    env_name: str | None = None
    schedule_type: str
    interval_minutes: int | None = None
    daily_time: str | None = None
    enabled: bool
    last_run_at: datetime | None = None
    next_run_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    created_by: int | None = None
    created_by_name: str | None = None
    updated_by: int | None = None
    updated_by_name: str | None = None


# ============ FieldDictionary 字段字典 ============
class _KeyAndLabel(BaseModel):
    """字段名与中文含义的规矩（新增、批量导入、更新共用）。首尾空白去掉——「 order_id 」和
    「order_id」是同一个字段；空白的不收（此前照收，字典里多出一条永远匹配不上字段的条目）。
    列宽（200 / 100）按去掉空白之后的长度算，超了是 422（此前到 MySQL 严格模式下是 500）"""

    value_map: dict[str, str] | None = None
    """值映射（中文→编码，translate 来源查表用）：键值首尾空白去掉，空映射归 None"""

    @field_validator("key", "label", mode="before", check_fields=False)
    @classmethod
    def _trim(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value

    @field_validator("value_map", mode="before", check_fields=False)
    @classmethod
    def _clean_value_map(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        out = {str(k).strip(): str(v).strip() for k, v in value.items()
               if str(k).strip() and str(v).strip()}
        return out or None

    @field_validator("key", "label", check_fields=False)
    @classmethod
    def _not_blank(cls, value: str | None) -> str | None:
        return None if value is None else _text(value)


class FieldDictItemIn(_KeyAndLabel):
    """批量导入单行：key=label"""
    key: str = Field(max_length=200)
    label: str = Field(max_length=100)


class FieldDictionaryCreate(_KeyAndLabel):
    """新增一条"""
    project_id: int
    key: str = Field(max_length=200)
    label: str = Field(max_length=100)


class FieldDictionaryUpdate(_KeyAndLabel):
    """更新一条：带的字段才改。key / label 显式传 null 是 422——此前一路落到数据库的非空约束上"""
    key: str | None = Field(default=None, max_length=200)
    label: str | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def _required_columns_cannot_be_null(self) -> "FieldDictionaryUpdate":
        for column in ("key", "label"):
            if column in self.model_fields_set and getattr(self, column) is None:
                raise ValueError(f"{column} 不能为空")
        return self


class FieldDictionaryBatchIn(BaseModel):
    """批量导入：覆盖式写入（同 key 更新 label；一批里同一个 key 出现多次按后者为准）"""
    project_id: int
    items: list[FieldDictItemIn]


class FieldDictionaryOut(ORMBase, AuditMixin):
    id: int
    project_id: int
    key: str
    label: str
    value_map: dict[str, str] | None = None
    updated_at: datetime | None = None
    updated_by: int | None = None
    updated_by_name: str | None = None


# ============ FileCategory 文件分类 ============
class FileCategoryCreate(BaseModel):
    project_id: int
    parent_id: int | None = None
    name: str
    sort_order: int = 0


class FileCategoryUpdate(BaseModel):
    name: str | None = None
    parent_id: int | None = None
    sort_order: int | None = None


class FileCategoryOut(ORMBase, AuditMixin):
    id: int
    project_id: int
    parent_id: int | None = None
    name: str
    sort_order: int = 0


# ============ TestFile 测试文件 ============
class FileUpdateRequest(BaseModel):
    """重命名 / 改分类"""
    name: str | None = None
    category_id: int | None = None


class FileOut(ORMBase, AuditMixin):
    id: int
    project_id: int
    category_id: int | None = None
    name: str
    original_name: str
    content_type: str = "application/octet-stream"
    size: int = 0
    sha256: str
    storage_path: str
    ref_count: int = 1
    updated_at: datetime | None = None
    updated_by: int | None = None
    updated_by_name: str | None = None


# ============ 文件中心：批量删除 ============
class FileBatchDeleteRequest(BaseModel):
    """批量删除条件（AND 组合；至少传一个条件，dry_run=True 仅统计预览）"""
    project_id: int
    ids: list[int] | None = None
    category_id: int | None = None
    name_contains: str | None = None
    content_type_prefix: str | None = None
    created_by: int | None = None
    created_after: datetime | None = None
    created_before: datetime | None = None
    dry_run: bool = True


class FileBatchDeleteOut(BaseModel):
    """批量删除结果：dry_run=True 回命中数与样例；执行删除回三个计数（两种形状键不重叠，
    路由用 exclude_unset 保持各自原键集）。physical_removed 是真正删掉的物理文件个数"""
    model_config = ConfigDict(extra="allow")

    dry_run: bool
    count: int | None = None
    sample: list[dict[str, Any]] | None = None
    deleted: int | None = None
    decremented: int | None = None
    physical_removed: int | None = None


# ============ DataSet 数据集（行数据承载各节点入参配置，单套语义） ============
class DataSetCreate(BaseModel):
    project_id: int
    case_id: int  # 归属用例（1:N 隔离）
    name: str
    description: str | None = None


class DataSetUpdate(BaseModel):
    name: str | None = None
    description: str | None = None


# 数据集行内单节点入参配置保存（整体替换该节点的 params）
class DataSetNodeConfigSave(BaseModel):
    node_id: str
    params: dict[str, Any] = {}       # {"body": {路径: spec}, "headers": {头名: spec}}


class DataSetExcelExportIn(BaseModel):
    """Excel 导出自选清单：selected = {"节点ID": [字段路径, ...]}；缺省 = 全部常量字段"""
    selected: dict[str, list[str]] | None = None


class DataSetRowOut(ORMBase):
    id: int
    dataset_id: int
    row_index: int
    data: dict[str, Any] = {}


# 数据集参数视图：按用例 DAG 节点组织（节点 tab 数据源）。
# fields 为该节点接口的字段定义（入参路径下拉）；productions 为该节点静态产出
# （参数路径 ∪ 末段别名 ∪ 提取名，前端引用下拉数据源）；edges 供前端算上游。
class DatasetNodeView(BaseModel):
    node_id: str
    label: str = ""
    api_id: int | None = None
    api_name: str = ""
    fields: list[dict[str, Any]] = []
    params: dict[str, Any] = {}
    productions: list[str] = []
    contract_template_id: int | None = None
    contract_template_name: str | None = None


class DatasetParamsViewOut(BaseModel):
    dataset_id: int
    case_id: int
    nodes: list[DatasetNodeView] = []
    edges: list[dict[str, Any]] = []
    orphan_node_ids: list[str] = []  # 行内已配置但画布已删的节点（提示清理）


class DataSetOut(ORMBase, AuditMixin):
    id: int
    project_id: int
    case_id: int
    name: str
    description: str | None = None
    bound: bool = False  # 绑定标志：被归属用例选中执行（多选）
    rows: list[DataSetRowOut] = []  # 单套语义：存储上恒为一行（数据值集）
    updated_at: datetime | None = None
    updated_by: int | None = None
    updated_by_name: str | None = None


# ============ 轻量契约（原裸 dict 出参） ============
class SimpleUserOut(BaseModel):
    """筛选下拉用轻量用户：仅 id 与显示名"""
    id: int
    name: str


class AvatarOut(BaseModel):
    """按用户 ID 查头像的响应"""
    avatar: str | None = None
    name: str


# ============ ExecutionPlan 执行方案（并行组合；成员多选数据集 × run_count） ============
class PlanItemIn(BaseModel):
    """方案成员提交：dataset_ids 须属于该成员用例（服务层校验）；
    空 = 用例自身绑定（bound 数据集）；记录数 = 数据集数 × run_count"""
    case_id: int
    dataset_ids: list[int] | None = None
    run_count: int = 1
    sort_order: int = 0


class PlanItemsReplaceIn(BaseModel):
    items: list[PlanItemIn]


class PlanItemOut(BaseModel):
    id: int
    case_id: int
    dataset_ids: list[int] | None = None
    run_count: int
    sort_order: int
    # 展示回填（详情接口填充）
    case_name: str | None = None
    dataset_names: list[str] | None = None  # 与 dataset_ids 对位（悬空位为 None）
    case_dataset_ids: list[int] = []  # 用例自身绑定（dataset_ids 空时实际生效者，前端标记用）
    case_missing: bool = False      # 防御标记（DB 级联删除正常时不出现）
    dataset_missing: bool = False   # 换绑数据集已删：标红交前端，执行预检会精确报错


class ExecutionPlanCreate(BaseModel):
    project_id: int | None = None
    name: str
    description: str | None = None
    concurrency: int = 4


class ExecutionPlanUpdate(BaseModel):
    """局部更新；schedule_off=True 显式清除定时（schedule_type=None 表示「未提供」无法区分清除）"""
    name: str | None = None
    description: str | None = None
    concurrency: int | None = None
    enabled: bool | None = None
    schedule_type: Literal["interval", "daily"] | None = None
    schedule_interval_minutes: int | None = None
    schedule_daily_time: str | None = None
    schedule_enabled: bool | None = None
    schedule_off: bool = False


class ExecutionPlanOut(ORMBase):
    id: int
    project_id: int | None = None
    name: str
    description: str | None = None
    concurrency: int
    enabled: bool
    schedule_type: str | None = None
    schedule_interval_minutes: int | None = None
    schedule_daily_time: str | None = None
    schedule_enabled: bool
    last_run_at: datetime | None = None
    next_run_at: datetime | None = None
    item_count: int = 0  # 列表聚合填充
    env_names: list[str] = []  # 成员用例绑定环境的去重名称（列表聚合填充）
    created_at: datetime | None = None
    updated_at: datetime | None = None
    created_by: int | None = None
    created_by_name: str | None = None
    updated_by: int | None = None
    updated_by_name: str | None = None


class ExecutionPlanDetailOut(ExecutionPlanOut):
    items: list[PlanItemOut] = []


# ============ API 密钥（外部触发） ============
class ApiKeyCreate(BaseModel):
    """创建密钥请求：用途名 + 归属项目"""
    project_id: int
    name: str = Field(min_length=1, max_length=100, description="用途名，如 jenkins-nightly")


class ApiKeyOut(ORMBase):
    """密钥列表项：只有前缀可辨识，明文/哈希均不回显"""
    id: int
    project_id: int
    name: str
    key_prefix: str
    last_used_at: datetime | None = None
    created_at: datetime | None = None
    created_by: int | None = None
    created_by_name: str | None = None


class ApiKeyCreatedOut(ApiKeyOut):
    """创建响应：附明文 api_key——仅此一次返回，关闭弹窗后不可再查"""
    api_key: str


# ============ Health 健康检查 ============
class HealthOut(BaseModel):
    """GET /api/health：状态与计数（免登录接口，只放状态和数字，不放表名列名）。
    executor / pool / schema 的键随执行主管实现与结构对账产出，模型随 extra 容纳。
    响应键 schema_ 用别名 schema：路由直接返回 JSONResponse，模型只作 OpenAPI 文档"""
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    status: str
    version: str
    db: str
    scheduler: str
    executor: dict[str, Any] = {}
    pool: dict[str, Any] = {}
    schema_: dict[str, Any] = Field(default={}, alias="schema")
