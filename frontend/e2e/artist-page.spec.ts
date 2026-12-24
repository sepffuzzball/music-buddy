import { expect, test as base, type Page } from "@playwright/test"

// Library > Artists (paged on scroll) and the artist page, against the
// in-browser demo library. Nothing may leave the dev server: TIDAL links
// are only checked, never followed.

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
async function seed(page: Page, theme: Theme = "dark", userId = 1) {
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

const heading = (page: Page, name: string) =>
  page.getByRole("heading", { level: 1, name, exact: true })

const section = (page: Page, name: string) =>
  page.getByRole("region", { name, exact: true })

/** Edits the simulated library in sessionStorage; reload to see it. */
async function patchState(
  page: Page,
  edit: { download?: boolean; tidalBlocked?: boolean }
) {
  await page.evaluate((e) => {
    const key = "musicbuddy.demo-library"
    const state = JSON.parse(sessionStorage.getItem(key)!) as {
      tidal: { download: boolean }
      providers: { provider: string; blocked_until: string | null }[]
    }
    if (e.download !== undefined) state.tidal.download = e.download
    if (e.tidalBlocked !== undefined) {
      for (const p of state.providers) {
        if (p.provider !== "tidal") continue
        p.blocked_until = e.tidalBlocked
          ? new Date(Date.now() + 3_600_000).toISOString()
          : null
      }
    }
    sessionStorage.setItem(key, JSON.stringify(state))
  }, edit)
}

async function noHorizontalOverflow(page: Page) {
  const overflow = await page.evaluate(
    () =>
      document.documentElement.scrollWidth -
      document.documentElement.clientWidth
  )
  expect(overflow).toBeLessThanOrEqual(1)
}

/**
 * Breaks (or mends) the simulated library so any request that sorts the
 * artists fails, as a server error would.
 */
async function breakArtists(page: Page, broken: boolean) {
  await page.evaluate((b) => {
    const key = "musicbuddy.demo-library"
    const state = JSON.parse(sessionStorage.getItem(key)!) as {
      artists: { name: string | null; real?: string }[]
    }
    const last = state.artists.at(-1)!
    if (b) {
      last.real = last.name!
      last.name = null
    } else if (last.real) {
      last.name = last.real
      delete last.real
    }
    sessionStorage.setItem(key, JSON.stringify(state))
  }, broken)
}

/** Adds `n` artists that sort first ("Aardvark Tape 000"...); reload after. */
async function addArtists(page: Page, n: number) {
  await page.evaluate((count) => {
    const key = "musicbuddy.demo-library"
    const state = JSON.parse(sessionStorage.getItem(key)!) as {
      nextId: number
      artists: Record<string, unknown>[]
    }
    for (let i = 0; i < count; i++) {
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
  }, n)
}

/** Counts reads of the simulated library: one per demo API request. */
async function countDemoRequests(page: Page) {
  await page.addInitScript(() => {
    const w = window as unknown as { demoReads: number }
    w.demoReads = 0
    const get = Storage.prototype.getItem
    Storage.prototype.getItem = function (key: string) {
      if (key === "musicbuddy.demo-library") w.demoReads++
      return get.call(this, key)
    }
  })
  return () =>
    page.evaluate(() => (window as unknown as { demoReads: number }).demoReads)
}

/** Opens an artist from the Artists tab, filtering to find them. */
async function openArtist(page: Page, name: string) {
  await page.goto("/library")
  await page.getByRole("searchbox", { name: "Filter library" }).fill(name)
  const panel = page.getByRole("tabpanel", { name: "Artists" })
  await panel.getByRole("link", { name: new RegExp(`^${name}`) }).click()
  await expect(heading(page, name)).toBeVisible()
}

test("Library opens on Artists with every artist in one load", async ({
  page,
}) => {
  await seed(page)
  const reads = await countDemoRequests(page)
  await page.goto("/library")
  await expect(heading(page, "Library")).toBeVisible()
  await addArtists(page, 120)
  await page.reload()
  await expect(page.getByRole("tab", { name: "Artists" })).toHaveAttribute(
    "aria-selected",
    "true"
  )
  const tabs = page.getByRole("tablist").getByRole("tab")
  await expect(tabs).toHaveText(["Artists", "Albums", "Wanted", /^Review/])
  const panel = page.getByRole("tabpanel", { name: "Artists" })
  const rows = panel
    .getByRole("list", { name: "Artists" })
    .getByRole("listitem")
  // 64 demo artists plus 120 more, all there without any paging.
  await expect(rows).toHaveCount(184)
  await expect(panel.getByRole("button", { name: "Show more" })).toHaveCount(0)
  await expect(panel.getByText(/^Showing \d+ of/)).toHaveCount(0)
  await expect(panel.getByText("Zephyr Lane")).toHaveCount(1)

  // Rendered rows match the size skipped rows reserve, so the scrollbar is
  // right from the start and nothing jumps while scrolling.
  const rowHeight = await rows
    .first()
    .evaluate((el) => el.getBoundingClientRect().height)
  expect(rowHeight).toBeCloseTo(72, 0)
  const height = () =>
    page.evaluate(() => document.documentElement.scrollHeight)
  const before = await height()
  const requests = await reads()
  await page.evaluate(() =>
    window.scrollTo(0, document.documentElement.scrollHeight)
  )
  await expect(
    panel.getByRole("link", { name: /^Zephyr Lane/ })
  ).toBeInViewport()
  await page.waitForTimeout(500)
  expect(Math.abs((await height()) - before)).toBeLessThanOrEqual(2)
  // Scrolling asked for nothing more.
  expect(await reads()).toBe(requests)

  // Explicit tabs still work.
  await page.goto("/library?tab=albums")
  await expect(page.getByRole("tab", { name: "Albums" })).toHaveAttribute(
    "aria-selected",
    "true"
  )
})

test("artist pictures load lazily over fixed-size initials", async ({
  page,
}) => {
  await seed(page)
  await page.goto("/library")
  await expect(heading(page, "Library")).toBeVisible()
  // Pushes the artists with covers well below the fold.
  await addArtists(page, 120)
  await page.reload()
  const panel = page.getByRole("tabpanel", { name: "Artists" })
  const tame = panel
    .getByRole("listitem")
    .filter({ has: page.getByRole("link", { name: /^Tame Impala/ }) })
  const img = tame.locator("img")
  await expect(img).toHaveAttribute("loading", "lazy")
  await expect(img).toHaveAttribute("decoding", "async")
  await expect(img).toHaveAttribute("alt", "")
  // Initials hold the place; the picture hasn't been fetched yet.
  await expect(tame.getByText("TI", { exact: true })).toHaveCount(1)
  expect(await img.evaluate((el: HTMLImageElement) => el.naturalWidth)).toBe(0)
  const box = await tame
    .locator('[data-slot="avatar"]')
    .evaluate((el) => el.getBoundingClientRect().height)

  await tame.scrollIntoViewIfNeeded()
  await expect
    .poll(() => img.evaluate((el: HTMLImageElement) => el.naturalWidth))
    .toBeGreaterThan(0)
  await expect(img).toHaveAttribute("data-state", "loaded")
  expect(
    await tame
      .locator('[data-slot="avatar"]')
      .evaluate((el) => el.getBoundingClientRect().height)
  ).toBe(box)
})

for (const theme of ["light", "dark"] as const) {
  test(`${theme}: a failed artists load shows Retry`, async ({
    page,
  }, info) => {
    await seed(page, theme)
    await page.goto("/library?tab=albums")
    await expect(heading(page, "Library")).toBeVisible()
    await breakArtists(page, true)
    await page.getByRole("tab", { name: "Artists" }).click()
    const panel = page.getByRole("tabpanel", { name: "Artists" })
    await expect(panel.getByText("Couldn't load artists")).toBeVisible({
      timeout: 10_000,
    })
    await page.screenshot({ path: info.outputPath("artists-error.png") })
    await breakArtists(page, false)
    await panel.getByRole("button", { name: "Retry" }).click()
    await expect(
      panel.getByRole("list", { name: "Artists" }).getByRole("listitem")
    ).toHaveCount(64)
    await expect(panel.getByText("Couldn't load artists")).toHaveCount(0)
  })
}

test("filtering artists leaves the album listing alone", async ({ page }) => {
  await seed(page)
  const reads = await countDemoRequests(page)
  await page.goto("/library")
  const panel = page.getByRole("tabpanel", { name: "Artists" })
  const rows = panel.getByRole("list", { name: "Artists" }).getByRole("link")
  await expect(rows).toHaveCount(64)
  // Any album listing request fails from here on.
  await page.evaluate(() => {
    const key = "musicbuddy.demo-library"
    const state = JSON.parse(sessionStorage.getItem(key)!) as {
      review: unknown
    }
    state.review = null
    sessionStorage.setItem(key, JSON.stringify(state))
  })
  const before = await reads()
  await page.getByRole("searchbox", { name: "Filter library" }).fill("static")
  await expect(rows).toHaveCount(2)
  await page.waitForTimeout(500)
  // Only the artists request was made.
  expect((await reads()) - before).toBe(1)
  await expect(page.getByText(/Couldn't load the library/)).toHaveCount(0)
  // The Albums tab does run its filtered listing, and shows its error.
  await page.getByRole("tab", { name: "Albums" }).click()
  await expect(page.getByText(/Couldn't load the library/)).toBeVisible({
    timeout: 15_000,
  })
})

test("the filter searches artists on the server", async ({ page }) => {
  await seed(page)
  await page.goto("/library")
  const panel = page.getByRole("tabpanel", { name: "Artists" })
  await page.getByRole("searchbox", { name: "Filter library" }).fill("static")
  await expect(
    panel.getByRole("list", { name: "Artists" }).getByRole("listitem")
  ).toHaveCount(2)
  await page
    .getByRole("searchbox", { name: "Filter library" })
    .fill("nobody by this name")
  await expect(panel.getByText("No matching artists")).toBeVisible()
})

test("an artist page shows the library and TIDAL sections", async ({
  page,
  isMobile,
}) => {
  await seed(page)
  await openArtist(page, "Tame Impala")
  await expect(page).toHaveURL(/\/library\/artists\/\d+$/)
  if (!isMobile) {
    await expect(
      page.getByRole("link", { name: "Library", exact: true })
    ).toHaveAttribute("aria-current", "page")
  }
  const about = section(page, "About Tame Impala")
  await expect(about.getByText("Monitored", { exact: true })).toBeVisible()
  await expect(about.getByText("All releases")).toBeVisible()
  await expect(
    page.getByRole("link", { name: /Open in TIDAL/ })
  ).toHaveAttribute("href", /^https:\/\/tidal\.com\/browse\/artist\//)

  const popular = section(page, "Popular on TIDAL")
  const track = popular.getByRole("link", {
    name: /The Less I Know the Better/,
  })
  await expect(track).toHaveAttribute("target", "_blank")
  await expect(popular.getByText("3:36")).toBeVisible()

  const more = page.getByRole("button", { name: "Read more" })
  await expect(
    page.getByText(/bedroom recording project in Perth/)
  ).toBeVisible()
  await more.click()
  await expect(page.getByRole("button", { name: "Show less" })).toHaveAttribute(
    "aria-expanded",
    "true"
  )

  await expect(section(page, "Upcoming releases")).toBeVisible()
  const missing = section(page, "Missing from library")
  await expect(missing.getByText("Lonerism")).toBeVisible()
  await expect(
    missing.getByRole("button", { name: "Download Lonerism" })
  ).toBeVisible()

  const discography = section(page, "Discography on TIDAL")
  await discography.scrollIntoViewIfNeeded()
  await expect(
    discography.getByRole("button", { name: "Download Innerspeaker" })
  ).toBeVisible()
  await expect(discography.getByText("In library")).toBeVisible()

  // Owned albums open the album dialog.
  await section(page, "In your library")
    .getByRole("button", { name: /Currents/ })
    .click()
  await expect(page.getByRole("dialog", { name: "Currents" })).toBeVisible()
  await page.keyboard.press("Escape")

  // Monitoring works from here too.
  await page
    .getByRole("button", { name: "Monitoring settings for Tame Impala" })
    .click()
  await expect(
    page.getByRole("dialog", { name: "Monitoring Tame Impala" })
  ).toBeVisible()
  await page.keyboard.press("Escape")

  await page.getByRole("link", { name: "All artists" }).click()
  await expect(page).toHaveURL(/\/library\?tab=artists$/)
})

test("queue a missing album from the artist page", async ({ page }) => {
  await seed(page)
  await openArtist(page, "Tame Impala")
  const missing = section(page, "Missing from library")
  await missing.getByRole("button", { name: "Download Lonerism" }).click()
  await expect(missing.getByText("Queued", { exact: true })).toBeVisible()
})

test("the discography loads only as it nears the viewport", async ({
  page,
}) => {
  await seed(page)
  await openArtist(page, "Tame Impala")
  await expect(section(page, "Popular on TIDAL")).toBeVisible()
  const discography = section(page, "Discography on TIDAL")
  await expect(
    discography.getByRole("button", { name: "Show discography" })
  ).toBeVisible()
  await expect(
    discography.getByRole("button", { name: "Download Innerspeaker" })
  ).toHaveCount(0)
  await discography.scrollIntoViewIfNeeded()
  await expect(
    discography.getByRole("button", { name: "Download Innerspeaker" })
  ).toBeVisible()
})

test("Show discography loads it without scrolling", async ({ page }) => {
  await seed(page)
  await page.addInitScript(() => {
    delete (window as { IntersectionObserver?: unknown }).IntersectionObserver
  })
  await openArtist(page, "Tame Impala")
  const discography = section(page, "Discography on TIDAL")
  await discography.getByRole("button", { name: "Show discography" }).click()
  await expect(
    discography.getByRole("button", { name: "Download Innerspeaker" })
  ).toBeVisible()
})

const matchDialog = (page: Page, name: string) =>
  page.getByRole("dialog", { name: `Match ${name} on TIDAL` })

/** A search result in the match dialog, named by artist and TIDAL ID. */
const matchResult = (page: Page, local: string, tidalName: string) =>
  matchDialog(page, local).getByRole("button", {
    name: new RegExp(`^Review ${tidalName}, TIDAL ID \\d+$`),
  })

test("an unmatched artist offers Match on TIDAL to admins, not Re-sync", async ({
  page,
}) => {
  await seed(page)
  await openArtist(page, "Marigold Choir")
  await expect(section(page, "Popular on TIDAL")).toHaveCount(0)
  await expect(section(page, "Discography on TIDAL")).toHaveCount(0)
  await expect(
    section(page, "In your library").getByRole("button", {
      name: /Songs from the Hayloft/,
    })
  ).toBeVisible()
  // The general search is replaced by the explicit match for admins.
  await expect(page.getByRole("button", { name: "Find on TIDAL" })).toHaveCount(
    0
  )
  // Re-sync needs a TIDAL artist, so it isn't offered until one is linked.
  await expect(
    page.getByRole("button", { name: "More actions for Marigold Choir" })
  ).toHaveCount(0)
  await expect(
    page.getByRole("button", { name: "Monitor Marigold Choir" })
  ).toBeVisible()

  await page.getByRole("button", { name: "Match on TIDAL" }).click()
  const dialog = matchDialog(page, "Marigold Choir")
  await expect(dialog).toBeVisible()
  await expect(dialog.getByText(/files and monitoring stay/i)).toBeVisible()
  await expect(
    dialog.getByRole("searchbox", { name: "Search TIDAL artists" })
  ).toHaveValue("Marigold Choir")
  // Artists only: no album rows and nothing to download from here.
  await expect(
    matchResult(page, "Marigold Choir", "Marigold Choir")
  ).toBeVisible()
  await expect(dialog.getByRole("button", { name: /^Download/ })).toHaveCount(0)
  await expect(dialog.getByRole("button", { name: /^Monitor/ })).toHaveCount(0)
})

for (const theme of ["light", "dark"] as const) {
  test(`${theme}: monitor from the row, then match the same artist explicitly`, async ({
    page,
  }, info) => {
    await seed(page, theme)
    await page.goto("/library")
    await page
      .getByRole("searchbox", { name: "Filter library" })
      .fill("Marigold Choir")
    const panel = page.getByRole("tabpanel", { name: "Artists" })
    await panel.getByRole("button", { name: "Monitor Marigold Choir" }).click()
    const monitor = page.getByRole("dialog", { name: "Monitor Marigold Choir" })
    await monitor.getByRole("button", { name: "Monitor", exact: true }).click()
    await expect(monitor).toHaveCount(0)
    await expect(
      panel.getByRole("button", {
        name: "Monitoring settings for Marigold Choir",
      })
    ).toBeVisible()
    // Monitoring doesn't link it: the row still offers the match.
    await expect(
      panel.getByRole("button", { name: "Match Marigold Choir on TIDAL" })
    ).toBeVisible()

    await panel.getByRole("link", { name: /^Marigold Choir/ }).click()
    await expect(heading(page, "Marigold Choir")).toBeVisible()
    const url = page.url()
    await expect(
      page.getByRole("button", {
        name: "Monitoring settings for Marigold Choir",
      })
    ).toBeVisible()
    await page.getByRole("button", { name: "Match on TIDAL" }).click()
    const dialog = matchDialog(page, "Marigold Choir")
    await expect(
      dialog.getByRole("searchbox", { name: "Search TIDAL artists" })
    ).toHaveValue("Marigold Choir")
    const result = matchResult(page, "Marigold Choir", "Marigold Choir")
    await expect(result).toBeVisible()
    await noHorizontalOverflow(page)
    await page.screenshot({ path: info.outputPath("match-results.png") })

    // Choosing only reviews; nothing is linked yet.
    await result.click()
    const review = dialog.getByRole("region", { name: "Review the match" })
    await expect(review).toContainText("Marigold Choir")
    await expect(review.getByText(/^TIDAL ID \d+$/)).toBeVisible()
    await expect(
      review
        .getByRole("list", { name: "Releases on TIDAL" })
        .getByText(/Songs from the Hayloft/)
    ).toBeVisible()
    await expect(dialog.getByRole("button", { name: /^Download/ })).toHaveCount(
      0
    )
    const link = dialog.getByRole("button", { name: "Link artist" })
    await expect(link).toBeInViewport()
    await noHorizontalOverflow(page)
    await page.screenshot({ path: info.outputPath("match-review.png") })

    await link.click()
    await expect(dialog).toHaveCount(0)
    await expect(page.getByText("Linked Marigold Choir to TIDAL")).toBeVisible()
    expect(page.url()).toBe(url)
    await expect(heading(page, "Marigold Choir")).toBeVisible()
    await expect(
      page.getByRole("button", { name: "Match on TIDAL" })
    ).toHaveCount(0)
    // Linked: Re-sync is back, monitoring and files are untouched.
    await expect(
      page.getByRole("button", { name: "More actions for Marigold Choir" })
    ).toBeVisible()
    await expect(
      page.getByRole("button", {
        name: "Monitoring settings for Marigold Choir",
      })
    ).toBeVisible()

    await page.reload()
    await expect(heading(page, "Marigold Choir")).toBeVisible()
    await expect(
      section(page, "In your library").getByRole("button", {
        name: /Songs from the Hayloft/,
      })
    ).toBeVisible()
    await expect(
      page.getByRole("button", {
        name: "Monitoring settings for Marigold Choir",
      })
    ).toBeVisible()
    await expect(
      page.getByRole("link", { name: /Open in TIDAL/ })
    ).toBeVisible()
    await expect(
      page.getByRole("button", { name: "Match on TIDAL" })
    ).toHaveCount(0)
  })
}

test("matching from an unmonitored row can be reviewed and cancelled", async ({
  page,
}) => {
  await seed(page)
  await page.goto("/library")
  await page
    .getByRole("searchbox", { name: "Filter library" })
    .fill("Marigold Choir")
  const panel = page.getByRole("tabpanel", { name: "Artists" })
  const trigger = panel.getByRole("button", {
    name: "Match Marigold Choir on TIDAL",
  })
  await expect(
    panel.getByRole("button", { name: "Monitor Marigold Choir" })
  ).toBeVisible()
  // Linked artists have nothing to match.
  await page
    .getByRole("searchbox", { name: "Filter library" })
    .fill("Radiohead")
  await expect(panel.getByRole("link", { name: /^Radiohead/ })).toBeVisible()
  await expect(panel.getByRole("button", { name: /^Match / })).toHaveCount(0)
  await page
    .getByRole("searchbox", { name: "Filter library" })
    .fill("Marigold Choir")

  await trigger.click()
  const dialog = matchDialog(page, "Marigold Choir")
  await matchResult(page, "Marigold Choir", "Marigold Choir").click()
  await dialog.getByRole("button", { name: "Back to results" }).click()
  await expect(
    dialog.getByRole("searchbox", { name: "Search TIDAL artists" })
  ).toHaveValue("Marigold Choir")
  await matchResult(page, "Marigold Choir", "Marigold Choir").click()
  await dialog.getByRole("button", { name: "Cancel" }).click()
  await expect(dialog).toHaveCount(0)
  await expect(trigger).toBeFocused()

  // Nothing changed.
  await page.reload()
  await expect(
    panel.getByRole("button", { name: "Match Marigold Choir on TIDAL" })
  ).toBeVisible()
  await expect(
    panel.getByRole("button", { name: "Monitor Marigold Choir" })
  ).toBeVisible()
})

test("a TIDAL artist already linked elsewhere shows the conflict inline", async ({
  page,
}) => {
  await seed(page)
  await openArtist(page, "Marigold Choir")
  await page.getByRole("button", { name: "Match on TIDAL" }).click()
  const dialog = matchDialog(page, "Marigold Choir")
  const box = dialog.getByRole("searchbox", { name: "Search TIDAL artists" })
  const marigold = matchResult(page, "Marigold Choir", "Marigold Choir")
  // The prefilled search has settled before the query changes.
  await expect(marigold).toBeEnabled()
  await box.fill("Radiohead")
  // From here the old result is never choosable: disabled while stale, or
  // gone once the new results are in. No timing window either way.
  await expect(marigold.and(page.locator(":enabled"))).toHaveCount(0)
  // Already-monitored TIDAL artists are listed, not hidden.
  await matchResult(page, "Marigold Choir", "Radiohead").click()
  await dialog.getByRole("button", { name: "Link artist" }).click()
  const conflict = dialog
    .getByRole("alert")
    .filter({ hasText: "Couldn't link Marigold Choir" })
  await expect(conflict).toBeVisible()
  // The server's 409 detail is shown, with a way forward.
  await expect(conflict).toContainText(/already/i)
  await expect(conflict).toContainText("Go back and choose another result.")
  // Still reviewing the same choice: no silent add, monitor or re-sync.
  const review = dialog.getByRole("region", { name: "Review the match" })
  await expect(review).toContainText("Radiohead")
  await expect(
    dialog.getByRole("button", { name: "Link artist" })
  ).toBeEnabled()

  await dialog.getByRole("button", { name: "Back to results" }).click()
  await box.fill("Marigold Choir")
  await matchResult(page, "Marigold Choir", "Marigold Choir").click()
  await expect(conflict).toHaveCount(0)
  await dialog.getByRole("button", { name: "Link artist" }).click()
  await expect(dialog).toHaveCount(0)
  await expect(
    page.getByRole("button", { name: "More actions for Marigold Choir" })
  ).toBeVisible()
})

test("Enter on a result opens the review; repeated Enter never links", async ({
  page,
}) => {
  await seed(page)
  await openArtist(page, "Marigold Choir")
  await page.getByRole("button", { name: "Match on TIDAL" }).click()
  const dialog = matchDialog(page, "Marigold Choir")
  const result = matchResult(page, "Marigold Choir", "Marigold Choir")
  await expect(result).toBeEnabled()
  await result.focus()
  // A held Enter: the first opens the review, the rest land on it while the
  // release preview is still loading.
  for (let i = 0; i < 5; i++) await page.keyboard.press("Enter")
  const review = dialog.getByRole("region", { name: "Review the match" })
  await expect(review).toBeFocused()
  const link = dialog.getByRole("button", { name: "Link artist" })
  await expect(
    review
      .getByRole("list", { name: "Releases on TIDAL" })
      .getByText(/Songs from the Hayloft/)
  ).toBeVisible()
  await expect(link).toBeEnabled()
  // And once it's ready, Enter on the review still does nothing.
  for (let i = 0; i < 3; i++) await page.keyboard.press("Enter")
  await expect(review).toBeFocused()
  await expect(dialog).toBeVisible()
  await expect(page.getByText("Linked Marigold Choir to TIDAL")).toHaveCount(0)

  // Before its preview loads, a newly chosen result can't be confirmed.
  await dialog.getByRole("button", { name: "Back to results" }).click()
  const box = dialog.getByRole("searchbox", { name: "Search TIDAL artists" })
  await box.fill("Radiohead")
  const radiohead = matchResult(page, "Marigold Choir", "Radiohead")
  await expect(radiohead).toBeEnabled()
  // The observer is installed before the click and sees the first commit that
  // mounts the review, before a frame runs or the preview can settle.
  const arrival = await radiohead.evaluate(
    (button) =>
      new Promise<{ busy: boolean; disabled: boolean }>((resolve, reject) => {
        if (!(button instanceof HTMLButtonElement)) {
          reject(new Error("Expected a match result button"))
          return
        }
        const panel = button.closest("[role=dialog]")
        if (!panel) {
          reject(new Error("No match dialog"))
          return
        }
        const observer = new MutationObserver(() => {
          const confirm = [
            ...panel.querySelectorAll<HTMLButtonElement>("button"),
          ].find((b) => b.textContent?.trim() === "Link artist")
          const review = panel.querySelector("section[aria-labelledby]")
          if (!confirm || !review) return
          observer.disconnect()
          resolve({
            busy: review.getAttribute("aria-busy") === "true",
            disabled: confirm.disabled,
          })
        })
        observer.observe(panel, { childList: true, subtree: true })
        button.click()
      })
  )
  expect(arrival).toEqual({ busy: true, disabled: true })
  await expect(link).toBeEnabled()

  await dialog.getByRole("button", { name: "Cancel" }).click()
  await expect(dialog).toHaveCount(0)
  await page.reload()
  await expect(
    page.getByRole("button", { name: "Match on TIDAL" })
  ).toBeVisible()
})

test("a one-letter search finds artists once the prefill is replaced", async ({
  page,
}) => {
  await seed(page)
  await openArtist(page, "Marigold Choir")
  await page.getByRole("button", { name: "Match on TIDAL" }).click()
  const dialog = matchDialog(page, "Marigold Choir")
  const box = dialog.getByRole("searchbox", { name: "Search TIDAL artists" })
  await expect(
    matchResult(page, "Marigold Choir", "Marigold Choir")
  ).toBeEnabled()
  await box.fill("")
  await expect(
    dialog.getByText("Type the artist's name to search TIDAL.")
  ).toBeVisible()
  await box.fill("R")
  await expect(
    dialog.getByRole("button", { name: /^Review .+, TIDAL ID \d+$/ }).first()
  ).toBeEnabled()
  await expect(dialog.getByText(/at least two letters/)).toHaveCount(0)
})

test("linked elsewhere meanwhile: shows the detail and only offers Close", async ({
  page,
}) => {
  await seed(page)
  await openArtist(page, "Marigold Choir")
  await page.getByRole("button", { name: "Match on TIDAL" }).click()
  const dialog = matchDialog(page, "Marigold Choir")
  const result = matchResult(page, "Marigold Choir", "Marigold Choir")
  await expect(result).toBeEnabled()
  // Another admin links Marigold Choir to Radiohead's TIDAL profile while
  // this dialog is open.
  await page.evaluate(() => {
    const key = "musicbuddy.demo-library"
    const state = JSON.parse(sessionStorage.getItem(key)!) as {
      artists: { name: string; tidal_id: string | null }[]
    }
    const radiohead = state.artists.find((a) => a.name === "Radiohead")!
    state.artists.find((a) => a.name === "Marigold Choir")!.tidal_id =
      radiohead.tidal_id
    sessionStorage.setItem(key, JSON.stringify(state))
  })
  await result.click()
  await dialog.getByRole("button", { name: "Link artist" }).click()
  const alert = dialog
    .getByRole("alert")
    .filter({ hasText: "Couldn't link Marigold Choir" })
  await expect(alert).toContainText(
    "This library artist is already linked to a different TIDAL artist."
  )
  await expect(alert).not.toContainText(/choose another/i)
  await expect(
    dialog.getByRole("button", { name: "Link artist" })
  ).toBeDisabled()
  await expect(
    dialog.getByRole("button", { name: "Back to results" })
  ).toBeDisabled()
  await dialog
    .locator("[data-slot=dialog-footer]")
    .getByRole("button", { name: "Close", exact: true })
    .click()
  await expect(dialog).toHaveCount(0)
  // The page shows the link that won.
  await expect(
    page.getByRole("button", { name: "Match on TIDAL" })
  ).toHaveCount(0)
})

test("without the download account the match points to Settings", async ({
  page,
}) => {
  await seed(page)
  await openArtist(page, "Marigold Choir")
  await patchState(page, { download: false })
  await page.reload()
  await page.getByRole("button", { name: "Match on TIDAL" }).click()
  const dialog = matchDialog(page, "Marigold Choir")
  await expect(dialog.getByText("TIDAL isn't linked yet")).toBeVisible()
  await dialog.getByRole("link", { name: "Open Settings" }).click()
  await expect(page).toHaveURL(/\/settings/)
})

test("members keep Find on TIDAL and get no match controls", async ({
  page,
}) => {
  await seed(page, "dark", 2)
  await openArtist(page, "Marigold Choir")
  await expect(
    page.getByRole("button", { name: "Match on TIDAL" })
  ).toHaveCount(0)
  await expect(page.getByText(/an admin can match/i)).toBeVisible()
  await page.getByRole("button", { name: "Find on TIDAL" }).click()
  const dialog = page.getByRole("dialog", { name: "Search TIDAL" })
  await expect(
    dialog.getByRole("searchbox", { name: "Search TIDAL" })
  ).toHaveValue("Marigold Choir")
  await page.keyboard.press("Escape")

  await page.goto("/library")
  await page
    .getByRole("searchbox", { name: "Filter library" })
    .fill("Marigold Choir")
  const panel = page.getByRole("tabpanel", { name: "Artists" })
  await expect(
    panel.getByRole("link", { name: /^Marigold Choir/ })
  ).toBeVisible()
  await expect(panel.getByRole("button", { name: /^Match / })).toHaveCount(0)
})

for (const theme of ["light", "dark"] as const) {
  test(`${theme}: on a phone the match stays compact and its CTA visible`, async ({
    page,
  }, info) => {
    await page.setViewportSize({ width: 375, height: 667 })
    await seed(page, theme)
    await page.goto("/library")
    await page
      .getByRole("searchbox", { name: "Filter library" })
      .fill("Marigold Choir")
    const panel = page.getByRole("tabpanel", { name: "Artists" })
    const trigger = panel.getByRole("button", {
      name: "Match Marigold Choir on TIDAL",
    })
    await expect(trigger).toBeVisible()
    await expect(
      panel.getByRole("link", { name: /^Marigold Choir/ })
    ).toBeVisible()
    await noHorizontalOverflow(page)
    await page.screenshot({ path: info.outputPath("match-row-mobile.png") })
    await trigger.click()
    const dialog = matchDialog(page, "Marigold Choir")
    await matchResult(page, "Marigold Choir", "Marigold Choir").click()
    await expect(
      dialog.getByRole("button", { name: "Link artist" })
    ).toBeInViewport()
    await expect(
      dialog.getByRole("button", { name: "Back to results" })
    ).toBeInViewport()
    await noHorizontalOverflow(page)
    await page.screenshot({ path: info.outputPath("match-review-mobile.png") })
  })
}

test("without the download account TIDAL sections hide quietly", async ({
  page,
}) => {
  await seed(page)
  await openArtist(page, "Radiohead")
  await expect(section(page, "Popular on TIDAL")).toBeVisible()
  await patchState(page, { download: false })
  await page.reload()
  await expect(heading(page, "Radiohead")).toBeVisible()
  await expect(
    page.getByText(/Link the shared TIDAL download account in/)
  ).toBeVisible()
  await expect(section(page, "In your library")).toBeVisible()
  await expect(section(page, "Popular on TIDAL")).toHaveCount(0)
  await expect(section(page, "Discography on TIDAL")).toHaveCount(0)
})

test("members see no Settings hint", async ({ page }) => {
  await seed(page, "dark", 2)
  await openArtist(page, "Radiohead")
  await patchState(page, { download: false })
  await page.reload()
  await expect(section(page, "In your library")).toBeVisible()
  await expect(
    page.getByText(/Link the shared TIDAL download account/)
  ).toHaveCount(0)
})

test("a TIDAL rate limit shows an inline retry", async ({ page }) => {
  await seed(page)
  await openArtist(page, "Radiohead")
  await patchState(page, { tidalBlocked: true })
  await page.reload()
  await expect(page.getByText("Couldn't load TIDAL details")).toBeVisible()
  await expect(page.getByText(/TIDAL is rate limiting/)).toBeVisible()
  // The library sections don't wait for TIDAL.
  await expect(section(page, "In your library")).toBeVisible()

  await patchState(page, { tidalBlocked: false })
  await page.getByRole("button", { name: "Try again" }).click()
  await expect(section(page, "Popular on TIDAL")).toBeVisible()
})

test("an unknown artist shows a friendly not found", async ({ page }) => {
  await seed(page)
  for (const path of ["/library/artists/999999", "/library/artists/nope"]) {
    await page.goto(path)
    await expect(heading(page, "Artist not found")).toBeVisible()
  }
  await page.getByRole("link", { name: "Browse artists" }).click()
  await expect(page).toHaveURL(/\/library\?tab=artists$/)
})

for (const theme of ["light", "dark"] as const) {
  test(`${theme}: artists tab and artist page render without overflow`, async ({
    page,
  }, info) => {
    await seed(page, theme)
    await page.goto("/library")
    await expect(page.locator("html")).toHaveClass(new RegExp(theme))
    await expect(
      page.getByRole("tabpanel", { name: "Artists" }).getByRole("listitem")
    ).toHaveCount(64)
    await noHorizontalOverflow(page)
    await page.screenshot({ path: info.outputPath("artists-tab.png") })
    await openArtist(page, "Tame Impala")
    const discography = section(page, "Discography on TIDAL")
    await discography.scrollIntoViewIfNeeded()
    await expect(
      discography.getByRole("button", { name: "Download Innerspeaker" })
    ).toBeVisible()
    await noHorizontalOverflow(page)
    await page.screenshot({
      path: info.outputPath("artist-page.png"),
      fullPage: true,
    })
  })
}

test("albums outside the library snapshot still open their dialog", async ({
  page,
}) => {
  await seed(page)
  await page.goto("/library")
  await expect(heading(page, "Library")).toBeVisible()
  // 120 albums that sort before Tame Impala push Currents off the first
  // library page, which is all the album dialog knows on its own.
  await page.evaluate(() => {
    const key = "musicbuddy.demo-library"
    const state = JSON.parse(sessionStorage.getItem(key)!) as {
      nextId: number
      artists: { id: number; name: string }[]
      albums: Record<string, unknown>[]
    }
    const amber = state.artists.find((a) => a.name === "Amber Static")!
    for (let i = 0; i < 120; i++) {
      state.albums.push({
        id: state.nextId++,
        title: `Tape ${i + 1}`,
        artist: amber.name,
        artist_id: amber.id,
        tidal_id: null,
        cover: null,
        date: "2001-01-01",
        kind: "ALBUM",
        status: "present",
        tracks: 8,
        quality: "LOSSLESS",
      })
    }
    sessionStorage.setItem(key, JSON.stringify(state))
  })
  await openArtist(page, "Tame Impala")
  await section(page, "In your library")
    .getByRole("button", { name: /Currents/ })
    .click()
  await expect(page.getByRole("dialog", { name: "Currents" })).toBeVisible()
})

/** Edits one artist's albums or policy in the simulated library. */
async function editArtist(
  page: Page,
  name: string,
  edit: {
    policy?: string
    monitored?: boolean
    status?: [title: string, status: string]
  }
) {
  await page.evaluate(
    ([n, e]) => {
      const key = "musicbuddy.demo-library"
      const state = JSON.parse(sessionStorage.getItem(key)!) as {
        artists: {
          id: number
          name: string
          policy: string | null
          monitored: boolean
        }[]
        albums: { artist_id: number; title: string; status: string }[]
      }
      const artist = state.artists.find((a) => a.name === n)!
      if (e.policy) artist.policy = e.policy
      if (e.monitored !== undefined) artist.monitored = e.monitored
      if (e.status) {
        const [title, status] = e.status
        state.albums.find(
          (a) => a.artist_id === artist.id && a.title === title
        )!.status = status
      }
      sessionStorage.setItem(key, JSON.stringify(state))
    },
    [name, edit] as const
  )
}

async function openResync(page: Page, name: string) {
  await page.getByRole("button", { name: `More actions for ${name}` }).click()
  await page.getByRole("menuitem", { name: /Re-sync from TIDAL/ }).click()
  const dialog = page.getByRole("alertdialog", {
    name: `Re-sync ${name} from TIDAL?`,
  })
  await expect(dialog).toBeVisible()
  return dialog
}

for (const theme of ["light", "dark"] as const) {
  test(`${theme}: an admin previews a re-sync, cancels, then confirms`, async ({
    page,
  }, info) => {
    await seed(page, theme)
    await openArtist(page, "Tame Impala")
    const owned = section(page, "In your library")
    await expect(owned.getByText("Currents")).toBeVisible()

    const dialog = await openResync(page, "Tame Impala")
    await expect(
      dialog.getByText(/^1 album · 1[0-9] tracks · [\d.]+ MB$/)
    ).toBeVisible()
    await expect(
      dialog.getByRole("list", { name: "Album folders" }).getByRole("listitem")
    ).toHaveText(["Tame Impala/Currents (2015)"])
    await expect(dialog.getByText(/for 14 days, then/)).toBeVisible()
    // What downloads comes from the server's TIDAL check, grouped by kind.
    await expect(
      dialog.getByText(/^4 albums, following the “All releases” policy\.$/)
    ).toBeVisible()
    const releases = dialog.getByRole("region", {
      name: "Releases to download",
    })
    await expect(releases.getByRole("heading", { level: 4 })).toHaveText([
      "4 albums",
    ])
    await expect(releases.getByRole("listitem")).toHaveText([
      "Innerspeaker · 2010",
      "Lonerism · 2012",
      "Currents · 2015",
      "The Slow Rush · 2020",
    ])
    await expect(dialog.getByText(/won't come back/)).toHaveCount(0)
    await expect(dialog.getByText(/Listening history is kept/)).toBeVisible()
    // Already monitored: no note about starting to.
    await expect(dialog.getByText(/also starts monitoring/)).toHaveCount(0)
    await noHorizontalOverflow(page)
    await page.screenshot({ path: info.outputPath("resync-dialog.png") })

    // Cancel changes nothing and hands focus back to the menu button.
    await dialog.getByRole("button", { name: "Cancel" }).click()
    await expect(dialog).toHaveCount(0)
    await expect(
      page.getByRole("button", { name: "More actions for Tame Impala" })
    ).toBeFocused()
    await expect(owned.getByText("Currents")).toBeVisible()

    const again = await openResync(page, "Tame Impala")
    await again.getByRole("button", { name: "Re-sync 1 album" }).click()
    await expect(again).toHaveCount(0)
    await expect(page.getByText("Re-sync started")).toBeVisible()
    // Currents left the library and is wanted again.
    await expect(owned.getByText("Currents")).toHaveCount(0)
    await expect(
      section(page, "Missing from library").getByText("Currents")
    ).toBeVisible()
    await page.getByRole("button", { name: "View jobs" }).click()
    await expect(page).toHaveURL(/\/jobs/)
    await expect(
      page.getByText("Re-sync Tame Impala from TIDAL").first()
    ).toBeVisible()
  })
}

test("re-syncing an unmonitored artist says it starts monitoring", async ({
  page,
}) => {
  await seed(page)
  await page.goto("/library")
  await expect(heading(page, "Library")).toBeVisible()
  await editArtist(page, "Tame Impala", { monitored: false })
  await openArtist(page, "Tame Impala")
  await expect(
    page.getByRole("button", { name: "Monitor Tame Impala" })
  ).toBeVisible()
  const dialog = await openResync(page, "Tame Impala")
  await expect(
    dialog.getByText(
      "This also starts monitoring Tame Impala, so new releases download automatically."
    )
  ).toBeVisible()
  await dialog.getByRole("button", { name: "Re-sync 1 album" }).click()
  await expect(dialog).toHaveCount(0)
  await expect(
    page.getByRole("button", { name: "Monitoring settings for Tame Impala" })
  ).toBeVisible()
})

test("blockers are listed and keep Confirm disabled", async ({ page }) => {
  await seed(page)
  await openArtist(page, "Tame Impala")
  await editArtist(page, "Tame Impala", { status: ["Lonerism", "downloading"] })
  const dialog = await openResync(page, "Tame Impala")
  const alert = dialog.getByRole("alert").filter({
    hasText: "This can't run right now",
  })
  await expect(alert.getByRole("listitem")).toHaveText([
    /A download for Tame Impala is still in progress/,
  ])
  await expect(
    dialog.getByRole("button", { name: "Re-sync 1 album" })
  ).toBeDisabled()
})

test("future-only monitoring warns and offers the policy first", async ({
  page,
}, info) => {
  await seed(page, "light")
  await openArtist(page, "Tame Impala")
  await editArtist(page, "Tame Impala", { policy: "future" })
  const dialog = await openResync(page, "Tame Impala")
  // The server's lists: nothing downloads, and Currents is gone for good.
  const gone = dialog.getByRole("alert").filter({
    hasText: "1 album won't come back",
  })
  await expect(gone).toContainText(
    "These albums aren't on TIDAL under the current policy and won't come back:"
  )
  await expect(
    gone.getByRole("list", { name: "Albums that won't come back" })
  ).toHaveText("Currents")
  await expect(
    dialog.getByText(/^Nothing, following the “Future releases only” policy\.$/)
  ).toBeVisible()
  await expect(
    dialog.getByRole("region", { name: "Releases to download" })
  ).toHaveCount(0)
  await expect(
    dialog.getByText(/only releases that came out after monitoring started/)
  ).toBeVisible()
  await page.screenshot({ path: info.outputPath("resync-future.png") })
  await dialog.getByRole("button", { name: "Change monitoring" }).click()
  await expect(dialog).toHaveCount(0)
  await expect(
    page.getByRole("dialog", { name: "Monitoring Tame Impala" })
  ).toBeVisible()
})

for (const theme of ["light", "dark"] as const) {
  test(`${theme}: a folder with other files in it blocks the re-sync`, async ({
    page,
  }, info) => {
    await seed(page, theme)
    await openArtist(page, "Caribou")
    const dialog = await openResync(page, "Caribou")
    const alert = dialog.getByRole("alert").filter({
      hasText: "This can't run right now",
    })
    await expect(alert.getByRole("listitem")).toHaveText([
      /^Caribou\/Suddenly \(2020\) also holds files .*liner-notes\.pdf/,
    ])
    await expect(
      dialog.getByRole("button", { name: /^Re-sync \d+ albums?$/ })
    ).toBeDisabled()
    await noHorizontalOverflow(page)
    await page.screenshot({ path: info.outputPath("resync-blocked.png") })
  })

  test(`${theme}: a busy TIDAL shows Try again, which recovers`, async ({
    page,
  }, info) => {
    await seed(page, theme)
    await openArtist(page, "Tame Impala")
    await patchState(page, { tidalBlocked: true })
    const dialog = await openResync(page, "Tame Impala")
    await expect(
      dialog.getByText(
        /^TIDAL is busy right now\. Try again in about \d+ (minutes?|hours?)\.$/
      )
    ).toBeVisible()
    const confirm = dialog.getByRole("button", { name: /^Re-sync/ })
    await expect(confirm).toBeDisabled()
    await page.screenshot({ path: info.outputPath("resync-busy.png") })
    await patchState(page, { tidalBlocked: false })
    await dialog.getByRole("button", { name: "Try again" }).click()
    await expect(
      dialog.getByRole("region", { name: "Releases to download" })
    ).toBeVisible()
    await expect(dialog.getByText(/TIDAL is busy/)).toHaveCount(0)
    await expect(
      dialog.getByRole("button", { name: "Re-sync 1 album" })
    ).toBeEnabled()
  })
}

test("the preview says it's checking TIDAL while it loads", async ({
  page,
}) => {
  await seed(page)
  await openArtist(page, "Tame Impala")
  // The demo answers the preview slowly, as a server asking TIDAL would.
  await page
    .getByRole("button", { name: "More actions for Tame Impala" })
    .click()
  await page.getByRole("menuitem", { name: /Re-sync from TIDAL/ }).click()
  await expect(
    page.getByText("Checking TIDAL for what would download again…")
  ).toBeVisible()
})

test("a long folder list scrolls and says how many more", async ({ page }) => {
  await seed(page)
  await openArtist(page, "Tame Impala")
  await page.evaluate(() => {
    const key = "musicbuddy.demo-library"
    const state = JSON.parse(sessionStorage.getItem(key)!) as {
      nextId: number
      artists: { id: number; name: string }[]
      albums: Record<string, unknown>[]
    }
    const artist = state.artists.find((a) => a.name === "Tame Impala")!
    for (let i = 0; i < 55; i++) {
      state.albums.push({
        id: state.nextId++,
        title: `Live at a very long venue name number ${i} in a far city`,
        artist: artist.name,
        artist_id: artist.id,
        tidal_id: null,
        cover: null,
        date: "2001-01-01",
        kind: "LIVE",
        status: "present",
        tracks: 9,
        quality: "LOSSLESS",
      })
    }
    sessionStorage.setItem(key, JSON.stringify(state))
  })
  const dialog = await openResync(page, "Tame Impala")
  const folders = dialog.getByRole("list", { name: "Album folders" })
  await expect(folders.getByRole("listitem")).toHaveCount(50)
  await expect(dialog.getByText("and 6 more folders")).toBeVisible()
  const box = await folders.evaluate((el) => ({
    scroll: el.scrollHeight > el.clientHeight,
    wide: el.scrollWidth > el.clientWidth,
  }))
  expect(box).toEqual({ scroll: true, wide: false })
  await noHorizontalOverflow(page)
})

test("members don't see Re-sync", async ({ page }) => {
  await seed(page, "dark", 2)
  await openArtist(page, "Tame Impala")
  await expect(
    page.getByRole("button", { name: /More actions for/ })
  ).toHaveCount(0)
  await expect(page.getByText(/Re-sync/)).toHaveCount(0)
})
