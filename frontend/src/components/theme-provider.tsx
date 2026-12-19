import * as React from "react"
import { useQueryClient } from "@tanstack/react-query"
import { toast } from "sonner"

import { api, queryKeys, useSession, type Session } from "@/api"
import {
  parseStoredTheme,
  resolveTheme,
  themeClasses,
  THEME_PRESETS,
  THEME_STORAGE_KEY,
  type ResolvedTheme,
  type ThemePreference,
  type ThemePreset,
} from "@/lib/theme"

const QUERY = "(prefers-color-scheme: dark)"

interface ThemeState {
  theme: ThemePreference
  /** light or dark, after resolving System and presets. */
  resolvedTheme: ResolvedTheme
  /** The active preset (UI-03), or null for plain light / dark. */
  preset: ThemePreset | null
  setTheme: (theme: ThemePreference) => void
}

const ThemeContext = React.createContext<ThemeState | null>(null)

function readLocal(): ThemePreference {
  try {
    return parseStoredTheme(localStorage.getItem(THEME_STORAGE_KEY))
  } catch {
    return parseStoredTheme(null)
  }
}

function writeLocal(theme: ThemePreference) {
  try {
    localStorage.setItem(THEME_STORAGE_KEY, theme)
  } catch {
    // Storage unavailable (private mode); the server copy still applies.
  }
}

function useSystemDark() {
  return React.useSyncExternalStore(
    (cb) => {
      const mq = window.matchMedia(QUERY)
      mq.addEventListener("change", cb)
      return () => mq.removeEventListener("change", cb)
    },
    () => window.matchMedia(QUERY).matches
  )
}

/**
 * Theme preference: saved per user on the server, cached in localStorage so
 * the pre-paint script in index.html avoids a flash (UI-02, UI-04).
 */
export function ThemeProvider({ children }: { children: React.ReactNode }) {
  const queryClient = useQueryClient()
  const { data: session } = useSession()
  const serverTheme = session?.user?.theme
  const [localTheme, setLocalTheme] = React.useState(readLocal)
  const systemDark = useSystemDark()

  // The signed-in user's saved preference wins over the local cache.
  const theme = serverTheme ?? localTheme
  const { mode: resolvedTheme, preset } = resolveTheme(theme, systemDark)

  React.useEffect(() => {
    if (serverTheme) writeLocal(serverTheme)
  }, [serverTheme])

  React.useLayoutEffect(() => {
    const root = document.documentElement
    root.classList.remove(
      "light",
      "dark",
      ...THEME_PRESETS.map((p) => `theme-${p.id}`)
    )
    root.classList.add(...themeClasses({ mode: resolvedTheme, preset }))
  }, [resolvedTheme, preset])

  const setTheme = React.useCallback(
    (next: ThemePreference) => {
      writeLocal(next)
      setLocalTheme(next)
      const current = queryClient.getQueryData<Session>(queryKeys.session)
      if (!current?.user) return
      const previous = current.user.theme
      queryClient.setQueryData<Session>(queryKeys.session, {
        ...current,
        user: { ...current.user, theme: next },
      })
      api.setTheme(next).catch(() => {
        const latest = queryClient.getQueryData<Session>(queryKeys.session)
        if (latest?.user) {
          queryClient.setQueryData<Session>(queryKeys.session, {
            ...latest,
            user: { ...latest.user, theme: previous },
          })
        }
        toast.error("Could not save your theme", {
          description: "The change was undone. Try again in a moment.",
        })
      })
    },
    [queryClient]
  )

  const value = React.useMemo(
    () => ({ theme, resolvedTheme, preset, setTheme }),
    [theme, resolvedTheme, preset, setTheme]
  )
  return <ThemeContext value={value}>{children}</ThemeContext>
}

export function useTheme() {
  const ctx = React.useContext(ThemeContext)
  if (!ctx) throw new Error("useTheme must be used inside ThemeProvider")
  return ctx
}
