import { readFileSync } from "node:fs"
import { resolve } from "node:path"
import { expect, test as base, type Page } from "@playwright/test"

// UI-03 / QA-03: every preset paints Home, Discover and Library without
// console errors, with its class and variables on <html>; the picker
// switches themes from the keyboard and the choice survives a reload.

const PRESETS = [
  ["tokyo-night", "dark", "Tokyo Night Night"],
  ["tokyo-night-storm", "dark", "Tokyo Night Storm"],
  ["tokyo-night-day", "light", "Tokyo Night Day"],
  ["catppuccin-latte", "light", "Catppuccin Latte"],
  ["catppuccin-frappe", "dark", "Catppuccin Frappé"],
  ["catppuccin-macchiato", "dark", "Catppuccin Macchiato"],
  ["catppuccin-mocha", "dark", "Catppuccin Mocha"],
] as const

/** A token's value as written in the preset's CSS file. */
function cssVar(preset: string, name: string) {
  const css = readFileSync(
    resolve(import.meta.dirname, `../src/styles/themes/${preset}.css`),
    "utf8"
  )
  const m = new RegExp(`--${name}:\\s*([^;]+);`).exec(css)
  if (!m) throw new Error(`--${name} missing in ${preset}.css`)
  return m[1]!.trim().toLowerCase()
}

const hexToRgb = (hex: string) => {
  const n = parseInt(hex.slice(1), 16)
  return `rgb(${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255})`
}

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

async function seed(page: Page, theme: string) {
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

const heading = (page: Page, name: string) =>
  page.getByRole("heading", { level: 1, name, exact: true })

async function expectPreset(page: Page, preset: string, mode: string) {
  const html = page.locator("html")
  await expect(html).toContainClass(mode)
  await expect(html).toContainClass(`theme-${preset}`)
  const applied = await page.evaluate((m) => {
    const root = getComputedStyle(document.documentElement)
    return {
      background: root.getPropertyValue("--background").trim().toLowerCase(),
      primary: root.getPropertyValue("--primary").trim().toLowerCase(),
      scheme: root.colorScheme,
      body: getComputedStyle(document.body).backgroundColor,
      other: [...document.documentElement.classList].filter(
        (c) => c === (m === "dark" ? "light" : "dark")
      ),
    }
  }, mode)
  expect(applied.background).toBe(cssVar(preset, "background"))
  expect(applied.primary).toBe(cssVar(preset, "primary"))
  expect(applied.scheme).toBe(mode)
  expect(applied.body).toBe(hexToRgb(cssVar(preset, "background")))
  expect(applied.other).toEqual([])
}

async function noOverflow(page: Page) {
  const overflow = await page.evaluate(
    () =>
      document.documentElement.scrollWidth -
      document.documentElement.clientWidth
  )
  expect(overflow).toBeLessThanOrEqual(1)
}

test.describe("theme sweep", () => {
  test.skip(({ isMobile }) => isMobile, "desktop sweep (UI-03)")
  for (const [preset, mode] of PRESETS) {
    test(`${preset} paints Home, Discover and Library`, async ({ page }) => {
      await seed(page, preset)
      for (const [path, title] of [
        ["/", "Home"],
        ["/discover", "Discover"],
        ["/library", "Library"],
      ] as const) {
        await page.goto(path)
        await expect(heading(page, title)).toBeVisible()
        await expectPreset(page, preset, mode)
        await noOverflow(page)
      }
    })
  }
})

test("picker switches presets by keyboard and the choice is saved", async ({
  page,
}) => {
  await seed(page, "dark")
  await page.goto("/settings")
  const picker = page.getByRole("radiogroup", { name: "Theme" })
  await expect(picker.getByRole("radio")).toHaveCount(10)
  for (const group of ["MusicBuddy", "Tokyo Night", "Catppuccin"]) {
    await expect(picker.getByRole("group", { name: group })).toBeVisible()
  }
  await expect(
    picker.getByRole("group", { name: "Catppuccin" }).getByRole("radio")
  ).toHaveCount(4)

  // Arrow keys move through the whole group; Space selects.
  const dark = picker.getByRole("radio", { name: "Dark", exact: true })
  await expect(dark).toBeChecked()
  await dark.focus()
  await page.keyboard.press("ArrowRight")
  const night = picker.getByRole("radio", { name: "Tokyo Night Night" })
  await expect(night).toBeFocused()
  await page.keyboard.press("Space")
  await expect(night).toBeChecked()
  await expectPreset(page, "tokyo-night", "dark")

  await picker.getByRole("radio", { name: "Catppuccin Latte" }).click()
  await expectPreset(page, "catppuccin-latte", "light")
  await noOverflow(page)

  // Saved for the user: a reload (and the pre-paint script) keeps it.
  await page.reload()
  await expect(heading(page, "Settings")).toBeVisible()
  await expectPreset(page, "catppuccin-latte", "light")
  await expect(
    page.getByRole("radio", { name: "Catppuccin Latte" })
  ).toBeChecked()
  const saved = await page.evaluate(() => ({
    local: localStorage.getItem("musicbuddy.theme"),
    server: JSON.parse(sessionStorage.getItem("musicbuddy.fake-state") ?? "{}")
      .themes?.["1"],
  }))
  expect(saved).toEqual({
    local: "catppuccin-latte",
    server: "catppuccin-latte",
  })

  // Back to plain light: the preset class goes away.
  await page.getByRole("radio", { name: "Light", exact: true }).click()
  await expect(page.locator("html")).toHaveClass("light")
})

test("header menu lists every preset, grouped", async ({ page }) => {
  await seed(page, "light")
  await page.goto("/")
  await page.getByRole("button", { name: /^Theme:/ }).click()
  const menu = page.getByRole("menu")
  await expect(menu.getByRole("menuitemradio")).toHaveCount(10)
  await menu.getByRole("menuitemradio", { name: "Tokyo Night Storm" }).click()
  await expectPreset(page, "tokyo-night-storm", "dark")
  await expect(
    page.getByRole("button", { name: "Theme: Tokyo Night Storm" })
  ).toBeVisible()
})

test("System still follows the OS with presets around", async ({ page }) => {
  await seed(page, "catppuccin-mocha")
  await page.emulateMedia({ colorScheme: "light" })
  await page.goto("/profile")
  await expectPreset(page, "catppuccin-mocha", "dark")
  await page.getByRole("radio", { name: "System" }).click()
  await expect(page.locator("html")).toHaveClass("light")
  await page.emulateMedia({ colorScheme: "dark" })
  await expect(page.locator("html")).toHaveClass("dark")
  await noOverflow(page)
})
