/**
 * API-02 advanced settings: metadata, library maintenance and discovery
 * tuning. Defaults, form drafts and validation mirror the backend's
 * core/settings_store.py (MetadataSettings, LibrarySettings,
 * DiscoverySettings). PATCH /api/settings replaces each group whole, so
 * every save sends the complete object.
 */
import {
  ARTWORK_SOURCES,
  AUTOFIX_FIELDS,
  DISCOVERY_SOURCE_KEYS,
  type ArtworkSource,
  type AutofixField,
  type DiscoveryTuning,
  type DuplicatesPolicy,
  type LibraryMaintenanceSettings,
  type MetadataSettings,
  type ServerSettings,
} from "@/api"

/* ------------------------------------------------------------- defaults */

export function defaultMetadata(): MetadataSettings {
  return {
    authority: {
      ids: "musicbrainz",
      structure: "musicbrainz",
      availability: "tidal",
      quality: "tidal",
      explicit: "tidal",
      artwork: ["tidal", "coverartarchive"],
    },
    autofix: ["ids", "explicit", "artwork"],
    nights: 7,
  }
}

export function defaultLibraryMaintenance(): LibraryMaintenanceSettings {
  return { duplicates_policy: "review", upgrades_enabled: true }
}

export function defaultDiscoveryTuning(): DiscoveryTuning {
  return {
    source_weights: { listenbrainz: 1, lastfm: 0.8, tidal: 0.6 },
    half_life_days: 30,
    window_days: 90,
    max_seeds: 25,
    favorite_weight: 0.5,
    agreement_boost: 0.25,
    popularity_damping: 0.3,
    popularity_pivot: 100000,
    snooze_days: 30,
    promote_plays: 5,
    cache_days: 7,
    feed_size: 50,
  }
}

/** The saved groups, falling back to defaults for servers that omit them. */
export function advancedSettings(s: Partial<ServerSettings>) {
  return {
    metadata: s.metadata ?? defaultMetadata(),
    library: s.library ?? defaultLibraryMaintenance(),
    discovery: s.discovery ?? defaultDiscoveryTuning(),
  }
}

/* ---------------------------------------------------------- labels/help */

export const ARTWORK_LABELS: Record<ArtworkSource, string> = {
  tidal: "TIDAL",
  coverartarchive: "Cover Art Archive",
}

export const AUTOFIX_HELP: Record<
  AutofixField,
  { label: string; help: string }
> = {
  ids: {
    label: "IDs",
    help: "MusicBrainz and ISRC identifiers in the tags.",
  },
  explicit: {
    label: "Explicit flag",
    help: "The explicit marker, as TIDAL reports it.",
  },
  artwork: {
    label: "Artwork",
    help: "Embedded and folder cover art, from the sources below.",
  },
  titles: {
    label: "Titles",
    help: "Album and track titles, as MusicBrainz spells them.",
  },
  track_numbers: {
    label: "Track numbers",
    help: "Disc and track numbering from the MusicBrainz release.",
  },
}

export const DUPLICATE_POLICIES: {
  value: DuplicatesPolicy
  label: string
  help: string
}[] = [
  {
    value: "review",
    label: "Ask in Review",
    help: "Each duplicate group waits in Library › Review for you to pick a copy.",
  },
  {
    value: "keep_best",
    label: "Keep the best copy",
    help: "The best-quality copy stays; the others go to the recycle folder.",
  },
]

export type DiscoveryScalar = Exclude<keyof DiscoveryTuning, "source_weights">

/** One numeric field: its bounds as the server checks them, and help. */
export interface NumberSpec {
  label: string
  help: string
  unit?: string
  int: boolean
  min: number
  /** true: must be greater than `min` (pydantic gt), not equal. */
  exclusiveMin?: boolean
  max?: number
}

export const NIGHTS_SPEC: NumberSpec = {
  label: "Verify every",
  help: "The whole library is re-checked against its sources once over this many nights.",
  unit: "nights",
  int: true,
  min: 1,
}

