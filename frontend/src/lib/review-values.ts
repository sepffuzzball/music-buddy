/**
 * What a drift item's current or proposed value looks like on screen, per
 * value_type (META-03). Values arrive as JSON of several shapes; this turns
 * each into text, an image or a list of IDs, so nothing ever renders an
 * object as a React child. Unknown types and malformed values fall back to
 * a short JSON summary.
 */
import type { DriftValueType } from "@/api"

export type ValueRole = "current" | "proposed"

export type DescribedValue =
  | { kind: "text"; text: string; empty?: boolean }
  | { kind: "image"; url: string }
  | {
      kind: "ids"
      rows: { key: string; label: string; value: string | null }[]
    }

const isObject = (v: unknown): v is Record<string, unknown> =>
  typeof v === "object" && v !== null && !Array.isArray(v)

/** A one-line JSON rendering for values we can't show properly. */
export function summarize(value: unknown, max = 120): string {
  let text: string
  try {
    text = JSON.stringify(value) ?? String(value)
  } catch {
    text = String(value)
  }
  return text.length > max ? `${text.slice(0, max - 1)}…` : text
}

const EMPTY: Record<ValueRole, string> = {
  current: "Not set",
  proposed: "Remove",
}

const empty = (role: ValueRole, type?: string): DescribedValue => ({
  kind: "text",
  empty: true,
  text:
    type === "image"
      ? role === "current"
        ? "No artwork"
        : "Remove artwork"
      : EMPTY[role],
})

const fallback = (value: unknown): DescribedValue => ({
  kind: "text",
  text: summarize(value),
})

/** Only same-origin paths and http(s) URLs become <img>. */
export function safeImageUrl(url: unknown): string | null {
  if (typeof url !== "string" || url.trim() === "") return null
  if (url.startsWith("/") && !url.startsWith("//")) return url
  try {
    const parsed = new URL(url)
    return parsed.protocol === "https:" || parsed.protocol === "http:"
      ? parsed.toString()
      : null
  } catch {
    return null
  }
}

const ID_LABELS: Record<string, string> = {
  mbid: "MusicBrainz ID",
  musicbrainz_recording: "MusicBrainz recording",
  musicbrainz_release: "MusicBrainz release",
  musicbrainz_release_group: "MusicBrainz release group",
  musicbrainz_artist: "MusicBrainz artist",
  musicbrainz_track: "MusicBrainz track",
  isrc: "ISRC",
  upc: "UPC",
  tidal: "TIDAL",
  tidal_id: "TIDAL ID",
}

/** "musicbrainz_recording" → "MusicBrainz recording", "foo_id" → "Foo ID". */
export function idLabel(key: string) {
  if (ID_LABELS[key]) return ID_LABELS[key]
  const words = key.split(/[_\s]+/).filter(Boolean)
  const shout = new Set(["id", "isrc", "upc", "ean", "mbid", "url"])
  return words
    .map((w, i) =>
      shout.has(w.toLowerCase())
        ? w.toUpperCase()
        : i === 0
          ? w[0]!.toUpperCase() + w.slice(1)
          : w
    )
    .join(" ")
}

export function describeValue(
  type: DriftValueType | (string & {}) | undefined,
  value: unknown,
  role: ValueRole
): DescribedValue {
  if (value === null || value === undefined) return empty(role, type)
  switch (type ?? "text") {
    case "text":
    case "info":
      return typeof value === "string"
        ? value === ""
          ? empty(role, type)
          : { kind: "text", text: value }
        : fallback(value)
    case "number":
      return typeof value === "number" && Number.isFinite(value)
        ? // Plain digits: years and counts read wrong as "2,016".
          { kind: "text", text: String(value) }
        : fallback(value)
    case "bool":
      return typeof value === "boolean"
        ? { kind: "text", text: value ? "Yes" : "No" }
        : fallback(value)
    case "track_position": {
      if (
        isObject(value) &&
        typeof value.disc === "number" &&
        typeof value.number === "number"
      ) {
        return {
          kind: "text",
          text: `Disc ${value.disc}, track ${value.number}`,
        }
      }
      return fallback(value)
    }
    case "image": {
      const url = isObject(value) ? safeImageUrl(value.url) : null
      return url ? { kind: "image", url } : fallback(value)
    }
    case "ids": {
      if (!isObject(value)) return fallback(value)
      const rows = Object.entries(value).map(([key, id]) => ({
        key,
        label: idLabel(key),
        value:
          id === null || id === undefined
            ? null
            : typeof id === "string"
              ? id
              : summarize(id),
      }))
      return rows.length ? { kind: "ids", rows } : empty(role, type)
    }
    case "availability":
      return isObject(value) && typeof value.available === "boolean"
        ? {
            kind: "text",
            text: value.available ? "Available" : "Not available",
          }
        : fallback(value)
    default:
      return fallback(value)
  }
}

/** A plain-text rendering, for labels, toasts and tests. */
export function valueText(
  type: DriftValueType | (string & {}) | undefined,
  value: unknown,
  role: ValueRole
): string {
  const d = describeValue(type, value, role)
  if (d.kind === "text") return d.text
  if (d.kind === "image") return "Artwork image"
  return d.rows.map((r) => `${r.label}: ${r.value ?? "Not set"}`).join(", ")
}
