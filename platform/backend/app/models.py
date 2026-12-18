"""
数据库模型定义。

核心实体：
- Project          项目
- Environment      环境（base_url / db_config / 登录配置 / 通知配置 / 变量）
- ApiGroup         接口分组
- ApiDefinition    接口定义（method / path / 请求模板）
- ApiField         接口请求字段（字段级配置，支持嵌套路径）
- CaseGroup        用例分组
- TestCase         测试用例（DAG 配置）
- CaseNodeConfig   DAG 节点配置（前置处理 / 后置提取 / 断言）
- ExecutionRecord  执行记录
- StepRecord       步骤记录（每个接口调用一条）
- AssertionRecord  断言记录
"""
from datetime import datetime
from typing import Any, ClassVar

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from .core.encrypted_json import EncryptedJSON
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base


class User(Base):
    """用户表：账号密码登录 + 角色控制"""
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, comment="主键ID")
    username: Mapped[str] = mapped_column(String(50), nullable=False, unique=True, index=True, comment="登录用户名")
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False, comment="密码哈希：pbkdf2_hmac(sha256) + salt")
    name: Mapped[str | None] = mapped_column(String(50), comment="显示名")
    role: Mapped[str] = mapped_column(String(20), default="member", comment="角色：admin 管理员 / member 普通成员")
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.now, comment="创建时间")
    # 审计字段：谁创建/更新了该用户（自引用外键，记录操作人）
    created_by: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="创建人 user_id")
    updated_by: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="更新人 user_id")
    # 旧版登录锁定留下的两列（账号级硬锁定，已停用；限速按来源地址数，在 core/login_throttle.py）。
    # 不再读写，暂留：删列要单独一次发版（这一版上线时旧代码还在读整行）
    failed_count: Mapped[int] = mapped_column(Integer, default=0, comment="连续登录失败次数，成功登录后重置")
    locked_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="锁定截止时间，NULL 表示未锁定")
    # 首次登录强制改密：默认 admin 创建时为 True，改密成功后置 False
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False, comment="是否需要强制修改密码：True 时登录后强制跳转改密页")
    # 令牌版本：改密码 / 重置密码 / 改角色时加一，此前签发的登录令牌全部作废（令牌里带着签发时的版本）
    token_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"),
                                               comment="令牌版本：改密码 / 重置密码 / 改角色时加一，此前签发的令牌全部作废")
    # 用户头像：前端 canvas 压缩后的 base64 data URL（约 10-50KB），NULL 表示未上传
    avatar: Mapped[str | None] = mapped_column(Text, nullable=True, comment="头像 base64 data URL，前端压缩后上传")
    # 联系方式：可选填写，填写时全局唯一（多个用户不能共用同一手机号/邮箱）
    phone: Mapped[str | None] = mapped_column(String(20), nullable=True, unique=True, comment="手机号，可选，填写时全局唯一")
    email: Mapped[str | None] = mapped_column(String(100), nullable=True, unique=True, comment="邮箱，可选，填写时全局唯一")
    # 部门：自由文本，可选，用于列表展示与筛选（不建独立部门表，降低维护成本）
    department: Mapped[str | None] = mapped_column(String(50), nullable=True, comment="部门，可选，自由文本")

    @property
    def has_avatar(self) -> bool:
        """是否已设置头像（供 UserOut 输出，避免返回 base64 大字段）"""
        return bool(self.avatar)


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, comment="主键ID")
    name: Mapped[str] = mapped_column(String(100), nullable=False, comment="项目名称")
    description: Mapped[str | None] = mapped_column(Text, comment="项目描述")
    sort_order: Mapped[int] = mapped_column(Integer, default=0, comment="排序序号（支持拖拽排序）")
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.now, comment="创建时间")
    created_by: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="创建人 user_id")
    updated_by: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="更新人 user_id")
    # 项目创建人：删除项目 / 环境、管理项目的 API 密钥、清理项目的执行记录，只有管理员或他能做。
    # 存量项目在迁移里按 created_by 回填；为空时应用按 created_by 兜底
    owner_id: Mapped[int | None] = mapped_column(Integer, nullable=True,
                                                 comment="项目创建人 user_id：只有管理员或创建人能删除项目、管理它的 API 密钥和执行记录")

    environments: Mapped[list["Environment"]] = relationship("Environment", back_populates="project", cascade="all, delete-orphan")
    api_groups: Mapped[list["ApiGroup"]] = relationship("ApiGroup", back_populates="project", cascade="all, delete-orphan")
    apis: Mapped[list["ApiDefinition"]] = relationship("ApiDefinition", back_populates="project", cascade="all, delete-orphan")
    case_groups: Mapped[list["CaseGroup"]] = relationship("CaseGroup", back_populates="project", cascade="all, delete-orphan")
    test_cases: Mapped[list["TestCase"]] = relationship("TestCase", back_populates="project", cascade="all, delete-orphan")
    versions: Mapped[list["ProjectVersion"]] = relationship("ProjectVersion", back_populates="project", cascade="all, delete-orphan",
                            order_by="ProjectVersion.version_no.desc()")

    # 运行时填充的展示名（非数据库列，仅 API 响应用）：归属人的显示名，fill_audit_names 填
    owner_name: ClassVar[str | None] = None