export const SOURCE_WEIGHT_SPEC: Record<
  (typeof DISCOVERY_SOURCE_KEYS)[number],
  NumberSpec
> = {
  listenbrainz: {
    label: "ListenBrainz weight",
    help: "How much ListenBrainz similar-artist data counts.",
    int: false,
    min: 0,
  },
  lastfm: {
    label: "Last.fm weight",
    help: "How much Last.fm similar-artist data counts.",
    int: false,
    min: 0,
  },
  tidal: {
    label: "TIDAL weight",
    help: "How much TIDAL's related artists count.",
    int: false,
    min: 0,
  },
}

export const DISCOVERY_SPECS: Record<DiscoveryScalar, NumberSpec> = {
  half_life_days: {
    label: "Play half-life",
    help: "A play counts half as much as a new one after this long.",
    unit: "days",
    int: false,
    min: 0,
    exclusiveMin: true,
  },
  window_days: {
    label: "Listening window",
    help: "Only plays from this many recent days pick seed artists.",
    unit: "days",
    int: true,
    min: 1,
  },
  max_seeds: {
    label: "Seed artists",
    help: "At most this many of each person's artists seed their feed.",
    int: true,
    min: 1,
  },
  favorite_weight: {
    label: "Favorite weight",
    help: "How much a TIDAL favorite counts as a seed, from 0 to 1.",
    int: false,
    min: 0,
    max: 1,
  },
  agreement_boost: {
    label: "Agreement boost",
    help: "Extra score for each additional source that suggests the same artist.",
    int: false,
    min: 0,
  },
  popularity_damping: {
    label: "Popularity damping",
    help: "How strongly very popular artists are held back. 0 turns it off.",
    int: false,
    min: 0,
  },
  popularity_pivot: {
    label: "Popularity pivot",
    help: "Damping starts above this many listeners.",
    unit: "listeners",
    int: true,
    min: 1,
  },
  snooze_days: {
    label: "Snooze length",
    help: "How long Later hides an artist from the feed.",
    unit: "days",
    int: true,
    min: 0,
  },
  promote_plays: {
    label: "Plays to keep",
    help: "An auto-added artist is kept after this many plays.",
    unit: "plays",
    int: true,
    min: 0,
  },
  cache_days: {
    label: "Similar-artist cache",
    help: "How long provider answers are reused before asking again.",
    unit: "days",
    int: true,
    min: 0,
  },
  feed_size: {
    label: "Feed size",
    help: "At most this many recommendations in each feed.",
    unit: "artists",
    int: true,
    min: 1,
  },
}

export const DISCOVERY_FIELDS = Object.keys(
  DISCOVERY_SPECS
) as DiscoveryScalar[]

/* ----------------------------------------------------------- validation */

export interface Issue {
  loc: (string | number)[]
  msg: string
  type: string
}

/** Why a number breaks its spec, or null when it's fine. */
export function checkNumber(value: unknown, spec: NumberSpec): string | null {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "Enter a number"
  }
  if (spec.int && !Number.isInteger(value)) return "Enter a whole number"
  if (spec.exclusiveMin ? value <= spec.min : value < spec.min) {
    return spec.exclusiveMin
      ? `Must be greater than ${spec.min}`
      : `Must be at least ${spec.min}`
  }
  if (spec.max !== undefined && value > spec.max) {
    return `Must be between ${spec.min} and ${spec.max}`
  }
  return null
}

const isObject = (v: unknown): v is Record<string, unknown> =>
  typeof v === "object" && v !== null && !Array.isArray(v)

function extraKeys(
  value: Record<string, unknown>,
  allowed: readonly string[],
  loc: string[],
  issues: Issue[]
) {
  for (const key of Object.keys(value)) {
    if (!allowed.includes(key)) {
      issues.push({
        loc: ["body", ...loc, key],
        msg: "Extra inputs are not permitted",
        type: "extra_forbidden",
      })
    }
  }
}

