/// <reference types="vitest/config" />
import { resolve } from "node:path"
import tailwindcss from "@tailwindcss/vite"
import react from "@vitejs/plugin-react"
import { defineConfig, loadEnv } from "vite"

// `npm run dev` runs a standalone demo backed by the in-browser fake API
// (src/demo.ts). Set VITE_API_PROXY=http://localhost:8080 to proxy /api to a
// real backend instead. Production builds always talk to the same-origin API.
export default defineConfig(({ command, mode }) => {
  const env = loadEnv(mode, process.cwd(), "")
  const apiProxy = env.VITE_API_PROXY?.trim()
  const useFakeApi = command === "serve" && mode !== "test" && !apiProxy

  return {
    plugins: [react(), tailwindcss()],
    resolve: {
      alias: {
        "@": resolve(import.meta.dirname, "./src"),
      },
    },
    define: {
      __MB_FAKE_API__: JSON.stringify(useFakeApi),
    },
    build: {
      rolldownOptions: {
        output: {
          codeSplitting: {
            groups: [
              {
                name: "react",
                test: /node_modules[\\/](react|react-dom|scheduler)[\\/]/,
              },
              { name: "vendor", test: /node_modules/ },
            ],
          },
        },
      },
    },
    server: {
      // The Plex and TIDAL sign-in callbacks are served by the backend too,
      // so the browser lands there (with its query string) after signing in;
      // the TIDAL one redirects back to /settings.
      proxy: apiProxy
        ? {
            "/api": { target: apiProxy, changeOrigin: false },
            "/auth/plex/callback": { target: apiProxy, changeOrigin: false },
            "/auth/tidal/callback": { target: apiProxy, changeOrigin: false },
          }
        : undefined,
    },
    test: {
      include: ["src/**/*.test.ts"],
      environment: "node",
    },
  }
})
