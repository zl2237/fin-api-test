# API 参考

> 后端 FastAPI，业务路由统一挂 `/api` 前缀（版本路由例外，路径自带 `/api`）。本文是人读摘要，**以代码为准、以 `platform/backend/openapi.json` 为唯一权威**：`python scripts/export_openapi.py` 导出该文件（入库），前端类型 `src/types/api.gen.ts` 由它生成（`npm run gen:api`）。
> 交互式文档 `/docs`、`/redoc`、`/openapi.json` 仅在 `DOCS_ENABLED=true` 时开启，默认关闭。
> 共 **102 个 path / 140 个 operation**（2026-12-15 与 openapi.json 逐项核对）。

## 通用约定

### 鉴权

- **双通道**：`Authorization: Bearer <JWT>`（登录签发），或 API 密钥——`X-API-Key: fin_...` 请求头，或 `Authorization: Bearer fin_...`。密钥认证即创建人身份；两条通道都受强制改密约束。
- **匿名仅三个端点**：`GET /api/health`、`POST /api/auth/login`、`POST /api/auth/register`。其余全部要求登录，用户管理与操作日志另需管理员；文件下载/预览、按 ID 取头像同样要登录。
- **自助注册**受 `REGISTER_ENABLED` 门控，默认关闭（关闭时 403）；首个注册的用户自动成为管理员。
- **强制改密期**（`must_change_password`）只豁免四个路径：`/api/auth/login`、`/api/auth/me`、`/api/auth/change-password`、`/api/auth/avatar`（前缀，含按 ID 取头像）；其余一律 403，响应头 `X-Fin-Auth-Reason: password_change_required`。
- **登录限速**：按「账号+来源」15 分钟 5 次失败 → 403，按来源 10 次 → 429（带 `Retry-After`）；登录与自助改密同一本账。

### 分页

- 只有 `GET /api/executions`（`limit` / `offset`，默认 50 / 0）与 `GET /api/operation-logs`（`limit`，默认 100）分页；其余列表接口全量返回。**没有 `page` / `page_size` 参数。**

### 错误

- 统一结构 `{"code", "detail", "details"?}`，响应带 `X-Request-ID` 头（反馈问题时提供它）；`detail` 永远是一句给用户看的话，异常原文、SQL、堆栈不回传。
- `code` 取值：`bad_request`、`value_too_long` / `value_out_of_range` / `null_not_allowed`（400）；`validation_error`（422，参数解析失败）；409 系 `resource_in_use` / `duplicate` / `trigger_skipped` / `data_conflict` / `referenced_not_found`；`queue_full`（429，执行队列满）；`rollback_failed` / `internal_error`（500）。
- **注意**：直接抛 `HTTPException` 的路径返回 FastAPI 默认结构，**只有 `detail` 字段，没有 `code`**；带 `code` 的是 422 校验错误与业务异常路径。前端拦截器只读 `detail`。

## 鉴权 /api/auth（6 path / 7 operation）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | /api/auth/login | 登录，返回 token + 用户（按「账号+来源」限速记账） |
| POST | /api/auth/register | 自助注册（默认关闭；首个用户自动成为管理员） |
| GET | /api/auth/me | 当前用户信息 |
| POST | /api/auth/change-password | 自助改密（验当前密码；成功后旧令牌作废，响应带回新 token） |
| PUT | /api/auth/avatar | 上传/更新自己的头像（base64 data URL） |
| DELETE | /api/auth/avatar | 删除自己的头像 |
| GET | /api/auth/avatar/{user_id} | 按 ID 取头像（未设置返回 null） |

## 用户 /api/users（管理员）（5 path / 7 operation）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/users | 用户列表 |
| POST | /api/users | 新建用户 |
| GET | /api/users/simple | 精简列表（仅 id + 显示名，筛选下拉用；所有登录用户可访问） |
| PUT | /api/users/{user_id} | 编辑用户（用户名/显示名/手机号/邮箱/角色一次保存） |
| PUT | /api/users/{user_id}/role | 改角色（该用户旧令牌作废） |
| PUT | /api/users/{user_id}/password | 重置密码（该用户旧令牌作废） |
| DELETE | /api/users/{user_id} | 删除用户（建过项目的成员，其项目移交给操作的管理员） |

## 项目 /api/projects（3 path / 6 operation）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/projects | 项目列表（可按 created_by / updated_by 过滤） |
| POST | /api/projects | 新建项目 |
| POST | /api/projects/reorder | 排序 |
| GET | /api/projects/{project_id} | 项目详情 |
| PUT | /api/projects/{project_id} | 编辑项目（带 owner_id 且变化 = 移交归属，仅管理员能做） |
| DELETE | /api/projects/{project_id} | 删除项目（仅管理员或项目的创建人） |

