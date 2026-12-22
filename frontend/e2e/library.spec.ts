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
async function seed(
  page: Page,
  scenario: Scenario = "demo",
  userId = 1,
  theme: "light" | "dark" = "dark"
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

const LIBRARY_KEY = "musicbuddy.demo-library"

/** Adds `n` owned albums to the simulated library; reload to see them. */
async function addAlbums(page: Page, n: number, kind = "ALBUM") {
  await page.evaluate(
    ([key, count, k]) => {
      const state = JSON.parse(sessionStorage.getItem(key)!) as {
        nextId: number
        artists: { id: number; name: string }[]
        albums: Record<string, unknown>[]
      }
      const artist = state.artists.find((a) => a.name === "Amber Static")!
      for (let i = 0; i < count; i++) {
        state.albums.push({
          id: state.nextId++,
          title: `Tape ${String(i + 1).padStart(3, "0")}`,
          artist: artist.name,
          artist_id: artist.id,
          tidal_id: null,
          cover: null,
          date: `2001-01-${String((i % 28) + 1).padStart(2, "0")}`,
          kind: k,
          status: "present",
          tracks: 8,
          quality: "LOSSLESS",
        })
      }
      sessionStorage.setItem(key, JSON.stringify(state))
    },
    [LIBRARY_KEY, n, kind] as const
  )
}

/** Makes every library listing (and summary) request fail, or mends it. */
async function breakListing(page: Page, broken: boolean) {
  await page.evaluate(
    ([key, b]) => {
      const w = window as unknown as { savedReview?: unknown }
      const state = JSON.parse(sessionStorage.getItem(key)!) as {
        review: unknown
      }
      if (b) {
        w.savedReview = state.review
        state.review = null
      } else {
        state.review = w.savedReview
      }
      sessionStorage.setItem(key, JSON.stringify(state))
    },
    [LIBRARY_KEY, broken] as const
  )
}

test("albums load as you scroll, then stop", async ({ page }) => {
  await seed(page)
  await page.goto("/library?tab=albums")
  await expect(heading(page, "Library")).toBeVisible()
  await addAlbums(page, 150)
  await page.reload()
  const panel = page.getByRole("tabpanel", { name: "Albums" })
  const status = panel.getByText(/^Showing \d+ of \d+ albums$/)
  await expect(status).toHaveText(/^Showing 100 of 1\d\d albums$/)
  const total = Number((await status.textContent())!.match(/of (\d+)/)![1])
  await status.scrollIntoViewIfNeeded()
  await expect(status).toHaveText(`Showing ${total} of ${total} albums`)
  await expect(panel.getByRole("button", { name: "Show more" })).toHaveCount(0)
  await expect(panel.getByRole("button", { name: /Tape 150/ })).toHaveCount(1)
})

test("Show more loads the next albums by keyboard and moves focus", async ({
  page,
}) => {
  await seed(page)
  await page.addInitScript(() => {
    delete (window as { IntersectionObserver?: unknown }).IntersectionObserver
  })
  await page.goto("/library?tab=albums")
  await expect(heading(page, "Library")).toBeVisible()
  await addAlbums(page, 150)
  await page.reload()
  const panel = page.getByRole("tabpanel", { name: "Albums" })
  const albums = panel.getByRole("list", { name: "Albums" }).getByRole("button")
  await expect(panel.getByText(/^Showing 100 of/)).toBeVisible()
  const shown = await albums.count()
  expect(shown).toBeGreaterThan(50)
  const more = panel.getByRole("button", { name: "Show more" })
  await more.focus()
  await page.keyboard.press("Enter")
  await expect(panel.getByText(/^Showing (1\d\d) of \1 albums$/)).toBeVisible()
  await expect(albums.nth(shown)).toBeFocused()
})

for (const theme of ["light", "dark"] as const) {
  test(`${theme}: a failed albums page keeps the rows and retries on request`, async ({
    page,
  }, info) => {
    await seed(page, "demo", 1, theme)
    await page.addInitScript(() => {
      delete (window as { IntersectionObserver?: unknown }).IntersectionObserver
    })
    await page.goto("/library?tab=albums")
    await expect(heading(page, "Library")).toBeVisible()
    await addAlbums(page, 150)
    await page.reload()
    const panel = page.getByRole("tabpanel", { name: "Albums" })
    const albums = panel
      .getByRole("list", { name: "Albums" })
      .getByRole("button")
    await expect(panel.getByText(/^Showing 100 of/)).toBeVisible()
    const shown = await albums.count()
    await breakListing(page, true)
    await panel.getByRole("button", { name: "Show more" }).focus()
    await page.keyboard.press("Enter")
    await expect(panel.getByText("Couldn't load more albums")).toBeVisible({
      timeout: 10_000,
    })
    await expect(albums).toHaveCount(shown)
    const retry = panel.getByRole("button", { name: "Retry" })
    await expect(retry).toBeFocused()
    await retry.scrollIntoViewIfNeeded()
    await page.screenshot({ path: info.outputPath("albums-page-error.png") })
    await breakListing(page, false)
    await page.keyboard.press("Enter")
    await expect(
      panel.getByText(/^Showing (1\d\d) of \1 albums$/)
    ).toBeVisible()
    await expect(panel.getByText("Couldn't load more albums")).toHaveCount(0)
    await expect(albums.nth(shown)).toBeFocused()
  })
}

test("after a failed albums page, scrolling doesn't retry in a loop", async ({
  page,
}) => {
  await seed(page)
  await page.addInitScript(() => {
    const w = window as unknown as { demoReads: number }
    w.demoReads = 0
    const get = Storage.prototype.getItem
    Storage.prototype.getItem = function (key: string) {
      if (key === "musicbuddy.demo-library") w.demoReads++
      return get.call(this, key)
    }
  })
  const reads = () =>
    page.evaluate(() => (window as unknown as { demoReads: number }).demoReads)
  await page.goto("/library?tab=albums")
  await expect(heading(page, "Library")).toBeVisible()
  await addAlbums(page, 150)
  await page.reload()
  const panel = page.getByRole("tabpanel", { name: "Albums" })
  await expect(panel.getByText(/^Showing 100 of/)).toBeVisible()
  await breakListing(page, true)
  await panel.getByText(/^Showing 100 of/).scrollIntoViewIfNeeded()
  await expect(panel.getByText("Couldn't load more albums")).toBeVisible({
    timeout: 10_000,
  })
  const before = await reads()
  await page.mouse.wheel(0, 400)
  await page.waitForTimeout(2_500)
  expect(await reads()).toBe(before)
  await breakListing(page, false)
  await panel.getByRole("button", { name: "Retry" }).click()
  await expect(panel.getByText(/^Showing (1\d\d) of \1 albums$/)).toBeVisible()
})

/** What the demo's summary should say, worked out from the stored state. */
async function expectedCounts(page: Page) {
  return page.evaluate((key) => {
    type Row = { status: string; artist_id: number; tracks: number }
    const state = JSON.parse(sessionStorage.getItem(key)!) as {
      artists: { id: number; monitored: boolean }[]
      albums: Row[]
      review: unknown[]
    }
    const notOwned = new Set([
      "wanted",
      "missing",
      "queued",
      "downloading",
      "failed",
      "skipped",
      "unavailable",
      "pending_approval",
    ])
    const owned = state.albums.filter((a) => !notOwned.has(a.status))
    const monitored = new Set(
      state.artists.filter((a) => a.monitored).map((a) => a.id)
    )
    return {
      artists: state.artists.length,
      monitored: monitored.size,
      inLibrary: new Set(owned.map((a) => a.artist_id)).size,
      owned: owned.length,
      tracks: owned.reduce((n, a) => n + a.tracks, 0),
      failed: state.albums.filter(
        (a) => a.status === "failed" && monitored.has(a.artist_id)
      ).length,
      review: state.review.length,
    }
  }, LIBRARY_KEY)
}

/** The number above `label` in a tab's overview. */
const stat = (page: Page, overview: string, label: string) =>
  page
    .getByRole("region", { name: overview })
    .locator(`div:has(> dt:text-is("${label}")) > dd`)

for (const theme of ["light", "dark"] as const) {
  test(`${theme}: each tab has its own overview from the summary`, async ({
    page,
  }, info) => {
    await seed(page, "demo", 1, theme)
    await page.goto("/library")
    await expect(heading(page, "Library")).toBeVisible()
    await expect(page.getByText(/albums by \d+ artists/)).toHaveCount(0)
    await expect(
      page.getByText("Your Plex music library, shared by the household.")
    ).toBeVisible()
    const n = await expectedCounts(page)

    const artists = stat(page, "Artists overview", "artists")
    await expect(artists).toHaveText(String(n.artists))
    await expect(stat(page, "Artists overview", "monitored")).toHaveText(
      String(n.monitored)
    )
    await expect(
      stat(page, "Artists overview", "with albums in your library")
    ).toHaveText(String(n.inLibrary))
    await page.screenshot({ path: info.outputPath("overview-artists.png") })

    await page.getByRole("tab", { name: "Albums" }).click()
    await expect(
      stat(page, "Albums overview", "albums in your library")
    ).toHaveText(String(n.owned))
    await expect(stat(page, "Albums overview", "tracks")).toHaveText(
      n.tracks.toLocaleString("en-US")
    )
    await page.screenshot({ path: info.outputPath("overview-albums.png") })

    await page.getByRole("tab", { name: "Wanted" }).click()
    const wanted = page.getByRole("region", { name: "Wanted overview" })
    // The headline is the Wanted list itself.
    const rows = page.getByRole("tabpanel", { name: "Wanted" }).getByRole("row")
    await expect(rows.nth(1)).toBeVisible()
    await expect(stat(page, "Wanted overview", "wanted releases")).toHaveText(
      String((await rows.count()) - 1)
    )
    await expect(stat(page, "Wanted overview", "failed")).toHaveText(
      String(n.failed)
    )
    await wanted.getByRole("link", { name: "calendar" }).click()
    await expect(heading(page, "Calendar")).toBeVisible()
    await page.goBack()

    await page.getByRole("tab", { name: /Review/ }).click()
    await expect(stat(page, "Review overview", "tracks to check")).toHaveText(
      String(n.review)
    )
    await page.screenshot({ path: info.outputPath("overview-review.png") })
  })
}

test("the overview hides its numbers when the summary fails", async ({
  page,
}) => {
  await seed(page)
  await page.goto("/library?tab=albums")
  await expect(heading(page, "Library")).toBeVisible()
  await breakListing(page, true)
  await page.reload()
  await expect(
    page.getByText("Library counts aren't available right now.")
  ).toBeVisible({ timeout: 10_000 })
  await expect(
    page.getByRole("region", { name: "Albums overview" })
  ).toHaveCount(0)
})

test("Import matches counts the whole library, not loaded rows", async ({
  page,
}) => {
  await seed(page)
  await page.goto("/library?tab=review")
  await expect(heading(page, "Library")).toBeVisible()
  const n = await expectedCounts(page)
  await expect(
    page.getByRole("heading", { name: "Import matches" }).locator("..")
  ).toContainText(String(n.review))
})

test("the albums overview breaks owned albums down by kind", async ({
  page,
}) => {
  await seed(page)
  await page.goto("/library?tab=albums")
  const overview = page.getByRole("region", { name: "Albums overview" })
  await expect(stat(page, "Albums overview", "tracks")).toBeVisible()
  // One kind only: no breakdown line.
  await expect(overview.getByText(/ · /)).toHaveCount(0)
  const { owned } = await expectedCounts(page)
  await addAlbums(page, 2, "EP")
  await page.reload()
  await expect(overview.getByText(`${owned} albums · 2 EPs`)).toBeVisible()
  await expect(
    stat(page, "Albums overview", "albums in your library")
  ).toHaveText(String(owned + 2))
})
