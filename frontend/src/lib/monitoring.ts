/**
 * Pure helpers for M2 screens: calendar date maths, release status labels,
 * monitoring policy defaults, quota input and 422 field errors. Free of
 * React so they are unit tested.
 */
import {
  ApiError,
  type CalendarRelease,
  type MonitorPolicy,
  type ReleaseType,
} from "@/api"

/* ------------------------------------------------------------------------ */
/* Dates (local calendar days, weeks start on Monday)                        */
/* ------------------------------------------------------------------------ */

const pad = (n: number) => String(n).padStart(2, "0")

/** Local YYYY-MM-DD (not UTC, so late-evening dates don't shift). */
export const toISODate = (d: Date) =>
  `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`

/** YYYY-MM-DD as local midnight; null when it isn't a real date. */
export function parseISODate(text: string | null | undefined): Date | null {
  const m = text?.match(/^(\d{4})-(\d{2})-(\d{2})/)
  if (!m) return null
  const d = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]))
  return d.getMonth() === Number(m[2]) - 1 ? d : null
}

export const startOfDay = (d: Date) =>
  new Date(d.getFullYear(), d.getMonth(), d.getDate())

export function addDays(d: Date, days: number) {
  return new Date(d.getFullYear(), d.getMonth(), d.getDate() + days)
}

/** Same day-of-month a few months on, clamped to the month's last day. */
export function addMonths(d: Date, months: number) {
  const first = new Date(d.getFullYear(), d.getMonth() + months, 1)
  const last = new Date(first.getFullYear(), first.getMonth() + 1, 0).getDate()
  return new Date(
    first.getFullYear(),
    first.getMonth(),
    Math.min(d.getDate(), last)
  )
}

export const startOfMonth = (d: Date) =>
  new Date(d.getFullYear(), d.getMonth(), 1)
export const endOfMonth = (d: Date) =>
  new Date(d.getFullYear(), d.getMonth() + 1, 0)

export function startOfWeek(d: Date) {
  const offset = (d.getDay() + 6) % 7
  return addDays(startOfDay(d), -offset)
}

export const endOfWeek = (d: Date) => addDays(startOfWeek(d), 6)

export const sameDay = (a: Date, b: Date) => toISODate(a) === toISODate(b)

export const sameMonth = (a: Date, b: Date) =>
  a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth()

/** Weeks (Monday first) covering the anchor's month: 4 to 6 rows of 7. */
export function monthGrid(anchor: Date): Date[][] {
  const first = startOfWeek(startOfMonth(anchor))
  const last = endOfWeek(endOfMonth(anchor))
  const weeks: Date[][] = []
  for (let day = first; day <= last; day = addDays(day, 7)) {
    weeks.push(Array.from({ length: 7 }, (_, i) => addDays(day, i)))
  }
  return weeks
}

export const weekDays = (anchor: Date) =>
  Array.from({ length: 7 }, (_, i) => addDays(startOfWeek(anchor), i))

export const CALENDAR_VIEWS = ["month", "week", "list"] as const
export type CalendarView = (typeof CALENDAR_VIEWS)[number]

/** Inclusive date range a view asks the server for. */
export function calendarRange(view: CalendarView, anchor: Date) {
  if (view === "week") {
    return {
      start: toISODate(startOfWeek(anchor)),
      end: toISODate(endOfWeek(anchor)),
    }
  }
  if (view === "month") {
    const grid = monthGrid(anchor)
    return {
      start: toISODate(grid[0]![0]!),
      end: toISODate(grid.at(-1)![6]!),
    }
  }
  // List: this month and the next, so a phone shows what's coming.
  return {
    start: toISODate(startOfMonth(anchor)),
    end: toISODate(endOfMonth(addMonths(startOfMonth(anchor), 1))),
  }
}

/** Where the previous/next buttons go for a view. */
export function stepAnchor(view: CalendarView, anchor: Date, dir: 1 | -1) {
  return view === "week" ? addDays(anchor, 7 * dir) : addMonths(anchor, dir)
}

