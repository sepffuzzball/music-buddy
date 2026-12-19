import * as React from "react"
import { Check } from "lucide-react"
import { RadioGroup as RadioGroupPrimitive } from "radix-ui"

import { useTheme } from "@/components/theme-provider"
import {
  BASE_THEMES,
  isThemePreference,
  THEME_FAMILIES,
  THEME_PRESETS,
  themeLabel,
  themeShortLabel,
  type ThemePreference,
} from "@/lib/theme"
import { cn } from "@/lib/utils"

/** The picker's groups: the app's own themes, then each preset family. */
export const THEME_GROUPS: { label: string; options: ThemePreference[] }[] = [
  { label: "MusicBuddy", options: [...BASE_THEMES] },
  ...THEME_FAMILIES.map((family) => ({
    label: family,
    options: THEME_PRESETS.filter((p) => p.family === family).map((p) => p.id),
  })),
]

/** Scopes a theme's variables to the swatch (the theme blocks are classes). */
function scopeClass(theme: Exclude<ThemePreference, "system">) {
  return theme === "light" || theme === "dark" ? theme : `theme-${theme}`
}

function SwatchFace({
  theme,
  compact = false,
  className,
}: {
  theme: Exclude<ThemePreference, "system">
  /** Primary only, for System's half-width faces. */
  compact?: boolean
  className?: string
}) {
  return (
    <span
      className={cn(
        scopeClass(theme),
        "flex items-center justify-center gap-0.5 bg-background",
        className
      )}
    >
      <span className="size-1.5 rounded-full bg-primary" />
      {!compact && <span className="size-1.5 rounded-full bg-foreground" />}
    </span>
  )
}

/**
 * A small preview of a theme: its background with its primary and text
 * colors. System shows light and dark side by side.
 */
export function ThemeSwatch({
  theme,
  className,
}: {
  theme: ThemePreference
  className?: string
}) {
  return (
    <span
      aria-hidden
      className={cn(
        "flex h-5 w-7 shrink-0 overflow-hidden rounded-[0.3rem] ring-1 ring-foreground/20",
        className
      )}
    >
      {theme === "system" ? (
        <>
          <SwatchFace theme="light" compact className="flex-1" />
          <SwatchFace theme="dark" compact className="flex-1" />
        </>
      ) : (
        <SwatchFace theme={theme} className="flex-1" />
      )}
    </span>
  )
}

/**
 * Every theme, grouped, saved to the user's profile (UI-02, UI-03). One
 * radio group: arrow keys move between all options, Tab leaves it.
 */
export function ThemePicker({
  id,
  className,
}: {
  id?: string
  className?: string
}) {
  const { theme, setTheme } = useTheme()
  const baseId = React.useId()
  return (
    <RadioGroupPrimitive.Root
      id={id}
      value={theme}
      onValueChange={(v) => isThemePreference(v) && setTheme(v)}
      aria-label="Theme"
      className={cn("flex w-full flex-col gap-4", className)}
    >
      {THEME_GROUPS.map((group, index) => {
        const labelId = `${baseId}-group-${index}`
        return (
          <div
            key={group.label}
            role="group"
            aria-labelledby={labelId}
            className="flex flex-col gap-2"
          >
            <p
              id={labelId}
              className="text-xs font-medium text-muted-foreground"
            >
              {group.label}
            </p>
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
              {group.options.map((option) => (
                <RadioGroupPrimitive.Item
                  key={option}
                  value={option}
                  aria-label={themeLabel(option)}
                  className="group/theme flex h-10 min-w-0 items-center gap-2 rounded-lg border border-border bg-card px-2.5 text-left text-sm text-card-foreground transition-colors outline-none hover:bg-accent hover:text-accent-foreground focus-visible:ring-3 focus-visible:ring-ring/50 data-[state=checked]:border-primary data-[state=checked]:ring-1 data-[state=checked]:ring-primary"
                >
                  <ThemeSwatch theme={option} />
                  <span className="min-w-0 flex-1 truncate">
                    {themeShortLabel(option)}
                  </span>
                  <Check
                    aria-hidden
                    className="size-4 shrink-0 text-primary opacity-0 group-data-[state=checked]/theme:opacity-100"
                  />
                </RadioGroupPrimitive.Item>
              ))}
            </div>
          </div>
        )
      })}
    </RadioGroupPrimitive.Root>
  )
}