/** Mirrors MetadataSettings; locs are `["body", "metadata", ...]`. */
export function validateMetadata(value: unknown): Issue[] {
  const issues: Issue[] = []
  const bad = (loc: (string | number)[], msg: string) =>
    issues.push({ loc: ["body", "metadata", ...loc], msg, type: "value_error" })
  if (!isObject(value)) {
    bad([], "Expected the metadata settings")
    return issues
  }
  extraKeys(value, ["authority", "autofix", "nights"], ["metadata"], issues)
  const authority = value.authority
  if (!isObject(authority)) bad(["authority"], "Expected the authority map")
  else {
    extraKeys(
      authority,
      ["ids", "structure", "availability", "quality", "explicit", "artwork"],
      ["metadata", "authority"],
      issues
    )
    const fixed = {
      ids: "musicbrainz",
      structure: "musicbrainz",
      availability: "tidal",
      quality: "tidal",
      explicit: "tidal",
    } as const
    for (const [key, only] of Object.entries(fixed)) {
      if (key in authority && authority[key] !== only) {
        bad(["authority", key], `Only ${only} is supported`)
      }
    }
    const artwork = authority.artwork
    if (!Array.isArray(artwork))
      bad(["authority", "artwork"], "Expected a list")
    else if (artwork.length === 0) {
      bad(["authority", "artwork"], "Pick at least one artwork source")
    } else if (
      artwork.some((a) => !ARTWORK_SOURCES.includes(a as ArtworkSource))
    ) {
      bad(["authority", "artwork"], "Unknown artwork source")
    } else if (new Set(artwork).size !== artwork.length) {
      bad(["authority", "artwork"], "Each artwork source can be listed once")
    }
  }
  const autofix = value.autofix
  if (!Array.isArray(autofix)) bad(["autofix"], "Expected a list")
  else if (autofix.some((f) => !AUTOFIX_FIELDS.includes(f as AutofixField))) {
    bad(["autofix"], "Unknown field")
  } else if (new Set(autofix).size !== autofix.length) {
    bad(["autofix"], "Each field can be listed once")
  }
  const nights = checkNumber(value.nights, NIGHTS_SPEC)
  if (nights) bad(["nights"], nights)
  return issues
}

/** Mirrors LibrarySettings; locs are `["body", "library", ...]`. */
export function validateLibraryMaintenance(value: unknown): Issue[] {
  const issues: Issue[] = []
  const bad = (loc: string[], msg: string) =>
    issues.push({ loc: ["body", "library", ...loc], msg, type: "value_error" })
  if (!isObject(value)) {
    bad([], "Expected the library settings")
    return issues
  }
  extraKeys(
    value,
    ["duplicates_policy", "upgrades_enabled"],
    ["library"],
    issues
  )
  if (!DUPLICATE_POLICIES.some((p) => p.value === value.duplicates_policy)) {
    bad(["duplicates_policy"], "Choose review or keep best")
  }
  if (typeof value.upgrades_enabled !== "boolean") {
    bad(["upgrades_enabled"], "Must be true or false")
  }
  return issues
}

/** Mirrors DiscoverySettings; locs are `["body", "discovery", ...]`. */
export function validateDiscoveryTuning(value: unknown): Issue[] {
  const issues: Issue[] = []
  const bad = (loc: string[], msg: string) =>
    issues.push({
      loc: ["body", "discovery", ...loc],
      msg,
      type: "value_error",
    })
  if (!isObject(value)) {
    bad([], "Expected the discovery settings")
    return issues
  }
  extraKeys(
    value,
    ["source_weights", ...DISCOVERY_FIELDS],
    ["discovery"],
    issues
  )
  const weights = value.source_weights
  if (
    !isObject(weights) ||
    Object.keys(weights).length !== DISCOVERY_SOURCE_KEYS.length ||
    DISCOVERY_SOURCE_KEYS.some((k) => !(k in weights))
  ) {
    bad(
      ["source_weights"],
      "source_weights must contain exactly listenbrainz, lastfm and tidal"
    )
  } else {
    for (const key of DISCOVERY_SOURCE_KEYS) {
      const msg = checkNumber(weights[key], SOURCE_WEIGHT_SPEC[key])
      if (msg) bad(["source_weights", key], msg)
    }
  }
  for (const key of DISCOVERY_FIELDS) {
    const msg = checkNumber(value[key], DISCOVERY_SPECS[key])
    if (msg) bad([key], msg)
  }
  return issues
}

