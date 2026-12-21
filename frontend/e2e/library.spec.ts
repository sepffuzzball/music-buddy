import { expect, test as base, type Page } from "@playwright/test"

// M1 library actions against the in-browser fake: demo sessions use the
// simulated library, the "empty" scenario goes through the production code
// path. Both persist in sessionStorage and never leave the dev server.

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

/** userId 1 is the admin, 2 a member (see demoUsers). */
async function seed(page: Page, scenario: Scenario = "demo", userId = 1) {
  await page.addInitScript(
    ([s, id]) => {
      localStorage.setItem("musicbuddy.theme", "dark")
      localStorage.setItem("musicbuddy.fake-scenario", s)
      if (!sessionStorage.getItem("musicbuddy.fake-state")) {
        sessionStorage.setItem(
          "musicbuddy.fake-state",
          JSON.stringify({ userId: id, themes: { [id]: "dark" } })
        )
      }
    },
    [scenario, userId] as const
  )
}

const heading = (page: Page, name: string) =>
  page.getByRole("heading", { level: 1, name, exact: true })

async function openTidalSearch(page: Page) {
  await page.getByRole("button", { name: "Search TIDAL" }).first().click()
  const dialog = page.getByRole("dialog", { name: "Search TIDAL" })
  await expect(dialog).toBeVisible()
  return dialog
}

test("demo: queue an album from TIDAL and see it in Downloads", async ({
  page,
}) => {
  await seed(page)
  await page.goto("/library")
  const dialog = await openTidalSearch(page)
  await dialog.getByRole("searchbox", { name: "Search TIDAL" }).fill("volcano")
  await dialog.getByRole("button", { name: "Download Volcano" }).click()
  await expect(dialog.getByText("Queued", { exact: true })).toBeVisible()
  await page.keyboard.press("Escape")

  await page.goto("/downloads")
  const queue = page.getByRole("tabpanel", { name: /Queue/ })
  await expect(queue.getByText("Volcano", { exact: true })).toBeVisible()
  await page.reload()
  await expect(
    page
      .getByRole("tabpanel", { name: /Queue/ })
      .getByText("Volcano", { exact: true })
  ).toBeVisible()
})

test("demo: monitor an artist and browse their albums", async ({ page }) => {
  await seed(page)
  await page.goto("/library?tab=artists")
  await expect(heading(page, "Library")).toBeVisible()
  const dialog = await openTidalSearch(page)
  await dialog.getByRole("searchbox", { name: "Search TIDAL" }).fill("jungle")
  await dialog.getByRole("button", { name: "Monitor Jungle" }).click()
  // Policy and release types come first, defaulting to all + album/EP/single.
  const add = page.getByRole("dialog", { name: "Add Jungle" })
  await expect(add.getByRole("radio", { name: /All releases/ })).toBeChecked()
  for (const [type, on] of [
    ["Album", "true"],
    ["EP", "true"],
    ["Single", "true"],
    ["Live", "false"],
  ] as const) {
    await expect(
      add.getByRole("button", { name: type, exact: true })
    ).toHaveAttribute("aria-pressed", on)
  }
  await add.getByRole("button", { name: "Add artist" }).click()
  await expect(add).toBeHidden()
  await expect(dialog.getByText("Monitored", { exact: true })).toBeVisible()

  await dialog.getByRole("searchbox", { name: "Search TIDAL" }).fill("tame")
  await dialog
    .getByRole("button", { name: "Show albums by Tame Impala" })
    .click()
  await expect(dialog.getByText("Albums by Tame Impala")).toBeVisible()
  await expect(dialog.getByText("In library").first()).toBeVisible()
  await expect(
    dialog.getByRole("button", { name: "Download Innerspeaker" })
  ).toBeVisible()
  await page.keyboard.press("Escape")

  await expect(
    page.getByRole("tabpanel", { name: "Artists" }).getByText("Jungle")
  ).toBeVisible()
  await page.getByRole("tab", { name: "Wanted" }).click()
  await expect(
    page.getByRole("button", { name: "Download Volcano" })
  ).toBeVisible()
})

