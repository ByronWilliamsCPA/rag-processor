/// <reference types="vite/client" />

interface ImportMetaEnv {
  readonly VITE_API_URL?: string
  readonly VITE_CLOUDFLARE_LOGOUT_URL?: string
}

interface ImportMeta {
  readonly env: ImportMetaEnv
}
