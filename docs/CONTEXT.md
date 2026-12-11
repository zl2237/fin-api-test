# CONTEXT.md · 领域词汇表

架构评审（improve-codebase-architecture）与日常开发共用的领域语言。新概念入册后，评审与代码讨论统一用这些词。

## 执行编排（execution launcher）

- **execution_launcher**（`services/execution_launcher.py`）：执行编排的深模块——数据集行展开 → 建记录 → 批量提交 → 聚合通知的唯一入口。调用方只有 executions 路由与 scheduler 两类；新触发来源调它即接入全部语义。
- **ExecutionSpec**（`runtime/execution.py`）：单条执行的提交规格（record id、用例 id、数据集行数据 dataset_row（`{"nodes": {...}}` 各节点入参配置）、断点续跑的 resume），`submit_batch_execution` 的参数契约。
- **ExecutionIO**（协议 `engine/events.py`，实现 `runtime/persistence.py` 的 `ExecutionStore`）：引擎与数据库之间的全部出口——落步骤、看库里的终止标志、取上传文件的记录；每个动作一个短会话。引擎不持有会话。
- **ExecutionOutcome / ResumePlan**（`engine/dag_executor.py`）：一次执行的结果（状态、摘要、结束时刻），由 `runtime/execution.py` 带条件地写回记录；续跑前定好的计划（从第几个节点起、起点有没有可重放的响应快照）。
- **LaunchPlan**：一个用例（× 执行次数轮）的发射计划；多个 plan 可平铺进一个批次专用线程池一次 `commit_launch`。
- **AggregateGroup**（聚合组）：一次数据集多行展开的失败聚合通知组——全部终态后只发一条汇总，组内每条抑制逐条通知。
- **批次专用池**：每次批量执行新建 `ThreadPoolExecutor(max_workers=concurrency)`，提交完即回收；与内部后台任务池（聚合通知等零散提交）互不复用。
- **replay_service**（`services/replay_service.py`）：报告页重放与断点续跑的编排层——`replay_step_once`（快照定位接口重发 + 同口径提取/断言 + replay_passed_at 打点）与 `resume_execution_async`（指纹校验 → 起点定位 → 交给执行主管排队续跑）。executions 路由只做参数解析与鉴权；两类动作共用「报告虚拟上下文 + 当前配置」口径。
- **plan_executor**（`services/plan_executor.py`）：执行方案（2026-10-28 套件收口承接）的唯一执行编排——并行组合（成员「选中数据集 × run_count」条记录 × 方案级 concurrency 并行；串行链/轮次/相邻传参已随 2026-11-12 B3 删链废止，跨系统链路改融合用例）。执行记录全量预建、plan_id 溯源。

## 请求组装（prepare_request）

- **prepare_request**（`engine/prepare_request.py`）：请求组装的深模块——四来源参数模型（2026-09-30 定案）的运行时执行核。参数取值来源单选（spec["source"]）：constant（手动常量，容器值内嵌 spec 递归解析）/ func（内置函数注册表）/ ref（上游引用，注册表取值）/ sql（参数级标量 SQL）。参数按 order_params 拓扑序逐个解析，结果按本节点命名空间注册（完整路径+末段别名）。旧「三层取值优先级（手动覆盖 > 套件注入 > 数据集域）」模型已废止。调用方仅 dag_executor。
- **param_resolver**（`engine/param_resolver.py`）：四来源解析的唯一定义点；`render_placeholders`（SQL 内 {{节点.变量}} 渲染）被 extractor / assertion_engine 复用。
- **RequestParts**：组装产物 dataclass（body / headers / file_fields）。

## 引擎原语（engine）