class Environment(Base):
    __tablename__ = "environments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, comment="主键ID")
    project_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("projects.id"), comment="所属项目ID")
    name: Mapped[str] = mapped_column(String(50), nullable=False, comment="环境名称：dev/test/pre/prod")
    base_url: Mapped[str] = mapped_column(String(500), nullable=False, comment="接口基础地址，如 https://api.example.com")
    # 五个承载密钥的 JSON 列：写库时密钥值加密、读出来时解开（core/encrypted_json.py，审计 SEC-03）
    db_config: Mapped[Any] = mapped_column(EncryptedJSON("db_config"), default=dict, comment="MySQL 连接配置：{host, port, user, password, database}")
    login_config: Mapped[Any] = mapped_column(EncryptedJSON("login_config"), default=dict, comment="登录配置：{enabled(缺省true=启用，false=免登录跳过), login_path, login_body, token_jsonpath, auth_header_name}")
    notify_config: Mapped[Any] = mapped_column(EncryptedJSON("notify_config"), default=dict, comment="通知配置：{wecom_webhook, enable_on_failure, enable_on_success, email:{smtp_host, smtp_port, use_ssl, from_addr, auth_code, recipients[], enable_on_failure, enable_on_success}}")
    variables: Mapped[Any] = mapped_column(JSON, default=dict, comment="已退役：原业务变量（测试数据来源已统一为数据集变量池，不再注入执行变量池）")
    common_headers: Mapped[Any] = mapped_column(EncryptedJSON("common_headers"), default=dict, comment="公共请求头，每个接口请求都会携带")
    cipher_config: Mapped[dict | None] = mapped_column(EncryptedJSON("cipher_config"), nullable=True,
                        comment="加密配置：{key_pairs:[{name,public_key,private_key}]}——接口级传输加解密密钥库"
                                "（名称多对，如 customs/cfca；测试/生产密钥分环境录入，禁止共用）")
    timeout: Mapped[int] = mapped_column(Integer, default=15, comment="接口请求超时时间（秒）")
    node_retry_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0",
                        comment="节点请求层失败自动重试次数（0=不重试；仅 HTTP 状态码/业务码失败、超时、连接异常触发，断言失败不重试）")
    node_retry_interval: Mapped[int] = mapped_column(Integer, default=1, server_default="1",
                        comment="节点重试间隔（秒），两次尝试之间的等待时间")
    success_codes: Mapped[str] = mapped_column(String(100), default="200", comment="业务成功码（逗号分隔，响应 code 命中任一即成功；不同系统约定不同，如 ThinkPHP 成功 code:1）")
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, comment="是否为项目默认环境")
    sort_order: Mapped[int] = mapped_column(Integer, default=0, comment="排序序号（支持拖拽排序）")
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.now, comment="创建时间")
    created_by: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="创建人 user_id")
    updated_by: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="更新人 user_id")

    project: Mapped["Project"] = relationship("Project", back_populates="environments")


class ApiGroup(Base):
    """接口分组（订单组/认证组/文件组等），支持多级分组"""
    __tablename__ = "api_groups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, comment="主键ID")
    project_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("projects.id"), comment="所属项目ID")
    parent_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("api_groups.id"), nullable=True, comment="父分组ID，NULL表示顶层分组")
    name: Mapped[str] = mapped_column(String(100), nullable=False, comment="分组名称")
    sort_order: Mapped[int] = mapped_column(Integer, default=0, comment="排序序号")
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.now, comment="创建时间")

    project: Mapped["Project"] = relationship("Project", back_populates="api_groups")
    apis: Mapped[list["ApiDefinition"]] = relationship("ApiDefinition", back_populates="group", cascade="all, delete-orphan")
    children: Mapped[list["ApiGroup"]] = relationship("ApiGroup", back_populates="parent", cascade="all, delete-orphan")
    parent: Mapped["ApiGroup | None"] = relationship("ApiGroup", back_populates="children", remote_side=[id])


class ApiDefinition(Base):
    __tablename__ = "api_definitions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, comment="主键ID")
    project_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("projects.id"), comment="所属项目ID")
    group_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("api_groups.id"), nullable=True, comment="所属分组ID，NULL 表示未分组")
    name: Mapped[str] = mapped_column(String(100), nullable=False, comment="接口中文名：如 创建订单")
    code: Mapped[str] = mapped_column(String(100), nullable=False, unique=True, comment="接口唯一编码：如 order_create")
    category: Mapped[str | None] = mapped_column(String(50), comment="旧版分类（order/auth/file），新版本用 group")
    method: Mapped[str] = mapped_column(String(10), default="POST", comment="HTTP 方法：GET/POST/PUT/DELETE")
    path: Mapped[str] = mapped_column(String(500), nullable=False, comment="请求路径：如 /api/order/orderEntrust/orderAdd")
    description: Mapped[str | None] = mapped_column(Text, comment="接口描述")
    request_template: Mapped[Any] = mapped_column(JSON, default=dict, comment="旧版请求体模板，新版本用 fields 字段表")
    headers_template: Mapped[Any] = mapped_column(JSON, default=dict, comment="请求头模板")
    crypto_config: Mapped[dict | None] = mapped_column(JSON, nullable=True,
                        comment="接口级加密配置：{request:{enabled,key,wrapper_field,segment_size},"
                                "response:{enabled,key,mode(body|field),field}}；开启后明文参数执行期"
                                "自动加密为 {wrapper_field: 密文} 发送（requestCipher 协议）")
    sort_order: Mapped[int] = mapped_column(Integer, default=0, comment="组内排序序号（支持拖拽排序）")
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.now, comment="创建时间")
    created_by: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="创建人 user_id")
    updated_by: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="更新人 user_id")

    project: Mapped["Project"] = relationship("Project", back_populates="apis")
    group: Mapped["ApiGroup | None"] = relationship("ApiGroup", back_populates="apis")
    fields: Mapped[list["ApiField"]] = relationship("ApiField", back_populates="api", cascade="all, delete-orphan",
                          order_by="ApiField.sort_order")


