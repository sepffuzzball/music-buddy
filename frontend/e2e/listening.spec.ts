import { expect, test as base, type Page } from "@playwright/test"

// M3 against the in-browser fake (no backend, no network): stats scope and
// range, the now playing poll, the submission token (shown once), relays,
// history import, and the admin-only Plex webhook and account mapping.
// Each flow runs in both themes; the playwright projects cover desktop and
// phone.

type Theme = "light" | "dark"
type Scenario = "demo" | "empty"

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

/** userId 1 is the admin (Alex), 2 Jordan and 3 Riley are members. */
async function seed(
  page: Page,
  theme: Theme,
  userId = 1,
  scenario: Scenario = "demo"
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

async function checkLayout(page: Page, theme: Theme) {
  await expect(page.locator("html")).toHaveClass(theme)
  const overflow = await page.evaluate(
    () =>
      document.documentElement.scrollWidth -
      document.documentElement.clientWidth
  )
  expect(overflow).toBeLessThanOrEqual(1)
}

const heading = (page: Page, name: string) =>
  page.getByRole("heading", { level: 1, name, exact: true })

/** The big number on a stat card ("Plays", "Time listened", ...). */
const statValue = (page: Page, label: string) =>
  page
    .locator("[data-slot=card]")
    .filter({ has: page.getByText(label, { exact: true }) })
    .locator("p.text-3xl")

const plays = async (page: Page) =>
  Number((await statValue(page, "Plays").innerText()).replaceAll(",", ""))

for (const theme of ["light", "dark"] as const) {
  test.describe(`${theme} theme`, () => {
    test("stats switch scope and range", async ({ page }, info) => {
      await seed(page, theme)
      await page.goto("/stats")
      await expect(heading(page, "Stats")).toBeVisible()
      await expect(
        page.getByText("Your listening over the last 30 days.")
      ).toBeVisible()
      await expect(page.getByRole("tab", { name: "Month" })).toHaveAttribute(
        "aria-selected",
        "true"
      )
      await expect(page.getByText(/^Times shown in .+/)).toBeVisible()
      const month = await plays(page)
      expect(month).toBeGreaterThan(0)

      await page.getByRole("tab", { name: "Week" }).click()
      await expect(page).toHaveURL(/range=week/)
      await expect(
        page.getByText("Your listening over the last 7 days.")
      ).toBeVisible()
      await expect.poll(() => plays(page)).toBeLessThan(month)

      await page.getByRole("radio", { name: "Household" }).click()
      await expect(page).toHaveURL(/scope=household/)
      await expect(
        page.getByText("The household's listening over the last 7 days.")
      ).toBeVisible()
      const recent = page.getByRole("list", { name: "Recent listens" })
      await expect(recent.getByRole("listitem")).toHaveCount(20)
      await expect(
        page.getByRole("list", { name: "Top artists" })
      ).toBeVisible()
      await expect(
        page
          .getByRole("list", { name: "Plays by weekday" })
          .getByRole("listitem")
      ).toHaveCount(7)

      // Admins can look at one person.
      await page.getByRole("combobox", { name: "One person's stats" }).click()
      await page.getByRole("option", { name: "Riley Chen" }).click()
      await expect(page).toHaveURL(/scope=user/)
      await expect(page).toHaveURL(/person=3/)
      await expect(
        page.getByText("Riley Chen's listening over the last 7 days.")
      ).toBeVisible()
      await expect(
        page.getByRole("radio", { name: "Household" })
      ).toHaveAttribute("aria-checked", "false")

      await page.getByRole("tab", { name: "All time" }).click()
      await expect(
        page.getByText("Riley Chen's listening over all time.")
      ).toBeVisible()
      // The hour chart has a table for anyone who asks.
      await page.getByRole("button", { name: "Table" }).click()
      const table = page.getByRole("table").filter({ hasText: "Hour" })
      await expect(table).toBeVisible()
      await expect(table.getByRole("row")).toHaveCount(25)
      await expect(page.getByRole("button", { name: "Chart" })).toHaveAttribute(
        "aria-pressed",
        "true"
      )
      await checkLayout(page, theme)
      await page.screenshot({
        path: info.outputPath("stats.png"),
        fullPage: true,
      })
    })

    test("members see only me and household stats", async ({ page }) => {
      await seed(page, theme, 2)
      await page.goto("/stats?scope=user&person=3")
      await expect(heading(page, "Stats")).toBeVisible()
      // A member's "one person" link falls back to their own stats.
      await expect(
        page.getByText("Your listening over the last 30 days.")
      ).toBeVisible()
      await expect(
        page.getByRole("combobox", { name: "One person's stats" })
      ).toHaveCount(0)
      await expect(page.getByRole("radio", { name: "Me" })).toHaveAttribute(
        "aria-checked",
        "true"
      )
      await checkLayout(page, theme)
    })

    test("now playing updates on the next poll", async ({ page }, info) => {
      await page.clock.install()
      await seed(page, theme)
      await page.goto("/")
      const hero = page.getByRole("region", { name: "Let It Happen" })
      await expect(hero).toBeVisible()
      await expect(hero.getByText("Jordan Lee")).toBeVisible()
      await expect(hero.getByText("Plexamp · Living Room")).toBeVisible()
      const others = page.getByRole("region", { name: "Also listening" })
      await expect(others.getByText("Kyoto")).toBeVisible()
      await expect(others.getByText("Paused")).toBeVisible()
      await checkLayout(page, theme)
      await page.screenshot({ path: info.outputPath("home-now-playing.png") })

      // Jordan skips ahead and Riley stops; Home sees it on the next poll.
      await page.evaluate(() => {
        const key = "musicbuddy.demo-library"
        const state = JSON.parse(sessionStorage.getItem(key)!) as {
          listening: { nowPlaying: Record<string, unknown>[] }
        }
        state.listening.nowPlaying = [
          {
            ...state.listening.nowPlaying[0],
            slug: "mordechai",
            track: 1,
            position_ms: 0,
            updated_at: Date.now(),
          },
        ]
        sessionStorage.setItem(key, JSON.stringify(state))
      })
      await expect(hero).toBeVisible()
      await page.clock.fastForward(16_000)
      const next = page.getByRole("region", { name: "Time (You and I)" })
      await expect(next).toBeVisible()
      await expect(next.getByText("Khruangbin")).toBeVisible()
      await expect(others).toHaveCount(0)
      await checkLayout(page, theme)
    })

    test("submission token is shown once; rotating asks first", async ({
      page,
    }, info) => {
      await seed(page, theme, 3)
      await page.goto("/settings")
      const card = page.locator("#listening")
      await expect(card.getByText("No token")).toBeVisible()
      await expect(
        card.getByRole("textbox", { name: "Custom URL" })
      ).toHaveValue(/^http/)
      await card.getByRole("button", { name: "Create token" }).click()
      const field = card.getByRole("textbox", { name: "Your token" })
      await expect(field).toBeVisible()
      const first = await field.inputValue()
      expect(first.length).toBeGreaterThan(10)
      await expect(card.getByText("it is only shown once")).toBeVisible()
      await expect(
        card.getByRole("button", { name: "Copy token" })
      ).toBeVisible()
      await checkLayout(page, theme)
      await page.screenshot({ path: info.outputPath("settings-token.png") })

      // Gone after a reload: the server never sends it again.
      await page.reload()
      await expect(card.getByText("Token active")).toBeVisible()
      await expect(
        card.getByRole("textbox", { name: "Your token" })
      ).toHaveCount(0)
      await expect(page.getByText(first)).toHaveCount(0)

      await card.getByRole("button", { name: "Rotate token" }).click()
      const confirm = page.getByRole("alertdialog", {
        name: "Rotate your submission token?",
      })
      await confirm.getByRole("button", { name: "Keep current token" }).click()
      await expect(confirm).toBeHidden()
      await expect(
        card.getByRole("textbox", { name: "Your token" })
      ).toHaveCount(0)
      await card.getByRole("button", { name: "Rotate token" }).click()
      await confirm.getByRole("button", { name: "Rotate token" }).click()
      await expect(
        card.getByRole("textbox", { name: "Your token" })
      ).toBeVisible()
      expect(
        await card.getByRole("textbox", { name: "Your token" }).inputValue()
      ).not.toBe(first)
    })

    test("relays link and unlink", async ({ page }, info) => {
      await seed(page, theme, 2)
      await page.goto("/settings")
      const card = page.locator("#listening")
      const token = card.getByLabel("ListenBrainz user token")
      await token.fill("not-a-token")
      await card.getByRole("button", { name: "Link ListenBrainz" }).click()
      await expect(card.getByText("ListenBrainz didn't accept")).toBeVisible()
      await expect(token).toHaveAttribute("aria-invalid", "true")
      await token.fill("6f1c0a3e-2b7d-4c8e-9f10-0a1b2c3d4e5f")
      await card.getByRole("button", { name: "Link ListenBrainz" }).click()
      await expect(
        page.getByText("Relaying to ListenBrainz as jordanlee")
      ).toBeVisible()
      await card.getByRole("button", { name: "Unlink ListenBrainz" }).click()
      await expect(page.getByText("ListenBrainz unlinked")).toBeVisible()
      await expect(card.getByLabel("ListenBrainz user token")).toBeVisible()

      // Last.fm: same-tab round trip back to Settings.
      await card.getByRole("button", { name: "Connect Last.fm" }).click()
      await expect(heading(page, "Settings")).toBeVisible()
      await expect(
        card.getByRole("button", { name: "Unlink Last.fm" })
      ).toBeVisible()
      await expect(card.getByText("Linked as jordanlee")).toBeVisible()
      await checkLayout(page, theme)
      await page.screenshot({ path: info.outputPath("settings-relays.png") })
      await card.getByRole("button", { name: "Unlink Last.fm" }).click()
      await expect(
        card.getByRole("button", { name: "Connect Last.fm" })
      ).toBeVisible()
    })

    test("Last.fm is disabled when the server has no credentials", async ({
      page,
    }) => {
      await seed(page, theme, 1, "empty")
      await page.goto("/settings")
      const card = page.locator("#listening")
      await expect(
        card.getByRole("button", { name: "Connect Last.fm" })
      ).toBeDisabled()
      await expect(
        card.getByText(/an admin needs to add Last.fm API credentials/)
      ).toBeVisible()
      await checkLayout(page, theme)
    })

    test("history import uploads and links to its job", async ({ page }) => {
      await seed(page, theme)
      await page.goto("/settings")
      const card = page.locator("#listening")
      await card.getByLabel("Format").click()
      await page
        .getByRole("option", { name: "Last.fm scrobbles (.csv)" })
        .click()
      const upload = card.getByRole("button", { name: "Upload and import" })
      await expect(upload).toBeDisabled()
      await card.getByLabel("File").setInputFiles({
        name: "scrobbles.csv",
        mimeType: "text/csv",
        buffer: Buffer.from("uts,artist,album,track\n1,A,B,C\n"),
      })
      await expect(card.getByText(/scrobbles\.csv · \d+ B/)).toBeVisible()
      await upload.click()
      await expect(page.getByText("History import started")).toBeVisible()
      const progress = card.getByRole("status").filter({
        hasText: "Listening history import (scrobbles.csv)",
      })
      await expect(progress).toBeVisible()
      await expect(progress.getByText("Done")).toBeVisible({ timeout: 20_000 })
      await checkLayout(page, theme)
      await progress.getByRole("link", { name: "Open jobs" }).click()
      await expect(heading(page, "Jobs")).toBeVisible()
      await expect(
        page.getByText("Listening history import (scrobbles.csv)")
      ).toBeVisible()
    })

    test("admin rotates the webhook and maps Plex accounts", async ({
      page,
    }, info) => {
      await seed(page, theme)
      await page.goto("/settings")
      const card = page.locator("#plex")
      const banner = card.getByRole("alert").filter({
        hasText: "Some plays arrive without an account",
      })
      await expect(banner).toBeVisible()
      await expect(banner).toContainText("turn off guest access")
      await expect(banner).toContainText("own Plex Home user")

      await expect(card.getByText("Active", { exact: true })).toBeVisible()
      await card.getByRole("button", { name: "Rotate URL" }).click()
      await page
        .getByRole("alertdialog", { name: "Rotate the Plex webhook URL?" })
        .getByRole("button", { name: "Rotate URL" })
        .click()
      const url = card.getByRole("textbox", { name: "Webhook URL" })
      await expect(url).toHaveValue(/\/hooks\/plex\/\w+$/)
      await expect(card.getByText("Settings, then Webhooks")).toBeVisible()

      const riley = card.getByRole("row").filter({ hasText: "riley.c" })
      // Unattributed plays: a column on desktop, under the name on phones.
      const unattributed = riley.locator("[data-slot=badge]:visible")
      await expect(unattributed).toHaveCount(1)
      await expect(unattributed).toHaveText(/^[1-9][\d,]*( unattributed)?$/)
      await checkLayout(page, theme)
      await page.screenshot({
        path: info.outputPath("settings-plex.png"),
        fullPage: true,
      })
      await riley.getByRole("combobox", { name: "Member for riley.c" }).click()
      await page.getByRole("option", { name: "Riley Chen" }).click()
      await expect(
        page.getByText("riley.c now counts for Riley Chen")
      ).toBeVisible()
      await expect(unattributed).toHaveCount(0)
      await expect(
        riley.getByRole("combobox", { name: "Member for riley.c" })
      ).toHaveText("Riley Chen")

      // Giving account 0 an owner clears the warning.
      const zero = card.getByRole("row").filter({ hasText: "Server account 0" })
      await zero.getByRole("combobox").click()
      await page.getByRole("option", { name: "Alex Morgan" }).click()
      await expect(banner).toHaveCount(0)

      // The URL was only for this visit.
      await page.reload()
      await expect(
        card.getByRole("textbox", { name: "Webhook URL" })
      ).toHaveCount(0)
      await checkLayout(page, theme)
    })

    test("members don't see the Plex admin section", async ({ page }, info) => {
      await seed(page, theme, 2)
      await page.goto("/settings")
      await expect(heading(page, "Settings")).toBeVisible()
      await expect(page.locator("#listening")).toBeVisible()
      // Now Playing and recent plays are shared with the household.
      const note = page.locator("#listening").getByRole("note")
      await expect(note).toHaveText(
        "Everyone in your household can see what you're playing right now and your recent plays in the household stats."
      )
      await note.screenshot({ path: info.outputPath("privacy-note.png") })
      await expect(page.locator("#plex")).toHaveCount(0)
      await expect(page.getByText("Webhook URL")).toHaveCount(0)
      await expect(page.getByText("Plex account")).toHaveCount(0)
      await checkLayout(page, theme)
    })
  })
}
