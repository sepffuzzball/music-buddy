import { expect, test as base, type Page } from "@playwright/test"

type Theme = "light" | "dark"
type Scenario = "demo" | "empty"

const pages = [
  { path: "/", title: "Home" },
  { path: "/discover", title: "Discover" },
  { path: "/stats", title: "Stats" },
  { path: "/library", title: "Library" },
  { path: "/calendar", title: "Calendar" },
  { path: "/downloads", title: "Downloads" },
  { path: "/jobs", title: "Jobs" },
  { path: "/users", title: "Users" },
  { path: "/settings", title: "Settings" },
  { path: "/profile", title: "Profile" },
]

/** Fails a test on console errors or any request that leaves the dev server. */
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

async function seed(page: Page, theme: Theme, scenario: Scenario = "demo") {
  await page.addInitScript(
    ([t, s]) => {
      localStorage.setItem("musicbuddy.theme", t)
      localStorage.setItem("musicbuddy.fake-scenario", s)
      if (!sessionStorage.getItem("musicbuddy.fake-state")) {
        sessionStorage.setItem(
          "musicbuddy.fake-state",
          JSON.stringify({ userId: 1, themes: { 1: t } })
        )
      }
    },
    [theme, scenario] as const
  )
}

const heading = (page: Page, name: string) =>
  page.getByRole("heading", { level: 1, name, exact: true })

for (const scenario of ["demo", "empty"] as const) {
  for (const theme of ["light", "dark"] as const) {
    test.describe(`${scenario} content, ${theme} theme`, () => {
      for (const { path, title } of pages) {
        test(`${title} page loads`, async ({ page }) => {
          await seed(page, theme, scenario)
          await page.goto(path)
          await expect(heading(page, title)).toBeVisible()
          await expect(page.locator("html")).toHaveClass(theme)
          await expect(page).toHaveTitle(`${title} · MusicBuddy`)
        })
      }
    })
  }
}

test("home shows the now playing hero and demo marker", async ({ page }) => {
  await seed(page, "dark")
  await page.goto("/")
  const hero = page.getByRole("region", { name: "Let It Happen" })
  await expect(hero).toBeVisible()
  await expect(hero.getByText("NOW PLAYING")).toBeVisible()
  await expect(hero.getByText("Plexamp · Living Room")).toBeVisible()
  await expect(
    page.getByRole("progressbar", { name: "Track position" })
  ).toBeVisible()
  await expect(
    page.getByRole("region", { name: "Recently added" }).getByRole("listitem")
  ).toHaveCount(6)
  await expect(page.getByText("Download queue")).toBeVisible()
  await expect(page.getByText("Upcoming releases")).toBeVisible()
})

test("empty production content shows empty states", async ({ page }) => {
  await seed(page, "dark", "empty")
  await page.goto("/")
  await expect(page.getByText("Nothing playing right now")).toBeVisible()
  await expect(page.getByText("Queue is empty")).toBeVisible()
  await expect(page.getByText("Demo", { exact: true })).toHaveCount(0)
})

test("theme switch is saved for the user and survives reload", async ({
  page,
}) => {
  await seed(page, "dark")
  await page.goto("/settings")
  await page.getByRole("radio", { name: "Light" }).click()
  await expect(page.locator("html")).toHaveClass("light")
  await page.reload()
  await expect(heading(page, "Settings")).toBeVisible()
  await expect(page.locator("html")).toHaveClass("light")
  await expect(page.getByRole("radio", { name: "Light" })).toBeChecked()
})

test("system theme follows the OS setting", async ({ page }) => {
  await seed(page, "dark")
  await page.emulateMedia({ colorScheme: "light" })
  await page.goto("/")
  await page.getByRole("button", { name: /^Theme:/ }).click()
  await page.getByRole("menuitemradio", { name: "System" }).click()
  await expect(page.locator("html")).toHaveClass("light")
  await page.emulateMedia({ colorScheme: "dark" })
  await expect(page.locator("html")).toHaveClass("dark")
})

test("search opens album details from the keyboard", async ({ page }) => {
  await seed(page, "dark")
  await page.goto("/")
  await expect(heading(page, "Home")).toBeVisible()
  await page.keyboard.press("Control+k")
  const search = page.getByRole("dialog", { name: "Search" })
  await expect(search).toBeVisible()
  await page.keyboard.type("Currents")
  await page.keyboard.press("Enter")
  const album = page.getByRole("dialog", { name: "Currents" })
  await expect(album).toBeVisible()
  await expect(album.getByRole("list", { name: "Tracks" })).toContainText(
    "Let It Happen"
  )
  await page.keyboard.press("Escape")
  await expect(album).toBeHidden()
})