class ApiField(Base):
    """接口请求字段（字段级配置，支持嵌套路径，如 to_customer.put_amount）"""
    __tablename__ = "api_fields"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, comment="主键ID")
    api_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("api_definitions.id"), comment="所属接口ID")
    key: Mapped[str] = mapped_column(String(200), nullable=False, comment="字段路径：如 order_id / to_customer.put_amount")
    label: Mapped[str | None] = mapped_column(String(100), comment="字段中文名：如 订单ID")
    field_type: Mapped[str] = mapped_column(String(20), default="string", comment="字段类型：string/int/bool/object/array")
    required: Mapped[bool] = mapped_column(Boolean, default=False, comment="是否必填")
    default_value: Mapped[str | None] = mapped_column(Text, comment="默认值，支持表达式 ${...}")
    remark: Mapped[str | None] = mapped_column(Text, comment="备注")
    sort_order: Mapped[int] = mapped_column(Integer, default=0, comment="排序序号")

    api: Mapped["ApiDefinition"] = relationship("ApiDefinition", back_populates="fields")


class ApiContractTemplate(Base):
    """接口契约模板：接口字段 key 清单的命名视图（2026-11-03 定案）。

    api_fields 仍是唯一字段权威（类型/示例值/必填都在字段表）；模板只是
    key 子集的命名收藏，供画布节点绑定（case_node_configs.contract_template_id）。
    未绑定的节点 = 隐式全量字段契约（零迁移兼容存量数据）。
    """
    __tablename__ = "api_contract_templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, comment="主键ID")
    api_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("api_definitions.id"), index=True, comment="所属接口ID")
    name: Mapped[str] = mapped_column(String(100), nullable=False, comment="模板名：如 精简提交 / 全量")
    field_keys: Mapped[Any] = mapped_column(JSON, default=list, comment="字段 key 清单（须存在于 api_fields）")
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.now, comment="创建时间")


class CaseGroup(Base):
    """用例分组（冒烟组/订单组/付款组/核销组/对账组等），支持多级分组"""
    __tablename__ = "case_groups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, comment="主键ID")
    project_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("projects.id"), comment="所属项目ID")
    parent_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("case_groups.id"), nullable=True, comment="父分组ID，NULL表示顶层分组")
    name: Mapped[str] = mapped_column(String(100), nullable=False, comment="分组名称")
    sort_order: Mapped[int] = mapped_column(Integer, default=0, comment="排序序号")
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.now, comment="创建时间")

    project: Mapped["Project"] = relationship("Project", back_populates="case_groups")
    cases: Mapped[list["TestCase"]] = relationship("TestCase", back_populates="group", cascade="all, delete-orphan")
    children: Mapped[list["CaseGroup"]] = relationship("CaseGroup", back_populates="parent", cascade="all, delete-orphan")
    parent: Mapped["CaseGroup | None"] = relationship("CaseGroup", back_populates="children", remote_side=[id])


class TestCase(Base):
    __tablename__ = "test_cases"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, comment="主键ID")
    project_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("projects.id"), comment="所属项目ID")
    group_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("case_groups.id"), nullable=True, comment="所属分组ID，NULL 表示未分组")
    name: Mapped[str] = mapped_column(String(200), nullable=False, comment="用例名称")
    description: Mapped[str | None] = mapped_column(Text, comment="用例描述")
    case_type: Mapped[str] = mapped_column(String(20), nullable=False, default="normal", server_default="normal",
                       comment="套件概念已移除，收口到执行方案；列保留仅历史兼容，恒为 normal")
    dag_config: Mapped[Any] = mapped_column(JSON, nullable=False, comment="DAG 配置：{nodes: [...], edges: [...]}")
    sort_order: Mapped[int] = mapped_column(Integer, default=0, comment="组内排序序号（支持拖拽排序）")
    env_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("environments.id"), nullable=True, index=True,
                   comment="绑定的执行环境ID（严格绑定：所有触发入口一律用此环境）")
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.now, comment="创建时间")
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now, comment="最近更新时间")
    created_by: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="创建人 user_id")
    updated_by: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="更新人 user_id")
    last_exec_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True,
                          comment="最近一次执行开始时间（执行终结时回写；NULL=从未执行）")
    last_exec_status: Mapped[str | None] = mapped_column(String(20), nullable=True,
                          comment="最近一次执行的终态：success/failed/terminated/interrupted（执行中不回写，保持上一次终态）")

    project: Mapped["Project"] = relationship("Project", back_populates="test_cases")
    group: Mapped["CaseGroup | None"] = relationship("CaseGroup", back_populates="cases")
    env: Mapped["Environment | None"] = relationship("Environment")
    node_configs: Mapped[list["CaseNodeConfig"]] = relationship("CaseNodeConfig", back_populates="case", cascade="all, delete-orphan")
    executions: Mapped[list["ExecutionRecord"]] = relationship("ExecutionRecord", back_populates="case", cascade="all, delete-orphan")


