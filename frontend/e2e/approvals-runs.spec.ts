import { expect, test as base, type Page } from "@playwright/test"

// M2 fixes against the in-browser fake (no backend, no network): monitoring
// that waits for an admin (202), rejected jobs, per-job attempts and the
// approve-past-quota 409. Each flow runs in both themes, and the playwright
// projects cover desktop and phone.

type Theme = "light" | "dark"

const test = base.extend<{ guard: { errors: string[] } }>({
  guard: [
    async ({ page, baseURL }, use) => {
      const errors: string[] = []
      page.on("console", (m) => {
        if (m.type() === "error") errors.push(`console: ${m.text()}`)
      })
      page.on("pageerror", (e) => errors.push(`pageerror: ${e.message}`))
      await page.route("**/*", (route) => {
        const url = route.request().url()
        if (url.startsWith(baseURL!) || url.startsWith("data:")) {
          return route.continue()
        }
        errors.push(`remote request: ${url}`)
        return route.abort()
      })
      await use({ errors })
      expect(errors).toEqual([])
    },
    { auto: true },
  ],
})

/** userId 1 is the admin, 2 and 3 members; 3 (Riley) needs approval. */
async function seed(page: Page, theme: Theme, userId = 1) {
  await page.addInitScript(
    ([t, id]) => {
      localStorage.setItem("musicbuddy.theme", t as string)
      localStorage.setItem("musicbuddy.fake-scenario", "demo")
      if (!sessionStorage.getItem("musicbuddy.fake-state")) {
        sessionStorage.setItem(
          "musicbuddy.fake-state",
          JSON.stringify({ userId: id, themes: { [id as number]: t } })
        )
      }
    },
    [theme, userId] as const
  )
}

/** Same tab, another household member (the fake keeps the library). */
async function switchUser(page: Page, userId: number, theme: Theme) {
  await page.evaluate(
    ([id, t]) =>
      sessionStorage.setItem(
        "musicbuddy.fake-state",
        JSON.stringify({ userId: id, themes: { [id as number]: t } })
      ),
    [userId, theme] as const
  )
}

async function setQuota(page: Page, name: string, artistsPerWeek: string) {
  await page.goto("/users")
  const member = page
    .getByRole("list", { name: "Household members" })
    .getByRole("listitem")
    .filter({ hasText: name })
  const artists = member.getByLabel("Artists per week")
  await artists.fill(artistsPerWeek)
  await artists.press("Enter")
  await expect(page.getByText(`Saved ${name}`)).toBeVisible()
}

async function checkLayout(page: Page, theme: Theme) {
  await expect(page.locator("html")).toHaveClass(theme)
  const overflow = await page.evaluate(
    () =>
      document.documentElement.scrollWidth -
      document.documentElement.clientWidth
  )
  expect(overflow).toBeLessThanOrEqual(1)
}

