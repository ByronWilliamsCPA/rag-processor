import { defineConfig, mergeConfig } from 'vitest/config'
import viteConfig from './vite.config.ts'

export default defineConfig((env) =>
  mergeConfig(viteConfig(env), {
    test: {
      globals: true,
      environment: 'jsdom',
      setupFiles: './src/test/setup.ts',
      include: ['src/**/*.{test,spec}.{ts,tsx}'],
      // Keeps a developer's .env.local out of the tests.
      env: { VITE_API_URL: '', VITE_CLOUDFLARE_LOGOUT_URL: '' },
      coverage: {
        provider: 'v8',
        reporter: ['text', 'json', 'html', 'lcov'],
        include: ['src/**/*.{ts,tsx}'],
        exclude: ['src/test/', 'src/client/', '**/*.d.ts'],
        // Just below what the tests reach, so coverage cannot drop unnoticed. Raise
        // these when the upload and WebSocket hooks gain tests.
        thresholds: { statements: 55, branches: 50, functions: 60, lines: 56 },
      },
    },
  })
)
