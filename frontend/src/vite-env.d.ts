/// <reference types="vite/client" />

/** True only in `npm run dev` without VITE_API_PROXY: use the in-browser fake API. */
declare const __MB_FAKE_API__: boolean

interface ImportMetaEnv {
  readonly VITE_API_PROXY?: string
}
