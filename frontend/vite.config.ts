import path from 'node:path'
import react from '@vitejs/plugin-react-swc'
import tailwindcss from '@tailwindcss/vite'
import { defineConfig, loadEnv } from 'vite'

// https://vite.dev/config/
export default defineConfig(({ mode }) => {
  // No VITE_ prefix: only the dev server uses this address, and Vite would build a
  // VITE_ variable into the bundle. In compose it is http://app:8000, which means
  // nothing to a browser.
  const { API_PROXY_TARGET: target = 'http://localhost:8000' } = loadEnv(
    mode,
    import.meta.dirname,
    'API_PROXY_'
  )

  return {
    plugins: [react(), tailwindcss()],
    resolve: {
      alias: {
        '@': path.resolve(import.meta.dirname, './src'),
      },
    },
    server: {
      port: 3000,
      // The same paths as nginx.conf in production. Host stays as the browser sent
      // it, so the backend sees Host and Origin agree here as well.
      proxy: {
        '/api/': { target },
        '^/health($|[/?])': { target },
        '/ws/': { target, ws: true },
        '/openapi.json': { target },
      },
    },
    build: {
      outDir: 'dist',
      sourcemap: true,
    },
  }
})
