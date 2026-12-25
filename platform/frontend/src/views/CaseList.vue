<template>
  <div class="page">
    <div class="page-head">
      <div class="head-left">
        <span class="page-title">用例管理</span>
        <el-button type="primary" @click="openCreate">+ 新建用例</el-button>
        <el-dropdown style="margin-left: 12px" @command="(fmt: string) => onExport(fmt as 'excel' | 'json')">
          <el-button>
            导出<el-icon class="el-icon--right"><ArrowDown /></el-icon>
          </el-button>
          <template #dropdown>
            <el-dropdown-menu>
              <el-dropdown-item command="excel">Excel 简表</el-dropdown-item>
              <el-dropdown-item command="json">JSON 全量</el-dropdown-item>
            </el-dropdown-menu>
          </template>
        </el-dropdown>
        <el-button style="margin-left: 12px" @click="importVisible = true">导入</el-button>
      </div>
      <div class="head-right">
        <el-select
          v-model="filterCreator"
          style="width: 140px"
          placeholder="创建人"
          clearable
          filterable
          @change="load"
        >
          <el-option v-for="u in users" :key="u.id" :label="u.name" :value="u.id" />
        </el-select>
        <el-select
          v-model="filterUpdater"
          style="width: 140px"
          placeholder="更新人"
          clearable
          filterable
          @change="load"
        >
          <el-option v-for="u in users" :key="u.id" :label="u.name" :value="u.id" />
        </el-select>
        <el-input v-model="keyword" style="width: 240px" placeholder="搜索用例（名称 / ID / 描述）" clearable>
          <template #prefix><el-icon><Search /></el-icon></template>
        </el-input>
      </div>
    </div>

    <!-- 批量操作条：仅在有选中时浮现（与接口管理一致），未选中不占空间 -->
    <Transition name="bulk-bar">
      <div v-if="selectedCaseIds.length" class="bulk-bar">
        <span class="bulk-count">已选 {{ selectedCaseIds.length }} 项</span>
        <el-button size="small" @click="onBatchMove">移动到分组</el-button>
        <el-button
          size="small"
          type="success"
          :disabled="batchRunning"
          :loading="batchRunning"
          @click="onBatchRun"
        >批量执行</el-button>
        <el-button size="small" :disabled="selectedCaseIds.length < 2" @click="openCombine">组合</el-button>
        <el-button size="small" text @click="clearAllTables()">取消选择</el-button>
      </div>
    </Transition>

    <!-- 左分组导航 + 右组内列表（master-detail）；页面级加载遮罩 -->
    <div v-loading="loading" class="group-layout">
      <aside class="group-side">
        <div
          class="side-node"
          :class="{ on: selectedRowKey === 'all' }"
          @click="selectedRowKey = 'all'"
        >
          <el-icon class="group-icon"><Folder /></el-icon>
          <span class="side-name">全部用例</span>
          <span class="side-cnt">{{ filteredList.length }}</span>
        </div>
        <div
          v-for="row in visibleGroupRows"
          :key="row.key"
          class="side-node"
          :class="{ on: selectedRowKey === row.key }"
          :style="{ paddingLeft: 10 + row.depth * 14 + 'px' }"
          @click="onSideNodeClick(row)"
        >
          <el-tooltip
            v-if="hasChildGroups(row.groupId)"
            content="展开/折叠子分组"
            placement="top"
          >
            <el-icon
              class="expand-icon"
              :class="{ expanded: isGroupExpanded(row.groupId!) }"
              @click.stop="onToggleGroup(row)"
            ><CaretRight /></el-icon>
          </el-tooltip>
          <span v-else class="expand-spacer" />
          <EllipsisTip class="side-name" :text="row.name" />
          <span class="side-cnt">{{ row.isUngrouped ? casesOf(null).length : countCasesWithDescendants(row.groupId!) }}</span>
        </div>
        <div class="side-foot">
          <el-button size="small" @click="showGroupDialog = true">分组管理</el-button>
        </div>
      </aside>

      <div class="group-main">
        <!-- 分组树加载失败：列表照常可用，只在上方提示 + 重试（不能顶掉列表） -->
        <div v-if="groupsError" class="app-load-error" style="margin-bottom: 12px">
          <el-icon><WarningFilled /></el-icon>
          <span>{{ groupsError }}</span>
          <el-button size="small" @click="reloadAll">重试</el-button>
        </div>

        <!-- 列表加载失败：整块换成内联错误块 + 重试（不用 toast 一闪而过） -->
        <div v-if="listError" class="app-load-error">
          <el-icon><WarningFilled /></el-icon>
          <span>{{ listError }}</span>
          <el-button size="small" @click="reloadAll">重试</el-button>
        </div>

        <EmptyState v-else-if="!loading && !list.length" description="暂无用例">
          <div class="empty-actions">
            <el-button type="primary" @click="openCreate">+ 新建用例</el-button>
            <el-button text @click="router.push('/apis')">先去管理接口</el-button>
          </div>
        </EmptyState>

        <!-- 全部用例视图（跨分组平铺，无拖拽把手：跨组顺序无持久化语义） -->
        <template v-else-if="selectedRowKey === 'all'">
          <div class="main-head">
            <span class="main-title">全部用例</span>
            <span class="group-count">{{ filteredList.length }}</span>
          </div>
          <el-table
            :data="allPaged"
            size="small"
            stripe
            row-key="id"
            @sort-change="onSortChange"
            @selection-change="(sel: any[]) => onSelectionChange('all', sel)"
          >
            <el-table-column type="selection" width="42" />
            <el-table-column prop="id" label="ID" width="70" sortable="custom" />
            <el-table-column prop="name" label="用例名称" min-width="180" show-overflow-tooltip sortable="custom">
              <template #default="{ row }">
                <el-tooltip v-if="scheduleMark(row.id)" :content="scheduleMarkText(row.id)" placement="top">
                  <el-icon class="schedule-mark" :class="{ 'is-disabled': scheduleMark(row.id) === 'disabled' }"><Timer /></el-icon>
                </el-tooltip>{{ row.name }}
                <!-- 跨系统用例徽标：节点引用了其它项目接口（派生归属>1），tooltip 列出涉及项目 -->
                <el-tooltip
                  v-if="(row.involved_project_ids?.length || 0) > 1"
                  :content="`涉及系统：${involvedProjectNames(row)}`"
                  placement="top"
                  popper-class="app-tip"
                >
                  <el-tag size="small" effect="plain" class="cross-mark">跨系统</el-tag>
                </el-tooltip>
              </template>
            </el-table-column>
            <el-table-column label="节点数" width="90">
              <template #default="{ row }">{{ row.dag_config?.nodes?.length || 0 }}</template>
            </el-table-column>
            <el-table-column label="执行环境" width="170">
              <template #default="{ row }">
                <!-- 跨系统用例（非原生视角）：选当前项目的环境，仅作用于属于本项目的节点 -->
                <div v-if="isCrossView(row)" class="env-cross-cell">
                  <el-tooltip
                    content="跨系统用例：此处环境仅作用于属于当前项目的节点；清空=用该项目默认环境"
                    placement="top"
                    popper-class="app-tip"
                  >
                    <el-select
                      :model-value="row.env_id ?? undefined"
                      size="small"
                      clearable
                      :placeholder="row.env_name || '未配置'"
                      class="env-bind-select"
                      @change="(v: any) => onCrossEnvChange(row, v || null)"
                      @clear="() => onCrossEnvChange(row, null)"
                    >
                      <!-- 选项与选中回显都带环境色点：测试/预发/生产一眼可辨（与执行记录同源） -->
                      <el-option v-for="e in store.environments" :key="e.id" :label="e.name" :value="e.id">
                        <EnvBadge :name="e.name" :id="e.id" />
                      </el-option>
                      <template #label="{ label, value }">
                        <EnvBadge :name="label" :id="value" />
                      </template>
                    </el-select>
                  </el-tooltip>
                  <el-tag
                    v-if="row.env_source === 'default'"
                    size="small"
                    effect="plain"
                    type="info"
                    class="env-default-tag"
                  >默认</el-tag>
                </div>
                <el-select
                  v-else
                  :model-value="row.env_id ?? undefined"
                  size="small"
                  placeholder="未绑定"
                  class="env-bind-select"
                  @change="(v: number) => onEnvChange(row, v)"
                >
                  <!-- 选项与选中回显都带环境色点：测试/预发/生产一眼可辨（与执行记录同源） -->
                  <el-option v-for="e in store.environments" :key="e.id" :label="e.name" :value="e.id">
                    <EnvBadge :name="e.name" :id="e.id" />
                  </el-option>
                  <template #label="{ label, value }">
                    <EnvBadge :name="label" :id="value" />
                  </template>
                </el-select>
              </template>
            </el-table-column>
            <el-table-column prop="description" label="描述" min-width="160" show-overflow-tooltip>
              <template #default="{ row }">{{ row.description || '—' }}</template>
            </el-table-column>
            <el-table-column prop="last_exec_at" label="最近执行" width="120" sortable="custom">
              <template #default="{ row }">
                <el-tooltip v-if="row.last_exec_at" :content="formatTime(row.last_exec_at)" placement="top" popper-class="app-tip">
                  <span>{{ formatRelativeTime(row.last_exec_at) }}</span>
                </el-tooltip>
                <span v-else class="last-exec-none">从未执行</span>
              </template>
            </el-table-column>
            <el-table-column prop="last_exec_status" label="执行结果" width="90" align="center" sortable="custom">
              <template #default="{ row }">
                <el-tag v-if="row.last_exec_status" size="small" :type="execStatusType(row.last_exec_status)" effect="light">
                  {{ execStatusText(row.last_exec_status) }}
                </el-tag>
                <span v-else>—</span>
              </template>
            </el-table-column>
            <el-table-column prop="updated_at" label="更新时间" width="120" sortable="custom">
              <template #default="{ row }">
                <el-tooltip :content="formatTime(row.updated_at)" placement="top" popper-class="app-tip">
                  <span>{{ formatRelativeTime(row.updated_at) }}</span>
                </el-tooltip>
              </template>
            </el-table-column>
            <el-table-column label="创建人" width="100" align="center">
              <template #default="{ row }">{{ row.created_by_name || '—' }}</template>
            </el-table-column>
            <el-table-column label="更新人" width="100" align="center">
              <template #default="{ row }">{{ row.updated_by_name || '—' }}</template>
            </el-table-column>
            <el-table-column label="操作" width="170" fixed="right">
              <template #default="{ row }">
                <el-tooltip content="编排" placement="top">
                  <el-button link type="primary" size="small" :icon="EditPen" aria-label="编排用例" @click="goDesign(row)" />
                </el-tooltip>
                <el-tooltip content="执行本行用例；勾选多行后按 Ctrl+Enter 从第一个勾选项开始执行" placement="top">
                  <el-button link type="success" size="small" :icon="VideoPlay" aria-label="执行本行用例" @click="runCase(row)" />
                </el-tooltip>
                <el-tooltip :content="(row.bound_dataset_ids || []).length ? '已绑定数据集（可多选），点击调整' : '绑定数据集启用数据集执行'" placement="top">
                  <el-button link :type="(row.bound_dataset_ids || []).length ? 'warning' : 'primary'" size="small" :icon="Grid" aria-label="数据集绑定" @click="openBind(row)" />
                </el-tooltip>
                <!-- 低频操作收纳：报告/定时/复制/删除；tooltip 须在 dropdown 外层，嵌进默认插槽会破坏 click 触发器 -->
                <el-tooltip content="更多操作（报告/定时/复制/删除）" placement="top">
                  <el-dropdown trigger="click" @command="(cmd: string) => onRowCommand(cmd, row)">
                    <el-button link type="primary" size="small" :icon="MoreFilled" aria-label="更多操作" />
                    <template #dropdown>
                      <el-dropdown-menu>
                        <el-dropdown-item command="report">查看报告</el-dropdown-item>
                        <el-dropdown-item command="schedule">定时任务</el-dropdown-item>
                        <el-dropdown-item command="copy">复制用例</el-dropdown-item>
                        <el-dropdown-item command="remove" divided>删除用例</el-dropdown-item>
                      </el-dropdown-menu>
                    </template>
                  </el-dropdown>
                </el-tooltip>
              </template>
            </el-table-column>
          </el-table>
          <div class="pagination-wrap">
            <el-pagination
              small
              background
              :current-page="allPage"
              :page-size="pageSize"
              :total="filteredList.length"
              :page-sizes="[10, 20, 50, 100]"
              layout="total, sizes, prev, pager, next"
              @current-change="(p: number) => onPageChange('all', p)"
              @size-change="onPageSizeChange"
            />
          </div>
        </template>

        <!-- 选中分组视图：单表 + 组内分页/勾选/拖拽（沿用 composable 按 key 驱动） -->
        <template v-else-if="selectedRow">
          <div class="main-head">
            <span class="main-title">{{ selectedRow.name }}</span>
            <span class="group-count">{{ selectedRow.isUngrouped ? casesOf(null).length : countCasesWithDescendants(selectedRow.groupId!) }}</span>
          </div>
          <el-table
            v-if="selectedCases.length"
            :ref="(el: any) => setTableRef(selectedRow?.key, el)"
            :data="selectedPaged"
            size="small"
            stripe
            row-key="id"
            @sort-change="onSortChange"
            @selection-change="(sel: any[]) => onSelectionChange(selectedRow!.key, sel)"
          >
            <el-table-column type="selection" width="42" :reserve-selection="true" />
            <el-table-column width="36" align="center">
              <template #default>
                <!-- 父分组视图是跨组聚合列表，顺序无持久化语义，不提供拖拽；
                     列排序激活时组内顺序≠sort_order 序，拖拽保存会错位，同样隐藏把手 -->
                <el-tooltip
                  v-if="!isSubtreeView && !sortProp"
                  content="拖拽排序"
                  placement="top"
                  popper-class="app-tip"
                >
                  <el-icon class="drag-handle"><Rank /></el-icon>
                </el-tooltip>
              </template>
            </el-table-column>
            <el-table-column prop="id" label="ID" width="70" sortable="custom" />
            <el-table-column prop="name" label="用例名称" min-width="180" show-overflow-tooltip sortable="custom">
              <template #default="{ row }">
                <el-tooltip v-if="scheduleMark(row.id)" :content="scheduleMarkText(row.id)" placement="top">
                  <el-icon class="schedule-mark" :class="{ 'is-disabled': scheduleMark(row.id) === 'disabled' }"><Timer /></el-icon>
                </el-tooltip>{{ row.name }}
                <!-- 跨系统用例徽标：节点引用了其它项目接口（派生归属>1），tooltip 列出涉及项目 -->
                <el-tooltip
                  v-if="(row.involved_project_ids?.length || 0) > 1"
                  :content="`涉及系统：${involvedProjectNames(row)}`"
                  placement="top"
                  popper-class="app-tip"
                >
                  <el-tag size="small" effect="plain" class="cross-mark">跨系统</el-tag>
                </el-tooltip>
              </template>
            </el-table-column>
            <el-table-column label="节点数" width="90">
              <template #default="{ row }">{{ row.dag_config?.nodes?.length || 0 }}</template>
            </el-table-column>
            <el-table-column label="执行环境" width="170">
              <template #default="{ row }">
                <!-- 跨系统用例（非原生视角）：选当前项目的环境，仅作用于属于本项目的节点 -->
                <div v-if="isCrossView(row)" class="env-cross-cell">
                  <el-tooltip
                    content="跨系统用例：此处环境仅作用于属于当前项目的节点；清空=用该项目默认环境"
                    placement="top"
                    popper-class="app-tip"
                  >
                    <el-select
                      :model-value="row.env_id ?? undefined"
                      size="small"
                      clearable
                      :placeholder="row.env_name || '未配置'"
                      class="env-bind-select"
                      @change="(v: any) => onCrossEnvChange(row, v || null)"
                      @clear="() => onCrossEnvChange(row, null)"
                    >
                      <!-- 选项与选中回显都带环境色点：测试/预发/生产一眼可辨（与执行记录同源） -->
                      <el-option v-for="e in store.environments" :key="e.id" :label="e.name" :value="e.id">
                        <EnvBadge :name="e.name" :id="e.id" />
                      </el-option>
                      <template #label="{ label, value }">
                        <EnvBadge :name="label" :id="value" />
                      </template>
                    </el-select>
                  </el-tooltip>
                  <el-tag
                    v-if="row.env_source === 'default'"
                    size="small"
                    effect="plain"
                    type="info"
                    class="env-default-tag"
                  >默认</el-tag>
                </div>
                <el-select
                  v-else
                  :model-value="row.env_id ?? undefined"
                  size="small"
                  placeholder="未绑定"
                  class="env-bind-select"
                  @change="(v: number) => onEnvChange(row, v)"
                >
                  <!-- 选项与选中回显都带环境色点：测试/预发/生产一眼可辨（与执行记录同源） -->
                  <el-option v-for="e in store.environments" :key="e.id" :label="e.name" :value="e.id">
                    <EnvBadge :name="e.name" :id="e.id" />
                  </el-option>
                  <template #label="{ label, value }">
                    <EnvBadge :name="label" :id="value" />
                  </template>
                </el-select>
              </template>
            </el-table-column>
            <el-table-column prop="description" label="描述" min-width="160" show-overflow-tooltip>
              <template #default="{ row }">{{ row.description || '—' }}</template>
            </el-table-column>
            <el-table-column prop="last_exec_at" label="最近执行" width="120" sortable="custom">
              <template #default="{ row }">
                <el-tooltip v-if="row.last_exec_at" :content="formatTime(row.last_exec_at)" placement="top" popper-class="app-tip">
                  <span>{{ formatRelativeTime(row.last_exec_at) }}</span>
                </el-tooltip>
                <span v-else class="last-exec-none">从未执行</span>
              </template>
            </el-table-column>
            <el-table-column prop="last_exec_status" label="执行结果" width="90" align="center" sortable="custom">
              <template #default="{ row }">
                <el-tag v-if="row.last_exec_status" size="small" :type="execStatusType(row.last_exec_status)" effect="light">
                  {{ execStatusText(row.last_exec_status) }}
                </el-tag>
                <span v-else>—</span>
              </template>
            </el-table-column>
            <el-table-column prop="updated_at" label="更新时间" width="120" sortable="custom">
              <template #default="{ row }">
                <el-tooltip :content="formatTime(row.updated_at)" placement="top" popper-class="app-tip">
                  <span>{{ formatRelativeTime(row.updated_at) }}</span>
                </el-tooltip>
              </template>
            </el-table-column>
            <el-table-column label="创建人" width="100" align="center">
              <template #default="{ row }">{{ row.created_by_name || '—' }}</template>
            </el-table-column>
            <el-table-column label="更新人" width="100" align="center">
              <template #default="{ row }">{{ row.updated_by_name || '—' }}</template>
            </el-table-column>
            <el-table-column label="操作" width="170" fixed="right">
              <template #default="{ row }">
                <el-tooltip content="编排" placement="top">
                  <el-button link type="primary" size="small" :icon="EditPen" aria-label="编排用例" @click="goDesign(row)" />
                </el-tooltip>
                <el-tooltip content="执行本行用例；勾选多行后按 Ctrl+Enter 从第一个勾选项开始执行" placement="top">
                  <el-button link type="success" size="small" :icon="VideoPlay" aria-label="执行本行用例" @click="runCase(row)" />
                </el-tooltip>
                <el-tooltip :content="(row.bound_dataset_ids || []).length ? '已绑定数据集（可多选），点击调整' : '绑定数据集启用数据集执行'" placement="top">
                  <el-button link :type="(row.bound_dataset_ids || []).length ? 'warning' : 'primary'" size="small" :icon="Grid" aria-label="数据集绑定" @click="openBind(row)" />
                </el-tooltip>
                <!-- 低频操作收纳：报告/定时/复制/删除；tooltip 须在 dropdown 外层，嵌进默认插槽会破坏 click 触发器 -->
                <el-tooltip content="更多操作（报告/定时/复制/删除）" placement="top">
                  <el-dropdown trigger="click" @command="(cmd: string) => onRowCommand(cmd, row)">
                    <el-button link type="primary" size="small" :icon="MoreFilled" aria-label="更多操作" />
                    <template #dropdown>
                      <el-dropdown-menu>
                        <el-dropdown-item command="report">查看报告</el-dropdown-item>
                        <el-dropdown-item command="schedule">定时任务</el-dropdown-item>
                        <el-dropdown-item command="copy">复制用例</el-dropdown-item>
                        <el-dropdown-item command="remove" divided>删除用例</el-dropdown-item>
                      </el-dropdown-menu>
                    </template>
                  </el-dropdown>
                </el-tooltip>
              </template>
            </el-table-column>
          </el-table>
          <EmptyState v-else-if="!loading" :image-size="80" description="该分组暂无用例" />
          <div v-if="selectedCases.length" class="pagination-wrap">
            <el-pagination
              small
              background
              :current-page="pageMap[String(selectedRow!.key)] || 1"
              :page-size="pageSize"
              :total="selectedCases.length"
              :page-sizes="[10, 20, 50, 100]"
              layout="total, sizes, prev, pager, next"
              @current-change="(p: number) => onPageChange(selectedRow!.key, p)"
              @size-change="onPageSizeChange"
            />
          </div>
        </template>
      </div>
    </div>

    <!-- 新建用例弹窗 -->
    <el-dialog v-model="dialogVisible" title="新建用例" width="420px" align-center :close-on-click-modal="false">
      <el-form ref="createFormRef" :model="form" :rules="createRules" label-width="80px">
        <el-form-item label="名称" prop="name">
          <el-input v-model="form.name" placeholder="创建订单-冒烟" />
        </el-form-item>
        <el-form-item label="执行环境" prop="env_id">
          <el-select v-model="form.env_id" placeholder="选择执行环境（执行时严格使用）" style="width: 100%">
            <el-option v-for="e in store.environments" :key="e.id" :label="e.name" :value="e.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="分组">
          <el-tree-select
            v-model="form.group_id"
            :data="treeSelectData"
            node-key="id"
            :props="treeProps"
            placeholder="选择分组"
            clearable
            check-strictly
            style="width: 100%"
          />
        </el-form-item>
        <el-form-item label="描述">
          <el-input v-model="form.description" type="textarea" :rows="2" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="creating" @click="onCreate">创建</el-button>
      </template>
    </el-dialog>

    <!-- 分组管理弹窗（多级：el-tree 拖拽调整层级与顺序；CRUD 与拖拽保存收敛在组件内） -->
    <GroupManageDialog
      v-model="showGroupDialog"
      title="用例分组管理"
      :tree-data="treeSelectData"
      :api="caseGroupApi"
      :project-id="store.currentProjectId"
      item-word="用例"
      @changed="onGroupsChanged"
    />

    <!-- 批量移动弹窗（目标选择与移动执行收敛在组件内，成功后自关） -->
    <BatchMoveDialog
      v-model="batchMoveVisible"
      :count="selectedCaseIds.length"
      :tree-data="treeSelectWithUngrouped"
      item-word="用例"
      :move="doBatchMove"
    />

    <!-- 批量执行配置弹窗：逐用例设置执行次数 + 并发数（配置 UI 收敛在组件，执行编排在父视图） -->
    <BatchRunDialog v-model="batchRunVisible" :items="batchRunItems" @confirm="confirmBatchRun" />

    <!-- 用例导入弹窗：上传/粘贴导出 JSON → 预演 → 确认（接口按 method+path 复用，缺则补建） -->
    <CaseImportDialog
      v-model="importVisible"
      :project-id="store.currentProjectId!"
      :tree-data="treeSelectWithUngrouped"
      :envs="store.environments"
      @imported="onImported"
    />

    <!-- 组合弹窗：拖拽调整拼接顺序（自上而下依次执行），复制式生成新用例
         （不影响原用例）；前段提取的变量后段可直接引用 -->
    <el-dialog v-model="combineVisible" title="组合用例" width="540px" align-center :close-on-click-modal="false">
      <div ref="combineListRef" class="combine-list">
        <div v-for="c in combineItems" :key="c.id" class="combine-item">
          <el-tooltip content="拖拽排序" placement="top" popper-class="app-tip">
            <el-icon class="drag-handle"><Rank /></el-icon>
          </el-tooltip>
          <el-tooltip :content="c.name" placement="top" popper-class="app-tip">
            <span class="combine-name">{{ c.name }}</span>
          </el-tooltip>
          <span class="combine-nodes">{{ c.dag_config?.nodes?.length || 0 }} 节点</span>
        </div>
      </div>
      <el-form :model="combineForm" label-width="90px" style="margin-top: 14px">
        <el-form-item label="新用例名" required>
          <el-input v-model="combineForm.name" placeholder="如：冒烟全流程组合" maxlength="200" />
        </el-form-item>
        <el-form-item label="分组">
          <el-tree-select
            v-model="combineForm.group_id"
            :data="treeSelectData"
            node-key="id"
            :props="treeProps"
            placeholder="选择分组"
            clearable
            check-strictly
            style="width: 100%"
          />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="combineVisible = false">取消</el-button>
        <el-button type="primary" :loading="combineLoading" @click="confirmCombine">组合生成</el-button>
      </template>
    </el-dialog>

    <!-- 定时任务弹窗（自治子系统：列表+表单+增删改启停/立即执行收敛在组件内；环境随用例绑定） -->
    <ScheduleDialog
      v-model="scheduleVisible"
      :case-item="scheduleCase"
      :schedules="caseSchedules"
      @changed="loadSchedules"
    />

    <!-- 绑定数据集（多选：bound 集合整体替换，执行 = 勾选项各展开一次） -->
    <el-dialog v-model="bindVisible" title="绑定数据集" width="480px">
      <div class="bind-tip">
        未勾选任何项无法数据集执行；数据集按用例隔离（仅本用例名下可选），多场景勾多个
      </div>
      <el-select v-model="bindDatasetIds" multiple collapse-tags collapse-tags-tooltip placeholder="勾选数据集（可多选）" style="width: 100%">
        <el-option v-for="d in projectDatasets" :key="d.id" :label="`${d.name}（${Object.keys(d.rows?.[0]?.data?.nodes || {}).length} 个节点入参）`" :value="d.id" />
      </el-select>
      <div v-if="!projectDatasets.length" class="bind-empty">
        该用例暂无数据集（数据集为用例私有），
        <el-button link type="primary" @click="router.push('/datasets')">去创建</el-button>
      </div>
      <template #footer>
        <el-button @click="bindVisible = false">取消</el-button>
        <el-button type="primary" :loading="bindSaving" @click="saveBind">保存</el-button>
      </template>
    </el-dialog>

    <!-- 数据集执行确认面板（数据集多选收敛在组件，执行编排在父视图） -->
    <DataDrivenRunDialog
      v-model="ddVisible"
      :case-item="ddCase"
      :datasets="projectDatasets"
      @confirm="confirmDataDrivenRun"
    />
  </div>