test("demo: match a review item with a MusicBrainz ID", async ({ page }) => {
  await seed(page)
  await page.goto("/library?tab=review")
  const field = page.getByLabel("MusicBrainz ID for MGMT · Kids")
  await field.fill("not-an-id")
  await field.blur()
  await expect(page.getByText("That isn't a MusicBrainz ID")).toBeVisible()
  await field.fill(
    "https://musicbrainz.org/release/f7da2770-bf72-3dea-8904-ff6135822724"
  )
  await page.getByRole("button", { name: "Match MGMT · Kids" }).click()
  await expect(field).toBeHidden()
  // 2 import matches left, plus 9 tag differences and 3 duplicate groups.
  await expect(
    page.getByRole("region", { name: "Import matches" }).getByRole("listitem")
  ).toHaveCount(2)
  await expect(page.getByRole("tab", { name: /Review/ })).toContainText("14")
})

const importMatches = (page: Page) =>
  page.getByRole("region", { name: "Import matches" }).getByRole("listitem")

test("demo: cancelling the recycle dialog changes nothing", async ({
  page,
}) => {
  await seed(page)
  await page.goto("/library?tab=review")
  await expect(importMatches(page)).toHaveCount(3)

  const open = page.getByRole("button", { name: "Move MGMT · Kids to recycle" })
  await open.click()
  const dialog = page.getByRole("alertdialog", {
    name: "Move this file to the recycle folder?",
  })
  await expect(dialog).toBeVisible()
  await expect(
    dialog.getByText("MGMT/Oracular Spectacular/Kids.flac")
  ).toBeVisible()
  await expect(dialog).toContainText("MGMT · Kids")
  await expect(dialog).toContainText("recycle folder for 14 days")
  // Focus starts on Cancel, not on the destructive action.
  await expect(dialog.getByRole("button", { name: "Cancel" })).toBeFocused()
  await page.keyboard.press("Escape")
  await expect(dialog).toBeHidden()
  await expect(open).toBeFocused()

  // Keyboard only: open, then Cancel.
  await page.keyboard.press("Enter")
  await expect(dialog).toBeVisible()
  await page.keyboard.press("Enter")
  await expect(dialog).toBeHidden()

  await page.reload()
  await expect(importMatches(page)).toHaveCount(3)
})

test("demo: move a review file to recycle after checking its path", async ({
  page,
}) => {
  await seed(page)
  await page.goto("/library?tab=review")
  await page
    .getByRole("button", {
      name: "Move Fleetwood Mac · Go Your Own Way to recycle",
    })
    .click()
  const dialog = page.getByRole("alertdialog")
  await expect(
    dialog.getByText("Fleetwood Mac/Rumours/Go Your Own Way.flac")
  ).toBeVisible()
  await dialog.getByRole("button", { name: "Move file to recycle" }).click()
  await expect(dialog).toBeHidden()
  await expect(
    page.getByText(
      "Moved Fleetwood Mac · Go Your Own Way to the recycle folder"
    )
  ).toBeVisible()
  await expect(importMatches(page)).toHaveCount(2)
  await expect(page.getByText("Fleetwood Mac · Go Your Own Way")).toHaveCount(0)
  // 2 import matches left, plus 9 tag differences and 3 duplicate groups.
  await expect(page.getByRole("tab", { name: /Review/ })).toContainText("14")

  await page.reload()
  await expect(importMatches(page)).toHaveCount(2)
})