class CaseGroupOverride(Base):
    """跨系统用例的「按项目分组」覆写（2026-11-13 跨系统三 bug 修复）。

    背景：TestCase.group_id 是原生项目维度的单值列，跨系统用例（派生归属
    出现在 ≥2 个项目下）无法在每个项目各自分组——在 B 项目移动会改写
    group_id 指向 B 项目的分组，回 A 项目即掉进未分组。
    本表按 (case_id, project_id) 记录非原生项目视角的分组；无行 = 该项目
    下按原生 group_id 解析（非原生项目解析不到即未分组，与旧行为一致）。
    """
    __tablename__ = "case_group_overrides"
    __table_args__ = (
        UniqueConstraint("case_id", "project_id", name="uq_case_group_override_case_project"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, comment="主键ID")
    case_id: Mapped[int] = mapped_column(Integer, ForeignKey("test_cases.id", ondelete="CASCADE"),
                 nullable=False, index=True, comment="用例ID")
    project_id: Mapped[int] = mapped_column(Integer, ForeignKey("projects.id", ondelete="CASCADE"),
                   nullable=False, index=True, comment="项目视角ID（非原生项目）")
    group_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("case_groups.id", ondelete="CASCADE"),
                  nullable=True, comment="该项目视角下的分组ID（移回未分组即删行回退）")
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.now, comment="创建时间")
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now, comment="最近更新")


class CaseProjectEnv(Base):
    """跨系统用例的「按项目环境绑定」（2026-11-13）。

    背景：环境绑定原来只有用例级单值（test_cases.env_id，原生项目维度），
    跨系统用例的非原生项目节点靠节点级 env_id 隐藏生效——该项目视角下
    既看不到也切不了环境。本表按 (case_id, project_id) 记录用例在非原生
    项目下的执行环境；解析优先级：节点显式绑定 > 本表 > 该项目默认环境。
    原生项目不走本表（编辑 test_cases.env_id 即可）。
    """
    __tablename__ = "case_project_envs"
    __table_args__ = (
        UniqueConstraint("case_id", "project_id", name="uq_case_project_env_case_project"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, comment="主键ID")
    case_id: Mapped[int] = mapped_column(Integer, ForeignKey("test_cases.id", ondelete="CASCADE"),
                 nullable=False, index=True, comment="用例ID")
    project_id: Mapped[int] = mapped_column(Integer, ForeignKey("projects.id", ondelete="CASCADE"),
                   nullable=False, index=True, comment="项目视角ID（非原生项目）")
    env_id: Mapped[int] = mapped_column(Integer, ForeignKey("environments.id", ondelete="CASCADE"),
                nullable=False, comment="该项目视角下的执行环境ID（删行=回退该项目默认环境）")
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.now, comment="创建时间")
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now, comment="最近更新")


class DataSet(Base):
    """数据集（用例私有，1:N）：一套完整的节点入参配置（2026-09-30 收敛定案）。

    归属：case_id 用例级隔离（不同用例的数据集互相不可见，复用靠复制）；
    project_id 冗余保留（项目过滤仍可用）。
    每个数据集 = 各节点入参配置的一套完整取值（多数据集 = 多场景）；
    用例编排只负责结构（串联顺序/后置提取/断言），入参唯一入口收敛到数据集。
    """

    __tablename__ = "data_sets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, comment="主键ID")
    project_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("projects.id"), comment="所属项目ID（冗余，归属以 case_id 为准）")
    case_id: Mapped[int] = mapped_column(Integer, ForeignKey("test_cases.id"), nullable=False, index=True,
                     comment="归属用例ID（1:N，用例间隔离）")
    name: Mapped[str] = mapped_column(String(100), nullable=False, comment="数据集名称")
    description: Mapped[str | None] = mapped_column(Text, comment="描述")
    bound: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0",
              comment="绑定标志：被归属用例选中执行（多选；用例执行 = 全部 bound 数据集各展开一次；2026-11-12 B3 定案，case.dataset_id 退役）")
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.now, comment="创建时间")
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now, comment="最近更新")
    created_by: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="创建人 user_id")
    updated_by: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="更新人 user_id")

    rows: Mapped[list["DataSetRow"]] = relationship("DataSetRow", back_populates="dataset", cascade="all, delete-orphan",
                        order_by="DataSetRow.row_index")


