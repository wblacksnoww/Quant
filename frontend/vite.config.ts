import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import path from 'node:path'

// 开发时把 /api 与 /ws 代理到本地 FastAPI，生产由 nginx/Caddy 反代同源提供
export default defineConfig({
  plugins: [react()],
  // 依赖预构建缓存默认写在 node_modules/.vite。如果 node_modules 是 root 安装的
  // （历史 sudo / 容器），普通用户在里面建不了目录，预构建会全部返回 504，
  // 页面变成空白并不断重载 —— 表现就是「按钮一个都点不动、页面一直闪」。
  // 改放到项目目录内，权限跟着工作区走（.gitignore 已忽略 frontend/.vite/）。
  cacheDir: path.resolve(__dirname, '.vite'),
  resolve: {
    alias: { '@': path.resolve(__dirname, 'src') },
  },
  server: {
    port: 5173,
    host: true,
    proxy: {
      '/api': { target: 'http://127.0.0.1:8000', changeOrigin: true },
      '/ws': { target: 'ws://127.0.0.1:8000', ws: true },
    },
  },
  build: {
    outDir: 'dist',
    sourcemap: false,
    chunkSizeWarningLimit: 1200,
    rollupOptions: {
      output: {
        manualChunks: {
          echarts: ['echarts'],
          vendor: ['react', 'react-dom', 'react-router-dom'],
        },
      },
    },
  },
})
