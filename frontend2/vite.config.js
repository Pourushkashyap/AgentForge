import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// Dev server proxies /api to the local Flask backend so the default
// (same-origin) base URL works in development. Override the target with
// VITE_DEV_API_TARGET=http://127.0.0.1:8010 npm run dev if the backend
// runs elsewhere. Production builds should set VITE_API_URL at build time.
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      '/api': { target: process.env.VITE_DEV_API_TARGET || 'http://127.0.0.1:8000', changeOrigin: true },
      '/health': { target: process.env.VITE_DEV_API_TARGET || 'http://127.0.0.1:8000', changeOrigin: true },
    },
  },
})