</template>

<script setup lang="ts">
import { ref, computed, watch, onMounted, onUnmounted, nextTick, toRef } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox, type FormInstance, type FormRules } from 'element-plus'
import Sortable from 'sortablejs'
import { Rank, Folder, CaretRight, Search, WarningFilled, Timer, ArrowDown, EditPen, VideoPlay, Grid, MoreFilled } from '@element-plus/icons-vue'
import { caseApi, caseGroupApi, userApi, scheduleApi, datasetApi, type TestCase, type CaseGroup, type SimpleUser, type TestSchedule, type DataSet } from '@/api'
import { useAppStore } from '@/stores'
import { formatTime, formatRelativeTime, execStatusText, execStatusType, execStatusRank, fileTimestamp } from '@/utils/format'
import { useGroupedTable, setGroupSwitchNotifier } from '@/composables/useGroupedTable'
import { useGroupMasterDetail } from '@/composables/useGroupMasterDetail'
import GroupManageDialog from '@/components/GroupManageDialog.vue'
import BatchMoveDialog from '@/components/BatchMoveDialog.vue'
import CaseImportDialog from '@/components/CaseImportDialog.vue'
import ScheduleDialog from '@/components/ScheduleDialog.vue'
import DataDrivenRunDialog from '@/components/DataDrivenRunDialog.vue'
import BatchRunDialog from '@/components/BatchRunDialog.vue'
import { useFaviconStatus } from '@/composables/useFaviconStatus'
import { useExecutionRunner } from '@/composables/useExecutionRunner'
import { debounce } from '@/utils/ui'
import { useClientSort } from '@/composables/useClientSort'
import { useLoadErrors } from '@/composables/useLoadErrors'
import EllipsisTip from '@/components/EllipsisTip.vue'
import EnvBadge from '@/components/EnvBadge.vue'
import EmptyState from '@/components/EmptyState.vue'

