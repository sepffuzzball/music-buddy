import { expect, test as base, type Page } from "@playwright/test"

// Admin Users page: Plex listening profiles and login grants, against the
// in-browser fake (no backend, no network).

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

async function seed(page: Page, theme: Theme = "dark") {
  await page.addInitScript((t) => {
    localStorage.setItem("musicbuddy.theme", t)
    localStorage.setItem("musicbuddy.fake-scenario", "demo")
    if (!sessionStorage.getItem("musicbuddy.fake-state")) {
      sessionStorage.setItem(
        "musicbuddy.fake-state",
        JSON.stringify({ userId: 1, themes: { 1: t } })
      )
    }
  }, theme)
}

const row = (page: Page, name: string) =>
  page
    .getByRole("list", { name: "Household members" })
    .getByRole("listitem")
    .filter({ hasText: name })

const demoState = (page: Page) =>
  page.evaluate(() => sessionStorage.getItem("musicbuddy.demo-library") ?? "")

test("lists profiles with access badges and plex.tv ids", async ({ page }) => {
  await seed(page)
  await page.goto("/users")
  await expect(row(page, "Sam Ortiz")).toContainText("Listening only")
  await expect(row(page, "Sam Ortiz")).toContainText("4118902")
  await expect(row(page, "Sam O.")).toContainText("5602177")
  await expect(row(page, "Taylor Brooks")).toContainText("Can sign in")
  await expect(row(page, "Jordan Lee")).toContainText("Set by config")
  await expect(row(page, "Alex Morgan")).toContainText("Bootstrap")
  // Configured and bootstrap people have no login actions.
  for (const name of ["Jordan Lee", "Riley Chen", "Alex Morgan"]) {
    await expect(
      row(page, name).getByRole("button", { name: /(Grant|Revoke) login/ })
    ).toHaveCount(0)
  }
  // Existing controls still work for listening-only profiles.
  await expect(
    row(page, "Sam Ortiz").getByRole("switch", { name: "Needs approval" })
  ).toBeVisible()
  await expect(
    row(page, "Sam Ortiz").getByRole("button", { name: /Discovery settings/ })
  ).toBeVisible()
})

test("grant login, persisted across reloads", async ({ page }) => {
  await seed(page)
  await page.goto("/users")
  const sam = row(page, "Sam Ortiz")
  const grant = sam.getByRole("button", { name: "Grant login to Sam Ortiz" })
  await grant.click()
  // Disabled while saving, so a second click can't send twice.
  await expect(grant).toBeDisabled()
  await expect(page.getByText("Sam Ortiz can sign in now")).toBeVisible()
  await expect(sam).toContainText("Can sign in")
  await expect(
    sam.getByRole("button", { name: "Revoke login for Sam Ortiz" })
  ).toBeVisible()
  await page.reload()
  await expect(row(page, "Sam Ortiz")).toContainText("Can sign in")
})

test("revoke login asks first; cancel keeps access", async ({ page }) => {
  await seed(page)
  await page.goto("/users")
  const taylor = row(page, "Taylor Brooks")
  const revoke = taylor.getByRole("button", {
    name: "Revoke login for Taylor Brooks",
  })
  await revoke.click()
  const dialog = page.getByRole("alertdialog")
  await expect(dialog).toContainText("signed out on every device")
  await expect(dialog).toContainText("listening history")
  await dialog.getByRole("button", { name: "Keep access" }).click()
  await expect(dialog).toBeHidden()
  await expect(taylor).toContainText("Can sign in")
  expect(await demoState(page)).not.toContain('"loginGrants"')

  await revoke.click()
  await dialog.getByRole("button", { name: "Revoke login" }).click()
  await expect(
    page.getByText("Taylor Brooks can no longer sign in")
  ).toBeVisible()
  await expect(dialog).toBeHidden()
  await expect(taylor).toContainText("Listening only")
  await expect(
    taylor.getByRole("button", { name: "Grant login to Taylor Brooks" })
  ).toBeVisible()
})

