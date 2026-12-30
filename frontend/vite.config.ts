/// <reference types="vitest/config" />
import path from 'path'
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'

// Bundle 觀測：set `ANALYZE=1 pnpm build` 才產出 dist/stats.html，避免 CI prod 多餘輸出。
// visualizer 為 build-only 工具，改成 dynamic import 避免 dev / 普通 build 強制
// 解析這個套件——任何 env drift（image 過舊、缺裝 dep）都不應該打掛 dev server。
const analyzeBundle = process.env.ANALYZE === '1' || process.env.ANALYZE === 'true'
const visualizerPlugin = analyzeBundle
  ? (await import('rollup-plugin-visualizer')).visualizer({
      filename: 'dist/stats.html',
      gzipSize: true,
      brotliSize: true,
      template: 'treemap',
    })
  : null

export default defineConfig({
  envDir: '..',
  plugins: [
    react(),
    tailwindcss(),
    ...(visualizerPlugin ? [visualizerPlugin] : []),
  ],
  server: {
    host: true,
    port: 5173,
    proxy: {
      '/api': {
        target: process.env.VITE_API_PROXY_TARGET ?? 'http://127.0.0.1:8000',
        changeOrigin: true,
      },
    },
  },
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
    },
  },
  build: {
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (id.includes('node_modules/recharts') || id.includes('node_modules/d3-')) {
            return 'charts'
          }
          if (id.includes('node_modules/@tanstack/')) {
            return 'query'
          }
          if (id.includes('node_modules/react-router')) {
            return 'router'
          }
          if (
            id.includes('node_modules/@base-ui/') ||
            id.includes('node_modules/lucide-react/')
          ) {
            return 'ui'
          }
          if (
            id.includes('node_modules/react-dom/') ||
            id.includes('node_modules/react/') ||
            id.includes('node_modules/scheduler/')
          ) {
            return 'react'
          }
        },
      },
    },
  },
  test: {
    globals: true,
    environment: 'jsdom',
    setupFiles: ['./src/test-setup.ts'],
    css: true,
    // Hang guards, not speed checks: the 5 s defaults failed pushes on a busy
    // machine. Tests never set their own; see eslint.config.js.
    testTimeout: 60_000,
    hookTimeout: 60_000,
    // Keep Vitest scoped to src/. Playwright specs live under e2e/ and must
    // only run via `pnpm e2e`, otherwise CI will load them with the wrong
    // runner and fail on `test.describe()`.
    include: ['src/**/*.test.{ts,tsx}', 'src/**/*.spec.{ts,tsx}'],
    exclude: ['e2e/**', 'node_modules/**', 'dist/**'],
    coverage: {
      provider: 'v8',
      reporter: ['text', 'text-summary'],
      include: ['src/**/*.{ts,tsx}'],
      exclude: ['src/**/*.test.{ts,tsx}', 'src/test-*.ts'],
      // Four-metric floor pinned at 80, aligned with the backend coverage
      // gate (pyproject `fail_under=80`). Measured well above (lines ~95 /
      // stmts ~94 / funcs ~93 / branches ~87), so the floor leaves headroom
      // while still catching meaningful regressions. Enforced in CI and in
      // `scripts/pre-push.sh` (both run `pnpm test --coverage`).
      thresholds: {
        lines: 80,
        functions: 80,
        statements: 80,
        branches: 80,
      },
    },
  },
})