/** Arrow, Home/End and PageUp/PageDown keys in the month grid. */
export function gridKeyTarget(key: string, focused: Date): Date | null {
  switch (key) {
    case "ArrowLeft":
      return addDays(focused, -1)
    case "ArrowRight":
      return addDays(focused, 1)
    case "ArrowUp":
      return addDays(focused, -7)
    case "ArrowDown":
      return addDays(focused, 7)
    case "Home":
      return startOfWeek(focused)
    case "End":
      return endOfWeek(focused)
    case "PageUp":
      return addMonths(focused, -1)
    case "PageDown":
      return addMonths(focused, 1)
    default:
      return null
  }
}

/** Releases by YYYY-MM-DD, each day sorted by artist then title. */
export function releasesByDay(items: CalendarRelease[]) {
  const byDay = new Map<string, CalendarRelease[]>()
  for (const r of items) {
    const key = r.date.slice(0, 10)
    byDay.set(key, [...(byDay.get(key) ?? []), r])
  }
  for (const list of byDay.values()) {
    list.sort(
      (a, b) =>
        a.artist.localeCompare(b.artist) || a.title.localeCompare(b.title)
    )
  }
  return byDay
}

/* ------------------------------------------------------------------------ */
/* Labels                                                                    */
/* ------------------------------------------------------------------------ */

export type BadgeTone =
  "secondary" | "soft" | "warning" | "outline" | "destructive" | "default"

const STATUS_META: Record<string, { label: string; tone: BadgeTone }> = {
  announced: { label: "Announced", tone: "secondary" },
  available: { label: "On TIDAL", tone: "soft" },
  queued: { label: "Queued", tone: "soft" },
  downloaded: { label: "In library", tone: "default" },
  not_on_tidal: { label: "Not on TIDAL", tone: "warning" },
  skipped: { label: "Skipped", tone: "outline" },
  superseded: { label: "Superseded", tone: "outline" },
}

export function releaseStatus(status: string) {
  return (
    STATUS_META[status.toLowerCase()] ?? {
      label: humanize(status),
      tone: "secondary" as const,
    }
  )
}

/** Wanted list statuses (LIB-03); unknown ones read as "Missing". */
export function wantedStatus(status: string, tidalId: string | null) {
  const s = status.toLowerCase()
  if (s === "queued") return { label: "Queued", tone: "soft" as const }
  if (s === "downloading")
    return { label: "Downloading", tone: "soft" as const }
  if (s === "pending_approval") {
    return { label: "Waiting for approval", tone: "warning" as const }
  }
  if (s === "not_on_tidal" || !tidalId) {
    return { label: "Not on TIDAL", tone: "warning" as const }
  }
  return { label: "Missing", tone: "secondary" as const }
}

export function humanize(text: string) {
  const t = text.replaceAll("_", " ").toLowerCase()
  return t.charAt(0).toUpperCase() + t.slice(1)
}

const TYPE_LABELS: Record<string, string> = {
  album: "Album",
  ep: "EP",
  single: "Single",
  live: "Live",
  compilation: "Compilation",
  remix: "Remix",
}

export const releaseTypeLabel = (kind: string) =>
  TYPE_LABELS[kind.toLowerCase()] ?? humanize(kind || "album")

/** Singular and plural nouns for each release kind, for counts in text. */
export const RELEASE_TYPE_NOUNS: Record<string, [one: string, many: string]> = {
  album: ["album", "albums"],
  ep: ["EP", "EPs"],
  single: ["single", "singles"],
  live: ["live album", "live albums"],
  compilation: ["compilation", "compilations"],
  remix: ["remix", "remixes"],
}

/** "3 EPs": a count with the kind's noun. */
export function kindCount(kind: string, n: number) {
  const [one, many] = RELEASE_TYPE_NOUNS[kind.toLowerCase()] ?? [
    releaseTypeLabel(kind).toLowerCase(),
    `${releaseTypeLabel(kind).toLowerCase()}s`,
  ]
  return `${n.toLocaleString()} ${n === 1 ? one : many}`
}