const favicon = useFaviconStatus()

const store = useAppStore()
const router = useRouter()

// 执行轮询统一走 useExecutionRunner（定时器注册/卸载清理/超时策略单点管理）
const runner = useExecutionRunner()
const list = ref<TestCase[]>([])
const { listError, groupsError, resetList, failList, failGroups, clearGroups } = useLoadErrors()
const groups = ref<CaseGroup[]>([])
const users = ref<SimpleUser[]>([])
const filterCreator = ref<number | null>(null)
const filterUpdater = ref<number | null>(null)
const loading = ref(false)
const keyword = ref('')

const filteredList = computed(() => {
  if (!keyword.value) return list.value
  // 搜索范围与 placeholder 一致：名称 / ID / 描述
  const kw = keyword.value.toLowerCase()
  const kwNum = Number(keyword.value)
  return list.value.filter(c =>
    c.name.toLowerCase().includes(kw) ||
    (!Number.isNaN(kwNum) && kw !== '' && c.id === kwNum) ||
    (c.description || '').toLowerCase().includes(kw),
  )
})

// 表头排序（sortable="custom"）：作用在过滤后的全量列表，分组/分页下游自然继承排序，
// 避免 el-table 默认前端排序只排当前页切片的假象；取消排序回到后端 sort_order（拖拽手序）
// last_exec_status 按结果分组排序（通过→失败→已中断→已终止→从未执行），升序即「先看通过的」
//（权重表见 utils/format.execStatusRank，与其余执行状态映射同处）
const { onSortChange, sortProp, sorted: sortedList } = useClientSort(filteredList, {
  id: c => c.id,
  name: c => c.name,
  updated_at: c => c.updated_at ?? '',
  last_exec_at: c => c.last_exec_at ?? '',
  last_exec_status: c => execStatusRank(c.last_exec_status),
}, (): void => tableSel.resetPages())

