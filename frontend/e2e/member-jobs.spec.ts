import { expect, test as base, type Page } from "@playwright/test"

// Members control their own jobs, against the in-browser fake (no backend,
// no network). Each flow runs in both themes; the playwright projects cover
// desktop and phone.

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

const HAIM = "HAIM – Women in Music Pt. III"
const controls = /^(Pause|Resume|Retry|Cancel) /

async function checkLayout(page: Page, theme: Theme) {
  await expect(page.locator("html")).toHaveClass(theme)
  const overflow = await page.evaluate(
    () =>
      document.documentElement.scrollWidth -
      document.documentElement.clientWidth
  )
  expect(overflow).toBeLessThanOrEqual(1)
}

/** Gives the admin `count` extra finished jobs (test only). */
async function addAdminJobs(page: Page, count: number) {
  await page.evaluate((n) => {
    const key = "musicbuddy.demo-library"
    const state = JSON.parse(sessionStorage.getItem(key)!) as {
      nextId: number
      jobs: Record<string, unknown>[]
    }
    for (let i = 0; i < n; i++) {
      state.jobs.push({
        id: state.nextId++,
        kind: "link_health",
        title: `Admin check ${i + 1}`,
        status: "done",
        progress: 100,
        error: null,
        user_id: 1,
        created_at: new Date().toISOString(),
        finished_at: new Date().toISOString(),
      })
    }
    sessionStorage.setItem(key, JSON.stringify(state))
  }, count)
}

for (const theme of ["light", "dark"] as const) {
  test.describe(`${theme} theme`, () => {
    test("a member cancels and retries their own download", async ({
      page,
    }, info) => {
      await seed(page, theme, 2)
      await page.goto("/jobs")
      const row = page.getByRole("row", { name: new RegExp(HAIM) })
      await expect(row.getByText("Queued", { exact: true })).toBeVisible()
      await row.getByRole("button", { name: `Cancel ${HAIM}` }).click()
      await expect(page.getByText(`Cancelled: ${HAIM}`)).toBeVisible()
      await expect(row.getByText("Cancelled", { exact: true })).toBeVisible()
      await expect(
        row.getByRole("button", { name: `Retry ${HAIM}` })
      ).toBeVisible()
      await checkLayout(page, theme)
      await page.screenshot({ path: info.outputPath("member-jobs.png") })

      // Retry from Downloads > Failed; it goes back to the queue.
      await page.goto("/downloads?tab=failed")
      const failed = page.getByRole("tabpanel", { name: /Failed/ })
      await failed
        .getByRole("button", { name: "Retry Women in Music Pt. III" })
        .click()
      await expect(
        page.getByText(`Retrying: Women in Music Pt. III`)
      ).toBeVisible()
      await expect(failed.getByText("No failed downloads")).toBeVisible()
      await page.getByRole("tab", { name: /Queue/ }).click()
      await expect(
        page
          .getByRole("tabpanel", { name: /Queue/ })
          .getByText("Women in Music Pt. III", { exact: true })
      ).toBeVisible()
      await checkLayout(page, theme)
    })

    test("members get no controls on jobs that aren't theirs or can't move", async ({
      page,
    }, info) => {
      await seed(page, theme, 2)
      await page.goto("/jobs")
      await expect(
        page.getByRole("row", { name: new RegExp(HAIM) })
      ).toBeVisible()
      // Other members' and the admin's jobs are not listed or controllable.
      for (const title of [
        /Parcels – Parcels/,
        /Outer Peace/,
        /Crumb – Jinx/,
      ]) {
        await expect(page.getByRole("row", { name: title })).toHaveCount(0)
      }
      await expect(
        page.getByRole("button", { name: /(Parcels|Outer Peace|Jinx)$/ })
      ).toHaveCount(0)

      // Riley's own rejected and pending requests have no controls either.
      await switchUser(page, 3, theme)
      await page.goto("/jobs")
      const rejected = page.getByRole("row", { name: /Outer Peace/ })
      const pending = page.getByRole("row", { name: /Parcels – Parcels/ })
      await expect(
        rejected.getByText("Rejected", { exact: true })
      ).toBeVisible()
      await expect(
        pending.getByText("Waiting for approval", { exact: true })
      ).toBeVisible()
      await expect(
        rejected.getByRole("button", { name: controls })
      ).toHaveCount(0)
      await expect(pending.getByRole("button", { name: controls })).toHaveCount(
        0
      )
      await expect(
        page.getByRole("row", { name: new RegExp(HAIM) })
      ).toHaveCount(0)
      await page.goto("/downloads?tab=failed")
      const failed = page.getByRole("tabpanel", { name: /Failed/ })
      await expect(
        failed.getByRole("listitem").filter({ hasText: "Outer Peace" })
      ).toContainText("Rejected")
      await expect(failed.getByRole("button", { name: /^Retry/ })).toHaveCount(
        0
      )
      await checkLayout(page, theme)
      await page.screenshot({ path: info.outputPath("member-no-controls.png") })
    })

    test("a member's pages and job types only count their own jobs", async ({
      page,
    }, info) => {
      await seed(page, theme, 2)
      await page.goto("/jobs")
      await expect(
        page.getByRole("row", { name: new RegExp(HAIM) })
      ).toBeVisible()
      await addAdminJobs(page, 30)
      await page.reload()
      const range = page.getByTestId("jobs-range")
      await expect(range).toHaveText("1–1 of 1")
      await expect(
        page.getByRole("table", { name: "Jobs" }).locator("tbody > tr")
      ).toHaveCount(1)
      await expect(
        page.getByRole("button", { name: "Next page" })
      ).toBeDisabled()
      await expect(
        page.getByRole("button", { name: "Previous page" })
      ).toBeDisabled()
      await expect(page.getByRole("row", { name: /Admin check/ })).toHaveCount(
        0
      )
      // Only the member's own job types are offered.
      await page.getByRole("combobox", { name: "Job type" }).click()
      await expect(page.getByRole("option")).toHaveText([
        "All types",
        "Download",
      ])
      await page.getByRole("option", { name: "Download" }).click()
      await expect(range).toHaveText("1–1 of 1")
      await checkLayout(page, theme)
      await page.screenshot({ path: info.outputPath("member-jobs-paged.png") })

      // The admin sees the extra jobs and pages through them.
      await switchUser(page, 1, theme)
      await page.goto("/jobs")
      await expect(range).toHaveText(/^1–25 of \d+$/)
      await expect(
        page.getByRole("button", { name: "Next page" })
      ).toBeEnabled()
    })

    test("retrying past the weekly quota shows the server's reason", async ({
      page,
    }) => {
      await seed(page, theme)
      await page.goto("/users")
      const jordan = page
        .getByRole("list", { name: "Household members" })
        .getByRole("listitem")
        .filter({ hasText: "Jordan Lee" })
      const gb = jordan.getByLabel("Downloads per week")
      await gb.fill("1")
      await gb.blur()
      await expect(page.getByText("Saved Jordan Lee")).toBeVisible()

      await switchUser(page, 2, theme)
      await page.goto("/jobs")
      const row = page.getByRole("row", { name: new RegExp(HAIM) })
      await row.getByRole("button", { name: `Cancel ${HAIM}` }).click()
      await row.getByRole("button", { name: `Retry ${HAIM}` }).click()
      await expect(page.getByText(`Couldn't retry ${HAIM}`)).toBeVisible()
      await expect(
        page.getByText("Weekly download quota reached")
      ).toBeVisible()
      await expect(row.getByText("Cancelled", { exact: true })).toBeVisible()
      await checkLayout(page, theme)
    })
  })
}
