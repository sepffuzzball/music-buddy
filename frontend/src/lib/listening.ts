/** Pure helpers for listening data (labels, positions, chart summaries). */
import type { NowPlayingItem, StatsRange } from "@/api"

const CLIENT_LABELS: Record<string, string> = {
  plexamp: "Plexamp",
  plex: "Plex",
  music_assistant: "Music Assistant",
  other: "Other player",
}

export const clientLabel = (client: string) =>
  CLIENT_LABELS[client] ?? humanize(client)

const SOURCE_LABELS: Record<string, string> = {
  plex_webhook: "Plex webhook",
  plex_history: "Plex history",
  listenbrainz: "ListenBrainz API",
  import_listenbrainz: "ListenBrainz import",
  import_lastfm: "Last.fm import",
}

export const sourceLabel = (source: string) =>
  SOURCE_LABELS[source] ?? humanize(source)

function humanize(value: string) {
  const text = value.replaceAll("_", " ").trim()
  return text ? text[0]!.toUpperCase() + text.slice(1) : "Unknown"
}

export const RANGE_LABELS: Record<StatsRange, string> = {
  week: "Week",
  month: "Month",
  year: "Year",
  all: "All time",
}

export const RANGE_DESCRIPTIONS: Record<StatsRange, string> = {
  week: "the last 7 days",
  month: "the last 30 days",
  year: "the last 12 months",
  all: "all time",
}

/**
 * Where the track is now, in ms: the server's position plus the time since
 * it was taken while playing, never past the end.
 */
export function playbackPosition(
  item: Pick<
    NowPlayingItem,
    "state" | "position_ms" | "duration_ms" | "updated_at"
  >,
  now = Date.now()
) {
  const taken = new Date(item.updated_at).getTime()
  const elapsed =
    item.state === "playing" && Number.isFinite(taken)
      ? Math.max(0, now - taken)
      : 0
  const position = Math.max(0, item.position_ms + elapsed)
  return item.duration_ms ? Math.min(position, item.duration_ms) : position
}

export const WEEKDAYS = [
  "Monday",
  "Tuesday",
  "Wednesday",
  "Thursday",
  "Friday",
  "Saturday",
  "Sunday",
] as const

export const hourLabel = (hour: number) => `${String(hour).padStart(2, "0")}:00`

/** Index of the largest bucket, or -1 when all are zero. */
export function peakIndex(values: number[]) {
  let best = -1
  let max = 0
  values.forEach((v, i) => {
    if (v > max) {
      max = v
      best = i
    }
  })
  return best
}

/** "87 h" / "45 min" for a total listening time. */
export function formatListeningTime(ms: number) {
  const minutes = Math.round(ms / 60_000)
  if (minutes < 60) return `${minutes} min`
  const hours = minutes / 60
  return `${hours >= 100 ? Math.round(hours).toLocaleString("en") : hours.toFixed(hours >= 10 ? 0 : 1)} h`
}