class DataSetRow(Base):
    """数据集行（单套语义，恒一行）：各节点的入参配置集"""
    __tablename__ = "data_set_rows"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, comment="主键ID")
    dataset_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("data_sets.id"), comment="所属数据集ID")
    row_index: Mapped[int] = mapped_column(Integer, nullable=False, comment="行序（1 起，单套语义恒为 1）")
    data: Mapped[Any] = mapped_column(JSON, default=dict, comment="行数据（节点入参配置集）："
                      '{"nodes": {节点ID: {"params": {body/headers 四来源spec}}}}')

    dataset: Mapped["DataSet"] = relationship("DataSet", back_populates="rows")


class CaseNodeConfig(Base):
    """节点结构配置（编排侧）：入参配置已收敛到数据集行（2026-09-30 定案）。"""
    __tablename__ = "case_node_configs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, comment="主键ID")
    case_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("test_cases.id"), comment="所属用例ID")
    node_id: Mapped[str] = mapped_column(String(100), nullable=False, comment="DAG 节点唯一ID")
    api_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("api_definitions.id"), comment="关联接口ID")
    post_extract: Mapped[Any] = mapped_column(JSON, default=list, comment="后置提取规则列表：[{name, source, jsonpath, sql, field}]")
    assertions: Mapped[Any] = mapped_column(JSON, default=list, comment="断言规则列表：[{type, path, expected, sql, ...}]")
    wait_after_ms: Mapped[int] = mapped_column(Integer, default=0, comment="当前节点执行完后到下一节点请求前的等待毫秒数，默认0")
    contract_template_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("api_contract_templates.id"), nullable=True,
        comment="契约模板绑定：契约校验按模板 key 集判；NULL=隐式全量字段")
    env_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("environments.id"), nullable=True, index=True,
        comment="节点级环境绑定（跨系统编排）：指向接口所属项目的环境，"
                "执行时该节点用此环境的 base_url/登录态/DB；NULL=沿用用例环境")

    case: Mapped["TestCase"] = relationship("TestCase", back_populates="node_configs")
    api: Mapped["ApiDefinition | None"] = relationship("ApiDefinition")
    env: Mapped["Environment | None"] = relationship("Environment")


class ExecutionRecord(Base):
    __tablename__ = "execution_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, comment="主键ID")
    case_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("test_cases.id"), comment="所属用例ID")
    env_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("environments.id"), comment="执行环境ID")
    status: Mapped[str] = mapped_column(String(20), default="running", comment="执行状态：running 进行中 / success 成功 / failed 失败 / terminated 手动终止")
    trigger_type: Mapped[str] = mapped_column(String(20), default="manual", comment="触发方式：manual 手动 / schedule 用例定时 / plan 执行方案一键 / plan_schedule 方案定时")
    started_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.now, comment="开始执行时间")
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, comment="结束时间")
    summary: Mapped[Any] = mapped_column(JSON, default=dict, comment="执行摘要：{total 总数, passed 通过, failed 失败}")
    dataset_id: Mapped[int | None] = mapped_column(Integer, nullable=True,
                        comment="执行时使用的数据集ID（快照解耦：纯溯源编号，无外键，数据集可删；数据以 dataset_row 为准）")
    dataset_row: Mapped[Any] = mapped_column(JSON, nullable=True,
                         comment="该次执行对应的数据行快照：{row_index, data, label}，不回写不更新")
    plan_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True,
                          comment="执行方案来源：非空表示由方案（一键/方案定时/方案成员）触发，"
                                  "指向 execution_plans.id；纯溯源编号无外键，方案可删、执行历史存活")
    plan_run_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True,
                          comment="方案运行标识：同一次「执行方案」产生的记录相同；终止成员时只连带这一次运行"
                                  "（NULL=该列上线之前的记录，按方案整体算）")
    orchestration_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True,
                                comment="编排结构指纹（执行时快照：节点/边/接口绑定，不含参数配置）；"
                                        "续跑前重算比对，结构变了拒绝续跑；旧报告 NULL=不可续跑")
    created_by: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="执行人 user_id")

    case: Mapped["TestCase"] = relationship("TestCase", back_populates="executions")
    steps: Mapped[list["StepRecord"]] = relationship("StepRecord", back_populates="execution", cascade="all, delete-orphan")


