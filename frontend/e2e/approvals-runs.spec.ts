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

const LIBRARY_KEY = "musicbuddy.demo-library"

/**
 * Adds `count` old, finished metadata checks to the simulated library (test
 * only; the demo seed stays small). The oldest one failed, so it has a
 * Retry control. Returns how many jobs the admin now sees.
 */
async function addOldJobs(page: Page, count: number) {
  return page.evaluate(
    ([key, n]) => {
      const state = JSON.parse(sessionStorage.getItem(key as string)!) as {
        nextId: number
        jobs: Record<string, unknown>[]
      }
      for (let i = 0; i < (n as number); i++) {
        const created = new Date(Date.UTC(2020, 0, 1) - i * 60_000)
        state.jobs.push({
          id: state.nextId++,
          kind: "metadata_verify",
          title: `Old check ${i + 1}`,
          status: i === (n as number) - 1 ? "failed" : "done",
          progress: 100,
          error: null,
          created_at: created.toISOString(),
          finished_at: created.toISOString(),
        })
      }
      sessionStorage.setItem(key as string, JSON.stringify(state))
      return state.jobs.length
    },
    [LIBRARY_KEY, count] as const
  )
}

/** Drops the added checks again, except the failed oldest one. */
async function pruneOldJobs(page: Page) {
  return page.evaluate((key) => {
    const state = JSON.parse(sessionStorage.getItem(key)!) as {
      jobs: { title: string; status: string }[]
    }
    state.jobs = state.jobs.filter(
      (j) => !j.title.startsWith("Old check ") || j.status === "failed"
    )
    sessionStorage.setItem(key, JSON.stringify(state))
    return state.jobs.length
  }, LIBRARY_KEY)
}

/** Patches one stored job (found by title) in the simulated library. */
async function editJob(
  page: Page,
  title: RegExp,
  patch: Record<string, unknown>
) {
  await page.evaluate(
    ([key, source, flags, fields]) => {
      const state = JSON.parse(sessionStorage.getItem(key)!) as {
        jobs: Record<string, unknown>[]
      }
      const pattern = new RegExp(source, flags)
      Object.assign(
        state.jobs.find((j) => pattern.test(String(j.title)))!,
        fields
      )
      sessionStorage.setItem(key, JSON.stringify(state))
    },
    [LIBRARY_KEY, title.source, title.flags, patch] as const
  )
}

