import { readdirSync, readFileSync } from "node:fs"
import { resolve } from "node:path"
import { describe, expect, it } from "vitest"

import {
  composite,
  contrastRatio,
  CONTRAST_PAIRS,
  hasAlpha,
  parseColor,
  parseThemeVariables,
  resolveSurface,
  surfaceLabel,
} from "@/lib/contrast"
import {
  DEFAULT_THEME,
  isThemePreference,
  parseStoredTheme,
  resolveTheme,
  themeClasses,
  themeLabel,
  THEME_OPTIONS,
  THEME_PRESETS,
} from "@/lib/theme"

const SRC = resolve(import.meta.dirname)
const THEMES_DIR = resolve(SRC, "styles/themes")
const read = (path: string) => readFileSync(path, "utf8")

describe("theme preferences (UI-02, UI-04)", () => {
  it("defaults to dark when nothing valid is stored", () => {
    expect(DEFAULT_THEME).toBe("dark")
    expect(parseStoredTheme(null)).toBe("dark")
    expect(parseStoredTheme("solarized")).toBe("dark")
  })

  it("keeps valid stored values", () => {
    expect(parseStoredTheme("light")).toBe("light")
    expect(parseStoredTheme("system")).toBe("system")
    expect(parseStoredTheme("catppuccin-mocha")).toBe("catppuccin-mocha")
  })

  it("resolves system against the OS preference", () => {
    expect(resolveTheme("system", true)).toEqual({ mode: "dark", preset: null })
    expect(resolveTheme("system", false)).toEqual({
      mode: "light",
      preset: null,
    })
    expect(resolveTheme("light", true).mode).toBe("light")
    expect(resolveTheme("dark", false).mode).toBe("dark")
  })

  it("resolves presets to their own mode whatever the OS says", () => {
    expect(resolveTheme("tokyo-night-day", true)).toEqual({
      mode: "light",
      preset: "tokyo-night-day",
    })
    expect(resolveTheme("catppuccin-frappe", false)).toEqual({
      mode: "dark",
      preset: "catppuccin-frappe",
    })
    expect(themeClasses({ mode: "dark", preset: "tokyo-night-storm" })).toEqual(
      ["dark", "theme-tokyo-night-storm"]
    )
    expect(themeClasses({ mode: "light", preset: null })).toEqual(["light"])
  })

  it("accepts exactly the values the server does", () => {
    expect(THEME_OPTIONS).toEqual([
      "system",
      "light",
      "dark",
      "tokyo-night",
      "tokyo-night-storm",
      "tokyo-night-day",
      "catppuccin-latte",
      "catppuccin-frappe",
      "catppuccin-macchiato",
      "catppuccin-mocha",
    ])
    expect(isThemePreference("dark")).toBe(true)
    expect(isThemePreference("tokyo-night")).toBe(true)
    expect(isThemePreference("tokyo")).toBe(false)
    expect(isThemePreference(3)).toBe(false)
    expect(themeLabel("system")).toBe("System")
    expect(themeLabel("catppuccin-frappe")).toBe("Catppuccin Frappé")
  })

  it("keeps the pre-paint script in step with the presets", () => {
    const html = read(resolve(SRC, "../index.html"))
    for (const preset of THEME_PRESETS) {
      expect(html).toContain(`"${preset.id}": "${preset.mode}"`)
    }
  })
})

/** Every token the app maps into Tailwind (index.css @theme inline). */
function usedTokens() {
  const css = read(resolve(SRC, "index.css"))
  return [...css.matchAll(/--color-[\w-]+:\s*var\(--([\w-]+)\)/g)].map(
    (m) => m[1]!
  )
}

const themeFiles = readdirSync(THEMES_DIR).filter((f) => f.endsWith(".css"))

describe("theme files (UI-03)", () => {
  it("has one file per preset, imported by index.css", () => {
    const index = read(resolve(SRC, "index.css"))
    for (const preset of THEME_PRESETS) {
      expect(themeFiles).toContain(`${preset.id}.css`)
      expect(index).toContain(`./styles/themes/${preset.id}.css`)
    }
  })

  it.each(THEME_PRESETS.map((p) => [p.id, p.mode] as const))(
    "%s is one block that sets every token and its mode",
    (id, mode) => {
      const css = read(resolve(THEMES_DIR, `${id}.css`))
      expect(css.match(/\{/g)).toHaveLength(1)
      expect(css).toMatch(new RegExp(`^\\.theme-${id} \\{`, "m"))
      const vars = parseThemeVariables(css)
      for (const token of usedTokens()) {
        expect(vars, `--${token}`).toHaveProperty(token)
        parseColor(vars[token]!.replace(/\s*\/\s*[\d.]+%?\s*\)$/, ")"))
      }
      expect(css).toContain(`color-scheme: ${mode};`)
    }
  )
})

describe("WCAG AA contrast for every theme (UI-06)", () => {
  const cases = themeFiles.flatMap((file) => {
    const css = read(resolve(THEMES_DIR, file))
    const mode = /color-scheme:\s*(light|dark)/.exec(css)?.[1]
    const vars = parseThemeVariables(css)
    return CONTRAST_PAIRS.filter((p) => !p.mode || p.mode === mode).map(
      (p) =>
        [
          file.replace(".css", ""),
          p.fg,
          surfaceLabel(p.bg),
          p.min,
          p,
          vars,
        ] as const
    )
  })

  it.each(cases)(
    "%s: %s on %s >= %d:1",
    (_theme, _fg, _bg, min, pair, vars) => {
      const a = vars[pair.fg]
      const b = resolveSurface(vars, pair.bg)
      expect(a, `--${pair.fg}`).toBeDefined()
      expect(b, surfaceLabel(pair.bg)).toBeDefined()
      expect(hasAlpha(a!) || hasAlpha(b!)).toBe(false)
      expect(contrastRatio(a!, b!)).toBeGreaterThanOrEqual(min)
    }
  )

  it("checks text tokens at 4.5:1, including on their tints", () => {
    for (const fg of ["destructive", "warning"]) {
      const pairs = CONTRAST_PAIRS.filter((p) => p.fg === fg)
      expect(pairs.every((p) => p.min === 4.5)).toBe(true)
      expect(pairs.some((p) => typeof p.bg !== "string")).toBe(true)
    }
  })
})

describe("color math", () => {
  it("parses hex and oklch to the same sRGB", () => {
    expect(parseColor("#fff")).toEqual([1, 1, 1])
    const white = parseColor("oklch(1 0 0)")
    white.forEach((c) => expect(c).toBeCloseTo(1, 3))
    const blue = parseColor("oklch(0.7 0.15 260)")
    expect(blue[2]).toBeGreaterThan(blue[0])
  })

  it("composites tints like the browser", () => {
    expect(composite("#ffffff", 0.5, "#000000")).toBe("#808080")
    expect(composite("#ff0000", 0, "#123456")).toBe("#123456")
  })

  it("matches known WCAG ratios", () => {
    expect(contrastRatio("#000000", "#ffffff")).toBeCloseTo(21, 5)
    expect(contrastRatio("#777777", "#ffffff")).toBeCloseTo(4.48, 2)
  })
})
