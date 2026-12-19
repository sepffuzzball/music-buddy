import type { DuplicateCandidate, MetaReviewItem, TrackQuality } from "@/api"

const SOURCE_LABELS: Record<string, string> = {
  musicbrainz: "MusicBrainz",
  tidal: "TIDAL",
  coverartarchive: "Cover Art Archive",
}

export const reviewSourceLabel = (source: string | null) =>
  source ? (SOURCE_LABELS[source] ?? source) : "Unknown source"

const khz = (hz: number) => {
  const k = hz / 1000
  return `${Number.isInteger(k) ? k : k.toFixed(1)} kHz`
}

/** "FLAC · 24-bit · 96 kHz", "AAC · 320 kbps · 44.1 kHz". */
export function qualityLabel(q: TrackQuality) {
  const parts: string[] = []
  if (q.codec) parts.push(q.codec.toUpperCase())
  if (q.bit_depth) parts.push(`${q.bit_depth}-bit`)
  else if (q.bitrate) parts.push(`${q.bitrate} kbps`)
  if (q.sample_rate) parts.push(khz(q.sample_rate))
  return parts.length ? parts.join(" · ") : "Unknown quality"
}

/** Whether a copy is lossless; the UI marks lossy ones. */
export const isLossless = (q: TrackQuality) =>
  ["FLAC", "ALAC", "WAV", "AIFF"].includes((q.codec ?? "").toUpperCase())

/** What an item is about: "Currents · 1-07 Let It Happen" or the album. */
export function reviewSubject(item: MetaReviewItem) {
  const album = item.album
    ? `${item.album.artist} · ${item.album.title}`
    : "Unknown album"
  if (!item.track) return { title: album, context: null }
  const num = String(item.track.number).padStart(2, "0")
  const position = item.track.disc > 1 ? `${item.track.disc}-${num}` : num
  return {
    title: item.track.title,
    context: `${album} · track ${position}`,
  }
}

/** A short name for toasts and labels. */
export function reviewLabel(item: MetaReviewItem) {
  if (item.kind === "duplicate") return item.track?.title ?? "this track"
  const subject = item.track?.title ?? item.album?.title ?? "this item"
  return item.field ? `${item.field.toLowerCase()} on ${subject}` : subject
}

/** Whether a copy can be the one kept: its file is still on disk. */
export const canKeep = (c: DuplicateCandidate) => c.exists !== false

/**
 * The server's recommended copy, unless the group is ambiguous (maybe
 * different recordings) or that copy's file is missing.
 */
export function recommendedCopy(item: MetaReviewItem) {
  if (item.ambiguous) return null
  const c = item.candidates.find(
    (c) => c.track_id === item.recommended_track_id
  )
  return c && canKeep(c) ? c.track_id : null
}

/**
 * The copy to preselect: the recommended one, else the first that still
 * exists. Ambiguous groups start with nothing picked.
 */
export function defaultKeep(item: MetaReviewItem) {
  if (item.ambiguous) return null
  return (
    recommendedCopy(item) ?? item.candidates.find(canKeep)?.track_id ?? null
  )
}

/** Drift items the server will apply; informational ones only dismiss. */
export const isActionable = (item: MetaReviewItem) =>
  item.kind === "drift" && item.actionable !== false