async function pickJobType(page: Page, name: string) {
  await page.getByRole("combobox", { name: "Job type" }).click()
  await page.getByRole("option", { name, exact: true }).click()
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

    test("jobs page through a long history and filter by type", async ({
      page,
    }, info) => {
      await seed(page, theme)
      await page.goto("/jobs")
      await expect(
        page.getByRole("row", { name: /Crumb – Jinx/ })
      ).toBeVisible()
      const total = await addOldJobs(page, 40)
      await page.reload()

      const range = page.getByTestId("jobs-range")
      const prev = page.getByRole("button", { name: "Previous page" })
      const next = page.getByRole("button", { name: "Next page" })
      const table = page.getByRole("table", { name: "Jobs" })
      const rows = table.locator("tbody > tr")
      await expect(range).toHaveText(`1–25 of ${total}`)
      await expect(rows).toHaveCount(25)
      await expect(prev).toBeDisabled()
      await expect(next).toBeEnabled()
      await checkLayout(page, theme)

      await next.click()
      await expect(range).toHaveText(`26–50 of ${total}`)
      await expect(prev).toBeEnabled()
      await expect(page.getByRole("row", { name: /Crumb – Jinx/ })).toHaveCount(
        0
      )
      await next.click()
      await expect(range).toHaveText(`51–${total} of ${total}`)
      await expect(next).toBeDisabled()
      await expect(
        page.getByRole("row", { name: /Old check 40/ })
      ).toBeVisible()

      // Filtering starts over on the first page, with readable type names.
      await page.getByRole("combobox", { name: "Job type" }).click()
      for (const name of ["All types", "Discography sync", "Link health"]) {
        await expect(
          page.getByRole("option", { name, exact: true })
        ).toBeVisible()
      }
      await expect(page.getByRole("option", { name: /_/ })).toHaveCount(0)
      await page.keyboard.press("Escape")
      await pickJobType(page, "Link health")
      await expect(range).toHaveText("1–1 of 1")
      await expect(rows).toHaveCount(1)
      await expect(
        table.getByRole("row", { name: /Link health/ })
      ).toBeVisible()
      await expect(prev).toBeDisabled()
      await expect(next).toBeDisabled()
      await pickJobType(page, "Metadata verify")
      await expect(range).toHaveText("1–25 of 41")
      await next.click()
      await expect(range).toHaveText("26–41 of 41")
      await pickJobType(page, "All types")
      await expect(range).toHaveText(`1–25 of ${total}`)
      await checkLayout(page, theme)
      await page.screenshot({
        path: info.outputPath("jobs-paged.png"),
        fullPage: true,
      })

      // Jobs pruned under the last page: it steps back to one with rows.
      await next.click()
      await next.click()
      await expect(range).toHaveText(`51–${total} of ${total}`)
      const left = await pruneOldJobs(page)
      await page
        .getByRole("button", { name: "Retry Old check 40", exact: true })
        .click()
      await expect(page.getByText("Retrying: Old check 40")).toBeVisible()
      await expect(range).toHaveText(`1–${left} of ${left}`)
      await expect(prev).toBeDisabled()
      await expect(next).toBeDisabled()
      await expect(
        page.getByRole("row", { name: /Old check 40/ })
      ).toBeVisible()
    })

    test("noisy warnings fold away and attempt restarts are flagged", async ({
      page,
    }, info) => {
      await seed(page, theme)
      await page.goto("/jobs")
      const sync = page.getByRole("row", { name: /^Discography sync/ })
      const warnings = sync.getByRole("list", {
        name: "Warnings for Discography sync",
      })
      await expect(warnings.getByRole("listitem")).toHaveCount(1)
      await expect(warnings).toContainText("MusicBrainz answered 503")
      const more = sync.getByRole("button", {
        name: "Show 2 more warnings for Discography sync",
      })
      await expect(more).toHaveText("Show 2 more")
      await expect(more).toHaveAttribute("aria-expanded", "false")
      await more.focus()
      await page.keyboard.press("Enter")
      await expect(warnings.getByRole("listitem")).toHaveCount(3)
      // Expanded warnings keep their full text.
      await expect(warnings.getByRole("listitem").nth(2)).toHaveText(
        "Warning: Crumb's discography changed since the last sync (2 new singles), so the release calendar was rebuilt from scratch."
      )
      const hide = sync.getByRole("button", {
        name: "Hide extra warnings for Discography sync",
      })
      await expect(hide).toHaveAttribute("aria-expanded", "true")
      await expect(hide).toHaveText("Hide")
      await checkLayout(page, theme)
      await page.screenshot({ path: info.outputPath("jobs-warnings.png") })
      await hide.click()
      await expect(warnings.getByRole("listitem")).toHaveCount(1)
      // One warning: nothing to fold.
      await expect(
        page
          .getByRole("row", { name: /Introvert/ })
          .getByRole("button", { name: /^Show \d+ more/ })
      ).toHaveCount(0)

      // Two failures, then a retry whose attempt count drops back to 1:
      // numbered by position (oldest first), the restart flagged neutrally.
      await sync
        .getByRole("button", { name: "Show attempts for Discography sync" })
        .click()
      const attempts = page.getByRole("region", {
        name: "Attempts for Discography sync",
      })
      const items = attempts.getByRole("listitem")
      await expect(items).toHaveCount(3)
      for (const [i, n] of ["#1", "#2", "#3"].entries()) {
        await expect(items.nth(i)).toContainText(n)
      }
      await expect(items.nth(0)).toContainText("HTTP 503")
      await expect(items.nth(2)).toContainText("Attempt count restarted")
      await expect(items.nth(2).getByText("Running")).toBeVisible()
      await expect(items.nth(1)).not.toContainText("Attempt count restarted")
      await expect(attempts).not.toContainText(/manual/i)
      // The job's own counter keeps its meaning (this retry cycle).
      if (info.project.name === "desktop") {
        await expect(sync.getByRole("cell").nth(4)).toHaveText("1")
      }
      await checkLayout(page, theme)
      await page.screenshot({ path: info.outputPath("jobs-retried.png") })
    })

    test("repeated attempt numbers aren't restarts; open attempts follow the job", async ({
      page,
    }) => {
      await seed(page, theme)
      await page.goto("/jobs")
      await expect(
        page.getByRole("row", { name: /Crumb – Jinx/ })
      ).toBeVisible()
      const now = Date.now()
      const at = (minutesAgo: number) =>
        new Date(now - minutesAgo * 60_000).toISOString()
      // A deferral (quota, provider pause, worker shutdown) repeats attempt 1.
      await editJob(page, /Introvert/, {
        runs: [
          {
            attempt: 1,
            status: "deferred",
            error: "Daily track cap reached. Downloads resume tomorrow.",
            started_at: at(30),
            finished_at: at(30),
          },
          {
            attempt: 1,
            status: "deferred",
            error: "Worker shut down; trying again.",
            started_at: at(20),
            finished_at: at(20),
          },
        ],
      })
      await page.reload()
      const introvert = page.getByRole("row", { name: /Introvert/ })
      await introvert
        .getByRole("button", { name: /^Show attempts for/ })
        .click()
      const waiting = page
        .getByRole("region", { name: /^Attempts for .*Introvert/ })
        .getByRole("listitem")
      await expect(waiting).toHaveCount(2)
      await expect(waiting.nth(0)).toContainText("#1")
      await expect(waiting.nth(1)).toContainText("#2")
      await expect(waiting.nth(1)).toContainText("Worker shut down")
      await expect(
        page.getByText("Attempt count restarted", { exact: true })
      ).toHaveCount(0)

      // Jinx's open attempts refresh as it's retried and picked up again.
      const jinx = page.getByRole("row", { name: /Crumb – Jinx/ })
      await jinx
        .getByRole("button", { name: "Show attempts for Crumb – Jinx" })
        .click()
      const runs = page
        .getByRole("region", { name: "Attempts for Crumb – Jinx" })
        .getByRole("listitem")
      await expect(runs).toHaveCount(3)
      await jinx.getByRole("button", { name: "Retry Crumb – Jinx" }).click()
      await expect(jinx.getByText("Queued", { exact: true })).toBeVisible()
      await editJob(page, /Crumb – Jinx/, {
        status: "running",
        started_at: at(0),
      })
      // Any job refresh (here another job's action) brings the new state.
      await page
        .getByRole("row", { name: /^Recycle purge/ })
        .getByRole("button", { name: "Pause Recycle purge" })
        .click()
      await expect(page.getByText("Paused: Recycle purge")).toBeVisible()
      await expect(runs).toHaveCount(4)
      await expect(runs.nth(3)).toContainText("#4")
      await expect(runs.nth(3)).toContainText("Attempt count restarted")
      await expect(runs.nth(3).getByText("Running")).toBeVisible()
      const starts = await runs
        .locator("time")
        .evaluateAll((els) => els.map((e) => e.getAttribute("datetime")!))
      expect(starts).toHaveLength(4)
      expect(starts).toEqual([...starts].sort())
      await checkLayout(page, theme)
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
