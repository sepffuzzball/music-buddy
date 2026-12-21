import { expect, test as base, type Page } from "@playwright/test"

// M2 monitoring screens against the in-browser fake (no backend, no network):
// calendar, monitor dialog, approvals, settings, users, notifications.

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
async function seed(
  page: Page,
  {
    theme = "dark",
    userId = 1,
    scenario = "demo",
  }: { theme?: Theme; userId?: number; scenario?: "demo" | "empty" } = {}
) {
  await page.addInitScript(
    ([t, id, s]) => {
      localStorage.setItem("musicbuddy.theme", t as string)
      localStorage.setItem("musicbuddy.fake-scenario", s as string)
      if (!sessionStorage.getItem("musicbuddy.fake-state")) {
        sessionStorage.setItem(
          "musicbuddy.fake-state",
          JSON.stringify({ userId: id, themes: { [id as number]: t } })
        )
      }
    },
    [theme, userId, scenario] as const
  )
}

/** The simulated household (writes land after a short fake latency). */
const demoState = (page: Page) =>
  page.evaluate(() => sessionStorage.getItem("musicbuddy.demo-library") ?? "")

const heading = (page: Page, name: string) =>
  page.getByRole("heading", { level: 1, name, exact: true })

async function noHorizontalOverflow(page: Page) {
  const overflow = await page.evaluate(
    () =>
      document.documentElement.scrollWidth -
      document.documentElement.clientWidth
  )
  expect(overflow).toBeLessThanOrEqual(1)
}

test.describe("calendar", () => {
  test("month grid is keyboard navigable and shows the selected day", async ({
    page,
  }) => {
    await seed(page)
    await page.goto("/calendar?view=month&date=2026-12-17")
    const grid = page.getByRole("grid", { name: "December 2026" })
    await expect(grid).toBeVisible()
    const selected = grid.locator('[aria-selected="true"]')
    await expect(selected).toHaveAttribute("data-date", "2026-12-17")
    await selected.focus()
    await page.keyboard.press("ArrowRight")
    await expect(selected).toHaveAttribute("data-date", "2026-12-18")
    await expect(page.locator("[data-date='2026-12-18']")).toBeFocused()
    await page.keyboard.press("ArrowDown")
    await expect(page).toHaveURL(/date=2026-12-25/)
    await page.keyboard.press("PageDown")
    await expect(page.getByRole("grid", { name: "January 2027" })).toBeVisible()
    await expect(page.locator("[data-date='2027-01-25']")).toBeFocused()
    await expect(
      page.getByRole("region", { name: /Releases on Monday, January 25/ })
    ).toBeVisible()
  })

  test("switches views through the URL and filters by type", async ({
    page,
  }) => {
    await seed(page)
    await page.goto("/calendar?view=month")
    await page.getByRole("tab", { name: "Week" }).click()
    await expect(page).toHaveURL(/view=week/)
    await expect(page.getByRole("region", { name: /\(today\)/ })).toBeVisible()
    await page.getByRole("tab", { name: "List" }).click()
    await expect(page).toHaveURL(/view=list/)
    const list = page.getByRole("tabpanel", { name: "List" })
    await expect(list.getByRole("listitem").first()).toBeVisible()
    const before = await list.getByRole("listitem").count()

    await page.getByRole("combobox", { name: "Release type" }).click()
    await page.getByRole("option", { name: "EP" }).click()
    await expect(page).toHaveURL(/kind=ep/)
    await expect
      .poll(() => list.getByRole("listitem").count())
      .toBeLessThan(before)
    await expect(list.getByText(/· Album$/)).toHaveCount(0)
    await page.getByRole("button", { name: "Clear" }).click()
    await expect(page).not.toHaveURL(/kind=/)
  })

  test("phones open on the list view", async ({ page, isMobile }) => {
    test.skip(!isMobile, "mobile default only")
    await seed(page)
    await page.goto("/calendar")
    await expect(page.getByRole("tab", { name: "List" })).toHaveAttribute(
      "aria-selected",
      "true"
    )
    await noHorizontalOverflow(page)
  })

  test("an existing link is never shown again; rotating shows a new one", async ({
    page,
  }) => {
    await seed(page)
    await page.goto("/calendar")
    await page.getByRole("button", { name: "Subscribe" }).click()
    const dialog = page.getByRole("dialog", {
      name: "Subscribe to your calendar",
    })
    await expect(dialog.getByText("A link already exists")).toBeVisible()
    await expect(dialog.getByLabel("Your private link")).toHaveCount(0)
    await expect(dialog).not.toContainText("demo-feed-alex")
    await expect(
      dialog.getByRole("button", { name: "Create link" })
    ).toHaveCount(0)
    await dialog.getByRole("button", { name: "Rotate link" }).click()
    const confirm = page.getByRole("alertdialog", {
      name: "Rotate your calendar link?",
    })
    await expect(confirm.getByText("The old link stops working")).toBeVisible()
    await confirm.getByRole("button", { name: "Rotate link" }).click()
    const link = dialog.getByLabel("Your private link")
    await expect(link).toHaveValue(/\/calendar\.ics\?token=\w+$/)
    await expect(link).not.toHaveValue(/demo-feed-alex/)
    await expect(
      dialog.getByRole("button", { name: "Copy calendar link" })
    ).toBeVisible()

    // Shown once: reopening only says a link exists.
    await page.keyboard.press("Escape")
    await expect(dialog).toBeHidden()
    await page.getByRole("button", { name: "Subscribe" }).click()
    await expect(dialog.getByText("A link already exists")).toBeVisible()
    await expect(dialog.getByLabel("Your private link")).toHaveCount(0)
  })

  test("members without a link can create one", async ({ page }) => {
    await seed(page, { userId: 2 })
    await page.goto("/calendar")
    await page.getByRole("button", { name: "Subscribe" }).click()
    const dialog = page.getByRole("dialog", {
      name: "Subscribe to your calendar",
    })
    await dialog.getByRole("button", { name: "Create link" }).click()
    await expect(dialog.getByLabel("Your private link")).toHaveValue(
      /calendar\.ics\?token=/
    )
    await expect(
      dialog.getByRole("button", { name: "Rotate link" })
    ).toBeVisible()
  })
})

