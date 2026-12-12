import { createApp } from 'vue'
import { createPinia } from 'pinia'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import 'element-plus/dist/index.css'

import App from './App.vue'
import { router } from './router'
import { installChunkReloadGuard } from './utils/chunkReload'
import './styles/main.css'
import './styles/view-header.css'

const app = createApp(App)

app.use(createPinia())
app.use(router)
app.use(ElementPlus, { locale: zhCn })

// 旧标签页懒加载 hash chunk 404 (新版本刚发布) 时自动刷新拉新 HTML。
// 必须在 mount 前装好: vite:preloadError 在首次导航的动态 import 上就可能触发。
installChunkReloadGuard(router)

app.mount('#app')