test("demo: ignore a review track and keep its file", async ({ page }) => {
  await seed(page)
  await page.goto("/library?tab=review")
  const ignore = page.getByRole("button", { name: "Ignore MGMT · Kids" })
  await expect(ignore).toHaveAccessibleDescription(
    /keeps the file as it is and stops flagging it, even on a re-import/
  )
  await ignore.click()
  await expect(
    page.getByText("Ignored MGMT · Kids; the file stays as is")
  ).toBeVisible()
  await expect(importMatches(page)).toHaveCount(2)
  await page.reload()
  await expect(importMatches(page)).toHaveCount(2)
  await expect(page.getByText("MGMT · Kids")).toHaveCount(0)
})

test("demo: members see import matches read-only", async ({ page }) => {
  await seed(page, "demo", 2)
  await page.goto("/library?tab=review")
  await expect(importMatches(page)).toHaveCount(3)
  await expect(
    page.getByText("An admin confirms the match.").first()
  ).toBeVisible()
  await expect(page.getByRole("button", { name: /^Ignore / })).toHaveCount(0)
  await expect(page.getByRole("button", { name: /to recycle$/ })).toHaveCount(0)
  await expect(page.getByRole("button", { name: /^Match / })).toHaveCount(0)
  await expect(page.getByText(/\.flac/)).toHaveCount(0)
})

test("demo: pause, resume and cancel a job, then retry it", async ({
  page,
}) => {
  await seed(page)
  await page.goto("/jobs")
  const row = page.getByRole("row", { name: /Bon Iver – i,i/ })
  await row.getByRole("button", { name: "Pause Bon Iver – i,i" }).click()
  await expect(row.getByText("Paused", { exact: true })).toBeVisible()
  await row.getByRole("button", { name: "Resume Bon Iver – i,i" }).click()
  await expect(row.getByText("Queued", { exact: true })).toBeVisible()
  await row.getByRole("button", { name: "Cancel Bon Iver – i,i" }).click()
  await expect(row.getByText("Cancelled", { exact: true })).toBeVisible()

  await page.goto("/downloads?tab=failed")
  const failed = page.getByRole("tabpanel", { name: /Failed/ })
  await failed.getByRole("button", { name: "Retry i,i" }).click()
  await failed.getByRole("button", { name: "Retry Jinx" }).click()
  // Only the request an admin rejected is left, and it has no retry.
  await expect(failed.getByRole("listitem")).toHaveCount(1)
  await expect(failed.getByRole("listitem")).toContainText("Outer Peace")
  await expect(failed.getByRole("button", { name: /^Retry/ })).toHaveCount(0)
  await page.getByRole("tab", { name: /Queue/ }).click()
  await expect(
    page
      .getByRole("tabpanel", { name: /Queue/ })
      .getByText("Jinx", { exact: true })
  ).toBeVisible()
})

test("demo: switching accounts in one tab never shows the admin's jobs", async ({
  page,
}, testInfo) => {
  await seed(page)
  await page.goto("/jobs")
  await expect(page.getByRole("row", { name: /Bon Iver – i,i/ })).toBeVisible()

  // Watch the DOM from here on: the admin's jobs must not flash back, not
  // even for a frame, once someone else signs in.
  await page.evaluate(() => {
    const w = window as unknown as { leaked: boolean }
    w.leaked = false
    new MutationObserver(() => {
      if (document.body.innerText.includes("Bon Iver – i,i")) w.leaked = true
    }).observe(document.body, {
      childList: true,
      subtree: true,
      characterData: true,
    })
  })

  if (testInfo.project.name === "mobile") {
    await page.getByRole("button", { name: "Toggle Sidebar" }).first().click()
  }
  await page
    .getByRole("button", { name: "Account menu for Alex Morgan" })
    .click()
  await page.getByRole("menuitem", { name: "Sign out" }).click()
  await expect(page.getByLabel("Username")).toBeVisible()
  await expect(page.getByText("Bon Iver – i,i")).toHaveCount(0)
  await page.evaluate(() => {
    ;(window as unknown as { leaked: boolean }).leaked = false
  })

  // The fake lets a demo member sign in by first name (no page reload).
  await page.getByLabel("Username").fill("jordan")
  await page.getByLabel("Password").fill("demo")
  await page.getByRole("button", { name: "Sign in", exact: true }).click()

  await expect(heading(page, "Jobs")).toBeVisible()
  // Only Jordan's own download is listed.
  await expect(
    page.getByRole("row", { name: /HAIM – Women in Music Pt. III/ })
  ).toBeVisible()
  await expect(page.getByRole("row", { name: /Bon Iver – i,i/ })).toHaveCount(0)
  expect(
    await page.evaluate(() => (window as unknown as { leaked: boolean }).leaked)
  ).toBe(false)
})