// 多级分组表格：树构建 + 展开记忆 + 分组过滤/计数/可见行/组内分页（样板已收敛进 composable）。
// getGroupId 覆写：跨系统用例（原生项目在别处）的 group_id 指向其项目的分组，
// 在当前项目视图不属于任何已知分组 → 归入未分组，配合「跨系统」徽标可见不丢失
const tableSel = useGroupedTable(groups, toRef(store, 'currentProjectId'), 'caseList', sortedList, (c) => {
  const gid = c.group_id ?? null
  return gid != null && groups.value.some((g) => g.id === gid) ? gid : null
})
// 切分组勾选时提示（互斥勾选设计：不支持跨分组累计）
setGroupSwitchNotifier(() => ElMessage.info('不支持跨分组勾选，已切换为当前分组的选择'))
const {
  tree,
  treeSelectData,
  treeSelectWithUngrouped,
  isExpanded: isGroupExpanded,
  applyDefaultExpand,
  itemsOf: casesOf,
  countWithDescendants: countCasesWithDescendants,
  visibleGroupRows,
  onToggleGroup,
  pageSize,
  pageMap,
  onPageChange,
  onPageSizeChange,
  applyPageDragReorder,
  resetSelection,
  resetPages,
} = tableSel

// 搜索条件变化即回第 1 页，避免「第 3 页 + 结果不足一页」的空白死局
// 150ms 防抖：输入过程不逐键重算全量过滤链（对齐 DictManage/FileCenter 既有模式）
watch(keyword, debounce(() => resetPages(), 150))