## 版本（4 path / 6 operation；路由无前缀，路径自带 /api）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | /api/projects/{pid}/versions | 生成版本快照（接口 + 用例，不含环境） |
| GET | /api/projects/{pid}/versions | 版本列表（版本号倒序，不含 snapshot 大字段） |
| GET | /api/project-versions/{version_id} | 版本详情 |
| GET | /api/project-versions/{version_id}/diff | 与另一版本对比（`target_id`）：各类资源 added / removed / modified |
| POST | /api/project-versions/{version_id}/rollback | 原地回滚（id 不变；先过绑定/未结束执行/编码占用三道检查，与「回滚前自动快照」同一事务） |
| DELETE | /api/project-versions/{version_id} | 删除版本 |

## 环境 /api/environments（8 path / 11 operation）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/environments | 环境列表（可按 project_id / created_by / updated_by 过滤） |
| POST | /api/environments | 新建环境 |
| POST | /api/environments/reorder | 排序 |
| GET | /api/environments/{env_id} | 环境详情（凭证列下发 ******，保存时 ****** 表示不变） |
| PUT | /api/environments/{env_id} | 更新环境（**响应带 `config_warnings`：配置类型校验只警告不拦截**） |
| DELETE | /api/environments/{env_id} | 删除环境（仅管理员或项目创建人） |
| POST | /api/environments/{env_id}/copy | 复制环境 |
| POST | /api/environments/{env_id}/test-db | 测数据库连通（按已保存 db_config 执行 SELECT 1） |
| POST | /api/environments/{env_id}/test-login | 测登录配置（按已保存 login_config 登录并提取 token） |
| POST | /api/environments/{env_id}/test-cipher | 测加解密配置（密钥对配对校验 + 样本分段加密→解密往返） |
| POST | /api/environments/{env_id}/verify-callback | 回调验签工具（按对方字典序规则重建待签串 + RSA2 公钥验签） |

## 接口与分组 /api/apis + /api/api-groups（19 path / 26 operation）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/apis | 接口列表（可按 project_id / created_by / updated_by 过滤） |
| POST | /api/apis | 新建接口 |
| GET | /api/apis/export | 导出（format=excel / json / openapi，可传 ids 选定） |
| POST | /api/apis/import | 从 Swagger/OpenAPI JSON 导入接口（自动生成字段） |
| POST | /api/apis/import-har/preview | 上传 HAR 解析出接口预览列表（不落库） |
| POST | /api/apis/import-har | 导入勾选的 HAR 预览项 |
| POST | /api/apis/import-curl/preview | 解析 cURL 命令文本出预览列表（不落库） |
| POST | /api/apis/import-curl | 导入勾选的 cURL 预览项 |
| POST | /api/apis/batch-move | 批量移动接口到指定分组（**挂集合根，不在 /{id}/ 下**） |
| POST | /api/apis/reorder | 组内拖拽重排接口（**挂集合根**） |
| GET | /api/apis/{api_id} | 接口详情 |
| PUT | /api/apis/{api_id} | 更新接口 |
| DELETE | /api/apis/{api_id} | 删除接口 |
| POST | /api/apis/{api_id}/copy | 复制接口 |
| POST | /api/apis/{api_id}/debug | 单接口调试（指定环境按接口自己的 HTTP 方法发一次，返回请求/响应详情） |
| POST | /api/apis/{api_id}/import-fields | 用 Swagger 解析字段（只解析不落库，前端新旧对比后确认再保存） |
| GET | /api/apis/{api_id}/contract-templates | 该接口的契约模板清单（画布节点绑定下拉用） |
| POST | /api/apis/{api_id}/contract-templates | 新建契约模板 |
| PUT | /api/apis/contract-templates/{tpl_id} | 更新契约模板 |
| DELETE | /api/apis/contract-templates/{tpl_id} | 删除契约模板 |
| GET | /api/apis/{api_id}/contract-impact | 契约变更影响面（引用该接口的数据集节点及参数出入） |
| POST | /api/apis/{api_id}/contract-sync | 按当前字段契约同步引用数据集（非 constant 来源不动） |
| GET | /api/api-groups | 接口分组列表（树形） |
| POST | /api/api-groups | 新建接口分组 |
| PUT | /api/api-groups/{group_id} | 更新接口分组 |
| DELETE | /api/api-groups/{group_id} | 删除接口分组 |