class StepRecord(Base):
    __tablename__ = "step_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, comment="主键ID")
    execution_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("execution_records.id"), comment="所属执行记录ID")
    node_id: Mapped[str | None] = mapped_column(String(100), comment="DAG 节点ID")
    api_name: Mapped[str | None] = mapped_column(String(100), comment="接口名称（执行时快照）")
    api_path: Mapped[str | None] = mapped_column(String(500), comment="请求路径（执行时快照）")
    api_method: Mapped[str | None] = mapped_column(String(10), comment="HTTP 方法（执行时快照）")
    # 每执行一步都会把完整的请求头写进来（含登录后的 Authorization、X-Api-Key、Cookie）：和环境的配置列一样加密
    request_headers: Mapped[Any] = mapped_column(EncryptedJSON("request_headers"), comment="实际请求头")
    request_body: Mapped[Any] = mapped_column(JSON, comment="实际请求体")
    response_status: Mapped[int | None] = mapped_column(Integer, comment="HTTP 响应状态码")
    response_body: Mapped[Any] = mapped_column(JSON, comment="响应体")
    response_time_ms: Mapped[int | None] = mapped_column(Integer, comment="响应耗时（毫秒）")
    started_at: Mapped[datetime | None] = mapped_column(DateTime, comment="步骤开始时间")
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, comment="步骤结束时间")
    retry_count: Mapped[int | None] = mapped_column(Integer, comment="环境级失败重试实际发生的次数（0/NULL=未重试；仅请求层失败触发）")
    retry_history: Mapped[list | None] = mapped_column(JSON, nullable=True,
                    comment="重试途中被后续尝试顶替的失败快照：[{attempt, ts, elapsed_ms, "
                            "status_code, error, response(截断2KB)}]；重试成功后主行响应为成功态，"
                            "首次失败原因只在此留存（最终失败的那次仍在主行完整保留）")
    cipher_snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True,
                    comment="加密传输密文快照 {request,response}（整体 Base64 串）；明文仍在 "
                            "request_body/response_body，重放按接口加密配置重新加密")
    resumed: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0",
                    comment="断点续跑标记：本步骤由续跑段产出（同 node 重跑成功后顶替旧失败记录）")
    replay_passed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True,
                    comment="重放验证通过时间：手改请求体重放断言全过时打点，报告页显示「已重放通过」徽标；不改变步骤内容")
    status: Mapped[str | None] = mapped_column(String(20), comment="步骤状态：success 成功 / failed 失败")
    # 可空：线上的表里这一列就是可空的，存量全部为 NULL（引擎不写它）。模型原先按非空建表，
    # 测试库（create_all）因此插不进真实落库的步骤，落库只能靠替身测
    pre_process: Mapped[Any | None] = mapped_column(JSON, nullable=True,
                      comment="前置处理快照（历史遗留列：前置动作已废止，新步骤不再写入，仅老报告回显）")
    post_extract: Mapped[Any] = mapped_column(JSON, comment="后置提取规则快照：[{name, source, jsonpath, sql, field}]")
    extracted_vars: Mapped[Any] = mapped_column(JSON, comment="后置提取实际结果：{name: value}")

    execution: Mapped["ExecutionRecord"] = relationship("ExecutionRecord", back_populates="steps")
    assertions: Mapped[list["AssertionRecord"]] = relationship("AssertionRecord", back_populates="step", cascade="all, delete-orphan")


class AssertionRecord(Base):
    __tablename__ = "assertion_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, comment="主键ID")
    step_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("step_records.id"), comment="所属步骤记录ID")
    rule_type: Mapped[str | None] = mapped_column(String(50), comment="断言类型：如 json_path_equals / db_query_equals")
    rule_config: Mapped[Any] = mapped_column(JSON, comment="断言规则配置（原始参数）")
    result: Mapped[bool | None] = mapped_column(Boolean, comment="断言结果：True 通过 / False 失败")
    actual_value: Mapped[str | None] = mapped_column(Text, comment="实际值")
    expected_value: Mapped[str | None] = mapped_column(Text, comment="期望值")
    message: Mapped[str | None] = mapped_column(String(500), comment="结果消息（失败时含原因）")

    step: Mapped["StepRecord"] = relationship("StepRecord", back_populates="assertions")


class ProjectVersion(Base):
    """项目版本快照：一次保存 = 项目下所有接口+用例的完整快照，支持回滚和 Diff 对比。
    纯手动触发，用户在项目管理页点「保存版本」时生成。"""
    __tablename__ = "project_versions"
    __table_args__ = (
        UniqueConstraint("project_id", "version_no", name="uq_project_version"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, comment="主键ID")
    project_id: Mapped[int] = mapped_column(Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True, comment="所属项目ID")
    version_no: Mapped[int] = mapped_column(Integer, nullable=False, comment="版本号：从 1 递增")
    name: Mapped[str] = mapped_column(String(200), nullable=False, comment="版本名称：如 v1.0 / 冒烟基线")
    description: Mapped[str | None] = mapped_column(Text, comment="版本说明/变更备注")
    snapshot: Mapped[Any] = mapped_column(JSON, nullable=False, comment="完整快照：{apis:[...], cases:[...]}，不含环境（敏感信息）")
    created_by: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="创建人 user_id")
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.now, comment="版本创建时间")

    project: Mapped["Project"] = relationship("Project", back_populates="versions")


class OperationLog(Base):
    """操作日志：记录用户的增删改操作"""
    __tablename__ = "operation_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, comment="主键ID")
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="操作人 user_id")
    username: Mapped[str | None] = mapped_column(String(50), comment="操作人用户名（冗余字段，便于查询）")
    action: Mapped[str] = mapped_column(String(20), nullable=False, comment="操作类型：create 创建 / update 更新 / delete 删除")
    target_type: Mapped[str] = mapped_column(String(50), nullable=False, comment="目标对象类型：project/environment/api/testcase/user 等")
    target_id: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="目标对象ID（delete 时可能已无对应记录）")
    target_name: Mapped[str | None] = mapped_column(String(200), comment="目标对象名称（便于阅读）")
    detail: Mapped[str | None] = mapped_column(Text, comment="操作详情（JSON 字符串，可选）")
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.now, index=True, comment="操作时间")


