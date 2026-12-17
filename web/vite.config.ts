import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

// base 必须是 /ui/：FastAPI 把 build 产物挂在 /ui 下，
// 用默认的 / 会导致打包后的静态资源 404。
export default defineConfig({
  plugins: [vue()],
  base: '/ui/',
  server: {
    port: 5173,
    // 开发期把 /api 转发到后端，避免跨域配置
    proxy: { '/api': 'http://127.0.0.1:8010' },
  },
  build: { outDir: 'dist', emptyOutDir: true },
})