// ===== 左分组导航选中态（master-detail 状态机收敛进 composable，与 ApiManage 共用）=====
const {
  selectedRowKey,
  selectedRow,
  hasChildGroups,
  onSideNodeClick,
  isSubtreeView,
  selectedItems: selectedCases,
  selectedPaged,
  allPage,
  allPaged,
  setTableRef,
  clearOtherTables,
  clearAllTables,
} = useGroupMasterDetail({
  groups,
  tree,
  visibleGroupRows,
  itemsOf: casesOf,
  filteredItems: sortedList,
  pageMap,
  pageSize,
  onRowDragEnd: onCaseRowDragEnd,
  projectId: toRef(store, 'currentProjectId'),
  scope: 'caseList',
})

// el-tree / el-tree-select 公共字段映射
const treeProps = { label: 'label', children: 'children' }

const dialogVisible = ref(false)
// 分组管理弹窗与批量移动弹窗的开合态（交互收敛在组件内，见模板）
const showGroupDialog = ref(false)
const batchMoveVisible = ref(false)
// 批量执行配置弹窗状态（次数/并发配置在 BatchRunDialog 内；视图只持开合态与展示行快照）
const batchRunning = ref(false)
const batchRunVisible = ref(false)
// 用例导入弹窗开合态（预演/确认流程收敛在 CaseImportDialog 内）
const importVisible = ref(false)
// 弹窗内所选用例的展示行（打开时按勾选快照生成，避免执行中列表刷新干扰）
const batchRunItems = ref<{ id: number; name: string }[]>([])
const form = ref<{ name: string; group_id: number | null; description: string; env_id: number | null }>({ name: '', group_id: null, description: '', env_id: null })
// 字段级校验（el-form rules）：错误定位到输入框，替代提交时 if 判空 + toast
const createFormRef = ref<FormInstance>()
const creating = ref(false)
const createRules: FormRules = {
  name: [{ required: true, whitespace: true, message: '请输入用例名称', trigger: 'blur' }],
  // 环境严格绑定：用例必须绑定执行环境
  env_id: [{
    validator: (_rule, _value, callback) => {
      if (!form.value.env_id) callback(new Error('请选择执行环境'))
      else callback()
    },
    trigger: 'change',
  }],
}

// 跨系统用例的视角判定：用例原生项目 ≠ 当前项目 = 派生视角
//（该视角下环境列选当前项目的环境，只作用于属于本项目的节点）
function isCrossView(row: TestCase): boolean {
  return !!store.currentProjectId && row.project_id !== store.currentProjectId
}

// 跨系统用例·当前项目视角改环境：写 (case, project) 绑定；null=清空回退该项目默认环境
async function onCrossEnvChange(row: TestCase, envId: number | null) {
  if (!store.currentProjectId) return
  try {
    const updated = await caseApi.setProjectEnv(row.id, store.currentProjectId, envId)
    row.env_id = updated.env_id
    row.env_name = updated.env_name
    row.env_source = updated.env_source
    ElMessage.success(
      `「${row.name}」本项目节点环境：${updated.env_name || envId || '该项目默认环境'}`
        + (updated.env_source === 'default' ? '（默认）' : ''))
  } catch (e: any) {
    ElMessage.error(e.message || '环境绑定失败')
    await load()
  }
}

// 环境严格绑定：列表行内改绑执行环境（成功后同步冗余名，失败提示并刷新还原）
async function onEnvChange(row: TestCase, envId: number | null) {
  if (!envId) return  // 不允许在行内解绑（清空会让用例不可执行）
  try {
    const updated = await caseApi.update(row.id, { env_id: envId })
    row.env_id = updated.env_id
    row.env_name = updated.env_name
    ElMessage.success(`「${row.name}」已绑定环境：${updated.env_name || envId}`)
  } catch (e: any) {
    ElMessage.error(e.message || '环境绑定失败')
    await load()
  }
}

// ===== 批量移动：互斥勾选状态机在 useGroupedTable，表格实例/SortableJS 绑定在 useGroupMasterDetail =====
const selectedCaseIds = tableSel.selectedIds

async function onCaseRowDragEnd(groupId: string | number, oldIndex: number, newIndex: number) {
  try {
    const applied = await applyPageDragReorder(groupId, oldIndex, newIndex, (items) => caseApi.reorder(items))
    if (applied) ElMessage.success('已保存')
  } catch (e: any) {
    ElMessage.error(e.message || '排序保存失败')
    await load()
  }
}

function onSelectionChange(groupId: string | number, selection: TestCase[]) {
  tableSel.onSelectionChange(groupId, selection, clearOtherTables)
}

function onBatchMove() {
  if (selectedCaseIds.value.length === 0) return
  batchMoveVisible.value = true
}

/** 批量移动执行（BatchMoveDialog 确认时调用；成功 resolve 弹窗自关，失败 throw 由弹窗报错）。
 *  带当前项目视角：跨系统用例走分组覆写（两项目分组互不连坐），原生成员照旧改 group_id */
async function doBatchMove(targetGroupId: number | null) {
  const res = await caseApi.batchMove(selectedCaseIds.value, targetGroupId, store.currentProjectId)
  ElMessage.success(res.message)
  // 清空选中与 el-table 内部勾选态（reserve-selection 按 row-key 缓存，需主动 clearSelection）
  resetSelection(clearAllTables)
  await load()
}

// ===== 用例组合（复制式拼接，弹窗拖排序确定顺序）=====
const combineVisible = ref(false)
const combineItems = ref<TestCase[]>([])
const combineForm = ref<{ name: string; group_id: number | null }>({ name: '', group_id: null })
const combineLoading = ref(false)
const combineListRef = ref<HTMLElement | null>(null)
let combineSortable: Sortable | null = null