test("monitor dialog sets policy and release types", async ({ page }) => {
  await seed(page)
  await page.goto("/library?tab=artists")
  const panel = page.getByRole("tabpanel", { name: "Artists" })
  // Tame Impala is past the first page of artists: filter by name.
  await page.getByRole("searchbox", { name: "Filter library" }).fill("tame")
  await panel
    .getByRole("button", { name: "Monitoring settings for Tame Impala" })
    .click()
  const dialog = page.getByRole("dialog", { name: "Monitoring Tame Impala" })
  await dialog.getByRole("radio", { name: /Albums only/ }).check()
  await dialog.getByRole("button", { name: "Live" }).click()
  await expect(dialog.getByRole("button", { name: "Live" })).toHaveAttribute(
    "aria-pressed",
    "true"
  )
  await dialog.getByRole("button", { name: "Save" }).click()
  await expect(dialog).toBeHidden()
  await expect(page.getByText("Monitoring Tame Impala")).toBeVisible()
  await expect(panel.getByText(/Albums only/).first()).toBeVisible()

  await panel
    .getByRole("button", { name: "Monitoring settings for Tame Impala" })
    .click()
  await expect(page.getByRole("radio", { name: /Albums only/ })).toBeChecked()
  // Every type off blocks saving with an inline message.
  for (const t of ["Album", "EP", "Single", "Live"]) {
    await page.getByRole("button", { name: t, exact: true }).click()
  }
  await expect(page.getByText("Pick at least one release type.")).toBeVisible()
  await expect(page.getByRole("button", { name: "Save" })).toBeDisabled()
  await page.getByRole("button", { name: "Stop monitoring" }).click()
  await expect(
    panel.getByRole("button", { name: "Monitor Tame Impala" })
  ).toBeVisible()
  await page.getByRole("tab", { name: "Wanted" }).click()
  await expect(page.getByText("Lonerism")).toHaveCount(0)
})