test("empty: search asks to link TIDAL first", async ({ page }) => {
  await seed(page, "empty")
  await page.goto("/library")
  // Library opens on Artists; Albums has the library-wide empty state.
  await expect(page.getByText("No artists yet")).toBeVisible()
  await page.getByRole("tab", { name: "Albums" }).click()
  await expect(page.getByText("Your library is empty")).toBeVisible()
  const dialog = await openTidalSearch(page)
  await expect(dialog.getByText("TIDAL isn't linked yet")).toBeVisible()
  await dialog.getByRole("link", { name: "Open Settings" }).click()
  await expect(heading(page, "Settings")).toBeVisible()
})

test("empty: link TIDAL, import the library and download", async ({ page }) => {
  await seed(page, "empty")
  await page.goto("/settings")
  await page
    .getByRole("button", { name: "Connect shared download account" })
    .click()
  await page.getByRole("button", { name: "Finish linking" }).click()
  await expect(
    page.getByRole("button", { name: "Unlink shared download account" })
  ).toBeVisible()

  await page.getByRole("button", { name: "Import library" }).click()
  await page.getByRole("link", { name: "Open review" }).click()
  await expect(page).toHaveURL(/tab=review/)
  await expect(page.getByLabel("MusicBrainz ID for MGMT · Kids")).toBeVisible()
  await page.getByRole("tab", { name: "Albums" }).click()
  await expect(page.getByRole("button", { name: /Currents/ })).toBeVisible()

  const dialog = await openTidalSearch(page)
  await dialog.getByRole("searchbox", { name: "Search TIDAL" }).fill("jinx")
  await dialog.getByRole("button", { name: "Download Jinx" }).click()
  await expect(dialog.getByText("Queued", { exact: true })).toBeVisible()
  await page.keyboard.press("Escape")

  await page.goto("/")
  await expect(
    page.getByRole("region", { name: "Recently added" }).getByRole("listitem")
  ).toHaveCount(6)
  await expect(page.getByText("Waiting · 10 tracks")).toBeVisible()
})

test("empty: a member links their own TIDAL account in the same tab", async ({
  page,
}) => {
  await seed(page, "empty", 2)
  await page.goto("/settings")
  await expect(
    page.getByRole("button", { name: "Connect your TIDAL account" })
  ).toBeVisible()
  // The shared download account is the admin's to manage.
  await expect(
    page.getByRole("button", { name: "Connect shared download account" })
  ).toHaveCount(0)

  await page.getByRole("button", { name: "Connect your TIDAL account" }).click()
  await page.waitForURL(/\/settings$/)
  await expect(
    page.getByRole("button", { name: "Unlink your TIDAL account" })
  ).toBeVisible()
  await expect(page.getByLabel("Address after TIDAL sign-in")).toHaveCount(0)

  // A personal link never powers the catalog.
  await page.goto("/library")
  const dialog = await openTidalSearch(page)
  await expect(
    dialog.getByText("once an admin links the shared TIDAL download account")
  ).toBeVisible()
  await page.keyboard.press("Escape")

  await page.goto("/settings")
  await page.getByRole("button", { name: "Unlink your TIDAL account" }).click()
  await expect(
    page.getByRole("button", { name: "Connect your TIDAL account" })
  ).toBeVisible()
})