for (const theme of ["light", "dark"] as const) {
  test.describe(`${theme} theme`, () => {
    test("monitoring waits for an admin, and a quota toasts", async ({
      page,
    }, info) => {
      await seed(page, theme, 3)
      await page.goto("/library?tab=artists")
      const panel = page.getByRole("tabpanel", { name: "Artists" })
      await panel.getByRole("button", { name: "Monitor Fleetwood Mac" }).click()
      const dialog = page.getByRole("dialog", { name: "Monitor Fleetwood Mac" })
      await dialog.getByRole("button", { name: "Monitor", exact: true }).click()
      await expect(dialog).toBeHidden()
      await expect(page.getByText("Waiting for admin approval")).toBeVisible()
      await checkLayout(page, theme)
      await page.screenshot({ path: info.outputPath("monitor-pending.png") })
      // 202: the artist is still shown as not monitored.
      await expect(
        panel.getByRole("button", { name: "Monitor Fleetwood Mac" })
      ).toBeVisible()
      await expect(
        panel.getByRole("button", {
          name: "Monitoring settings for Fleetwood Mac",
        })
      ).toHaveCount(0)

      // The admin sees the request; Jordan has hit the weekly cap (429).
      await switchUser(page, 1, theme)
      await page.goto("/downloads?tab=approvals")
      await expect(
        page
          .getByRole("tabpanel", { name: /Approvals/ })
          .getByRole("button", { name: "Approve Fleetwood Mac" })
      ).toBeVisible()
      await setQuota(page, "Jordan Lee", "2")
      await switchUser(page, 2, theme)
      await page.goto("/library?tab=artists")
      await page
        .getByRole("tabpanel", { name: "Artists" })
        .getByRole("button", { name: "Monitor Daft Punk" })
        .click()
      const daft = page.getByRole("dialog", { name: "Monitor Daft Punk" })
      await daft.getByRole("button", { name: "Monitor", exact: true }).click()
      await expect(page.getByText(/Weekly artist quota reached/)).toBeVisible()
      // The dialog stays open so nothing is lost.
      await expect(daft).toBeVisible()
    })

    test("jobs list attempts on demand and show rejected jobs", async ({
      page,
    }, info) => {
      await seed(page, theme)
      let runRequests = 0
      page.on("request", (r) => {
        if (/\/api\/jobs\/\d+\/runs/.test(r.url())) runRequests++
      })
      await page.goto("/jobs")
      const jinx = page.getByRole("row", { name: /Crumb – Jinx/ })
      const toggle = jinx.getByRole("button", {
        name: "Show attempts for Crumb – Jinx",
      })
      await expect(toggle).toHaveAttribute("aria-expanded", "false")
      await toggle.click()
      await expect(
        jinx.getByRole("button", { name: "Hide attempts for Crumb – Jinx" })
      ).toHaveAttribute("aria-expanded", "true")
      const attempts = page.getByRole("region", {
        name: "Attempts for Crumb – Jinx",
      })
      const items = attempts.getByRole("listitem")
      await expect(items).toHaveCount(3)
      await expect(items.nth(0)).toContainText("#1")
      await expect(items.nth(0).getByText("Failed")).toBeVisible()
      await expect(items.nth(1).getByText("Deferred")).toBeVisible()
      await expect(items.nth(1)).toContainText("Daily track cap reached")
      await expect(items.nth(2)).toContainText("three times in a row")

      // Held-back downloads stay queued with the next try ahead.
      const waiting = page.getByRole("row", { name: /Introvert/ })
      await expect(waiting.getByText("Queued", { exact: true })).toBeVisible()
      await expect(waiting.getByText(/Next try in \d+h/)).toBeVisible()

      // Rejected: terminal, no job controls.
      const rejected = page.getByRole("row", { name: /Outer Peace/ })
      await expect(
        rejected.getByText("Rejected", { exact: true })
      ).toBeVisible()
      await expect(
        rejected.getByRole("button", { name: /^Retry / })
      ).toHaveCount(0)
      await expect(
        rejected.getByRole("button", { name: /^(Resume|Cancel|Pause) / })
      ).toHaveCount(0)
      await rejected
        .getByRole("button", { name: /Show attempts for .*Outer Peace/ })
        .click()
      await expect(page.getByText(/No attempts yet/)).toBeVisible()

      await checkLayout(page, theme)
      await page.screenshot({
        path: info.outputPath("jobs-attempts.png"),
        fullPage: true,
      })
      // Runs are only fetched for rows that were opened.
      expect(runRequests).toBeLessThanOrEqual(2)
    })

    test("approve past quota toasts; rejected downloads can't be retried", async ({
      page,
    }, info) => {
      await seed(page, theme)
      await setQuota(page, "Riley Chen", "1")
      await page.goto("/downloads?tab=approvals")
      const panel = page.getByRole("tabpanel", { name: /Approvals/ })
      await panel.getByRole("button", { name: "Approve Men I Trust" }).click()
      await expect(page.getByText("Couldn't approve Men I Trust")).toBeVisible()
      await expect(
        page.getByText("Member's weekly quota reached")
      ).toBeVisible()
      await expect(
        panel.getByRole("button", { name: "Approve Men I Trust" })
      ).toBeVisible()
      await checkLayout(page, theme)
      await page.screenshot({ path: info.outputPath("approve-409.png") })

      await panel
        .getByRole("button", { name: "Reject Parcels – Parcels" })
        .click()
      await expect(page.getByText("Rejected: Parcels – Parcels")).toBeVisible()
      await page.getByRole("tab", { name: /Failed/ }).click()
      const failed = page.getByRole("tabpanel", { name: /Failed/ })
      const row = failed
        .getByRole("listitem")
        .filter({ hasText: "Parcels" })
        .first()
      await expect(row.getByText("Rejected", { exact: true })).toBeVisible()
      await expect(row.getByText("Not approved by an admin.")).toBeVisible()
      await expect(row.getByRole("button", { name: /^Retry/ })).toHaveCount(0)
      const outer = failed
        .getByRole("listitem")
        .filter({ hasText: "Outer Peace" })
      await expect(outer.getByText("Rejected", { exact: true })).toBeVisible()
      // Real failures keep their retry.
      await expect(
        failed.getByRole("button", { name: "Retry Jinx" })
      ).toBeVisible()
      await checkLayout(page, theme)
      await page.screenshot({
        path: info.outputPath("downloads-rejected.png"),
        fullPage: true,
      })
    })
  })
}