test("admin approves and rejects member requests", async ({ page }) => {
  await seed(page)
  await page.goto("/downloads?tab=approvals")
  const panel = page.getByRole("tabpanel", { name: /Approvals/ })
  await expect(panel.getByText("Riley Chen").first()).toBeVisible()
  await panel.getByRole("button", { name: "Approve Parcels – Parcels" }).click()
  await expect(page.getByText("Approved: Parcels – Parcels")).toBeVisible()
  await panel.getByRole("button", { name: "Reject Men I Trust" }).click()
  await expect(panel.getByText("Nothing to approve")).toBeVisible()
  await page.getByRole("tab", { name: /Queue/ }).click()
  await expect(
    page
      .getByRole("tabpanel", { name: /Queue/ })
      .getByText("Parcels", { exact: true })
  ).toBeVisible()
})

test("a member who needs approval waits for an admin", async ({ page }) => {
  await seed(page, { userId: 3 })
  await page.goto("/downloads")
  await expect(page.getByRole("tab", { name: /Approvals/ })).toHaveCount(0)
  await page.getByRole("button", { name: "Search TIDAL" }).first().click()
  const dialog = page.getByRole("dialog", { name: "Search TIDAL" })
  await dialog.getByRole("searchbox", { name: "Search TIDAL" }).fill("volcano")
  await dialog.getByRole("button", { name: "Download Volcano" }).click()
  await expect(
    page.getByText("Volcano: waiting for admin approval")
  ).toBeVisible()
  await page.keyboard.press("Escape")
  await expect(
    page.getByRole("tabpanel", { name: /Queue/ }).getByText("Needs approval")
  ).toHaveCount(2)
})

test("a weekly quota shows a toast", async ({ page }) => {
  await seed(page)
  await page.goto("/users")
  const jordan = page
    .getByRole("list", { name: "Household members" })
    .getByRole("listitem")
    .filter({ hasText: "Jordan Lee" })
  const artists = jordan.getByLabel("Artists per week")
  await artists.fill("2")
  await artists.press("Enter")
  await expect(page.getByText("Saved Jordan Lee")).toBeVisible()

  // Same tab, sign in as Jordan (the fake accepts first names).
  await page.evaluate(() =>
    sessionStorage.setItem(
      "musicbuddy.fake-state",
      JSON.stringify({ userId: 2, themes: { 2: "dark" } })
    )
  )
  await page.goto("/library")
  await page.getByRole("button", { name: "Search TIDAL" }).first().click()
  const dialog = page.getByRole("dialog", { name: "Search TIDAL" })
  await dialog.getByRole("searchbox", { name: "Search TIDAL" }).fill("jungle")
  await dialog.getByRole("button", { name: "Monitor Jungle" }).click()
  await page
    .getByRole("dialog", { name: "Add Jungle" })
    .getByRole("button", { name: "Add artist" })
    .click()
  await expect(page.getByText(/Weekly artist quota reached/)).toBeVisible()
})

