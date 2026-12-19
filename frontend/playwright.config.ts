import { defineConfig, devices } from "@playwright/test"

const PORT = 5179
const baseURL = `http://127.0.0.1:${PORT}`

// Smoke tests run against the standalone dev demo (in-browser fake API), so
// they never need a backend or the network (QA-03).
export default defineConfig({
  testDir: "./e2e",
  fullyParallel: true,
  forbidOnly: Boolean(process.env.CI),
  retries: process.env.CI ? 1 : 0,
  reporter: process.env.CI ? [["github"], ["list"]] : "list",
  use: {
    baseURL,
    trace: "retain-on-failure",
  },
  projects: [
    { name: "desktop", use: { ...devices["Desktop Chrome"] } },
    { name: "mobile", use: { ...devices["Pixel 7"] } },
  ],
  webServer: {
    command: `npx vite --port ${PORT} --strictPort --host 127.0.0.1 --bypass-lock`,
    url: baseURL,
    reuseExistingServer: false,
    env: { VITE_API_PROXY: "" },
    timeout: 60_000,
  },
})