test("shows the server's 409 detail", async ({ page }) => {
  await seed(page)
  await page.goto("/users")
  const sam = row(page, "Sam O.")
  await expect(sam).toContainText("Listening only")
  // Someone disables the profile while this page is open.
  await page.evaluate(() => {
    const key = "musicbuddy.demo-library"
    const state = JSON.parse(sessionStorage.getItem(key)!) as Record<
      string,
      unknown
    >
    state.disabledUsers = { "5": true }
    sessionStorage.setItem(key, JSON.stringify(state))
  })
  await sam.getByRole("button", { name: "Grant login to Sam O." }).click()
  await expect(
    page.getByText("Sam O. is disabled; enable them before changing sign-in.")
  ).toBeVisible()
  await expect(sam).toContainText("Listening only")
  await expect(
    sam.getByRole("button", { name: "Grant login to Sam O." })
  ).toBeEnabled()
})

for (const theme of ["light", "dark"] as const) {
  test(`users page in ${theme} renders without overflow`, async ({
    page,
  }, info) => {
    await seed(page, theme)
    await page.goto("/users")
    await expect(row(page, "Taylor Brooks")).toBeVisible()
    await expect(page.locator("html")).toHaveClass(theme)
    const overflow = await page.evaluate(
      () =>
        document.documentElement.scrollWidth -
        document.documentElement.clientWidth
    )
    expect(overflow).toBeLessThanOrEqual(1)
    await page.screenshot({
      path: info.outputPath(`users-${theme}.png`),
      fullPage: true,
    })
    await row(page, "Taylor Brooks")
      .getByRole("button", { name: /Revoke login/ })
      .click()
    await expect(page.getByRole("alertdialog")).toBeVisible()
    await page.screenshot({ path: info.outputPath(`revoke-${theme}.png`) })
  })
}

const avatarImage = (scope: ReturnType<Page["locator"]>) =>
  scope.locator('[data-slot="avatar-image"]')

for (const theme of ["light", "dark"] as const) {
  test(`${theme}: Plex avatars show, with initials for everyone else`, async ({
    page,
  }, info) => {
    await seed(page, theme)
    await page.goto("/users")
    const jordan = row(page, "Jordan Lee")
    const image = avatarImage(jordan)
    await expect(image).toBeVisible()
    // Decorative next to the name.
    await expect(image).toHaveAttribute("alt", "")
    await expect(image).toHaveAttribute("src", /^data:image\/svg\+xml,/)
    await expect(avatarImage(row(page, "Sam Ortiz"))).toHaveCount(0)
    await expect(
      row(page, "Sam Ortiz").getByText("SO", { exact: true })
    ).toBeVisible()
    await page.screenshot({ path: info.outputPath("users-avatars.png") })
  })
}

test("a picture that fails to load falls back to initials", async ({
  page,
}) => {
  await seed(page)
  // Every inline demo picture fails to decode.
  await page.addInitScript(() => {
    const desc = Object.getOwnPropertyDescriptor(
      HTMLImageElement.prototype,
      "src"
    )!
    Object.defineProperty(HTMLImageElement.prototype, "src", {
      ...desc,
      set(value: string) {
        desc.set!.call(
          this,
          value.startsWith("data:image/svg+xml")
            ? "data:image/png;base64,AAAA"
            : value
        )
      },
    })
  })
  await page.goto("/users")
  const jordan = row(page, "Jordan Lee")
  await expect(jordan.getByText("JL", { exact: true })).toBeVisible()
  await expect(avatarImage(jordan)).toHaveCount(0)
})

test("your own avatar shows in the account menu and profile", async ({
  page,
  isMobile,
}) => {
  await page.addInitScript(() => {
    localStorage.setItem("musicbuddy.theme", "dark")
    localStorage.setItem("musicbuddy.fake-scenario", "demo")
    sessionStorage.setItem(
      "musicbuddy.fake-state",
      JSON.stringify({ userId: 2, themes: { 2: "dark" } })
    )
  })
  await page.goto("/profile")
  const card = page.locator("main, [data-slot=sidebar-inset]").first()
  await expect(avatarImage(card).first()).toBeVisible()
  if (!isMobile) {
    await expect(
      avatarImage(page.getByRole("button", { name: /Account menu for Jordan/ }))
    ).toBeVisible()
  }
})
