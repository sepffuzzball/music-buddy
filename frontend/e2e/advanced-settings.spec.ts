import { expect, test as base, type Page } from "@playwright/test"

// API-02: the admin's Metadata, Library maintenance and Discovery tuning
// cards. Collapsed by default; each edits, validates inline, saves through
// PATCH /api/settings and survives a reload. Members never see them. Both
// themes; the playwright projects cover desktop and phone.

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

/** userId 1 is the admin, 2 a member (see demoUsers). */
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

async function checkLayout(page: Page, theme: Theme) {
  await expect(page.locator("html")).toHaveClass(theme)
  const overflow = await page.evaluate(
    () =>
      document.documentElement.scrollWidth -
      document.documentElement.clientWidth
  )
  expect(overflow).toBeLessThanOrEqual(1)
}

const toast = (page: Page, text: string | RegExp) =>
  page.locator("[data-sonner-toast]").filter({ hasText: text })

const card = (page: Page, name: string) =>
  page.getByRole("form", { name, exact: true })

/** Opens a collapsed card and returns it. */
async function open(page: Page, name: string) {
  const form = card(page, name)
  const toggle = form.getByRole("button", {
    name: `Show ${name.toLowerCase()}`,
  })
  await expect(toggle).toHaveAttribute("aria-expanded", "false")
  await toggle.click()
  await expect(
    form.getByRole("button", { name: `Hide ${name.toLowerCase()}` })
  ).toHaveAttribute("aria-expanded", "true")
  return form
}

async function reloadSettings(page: Page) {
  await page.reload()
  await expect(
    page.getByRole("heading", { level: 1, name: "Settings" })
  ).toBeVisible()
}

