/**
 * The simulated metadata review list (META-03, LIB-05) for demo sessions
 * and the dev fake: tag differences of every value shape and three
 * duplicate groups (one ambiguous, one with a copy whose file is missing).
 * Everything here is admin only, like the server.
 */
import type {
  DriftValue,
  DriftValueType,
  DuplicateCandidate,
  LibraryAlbum,
  MetaReviewCounts,
  MetaReviewErrorCode,
  MetaReviewItem,
  MetaReviewKind,
  MetaReviewListing,
  MetaReviewStatus,
  TrackQuality,
} from "@/api"

export interface ReviewSimState {
  items: MetaReviewItem[]
  /** Track ids moved to the recycle folder by "keep this one". */
  recycled: number[]
  /** Artwork items whose first apply fails to fetch (502), like a slow CAA. */
  artworkFailOnce?: number[]
}

export const REVIEW_PATH = /^\/api\/review(\/|\?|$)/

export type ReviewResult = { status: number; body?: unknown }

const fail = (
  status: number,
  detail: string,
  code?: MetaReviewErrorCode
): ReviewResult => ({
  status,
  body: code ? { detail, code } : { detail },
})

const hoursAgo = (h: number, now: number) =>
  new Date(now - h * 3_600_000).toISOString()

/** Albums the seed points at, by title; missing ones are skipped. */
type AlbumLookup = (title: string) => LibraryAlbum | undefined

interface DriftSeed {
  album: string
  track?: [title: string, disc: number, number: number]
  field: string
  type: DriftValueType
  current: DriftValue
  proposed: DriftValue
  source: MetaReviewItem["source"]
  hours: number
  actionable?: boolean
  /** The first apply answers 502 artwork_fetch_failed. */
  failOnce?: boolean
}

/** One value of every shape the server sends, an informational item too. */
const DRIFT: DriftSeed[] = [
  {
    album: "In Rainbows",
    field: "TIDAL availability",
    type: "availability",
    current: { available: true },
    proposed: { available: false },
    source: "tidal",
    hours: 1,
    actionable: false,
  },
  {
    album: "In Rainbows",
    field: "Release date",
    type: "text",
    current: "2008-01-01",
    proposed: "2007-10-10",
    source: "musicbrainz",
    hours: 3,
  },
  {
    album: "Currents",
    track: ["Let It Happen", 1, 1],
    field: "Title",
    type: "text",
    current: "Let it Happen",
    proposed: "Let It Happen",
    source: "musicbrainz",
    hours: 5,
  },
  {
    album: "Flower Boy",
    track: ["See You Again", 1, 6],
    field: "Featured artists",
    type: "text",
    current: "Tyler, The Creator",
    proposed: "Tyler, The Creator feat. Kali Uchis",
    source: "tidal",
    hours: 9,
  },
  {
    album: "Currents",
    track: ["Eventually", 1, 5],
    field: "Track position",
    type: "track_position",
    current: { disc: 1, number: 4 },
    proposed: { disc: 1, number: 5 },
    source: "musicbrainz",
    hours: 12,
  },
  {
    album: "Blonde",
    track: ["Nikes", 1, 1],
    field: "Identifiers",
    type: "ids",
    current: {
      musicbrainz_recording: "00000000-0000-4000-8000-00000000a001",
      isrc: null,
    },
    proposed: {
      musicbrainz_recording: "00000000-0000-4000-8000-00000000a002",
      isrc: "ZZ0000000001",
    },
    source: "musicbrainz",
    hours: 14,
  },
  {
    album: "Flower Boy",
    track: ["Who Dat Boy", 1, 5],
    field: "Explicit",
    type: "bool",
    current: false,
    proposed: true,
    source: "tidal",
    hours: 18,
  },
  {
    album: "Blonde",
    field: "Year",
    type: "number",
    current: 2017,
    proposed: 2016,
    source: "musicbrainz",
    hours: 20,
  },
  {
    album: "Currents",
    field: "Cover art",
    type: "image",
    current: null,
    proposed: { url: "/art/currents.jpg" },
    source: "coverartarchive",
    hours: 26,
    failOnce: true,
  },
]

type Copy = [
  album: string,
  position: [disc: number, number: number],
  path: string,
  quality: TrackQuality,
  exists?: boolean,
]

interface DupeSeed {
  album: string
  track: [title: string, disc: number, number: number]
  artist: string
  copies: Copy[]
  hours: number
  ambiguous?: boolean
}

