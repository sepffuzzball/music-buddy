import { expect, test as base, type Page } from "@playwright/test"

// Global search (Ctrl/Cmd+K) finds TIDAL artists that aren't in the library
// and adds them with a policy chosen up front. Runs against the in-browser
// fake: no backend, no network.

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

/** userId 1 is the admin, 2 a member, 3 a member who needs approval. */
async function seed(
  page: Page,
  scenario: Scenario = "demo",
  userId = 1,
  theme: "dark" | "light" = "dark"
) {
  await page.addInitScript(
    ([s, id, t]) => {
      localStorage.setItem("musicbuddy.theme", t)
      localStorage.setItem("musicbuddy.fake-scenario", s)
      if (!sessionStorage.getItem("musicbuddy.fake-state")) {
        sessionStorage.setItem(
          "musicbuddy.fake-state",
          JSON.stringify({ userId: id, themes: { [id]: t } })
        )
      }
    },
    [scenario, userId, theme] as const
  )
}

async function openSearch(page: Page, query: string) {
  await page.keyboard.press("ControlOrMeta+k")
  const search = page.getByRole("dialog", { name: "Search" })
  await expect(search).toBeVisible()
  await page.keyboard.type(query)
  return search
}

const tidalGroup = (page: Page) =>
  page.getByRole("dialog", { name: "Search" }).getByRole("group", {
    name: "TIDAL artists",
  })

for (const theme of ["dark", "light"] as const) {
  test(`${theme}: add a TIDAL artist from search with a chosen policy`, async ({
    page,
  }) => {
    await seed(page, "demo", 1, theme)
    await page.goto("/")
    await expect(page.getByRole("heading", { level: 1 })).toBeVisible()
    await openSearch(page, "jungle")

    const group = tidalGroup(page)
    const jungle = group.getByRole("option", { name: /Jungle/ })
    await expect(jungle).toBeVisible()
    // Monitored library artists aren't offered again.
    await page.keyboard.press("ControlOrMeta+a")
    await page.keyboard.type("tame")
    await expect(group.getByText(/No new artists on TIDAL match/)).toBeVisible()
    await expect(group.getByRole("option")).toHaveCount(0)

    // Keyboard only: back to Jungle, select it with Enter.
    await page.keyboard.press("ControlOrMeta+a")
    await page.keyboard.type("jungle")
    await expect(jungle).toBeVisible()
    while ((await jungle.getAttribute("aria-selected")) !== "true") {
      await page.keyboard.press("ArrowDown")
    }
    await page.keyboard.press("Enter")

    const add = page.getByRole("dialog", { name: "Add Jungle" })
    await expect(add).toBeVisible()
    await expect(page.getByRole("dialog", { name: "Search" })).toBeHidden()
    await add.getByRole("radio", { name: /Future releases only/ }).check()
    await add.getByRole("button", { name: "Live", exact: true }).click()
    await add.getByRole("button", { name: "Single", exact: true }).click()
    await add.getByRole("button", { name: "Add artist" }).click()
    await expect(add).toBeHidden()
    await expect(page.getByText("Monitoring Jungle")).toBeVisible()

    // The choice stuck: the monitor dialog shows it.
    await page.goto("/library?tab=artists")
    await page
      .getByRole("tabpanel", { name: "Artists" })
      .getByRole("button", { name: "Monitoring settings for Jungle" })
      .click()
    const monitor = page.getByRole("dialog", { name: "Monitoring Jungle" })
    await expect(
      monitor.getByRole("radio", { name: /Future releases only/ })
    ).toBeChecked()
    for (const [type, on] of [
      ["Album", "true"],
      ["EP", "true"],
      ["Single", "false"],
      ["Live", "true"],
    ] as const) {
      await expect(
        monitor.getByRole("button", { name: type, exact: true })
      ).toHaveAttribute("aria-pressed", on)
    }

    // And it's no longer offered from search.
    await page.keyboard.press("Escape")
    await openSearch(page, "jungle")
    await expect(tidalGroup(page).getByRole("option")).toHaveCount(0)
  })
}