## 用例与分组 /api/testcases + /api/case-groups（15 path / 20 operation）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/testcases | 用例列表（可按 project_id / created_by / updated_by 过滤） |
| POST | /api/testcases | 新建用例 |
| GET | /api/testcases/export | 导出（format=excel / json 全量含 DAG 与节点配置；勾选时传 case_ids） |
| POST | /api/testcases/import | 导入（导出 v2 迁移包；dry_run 先预演，确认后整批重建） |
| POST | /api/testcases/combine | 多用例组合为新用例（复制式拼接，段间自动串接） |
| POST | /api/testcases/batch-move | 批量移动用例到指定分组（**挂集合根**；project_id 视角分流跨系统用例） |
| POST | /api/testcases/reorder | 组内拖拽重排用例（**挂集合根**） |
| GET | /api/testcases/{case_id} | 用例详情 |
| PUT | /api/testcases/{case_id} | 更新用例 |
| DELETE | /api/testcases/{case_id} | 删除用例 |
| POST | /api/testcases/{case_id}/copy | 复制用例 |
| PUT | /api/testcases/{case_id}/dataset-binding | 绑定数据集（多选整体替换） |
| PUT | /api/testcases/{case_id}/project-env | 设置跨系统用例在指定项目视角的执行环境 |
| PUT | /api/testcases/{case_id}/nodes/{node_id}/contract-template | 节点级契约模板绑定（null = 解绑回全量口径） |
| POST | /api/testcases/{case_id}/scan-split | 拆分前置扫描（返回跨界变量清单，确认后再拆） |
| POST | /api/testcases/{case_id}/split | 执行拆分（抽离节点 + 相关边 + 节点配置到新用例，原用例收缩） |
| GET | /api/case-groups | 用例分组列表（树形） |
| POST | /api/case-groups | 新建用例分组 |
| PUT | /api/case-groups/{group_id} | 更新用例分组 |
| DELETE | /api/case-groups/{group_id} | 删除用例分组 |

## 执行方案 /api/plans（4 path / 7 operation）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/plans | 方案列表（新→旧；item_count 数据库端聚合，next_run_at 调度器回写） |
| POST | /api/plans | 新建方案 |
| GET | /api/plans/{plan_id} | 方案详情 |
| PUT | /api/plans/{plan_id} | 更新（基础字段 + 内嵌定时局部更新，定时变化同步调度器；清空用 schedule_off） |
| DELETE | /api/plans/{plan_id} | 删除方案 |
| PUT | /api/plans/{plan_id}/items | 成员整体替换（先全量校验再删旧插新；排序、成员级数据集多选 dataset_ids、run_count） |
| POST | /api/plans/{plan_id}/execute | 一键执行方案（先全量预检，任一成员不可执行 → 400；再按方案级并发并行发射） |

## 数据集 /api/datasets（6 path / 9 operation）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/datasets | 数据集列表（按用例维度，case_id 过滤；with_rows=1 带行） |
| POST | /api/datasets | 新建数据集 |
| GET | /api/datasets/{dataset_id} | 数据集详情 |
| PUT | /api/datasets/{dataset_id} | 更新数据集 |
| DELETE | /api/datasets/{dataset_id} | 删除数据集 |
| POST | /api/datasets/{dataset_id}/copy | 复制数据集（节点入参配置深拷贝，归属同用例） |
| GET | /api/datasets/{dataset_id}/params-view | 参数视图（按归属用例 DAG 节点组织，节点 tab 数据源） |
| PUT | /api/datasets/{dataset_id}/node-config | 保存单节点入参配置（整体替换该节点 params，含静态校验） |
| DELETE | /api/datasets/{dataset_id}/node-config/{node_id} | 清理悬空节点配置（画布节点已删，行内配置不再被执行） |

## 执行 /api（9 path / 9 operation；触发挂在 /api/testcases 下，记录在 /api/executions）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | /api/testcases/{case_id}/execute | 执行用例（异步：立即建记录返回「排队中」；队列满 429 `queue_full`，一条记录不留） |
| POST | /api/testcases/batch-execute | 批量执行（**严格用各用例自己绑定的环境，批次可混环境**；并发可配，1 即串行） |
| GET | /api/executions | 执行记录列表（limit/offset 默认 50/0，sort_by/order，状态/时间/方案等筛选，返回 `{items, total}`） |
| GET | /api/executions/stats | 近 N 天执行统计（days 1~365，默认 7；全量聚合口径） |
| DELETE | /api/executions/cleanup | 清理执行记录（**days 默认 30 且须 ≥1**；不带 project_id 仅管理员，带则管理员或项目创建人） |
| POST | /api/executions/steps/{step_id}/replay | 单步骤重放（按步骤快照定位接口、原环境重发，同口径跑提取与断言） |
| POST | /api/executions/{exec_id}/resume | 断点续跑（仅 failed/interrupted；编排结构指纹须与当前一致，从首个未成功节点起） |
| POST | /api/executions/{exec_id}/terminate | 手动终止（排队中从队列摘除；执行中收到取消信号后尽快退出） |
| GET | /api/executions/{exec_id} | 执行详情（含步骤与断言） |