class FieldDictionary(Base):
    """字段字典：项目级英文字段名 → 中文含义映射，用于配置界面自动展示中文标签"""
    __tablename__ = "field_dictionaries"
    __table_args__ = (
        UniqueConstraint("project_id", "key", name="uq_field_dict_project_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, comment="主键ID")
    project_id: Mapped[int] = mapped_column(Integer, ForeignKey("projects.id"), nullable=False, index=True, comment="所属项目ID")
    key: Mapped[str] = mapped_column(String(200), nullable=False, comment="字段英文名：如 order_id / bl_no")
    label: Mapped[str] = mapped_column(String(100), nullable=False, comment="字段中文名：如 订单ID / 提单号")
    value_map: Mapped[dict | None] = mapped_column(
        JSON, nullable=True,
        comment="值映射（中文→编码），如 {\"报关\":\"customs_clearance\"}；translate 来源参数执行时按此查表")
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.now, comment="创建时间")
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now, comment="最近更新时间")
    created_by: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="创建人 user_id")
    updated_by: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="更新人 user_id")

    project: Mapped["Project"] = relationship("Project")


# ============ 文件中心 ============
class FileCategory(Base):
    """文件分类（项目级，支持多级树形结构）"""
    __tablename__ = "file_categories"
    __table_args__ = (
        UniqueConstraint("project_id", "parent_id", "name", name="uq_file_category_project_parent_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, comment="主键ID")
    project_id: Mapped[int] = mapped_column(Integer, ForeignKey("projects.id"), nullable=False, index=True, comment="所属项目ID")
    parent_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("file_categories.id"), nullable=True, comment="父分类ID，NULL表示顶层")
    name: Mapped[str] = mapped_column(String(100), nullable=False, comment="分类名称")
    sort_order: Mapped[int] = mapped_column(Integer, default=0, comment="排序序号")
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.now, comment="创建时间")
    created_by: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="创建人 user_id")

    project: Mapped["Project"] = relationship("Project")
    children: Mapped[list["FileCategory"]] = relationship("FileCategory", back_populates="parent", cascade="all, delete-orphan")
    parent: Mapped["FileCategory | None"] = relationship("FileCategory", back_populates="children", remote_side=[id])
    files: Mapped[list["TestFile"]] = relationship("TestFile", back_populates="category", cascade="all, delete-orphan")


class TestFile(Base):
    """测试文件（项目级隔离，sha256 内容去重，ref_count 引用计数）"""
    __tablename__ = "test_files"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, comment="主键ID")
    project_id: Mapped[int] = mapped_column(Integer, ForeignKey("projects.id"), nullable=False, index=True, comment="所属项目ID")
    category_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("file_categories.id"), nullable=True, comment="所属分类ID，NULL 表示未分类")
    name: Mapped[str] = mapped_column(String(255), nullable=False, comment="显示名（可重命名）")
    original_name: Mapped[str] = mapped_column(String(255), nullable=False, comment="上传时原始文件名")
    content_type: Mapped[str] = mapped_column(String(100), default="application/octet-stream", comment="MIME 类型")
    size: Mapped[int] = mapped_column(Integer, default=0, comment="文件大小（字节）")
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True, comment="内容 SHA256 指纹（去重依据）")
    storage_path: Mapped[str] = mapped_column(String(500), nullable=False, comment="相对存储路径：uploads/files/{sha256前2位}/{sha256}")
    ref_count: Mapped[int] = mapped_column(Integer, default=1, comment="引用计数，归零时可清理物理文件")
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.now, comment="创建时间")
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now, comment="最近更新时间")
    created_by: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="创建人 user_id")
    updated_by: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="更新人 user_id")

    project: Mapped["Project"] = relationship("Project")
    category: Mapped["FileCategory | None"] = relationship("FileCategory", back_populates="files")


class ExecutionPlan(Base):
    """执行方案：一组执行配置的组合（选用例 + 每成员多选数据集/次数 + 并发 + 内嵌定时）。
    并行组合（2026-11-12 B3 删链定案）：成员相互独立并行，无依赖/传参/阻断；
    跨系统链路改用融合用例（跨项目接口 + 节点级环境绑定）编排。"""
    __tablename__ = "execution_plans"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, comment="主键ID")
    project_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("projects.id"), comment="所属项目ID")
    name: Mapped[str] = mapped_column(String(200), nullable=False, comment="方案名称")
    description: Mapped[str | None] = mapped_column(Text, comment="方案描述")
    concurrency: Mapped[int] = mapped_column(Integer, default=4, server_default="4",
                    comment="执行并发数（1~16）：成员记录并行提交上限（统一并发池）")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1",
                  comment="方案总开关：禁用时定时触发跳过本轮（手动一键不受限）")
    # —— 内嵌定时（schedule_type 为 NULL = 未配置定时；两档与用例定时一致，不暴露原生 cron）——
    schedule_type: Mapped[str | None] = mapped_column(String(20), comment="调度类型：interval 间隔分钟 / daily 每日固定时刻；NULL=未配置定时")
    schedule_interval_minutes: Mapped[int | None] = mapped_column(Integer, comment="interval 类型：间隔分钟数（≥1）")
    schedule_daily_time: Mapped[str | None] = mapped_column(String(5), comment="daily 类型：每日执行时刻 HH:MM（24小时制）")
    schedule_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1",
                          comment="定时启停（schedule_type 非空才有意义；关闭时调度器跳过本轮）")
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime, comment="最近一次执行时间（手动/定时均回写）")
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime, comment="下次预计触发时间（调度器计算，冗余展示用）")
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.now, comment="创建时间")
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now, comment="最近更新时间")
    created_by: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="创建人 user_id")
    updated_by: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="更新人 user_id")

    project: Mapped["Project"] = relationship("Project")
    items: Mapped[list["ExecutionPlanItem"]] = relationship(
        "ExecutionPlanItem", back_populates="plan", cascade="all, delete-orphan",
        order_by="ExecutionPlanItem.sort_order")


