export type ResolvedMode = "dark" | "light"
/** What sonner and icons care about: light or dark. */
export type ResolvedTheme = ResolvedMode

/**
 * Presets (UI-03): each is one block of CSS variables in
 * src/styles/themes/<id>.css, applied as `theme-<id>` on <html> next to
 * the `light` / `dark` class its mode needs.
 */
export const THEME_PRESETS = [
  { id: "tokyo-night", label: "Night", family: "Tokyo Night", mode: "dark" },
  {
    id: "tokyo-night-storm",
    label: "Storm",
    family: "Tokyo Night",
    mode: "dark",
  },
  { id: "tokyo-night-day", label: "Day", family: "Tokyo Night", mode: "light" },
  {
    id: "catppuccin-latte",
    label: "Latte",
    family: "Catppuccin",
    mode: "light",
  },
  {
    id: "catppuccin-frappe",
    label: "Frappé",
    family: "Catppuccin",
    mode: "dark",
  },
  {
    id: "catppuccin-macchiato",
    label: "Macchiato",
    family: "Catppuccin",
    mode: "dark",
  },
  {
    id: "catppuccin-mocha",
    label: "Mocha",
    family: "Catppuccin",
    mode: "dark",
  },
] as const satisfies readonly {
  id: string
  label: string
  family: string
  mode: ResolvedMode
}[]

export type ThemePreset = (typeof THEME_PRESETS)[number]["id"]
export type ThemePreference = "system" | "light" | "dark" | ThemePreset

/** Must match the inline pre-paint script in index.html. */
export const THEME_STORAGE_KEY = "musicbuddy.theme"
export const DEFAULT_THEME: ThemePreference = "dark"
export const BASE_THEMES = ["system", "light", "dark"] as const
/** Every value PATCH /api/me/theme accepts, in picker order. */
export const THEME_OPTIONS: ThemePreference[] = [
  ...BASE_THEMES,
  ...THEME_PRESETS.map((p) => p.id),
]

/** The preset families, in picker order. */
export const THEME_FAMILIES = ["Tokyo Night", "Catppuccin"] as const

const PRESET_BY_ID = new Map<string, (typeof THEME_PRESETS)[number]>(
  THEME_PRESETS.map((p) => [p.id, p])
)

export function isThemePreference(value: unknown): value is ThemePreference {
  return typeof value === "string" && THEME_OPTIONS.includes(value as never)
}

export function parseStoredTheme(value: string | null | undefined) {
  return isThemePreference(value) ? value : DEFAULT_THEME
}

export interface ThemeResolution {
  /** light or dark, for `dark:` utilities and color-scheme. */
  mode: ResolvedMode
  /** The preset class to add, if any. */
  preset: ThemePreset | null
}

export function resolveTheme(
  theme: ThemePreference,
  systemPrefersDark: boolean
): ThemeResolution {
  if (theme === "system") {
    return { mode: systemPrefersDark ? "dark" : "light", preset: null }
  }
  if (theme === "light" || theme === "dark")
    return { mode: theme, preset: null }
  const preset = PRESET_BY_ID.get(theme)!
  return { mode: preset.mode, preset: preset.id }
}

/** The classes <html> carries for a theme; the pre-paint script agrees. */
export function themeClasses(resolved: ThemeResolution) {
  return resolved.preset
    ? [resolved.mode, `theme-${resolved.preset}`]
    : [resolved.mode]
}

export function themeLabel(theme: ThemePreference) {
  if (theme === "system") return "System"
  if (theme === "light") return "Light"
  if (theme === "dark") return "Dark"
  const preset = PRESET_BY_ID.get(theme)!
  return `${preset.family} ${preset.label}`
}

/** The short name within its group ("Storm", "Mocha"). */
export function themeShortLabel(theme: ThemePreference) {
  return PRESET_BY_ID.get(theme)?.label ?? themeLabel(theme)
}
