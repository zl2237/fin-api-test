# 界面设计规范（v2 · 2026-12）

> 本文件是前端视觉层的**单一事实来源**。样式决策先查这里；要改规则先改这里。
> 适用：`platform/frontend`。后端零改动。

## 0. 设计判读

企业内部工程工具，受众是测试工程师。设计语言：**克制、精确、信息密度优先**。
参照系：Linear / Vercel Dashboard / Stripe Dashboard 一档的「专业工具感」。
参数：`DESIGN_VARIANCE 3 / MOTION 3 / DENSITY 6`。

硬约束（来自 AGENTS.md 与用户偏好）：
- 知识点写进 tooltip / 帮助弹窗 / 手册，**页面上不加常驻说明小字**
- 所有组件圆角一致（形状锁三档：面板 2-4px / 主操作切角 / 头像与状态徽章圆）
- 实体新增与编辑呈现一致（相同容器类型）
- 不加 emoji、不加装饰动效（动效只留功能反馈）

## 1. 排版阶梯（最大单一杠杆）

| 令牌 | 尺寸 | 行高 | 字距 | 用途 |
|---|---|---|---|---|
| `--fs-2xs` | 10px | 14px | 0.04em | 角标、kbd、微标签 |
| `--fs-xs` | 11px | 16px | 0.02em | 表格表头、辅助信息、侧栏计数 |
| `--fs-sm` | 12px | 18px | 0 | 辅助正文、标签、按钮内小字、表格正文（紧凑） |
| `--fs-base` | 13px | 20px | 0 | **正文默认**（工具密度） |
| `--fs-md` | 14px | 22px | -0.005em | 页面标题、弹窗标题、强调正文 |
| `--fs-lg` | 16px | 24px | -0.01em | 一级区块标题 |
| `--fs-xl` | 20px | 28px | -0.02em | 页面主标题（工作台/报告） |
| `--fs-2xl` | 24px | 32px | -0.02em | 统计大数字 |
| `--fs-3xl` | 30px | 36px | -0.025em | 统计大数字（工作台主指标） |

规则：
- 标题（md 及以上）一律负字距；小字（xs 及以下）加微正字距提升可读性。
- 数字、ID、耗时、计数、URL、方法签名、哈希 → 等宽 `var(--app-font-mono)` + `font-variant-numeric: tabular-nums`（已有 `.app-data` 工具类，继续沿用）。
- 页面标题 = `--fs-md` 600；页面标题旁的说明/计数 = `--fs-xs` muted。
- **禁止**在 `views/**/*.vue` 和 `components/**/*.vue` 新增裸 `font-size: Npx`，一律走令牌。

## 2. 间距与密度（4px 栅格）

| 令牌 | 值 | 用途 |
|---|---|---|
| `--sp-1` | 4px | 图标与文字、行内元素间距 |
| `--sp-2` | 8px | 按钮组、表单项之间（紧凑） |
| `--sp-3` | 12px | 工具栏内边距、列表行内 |
| `--sp-4` | 16px | 卡片内边距（紧凑）、弹窗 body |
| `--sp-5` | 20px | 页面主区域内边距 |
| `--sp-6` | 24px | 卡片之间 |
| `--sp-8` | 32px | 区块之间 |

| 元素 | 旧值 | 新值 |
|---|---|---|
| 顶栏高 `--app-topbar-h` | 52px | **48px** |
| 标签页栏 | 38px | **36px**（tab-item 高 26px） |
| 侧栏宽 / 折叠 | 220 / 64 | **224 / 56** |
| `.main` 内边距 | 20px | **16px 20px** |
| `.page-head` | 12px 20px | **10px 20px** |
| `.page-title` | 15px/600 | **`--fs-md`/600** |
| `.group-side` 宽 | 220px | **224px**，内边距 `10px 8px` |
| `.group-main` 内边距 | 16px 20px | **14px 20px** |
| `.side-node` 高 | 32px | **30px** |
| 表格 `el-table` 行高 | EP 默认 | cell padding `6px 0`（`--el-table` 自定义） |
| 表格表头 | EP 默认 | **`--fs-xs` / 500 / muted / 大写不做** |
| 弹窗 header | EP 默认 20px | **14px 20px**，title `--fs-md`/600 |
| 弹窗 body | EP 默认 | **16px 20px** |
| 弹窗 footer | EP 默认 | **10px 20px 14px** |
| 抽屉 header | 13px 20px | **12px 20px** |
| 抽屉 body | 16px 20px | **14px 20px** |

## 3. 色彩（保留「审计青」品牌，校准中性色）

**一个主色**：`--app-primary`。状态色仅用于语义（成功/失败/警告/环境），不做装饰。

| 令牌 | 亮色 | 暗色 | 说明 |
|---|---|---|---|
| `--app-bg` | `#f5f6f8` | `#0f1115` | 页面底：中性冷灰，去蓝调 |
| `--app-sidebar` | `#ffffff` | `#15181d` | 标签栏/侧栏面 |
| `--app-card` | `#ffffff` | `#191c22` | 面板 |
| `--app-canvas-bg` | `#f8f9fa` | `#1d2126` | 内嵌画布（比 card 低半档） |
| `--app-input-bg` | `#f3f4f6` | `#22262d` | 输入框底 |
| `--app-border` | `#e4e6ea` | `#2a2e36` | 发丝线（暖一档，不再偏蓝） |
| `--app-border-strong` | `#cfd3d9` | `#3a3f49` | 强分割线（新增） |
| `--app-text` | `#1a1d23` | `#e6e8ec` | 主文字 |
| `--app-text-muted` | `#5a616b` | `#9aa2ae` | 次要文字 |
| `--app-text-faint` | `#8e959f` | `#6f7784` | 占位/极次要 |
| `--app-primary` | `#0f7285` | `#3cc7d9` | 审计青（不变） |
| `--app-primary-light` | `#3fa8bc` | `#7bdcea` | |
| `--app-brand-deep` | `#0e2a33` | `#0b1f26` | 侧栏实底（新增，替代硬编码） |
| `--app-hover` | `rgba(20,24,31,0.045)` | `rgba(230,232,236,0.07)` | |
| `--app-active` | `rgba(15,114,133,0.09)` | `rgba(60,199,217,0.16)` | |
| `--app-chip-bg` | `rgba(15,114,133,0.08)` | `rgba(60,199,217,0.12)` | |

