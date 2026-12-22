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

test("an artist without a TIDAL match offers Find on TIDAL", async ({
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
  await page.getByRole("button", { name: "Find on TIDAL" }).click()
  const dialog = page.getByRole("dialog", { name: "Search TIDAL" })
  await expect(
    dialog.getByRole("searchbox", { name: "Search TIDAL" })
  ).toHaveValue("Marigold Choir")
})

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
