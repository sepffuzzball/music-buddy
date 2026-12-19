import {
  ApiError,
  DISCOVERY_CAP_MAX,
  type DiscoverEmptyReason,
  type DiscoverFeed,
  type DiscoverSource,
} from "@/api"

/** A whole number from 0 to the cap, or undefined when it isn't one. */
export function parseWeeklyCap(text: string): number | undefined {
  const t = text.trim()
  if (!/^\d{1,2}$/.test(t)) return undefined
  const n = Number(t)
  return n <= DISCOVERY_CAP_MAX ? n : undefined
}

/** What a minimum score means, in words. */
export function scoreHint(score: number) {
  if (score >= 90) return "Only the very strongest matches."
  if (score >= 75) return "Strong matches only."
  if (score >= 50) return "Good matches and up."
  return "Almost anything that comes up."
}

const SOURCE_LABELS: Record<DiscoverSource, string> = {
  listenbrainz: "ListenBrainz",
  lastfm: "Last.fm",
  tidal: "TIDAL",
}

export const discoverSourceLabel = (source: string) =>
  SOURCE_LABELS[source as DiscoverSource] ?? source

/**
 * Which empty state an empty feed shows. Servers send `empty_reason`; for
 * older ones that omit it, guess: never computed means nothing has run yet;
 * computed but empty means everything was hidden if anything is hidden,
 * else too little history.
 */
export function emptyFeedReason(
  feed: Pick<DiscoverFeed, "computed_at" | "empty_reason">,
  hiddenCount: number
): DiscoverEmptyReason {
  if (feed.empty_reason) return feed.empty_reason
  if (!feed.computed_at) return "not_computed"
  return hiddenCount > 0 ? "all_hidden" : "no_history"
}

/** Why Add or Grab answered 409, when the server says (`code`). */
export type DiscoverConflictCode =
  "tidal_not_connected" | "artist_identity_conflict"

/**
 * How the "no TIDAL download account" 409 starts, for servers that don't
 * send `code` yet.
 */
export const TIDAL_NOT_CONNECTED_PREFIX = "TIDAL isn't connected"

/**
 * A 409 from Add or Grab, with the server's detail as is. `tidal` is true
 * only for the TIDAL-not-connected one (it gets its own styling and link);
 * others, such as an identity conflict, are shown plainly. The error's
 * `code` decides; without one, the detail's wording does.
 */
export function discoverConflict(
  error: unknown
): { detail: string; tidal: boolean; code: string | null } | null {
  if (!(error instanceof ApiError) || error.status !== 409) return null
  const detail = error.message
  const code = error.code ?? null
  return {
    detail,
    code,
    tidal: code
      ? code === "tidal_not_connected"
      : detail.trimStart().startsWith(TIDAL_NOT_CONNECTED_PREFIX),
  }
}
