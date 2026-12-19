import { expect, test as base, type Locator, type Page } from "@playwright/test"

// M4 against the in-browser fake (no backend, no network): the Discover
// feed's scopes, refresh progress, add / grab / later / not interested with
// undo, hidden artists, the pending-approval path, TIDAL and no-album
// messages, and discovery preferences in Settings and on the Users page.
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

const card = (page: Page, name: string) =>
  page.getByRole("article", { name, exact: true })

const feed = (page: Page) => page.getByRole("list", { name: "Recommendations" })

const toast = (page: Page, text: string | RegExp) =>
  page.locator("[data-sonner-toast]").filter({ hasText: text })

/** Phones show toasts top-center, larger screens bottom-right. */
async function expectToastPlacement(page: Page, target: Locator) {
  const box = (await target.boundingBox())!
  const { width, height } = page.viewportSize()!
  if (width < 768) {
    expect(box.y + box.height).toBeLessThan(height / 2)
  } else {
    expect(box.y).toBeGreaterThan(height / 2)
    expect(box.x).toBeGreaterThan(width / 2)
  }
}

for (const theme of ["light", "dark"] as const) {
  test.describe(`${theme} theme`, () => {
    test("switches scope and refreshes with progress", async ({ page }) => {
      await seed(page, theme)
      await page.goto("/discover")
      await expect(heading(page, "Discover")).toBeVisible()
      await expect(
        page.getByRole("radio", { name: "For you" })
      ).toHaveAttribute("aria-checked", "true")
      await expect(page.getByText(/^Updated \d+h ago$/)).toBeVisible()
      const mine = feed(page).getByRole("article")
      await expect(mine.first()).toBeVisible()
      await expect(
        feed(page)
          .getByText(/^Because you played .+ \(\d+ plays?\)/)
          .first()
      ).toBeVisible()
      // Score, genres, sources, a few tracks and TIDAL links on each card.
      const jungle = card(page, "Jungle")
      await expect(jungle.getByText(/^Score \d+$/)).toBeVisible()
      await expect(
        jungle.getByRole("list", { name: "Genres" }).getByRole("listitem")
      ).toHaveCount(2)
      await expect(
        jungle.getByRole("list", { name: "Picked using" })
      ).toContainText("ListenBrainz")
      await expect(
        jungle
          .getByRole("list", { name: "Top tracks by Jungle" })
          .getByRole("link")
      ).toHaveCount(3)
      await expect(
        jungle.getByRole("link", { name: "Open in TIDAL" })
      ).toHaveAttribute("href", /^https:\/\/tidal\.com\//)
      await checkLayout(page, theme)

      await page.getByRole("radio", { name: "Household" }).click()
      await expect(page).toHaveURL(/scope=household/)
      await expect(
        page.getByText("A blend of everyone's listening", { exact: false })
      ).toBeVisible()
      await expect(
        feed(page)
          .getByText(/^Because the household played/)
          .first()
      ).toBeVisible()

      // Admins can look at one person's picks (read-only feedback).
      await page.getByRole("combobox", { name: "One person's picks" }).click()
      await page.getByRole("option", { name: "Riley Chen" }).click()
      await expect(page).toHaveURL(/scope=user/)
      await expect(page).toHaveURL(/person=3/)
      await expect(
        feed(page)
          .getByText(/^Because Riley played/)
          .first()
      ).toBeVisible()
      await expect(page.getByText("Viewing Riley's picks.")).toBeVisible()
      await expect(
        feed(page).getByRole("button", { name: /^Later/ })
      ).toHaveCount(0)
      await expect(page.getByRole("button", { name: "Refresh" })).toHaveCount(0)

      await page.getByRole("radio", { name: "For you" }).click()
      await expect(page).not.toHaveURL(/scope=user/)
      const refresh = page.getByRole("button", { name: "Refresh" })
      await refresh.click()
      await expect(
        page.getByRole("button", { name: "Refreshing…" })
      ).toBeDisabled()
      await expect(page.getByText("Working out new picks…")).toBeVisible()
      await expect(
        page.getByRole("progressbar", { name: "Refreshing recommendations" })
      ).toBeVisible()
      await expect(page.getByText("Updated just now")).toBeVisible({
        timeout: 15_000,
      })
      await expect(page.getByRole("progressbar")).toHaveCount(0)
      await expect(refresh).toBeEnabled()
      await checkLayout(page, theme)
    })

    test("adds, grabs, snoozes and dismisses with undo", async ({ page }) => {
      await seed(page, theme)
      await page.goto("/discover")
      await expect(card(page, "Jungle")).toBeVisible()
      const count = await feed(page).getByRole("article").count()

      await card(page, "Jungle")
        .getByRole("button", { name: "Add & monitor" })
        .click()
      await expect(toast(page, "Monitoring Jungle")).toBeVisible()
      await expect(card(page, "Jungle")).toHaveCount(0)

      await card(page, "Big Thief")
        .getByRole("button", { name: "Grab one album" })
        .click()
      await expect(toast(page, "Grabbing an album by Big Thief")).toBeVisible()
      await expect(card(page, "Big Thief")).toHaveCount(0)

      // Later: gone at once, back with Undo.
      await card(page, "Four Tet")
        .getByRole("button", {
          name: "Later: hide Four Tet for 30 days",
        })
        .click()
      await expect(card(page, "Four Tet")).toHaveCount(0)
      const later = toast(page, "Four Tet hidden for 30 days")
      await expect(later).toBeVisible()
      await expectToastPlacement(page, later)
      await later.getByRole("button", { name: "Undo" }).click()
      await expect(card(page, "Four Tet")).toBeVisible()
      await expect(toast(page, "Four Tet is back in your picks")).toBeVisible()

      // Not interested: undo, then for real.
      const dismiss = () =>
        card(page, "Bonobo")
          .getByRole("button", {
            name: "Not interested in Bonobo",
          })
          .click()
      await dismiss()
      await expect(card(page, "Bonobo")).toHaveCount(0)
      await toast(page, "You won't see Bonobo again")
        .getByRole("button", { name: "Undo" })
        .click()
      await expect(card(page, "Bonobo")).toBeVisible()
      await expect(toast(page, "Bonobo is back in your picks")).toBeVisible()
      await dismiss()
      await expect(card(page, "Bonobo")).toHaveCount(0)
      await expect(feed(page).getByRole("article")).toHaveCount(count - 3)
      await expect(
        page.getByRole("button", { name: "Hidden artists 2" })
      ).toBeVisible()

      // It stays hidden after a reload, and shows in Hidden artists.
      await page.reload()
      await expect(card(page, "Four Tet")).toBeVisible()
      await expect(card(page, "Bonobo")).toHaveCount(0)
      await expect(card(page, "Jungle")).toHaveCount(0)
      await checkLayout(page, theme)
    })

    test("restores hidden artists and explains grabs that can't happen", async ({
      page,
    }) => {
      await seed(page, theme)
      await page.goto("/discover")
      await expect(card(page, "Four Tet")).toBeVisible()
      await card(page, "Four Tet")
        .getByRole("button", {
          name: "Not interested in Four Tet",
        })
        .click()
      await expect(card(page, "Four Tet")).toHaveCount(0)

      await page.getByRole("button", { name: /^Hidden artists/ }).click()
      const dialog = page.getByRole("dialog", { name: "Hidden artists" })
      const hidden = dialog.getByRole("list", { name: "Hidden artists" })
      await expect(hidden.getByRole("listitem")).toHaveCount(2)
      await expect(hidden).toContainText("Phoenix")
      await expect(hidden).toContainText("Not interested")
      await dialog.getByRole("button", { name: "Restore Four Tet" }).click()
      await expect(toast(page, "Four Tet can be suggested again")).toBeVisible()
      await expect(hidden.getByRole("listitem")).toHaveCount(1)
      await page.keyboard.press("Escape")
      await expect(dialog).toBeHidden()
      await expect(card(page, "Four Tet")).toBeVisible()

      // TIDAL has no album for this one: the card says so and stays.
      await page.getByRole("radio", { name: "Household" }).click()
      const mhc = card(page, "Mild High Club")
      await mhc.getByRole("button", { name: "Grab one album" }).click()
      await expect(mhc.getByText("No album to grab")).toBeVisible()
      await expect(
        mhc.getByRole("button", { name: "Grab one album" })
      ).toBeDisabled()

      // Without the shared TIDAL account, grabbing explains itself inline.
      await page.goto("/settings")
      await page
        .getByRole("button", { name: "Unlink shared download account" })
        .click()
      await expect(
        toast(page, "Shared download account unlinked")
      ).toBeVisible()
      await page.goto("/discover")
      const jungle = card(page, "Jungle")
      await jungle.getByRole("button", { name: "Grab one album" }).click()
      await expect(
        jungle.getByText(
          "TIDAL isn't connected, so albums can't be grabbed yet."
        )
      ).toBeVisible()
      await expect(
        jungle.getByRole("link", { name: "Open settings" })
      ).toBeVisible()
      await checkLayout(page, theme)
    })

    test("shows an identity conflict in the server's words", async ({
      page,
    }) => {
      await seed(page, theme, 2)
      await page.goto("/discover")
      const detail =
        "This artist matches two different library entries. An admin needs to fix them before it can be added."
      const phoenix = card(page, "Phoenix")
      await phoenix.getByRole("button", { name: "Grab one album" }).click()
      await expect(phoenix.getByText(detail)).toBeVisible()
      await expect(phoenix.getByText(/TIDAL isn't connected/)).toHaveCount(0)
      await expect(
        phoenix.getByRole("link", { name: "Open settings" })
      ).toHaveCount(0)
      await phoenix.getByRole("button", { name: "Add & monitor" }).click()
      await expect(toast(page, detail)).toBeVisible()
      await expect(phoenix).toBeVisible()
      await checkLayout(page, theme)
    })

    test("members wait for approval and can't pick a person", async ({
      page,
    }) => {
      await seed(page, theme, 3)
      await page.goto("/discover?scope=user&person=1")
      await expect(heading(page, "Discover")).toBeVisible()
      // A member asking for someone else falls back to their own picks.
      await expect(
        page.getByRole("radio", { name: "For you" })
      ).toHaveAttribute("aria-checked", "true")
      await expect(
        page.getByRole("combobox", { name: "One person's picks" })
      ).toHaveCount(0)
      const first = feed(page).getByRole("article").first()
      await expect(first).toBeVisible()
      const name = await first.getByRole("heading").innerText()
      await first.getByRole("button", { name: "Add & monitor" }).click()
      await expect(toast(page, "Waiting for admin approval")).toBeVisible()
      await expect(card(page, name)).toHaveCount(0)
      await checkLayout(page, theme)

      await page.goto("/settings#discovery")
      await expect(page.getByText("An admin approves your adds")).toBeVisible()
      await checkLayout(page, theme)
    })

    test("a member's household refresh finishes and re-enables", async ({
      page,
    }) => {
      // Household refreshes have no owner, so a member can only follow them
      // through the feed, never through /api/jobs.
      await seed(page, theme, 2)
      await page.goto("/discover?scope=household")
      await expect(feed(page).getByRole("article").first()).toBeVisible()
      await expect(page.getByText(/^Updated \d+h ago$/)).toBeVisible()
      const refresh = page.getByRole("button", { name: "Refresh" })
      await refresh.click()
      await expect(
        page.getByRole("button", { name: "Refreshing…" })
      ).toBeDisabled()
      await expect(
        page.getByRole("progressbar", { name: "Refreshing recommendations" })
      ).toBeVisible()
      await expect(page.getByText("Updated just now")).toBeVisible({
        timeout: 15_000,
      })
      await expect(refresh).toBeEnabled()
      await expect(page.getByRole("progressbar")).toHaveCount(0)
      await expect(feed(page).getByRole("article").first()).toBeVisible()
      // The job really is invisible to this member.
      await page.goto("/jobs")
      await expect(heading(page, "Jobs")).toBeVisible()
      await expect(
        page.getByText("Refresh household recommendations")
      ).toHaveCount(0)
      await checkLayout(page, theme)
    })

    test("saves discovery preferences", async ({ page }) => {
      await seed(page, theme)
      await page.goto("/settings#discovery")
      const section = page.locator("#discovery")
      await expect(section.getByText("Auto-added this week")).toBeVisible()
      await expect(section.getByText("0 of 2")).toBeVisible()
      const save = section.getByRole("button", { name: "Save" })
      await expect(save).toBeDisabled()

      const auto = section.getByRole("switch", {
        name: "Auto-add strong picks",
      })
      await auto.click()
      await expect(auto).toBeChecked()
      const slider = section.getByRole("slider", { name: "Minimum score" })
      await slider.focus()
      for (let i = 0; i < 5; i++) await page.keyboard.press("ArrowLeft")
      await expect(slider).toHaveAttribute("aria-valuenow", "75")
      await expect(section.getByText("Strong matches only.")).toBeVisible()
      const cap = section.getByRole("textbox", { name: "Weekly cap" })
      await cap.fill("30")
      await expect(
        section.getByText("Enter a whole number from 0 to 20.")
      ).toBeVisible()
      await expect(save).toBeDisabled()
      await cap.fill("5")
      await save.click()
      await expect(toast(page, "Discovery settings saved")).toBeVisible()
      await expect(section.getByText("0 of 5")).toBeVisible()

      await page.reload()
      await expect(
        section.getByRole("switch", { name: "Auto-add strong picks" })
      ).toBeChecked()
      await expect(
        section.getByRole("slider", { name: "Minimum score" })
      ).toHaveAttribute("aria-valuenow", "75")
      await expect(
        section.getByRole("textbox", { name: "Weekly cap" })
      ).toHaveValue("5")
      await checkLayout(page, theme)

      // Admins edit each member's rules on the Users page.
      await page.goto("/users")
      await page
        .getByRole("button", { name: "Discovery settings for Riley Chen" })
        .click()
      const dialog = page.getByRole("dialog", {
        name: "Discovery for Riley Chen",
      })
      await expect(
        dialog.getByText("An admin approves Riley's adds")
      ).toBeVisible()
      await dialog.getByRole("textbox", { name: "Weekly cap" }).fill("4")
      await dialog.getByRole("button", { name: "Save" }).click()
      await expect(
        toast(page, "Saved discovery settings for Riley Chen")
      ).toBeVisible()
      await expect(dialog).toBeHidden()
      await checkLayout(page, theme)
    })

    test("shows the empty states", async ({ page }) => {
      await seed(page, theme, 1, "empty")
      await page.goto("/discover")
      await expect(page.getByText("No recommendations yet")).toBeVisible()
      await expect(page.getByText("Not worked out yet")).toBeVisible()
      await checkLayout(page, theme)
      await page.getByRole("button", { name: "Refresh" }).last().click()
      await expect(page.getByText("Working out new picks…")).toBeVisible()
      await expect(page.getByText("Not enough listening history")).toBeVisible({
        timeout: 15_000,
      })
      await expect(
        page.getByRole("link", { name: "Set up listening" })
      ).toBeVisible()
      await checkLayout(page, theme)
    })

    test("says when everything is hidden", async ({ page }) => {
      await seed(page, theme, 3)
      await page.goto("/discover")
      const cards = feed(page).getByRole("article")
      await expect(cards.first()).toBeVisible()
      // Wait for each card to go before tapping the next one.
      for (let left = await cards.count(); left > 0; left--) {
        await cards
          .first()
          .getByRole("button", { name: /^Not interested in / })
          .click()
        await expect(cards).toHaveCount(left - 1)
      }
      await expect(
        page.getByText("You've hidden everything for now")
      ).toBeVisible()
      await checkLayout(page, theme)
    })
  })
}