- **topo_order**（`engine/topo.py`）：DAG 拓扑序的唯一实现（Kahn + 节点 id 字典序入队），返回 (拓扑序, 环/断链未入序节点)。执行顺序（dag_executor）与收集口径（dataset_service 同名异值列取源头节点值）共用同一实现，入队稳定性两边同时生效。
- **set_nested_value**（`engine/nested_path.py`，原名 preprocessor.py）：点号路径嵌套取/设值的唯一实现（数字段索引已存在列表），body_builder 组装请求体与类型强转共用。
- **report_context**（`engine/report_context.py`）：报告虚拟上下文——从报告步骤拼装节点命名空间 seed 的唯一口径，重放与续跑共用；iter_body_paths（请求体路径展开）/iter_replay_paths（完整路径+末段别名、提取名优先）公开复用。
- **ExecutionSnapshot**（数据类型 `engine/snapshot.py`，加载 `runtime/snapshot.py`）：执行快照——开跑前把用例、环境、接口定义（含字段表）、节点配置、契约模板、跨项目的「项目 → 环境」映射读成不再变化的纯数据，引擎只读它。`load_execution_snapshot(db, case_id, env_id)` 固定几条查询。跨项目节点用哪个环境：显式绑定优先由执行器落实，「项目绑定 > 项目默认环境」在加载快照时解析定。文件中心的记录不在快照里（带文件字段的请求发请求时才去库里取）。
- **orchestration**（`engine/orchestration.py`）：编排结构指纹——断点续跑的结构级锁定（节点/边/接口绑定，刻意不含参数）；结构变则续跑拒绝。

## 数据集（dataset）

- **dataset_service**（`services/dataset_service.py`）：数据集域服务——数据集行展开（plan_case_expansion，execution_launcher 与执行方案共用）、节点配置增删、行数据读写。
- **行数据结构**：`{"nodes": {节点ID: {params: {body/headers: {参数路径: spec}}}}}`——各节点入参配置的唯一载体（2026-09-30「入参收敛到数据集行」定案）；DagExecutor._resolve_param_config 消费。旧「变量池」模型（sync_case_variable_pool 入池/驱逐、池一键一值一形约束）已随定案整体删除。

## crud 域拆分

- **crud/versions**（`crud/versions.py`）：项目版本域——快照（snapshot）/对比（diff）/回滚（rollback）一文件自洽。回滚是**原地恢复**：还在的接口 / 用例 / 分组就地改回快照的内容、id 不变，快照里没有的才删、有而没有的才建；数据集、定时任务、方案成员、跨项目绑定、执行记录因此不用删了重建，画布里的接口 id 按映射跟过去。先按 id 配对、再按业务键配（老快照的 id 对不上）。开始前先拒绝三种情况（别的项目的用例绑着版本里没有的接口 / 模板、还有执行没结束、接口编码被别的项目占用），「回滚前自动快照」和恢复在同一笔事务里。对外经 crud 包显式 re-export（`crud.rollback_project_version` 等）。

## 通知（notifier）

- **notifier**（`services/notifier.py`）：企微通知的深模块——取数（执行人/项目名、环境/数据集名）与门控（webhook 存在性 + enable_on_success/enable_on_failure 开关及默认值）都只在模块内部定义，调用方只交对象与 id，不替通知查表。窄接口两个：`send_notify(db, env, case, record)`（单条）、`send_batch_notify(db, env_id, dataset_id, records, case_name)`（数据集聚合）。
- **_send_wecom**：门控 + 发送单点，单条与聚合通知共用；改通知开关语义只改这里。
- **send_plan_notify**（`services/notifier.py`）：执行方案的全部成员到终态后发一条汇总通知；等待侧在 `plan_executor.py`；门控统一在 notifier 模块内。

## 前端

