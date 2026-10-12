import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

// https://vite.dev/config/
export default defineConfig({
  plugins: [react()],
  server: {
    // Listen on all interfaces so the dev server is reachable from outside the container
    host: '0.0.0.0',
    port: 5173,
    // Forward /api/* to the RAG service (compose service name in Docker, localhost otherwise)
    proxy: {
      '/api': {
        target: process.env.RAG_API_URL ?? 'http://localhost:8000',
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/api/, ''),
      },
    },
  },
})
