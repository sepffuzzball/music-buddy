import { expect, test as base, type Page } from "@playwright/test"

// META-03 / LIB-05: Library > Review for admins. Tag differences apply or
// dismiss one at a time or in bulk; duplicates keep one copy after a
// confirm. Members never see either. Both themes; the playwright projects
// cover desktop and phone.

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

const section = (page: Page, name: string) =>
  page.getByRole("region", { name, exact: true })

for (const theme of ["light", "dark"] as const) {
  test.describe(`${theme} theme`, () => {
    test("admin applies, dismisses and bulk-applies tag differences", async ({
      page,
    }) => {
      await seed(page, theme)
      await page.goto("/library?tab=review")
      // 3 import matches + 9 tag differences + 3 duplicate groups.
      await expect(page.getByRole("tab", { name: /Review/ })).toContainText(
        "15"
      )
      const drift = section(page, "Tag differences")
      // Rows are named; the ID lists inside them aren't.
      const rows = drift.locator("li[aria-label]")
      const item = (name: string) => drift.getByRole("listitem", { name })
      await expect(rows).toHaveCount(9)
      await expect(drift.getByText("Proposed by MusicBrainz")).toHaveCount(5)
      await expect(
        drift.getByText("Cover Art Archive", { exact: true })
      ).toBeVisible()

      // Every value shape is drawn as such (never [object Object]).
      await expect(drift).not.toContainText("[object Object]")
      const position = item("Track position: Eventually")
      await expect(position).toContainText("Disc 1, track 4")
      await expect(position).toContainText("Disc 1, track 5")
      const ids = item("Identifiers: Nikes")
      await expect(ids).toContainText("MusicBrainz recording")
      await expect(ids).toContainText("ISRCNot set")
      await expect(ids).toContainText("ZZ0000000001")
      await expect(item("Explicit: Who Dat Boy")).toContainText(/No.*Yes/)
      await expect(item("Year: Frank Ocean · Blonde")).toContainText(
        /2017.*2016/
      )
      const art = item("Cover art: Tame Impala · Currents")
      await expect(art).toContainText("No artwork")
      await expect(
        art.getByRole("img", { name: "Proposed artwork" })
      ).toBeVisible()

      // Informational: no Apply, no selection, Dismiss only.
      const info = item("TIDAL availability: Radiohead · In Rainbows")
      await expect(info).toContainText("For information")
      await expect(info).toContainText(/Available.*Not available/)
      await expect(info.getByRole("button", { name: /^Apply/ })).toHaveCount(0)
      await expect(info.getByRole("checkbox")).toHaveCount(0)
      await checkLayout(page, theme)

      // The artwork fetch fails once: shown in the row, which stays.
      await art.getByRole("button", { name: /^Apply/ }).click()
      await expect(art.getByRole("alert")).toHaveText(
        "Couldn't fetch the artwork. Try again later."
      )
      await expect(art).toBeVisible()
      await expect(page.locator("[data-sonner-toast]")).toHaveCount(0)
      await checkLayout(page, theme)
      await art.getByRole("button", { name: /^Apply/ }).click()
      await expect(toast(page, "Updated cover art")).toBeVisible()
      await expect(art).toBeHidden()

      const date = item("Release date: Radiohead · In Rainbows")
      await expect(date).toContainText("2008-01-01")
      await expect(date).toContainText("2007-10-10")
      await date.getByRole("button", { name: /^Apply/ }).click()
      await expect(toast(page, "Updated release date")).toBeVisible()
      await expect(date).toBeHidden()

      await drift
        .getByRole("button", { name: "Dismiss title on Let It Happen" })
        .click()
      await expect(toast(page, "Dismissed title")).toBeVisible()
      await expect(rows).toHaveCount(6)
      await expect(page.getByRole("tab", { name: /Review/ })).toContainText(
        "12"
      )

      // Bulk: Select all takes the 5 actionable rows, not the informational.
      const apply = drift.getByRole("button", { name: /Apply selected/ })
      await expect(apply).toBeDisabled()
      await drift.getByText("Select all").click()
      await expect(apply).toHaveText(/\(5\)/)
      await apply.click()
      await expect(toast(page, "Applied 5 tag changes")).toBeVisible()
      await expect(rows).toHaveCount(1)
      await expect(info).toBeVisible()
      await info
        .getByRole("button", {
          name: "Dismiss tidal availability on In Rainbows",
        })
        .click()
      await expect(drift.getByText("Tags match their sources")).toBeVisible()
      await checkLayout(page, theme)

      // Saved in the simulated library.
      await page.reload()
      await expect(
        section(page, "Tag differences").getByText("Tags match their sources")
      ).toBeVisible()
      // The import matches are still there, untouched.
      await expect(
        section(page, "Import matches").getByRole("listitem")
      ).toHaveCount(3)
    })

    test("admin keeps one duplicate copy after confirming", async ({
      page,
    }) => {
      await seed(page, theme)
      await page.goto("/library?tab=review")
      const dupes = section(page, "Duplicates")
      const nude = dupes.getByRole("listitem", { name: "Nude" })
      await expect(nude.getByRole("radio")).toHaveCount(2)
      // The recommended (24-bit) copy is preselected.
      const album = nude.getByRole("radio", { name: /^In Rainbows/ })
      await expect(album).toBeChecked()
      await expect(nude.getByText("Recommended")).toBeVisible()
      await expect(nude.getByText("FLAC · 24-bit · 96 kHz")).toBeVisible()

      // Pick the single instead, then back out of the confirm.
      await nude.getByText("Nude (Single)").click()
      await expect(
        nude.getByRole("radio", { name: /^Nude \(Single\)/ })
      ).toBeChecked()
      await nude.getByRole("button", { name: /Keep the selected copy/ }).click()
      let confirm = page.getByRole("alertdialog")
      await expect(confirm).toContainText("Keep the Nude (Single) copy?")
      await expect(confirm).toContainText(/recycle folder for 14 days/)
      await expect(confirm).toContainText("In Rainbows")
      await confirm.getByRole("button", { name: "Cancel" }).click()
      await expect(confirm).toBeHidden()
      await expect(nude).toBeVisible()

      // Keep the recommended copy for real.
      await album.click()
      await nude.getByRole("button", { name: /Keep the selected copy/ }).click()
      confirm = page.getByRole("alertdialog")
      await expect(confirm).toContainText("Keep the In Rainbows copy?")
      await checkLayout(page, theme)
      await confirm.getByRole("button", { name: "Keep this copy" }).click()
      await expect(toast(page, "Kept one copy of Nude")).toBeVisible()
      await expect(nude).toBeHidden()

      // Three copies, one whose file is gone: it can't be picked, and the
      // best copy still on disk is the recommended one.
      const tlikb = dupes.getByRole("listitem", {
        name: "The Less I Know the Better",
      })
      await expect(tlikb.getByRole("radio")).toHaveCount(3)
      const gone = tlikb.getByRole("radio", { name: /Collector's Edition/ })
      await expect(gone).toBeDisabled()
      await expect(gone).toHaveAccessibleName(/File missing/)
      await expect(
        tlikb.getByRole("radio", { name: /^Currents Recommended/ })
      ).toBeChecked()
      await expect(tlikb.getByText("Lossy")).toBeVisible()
      await checkLayout(page, theme)
      await tlikb.getByRole("button", { name: /^Dismiss duplicates/ }).click()
      await expect(tlikb).toBeHidden()

      // Maybe different recordings: a note, no recommendation, no pick.
      const heat = dupes.getByRole("listitem", { name: "Heat Waves" })
      await expect(
        heat.getByText(
          "These may be different recordings. Check before keeping one."
        )
      ).toBeVisible()
      await expect(heat.getByText("Recommended")).toHaveCount(0)
      for (const radio of await heat.getByRole("radio").all()) {
        await expect(radio).not.toBeChecked()
      }
      const keep = heat.getByRole("button", { name: /Keep the selected copy/ })
      await expect(keep).toBeDisabled()
      await checkLayout(page, theme)
      await heat.getByRole("radio", { name: /^Dreamland/ }).click()
      await expect(keep).toBeEnabled()
      await keep.click()
      confirm = page.getByRole("alertdialog")
      await expect(confirm).toContainText("Keep the Dreamland copy?")
      await confirm.getByRole("button", { name: "Keep this copy" }).click()
      await expect(toast(page, "Kept one copy of Heat Waves")).toBeVisible()
      await expect(dupes.getByText("No duplicates")).toBeVisible()
      await checkLayout(page, theme)
    })

    test("a member doesn't see tag or duplicate review", async ({ page }) => {
      await seed(page, theme, 2)
      await page.goto("/library?tab=review")
      await expect(page.getByRole("tabpanel")).toContainText("Kids")
      await expect(page.getByText("An admin confirms the match.")).toHaveCount(
        3
      )
      await expect(page.getByText("Tag differences")).toHaveCount(0)
      await expect(page.getByText("Duplicates", { exact: true })).toHaveCount(0)
      // The tab badge counts only what the member can see.
      await expect(page.getByRole("tab", { name: /Review/ })).toContainText("3")
      await checkLayout(page, theme)
    })
  })
}