const flac = (bit_depth: number, sample_rate: number): TrackQuality => ({
  codec: "FLAC",
  bit_depth,
  sample_rate,
  bitrate: null,
})

const DUPES: DupeSeed[] = [
  {
    album: "In Rainbows",
    track: ["Nude", 1, 3],
    artist: "Radiohead",
    copies: [
      [
        "In Rainbows",
        [1, 3],
        "Radiohead/In Rainbows (2007)/03 - Nude.flac",
        flac(24, 96000),
      ],
      [
        "Nude (Single)",
        [1, 1],
        "Radiohead/Nude (2008)/01 - Nude.flac",
        flac(16, 44100),
      ],
    ],
    hours: 2,
  },
  {
    album: "Dreamland",
    track: ["Heat Waves", 1, 16],
    artist: "Glass Animals",
    copies: [
      [
        "Dreamland",
        [1, 16],
        "Glass Animals/Dreamland (2020)/16 - Heat Waves.flac",
        flac(16, 44100),
      ],
      [
        "Heat Waves (Single)",
        [1, 1],
        "Glass Animals/Heat Waves (2020)/01 - Heat Waves.flac",
        flac(24, 44100),
      ],
    ],
    hours: 8,
    // Same ISRC, different lengths: maybe a different mix.
    ambiguous: true,
  },
  {
    album: "Currents",
    track: ["The Less I Know the Better", 1, 7],
    artist: "Tame Impala",
    copies: [
      [
        "Currents",
        [1, 7],
        "Tame Impala/Currents (2015)/07 - The Less I Know the Better.flac",
        flac(16, 44100),
      ],
      [
        "Currents (Collector's Edition)",
        [1, 7],
        "Tame Impala/Currents (Collector's Edition) (2020)/1-07 - The Less I Know the Better.flac",
        flac(24, 48000),
        false,
      ],
      [
        "The Less I Know the Better (Single)",
        [1, 1],
        "Tame Impala/The Less I Know the Better (2015)/01 - The Less I Know the Better.m4a",
        { codec: "AAC", bit_depth: null, sample_rate: 44100, bitrate: 320 },
      ],
    ],
    hours: 30,
  },
]

export function seedReview(
  seed: "demo" | "empty" | "backlog",
  findAlbum: AlbumLookup = () => undefined,
  now = Date.now()
): ReviewSimState {
  const state: ReviewSimState = { items: [], recycled: [], artworkFailOnce: [] }
  if (seed !== "demo") return state
  let id = 9001
  let trackId = 50_001
  const ref = (title: string) => {
    const album = findAlbum(title)
    return album
      ? { id: album.id, title: album.title, artist: album.artist }
      : null
  }

  for (const d of DRIFT) {
    const album = ref(d.album)
    if (!album) continue
    const itemId = id++
    if (d.failOnce) state.artworkFailOnce!.push(itemId)
    state.items.push({
      id: itemId,
      kind: "drift",
      status: "open",
      album,
      track: d.track
        ? {
            id: trackId++,
            title: d.track[0],
            disc: d.track[1],
            number: d.track[2],
          }
        : null,
      field: d.field,
      value_type: d.type,
      actionable: d.actionable ?? true,
      current: d.current,
      proposed: d.proposed,
      source: d.source,
      candidates: [],
      recommended_track_id: null,
      created_at: hoursAgo(d.hours, now),
    })
  }

  let albumId = 80_001
  for (const d of DUPES) {
    const album = ref(d.album)
    if (!album) continue
    const candidates = d.copies.map(
      ([albumTitle, [disc, number], path, quality, exists = true]) =>
        ({
          track_id: trackId++,
          album_id: albumTitle === album.title ? album.id : albumId++,
          album_title: albumTitle,
          artist: d.artist,
          disc,
          number,
          title: d.track[0],
          path,
          quality,
          exists,
        }) satisfies DuplicateCandidate
    )
    // The best copy on disk: lossless first, then bit depth, sample rate.
    const best = candidates
      .filter((c) => c.exists)
      .sort(
        (a, b) =>
          Number(b.quality.codec === "FLAC") -
            Number(a.quality.codec === "FLAC") ||
          (b.quality.bit_depth ?? 0) - (a.quality.bit_depth ?? 0) ||
          (b.quality.sample_rate ?? 0) - (a.quality.sample_rate ?? 0)
      )[0]!
    state.items.push({
      id: id++,
      kind: "duplicate",
      status: "open",
      album,
      track: {
        id: candidates[0]!.track_id,
        title: d.track[0],
        disc: d.track[1],
        number: d.track[2],
      },
      field: null,
      current: null,
      proposed: null,
      source: null,
      candidates,
      // Sent even when ambiguous, like the server; the UI ignores it then.
      recommended_track_id: best.track_id,
      ambiguous: d.ambiguous ?? false,
      created_at: hoursAgo(d.hours, now),
    })
  }
  return state
}

