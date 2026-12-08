import { createApp } from 'vue'
import { createPinia } from 'pinia'
import ElementPlus, { ElTooltip } from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import 'element-plus/dist/index.css'
import 'element-plus/theme-chalk/dark/css-vars.css'
import '@vue-flow/core/dist/style.css'
import '@vue-flow/core/dist/theme-default.css'
import '@vue-flow/controls/dist/style.css'
import '@vue-flow/minimap/dist/style.css'

import App from './App.vue'
import router from './router'
import './style.css'
import { setupRipple } from '@/utils/ripple'

const app = createApp(App)
app.use(createPinia())
app.use(router)
// 全局中文文案：分页（Total / page）、日期选择器（月份、星期、Now / OK）、下拉（No data）、
// 确认框默认按钮（OK / Cancel）都读这份 locale——不配的话这些控件是英文的
app.use(ElementPlus, { locale: zhCn })
// 悬浮提示统一体感：悬浮 400ms 才出现（防鼠标扫过连环误触），
// 显示 4 秒自动关闭（防残留）。显式传 show-after 的组件不受影响。
;(ElTooltip.props as Record<string, { default?: unknown }>).showAfter.default = 400
;(ElTooltip.props as Record<string, { default?: unknown }>).autoClose.default = 4000
app.mount('#app')
// 全局按钮点击涟漪效果（零侵入，自动应用于 .el-button）
setupRipple()