test("settings show server validation inline", async ({ page }) => {
  await seed(page)
  await page.goto("/settings")
  const section = page.getByRole("form", { name: "Downloads & quality" })
  const concurrency = section.getByLabel("Parallel downloads")
  await concurrency.fill("3")
  await section
    .getByRole("button", { name: "Save downloads & quality" })
    .click()
  await expect(concurrency).toHaveAttribute("aria-invalid", "true")
  await expect(section.getByText("Must be between 1 and 2")).toBeVisible()
  await expect(section.getByText("Fix the highlighted field")).toBeVisible()
  await concurrency.fill("2")
  await section
    .getByRole("button", { name: "Save downloads & quality" })
    .click()
  await expect(page.getByText("Downloads & quality saved")).toBeVisible()
  await expect(concurrency).not.toHaveAttribute("aria-invalid", "true")

  const rate = page.getByRole("form", { name: "Rate limits" })
  const fieldset = rate.getByRole("group", { name: "Pause between tracks" })
  await fieldset.getByLabel("Maximum").fill("1")
  await rate.getByRole("button", { name: "Save rate limits" }).click()
  await expect(
    rate.getByText("Maximum must be at least the minimum")
  ).toBeVisible()

  const schedules = page.getByRole("form", { name: "Schedules" })
  await schedules.getByLabel("Link health").fill("every hour")
  await expect(schedules.getByText("Not a valid schedule yet")).toBeVisible()
  await schedules.getByRole("button", { name: "Save schedules" }).click()
  await expect(
    schedules.getByText("Not a valid cron expression (5 fields)")
  ).toBeVisible()
})