test("Escape right after choosing closes only the add dialog", async ({
  page,
}) => {
  await seed(page)
  await page.goto("/")
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible()
  await openSearch(page, "jungle")
  await tidalGroup(page)
    .getByRole("option", { name: /Jungle/ })
    .click()
  const add = page.getByRole("dialog", { name: "Add Jungle" })
  await expect(add).toBeVisible()
  await page.keyboard.press("Escape")
  await expect(add).toBeHidden()
  await expect(page.getByRole("dialog")).toHaveCount(0)
})

test("a member who needs approval gets a pending toast", async ({ page }) => {
  await seed(page, "demo", 3)
  await page.goto("/")
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible()
  await openSearch(page, "jungle")
  await tidalGroup(page)
    .getByRole("option", { name: /Jungle/ })
    .click()
  const add = page.getByRole("dialog", { name: "Add Jungle" })
  await add.getByRole("radio", { name: /Albums only/ }).check()
  await add.getByRole("button", { name: "Add artist" }).click()
  await expect(add).toBeHidden()
  await expect(
    page.getByText("Jungle: waiting for admin approval")
  ).toBeVisible()
})

test("without the download account, admins get a hint and no error", async ({
  page,
}) => {
  await seed(page, "empty")
  await page.goto("/")
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible()
  await openSearch(page, "jungle")
  const hint = tidalGroup(page).getByRole("option", {
    name: /Link the TIDAL download account in Settings/,
  })
  await expect(hint).toBeVisible()
  await expect(page.getByText(/catalog can be searched/)).toHaveCount(0)
  await hint.click()
  await expect(
    page.getByRole("heading", { level: 1, name: "Settings" })
  ).toBeVisible()
})

test("without the download account, members see no TIDAL section", async ({
  page,
}) => {
  await seed(page, "empty", 2)
  await page.goto("/")
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible()
  const search = await openSearch(page, "jungle")
  // Past the debounce and the status check: still nothing from TIDAL.
  await page.waitForTimeout(800)
  await expect(search.getByText("TIDAL artists")).toHaveCount(0)
  await expect(search.getByText("No results found.")).toBeVisible()
  await expect(page.getByText(/download account/)).toHaveCount(0)
})

test("a library artist opens their artist page", async ({ page }) => {
  await seed(page)
  await page.goto("/")
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible()
  const search = await openSearch(page, "radiohead")
  await search
    .getByRole("group", { name: "Artists" })
    .getByRole("option", { name: /Radiohead/ })
    .click()
  await expect(page).toHaveURL(/\/library\/artists\/\d+$/)
  await expect(
    page.getByRole("heading", { level: 1, name: "Radiohead", exact: true })
  ).toBeVisible()
})

test("finds library artists past the first library page", async ({ page }) => {
  await seed(page)
  await page.goto("/")
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible()
  // 120 artists that sort first push Zephyr Lane off the first library page.
  await page.evaluate(() => {
    const key = "musicbuddy.demo-library"
    const state = JSON.parse(sessionStorage.getItem(key)!) as {
      nextId: number
      artists: Record<string, unknown>[]
    }
    for (let i = 0; i < 120; i++) {
      state.artists.push({
        id: state.nextId++,
        name: `Aardvark Tape ${String(i).padStart(3, "0")}`,
        tidal_id: null,
        monitored: false,
        policy: "all",
        release_types: ["album"],
      })
    }
    sessionStorage.setItem(key, JSON.stringify(state))
  })
  await page.reload()
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible()
  const search = await openSearch(page, "zephyr")
  await search
    .getByRole("group", { name: "Artists" })
    .getByRole("option", { name: /Zephyr Lane/ })
    .click()
  await expect(page).toHaveURL(/\/library\/artists\/\d+$/)
  await expect(
    page.getByRole("heading", { level: 1, name: "Zephyr Lane", exact: true })
  ).toBeVisible()
})