/** Issues as `{ "metadata.nights": msg }`, the keys the form reads. */
export function issueMap(issues: Issue[]): Record<string, string> {
  const out: Record<string, string> = {}
  for (const issue of issues) {
    const path = issue.loc[0] === "body" ? issue.loc.slice(1) : issue.loc
    out[path.join(".")] ??= issue.msg
  }
  return out
}

/* --------------------------------------------------------------- drafts */

/** Blank stays null on purpose, so validation says "Enter a number". */
const toNumber = (text: string) => (text.trim() === "" ? null : Number(text))
const str = (n: number) => String(n)

export interface MetadataDraft {
  /** Every source in priority order, each on or off. */
  artwork: { source: ArtworkSource; enabled: boolean }[]
  autofix: AutofixField[]
  nights: string
}

export function metadataDraft(m: MetadataSettings): MetadataDraft {
  const order = [
    ...m.authority.artwork,
    ...ARTWORK_SOURCES.filter((s) => !m.authority.artwork.includes(s)),
  ]
  return {
    artwork: order.map((source) => ({
      source,
      enabled: m.authority.artwork.includes(source),
    })),
    // Keep the server's canonical order so an unchanged draft isn't dirty.
    autofix: AUTOFIX_FIELDS.filter((f) => m.autofix.includes(f)),
    nights: str(m.nights),
  }
}

/** The whole `metadata` object; the fixed authorities pass through. */
export function metadataPatch(
  draft: MetadataDraft,
  saved: MetadataSettings
): { metadata: MetadataSettings } {
  return {
    metadata: {
      authority: {
        ...saved.authority,
        artwork: draft.artwork.filter((a) => a.enabled).map((a) => a.source),
      },
      autofix: AUTOFIX_FIELDS.filter((f) => draft.autofix.includes(f)),
      nights: toNumber(draft.nights) as number,
    },
  }
}

export type LibraryDraft = LibraryMaintenanceSettings

export const libraryPatch = (draft: LibraryDraft) => ({
  library: {
    duplicates_policy: draft.duplicates_policy,
    upgrades_enabled: draft.upgrades_enabled,
  },
})

export type DiscoveryDraft = {
  source_weights: Record<(typeof DISCOVERY_SOURCE_KEYS)[number], string>
} & Record<DiscoveryScalar, string>

export function discoveryDraft(d: DiscoveryTuning): DiscoveryDraft {
  return {
    source_weights: {
      listenbrainz: str(d.source_weights.listenbrainz),
      lastfm: str(d.source_weights.lastfm),
      tidal: str(d.source_weights.tidal),
    },
    ...(Object.fromEntries(
      DISCOVERY_FIELDS.map((k) => [k, str(d[k])])
    ) as Record<DiscoveryScalar, string>),
  }
}

export function discoveryPatch(draft: DiscoveryDraft): {
  discovery: DiscoveryTuning
} {
  return {
    discovery: {
      source_weights: {
        listenbrainz: toNumber(draft.source_weights.listenbrainz) as number,
        lastfm: toNumber(draft.source_weights.lastfm) as number,
        tidal: toNumber(draft.source_weights.tidal) as number,
      },
      ...(Object.fromEntries(
        DISCOVERY_FIELDS.map((k) => [k, toNumber(draft[k])])
      ) as Record<DiscoveryScalar, number>),
    },
  }
}

/** Moves one artwork source up (-1) or down (+1) in the priority list. */
export function moveArtwork(
  list: MetadataDraft["artwork"],
  index: number,
  by: -1 | 1
) {
  const to = index + by
  if (to < 0 || to >= list.length) return list
  const next = [...list]
  ;[next[index], next[to]] = [next[to]!, next[index]!]
  return next
}