test("Apprise URLs are write-only and can send a test", async ({ page }) => {
  await seed(page)
  await page.goto("/settings#notifications")
  const section = page.getByRole("form", { name: "Notifications" })
  await expect(section.getByText("discord://••••••")).toBeVisible()
  await expect(section.getByText(/demo-token/)).toHaveCount(0)
  await section.getByLabel("Replace with").fill("not a url")
  await section.getByRole("button", { name: "Save notifications" }).click()
  await expect(section.getByText(/isn't an Apprise URL/)).toBeVisible()
  await section.getByLabel("Replace with").fill("ntfy://household-alerts")
  await section.getByRole("button", { name: "Save notifications" }).click()
  await expect(section.getByText("ntfy://••••••")).toBeVisible()
  await expect(section.getByText("discord://••••••")).toHaveCount(0)
  await section.getByRole("button", { name: "Send test" }).click()
  await expect(page.getByText("Test notification sent")).toBeVisible()
  await expect(
    page.getByRole("button", { name: "Notifications, 4 unread" })
  ).toBeVisible()
})

test("users: approval switch and quota validation", async ({ page }) => {
  await seed(page)
  await page.goto("/users")
  const jordan = page
    .getByRole("list", { name: "Household members" })
    .getByRole("listitem")
    .filter({ hasText: "Jordan Lee" })
  const toggle = jordan.getByRole("switch", { name: "Needs approval" })
  await expect(toggle).not.toBeChecked()
  await toggle.click()
  await expect(page.getByText("Saved Jordan Lee")).toBeVisible()
  await expect(toggle).toBeChecked()
  const gb = jordan.getByLabel("Downloads per week")
  await gb.fill("lots")
  await gb.blur()
  await expect(gb).toHaveAttribute("aria-invalid", "true")
  await expect(jordan.getByText(/Enter a number of GB/)).toBeVisible()
  await gb.fill("12.5")
  await gb.blur()
  await expect(gb).not.toHaveAttribute("aria-invalid", "true")
  await expect.poll(() => demoState(page)).toContain('"quota_gb_week":12.5')
  await page.reload()
  await expect(
    page
      .getByRole("list", { name: "Household members" })
      .getByRole("listitem")
      .filter({ hasText: "Jordan Lee" })
      .getByLabel("Downloads per week")
  ).toHaveValue("12.5")
  await expect(
    page
      .getByRole("list", { name: "Household members" })
      .getByRole("listitem")
      .filter({ hasText: "Alex Morgan" })
  ).toContainText("Admins have no approvals or quotas.")
})

test("notifications: mark one read from the header", async ({ page }) => {
  await seed(page)
  await page.goto("/")
  await page.getByRole("button", { name: "Notifications, 3 unread" }).click()
  await page
    .getByRole("button", { name: "Link health check failed, unread" })
    .click()
  await expect(
    page.getByRole("button", { name: "Notifications, 2 unread" })
  ).toBeVisible()
  await expect.poll(() => demoState(page)).toContain('"read":true')
  await page.reload()
  await expect(
    page.getByRole("button", { name: "Notifications, 2 unread" })
  ).toBeVisible()
})

test("jobs show limits, schedules and per-job details", async ({
  page,
  isMobile,
}) => {
  await seed(page)
  await page.goto("/jobs")
  const limits = page.getByRole("region", { name: "Limits" })
  await expect(limits.getByText("Tracks", { exact: true })).toBeVisible()
  await expect(limits.getByText(/Paused · \d+ min/)).toBeVisible()
  await expect(limits.getByText("2× HTTP 429 in a row")).toBeVisible()
  await expect(
    page.getByRole("region", { name: "Schedules" }).getByText("0 */6 * * *")
  ).toBeVisible()
  const row = page.getByRole("row", { name: /Glass Animals – Dreamland/ })
  await expect(row.getByText(/only available in 16-bit/)).toBeVisible()
  if (!isMobile) {
    await expect(
      page.getByRole("columnheader", { name: "Attempts" })
    ).toBeVisible()
  }
})

test("members don't see admin panels", async ({ page }) => {
  await seed(page, { userId: 2 })
  await page.goto("/jobs")
  await expect(heading(page, "Jobs")).toBeVisible()
  await expect(page.getByRole("region", { name: "Limits" })).toHaveCount(0)
  await page.goto("/settings")
  await expect(page.getByRole("form", { name: "Rate limits" })).toHaveCount(0)
})

// Every new page state in both themes, on desktop and phone (UI-05, UI-06).
const states = [
  { name: "calendar-month", path: "/calendar?view=month", title: "Calendar" },
  { name: "calendar-week", path: "/calendar?view=week", title: "Calendar" },
  { name: "calendar-list", path: "/calendar?view=list", title: "Calendar" },
  { name: "wanted", path: "/library?tab=wanted", title: "Library" },
  { name: "approvals", path: "/downloads?tab=approvals", title: "Downloads" },
  { name: "jobs", path: "/jobs", title: "Jobs" },
  { name: "settings", path: "/settings", title: "Settings" },
  { name: "users", path: "/users", title: "Users" },
] as const

for (const theme of ["light", "dark"] as const) {
  test.describe(`${theme} theme`, () => {
    for (const state of states) {
      test(`${state.name} renders without overflow`, async ({ page }, info) => {
        await seed(page, { theme })
        await page.goto(state.path)
        await expect(heading(page, state.title)).toBeVisible()
        await expect(page.locator("html")).toHaveClass(theme)
        await page.waitForLoadState("networkidle")
        await noHorizontalOverflow(page)
        await page.screenshot({
          path: info.outputPath(`${state.name}.png`),
          fullPage: true,
        })
      })
    }

    test("monitor dialog and notifications popover", async ({ page }, info) => {
      await seed(page, { theme })
      await page.goto("/library?tab=artists")
      await page
        .getByRole("searchbox", { name: "Filter library" })
        .fill("tame impala")
      await page
        .getByRole("button", { name: "Monitoring settings for Tame Impala" })
        .click()
      await expect(page.getByRole("dialog")).toBeVisible()
      await page.screenshot({ path: info.outputPath("monitor-dialog.png") })
      await page.keyboard.press("Escape")
      await page
        .getByRole("button", { name: /Notifications, 3 unread/ })
        .click()
      await expect(page.getByText("Mark all read")).toBeVisible()
      await page.screenshot({ path: info.outputPath("notifications.png") })
    })

    test("empty scenario calendar and approvals", async ({ page }) => {
      await seed(page, { theme, scenario: "empty" })
      await page.goto("/calendar?view=list")
      await expect(page.getByText("No upcoming releases")).toBeVisible()
      await page.goto("/downloads?tab=approvals")
      await expect(page.getByText("Nothing to approve")).toBeVisible()
      await page.goto("/library?tab=wanted")
      await expect(page.getByText("Nothing wanted")).toBeVisible()
    })
  })
}