阴影（单层、低扩散、带底色色相；卡片**去阴影只留发丝线**，阴影只给浮层）：
- `--app-shadow-sm: 0 1px 2px rgba(20,24,31,0.06)`（暗：`rgba(0,0,0,0.4)`）
- `--app-shadow-lg: 0 8px 24px rgba(20,24,31,0.10)`（暗：`rgba(0,0,0,0.5)`），仅 popper / dialog / drawer
- `--app-shadow-pop: 0 12px 32px rgba(20,24,31,0.14)`（新增，仅 CommandPalette 等浮层）

## 4. 形状锁（三档，全站一致）

| 档位 | 令牌 | 应用 |
|---|---|---|
| 面板 | `--app-radius: 4px` | 卡片、表格容器、弹窗、抽屉、输入框、按钮 |
| 小件 | `--app-radius-sm: 4px` | tag、chip、kbd、侧栏节点、tab |
| 圆 | `999px` | 头像、状态点、开关 |
| 签名 | `--app-chamfer: 8px` | **仅**主按钮（`.el-button--primary`）与侧栏激活项右上切口 |

规则：面板与按钮同圆角（4px），不再 2/3/4 混用。头像与状态徽章圆。

## 5. 层级与质感

- 卡片：`background: var(--app-card); border: 1px solid var(--app-border); border-radius: 4px;` **无阴影**。
- 页面底 `--app-bg` 与卡片明度差 ≥ 3%，卡片「浮起」靠发丝线不靠投影。
- 浮层（popper/dialog/drawer/message-box）：`box-shadow: var(--app-shadow-lg)` + 1px 边框。
- 侧栏：实底 `--app-brand-deep`，无渐变；蓝图网格母题保留但降到几乎不可见（`--app-grid-line` 透明度 ≤ 0.04）。
- 页面主区域去掉顶部品牌色渐变，用纯 `--app-bg`（更干净，Linear 式）。
- 按钮：默认按钮边框 `--app-border-strong`；主按钮实底主色；text 按钮无边框。
- 表格：表头 `--fs-xs`/500/muted、底色 `color-mix(primary 4%, card)`；行 hover `--app-hover`；**行高收紧**；外框只留底边线。

## 6. 动效（MOTION 3）

只允许三类，全部 ≤ 200ms，`cubic-bezier(0.2, 0, 0, 1)`：
1. 状态过渡（hover / focus / active 颜色）
2. 浮层出入（dialog / drawer / popper 用 EP 原生）
3. 路由切换淡入（已有 `.page-fade`，上滑 8px → **4px**）

禁止：装饰性循环动画、磁性按钮、粒子、滚动动效、持续涟漪。
全部动效必须尊重 `prefers-reduced-motion`。

## 7. 状态设计（全站必须齐备）

- 加载：列表用 `el-skeleton` 载入骨架（`skeleton-wrap` 已有），按钮用 `loading`。
- 空态：`EmptyState` 组件，描述一句话 + 一个主操作。
- 错误：`.app-load-error` 内联块 + 重试；表单用行内校验。
- 禁用：opacity 0.55，不加额外说明。

## 8. 可访问性基线

- 正文对比度 ≥ 4.5:1；muted 文字 ≥ 4.5:1；faint 仅用于装饰/占位。
- 焦点：所有可交互元素 `:focus-visible` 2px 主色环（已有）。
- 不用颜色单独传达状态（tag 有文字）。

## 9. 测试保护名单（重设计不得改动的 class）

以下 class 被单元测试断言，重设计时**保留类名、只改样式**：
`.copy-btn.is-ok`、`.ellipsis-tip.side-name`、`.is-running/.is-failed/.is-unknown`、
`Execution` 内 tag 的 `classList` 状态类、`.home-*` 状态类、`.project-*` owner 相关、
`.el-button` 涟漪挂点、`UniqueCodeTool` / `ChangePassword` / `ParamSourceBadge` / `NodeExportDialog` / `DatasetManage.transfer` 相关。

## 10. 落地顺序

1. `style.css`：令牌 + Element Plus 覆盖层（排版/密度/弹窗/抽屉/表格/按钮）
2. `MainLayout.vue`：顶栏/标签栏/侧栏尺寸与质感
3. 全局通用件：`.page-head` / `.group-layout` / `.bulk-bar` / `EmptyState` / `RequestProgressBar`
4. 业务页面：先门面（Home / Login / ReportDetail / Execution），后列表（ApiManage / CaseList / DatasetManage / PlanList / ProjectManage / EnvManage / UserManage / OperationLog / ApiKeys / DictManage / FileCenter），再编辑器（ApiEdit / EnvEdit / PlanEdit / CaseDesigner / ReportDetail），最后工具页（`views/tools/*`）
5. 自测：`npx vue-tsc --noEmit && npm run check:api && npm run test`