function openCombine() {
  const sel = selectedCaseIds.value
  if (sel.length < 2) return ElMessage.warning('组合至少需要勾选 2 个用例')
  // 按当前列表顺序排列（勾选顺序不稳定），弹窗内拖拽可再调整
  const selSet = new Set(sel)
  combineItems.value = list.value.filter(c => selSet.has(c.id))
  combineForm.value = { name: '', group_id: null }
  combineVisible.value = true
  nextTick(() => {
    if (combineSortable) { combineSortable.destroy(); combineSortable = null }
    if (combineListRef.value) {
      combineSortable = Sortable.create(combineListRef.value, {
        handle: '.drag-handle',
        animation: 200,
        ghostClass: 'sortable-ghost',
        onEnd: (evt: any) => {
          const { oldIndex, newIndex } = evt
          if (oldIndex == null || newIndex == null || oldIndex === newIndex) return
          const arr = combineItems.value
          const [moved] = arr.splice(oldIndex, 1)
          arr.splice(newIndex, 0, moved)
        },
      })
    }
  })
}

async function confirmCombine() {
  if (!combineForm.value.name?.trim()) return ElMessage.warning('请输入新用例名称')
  if (combineItems.value.length < 2) return ElMessage.warning('组合至少需要 2 个用例')
  combineLoading.value = true
  try {
    const created = await caseApi.combine(
      combineItems.value.map(c => c.id),
      combineForm.value.name.trim(),
      combineForm.value.group_id,
    )
    ElMessage.success(`已组合生成「${created.name}」（${created.dag_config?.nodes?.length || 0} 节点）`)
    combineVisible.value = false
    resetSelection(clearAllTables)
    await load()
    // 组合结果直接跳编排页检查
    router.push(`/cases/designer/${created.id}`)
  } catch (e: any) {
    ElMessage.error(e.message || '组合失败')
  } finally {
    combineLoading.value = false
  }
}

// ===== 列表导出（Excel 简表 / JSON 全量，筛选条件与列表页一致）=====
function downloadBlob(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  link.click()
  URL.revokeObjectURL(url)
}

async function onExport(format: 'excel' | 'json') {
  if (!store.currentProjectId) return
  if (!filteredList.value.length) return ElMessage.warning('当前没有可导出的用例')
  // 勾选了用例只导勾选的（数量精确可报）；未勾选按筛选范围导全量（keyword 是前端本地
  // 过滤、不参与后端导出，全量导出不报具体数量，避免与文件实际条数不符）
  const sel = selectedCaseIds.value
  try {
    const blob = await caseApi.exportList({
      project_id: store.currentProjectId,
      format,
      case_ids: sel.length ? sel.join(',') : undefined,
      created_by: filterCreator.value ?? undefined,
      updated_by: filterUpdater.value ?? undefined,
    })
    const stamp = new Date().toISOString().replace(/[-:T]/g, '').slice(0, 14)
    downloadBlob(blob, `cases_${stamp}.${format === 'excel' ? 'xlsx' : 'json'}`)
    ElMessage.success(sel.length
      ? `已导出选中的 ${sel.length} 个用例（${format === 'excel' ? 'Excel 简表' : 'JSON 全量'}）`
      : (format === 'excel' ? '已导出 Excel 简表' : '已导出 JSON 全量'))
  } catch (e: any) {
    ElMessage.error(e.message || '导出失败')
  }
}

// 导入完成：刷新列表（新建资产在弹窗成功消息里汇总展示）
async function onImported() {
  await load()
}

// 分组过滤/计数/可见行/组内分页等样板已收敛至 useGroupedTable（见顶部解构）

async function load() {
  if (!store.currentProjectId) return
  loading.value = true
  resetList()
  try {
    list.value = await caseApi.list(store.currentProjectId, filterCreator.value ?? undefined, filterUpdater.value ?? undefined)
  } catch (e: any) {
    // 页面级失败：内联错误块 + 重试
    failList(e?.message)
  } finally {
    loading.value = false
  }
}

async function loadUsers() {
  try {
    users.value = await userApi.simple()
  } catch {
    users.value = []
  }
}

async function loadGroups() {
  if (!store.currentProjectId) return
  try {
    groups.value = await caseGroupApi.list(store.currentProjectId)
    clearGroups()
  } catch (e: any) {
    // 分组树加载失败不能静默成空白：并入页面级错误块（与用例列表加载失败同一个出口）。
    // 此前这里没有 try/catch，接口失败时左侧分组树空白、控制台未处理拒绝，页面没有任何提示
    groups.value = []
    failGroups(e?.message)
  }
  // 无记忆时默认全部展开
  applyDefaultExpand()
  // 重置分页
  pageMap.value = {}
}

/** 错误块的「重试」：列表与分组一起重载（只重载用例的话，分组加载失败时树会继续空着） */
async function reloadAll() {
  await Promise.all([load(), loadGroups()])
}

function openCreate() {
  form.value = { name: '', group_id: null, description: '', env_id: null }
  dialogVisible.value = true
  nextTick(() => createFormRef.value?.clearValidate())
}

async function onCreate() {
  if (!createFormRef.value) return
  await createFormRef.value.validate(async (valid) => {
    if (!valid) return
    creating.value = true
    try {
      const created = await caseApi.create({
        project_id: store.currentProjectId!,
        group_id: form.value.group_id,
        name: form.value.name.trim(),
        description: form.value.description,
        env_id: form.value.env_id,
        dag_config: { nodes: [], edges: [] },
        node_configs: [],
      })
      ElMessage.success('已创建')
      dialogVisible.value = false
      goDesign(created)
    } catch (e: any) {
      ElMessage.error(e.message || '创建失败')
    } finally {
      creating.value = false
    }
  })
}

// 编排入口：进 DAG 编排页
function goDesign(row: TestCase) {
  router.push(`/cases/designer/${row.id}`)
}

async function runCase(row: TestCase) {
  // 环境严格绑定：用例须已绑定环境（后端同口径校验兜底）
  if (!row.env_id) {
    return ElMessage.warning(`用例「${row.name}」未绑定执行环境，请先在列表「执行环境」列选择`)
  }
  // 绑定数据集的用例：绑定单套→直接执行（零多余点击）；
  // 绑定多套（多场景）→弹确认面板勾选（默认全选绑定集，临时换不改绑定）
  const boundIds = row.bound_dataset_ids || []
  if (boundIds.length) {
    await loadDatasets(row.id)
    ddCase.value = row
    if (boundIds.length <= 1) {
      await confirmDataDrivenRun({ datasetIds: boundIds })
    } else {
      ddVisible.value = true
    }
    return
  }
  try {
    // 执行→进度消息→轮询→三态 favicon→结果提示（超时返回 running 态记录，同样跳报告页）
    const cur = await runner.runWithFeedback(row.id, {
      runningMsg: `用例「${row.name}」执行中...`,
      maxPolls: 150,
    })
    router.push(`/reports/${cur.id}`)
  } catch (e: any) {
    favicon.reset()
    ElMessage.error(e.message || '轮询执行状态失败')
  }
}

// 批量执行入口：先弹配置窗（每个用例可设执行次数），确认后由 confirmBatchRun 提交
function onBatchRun() {
  if (selectedCaseIds.value.length === 0) return ElMessage.warning('请先勾选用例')
  // 环境严格绑定：批量内每个用例各自用绑定环境（批次可混环境）；未绑定的直接拦下并指名
  const unbound = selectedCaseIds.value
    .map((id) => list.value.find((c) => c.id === id))
    .filter((c) => c && !c.env_id)
  if (unbound.length) {
    return ElMessage.warning(`以下用例未绑定执行环境：${unbound.map((c) => c!.name).join('、')}`)
  }
  // 按当前勾选快照生成展示行；次数/并发配置与重置在 BatchRunDialog 内部
  batchRunItems.value = selectedCaseIds.value
    .map((id) => ({ id, name: list.value.find((c) => c.id === id)?.name || `用例#${id}` }))
  batchRunVisible.value = true
}