const KINDS = new Set(["drift", "duplicate", "all"])
const STATUSES = new Set(["open", "applied", "dismissed"])

export function reviewCounts(rs: ReviewSimState): MetaReviewCounts {
  const open = rs.items.filter((i) => i.status === "open")
  return {
    drift: open.filter((i) => i.kind === "drift").length,
    duplicate: open.filter((i) => i.kind === "duplicate").length,
  }
}

/** Routes one /api/review request; null when the path isn't ours. */
export function handleReview(
  rs: ReviewSimState,
  req: { method: string; url: URL; body: Record<string, unknown> }
): ReviewResult | null {
  const { method, url, body } = req
  const route = `${method} ${url.pathname}`
  let m: RegExpMatchArray | null

  if (route === "GET /api/review/counts") {
    return { status: 200, body: reviewCounts(rs) }
  }
  if (route === "GET /api/review") {
    const kind = url.searchParams.get("kind") ?? "all"
    const status = url.searchParams.get("status") ?? "open"
    if (!KINDS.has(kind)) return fail(422, "Unknown review kind")
    if (!STATUSES.has(status)) return fail(422, "Unknown review status")
    const limit = Math.max(
      1,
      Math.min(200, Number(url.searchParams.get("limit")) || 50)
    )
    const offset = Math.max(0, Number(url.searchParams.get("cursor")) || 0)
    const rows = rs.items
      .filter(
        (i) =>
          (kind === "all" || i.kind === (kind as MetaReviewKind)) &&
          i.status === (status as MetaReviewStatus)
      )
      .sort((a, b) => b.created_at.localeCompare(a.created_at))
    const page = rows.slice(offset, offset + limit)
    const listing: MetaReviewListing = {
      items: page,
      next_cursor: offset + limit < rows.length ? String(offset + limit) : null,
    }
    return { status: 200, body: listing }
  }
  if ((m = route.match(/^POST \/api\/review\/(\d+)\/(apply|dismiss)$/))) {
    const item = rs.items.find((i) => i.id === Number(m![1]))
    if (!item) return fail(404, "Review item not found")
    if (item.status !== "open") {
      return fail(409, `This item was already ${item.status}.`)
    }
    if (m[2] === "dismiss") {
      item.status = "dismissed"
      return { status: 200, body: { id: item.id, status: item.status } }
    }
    if (item.kind === "drift" && item.actionable === false) {
      return fail(
        409,
        "This item is for information only; there's nothing to apply.",
        "not_actionable"
      )
    }
    const failOnce = rs.artworkFailOnce ?? []
    if (item.kind === "drift" && failOnce.includes(item.id)) {
      rs.artworkFailOnce = failOnce.filter((i) => i !== item.id)
      return fail(
        502,
        "The Cover Art Archive didn't answer.",
        "artwork_fetch_failed"
      )
    }
    if (item.kind === "duplicate") {
      const keep = body.keep_track_id
      const keeper = item.candidates.find((c) => c.track_id === keep)
      if (keeper && !keeper.exists) {
        return fail(
          409,
          "That copy's file is missing from disk. Pick another copy.",
          "keeper_missing"
        )
      }
      if (typeof keep !== "number" || !keeper) {
        return {
          status: 422,
          body: {
            detail: [
              {
                loc: ["body", "keep_track_id"],
                msg: "Pick one of the copies to keep",
                type: "value_error",
              },
            ],
          },
        }
      }
      rs.recycled.push(
        ...item.candidates
          .filter((c) => c.track_id !== keep)
          .map((c) => c.track_id)
      )
    }
    item.status = "applied"
    return { status: 200, body: { id: item.id, status: item.status } }
  }
  if (REVIEW_PATH.test(url.pathname)) {
    return fail(404, `No fake route for ${method} ${url.pathname}`)
  }
  return null
}