class ExecutionPlanItem(Base):
    """方案成员：方案 → 用例的独立引用（可跨项目、可重复添加同一用例配不同数据）。
    成员相互独立并行：记录数 = 选中数据集数 × run_count，平铺进方案统一并发池。
    dataset_ids 为空 = 用例自身绑定的数据集（bound 标志）；批量造数 = 多选数据集。"""
    __tablename__ = "execution_plan_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, comment="主键ID")
    plan_id: Mapped[int] = mapped_column(Integer, ForeignKey("execution_plans.id"), nullable=False, index=True, comment="所属方案ID")
    case_id: Mapped[int] = mapped_column(Integer, ForeignKey("test_cases.id", ondelete="CASCADE"), nullable=False,
                  comment="成员用例ID（可跨项目引用，删除成员用例时级联清理本行）")
    dataset_ids: Mapped[list | None] = mapped_column(JSON, nullable=True,
                       comment="成员级多选数据集（须属于该成员用例；NULL/空=用例自身绑定；纯引用无外键，悬空在执行预检报错）")
    run_count: Mapped[int] = mapped_column(Integer, default=1, server_default="1",
                comment="该成员执行次数（1~9999；记录数 = 选中数据集数 × 此值）")
    sort_order: Mapped[int] = mapped_column(Integer, default=0, comment="成员顺序（记录生成序）")

    plan: Mapped["ExecutionPlan"] = relationship("ExecutionPlan", back_populates="items")
    case: Mapped["TestCase"] = relationship("TestCase")


class TestSchedule(Base):
    """用例定时任务：interval 间隔分钟 / daily 每日固定时刻，两档简化调度（不暴露原生 cron）"""
    __tablename__ = "test_schedules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, comment="主键ID")
    case_id: Mapped[int] = mapped_column(Integer, ForeignKey("test_cases.id"), nullable=False, index=True, comment="所属用例ID")
    env_id: Mapped[int] = mapped_column(Integer, ForeignKey("environments.id"), nullable=False, comment="执行环境ID")
    schedule_type: Mapped[str] = mapped_column(String(20), nullable=False, comment="调度类型：interval 间隔分钟 / daily 每日固定时刻")
    interval_minutes: Mapped[int | None] = mapped_column(Integer, comment="interval 类型：间隔分钟数（≥1）")
    daily_time: Mapped[str | None] = mapped_column(String(5), comment="daily 类型：每日执行时刻 HH:MM（24小时制）")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, comment="是否启用")
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime, comment="最近一次实际触发时间")
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime, comment="下次预计触发时间（调度器计算，冗余展示用）")
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.now, comment="创建时间")
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now, comment="最近更新时间")
    created_by: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="创建人 user_id")
    updated_by: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="更新人 user_id")

    case: Mapped["TestCase"] = relationship("TestCase")
    env: Mapped["Environment"] = relationship("Environment")

    # 运行时填充的展示名（非数据库列，仅 API 响应用）
    case_name: ClassVar[str | None] = None
    env_name: ClassVar[str | None] = None


class ApiKey(Base):
    """API 密钥：供外部系统（Jenkins/CI/脚本）以密钥身份调用平台接口触发执行。

    安全约定：明文不落库——库中只存 sha256 哈希（key_hash）；
    明文仅在创建响应里返回一次，之后任何接口不再回显。
    密钥身份 = 创建人身份（member 创建的 key 只有 member 权限）。
    """
    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, comment="主键ID")
    project_id: Mapped[int] = mapped_column(Integer, ForeignKey("projects.id"), nullable=False, index=True, comment="所属项目ID（密钥管理页按项目分组）")
    name: Mapped[str] = mapped_column(String(100), nullable=False, comment="用途名：如 jenkins-nightly")
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True, comment="sha256(明文) 十六进制——明文永不落库")
    key_prefix: Mapped[str] = mapped_column(String(20), nullable=False, comment="明文前 12 字符（fin_xxxxxxxx），仅列表展示辨识用")
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, comment="最近一次认证成功时间（每次使用回写）")
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.now, comment="创建时间")
    created_by: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="创建人 user_id（密钥身份 = 该用户）")

    project: Mapped["Project"] = relationship("Project")

    # 运行时填充的展示名（非数据库列，仅 API 响应用）
    created_by_name: ClassVar[str | None] = None