// 确认批量执行：按配置的并发数提交（1=串行），同环境共享登录 token，前端并发轮询各记录
async function confirmBatchRun({ caseIds, counts, concurrency }: { caseIds: number[]; counts: number[]; concurrency: number }) {
  if (batchRunning.value) return
  // caseIds 与 counts 等长（BatchRunDialog 按展示行顺序给出），重建 case_id → 次数查表供轮次标注
  const countByCase = new Map(caseIds.map((id, i) => [id, counts[i] || 1]))
  const total = counts.reduce((a, b) => a + b, 0)
  batchRunVisible.value = false
  batchRunning.value = true
  favicon.running()
  const msg = ElMessage({
    message: `批量执行中（${caseIds.length} 个用例共 ${total} 轮，${concurrency === 1 ? '串行执行' : `并发 ${concurrency}`}）...`,
    type: 'info',
    duration: 0,
  })
  try {
    const records = await caseApi.batchExecute(caseIds, counts, concurrency)
    // 并发轮询：各记录独立轮询，全部完成后汇总；同一用例多轮时标注轮次
    const seen: Record<number, number> = {}
    const results = await Promise.all(records.map(async (rec) => {
      const caseRow = list.value.find((c) => c.id === rec.case_id)
      const name = caseRow?.name || `用例#${rec.case_id}`
      seen[rec.case_id] = (seen[rec.case_id] || 0) + 1
      const multi = (countByCase.get(rec.case_id) || 1) > 1
      const label = multi ? `${name}（第 ${seen[rec.case_id]} 轮）` : name
      const status = await runner.pollUntilDone(rec.id)
      return { name: label, status: status.status, summary: status.summary }
    }))
    msg.close()
    const passed = results.filter((r) => r.status === 'success').length
    const failed = results.length - passed
    if (failed === 0) favicon.success()
    else favicon.failed()
    const detail = results.map((r) => {
      if (r.status === 'success') return `✓ ${r.name}：通过（${r.summary?.passed}/${r.summary?.total}）`
      if (r.status === 'failed') return `✗ ${r.name}：失败（${r.summary?.failed} 项未通过）`
      return `! ${r.name}：${execStatusText(r.status)}`
    }).join('\n')
    ElMessageBox.alert(detail, `批量执行完成：通过 ${passed}/${results.length}`, {
      confirmButtonText: '查看报告',
      cancelButtonText: '关闭',
      showCancelButton: true,
      type: passed === results.length ? 'success' : 'warning',
    }).then(() => {
      router.push('/executions')
    }).catch(() => {})
    await load()
  } catch (e: any) {
    msg.close()
    favicon.reset()
    ElMessage.error(e.message || '批量执行失败')
  } finally {
    batchRunning.value = false
  }
}

function goReport(row: TestCase) {
  router.push({ path: '/executions', query: { case_id: row.id } })
}

/** 行内「更多」下拉分发：低频操作收纳（见操作列注释） */
function onRowCommand(cmd: string, row: TestCase) {
  if (cmd === 'report') goReport(row)
  else if (cmd === 'schedule') openSchedule(row)
  else if (cmd === 'copy') onCopy(row)
  else if (cmd === 'remove') onRemove(row)
}

async function onCopy(row: TestCase) {
  try {
    await caseApi.copy(row.id)
    ElMessage.success('已复制')
    await load()
  } catch (e: any) {
    ElMessage.error(e.message || '复制失败')
  }
}

async function onRemove(row: TestCase) {
  // 对齐 ApiManage 的删除交互：取消静默（不产生 unhandled rejection），失败有提示
  try {
    await ElMessageBox.confirm(
      `确认删除用例「${row.name}」？它的编排、数据集、定时任务和执行记录（含报告）会一并删除，此操作不可恢复`,
      '删除用例',
      { type: 'warning', confirmButtonText: '删除' },
    )
  } catch {
    return
  }
  try {
    await caseApi.remove(row.id)
    ElMessage.success('已删除')
    load()
    loadSchedules()  // 定时任务随用例删除：图标标识同步消失
  } catch (e: any) {
    ElMessage.error(e.message || '删除失败')
  }
}

// ===== 定时任务（列表图标标识 + 弹窗数据源；弹窗自治子系统见 ScheduleDialog）=====
const schedules = ref<TestSchedule[]>([])
const scheduleVisible = ref(false)
const scheduleCase = ref<TestCase | null>(null)

// 当前弹窗用例的定时任务（父视图持有的单一数据源，弹窗 changed 后 loadSchedules 重载）
const caseSchedules = computed(() =>
  scheduleCase.value ? schedules.value.filter(s => s.case_id === scheduleCase.value!.id) : [],
)

/** 用例名称列的定时任务标识：启用中亮色；全部停用时置灰。
 *  停用的任务此前直接不显示图标，用户以为任务被删了。 */
function scheduleMark(caseId: number): 'enabled' | 'disabled' | null {
  const mine = schedules.value.filter(s => s.case_id === caseId)
  if (!mine.length) return null
  return mine.some(s => s.enabled) ? 'enabled' : 'disabled'
}

function scheduleMarkText(caseId: number): string {
  return scheduleMark(caseId) === 'enabled' ? '已配置定时任务' : '定时任务已停用'
}

// 跨系统徽标 tooltip：涉及项目名（store.projects 只含可见项目，未知兜底 #id）
function involvedProjectNames(row: TestCase): string {
  return (row.involved_project_ids || [])
    .map((pid) => store.projects.find((p) => p.id === pid)?.name || `项目#${pid}`)
    .join(' · ')
}

async function loadSchedules() {
  if (!store.currentProjectId) return
  try {
    schedules.value = await scheduleApi.list({ project_id: store.currentProjectId })
  } catch {
    schedules.value = []  // 定时列表失败不阻塞页面主体
  }
}

function openSchedule(row: TestCase) {
  scheduleCase.value = row
  scheduleVisible.value = true  // 有无配置决定列表/表单首屏，由弹窗组件打开时自判
}

// ============ 数据集绑定 + 数据集执行 ============

const projectDatasets = ref<DataSet[]>([])
const bindVisible = ref(false)
const bindSaving = ref(false)
const bindCase = ref<TestCase | null>(null)
const bindDatasetIds = ref<number[]>([])

async function loadDatasets(caseId: number) {
  if (!store.currentProjectId) return
  try {
    projectDatasets.value = await datasetApi.list({
      project_id: store.currentProjectId, case_id: caseId, with_rows: true,
    })
  } catch {
    projectDatasets.value = []  // 数据集加载失败不阻塞列表主体
  }
}

async function openBind(row: TestCase) {
  bindCase.value = row
  bindDatasetIds.value = row.bound_dataset_ids ? [...row.bound_dataset_ids] : []
  await loadDatasets(row.id)
  bindVisible.value = true
}

async function saveBind() {
  if (!bindCase.value) return
  bindSaving.value = true
  try {
    const updated = await caseApi.setDatasetBinding(bindCase.value.id, bindDatasetIds.value)
    bindCase.value.bound_dataset_ids = updated.bound_dataset_ids ?? [...bindDatasetIds.value]
    ElMessage.success(bindDatasetIds.value.length ? `已绑定 ${bindDatasetIds.value.length} 个数据集` : '已全部解绑')
    bindVisible.value = false
  } catch (e: any) {
    ElMessage.error(e.message || '保存失败')
  } finally {
    bindSaving.value = false
  }
}