/**
 * Releases grouped by kind, in the usual order (albums, EPs, singles, ...;
 * unknown kinds last, by name), each group keeping the order given.
 */
export function groupByKind<T extends { kind: string }>(items: readonly T[]) {
  const order = Object.keys(RELEASE_TYPE_NOUNS)
  const rank = (k: string) =>
    order.includes(k) ? order.indexOf(k) : order.length
  const groups = new Map<string, T[]>()
  for (const item of items) {
    const kind = item.kind.toLowerCase()
    groups.set(kind, [...(groups.get(kind) ?? []), item])
  }
  return [...groups]
    .sort(([a], [b]) => rank(a) - rank(b) || a.localeCompare(b))
    .map(([kind, rows]) => ({ kind, items: rows }))
}

/** "12 albums, 3 EPs". */
export const kindCounts = (groups: { kind: string; items: unknown[] }[]) =>
  groups.map((g) => kindCount(g.kind, g.items.length)).join(", ")

export const POLICY_OPTIONS: {
  value: MonitorPolicy
  label: string
  description: string
}[] = [
  {
    value: "all",
    label: "All releases",
    description: "Everything they have released and anything new.",
  },
  {
    value: "albums",
    label: "Albums only",
    description: "Full-length albums, past and future.",
  },
  {
    value: "albums_eps",
    label: "Albums and EPs",
    description: "Albums and EPs, past and future.",
  },
  {
    value: "future",
    label: "Future releases only",
    description: "Skip the back catalog; only what comes out from now on.",
  },
]

/** LIB-02: album, EP and single are on until someone changes them. */
export const DEFAULT_RELEASE_TYPES: ReleaseType[] = ["album", "ep", "single"]

export const isMonitorPolicy = (value: unknown): value is MonitorPolicy =>
  POLICY_OPTIONS.some((o) => o.value === value)

/* ------------------------------------------------------------------------ */
/* Inputs and errors                                                         */
/* ------------------------------------------------------------------------ */

/**
 * Quota field text: blank is "no limit" (null), a whole number >= 0 is the
 * cap, anything else is invalid (undefined).
 */
export function parseQuota(
  text: string,
  { decimals = false }: { decimals?: boolean } = {}
): number | null | undefined {
  const t = text.trim()
  if (!t) return null
  const re = decimals ? /^\d+(\.\d+)?$/ : /^\d+$/
  if (!re.test(t)) return undefined
  return Number(t)
}

export const QUIET_TIME_RE = /^([01]\d|2[0-3]):[0-5]\d$/

/**
 * FastAPI 422 details as `{ field: message }`. Keys are the location after
 * "body" joined with dots (`track_pause_s.1`, `schedules.sync`), and the
 * bare top-level field as well, so a form can show either.
 */
export function fieldErrors(error: unknown): Record<string, string> {
  if (!(error instanceof ApiError) || error.status !== 422) return {}
  const out: Record<string, string> = {}
  if (!Array.isArray(error.detail)) return out
  for (const issue of error.detail as { loc?: unknown[]; msg?: unknown }[]) {
    const loc = (issue.loc ?? []).map(String)
    const path = loc[0] === "body" ? loc.slice(1) : loc
    if (!path.length || typeof issue.msg !== "string") continue
    const msg = issue.msg.replace(/^Value error, /, "")
    out[path.join(".")] ??= msg
    out[path[0]!] ??= msg
  }
  return out
}

/** "Since 3h" style label for a provider backoff end, or null if clear. */
export function backoffLeft(until: string | null, now = new Date()) {
  if (!until) return null
  const ms = new Date(until).getTime() - now.getTime()
  if (!(ms > 0)) return null
  const minutes = Math.ceil(ms / 60_000)
  if (minutes < 60) return `${minutes} min`
  const hours = Math.floor(minutes / 60)
  const rest = minutes % 60
  return rest ? `${hours} h ${rest} min` : `${hours} h`
}

/** Usage against a cap as a 0-100 percentage (0 when there is no cap). */
export const usagePercent = (used: number, cap: number) =>
  cap > 0 ? Math.min(100, Math.round((used / cap) * 100)) : 0