test("search navigates to pages", async ({ page }) => {
  await seed(page, "light")
  await page.goto("/")
  await page.getByRole("button", { name: "Search" }).first().click()
  await page.keyboard.type("Calendar")
  await page.getByRole("option", { name: /Calendar/ }).click()
  await expect(heading(page, "Calendar")).toBeVisible()
})

test("g-prefixed shortcuts and the help dialog work", async ({ page }) => {
  await seed(page, "dark")
  await page.goto("/")
  await expect(heading(page, "Home")).toBeVisible()
  await page.keyboard.press("g")
  await page.keyboard.press("l")
  await expect(heading(page, "Library")).toBeVisible()
  await page.keyboard.press("Shift+?")
  await expect(
    page.getByRole("dialog", { name: "Keyboard shortcuts" })
  ).toBeVisible()
})

test("view all links and library tabs", async ({ page }) => {
  await seed(page, "dark")
  await page.goto("/")
  await page
    .getByRole("region", { name: "Recently added" })
    .getByRole("link", { name: "View all" })
    .click()
  await expect(page).toHaveURL(/\/library\?tab=albums/)
  await page.getByRole("tab", { name: "Wanted" }).click()
  await expect(page).toHaveURL(/tab=wanted/)
  await expect(
    page.getByRole("cell", { name: "Lonerism Tame Impala" })
  ).toBeVisible()
})

test("notifications can be marked read", async ({ page }) => {
  await seed(page, "dark")
  await page.goto("/")
  await page.getByRole("button", { name: /Notifications, 3 unread/ }).click()
  await page.getByRole("button", { name: "Mark all read" }).click()
  await expect(
    page.getByRole("button", { name: "Notifications", exact: true })
  ).toBeVisible()
})

test("sign out and sign back in with the bootstrap admin", async ({
  page,
  isMobile,
}) => {
  await seed(page, "dark")
  await page.goto("/profile")
  await page.getByRole("button", { name: "Sign out" }).click()
  await expect(heading(page, "Sign in")).toBeVisible()
  await expect(page).toHaveTitle("Sign in · MusicBuddy")
  await page.getByLabel("Username").fill("admin")
  await page.getByLabel("Password").fill("wrong-is-fine-in-demo")
  await page.getByRole("button", { name: "Sign in", exact: true }).click()
  await expect(heading(page, "Profile")).toBeVisible()
  if (!isMobile) {
    await expect(
      page.getByRole("button", { name: /Account menu/ })
    ).toBeVisible()
  }
})

test("Plex sign-in round trip", async ({ page }) => {
  await seed(page, "light")
  await page.goto("/")
  await page.getByRole("button", { name: "Theme: Light" }).waitFor()
  await page.evaluate(() =>
    sessionStorage.setItem(
      "musicbuddy.fake-state",
      JSON.stringify({ userId: null, themes: {} })
    )
  )
  await page.reload()
  await page.getByRole("button", { name: "Continue with Plex" }).click()
  await expect(heading(page, "Home")).toBeVisible()
})

test("mobile navigation drawer", async ({ page, isMobile }) => {
  test.skip(!isMobile, "phone layout only")
  await seed(page, "dark")
  await page.goto("/")
  await page.getByRole("button", { name: "Toggle Sidebar" }).click()
  await page.getByRole("link", { name: "Downloads" }).click()
  await expect(heading(page, "Downloads")).toBeVisible()
  await expect(page.getByRole("link", { name: "Downloads" })).toBeHidden()
})

test("jobs show the type filter and pager, or an empty state", async ({
  page,
}) => {
  await seed(page, "light")
  await page.goto("/jobs")
  await expect(page.getByRole("combobox", { name: "Job type" })).toHaveText(
    "All types"
  )
  await expect(page.getByTestId("jobs-range")).toHaveText(/^1–\d+ of \d+$/)
  await expect(
    page.getByRole("navigation", { name: "Job pages" })
  ).toBeVisible()

  await page.context().clearCookies()
  const empty = await page.context().newPage()
  await seed(empty, "dark", "empty")
  await empty.goto("/jobs")
  await expect(empty.getByText("No jobs yet")).toBeVisible()
  await expect(empty.getByRole("combobox", { name: "Job type" })).toHaveCount(0)
  await expect(
    empty.getByRole("navigation", { name: "Job pages" })
  ).toHaveCount(0)
  await empty.close()
})