// ---------- 数据集执行确认面板（多数据集用例勾选执行；见 DataDrivenRunDialog） ----------
const ddVisible = ref(false)
const ddRunning = ref(false)
const ddCase = ref<TestCase | null>(null)

/** 数据集执行确认回调：所选数据集并行各执行一次（每个单套数据），轮询完成态汇总 */
async function confirmDataDrivenRun({ datasetIds }: { datasetIds: number[] }) {
  if (!ddCase.value || !datasetIds.length) return
  ddRunning.value = true
  favicon.running()
  const msg = ElMessage({
    message: datasetIds.length > 1
      ? `数据集执行中（${datasetIds.length} 套数据并行）...`
      : '数据集执行中（单套数据）...',
    type: 'info',
    duration: 0,
  })
  try {
    const statuses = await Promise.all(datasetIds.map(async (dsId) => {
      const cur = await caseApi.execute(ddCase.value!.id, {
        dataset_id: dsId,
      })
      const fin = await runner.pollUntilDone(cur.id)
      return fin.status
    }))
    msg.close()
    const ok = statuses.filter((s) => s === 'success').length
    if (ok === statuses.length) {
      favicon.success()
      ElMessage.success(statuses.length > 1
        ? `${statuses.length} 个数据集全部执行完成：通过`
        : '数据集执行完成：通过')
    } else {
      favicon.failed()
      ElMessage.warning(`执行完成：${ok}/${statuses.length} 个数据集通过，详见执行记录`)
    }
    router.push({ path: '/executions', query: { case_id: ddCase.value.id } })
  } catch (e: any) {
    msg.close()
    favicon.reset()
    ElMessage.error(e.message || '执行失败')
  } finally {
    ddRunning.value = false
  }
}

/** GroupManageDialog 变更回调：重载分组；删除时同步重载用例（其余变更不影响条目） */
async function onGroupsChanged(kind: 'add' | 'rename' | 'delete' | 'reorder') {
  await loadGroups()
  if (kind === 'delete') await load()
}

// 项目切换时：重置筛选并回第 1 页（统一行为，避免携带旧项目筛选）
watch(() => store.currentProjectId, () => {
  keyword.value = ''
  filterCreator.value = null
  filterUpdater.value = null
  resetPages()
  load()
  loadGroups()
  loadSchedules()
  projectDatasets.value = []  // 数据集按项目隔离，切换后按需重载
})
onMounted(() => {
  load()
  loadGroups()
  loadUsers()
  loadSchedules()
  window.addEventListener('keydown', onGlobalKey)
})
onUnmounted(() => {
  window.removeEventListener('keydown', onGlobalKey)
  // 执行轮询定时器由 useExecutionRunner 统一清理
})

// Ctrl+Enter：执行当前选中的用例（取第一个），无选中则提示
function onGlobalKey(e: KeyboardEvent) {
  if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
    if (selectedCaseIds.value.length === 0) {
      ElMessage.warning('请先勾选用例后再按 Ctrl+Enter 执行')
      return
    }
    e.preventDefault()
    const firstId = selectedCaseIds.value[0]
    const row = list.value.find((c) => c.id === firstId)
    if (row) runCase(row)
  }
}
</script>

<style scoped>
/* 页面容器走全局 .page（实底面板 + 纵向 flex 满高），此处不再覆盖背景 */
.main-head {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 12px;
}
.main-title {
  font-size: var(--fs-md);
  font-weight: 600;
  letter-spacing: -0.005em;
  color: var(--app-text);
}
.expand-icon {
  font-size: var(--fs-md);
  color: var(--app-text-muted);
  cursor: pointer; /* caret 单击展开/折叠（与整行选中分离） */
  transition: transform 0.18s var(--app-ease);
}
.expand-icon.expanded {
  transform: rotate(90deg);
}
.expand-spacer {
  display: inline-block;
  width: 14px;
}
.group-icon {
  font-size: var(--fs-lg);
  color: var(--app-primary);
}
/* 主列表区计数徽标（侧栏计数走全局 .side-cnt） */
.group-count {
  background: var(--app-primary);
  color: var(--app-text-inverse);
  border-radius: var(--app-radius-sm);
  padding: 1px 10px;
  font-size: var(--fs-sm);
  font-family: var(--app-font-mono);
  font-variant-numeric: tabular-nums;
  font-weight: 500;
  min-width: 24px;
  text-align: center;
  margin-right: 16px;
}
.group-body {
  padding: 0 16px 12px;
}
/* 分组管理弹窗样式已随 GroupManageDialog 组件迁移（原与 ApiManage 逐字重复） */
.pagination-wrap {
  display: flex;
  justify-content: flex-end;
  margin-top: 12px;
}
.empty-actions {
  display: flex;
  flex-direction: column;
  gap: 10px;
  align-items: center;
}
.drag-handle {
  cursor: grab;
  color: var(--app-text-muted);
  font-size: var(--fs-lg);
}
.drag-handle:active {
  cursor: grabbing;
}
.sortable-ghost {
  opacity: 0.4;
  background: var(--app-active) !important;
}
/* ===== 组合弹窗 ===== */
.combine-list {
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius);
  max-height: 260px;
  overflow-y: auto;
}
.combine-item {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 12px;
  border-bottom: 1px solid var(--app-border);
  background: var(--app-card);
}
.combine-item:last-child {
  border-bottom: none;
}
.combine-item .drag-handle {
  cursor: grab;
  color: var(--app-text-muted);
  font-size: var(--fs-lg);
  flex-shrink: 0;
}
.combine-item .drag-handle:active {
  cursor: grabbing;
}
.combine-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.combine-nodes {
  flex-shrink: 0;
  font-size: var(--fs-sm);
  font-variant-numeric: tabular-nums;
  color: var(--app-text-muted);
}
/* 跨系统用例徽标（名称列） */
.cross-mark {
  margin-left: 6px;
  vertical-align: 1px;
}
/* ===== 定时任务：列表图标标识 + 弹窗 ===== */
.schedule-mark {
  color: var(--el-color-warning);
  margin-right: 4px;
  vertical-align: -2px;
}
/* 定时任务全部停用：图标置灰（任务还在，只是不触发） */
.schedule-mark.is-disabled {
  color: var(--el-color-info);
  opacity: 0.75;
}
/* 最近执行列的「从未执行」弱化样式 */
.last-exec-none {
  font-size: var(--fs-sm);
  color: var(--app-text-faint);
}
/* 执行环境列：行内改绑下拉（严格绑定：未绑定时红色占位提示） */
.env-bind-select {
  width: 100%;
}
.env-bind-select :deep(.el-select__placeholder.is-transparent) {
  color: var(--el-color-danger);
}
/* 执行环境列：跨系统用例只读展示（环境属于原生项目） */
.env-cross-cell {
  display: flex;
  align-items: center;
  gap: 4px;

  .env-bind-select {
    flex: 1;
    min-width: 0;
  }
}
.env-default-tag {
  flex-shrink: 0;
}
/* 数据集绑定弹窗 */
.bind-tip {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  color: var(--app-text-muted);
  font-size: var(--fs-base);
  margin-bottom: 12px;
  line-height: var(--lh-base);
}
.bind-empty {
  margin-top: 10px;
  color: var(--app-text-muted);
  font-size: var(--fs-base);
}
@media (prefers-reduced-motion: reduce) {
  .expand-icon {
    transition: none;
  }
}
</style>
<!-- group-manage-dialog 全局样式已收敛至 style.css（原与 ApiManage 逐字符重复，两处漂移风险） -->