for (const theme of ["light", "dark"] as const) {
  test.describe(`${theme} theme`, () => {
    test("advanced cards start collapsed", async ({ page }) => {
      await seed(page, theme)
      await page.goto("/settings")
      await expect(
        page.getByRole("heading", { name: "Advanced", exact: true })
      ).toBeVisible()
      for (const name of [
        "Metadata",
        "Library maintenance",
        "Discovery tuning",
      ]) {
        const form = card(page, name)
        await expect(form).toBeVisible()
        await expect(form.getByRole("button", { name: /^Save / })).toBeHidden()
      }
      await checkLayout(page, theme)
    })

    test("admin edits and saves Metadata", async ({ page }) => {
      await seed(page, theme)
      await page.goto("/settings")
      const form = await open(page, "Metadata")
      const save = form.getByRole("button", { name: "Save metadata" })
      await expect(form.getByText("MusicBrainz", { exact: true })).toBeVisible()

      // At least one artwork source must stay on.
      await form.getByLabel("TIDAL", { exact: true }).uncheck()
      await form.getByLabel("Cover Art Archive", { exact: true }).uncheck()
      await save.click()
      await expect(
        form.getByText("Pick at least one artwork source")
      ).toBeVisible()
      await expect(form.getByRole("status")).toHaveText(
        "Fix the highlighted field to save."
      )
      await form.getByLabel("Cover Art Archive", { exact: true }).check()
      await form
        .getByRole("button", { name: "Move Cover Art Archive up" })
        .click()

      // Whole nights only, at least 1.
      const nights = form.getByLabel("Verify every")
      await nights.fill("0")
      await save.click()
      await expect(form.getByText("Must be at least 1")).toBeVisible()
      await expect(nights).toHaveAttribute("aria-invalid", "true")
      await nights.fill("14")
      await form.getByLabel("Titles", { exact: true }).check()
      await form.getByLabel("Artwork", { exact: true }).uncheck()
      await checkLayout(page, theme)
      await save.click()
      await expect(toast(page, "Metadata saved")).toBeVisible()

      await reloadSettings(page)
      const again = await open(page, "Metadata")
      await expect(again.getByLabel("Verify every")).toHaveValue("14")
      await expect(again.getByRole("listitem").first()).toContainText(
        "Cover Art Archive"
      )
      await expect(
        again.getByLabel("Cover Art Archive", { exact: true })
      ).toBeChecked()
      await expect(again.getByLabel("TIDAL", { exact: true })).not.toBeChecked()
      await expect(again.getByLabel("Titles", { exact: true })).toBeChecked()
      await expect(
        again.getByLabel("Artwork", { exact: true })
      ).not.toBeChecked()

      // Reset to defaults, then save puts the defaults back.
      await again.getByRole("button", { name: "Reset to defaults" }).click()
      await expect(again.getByLabel("Verify every")).toHaveValue("7")
      await expect(again.getByRole("listitem").first()).toContainText("TIDAL")
      await expect(
        again.getByRole("button", { name: "Reset to defaults" })
      ).toBeDisabled()
      await again.getByRole("button", { name: "Save metadata" }).click()
      await expect(toast(page, "Metadata saved")).toBeVisible()
      await reloadSettings(page)
      const reset = await open(page, "Metadata")
      await expect(reset.getByLabel("Verify every")).toHaveValue("7")
      await expect(reset.getByLabel("Artwork", { exact: true })).toBeChecked()
    })

    test("admin edits and saves Library maintenance", async ({ page }) => {
      await seed(page, theme)
      await page.goto("/settings")
      const form = await open(page, "Library maintenance")
      await expect(form.getByLabel("Ask in Review")).toBeChecked()
      await form.getByText("Keep the best copy").click()
      await form.getByRole("switch", { name: "Quality upgrades" }).click()
      await checkLayout(page, theme)
      await form
        .getByRole("button", { name: "Save library maintenance" })
        .click()
      await expect(toast(page, "Library maintenance saved")).toBeVisible()

      await reloadSettings(page)
      const again = await open(page, "Library maintenance")
      await expect(again.getByLabel("Keep the best copy")).toBeChecked()
      await expect(
        again.getByRole("switch", { name: "Quality upgrades" })
      ).not.toBeChecked()
    })

    test("admin edits and saves Discovery tuning", async ({ page }) => {
      await seed(page, theme)
      await page.goto("/settings")
      const form = await open(page, "Discovery tuning")
      const save = form.getByRole("button", { name: "Save discovery tuning" })
      await form.getByLabel("Last.fm weight").fill("-1")
      await form.getByLabel("Play half-life").fill("0")
      await form.getByLabel("Favorite weight").fill("1.5")
      await form.getByLabel("Feed size").fill("")
      await save.click()
      await expect(form.getByRole("status")).toHaveText(
        "Fix 4 highlighted fields to save."
      )
      await expect(form.getByText("Must be at least 0")).toBeVisible()
      await expect(form.getByText("Must be greater than 0")).toBeVisible()
      await expect(form.getByText("Must be between 0 and 1")).toBeVisible()
      await expect(form.getByText("Enter a number")).toBeVisible()
      await checkLayout(page, theme)

      await form.getByLabel("Last.fm weight").fill("0.4")
      await form.getByLabel("Play half-life").fill("14")
      await form.getByLabel("Favorite weight").fill("0.75")
      await form.getByLabel("Feed size").fill("20")
      await save.click()
      await expect(toast(page, "Discovery tuning saved")).toBeVisible()

      await reloadSettings(page)
      const again = await open(page, "Discovery tuning")
      await expect(again.getByLabel("Last.fm weight")).toHaveValue("0.4")
      await expect(again.getByLabel("Play half-life")).toHaveValue("14")
      await expect(again.getByLabel("Favorite weight")).toHaveValue("0.75")
      await expect(again.getByLabel("Feed size")).toHaveValue("20")
      await expect(again.getByLabel("Listening window")).toHaveValue("90")

      await again.getByRole("button", { name: "Reset to defaults" }).click()
      await expect(again.getByLabel("Feed size")).toHaveValue("50")
      await expect(again.getByLabel("Last.fm weight")).toHaveValue("0.8")
      await again.getByRole("button", { name: "Undo changes" }).click()
      await expect(again.getByLabel("Feed size")).toHaveValue("20")
    })

    test("a member doesn't see the advanced cards", async ({ page }) => {
      await seed(page, theme, 2)
      await page.goto("/settings")
      await expect(
        page.getByRole("heading", { level: 1, name: "Settings" })
      ).toBeVisible()
      await expect(page.getByText("Appearance")).toBeVisible()
      await expect(
        page.getByRole("heading", { name: "Advanced", exact: true })
      ).toHaveCount(0)
      for (const name of [
        "Metadata",
        "Library maintenance",
        "Discovery tuning",
      ]) {
        await expect(card(page, name)).toHaveCount(0)
      }
      await checkLayout(page, theme)
    })
  })
}