- **useGroupMasterDetail**（`composables/useGroupMasterDetail.ts`）：分组管理骨架的 master-detail 状态机——左导航选中态（分组消失回「全部」）、子树聚合视图判定、右侧详情取数/分页、el-table 实例登记（互斥勾选 clearOthers 注入点）、SortableJS 组内行拖拽绑定（含卸载清理）。挂在 useGroupedTable 之上，ApiManage / CaseList 共用；视图只注入取数与拖拽落点持久化。
- **GroupManageDialog**（`components/GroupManageDialog.vue`）：分组管理弹窗——新增/重命名/删除/拖拽层级保存收敛在组件内，CRUD API 经 props 注入（apiGroupApi / caseGroupApi），变更后 emit('changed', kind) 由父视图重载。
- **BatchMoveDialog**（`components/BatchMoveDialog.vue`）：批量移动弹窗——目标选择（id=0 = 未分组→null）、loading 与报错自持，移动逻辑经 props.move 注入（成功 resolve 自关，失败 throw 保持打开）。
- **expandStorageKey**（`composables/useGroupTree.ts`）：展开记忆持久化 key 的唯一约定点；视图自定义虚拟节点（如 DatasetManage 的未分组 -1）复用同一存储。
- **ScheduleDialog**（`components/ScheduleDialog.vue`）：定时任务自治弹窗——列表展示、CRUD 六操作（新增/编辑/启停/立即执行/删除）与表单状态全在组件内走 scheduleApi，变更后 emit('changed') 由父视图重载列表；父视图只持"当前用例 + 开合态"和列表数据。
- **DataDrivenRunDialog**（`components/DataDrivenRunDialog.vue`）：数据集执行弹窗——数据集多选（datasetIds），确认时 emit('confirm', { datasetIds })，父视图按选中数据集并行各执行一次（单套数据语义）；执行编排（runner/favicon/router）留在父视图。
- **BatchRunDialog**（`components/BatchRunDialog.vue`）：批量执行配置弹窗——每用例次数/并发数配置与打开时重置（全 1 / 4）自治，纯 UI 无 API；确认时 emit('confirm', { caseIds, counts, concurrency })，提交与轮询编排在父视图。
- **ApiError**（`api/index.ts`）：API 错误契约——axios 拦截器把一切失败（HTTP 错误/blob 响应/网络错误）规整为 ApiError，message 必为后端 detail；调用方 catch 只读 `e.message`。
- **响应类型别名**（`api/index.ts`）：User/Project/ApiGroup/CaseGroup/OperationLog/FieldDictionary/FileCategory/TestFile 等直接取 `components['schemas'][...]`（OpenAPI 生成物，后端 Pydantic 单一事实源）；Environment/ApiDef/TestCase/记录族/DataSet 族等手写（承载生成物无法表达的嵌套结构与领域 union）。
- **useExecutionRunner**（`composables/useExecutionRunner.ts`）：执行轮询的深模块——定时器注册表、卸载清理、间隔/超时策略、favicon 三态、结果提示单点管理，轮询间隔与超时阈值集中定义。窄接口三个：`runWithFeedback`（单用例完整体验）、`pollUntilDone`（纯轮询到终态）、`refreshWhileRunning`（running 态自刷新）。
- **execStatusType / execStatusText**（`utils/format.ts`）：执行状态 → 标签色/中文文案的唯一映射，各视图以 `as statusType/statusText` 别名引入。
- **useRefGroups**（`composables/useRefGroups.ts`）：引用候选分组的唯一构建点——selfParamPaths（本节点参数路径）、upstreamNodeIds（上游节点序）、buildRefGroups（RefGraphCtx 数据源注入）；CaseDesigner 的本节点提取变量经 extraGroups 注入，与 SQL 引用菜单同源。
- **useSqlInsert / SqlCell**（`composables/useSqlInsert.ts` + `components/SqlCell.vue`）：SQL 编辑域光标处插入 `{{节点.变量}}` 占位的唯一实现——PostExtractTable / AssertionTable / ParamSourceForm 三处共用（ParamSourceForm 菜单布局不同，只复用 composable 不硬套 SqlCell）。
- **ImportJsonDialog**（`components/ImportJsonDialog.vue`）：粘贴导入域——JSON / 表单串 / cURL 三格式自动识别（识别与解析纯函数在 `utils/importPayload.ts` 的 parseImportText，表单串保持扁平方括号 key 与表单类请求参数路径口径一致）；getByPath/flattenLeaves/matchesWildcard/canonPath 收敛在组件内，emit('apply', body, replaced, added) 由父视图消费。
- **ReplayDialog**（`components/ReplayDialog.vue`）：报告页节点重放弹窗——props {visible, stepId, initialBody}，emit('replayed', passed)；开合重置与样式与报告页一致。
- **copyText**（`utils/clipboard.ts`）：剪贴板写入的统一收口（报告/数据集等复制动作共用）。