## 报告 /api/reports（2 path / 2 operation）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/reports/executions/{exec_id} | 执行报告页数据（含 steps + assertions） |
| GET | /api/reports/executions/{exec_id}/export | 导出报告（**format=csv 或 html，默认 csv**；csv 为 Excel 兼容表格，html 为自包含单文件） |

## 定时任务 /api/schedules（3 path / 5 operation）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/schedules | 定时任务列表（project_id / case_id 过滤） |
| POST | /api/schedules | 新建定时任务 |
| PUT | /api/schedules/{schedule_id} | 更新定时任务 |
| DELETE | /api/schedules/{schedule_id} | 删除定时任务 |
| POST | /api/schedules/{schedule_id}/run | 立即执行一次（走定时同一路径，trigger_type=schedule；未真的触发时如实说明） |

## 字段字典 /api/field-dictionaries（4 path / 6 operation）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/field-dictionaries | 字段字典列表（project_id；keyword 搜 key / label） |
| POST | /api/field-dictionaries | 新增条目 |
| GET | /api/field-dictionaries/map | `{key: label}` 映射（前端运行时查询） |
| POST | /api/field-dictionaries/batch | 批量导入（覆盖式：同 key 更新 label，新 key 插入） |
| PUT | /api/field-dictionaries/{dict_id} | 更新条目 |
| DELETE | /api/field-dictionaries/{dict_id} | 删除条目 |

## 文件中心与分类 /api/files + /api/file-categories（8 path / 12 operation）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/files | 文件列表（project_id / category_id / keyword 过滤） |
| POST | /api/files/upload | 上传（multipart，单文件 ≤50MB；sha256 内容寻址，同项目同内容复用只加引用计数；类型按扩展名定，拒收 HTML/SVG 系） |
| GET | /api/files/{file_id} | 文件详情 |
| PUT | /api/files/{file_id} | 重命名 / 换分类 |
| DELETE | /api/files/{file_id} | **删一份引用**（还有副本只减计数并告知剩余；最后一份删记录；物理文件无任何记录指向才删） |
| GET | /api/files/{file_id}/download | 下载（返回原文件名） |
| GET | /api/files/{file_id}/preview | 预览（仅位图图片和 PDF 内嵌展示，其余含 SVG 返回 415） |
| POST | /api/files/batch-delete | 批量删除（条件 AND 组合；dry_run 预览命中数与样例；与单删同一引用语义，整批一个事务） |
| GET | /api/file-categories | 分类列表 |
| POST | /api/file-categories | 新建分类 |
| PUT | /api/file-categories/{category_id} | 更新分类 |
| DELETE | /api/file-categories/{category_id} | 删除分类（连同子分类；分类里还有文件拒绝 409） |

## API 密钥 /api/api-keys（2 path / 3 operation）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/api-keys | 密钥列表（按 project_id 过滤；密钥材料永不回显，只有 key_prefix 辨识） |
| POST | /api/api-keys | 创建密钥（member 即可；**明文 `fin_`+43 位只在本次响应返回一次**，丢失只能删旧建新；库存 sha256，密钥身份 = 创建人） |
| DELETE | /api/api-keys/{key_id} | 吊销密钥（本人自删；管理员 / 项目创建人可删本项目的任何密钥；删除即失效） |

## 操作日志 /api/operation-logs（管理员）（2 path / 2 operation）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/operation-logs | 查询（action / target_type / user_id / 时间范围筛选；limit 默认 100） |
| DELETE | /api/operation-logs/cleanup | 清理指定天数前的日志（days 默认 30，仅管理员） |

## 健康检查 /api/health（1 path / 1 operation）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/health | 免登录健康检查（db / scheduler / executor / pool / schema 状态；down → 503，degraded → 200） |

## 首页 /api/home（1 path / 1 operation）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/home/summary | 首页工作台聚合（一个接口替代多个重列表请求；days / project_id） |
