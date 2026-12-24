/**
 * Demo content and the in-browser fake API.
 *
 * - `demoContent` is sample data shown whenever the session says `demo: true`
 *   (backend DEMO_MODE or the dev fake). It never triggers remote requests:
 *   every image lives in public/art/.
 * - `createFakeTransport` stands in for the backend during `npm run dev`
 *   without VITE_API_PROXY. Production builds never include it.
 */
import type {
  AppNotification,
  Approval,
  ArtistDetail,
  ArtistListing,
  ArtistMonitoring,
  ArtistResyncPreview,
  ArtistTidal,
  ArtistUpcoming,
  CalendarRelease,
  CatalogAlbum,
  CatalogArtist,
  CatalogResults,
  DiscoverAddResult,
  DiscoverGrabResult,
  Job,
  JobRun,
  JobsListing,
  LibraryAlbum,
  LibraryArtist,
  LibraryArtistSummary,
  LibraryListing,
  LibrarySummary,
  Limits,
  LoginAccess,
  ProviderLimit,
  ReleaseType as ApiReleaseType,
  ReviewEntry,
  ReviewFile,
  Schedule,
  ServerSettings,
  Session,
  TidalKind,
  TidalStatus,
  Transport,
  User,
  UserPatch,
  WantedRelease,
} from "@/api"
import {
  advanceDiscovery,
  DISCOVERY_PATH,
  handleDiscovery,
  seedDiscovery,
  type DiscoveryHost,
  type DiscoverySimState,
} from "@/demo-discovery"
import {
  advanceImports,
  artistPlays,
  handleListening,
  LISTENING_PATH,
  seedListening,
  type ListeningSimState,
} from "@/demo-listening"
import {
  handleReview,
  REVIEW_PATH,
  seedReview,
  type ReviewSimState,
} from "@/demo-review"
import {
  defaultDiscoveryTuning,
  defaultLibraryMaintenance,
  defaultMetadata,
  validateDiscoveryTuning,
  validateLibraryMaintenance,
  validateMetadata,
} from "@/lib/app-settings"
import { nextRun } from "@/lib/cron"
import { daysFromNow } from "@/lib/format"
import { isThemePreference } from "@/lib/theme"

export type Quality = "HI_RES_LOSSLESS" | "LOSSLESS"

export interface Album {
  id: string
  title: string
  artist: string
  year: number | null
  art: string | null
  tracks: number
  /** Total length in seconds. */
  length?: number
  quality: Quality | (string & {})
  /** e.g. "24-bit / 96 kHz" */
  resolution?: string
  label?: string
  genres: string[]
  mbid?: string
  addedAt?: Date
  addedBy?: string
  sizeBytes?: number
  /** Library row id, TIDAL id and status once the album comes from the API. */
  libraryId?: number
  tidalId?: string | null
  status?: string
  kind?: string
}

export interface QueueItem {
  id: string
  jobId: number
  title: string
  artist: string
  art: string | null
  /** Album dialog id, when the album is known to the library. */
  albumId?: string
  status: "downloading" | "queued" | "paused" | "approval"
  progress: number
  detail: string
  /** Why it is held back or what to know about it; may be empty. */
  warnings?: string[]
  requestedAt: Date
}

export interface HistoryItem {
  id: string
  jobId: number
  title: string
  artist: string
  art: string | null
  albumId?: string
  finishedAt: Date
  detail: string
}

export interface FailedItem {
  id: string
  jobId: number
  title: string
  artist: string
  art: string | null
  albumId?: string
  failedAt: Date
  reason: string
  cancelled: boolean
  /** An admin declined it: terminal, no retry. */
  rejected?: boolean
}

export type ReleaseType = "Album" | "EP" | "Single" | "Reissue"

export interface UpcomingRelease {
  id: string
  title: string
  artist: string
  art: string
  type: ReleaseType
  date: Date
  status: "Announced" | "Polling TIDAL"
}

export interface WantedItem {
  id: string
  albumId: string
  artist: string
  title: string
  year: number | null
  type: string
  status: "Missing" | "Not on TIDAL" | "Queued" | "Downloading"
  tidalId: string | null
}

export interface ReviewItem {
  id: number
  title: string
  artist: string
  album: string
  /** 0-100 */
  confidence: number
}

export interface NotificationItem {
  id: string
  title: string
  body: string
  at: Date
  kind: "download" | "release" | "failure"
}

export interface ArtistSummary {
  id: string
  name: string
  albums: number
  monitored: boolean
  policy: string | null
  tidalId: string | null
  art: string | null
  /** Library row id, for PATCH /api/artists/{id}. */
  libraryId?: number
  releaseTypes?: ApiReleaseType[]
}

const hoursAgo = (h: number) => new Date(Date.now() - h * 3_600_000)

type DemoAlbum = Album & { art: string; year: number; resolution: string }

const album = (a: Omit<DemoAlbum, "art"> & { art?: string }): DemoAlbum => ({
  art: `/art/${a.id}.jpg`,
  ...a,
})

export const albums: DemoAlbum[] = [
  album({
    id: "currents",
    title: "Currents",
    artist: "Tame Impala",
    year: 2015,
    tracks: 13,
    length: 3093,
    quality: "HI_RES_LOSSLESS",
    resolution: "24-bit / 44.1 kHz",
    label: "Modular Recordings",
    genres: ["Psychedelic pop", "Synth-pop"],
    mbid: "08aa7a6c-3e43-4459-87b2-e47faf3a088a",
    sizeBytes: 812_000_000,
  }),
  album({
    id: "in-rainbows",
    title: "In Rainbows",
    artist: "Radiohead",
    year: 2007,
    tracks: 10,
    length: 2556,
    quality: "LOSSLESS",
    resolution: "16-bit / 44.1 kHz",
    label: "XL Recordings",
    genres: ["Art rock"],
    mbid: "6e335887-60ba-38f0-95af-fae7774336bf",
    addedAt: hoursAgo(2),
    addedBy: "Alex",
    sizeBytes: 301_000_000,
  }),
  album({
    id: "flower-boy",
    title: "Flower Boy",
    artist: "Tyler, The Creator",
    year: 2017,
    tracks: 14,
    length: 2791,
    quality: "LOSSLESS",
    resolution: "16-bit / 44.1 kHz",
    label: "Columbia",
    genres: ["Hip hop", "Neo soul"],
    mbid: "e248e931-c26c-4c94-aba2-2f89ce583901",
    addedAt: hoursAgo(5),
    addedBy: "Jordan",
    sizeBytes: 334_000_000,
  }),
  album({
    id: "mordechai",
    title: "Mordechai",
    artist: "Khruangbin",
    year: 2020,
    tracks: 10,
    length: 2753,
    quality: "HI_RES_LOSSLESS",
    resolution: "24-bit / 96 kHz",
    label: "Dead Oceans",
    genres: ["Psychedelic funk"],
    mbid: "53e6ec80-ddc7-4db8-80f8-5e081545c856",
    addedAt: hoursAgo(9),
    addedBy: "Discovery",
    sizeBytes: 1_120_000_000,
  }),
  album({
    id: "dreamland",
    title: "Dreamland",
    artist: "Glass Animals",
    year: 2020,
    tracks: 16,
    length: 2614,
    quality: "HI_RES_LOSSLESS",
    resolution: "24-bit / 44.1 kHz",
    label: "Wolf Tone",
    genres: ["Indie pop"],
    mbid: "1ccd441a-a906-4773-8e72-e4055732a784",
    addedAt: hoursAgo(26),
    addedBy: "Riley",
    sizeBytes: 698_000_000,
  }),
  album({
    id: "suddenly",
    title: "Suddenly",
    artist: "Caribou",
    year: 2020,
    tracks: 12,
    length: 2643,
    quality: "HI_RES_LOSSLESS",
    resolution: "24-bit / 44.1 kHz",
    label: "City Slang",
    genres: ["Electronic"],
    mbid: "975b39ae-77fa-4b6e-b1fc-e981b4c62f1c",
    addedAt: hoursAgo(31),
    addedBy: "Alex",
    sizeBytes: 705_000_000,
  }),
  album({
    id: "multi-love",
    title: "Multi-Love",
    artist: "Unknown Mortal Orchestra",
    year: 2015,
    tracks: 9,
    length: 2476,
    quality: "LOSSLESS",
    resolution: "16-bit / 44.1 kHz",
    label: "Jagjaguwar",
    genres: ["Psychedelic soul"],
    mbid: "92bb3a03-b694-43b2-95b4-7c6e61aab422",
    addedAt: hoursAgo(50),
    addedBy: "Jordan",
    sizeBytes: 289_000_000,
  }),
  album({
    id: "ram",
    title: "Random Access Memories",
    artist: "Daft Punk",
    year: 2013,
    tracks: 13,
    length: 4467,
    quality: "HI_RES_LOSSLESS",
    resolution: "24-bit / 88.2 kHz",
    label: "Columbia",
    genres: ["Disco", "Electronic"],
    mbid: "aa997ea0-2936-40bd-884d-3af8a0e064dc",
    sizeBytes: 1_610_000_000,
  }),
  album({
    id: "blonde",
    title: "Blonde",
    artist: "Frank Ocean",
    year: 2016,
    tracks: 17,
    length: 3604,
    quality: "LOSSLESS",
    resolution: "16-bit / 44.1 kHz",
    label: "Boys Don't Cry",
    genres: ["R&B"],
    mbid: "0da340a0-6ad7-4fc2-a272-6f94393a7831",
    sizeBytes: 402_000_000,
  }),
  album({
    id: "gkmc",
    title: "good kid, m.A.A.d city",
    artist: "Kendrick Lamar",
    year: 2012,
    tracks: 12,
    length: 4106,
    quality: "LOSSLESS",
    resolution: "16-bit / 44.1 kHz",
    label: "Top Dawg Entertainment",
    genres: ["Hip hop"],
    mbid: "499c19c8-0dab-4824-884b-6191d145e95b",
    sizeBytes: 466_000_000,
  }),
  album({
    id: "punisher",
    title: "Punisher",
    artist: "Phoebe Bridgers",
    year: 2020,
    tracks: 11,
    length: 2427,
    quality: "HI_RES_LOSSLESS",
    resolution: "24-bit / 48 kHz",
    label: "Dead Oceans",
    genres: ["Indie folk"],
    mbid: "cf75fd5a-ca84-4371-94d7-27410360f06b",
    sizeBytes: 731_000_000,
  }),
  album({
    id: "rumours",
    title: "Rumours",
    artist: "Fleetwood Mac",
    year: 1977,
    tracks: 11,
    length: 2368,
    quality: "HI_RES_LOSSLESS",
    resolution: "24-bit / 96 kHz",
    label: "Warner Records",
    genres: ["Soft rock"],
    mbid: "416bb5e5-c7d1-3977-8fd7-7c9daf6c2be6",
    sizeBytes: 954_000_000,
  }),
  album({
    id: "oracular-spectacular",
    title: "Oracular Spectacular",
    artist: "MGMT",
    year: 2007,
    tracks: 10,
    length: 2442,
    quality: "LOSSLESS",
    resolution: "16-bit / 44.1 kHz",
    label: "Columbia",
    genres: ["Neo-psychedelia"],
    mbid: "f7da2770-bf72-3dea-8904-ff6135822724",
    sizeBytes: 284_000_000,
  }),
  album({
    id: "salad-days",
    title: "Salad Days",
    artist: "Mac DeMarco",
    year: 2014,
    tracks: 11,
    length: 2063,
    quality: "LOSSLESS",
    resolution: "16-bit / 44.1 kHz",
    label: "Captured Tracks",
    genres: ["Jangle pop"],
    mbid: "99c195d6-0247-48d0-83ab-640ecca7a74f",
    sizeBytes: 236_000_000,
  }),
  album({
    id: "i-i",
    title: "i,i",
    artist: "Bon Iver",
    year: 2019,
    tracks: 13,
    length: 2370,
    quality: "HI_RES_LOSSLESS",
    resolution: "24-bit / 48 kHz",
    label: "Jagjaguwar",
    genres: ["Indie folk"],
    mbid: "e53d381a-3b37-4154-9a6e-7d343b3e182e",
    sizeBytes: 712_000_000,
  }),
  album({
    id: "99-9",
    title: "99.9%",
    artist: "KAYTRANADA",
    year: 2016,
    tracks: 15,
    length: 3664,
    quality: "LOSSLESS",
    resolution: "16-bit / 44.1 kHz",
    label: "XL Recordings",
    genres: ["House", "R&B"],
    mbid: "2f915251-f0f3-4a08-9f31-4f3cbcfcbf3b",
    sizeBytes: 421_000_000,
  }),
  album({
    id: "simbi",
    title: "Sometimes I Might Be Introvert",
    artist: "Little Simz",
    year: 2021,
    tracks: 19,
    length: 3930,
    quality: "HI_RES_LOSSLESS",
    resolution: "24-bit / 44.1 kHz",
    label: "Age 101",
    genres: ["Hip hop"],
    mbid: "e95de3f4-84db-4d24-8d06-fd970576a6ef",
    sizeBytes: 1_030_000_000,
  }),
  album({
    id: "actual-life-3",
    title: "Actual Life 3",
    artist: "Fred again..",
    year: 2022,
    tracks: 14,
    length: 2510,
    quality: "HI_RES_LOSSLESS",
    resolution: "24-bit / 44.1 kHz",
    label: "Atlantic",
    genres: ["Electronic"],
    mbid: "fd4a7d8c-1bf1-4906-a46c-1ef2e64b6eaf",
    sizeBytes: 668_000_000,
  }),
]

const albumIndex = new Map(albums.map((a) => [a.id, a]))

export function getAlbum(id: string) {
  const found = albumIndex.get(id)
  if (!found) throw new Error(`Unknown demo album ${id}`)
  return found
}

/** Real track list for the hero album, so the detail view feels complete. */
export const tracklists: Record<string, { title: string; length: number }[]> = {
  currents: [
    { title: "Let It Happen", length: 467 },
    { title: "Nangs", length: 107 },
    { title: "The Moment", length: 255 },
    { title: "Yes I'm Changing", length: 270 },
    { title: "Eventually", length: 318 },
    { title: "Gossip", length: 55 },
    { title: "The Less I Know the Better", length: 216 },
    { title: "Past Life", length: 228 },
    { title: "Disciples", length: 108 },
    { title: "'Cause I'm a Man", length: 241 },
    { title: "Reality in Motion", length: 252 },
    { title: "Love/Paranoia", length: 185 },
    { title: "New Person, Same Old Mistakes", length: 361 },
  ],
}

const recentIds = [
  "in-rainbows",
  "flower-boy",
  "mordechai",
  "dreamland",
  "suddenly",
  "multi-love",
]

export interface DashboardContent {
  recent: Album[]
  /** Albums in the library (not wanted or in flight). */
  library: Album[]
  /** Every album the client knows, for the album dialog. */
  albums: Album[]
  artists: ArtistSummary[]
  queue: QueueItem[]
  history: HistoryItem[]
  failed: FailedItem[]
  upcoming: UpcomingRelease[]
  wanted: WantedItem[]
  review: ReviewItem[]
  jobs: Job[]
  notifications: NotificationItem[]
}

/** What a fresh production install shows before anything is imported. */
export const emptyContent: DashboardContent = {
  recent: [],
  library: [],
  albums: [],
  artists: [],
  queue: [],
  history: [],
  failed: [],
  upcoming: [],
  wanted: [],
  review: [],
  jobs: [],
  notifications: [],
}

/**
 * Static demo extras: things with no API yet (the M1-era upcoming list).
 * Discovery has its own simulation in src/demo-discovery.ts. Library,
 * downloads and jobs come from the simulated library below so demo actions
 * have real effects.
 */
function buildDemoContent(): DashboardContent {
  return {
    ...emptyContent,
    recent: recentIds.map(getAlbum),
    upcoming: [
      {
        id: "u1",
        title: "Once Twice Melody (Anniversary Edition)",
        artist: "Beach House",
        art: "/art/once-twice-melody.jpg",
        type: "Reissue",
        date: daysFromNow(2),
        status: "Polling TIDAL",
      },
      {
        id: "u2",
        title: "Women in Music Pt. III (Expanded)",
        artist: "HAIM",
        art: "/art/wimpiii.jpg",
        type: "Album",
        date: daysFromNow(6),
        status: "Announced",
      },
      {
        id: "u3",
        title: "Outer Peace (Deluxe)",
        artist: "Toro y Moi",
        art: "/art/outer-peace.jpg",
        type: "Album",
        date: daysFromNow(13),
        status: "Announced",
      },
      {
        id: "u4",
        title: "Salad Days (10th Anniversary)",
        artist: "Mac DeMarco",
        art: "/art/salad-days.jpg",
        type: "Reissue",
        date: daysFromNow(24),
        status: "Announced",
      },
    ],
    notifications: [
      {
        id: "n1",
        title: "In Rainbows downloaded",
        body: "10 tracks · FLAC · added to Plex",
        at: hoursAgo(2),
        kind: "download",
      },
      {
        id: "n2",
        title: "New release found",
        body: "Beach House · Once Twice Melody (Anniversary Edition)",
        at: hoursAgo(7),
        kind: "release",
      },
      {
        id: "n3",
        title: "Link health check failed",
        body: "Last.fm did not respond. Retrying next hour.",
        at: hoursAgo(0.6),
        kind: "failure",
      },
    ],
  }
}

export const demoContent: DashboardContent = buildDemoContent()

/* ------------------------------------------------------------------------ */
/* Simulated library, catalog, downloads and jobs                           */
/* ------------------------------------------------------------------------ */

/**
 * An HTTP-shaped stand-in for the M1 library endpoints. Demo sessions use it
 * client-side (seeded with the sample household), and the dev fake API uses
 * it for the empty scenario. State lives in sessionStorage, so actions
 * survive navigation and reloads, and nothing ever leaves the browser.
 */
/**
 * "backlog" is a small imported library with more review rows than albums,
 * so albums and review run out on different pages.
 */
export type LibrarySeed = "demo" | "empty" | "backlog"
export const DEMO_LIBRARY_KEY = "musicbuddy.demo-library"
export const FAKE_LIBRARY_KEY = "musicbuddy.fake-library"

export interface LibrarySimState {
  version: 7
  nextId: number
  imported: boolean
  /** Only the shared download account uses the paste-to-finish sign-in. */
  tidal: TidalStatus & { pending: "download" | null }
  artists: LibraryArtist[]
  albums: LibraryAlbum[]
  review: ReviewEntry[]
  jobs: SimJob[]
  /** M2: calendar, notifications, approvals, quotas and server settings. */
  releases: SimRelease[]
  notifications: SimNotification[]
  approvals: SimApproval[]
  settings: ServerSettings
  /** Calendar feed token per user id; null once revoked or never made. */
  feeds: Record<string, string | null>
  members: Record<string, Required<Omit<UserPatch, "plex_login_granted">>>
  /**
   * Admin sign-in grants for Plex listening profiles, by user id. Missing
   * means the household default; optional so older saved state still loads.
   */
  loginGrants?: Record<string, boolean>
  /** Disabled people by user id; login changes for them answer 409. */
  disabledUsers?: Record<string, boolean>
  /** What each member added this week: artist add times and GB queued. */
  usage: Record<string, { artists: string[]; gb: number }>
  providers: ProviderLimit[]
  /** M3: listening history, now playing, tokens, relays, Plex accounts. */
  listening: ListeningSimState
  /** M4: discovery feedback, preferences, refreshes and auto-adds. */
  discovery: DiscoverySimState
  /** M5: tag differences and duplicates waiting for an admin. */
  metaReview: ReviewSimState
  /**
   * When monitoring started, by artist id ("future" policies only take
   * releases after it). Optional so older saved state still loads; artists
   * monitored before it was kept count from DEMO_MONITOR_START.
   */
  monitoredSince?: Record<string, string>
}

/** A calendar release plus who in the household follows the artist. */
export type SimRelease = CalendarRelease & { user_ids: number[] }
export type SimNotification = AppNotification & { user_id: number }
export type SimApproval = Approval & {
  target:
    | { type: "download"; job_id: number }
    | {
        type: "artist"
        tidal_id: string | null
        name: string
        /** Set when a member asked to monitor an artist already in the library. */
        artist_id?: number
        policy?: string
        release_types?: ApiReleaseType[]
      }
}

/** Seeded jobs (and those without an owner) belong to the demo admin. */
const SEED_OWNER = 1

/**
 * A job plus who asked for it (members only see their own, as on a server)
 * and, once it has any, its attempt history for GET /api/jobs/{id}/runs.
 */
export type SimJob = Job & {
  user_id?: number
  runs?: JobRun[]
  /** Runs before the latest manual retry; attempts restart after them. */
  retry_base?: number
}

interface CatalogEntry extends CatalogAlbum {
  tracks: number
  quality: string
}

const extraCatalog = [
  ["volcano", "Volcano", "Jungle", 2023, 14],
  ["oncle-jazz", "Oncle Jazz", "Men I Trust", 2019, 24],
  ["parcels", "Parcels", "Parcels", 2018, 12],
  ["jinx", "Jinx", "Crumb", 2019, 10],
  ["once-twice-melody", "Once Twice Melody", "Beach House", 2022, 18],
  ["wimpiii", "Women in Music Pt. III", "HAIM", 2020, 16],
  ["outer-peace", "Outer Peace", "Toro y Moi", 2019, 10],
] as const

/** Releases TIDAL has but the demo has no cover art for. */
const coverlessCatalog = [
  ["Lonerism", "Tame Impala", 2012, 12],
  ["The Slow Rush", "Tame Impala", 2020, 12],
  ["Con Todo El Mundo", "Khruangbin", 2018, 10],
  ["Innerspeaker", "Tame Impala", 2010, 11],
  ["Songs from the Hayloft", "Marigold Choir", 2016, 11],
] as const

function buildCatalog() {
  const rows: Omit<CatalogEntry, "id" | "artist_id">[] = [
    ...albums.map((a) => ({
      title: a.title,
      artist: a.artist,
      cover: a.art,
      date: `${a.year}-01-01`,
      kind: "ALBUM",
      tracks: a.tracks,
      quality: String(a.quality),
    })),
    ...extraCatalog.map(([slug, title, artist, year, tracks]) => ({
      title,
      artist,
      cover: `/art/${slug}.jpg`,
      date: `${year}-01-01`,
      kind: "ALBUM",
      tracks,
      quality: "LOSSLESS",
    })),
    ...coverlessCatalog.map(([title, artist, year, tracks]) => ({
      title,
      artist,
      cover: null,
      date: `${year}-01-01`,
      kind: "ALBUM",
      tracks,
      quality: "LOSSLESS",
    })),
  ]
  const artistIds = new Map<string, string>()
  for (const row of rows) {
    if (!artistIds.has(row.artist)) {
      artistIds.set(row.artist, String(3_100 + artistIds.size * 7))
    }
  }
  const catalogAlbums: CatalogEntry[] = rows.map((row, i) => ({
    ...row,
    id: String(77_000 + i * 13),
    artist_id: artistIds.get(row.artist)!,
  }))
  const catalogArtists: CatalogArtist[] = [...artistIds].map(([name, id]) => ({
    id,
    name,
  }))
  return { albums: catalogAlbums, artists: catalogArtists }
}

export const demoCatalog = buildCatalog()

const catalogByTitle = (title: string) =>
  demoCatalog.albums.find((a) => a.title === title)

const iso = (hoursBack: number, from = Date.now()) =>
  new Date(from - hoursBack * 3_600_000).toISOString()

export const downloadTitle = (artist: string, title: string) =>
  `${artist} – ${title}`

export const DEFAULT_RELEASE_TYPES: ApiReleaseType[] = ["album", "ep", "single"]

/** The server's defaults (backend core/settings_store.py AppSettings). */
export function defaultSettings(): ServerSettings {
  return {
    musicbrainz_rps: 1,
    tidal_rps: 2,
    tidal_burst: 5,
    lastfm_rps: 1,
    download_concurrency: 1,
    track_pause_s: [2, 8],
    album_pause_s: [30, 90],
    bandwidth_mb_s: 20,
    daily_tracks: 500,
    daily_gb: 25,
    disk_min_free_pct: 10,
    quiet_hours_start: null,
    quiet_hours_end: null,
    timezone: "UTC",
    // DEFAULT_SCHEDULES
    schedules: {
      plex_poll: "*/10 * * * *",
      plex_accounts_sync: "15 3 * * *",
      plex_library_map: "45 3 * * *",
      release_check: "0 */6 * * *",
      discovery: "0 3 * * *",
      discography_sync: "0 2 * * *",
      metadata_verify: "0 4 * * *",
      quality_scan: "0 5 * * 0",
      link_health: "0 * * * *",
      recycle_purge: "30 4 * * *",
      listen_match: "*/30 * * * *",
    },
    apprise_urls: [],
    singles_policy: "replace",
    standard_only: false,
    allow_lossy: false,
    auto_download: true,
    recycle_days: 14,
    // Also db/music.py REVIEW_THRESHOLD.
    review_threshold: 0.9,
    metadata: defaultMetadata(),
    library: defaultLibraryMaintenance(),
    discovery: defaultDiscoveryTuning(),
  }
}

function emptyLibraryState(): LibrarySimState {
  return {
    version: 7,
    nextId: 1,
    imported: false,
    tidal: {
      configured: true,
      personal: false,
      download: false,
      pending: null,
    },
    artists: [],
    albums: [],
    review: [],
    jobs: [],
    releases: [],
    notifications: [],
    approvals: [],
    settings: defaultSettings(),
    feeds: {},
    members: {},
    usage: {},
    providers: [
      { provider: "tidal", blocked_until: null, consecutive_429: 0 },
      { provider: "musicbrainz", blocked_until: null, consecutive_429: 0 },
      { provider: "lastfm", blocked_until: null, consecutive_429: 0 },
    ],
    listening: seedListening("empty"),
    discovery: seedDiscovery("empty"),
    metaReview: seedReview("empty"),
  }
}

/** Adds (or finds) a library artist for a catalog artist. */
function ensureArtist(
  state: LibrarySimState,
  name: string,
  monitored: boolean
): LibraryArtist {
  const existing = state.artists.find((a) => a.name === name)
  if (existing) return existing
  const tidalId = demoCatalog.artists.find((a) => a.name === name)?.id ?? null
  const artist: LibraryArtist = {
    id: state.nextId++,
    name,
    tidal_id: tidalId,
    monitored,
    policy: "all",
    release_types: [...DEFAULT_RELEASE_TYPES],
  }
  state.artists.push(artist)
  return artist
}

function addAlbum(
  state: LibrarySimState,
  entry: Omit<LibraryAlbum, "id" | "artist_id">
): LibraryAlbum {
  const artist = ensureArtist(state, entry.artist, false)
  const row: LibraryAlbum = {
    ...entry,
    id: state.nextId++,
    artist_id: artist.id,
  }
  state.albums.push(row)
  return row
}

function albumFromCatalog(
  entry: CatalogEntry,
  status: string
): Omit<LibraryAlbum, "id" | "artist_id"> {
  return {
    title: entry.title,
    artist: entry.artist,
    tidal_id: entry.id,
    cover: entry.cover,
    date: entry.date,
    kind: entry.kind,
    status,
    tracks: entry.tracks,
    quality: entry.quality,
  }
}

function addJob(
  state: LibrarySimState,
  job: Omit<SimJob, "id" | "error" | "finished_at"> &
    Partial<Pick<Job, "error" | "finished_at">>
): SimJob {
  const row: SimJob = {
    error: null,
    finished_at: null,
    ...job,
    id: state.nextId++,
  }
  state.jobs.push(row)
  return row
}

/** Imports the sample library (as the first import of a real server would). */
function importSampleLibrary(state: LibrarySimState, monitoredAll: boolean) {
  const inFlight = new Set(["i-i", "99-9", "simbi", "actual-life-3"])
  for (const a of albums) {
    if (inFlight.has(a.id)) continue
    const entry = catalogByTitle(a.title)!
    ensureArtist(
      state,
      a.artist,
      monitoredAll && !["Fleetwood Mac", "Daft Punk"].includes(a.artist)
    )
    addAlbum(state, albumFromCatalog(entry, "present"))
  }
  const review: [string, string, string, number][] = [
    ["Kids", "MGMT", "Oracular Spectacular", 0.71],
    ["Go Your Own Way", "Fleetwood Mac", "Rumours", 0.64],
    ["Get Lucky (Radio Edit)", "Daft Punk", "Random Access Memories", 0.58],
  ]
  for (const [title, artist, album, confidence] of review) {
    state.review.push({ id: state.nextId++, title, artist, album, confidence })
  }
  state.imported = true
}

function demoLibraryState(now = Date.now()): LibrarySimState {
  const state = emptyLibraryState()
  state.tidal = {
    configured: true,
    personal: true,
    download: true,
    pending: null,
  }
  addJob(state, {
    kind: "import",
    title: "Library import",
    status: "done",
    progress: 100,
    created_at: iso(30, now),
    finished_at: iso(29.2, now),
  })
  importSampleLibrary(state, true)

  // Wanted releases from monitored artists, one TIDAL doesn't carry.
  for (const title of ["Lonerism", "The Slow Rush", "Con Todo El Mundo"]) {
    addAlbum(state, albumFromCatalog(catalogByTitle(title)!, "wanted"))
  }
  addAlbum(state, {
    title: "Our Love",
    artist: "Caribou",
    tidal_id: null,
    cover: null,
    date: "2014-01-01",
    kind: "ALBUM",
    status: "wanted",
    tracks: 10,
    quality: "LOSSLESS",
  })

  const download = (
    title: string,
    status: string,
    hours: number,
    extra: Partial<SimJob> = {}
  ) => {
    const entry = catalogByTitle(title)!
    const albumStatus =
      status === "running"
        ? "downloading"
        : status === "done"
          ? "present"
          : status
    if (!state.albums.some((a) => a.tidal_id === entry.id)) {
      addAlbum(state, albumFromCatalog(entry, albumStatus))
    }
    addJob(state, {
      kind: "download",
      title: downloadTitle(entry.artist, entry.title),
      status,
      progress: status === "done" ? 100 : 0,
      created_at: iso(hours, now),
      finished_at: status === "done" ? iso(hours - 0.2, now) : null,
      ...extra,
    })
  }
  download("In Rainbows", "done", 2.3)
  download("Flower Boy", "done", 5.3)
  download("Mordechai", "done", 9.3)
  download("Dreamland", "done", 26.3, {
    attempts: 2,
    warnings: ["Track 9 was only available in 16-bit; kept the lossless copy."],
    started_at: iso(26.3, now),
    runs: [
      {
        attempt: 1,
        status: "deferred",
        error: "Quiet hours (23:00–07:00). Next try after they end.",
        started_at: iso(26.3, now),
        finished_at: iso(26.3, now),
      },
      {
        attempt: 2,
        status: "done",
        error: null,
        started_at: iso(26.2, now),
        finished_at: iso(26.1, now),
      },
    ],
  })
  download("Suddenly", "done", 31.3)
  download("Jinx", "failed", 52, {
    attempts: 3,
    error:
      "TIDAL returned HTTP 429 three times in a row, so downloads paused for 6 h. Retry when you are ready.",
    started_at: iso(52, now),
    finished_at: iso(51.8, now),
    runs: [
      {
        attempt: 1,
        status: "failed",
        error: "TIDAL returned HTTP 429 (rate limited).",
        started_at: iso(52, now),
        finished_at: iso(52, now),
      },
      {
        attempt: 2,
        status: "deferred",
        error: "Daily track cap reached. Waiting for tomorrow.",
        started_at: iso(51.95, now),
        finished_at: iso(51.95, now),
      },
      {
        attempt: 3,
        status: "failed",
        error:
          "TIDAL returned HTTP 429 three times in a row, so downloads paused for 6 h.",
        started_at: iso(51.85, now),
        finished_at: iso(51.8, now),
      },
    ],
  })
  download("Actual Life 3", "queued", 0.3)
  download("99.9%", "queued", 0.4)
  // Held back by the daily cap: still queued, with the next try ahead.
  download("Sometimes I Might Be Introvert", "queued", 0.5, {
    attempts: 1,
    next_run: new Date(now + 5 * 3_600_000).toISOString(),
    warnings: ["Daily track cap reached. Downloads resume tomorrow."],
    runs: [
      {
        attempt: 1,
        status: "deferred",
        error: "Daily track cap reached. Downloads resume tomorrow.",
        started_at: iso(0.2, now),
        finished_at: iso(0.2, now),
      },
    ],
  })
  download("i,i", "running", 0.6, { progress: 64, priority: 8 })

  addJob(state, {
    kind: "metadata_verify",
    title: "Metadata verify",
    status: "done",
    progress: 100,
    created_at: iso(10, now),
    finished_at: iso(9.9, now),
  })
  addJob(state, {
    kind: "link_health",
    title: "Link health",
    status: "failed",
    progress: 0,
    error: "Last.fm did not respond. Retrying next hour.",
    created_at: iso(0.6, now),
    finished_at: iso(0.6, now),
  })
  addJob(state, {
    kind: "discography_sync",
    title: "Discography sync",
    status: "running",
    progress: 40,
    created_at: iso(0.05, now),
    started_at: iso(0.03, now),
    // Failed twice, then retried: the server's attempt count starts over
    // at 1 for the running try.
    attempts: 1,
    warnings: [
      "MusicBrainz answered 503 for Fleetwood Mac; retried after 30 s.",
      "Daft Punk has 4 releases TIDAL doesn't carry; they stay wanted.",
      "Crumb's discography changed since the last sync (2 new singles), so the release calendar was rebuilt from scratch.",
    ],
    retry_base: 2,
    runs: [
      {
        attempt: 1,
        status: "failed",
        error: "MusicBrainz returned HTTP 503 (service unavailable).",
        started_at: iso(0.05, now),
        finished_at: iso(0.05, now),
      },
      {
        attempt: 2,
        status: "failed",
        error: "MusicBrainz returned HTTP 503 again; giving up for now.",
        started_at: iso(0.045, now),
        finished_at: iso(0.04, now),
      },
    ],
  })
  addJob(state, {
    kind: "recycle_purge",
    title: "Recycle purge",
    status: "queued",
    progress: 0,
    created_at: iso(0.01, now),
  })
  seedMonitoring(state, now)
  state.listening = seedListening("demo", now)
  state.discovery = seedDiscovery("demo", now)
  state.metaReview = seedReview(
    "demo",
    (title) => state.albums.find((a) => a.title === title),
    now
  )
  seedArtistShelf(state)
  return state
}

/**
 * Made-up artists from the Plex import with nothing matched yet, so the
 * Artists tab has more than one page. Names share no words with the real
 * sample artists, so catalog and library searches stay as they were.
 */
const SHELF_ARTISTS = [
  "Amber Static",
  "Aurora Lanes",
  "Basement Comets",
  "Birch Tapes",
  "Cassette Gardens",
  "Cedar Smoke",
  "Coral Telephone",
  "Copper Moth",
  "Desert Echo",
  "Dove Street",
  "Ember Fields",
  "Fern Theory",
  "Gold Harbor",
  "Gentle Riot",
  "Harbor Lights Ensemble",
  "Hollow Pines",
  "Indigo Wires",
  "Ivory Tides",
  "Juniper Static",
  "Kite Assembly",
  "Lantern Bay",
  "Lilac Engine",
  "Marble Sea",
  "Moonlit Arcade",
  "Neon Orchard",
  "Night Bus Radio",
  "Northern Quilt",
  "Olive Season",
  "Opal Driver",
  "Paper Satellites",
  "Quiet Atlas",
  "Rosewater Union",
  "Saffron Days",
  "Silver Ferns",
  "Slow Meadow",
  "Teal Horizon",
  "Velvet Arcade",
  "Willow Frequency",
  "Yellow Kites",
  "Zephyr Lane",
]

/** The one sample artist TIDAL has never matched (no tidal_id). */
export const UNLINKED_DEMO_ARTIST = "Marigold Choir"

function seedArtistShelf(state: LibrarySimState) {
  SHELF_ARTISTS.forEach((name, i) => {
    state.artists.push({
      id: state.nextId++,
      name,
      tidal_id: String(5_000 + i * 11),
      monitored: false,
      policy: "all",
      release_types: [...DEFAULT_RELEASE_TYPES],
    })
  })
  const artist: LibraryArtist = {
    id: state.nextId++,
    name: UNLINKED_DEMO_ARTIST,
    tidal_id: null,
    monitored: false,
    policy: "all",
    release_types: [...DEFAULT_RELEASE_TYPES],
  }
  state.artists.push(artist)
  state.albums.push({
    id: state.nextId++,
    title: "Songs from the Hayloft",
    artist: artist.name,
    artist_id: artist.id,
    tidal_id: null,
    cover: null,
    date: "2016-05-20",
    kind: "ALBUM",
    status: "present",
    tracks: 11,
    quality: "LOSSLESS",
  })
}

interface DemoArtistExtras {
  /** A local stand-in for the TIDAL artist photo (the demo never fetches). */
  image?: string
  bio: string
  tracks: [title: string, album: string | null, seconds: number][]
}

/** What TIDAL would say about a few sample artists (written for the demo). */
const DEMO_ARTIST_EXTRAS: Record<string, DemoArtistExtras> = {
  "Tame Impala": {
    image: "/art/currents.jpg",
    bio: "Tame Impala began as a bedroom recording project in Perth and grew into one of the defining psychedelic pop acts of its era. In the studio it is essentially one person writing, playing and producing nearly everything, layering fuzzed guitars, phased drums and analog synths into songs about change, doubt and moving on. On stage it becomes a full band with a light show to match. Early records leaned on sixties-style guitar haze; later ones traded much of the fuzz for disco basslines, glossy keyboards and dance-floor tempos, without losing the melancholy at the center of the songs.",
    tracks: [
      ["The Less I Know the Better", "Currents", 216],
      ["Let It Happen", "Currents", 467],
      ["Borderline", "The Slow Rush", 237],
      ["New Person, Same Old Mistakes", "Currents", 361],
      ["Feels Like We Only Go Backwards", "Lonerism", 193],
      ["Elephant", "Lonerism", 211],
    ],
  },
  Khruangbin: {
    image: "/art/mordechai.jpg",
    bio: "A Texas trio built around bass, guitar and drums, Khruangbin blends surf guitar, dub space and funk grooves with sounds from records collected all over the world. Most of their songs are instrumental and unhurried, and the few vocals tend to arrive as murmured harmonies.",
    tracks: [
      ["Time (You and I)", "Mordechai", 232],
      ["Maria También", "Con Todo El Mundo", 197],
      ["People Everywhere (Still Alive)", null, 258],
      ["So We Won't Forget", "Mordechai", 214],
    ],
  },
  Radiohead: {
    bio: "An English band from Oxfordshire that went from guitar anthems to electronic experiments and back again, Radiohead are known for restless reinvention and for releasing albums on their own terms.",
    tracks: [
      ["Weird Fishes/Arpeggi", "In Rainbows", 318],
      ["Reckoner", "In Rainbows", 290],
      ["Nude", "In Rainbows", 255],
      ["House of Cards", "In Rainbows", 328],
      ["Jigsaw Falling into Place", "In Rainbows", 249],
    ],
  },
  Caribou: {
    bio: "The main project of a Canadian producer with a mathematics doctorate, Caribou turns warm, hand-played sounds into dance music that feels intimate rather than loud.",
    tracks: [
      ["Never Come Back", "Suddenly", 302],
      ["Home", "Suddenly", 253],
      ["You and I", "Suddenly", 283],
    ],
  },
  "Beach House": {
    bio: "A Baltimore duo making slow, reverb-soaked dream pop, Beach House build songs from organ drones, drum machines and a voice that seems to hover over everything.",
    tracks: [
      ["Space Song", null, 320],
      ["Once Twice Melody", "Once Twice Melody", 289],
      ["Superstar", "Once Twice Melody", 361],
    ],
  },
  "Glass Animals": {
    tracks: [
      ["Heat Waves", "Dreamland", 238],
      ["Tangerine", "Dreamland", 213],
      ["Your Love (Déjà Vu)", "Dreamland", 236],
    ],
    bio: "An Oxford band that pairs wonky, sample-heavy production with hooks big enough for stadiums.",
  },
}

/** GET /api/library/artists rows: owned album count and a cover. */
function artistSummary(state: LibrarySimState, artist: LibraryArtist) {
  const theirs = state.albums.filter((a) => a.artist_id === artist.id)
  const owned = theirs.filter((a) => !NOT_OWNED.has(a.status))
  return {
    id: artist.id,
    name: artist.name,
    tidal_id: artist.tidal_id,
    mbid: null,
    monitored: artist.monitored,
    policy: artist.policy,
    release_types: artist.release_types ?? [...DEFAULT_RELEASE_TYPES],
    albums: owned.length,
    cover:
      owned.find((a) => a.cover)?.cover ??
      theirs.find((a) => a.cover)?.cover ??
      null,
  } satisfies LibraryArtistSummary
}

/**
 * GET /api/library/summary, from the same rules as the listings: owned
 * albums as on artist rows, the wanted list as GET /api/wanted, review as
 * GET /api/library, upcoming as each artist page.
 */
export function librarySummary(state: LibrarySimState): LibrarySummary {
  const owned = state.albums.filter((a) => !NOT_OWNED.has(a.status))
  const by_kind: Record<string, number> = {}
  for (const a of owned) {
    const kind = a.kind.toLowerCase()
    by_kind[kind] = (by_kind[kind] ?? 0) + 1
  }
  const monitored = new Set(
    state.artists.filter((a) => a.monitored).map((a) => a.id)
  )
  const wanted = state.albums.filter((a) => onWantedList(a, monitored))
  // Like the server: total is the Wanted list exactly, while each bucket
  // counts monitored artists' albums in that status, so the buckets need
  // not add up to total.
  const bucket = (...statuses: string[]) =>
    state.albums.filter(
      (a) => statuses.includes(a.status) && monitored.has(a.artist_id)
    ).length
  const ownerIds = new Set(owned.map((a) => a.artist_id))
  const today = dayISO(new Date())
  return {
    artists: {
      total: state.artists.length,
      monitored: monitored.size,
      in_library: state.artists.filter((a) => ownerIds.has(a.id)).length,
    },
    albums: {
      owned: owned.length,
      tracks: owned.reduce((n, a) => n + a.tracks, 0),
      artists: ownerIds.size,
      by_kind,
    },
    wanted: {
      total: wanted.length,
      wanted: bucket("wanted", "missing"),
      queued: bucket("queued"),
      downloading: bucket("downloading"),
      failed: bucket("failed"),
      artists: new Set(wanted.map((a) => a.artist_id)).size,
    },
    upcoming: {
      total: state.releases.filter(
        (r) =>
          r.date >= today && state.artists.some((a) => a.id === r.artist_id)
      ).length,
    },
    review: { open: state.review.length },
  }
}

/** Whether GET /api/wanted lists this album. */
function onWantedList(a: LibraryAlbum, monitored: Set<number>) {
  return (
    ["queued", "downloading", "pending_approval"].includes(a.status) ||
    (["wanted", "missing"].includes(a.status) && monitored.has(a.artist_id))
  )
}

/** Album statuses that are not (yet) in the library. */
const NOT_OWNED = new Set([
  "wanted",
  "missing",
  "queued",
  "downloading",
  "failed",
  "skipped",
  "unavailable",
  "pending_approval",
])

const MISSING = new Set([
  "wanted",
  "missing",
  "queued",
  "downloading",
  "failed",
  "pending_approval",
])

function artistTidal(artist: LibraryArtist): ArtistTidal {
  if (!artist.tidal_id) {
    return {
      linked: false,
      image: null,
      bio: null,
      top_tracks: [],
      tidal_url: null,
    }
  }
  // Extras follow the linked TIDAL id, even when its name differs from the
  // library display name; the library name itself is never changed here.
  const linked = demoCatalog.artists.find((a) => a.id === artist.tidal_id)
  const extras = linked
    ? DEMO_ARTIST_EXTRAS[linked.name]
    : DEMO_ARTIST_EXTRAS[artist.name]
  return {
    linked: true,
    image: extras?.image ?? null,
    bio: extras?.bio ?? null,
    top_tracks: (extras?.tracks ?? []).map(([title, album, duration], i) => {
      const id = String(Number(artist.tidal_id) * 100 + i + 1)
      return {
        id,
        title,
        album,
        duration,
        url: `https://tidal.com/browse/track/${id}`,
      }
    }),
    tidal_url: `https://tidal.com/browse/artist/${artist.tidal_id}`,
  }
}

/** A few matched albums and a longer queue of low-confidence tracks. */
function backlogLibraryState(): LibrarySimState {
  const state = emptyLibraryState()
  for (const title of ["In Rainbows", "Currents", "Flower Boy"]) {
    const entry = catalogByTitle(title)
    if (entry) addAlbum(state, albumFromCatalog(entry, "present"))
  }
  const tracks = [
    ["Kids", "MGMT", "Oracular Spectacular", 0.71],
    ["Go Your Own Way", "Fleetwood Mac", "Rumours", 0.64],
    ["Get Lucky (Radio Edit)", "Daft Punk", "Random Access Memories", 0.58],
    ["Time to Pretend", "MGMT", "Oracular Spectacular", 0.66],
    ["Dreams", "Fleetwood Mac", "Rumours", 0.61],
    ["Instant Crush", "Daft Punk", "Random Access Memories", 0.55],
    ["Electric Feel", "MGMT", "Oracular Spectacular", 0.52],
  ] as const
  for (const [title, artist, album, confidence] of tracks) {
    state.review.push({ id: state.nextId++, title, artist, album, confidence })
  }
  state.imported = true
  return state
}

/* ------------------------------------------------------------------------ */
/* M2: calendar, wanted, approvals, quotas, notifications, settings          */
/* ------------------------------------------------------------------------ */

const dayISO = (d: Date) =>
  `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(
    d.getDate()
  ).padStart(2, "0")}`

/** Plausible releases across this month and next, with cached covers only. */
const DEMO_RELEASES: [number, string, string, ApiReleaseType, string | null][] =
  [
    [
      1,
      "Once Twice Melody (Anniversary Edition)",
      "Beach House",
      "compilation",
      "once-twice-melody",
    ],
    [
      4,
      "Lost in Yesterday (Live at Red Rocks)",
      "Tame Impala",
      "live",
      "currents",
    ],
    [7, "Mariella (Remixes)", "Khruangbin", "remix", "mordechai"],
    [10, "Women in Music Pt. III (Expanded)", "HAIM", "album", "wimpiii"],
    [13, "Heat Waves (Acoustic)", "Glass Animals", "single", "dreamland"],
    [16, "Never Come Back (Remixes)", "Caribou", "remix", "suddenly"],
    [19, "Outer Peace (Deluxe)", "Toro y Moi", "album", "outer-peace"],
    [22, "Kyoto (Live)", "Phoebe Bridgers", "live", "punisher"],
    [
      25,
      "Salad Days (10th Anniversary)",
      "Mac DeMarco",
      "compilation",
      "salad-days",
    ],
    [
      28,
      "Time to Pretend (Remastered)",
      "MGMT",
      "single",
      "oracular-spectacular",
    ],
    [33, "Day/Night", "Parcels", "ep", "parcels"],
    [36, "The Slow Rush B-Sides", "Tame Impala", "ep", null],
    [40, "A LA SALA (Instrumentals)", "Khruangbin", "album", null],
    [44, "Hey Hi Hello", "Crumb", "ep", "jinx"],
    [48, "In Rainbows (From the Basement)", "Radiohead", "live", "in-rainbows"],
    [53, "Tangerine (Live)", "Glass Animals", "single", "dreamland"],
    [57, "Honey (Single)", "Caribou", "single", "suddenly"],
  ]

const PAST_STATUSES = [
  "downloaded",
  "available",
  "not_on_tidal",
  "downloaded",
  "skipped",
  "superseded",
  "queued",
]

const FOLLOWERS = [[1], [1, 2], [2, 3], [1, 3], [3], [1, 2, 3], [2]]

function notify(
  state: LibrarySimState,
  userIds: number[],
  n: Omit<AppNotification, "id" | "read" | "created_at"> & {
    created_at?: string
  }
) {
  for (const user_id of userIds) {
    state.notifications.push({
      created_at: new Date().toISOString(),
      ...n,
      id: state.nextId++,
      read: false,
      user_id,
    })
  }
}

function seedMonitoring(state: LibrarySimState, now: number) {
  const today = new Date(now)
  const monthStart = new Date(today.getFullYear(), today.getMonth(), 1)
  const todayISO = dayISO(today)
  DEMO_RELEASES.forEach(([offset, title, artistName, kind, slug], i) => {
    const artist = ensureArtist(state, artistName, true)
    artist.monitored = true
    const date = new Date(
      monthStart.getFullYear(),
      monthStart.getMonth(),
      monthStart.getDate() + offset - 1
    )
    const iso = dayISO(date)
    const status =
      iso < todayISO ? PAST_STATUSES[i % PAST_STATUSES.length]! : "announced"
    state.releases.push({
      id: state.nextId++,
      title,
      artist: artist.name,
      artist_id: artist.id,
      kind,
      date: iso,
      status: iso === todayISO ? "available" : status,
      source: i % 3 === 0 ? "tidal" : "musicbrainz",
      cover: slug ? `/art/${slug}.jpg` : null,
      user_ids: FOLLOWERS[i % FOLLOWERS.length]!,
    })
  })

  state.settings = {
    ...state.settings,
    quiet_hours_start: "01:00",
    quiet_hours_end: "07:00",
    timezone: "America/New_York",
    schedules: {
      ...state.settings.schedules,
      library_scan: "0 2 * * *",
    },
    apprise_urls: [
      "discord://demo-webhook/demo-token",
      "mailto://demo@example.invalid",
    ],
  }
  state.feeds = { "1": "demo-feed-alex" }
  state.members = {
    "2": { needs_approval: false, quota_artists_week: 5, quota_gb_week: null },
    "3": { needs_approval: true, quota_artists_week: 3, quota_gb_week: 10 },
  }
  state.usage = {
    "2": { artists: [iso(30, now), iso(50, now)], gb: 1.2 },
    "3": { artists: [iso(20, now)], gb: 3.4 },
  }
  state.providers = state.providers.map((p) =>
    p.provider === "lastfm"
      ? {
          ...p,
          consecutive_429: 2,
          blocked_until: new Date(now + 35 * 60_000).toISOString(),
        }
      : p
  )

  // Riley needs approval: one album and one artist wait for an admin.
  const parcels = catalogByTitle("Parcels")!
  const album = addAlbum(state, albumFromCatalog(parcels, "pending_approval"))
  const job = addJob(state, {
    user_id: 3,
    kind: "download",
    title: downloadTitle(album.artist, album.title),
    status: "pending_approval",
    progress: 0,
    created_at: iso(3, now),
  })
  state.approvals.push(
    {
      id: state.nextId++,
      kind: "download",
      title: downloadTitle(album.artist, album.title),
      user: { id: 3, name: "Riley Chen" },
      created_at: iso(3, now),
      target: { type: "download", job_id: job.id },
    },
    {
      id: state.nextId++,
      kind: "artist",
      title: "Men I Trust",
      user: { id: 3, name: "Riley Chen" },
      created_at: iso(4.5, now),
      target: {
        type: "artist",
        tidal_id: demoCatalog.artists.find((a) => a.name === "Men I Trust")!.id,
        name: "Men I Trust",
      },
    }
  )

  // Jordan's own download, waiting its turn (members control their jobs).
  const haim = addAlbum(
    state,
    albumFromCatalog(catalogByTitle("Women in Music Pt. III")!, "queued")
  )
  addJob(state, {
    user_id: 2,
    kind: "download",
    title: downloadTitle(haim.artist, haim.title),
    status: "queued",
    progress: 0,
    created_at: iso(1.5, now),
  })

  // An earlier request of Riley's that an admin turned down (terminal).
  const outerPeace = addAlbum(
    state,
    albumFromCatalog(catalogByTitle("Outer Peace")!, "wanted")
  )
  addJob(state, {
    user_id: 3,
    kind: "download",
    title: downloadTitle(outerPeace.artist, outerPeace.title),
    status: "rejected",
    progress: 0,
    error: "Not approved by an admin.",
    attempts: 0,
    created_at: iso(28, now),
    finished_at: iso(27, now),
  })

  for (const userId of [1, 2, 3]) {
    notify(state, [userId], {
      kind: "download",
      title: "In Rainbows downloaded",
      body: "10 tracks · FLAC · added to Plex",
      created_at: iso(2, now),
    })
    notify(state, [userId], {
      kind: "release",
      title: "New release found",
      body: "Beach House · Once Twice Melody (Anniversary Edition)",
      created_at: iso(7, now),
    })
    notify(state, [userId], {
      kind: "failure",
      title: "Link health check failed",
      body: "Last.fm did not respond. Retrying next hour.",
      created_at: iso(0.6, now),
    })
  }
}

const WEEK_MS = 7 * 24 * 3_600_000

/** Plex profiles flip between profile and granted; the rest are fixed. */
function loginAccess(state: LibrarySimState, user: User): LoginAccess {
  const base = user.login_access ?? "profile"
  if (base !== "profile" && base !== "granted") return base
  const granted = state.loginGrants?.[String(user.id)]
  if (granted === undefined) return base
  return granted ? "granted" : "profile"
}

function memberPrefs(state: LibrarySimState, userId: number) {
  return (
    state.members[String(userId)] ?? {
      needs_approval: false,
      quota_artists_week: null,
      quota_gb_week: null,
    }
  )
}

function memberUsage(state: LibrarySimState, userId: number) {
  const key = String(userId)
  const usage = (state.usage[key] ??= { artists: [], gb: 0 })
  usage.artists = usage.artists.filter(
    (at) => Date.now() - new Date(at).getTime() < WEEK_MS
  )
  return usage
}

/** Members only: weekly caps (USR-05) answer 429 like the server. */
function checkArtistQuota(
  state: LibrarySimState,
  role?: SimRole,
  userId?: number
) {
  if (role !== "member" || userId === undefined) return
  const cap = memberPrefs(state, userId).quota_artists_week
  if (cap !== null && memberUsage(state, userId).artists.length >= cap) {
    throw new SimError(
      429,
      `Weekly artist quota reached (${cap} per week). Ask an admin to raise it.`
    )
  }
}

/** A rough album size for the weekly GB quota. */
const albumGb = (tracks: number) => Math.round(tracks * 35) / 1000

function checkGbQuota(
  state: LibrarySimState,
  gb: number,
  role?: SimRole,
  userId?: number
) {
  if (role !== "member" || userId === undefined) return
  const cap = memberPrefs(state, userId).quota_gb_week
  if (cap !== null && memberUsage(state, userId).gb + gb > cap) {
    throw new SimError(
      429,
      `Weekly download quota reached (${cap} GB per week). Ask an admin to raise it.`
    )
  }
}

const needsApproval = (
  state: LibrarySimState,
  role?: SimRole,
  userId?: number
) =>
  role === "member" &&
  userId !== undefined &&
  memberPrefs(state, userId).needs_approval

const ADMIN_IDS = [1]

/** Monitoring an artist fills Wanted from their TIDAL catalog, per policy. */
function fillWanted(state: LibrarySimState, artist: LibraryArtist) {
  for (const entry of policyCatalog(state, artist)) {
    if (state.albums.some((a) => a.tidal_id === entry.id)) continue
    state.albums.push({
      ...albumFromCatalog(entry, "wanted"),
      id: state.nextId++,
      artist_id: artist.id,
    })
  }
}

/** Artists monitored before the demo kept start times count from here. */
export const DEMO_MONITOR_START = "2025-06-01"

/** Records that monitoring starts now, unless it was already on. */
function startMonitoring(state: LibrarySimState, artist: LibraryArtist) {
  if (artist.monitored) return
  state.monitoredSince = {
    ...state.monitoredSince,
    [artist.id]: new Date().toISOString(),
  }
}

const monitoredSince = (state: LibrarySimState, artist: LibraryArtist) =>
  state.monitoredSince?.[artist.id] ?? DEMO_MONITOR_START

/**
 * The artist's TIDAL releases their monitoring takes, by the server's
 * rules: "albums" only albums and "albums_eps" albums and EPs (both
 * ignore release types); "all" the kinds in release types; "future" those
 * kinds released after monitoring started. Nothing dated after today.
 */
function policyCatalog(state: LibrarySimState, artist: LibraryArtist) {
  if (!artist.tidal_id) return []
  const types: string[] = artist.release_types ?? DEFAULT_RELEASE_TYPES
  const today = dayISO(new Date())
  const since = monitoredSince(state, artist)
  return demoCatalog.albums.filter((entry) => {
    if (entry.artist_id !== artist.tidal_id) return false
    if (entry.date && entry.date > today) return false
    const kind = entry.kind.toLowerCase()
    switch (artist.policy) {
      case "albums":
        return kind === "album"
      case "albums_eps":
        return kind === "album" || kind === "ep"
      case "future":
        return types.includes(kind) && !!entry.date && entry.date > since
      default:
        return types.includes(kind)
    }
  })
}

/** Folder of an owned album under the library root, as on disk. */
const albumFolder = (a: LibraryAlbum) => {
  const part = (s: string) => s.replace(/[/\\]/g, "_")
  const year = a.date ? ` (${a.date.slice(0, 4)})` : ""
  return `${part(a.artist)}/${part(a.title)}${year}`
}

/** Album folders with files the library doesn't know (re-sync blocker). */
export const DEMO_EXTRA_FILES: Record<string, string[]> = {
  "Caribou/Suddenly (2020)": ["liner-notes.pdf", "Thumbs.db"],
}

/** About 35 MB a lossless track, so the demo has sizes to show. */
const DEMO_TRACK_BYTES = 35_000_000

/**
 * GET /api/artists/{id}/resync: the artist's owned albums go to recycle and
 * download again from TIDAL under their monitoring. The version changes
 * with anything the preview shows, so a stale confirm answers 409.
 */
export function resyncPreview(
  state: LibrarySimState,
  artist: LibraryArtist
): ArtistResyncPreview {
  const owned = state.albums
    .filter((a) => a.artist_id === artist.id && !NOT_OWNED.has(a.status))
    .sort(
      (a, b) =>
        (a.date ?? "").localeCompare(b.date ?? "") ||
        a.title.localeCompare(b.title)
    )
  const tracks = owned.reduce((n, a) => n + a.tracks, 0)
  const blockers: string[] = []
  if (!artist.tidal_id) {
    blockers.push(
      `${artist.name} isn't matched to a TIDAL artist, so nothing could download again.`
    )
  }
  if (!state.tidal.download) {
    blockers.push(
      "Link the shared TIDAL download account in Settings before re-syncing."
    )
  }
  if (
    state.albums.some(
      (a) => a.artist_id === artist.id && IN_FLIGHT.has(a.status)
    )
  ) {
    blockers.push(
      `A download for ${artist.name} is still in progress. Wait for it to finish.`
    )
  }
  if (!owned.length) {
    blockers.push(`Nothing by ${artist.name} is in the library to re-sync.`)
  }
  for (const a of owned) {
    const extra = DEMO_EXTRA_FILES[albumFolder(a)]
    if (!extra?.length) continue
    blockers.push(
      `${albumFolder(a)} also holds files that aren't part of the album (${extra.join(", ")}). Move or delete them first so they aren't recycled with it.`
    )
  }
  const policy = artist.policy ?? "all"
  const release_types = [...(artist.release_types ?? DEFAULT_RELEASE_TYPES)]
  const will_download = policyCatalog(state, artist)
    .sort(
      (a, b) =>
        (a.date ?? "").localeCompare(b.date ?? "") ||
        a.title.localeCompare(b.title)
    )
    .map((e) => ({
      tidal_id: e.id,
      title: e.title,
      kind: e.kind.toLowerCase(),
      release_date: e.date,
    }))
  const coming = new Set(will_download.map((d) => d.tidal_id))
  const not_returning = owned
    .filter((a) => !a.tidal_id || !coming.has(a.tidal_id))
    .map((a) => ({ id: a.id, title: a.title }))
  let hash = 0x811c9dc5
  const key = JSON.stringify([
    artist.id,
    owned.map((a) => [a.id, a.status, a.tracks]),
    policy,
    release_types,
    blockers,
    [...coming],
  ])
  for (const ch of key) {
    hash = Math.imul(hash ^ ch.charCodeAt(0), 0x01000193) >>> 0
  }
  return {
    albums: owned.length,
    tracks,
    // Unknown when an album has no track count, as for a fresh scan.
    bytes: owned.some((a) => !a.tracks) ? null : tracks * DEMO_TRACK_BYTES,
    paths: owned.slice(0, 50).map(albumFolder),
    blockers,
    will_download,
    not_returning,
    policy,
    release_types,
    version: `resync-${hash.toString(16)}`,
  }
}

function userName(users: User[], id: number) {
  return users.find((u) => u.id === id)?.name ?? `User ${id}`
}

const POLICIES = ["all", "albums", "albums_eps", "future"]
const TYPES: string[] = [
  "album",
  "ep",
  "single",
  "live",
  "compilation",
  "remix",
]
const HHMM = /^([01]\d|2[0-3]):[0-5]\d$/

interface Issue {
  loc: (string | number)[]
  msg: string
  type: string
}

class SimValidation extends Error {
  readonly issues: Issue[]
  constructor(issues: Issue[]) {
    super("Validation failed")
    this.issues = issues
  }
}

function validTimezone(tz: string) {
  try {
    new Intl.DateTimeFormat("en", { timeZone: tz })
    return true
  } catch {
    return false
  }
}

/** Mirrors the server's settings checks so demo forms show inline errors. */
function validateSettings(
  patch: Record<string, unknown>,
  current: ServerSettings
): Issue[] {
  const issues: Issue[] = []
  const bad = (loc: (string | number)[], msg: string) =>
    issues.push({ loc: ["body", ...loc], msg, type: "value_error" })
  const num = (key: string, min: number, max: number, int = false) => {
    if (!(key in patch)) return
    const v = patch[key]
    if (typeof v !== "number" || !Number.isFinite(v))
      bad([key], "Enter a number")
    else if (int && !Number.isInteger(v)) bad([key], "Enter a whole number")
    else if (v < min || v > max) bad([key], `Must be between ${min} and ${max}`)
  }
  const bool = (key: string) => {
    if (key in patch && typeof patch[key] !== "boolean")
      bad([key], "Must be true or false")
  }
  const pair = (key: string, max: number) => {
    if (!(key in patch)) return
    const v = patch[key]
    if (
      !Array.isArray(v) ||
      v.length !== 2 ||
      v.some((n) => typeof n !== "number" || !Number.isFinite(n))
    ) {
      bad([key], "Enter a minimum and a maximum")
      return
    }
    const [lo, hi] = v as [number, number]
    if (lo < 0) bad([key, 0], "Can't be negative")
    if (hi > max) bad([key, 1], `At most ${max} seconds`)
    if (hi < lo) bad([key, 1], "Maximum must be at least the minimum")
  }
  // States saved before API-02 lack the nested groups; they're still known.
  const known = new Set([
    ...Object.keys(current),
    "metadata",
    "library",
    "discovery",
  ])
  for (const key of Object.keys(patch)) {
    if (!known.has(key)) bad([key], "Unknown setting")
  }
  num("musicbrainz_rps", 0.1, 1)
  num("tidal_rps", 0.1, 10)
  num("tidal_burst", 1, 20, true)
  num("lastfm_rps", 0.1, 5)
  num("download_concurrency", 1, 2, true)
  pair("track_pause_s", 600)
  pair("album_pause_s", 3600)
  num("bandwidth_mb_s", 0, 1000)
  num("daily_tracks", 1, 5000, true)
  num("daily_gb", 0.5, 500)
  num("disk_min_free_pct", 1, 50, true)
  num("recycle_days", 0, 365, true)
  num("review_threshold", 0.5, 1)
  for (const key of ["standard_only", "allow_lossy", "auto_download"]) bool(key)
  if (
    "singles_policy" in patch &&
    !["replace", "keep_both"].includes(String(patch.singles_policy))
  ) {
    bad(["singles_policy"], "Choose replace or keep both")
  }
  for (const key of ["quiet_hours_start", "quiet_hours_end"]) {
    if (!(key in patch)) continue
    const v = patch[key]
    if (v !== null && (typeof v !== "string" || !HHMM.test(v)))
      bad([key], "Use 24-hour HH:MM")
  }
  const start =
    "quiet_hours_start" in patch
      ? patch.quiet_hours_start
      : current.quiet_hours_start
  const end =
    "quiet_hours_end" in patch ? patch.quiet_hours_end : current.quiet_hours_end
  if (
    (start === null) !== (end === null) &&
    !issues.some((i) => String(i.loc[1]).startsWith("quiet"))
  ) {
    bad(
      [start === null ? "quiet_hours_start" : "quiet_hours_end"],
      "Set both start and end, or neither"
    )
  }
  if (
    "timezone" in patch &&
    (typeof patch.timezone !== "string" || !validTimezone(patch.timezone))
  ) {
    bad(["timezone"], "Unknown time zone (use a name like Europe/Berlin)")
  }
  if ("schedules" in patch) {
    const v = patch.schedules
    if (!v || typeof v !== "object" || Array.isArray(v))
      bad(["schedules"], "Expected schedules by name")
    else {
      for (const [name, cron] of Object.entries(v as Record<string, unknown>)) {
        if (!(name in current.schedules))
          bad(["schedules", name], "Unknown schedule")
        else if (typeof cron !== "string" || !nextRun(cron)) {
          bad(["schedules", name], "Not a valid cron expression (5 fields)")
        }
      }
    }
  }
  // API-02 groups: replaced whole, validated like the server's models.
  if ("metadata" in patch) issues.push(...validateMetadata(patch.metadata))
  if ("library" in patch)
    issues.push(...validateLibraryMaintenance(patch.library))
  if ("discovery" in patch)
    issues.push(...validateDiscoveryTuning(patch.discovery))
  if ("apprise_urls" in patch) {
    const v = patch.apprise_urls
    if (!Array.isArray(v)) bad(["apprise_urls"], "Expected a list of URLs")
    else {
      v.forEach((u, i) => {
        if (
          typeof u !== "string" ||
          !/^[a-z][a-z0-9+.-]*:\/\/\S+$/i.test(u.trim())
        ) {
          bad(
            ["apprise_urls", i],
            `Line ${i + 1} isn't an Apprise URL (scheme://…)`
          )
        }
      })
    }
  }
  return issues
}

const maskUrl = (url: string) => {
  const scheme = url.match(/^([a-z][a-z0-9+.-]*):\/\//i)?.[1]
  return scheme ? `${scheme}://••••••` : "••••••"
}

const publicSettings = (s: ServerSettings): ServerSettings => ({
  ...s,
  apprise_urls: s.apprise_urls.map(maskUrl),
})

/** HH:MM now in a time zone (falls back to local time). */
function clockIn(tz: string, at = new Date()) {
  try {
    return new Intl.DateTimeFormat("en-GB", {
      timeZone: tz,
      hour: "2-digit",
      minute: "2-digit",
      hourCycle: "h23",
    }).format(at)
  } catch {
    return `${String(at.getHours()).padStart(2, "0")}:${String(at.getMinutes()).padStart(2, "0")}`
  }
}

export function isQuietNow(
  s: Pick<ServerSettings, "quiet_hours_start" | "quiet_hours_end" | "timezone">,
  at = new Date()
) {
  const { quiet_hours_start: start, quiet_hours_end: end } = s
  if (!start || !end || start === end) return false
  const now = clockIn(s.timezone, at)
  return start < end ? now >= start && now < end : now >= start || now < end
}

function trackCount(state: LibrarySimState, job: Job) {
  return albumForJob(state, job)?.tracks ?? 10
}

function feedUrl(origin: string, token: string | null | undefined) {
  return token ? `${origin}/calendar.ics?token=${token}` : null
}

const randomToken = () =>
  Array.from({ length: 4 }, () => Math.random().toString(36).slice(2, 8)).join(
    ""
  )

export interface SimContext {
  users: User[]
  origin: string
}

/** Routes the M2 endpoints; null when the route is not one of them. */
function handleMonitoring(
  state: LibrarySimState,
  method: string,
  url: URL,
  body: Record<string, unknown>,
  ctx: SimContext,
  role?: SimRole,
  userId?: number
): { status: number; body?: unknown } | null {
  const route = `${method} ${url.pathname}`
  const me = userId ?? SEED_OWNER
  const param = (name: string) => url.searchParams.get(name) ?? ""
  let m: RegExpMatchArray | null

  if ((m = route.match(/^PATCH \/api\/artists\/(\d+)$/))) {
    const artist = state.artists.find((a) => a.id === Number(m![1]))
    if (!artist) throw new SimError(404, "Artist not found")
    const issues: Issue[] = []
    if ("policy" in body && !POLICIES.includes(String(body.policy))) {
      issues.push({
        loc: ["body", "policy"],
        msg: "Unknown policy",
        type: "value_error",
      })
    }
    if ("release_types" in body) {
      const types = body.release_types
      if (
        !Array.isArray(types) ||
        types.some((t) => !TYPES.includes(String(t)))
      ) {
        issues.push({
          loc: ["body", "release_types"],
          msg: "Unknown release type",
          type: "value_error",
        })
      } else if (types.length === 0) {
        issues.push({
          loc: ["body", "release_types"],
          msg: "Pick at least one release type",
          type: "value_error",
        })
      }
    }
    if ("monitored" in body && typeof body.monitored !== "boolean") {
      issues.push({
        loc: ["body", "monitored"],
        msg: "Must be true or false",
        type: "value_error",
      })
    }
    if (issues.length) throw new SimValidation(issues)
    const turningOn = body.monitored === true && !artist.monitored
    if (turningOn) checkArtistQuota(state, role, userId)
    if (turningOn && needsApproval(state, role, userId)) {
      // USR-04: the artist stays unmonitored until an admin approves.
      if (
        state.approvals.some(
          (a) =>
            a.target.type === "artist" &&
            (a.target.artist_id === artist.id ||
              (artist.tidal_id !== null &&
                a.target.tidal_id === artist.tidal_id))
        )
      ) {
        throw new SimError(
          409,
          `${artist.name} is already waiting for approval`
        )
      }
      const approval: SimApproval = {
        id: state.nextId++,
        kind: "artist",
        title: artist.name,
        user: { id: me, name: userName(ctx.users, me) },
        created_at: new Date().toISOString(),
        target: {
          type: "artist",
          tidal_id: artist.tidal_id,
          name: artist.name,
          artist_id: artist.id,
          policy: typeof body.policy === "string" ? body.policy : undefined,
          release_types: Array.isArray(body.release_types)
            ? [...new Set(body.release_types as ApiReleaseType[])]
            : undefined,
        },
      }
      state.approvals.push(approval)
      notify(state, ADMIN_IDS, {
        kind: "approval",
        title: "Approval needed",
        body: `${approval.user.name} wants to monitor ${artist.name}`,
      })
      return {
        status: 202,
        body: { id: approval.id, status: "pending_approval" },
      }
    }
    if (turningOn) startMonitoring(state, artist)
    if (typeof body.monitored === "boolean") artist.monitored = body.monitored
    if (typeof body.policy === "string") artist.policy = body.policy
    if (Array.isArray(body.release_types)) {
      artist.release_types = [
        ...new Set(body.release_types as ApiReleaseType[]),
      ]
    }
    if (turningOn && role === "member")
      memberUsage(state, me).artists.push(new Date().toISOString())
    if (artist.monitored) fillWanted(state, artist)
    const out: ArtistMonitoring = {
      id: artist.id,
      name: artist.name,
      tidal_id: artist.tidal_id,
      monitored: artist.monitored,
      policy: artist.policy as ArtistMonitoring["policy"],
      release_types: artist.release_types ?? [...DEFAULT_RELEASE_TYPES],
    }
    return { status: 200, body: out }
  }

  if (route === "GET /api/wanted") {
    const offset = Math.max(0, Number(param("offset")) || 0)
    const limit = Math.max(1, Math.min(500, Number(param("limit")) || 100))
    const monitored = new Set(
      state.artists.filter((a) => a.monitored).map((a) => a.id)
    )
    const rows = state.albums
      .filter((a) => onWantedList(a, monitored))
      .sort(
        (a, b) =>
          a.artist.localeCompare(b.artist) ||
          (a.date ?? "").localeCompare(b.date ?? "")
      )
    const items: WantedRelease[] = rows
      .slice(offset, offset + limit)
      .map((a) => ({
        id: a.id,
        title: a.title,
        artist: a.artist,
        artist_id: a.artist_id,
        kind: a.kind.toLowerCase(),
        date: a.date,
        cover: a.cover,
        status: a.status,
        tidal_id: a.tidal_id,
      }))
    return { status: 200, body: { items, total: rows.length } }
  }

  if (route === "GET /api/calendar") {
    const start = param("start")
    const end = param("end")
    if (
      !/^\d{4}-\d{2}-\d{2}$/.test(start) ||
      !/^\d{4}-\d{2}-\d{2}$/.test(end)
    ) {
      throw new SimValidation([
        {
          loc: ["query", "start"],
          msg: "start and end are YYYY-MM-DD",
          type: "value_error",
        },
      ])
    }
    const artistId = Number(param("artist_id")) || null
    const kind = param("kind").toLowerCase()
    const person = Number(param("user_id")) || null
    const items: CalendarRelease[] = state.releases
      .filter(
        (r) =>
          r.date >= start &&
          r.date <= end &&
          (!artistId || r.artist_id === artistId) &&
          (!kind || r.kind === kind) &&
          (!person || r.user_ids.includes(person))
      )
      .sort((a, b) => a.date.localeCompare(b.date))
      .map((r) => {
        const out: Partial<SimRelease> = { ...r }
        delete out.user_ids
        return out as CalendarRelease
      })
    return { status: 200, body: { items } }
  }
  if (route === "GET /api/calendar/feed") {
    const token = state.feeds[String(me)]
    // Read-only and never re-exposes the stored link (CAL-02).
    return { status: 200, body: { exists: Boolean(token) } }
  }
  if (route === "POST /api/calendar/feed") {
    if (state.feeds[String(me)]) {
      throw new SimError(
        409,
        "A calendar link already exists. Rotate it to get a new one."
      )
    }
    const token = randomToken()
    state.feeds[String(me)] = token
    return { status: 200, body: { url: feedUrl(ctx.origin, token) } }
  }
  if (route === "POST /api/calendar/feed/rotate") {
    const token = randomToken()
    state.feeds[String(me)] = token
    return { status: 200, body: { url: feedUrl(ctx.origin, token) } }
  }

  if (route === "GET /api/notifications") {
    const mine = state.notifications
      .filter((n) => n.user_id === me)
      .sort((a, b) => b.created_at.localeCompare(a.created_at))
    const unreadOnly = ["true", "1"].includes(param("unread"))
    const items: AppNotification[] = mine
      .filter((n) => !unreadOnly || !n.read)
      .slice(0, 50)
      .map((n) => {
        const out: Partial<SimNotification> = { ...n }
        delete out.user_id
        return out as AppNotification
      })
    return {
      status: 200,
      body: { items, unread: mine.filter((n) => !n.read).length },
    }
  }
  if (route === "POST /api/notifications/read") {
    const ids = Array.isArray(body.ids) ? new Set(body.ids.map(Number)) : null
    for (const n of state.notifications) {
      if (n.user_id === me && (!ids || ids.has(n.id))) n.read = true
    }
    return { status: 204 }
  }

  if (route === "GET /api/settings") {
    return { status: 200, body: publicSettings(state.settings) }
  }
  if (route === "PATCH /api/settings") {
    const issues = validateSettings(body, state.settings)
    if (issues.length) throw new SimValidation(issues)
    const patch = { ...body } as Partial<ServerSettings>
    if (patch.apprise_urls)
      patch.apprise_urls = patch.apprise_urls.map((u) => u.trim())
    if (patch.schedules)
      patch.schedules = { ...state.settings.schedules, ...patch.schedules }
    state.settings = { ...state.settings, ...patch }
    return { status: 200, body: publicSettings(state.settings) }
  }
  if (route === "POST /api/settings/notifications/test") {
    const count = state.settings.apprise_urls.length
    if (!count) throw new SimError(409, "Add at least one Apprise URL first")
    notify(state, [me], {
      kind: "test",
      title: "Test notification",
      body: `Sent to ${count} Apprise ${count === 1 ? "URL" : "URLs"} (simulated).`,
    })
    return { status: 204 }
  }

  if (route === "GET /api/limits") {
    const dayAgo = Date.now() - 24 * 3_600_000
    const done = state.jobs.filter(
      (j) =>
        j.kind === "download" &&
        j.status === "done" &&
        new Date(j.finished_at ?? j.created_at).getTime() > dayAgo
    )
    const tracks = done.reduce((n, j) => n + trackCount(state, j), 0)
    const limits: Limits = {
      usage_today: { tracks, bytes: tracks * 32_000_000 },
      caps: {
        tracks: state.settings.daily_tracks,
        gb: state.settings.daily_gb,
      },
      providers: state.providers,
      quiet_now: isQuietNow(state.settings),
      disk_ok: true,
      queue_depth: state.jobs.filter(
        (j) => j.kind === "download" && ["queued", "running"].includes(j.status)
      ).length,
    }
    return { status: 200, body: limits }
  }
  if (route === "GET /api/schedules") {
    const items: Schedule[] = Object.entries(state.settings.schedules).map(
      ([name, cron]) => {
        const last = state.jobs
          .filter((j) => j.kind === name)
          .sort((a, b) => b.created_at.localeCompare(a.created_at))[0]
        return {
          name,
          cron,
          last_run: last?.created_at ?? null,
          next_run: nextRun(cron)?.toISOString() ?? null,
        }
      }
    )
    return { status: 200, body: { items } }
  }

  if (route === "GET /api/approvals") {
    const items: Approval[] = [...state.approvals]
      .sort((a, b) => a.created_at.localeCompare(b.created_at))
      .map((a) => ({
        id: a.id,
        kind: a.kind,
        title: a.title,
        user: a.user,
        created_at: a.created_at,
      }))
    return { status: 200, body: { items } }
  }
  if ((m = route.match(/^POST \/api\/approvals\/(\d+)\/(approve|reject)$/))) {
    const approval = state.approvals.find((a) => a.id === Number(m![1]))
    if (!approval) throw new SimError(404, "Approval not found")
    const approve = m[2] === "approve"
    const t = approval.target
    if (approve) {
      // The member's weekly caps still apply when an admin says yes.
      const memberId = approval.user.id
      const prefs = memberPrefs(state, memberId)
      const usage = memberUsage(state, memberId)
      let over: boolean
      if (t.type === "artist") {
        over =
          prefs.quota_artists_week !== null &&
          usage.artists.length >= prefs.quota_artists_week
      } else {
        const job = state.jobs.find((j) => j.id === t.job_id)
        const row = job ? albumForJob(state, job) : undefined
        over =
          prefs.quota_gb_week !== null &&
          usage.gb + albumGb(row?.tracks ?? 0) > prefs.quota_gb_week
      }
      if (over) throw new SimError(409, "Member's weekly quota reached")
    }
    if (t.type === "download") {
      const job = state.jobs.find((j) => j.id === t.job_id)
      const row = job ? albumForJob(state, job) : undefined
      if (job) {
        job.status = approve ? "queued" : "rejected"
        job.finished_at = approve ? null : new Date().toISOString()
        if (!approve) job.error = "Not approved by an admin."
      }
      if (row) row.status = approve ? "queued" : "wanted"
      if (approve && row)
        memberUsage(state, approval.user.id).gb += albumGb(row.tracks)
    } else if (approve) {
      let artist = state.artists.find((a) =>
        t.artist_id !== undefined
          ? a.id === t.artist_id
          : t.tidal_id !== null && a.tidal_id === t.tidal_id
      )
      if (!artist) {
        artist = {
          id: state.nextId++,
          name: t.name,
          tidal_id: t.tidal_id,
          monitored: true,
          policy: "all",
          release_types: [...DEFAULT_RELEASE_TYPES],
        }
        state.artists.push(artist)
      }
      // A same-name library artist linked on request gets its TIDAL id now.
      if (t.tidal_id !== null) artist.tidal_id ??= t.tidal_id
      startMonitoring(state, artist)
      artist.monitored = true
      if (t.policy) artist.policy = t.policy
      if (t.release_types?.length) artist.release_types = [...t.release_types]
      fillWanted(state, artist)
      memberUsage(state, approval.user.id).artists.push(
        new Date().toISOString()
      )
    }
    state.approvals = state.approvals.filter((a) => a.id !== approval.id)
    notify(state, [approval.user.id], {
      kind: approve ? "approval" : "failure",
      title: approve
        ? `Approved: ${approval.title}`
        : `Not approved: ${approval.title}`,
      body: approve
        ? approval.kind === "artist"
          ? "The artist is monitored now."
          : "It is in the download queue."
        : "An admin declined this request.",
    })
    return { status: 204 }
  }

  if (route === "GET /api/users") {
    return {
      status: 200,
      body: ctx.users.map((u) => ({
        ...u,
        ...memberPrefs(state, u.id),
        login_access: loginAccess(state, u),
      })),
    }
  }
  if ((m = route.match(/^PATCH \/api\/users\/(\d+)$/))) {
    const id = Number(m[1])
    const user = ctx.users.find((u) => u.id === id)
    if (!user) throw new SimError(404, "User not found")
    const issues: Issue[] = []
    const prefs = { ...memberPrefs(state, id) }
    let grant: boolean | undefined
    if ("plex_login_granted" in body) {
      if (typeof body.plex_login_granted !== "boolean") {
        issues.push({
          loc: ["body", "plex_login_granted"],
          msg: "Must be true or false",
          type: "value_error",
        })
      } else grant = body.plex_login_granted
    }
    if ("needs_approval" in body) {
      if (typeof body.needs_approval !== "boolean") {
        issues.push({
          loc: ["body", "needs_approval"],
          msg: "Must be true or false",
          type: "value_error",
        })
      } else prefs.needs_approval = body.needs_approval
    }
    for (const key of ["quota_artists_week", "quota_gb_week"] as const) {
      if (!(key in body)) continue
      const v = body[key]
      const int = key === "quota_artists_week"
      if (v === null) prefs[key] = null
      else if (
        typeof v !== "number" ||
        v < 0 ||
        (int && !Number.isInteger(v)) ||
        v > 10_000
      ) {
        issues.push({
          loc: ["body", key],
          msg: int ? "Enter a whole number of 0 or more" : "Enter 0 or more GB",
          type: "value_error",
        })
      } else prefs[key] = v
    }
    if (issues.length) throw new SimValidation(issues)
    if (grant !== undefined) {
      const access = loginAccess(state, user)
      if (access === "configured") {
        throw new SimError(
          409,
          `${user.name}'s sign-in is set by PLEX_ADMIN_IDS or PLEX_MEMBER_IDS; change it there.`
        )
      }
      if (access === "bootstrap") {
        throw new SimError(409, "The bootstrap admin's sign-in can't change.")
      }
      if (state.disabledUsers?.[String(id)]) {
        throw new SimError(
          409,
          `${user.name} is disabled; enable them before changing sign-in.`
        )
      }
      // Revoking keeps history, profile and recommendations; the real
      // server also signs them out and forgets their Plex token.
      ;(state.loginGrants ??= {})[String(id)] = grant
    }
    state.members[String(id)] = prefs
    return {
      status: 200,
      body: { ...user, ...prefs, login_access: loginAccess(state, user) },
    }
  }

  return null
}

export function seedLibraryState(seed: LibrarySeed): LibrarySimState {
  if (seed === "demo") return demoLibraryState()
  if (seed === "backlog") return backlogLibraryState()
  return emptyLibraryState()
}

class SimError extends Error {
  readonly status: number
  /** Sent next to `detail`, like the server's discovery 409s. */
  readonly code: string | undefined
  /** Sent as Retry-After (seconds), like the server's 503s. */
  retryAfter: number | undefined
  constructor(status: number, detail: string, code?: string) {
    super(detail)
    this.status = status
    this.code = code
  }
}

const UUID_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const IN_FLIGHT = new Set(["queued", "downloading"])

const matches = (q: string, ...fields: string[]) => {
  const haystack = fields.join(" ").toLowerCase()
  return q
    .toLowerCase()
    .split(/\s+/)
    .filter(Boolean)
    .every((token) => haystack.includes(token))
}

/**
 * A job's attempts: the stored history, or one attempt inferred from its
 * status for jobs seeded without any.
 */
export function jobRuns(job: SimJob): JobRun[] {
  if (job.runs) {
    // A running job's latest attempt is the one in progress.
    return job.status === "running" &&
      !job.runs.some((r) => r.status === "running")
      ? [
          ...job.runs,
          {
            attempt: job.runs.length - (job.retry_base ?? 0) + 1,
            status: "running",
            error: null,
            started_at: job.started_at ?? job.created_at,
            finished_at: null,
          },
        ]
      : job.runs
  }
  const started = job.started_at ?? job.created_at
  const one = (status: JobRun["status"], error: string | null = null) => [
    {
      attempt: 1,
      status,
      error,
      started_at: started,
      finished_at: status === "running" ? null : (job.finished_at ?? started),
    },
  ]
  switch (job.status) {
    case "running":
      return one("running")
    case "done":
      return one("done")
    case "failed":
      return one("failed", job.error)
    case "cancelled":
      return job.started_at ? one("stopped", job.error) : []
    default:
      // queued, paused, pending_approval and rejected never ran.
      return []
  }
}

function albumForJob(state: LibrarySimState, job: Job) {
  return state.albums.find(
    (a) => downloadTitle(a.artist, a.title) === job.title
  )
}

/** The shared download account powers the catalog; personal never does. */
function requireLinked(state: LibrarySimState) {
  if (!state.tidal.download) {
    throw new SimError(
      409,
      "An admin needs to link the shared TIDAL download account in Settings before the catalog can be searched."
    )
  }
}

/**
 * Where a review track's file sits, relative to the library root, and an
 * opaque fingerprint of it. Derived, so sessions saved before it still work.
 */
export function reviewFileOf(item: ReviewEntry): ReviewFile {
  const part = (s: string) => s.replace(/[/\\]/g, "_")
  const path = `${part(item.artist)}/${part(item.album)}/${part(item.title)}.flac`
  let hash = 0x811c9dc5
  for (const ch of `${item.id}:${path}`) {
    hash = Math.imul(hash ^ ch.charCodeAt(0), 0x01000193) >>> 0
  }
  return { path, version: `demo-${hash.toString(16)}` }
}

/** Who is calling: the fake mimics the backend's admin-only routes. */
export type SimRole = "admin" | "member"

function isAdminOnly(
  method: string,
  pathname: string,
  body: Record<string, unknown>
) {
  if (
    /^\/api\/(settings|limits|schedules|approvals|users|review)(\/|$)/.test(
      pathname
    )
  ) {
    return true
  }
  // Review files (paths on disk) are admin only, reads included.
  if (pathname.startsWith("/api/library/review/")) return true
  // So are re-syncs: the preview lists folders on disk.
  if (/^\/api\/artists\/\d+\/resync$/.test(pathname)) return true
  if (method === "GET") return false
  return (
    pathname === "/api/library/import" ||
    pathname === "/api/tidal/complete" ||
    pathname === "/api/tidal/download" ||
    pathname.startsWith("/api/library/review/") ||
    /^\/api\/artists\/\d+\/tidal$/.test(pathname) ||
    (pathname === "/api/tidal/connect" && body.kind === "download")
  )
}

/** Statuses a seeded job without a start time never ran in. */
const NEVER_STARTED = new Set(["queued", "pending_approval", "rejected"])

const JOB_MOVES: Record<string, Partial<Record<string, string>>> = {
  pause: { queued: "paused", running: "paused" },
  resume: { paused: "queued" },
  retry: { failed: "queued", cancelled: "queued" },
  cancel: { queued: "cancelled", running: "cancelled", paused: "cancelled" },
}

/** Routes one request against the state; mutates it in place. */
function handleLibrary(
  state: LibrarySimState,
  method: string,
  path: string,
  body: Record<string, unknown>,
  role?: SimRole,
  userId?: number,
  ctx: SimContext = { users: demoHousehold, origin: "http://localhost" }
): { status: number; body?: unknown } {
  const url = new URL(path, "http://sim.local")
  const route = `${method} ${url.pathname}`
  if (role && role !== "admin" && isAdminOnly(method, url.pathname, body)) {
    throw new SimError(403, "Admins only")
  }
  const param = (name: string) => url.searchParams.get(name) ?? ""
  let m: RegExpMatchArray | null

  if (route === "GET /api/tidal") {
    const { configured, personal, download } = state.tidal
    const status: TidalStatus = { configured, personal, download }
    return { status: 200, body: status }
  }
  if (route === "POST /api/tidal/connect") {
    const kind = body.kind
    if (kind !== "personal" && kind !== "download") {
      throw new SimError(422, "Unknown TIDAL account kind")
    }
    if (!state.tidal.configured) {
      throw new SimError(409, "TIDAL is not configured on this server")
    }
    if (kind === "personal") {
      // A real server sends the browser to TIDAL, whose callback lands on
      // the server and redirects to /settings. Locally the round trip is
      // instant: link now and point the browser straight back.
      state.tidal.personal = true
      return { status: 200, body: { url: "/settings" } }
    }
    state.tidal.pending = "download"
    return {
      status: 200,
      body: { url: "/auth/tidal/callback?code=demo-download&state=download" },
    }
  }
  if (route === "POST /api/tidal/complete") {
    const redirect = typeof body.redirect === "string" ? body.redirect : ""
    if (!state.tidal.pending) {
      throw new SimError(409, "Start the download account sign-in first")
    }
    if (!/[?&]code=[^&]+/.test(redirect)) {
      throw new SimError(422, "That address has no sign-in code in it")
    }
    state.tidal.download = true
    state.tidal.pending = null
    return { status: 204 }
  }
  if ((m = route.match(/^DELETE \/api\/tidal\/(personal|download)$/))) {
    state.tidal[m[1] as TidalKind] = false
    return { status: 204 }
  }

  if (route === "GET /api/catalog") {
    requireLinked(state)
    const q = param("q").trim()
    if (!q) return { status: 200, body: { artists: [], albums: [] } }
    const artists = demoCatalog.artists.filter((a) => matches(q, a.name))
    const artistIds = new Set(artists.map((a) => a.id))
    const found = demoCatalog.albums.filter(
      (a) => artistIds.has(a.artist_id) || matches(q, a.title, a.artist)
    )
    const results: CatalogResults = {
      artists: artists.slice(0, 8),
      albums: found.slice(0, 24).map(stripCatalog),
    }
    return { status: 200, body: results }
  }
  if ((m = route.match(/^GET \/api\/catalog\/artists\/([^/]+)\/albums$/))) {
    requireLinked(state)
    const id = decodeURIComponent(m[1]!)
    if (!demoCatalog.artists.some((a) => a.id === id)) {
      // Matched library artists the sample catalog has no releases for.
      if (state.artists.some((a) => a.tidal_id === id)) {
        return { status: 200, body: [] }
      }
      throw new SimError(404, "Artist not found on TIDAL")
    }
    return {
      status: 200,
      body: demoCatalog.albums
        .filter((a) => a.artist_id === id)
        .map(stripCatalog),
    }
  }

  if (route === "GET /api/library/artists") {
    const q = param("q").trim()
    const offset = Number(param("offset") || 0)
    // Without a limit: every matching artist, as the server does.
    const limit = param("limit") === "" ? null : Number(param("limit"))
    if (
      limit !== null &&
      !(Number.isInteger(limit) && limit >= 1 && limit <= 100)
    ) {
      throw new SimError(422, "limit must be between 1 and 100")
    }
    if (!(Number.isInteger(offset) && offset >= 0)) {
      throw new SimError(422, "offset must be 0 or more")
    }
    const rows = state.artists
      .filter((a) => !q || matches(q, a.name))
      .sort((a, b) => a.name.localeCompare(b.name) || a.id - b.id)
    const listing: ArtistListing = {
      items: rows
        .slice(offset, limit === null ? undefined : offset + limit)
        .map((a) => artistSummary(state, a)),
      total: rows.length,
    }
    return { status: 200, body: listing }
  }
  if (route === "GET /api/library/summary") {
    return { status: 200, body: librarySummary(state) }
  }
  if ((m = route.match(/^GET \/api\/artists\/(\d+)$/))) {
    const artist = state.artists.find((a) => a.id === Number(m![1]))
    if (!artist) throw new SimError(404, "Artist not found")
    const theirs = state.albums
      .filter((a) => a.artist_id === artist.id)
      .sort((a, b) => (b.date ?? "").localeCompare(a.date ?? ""))
    const today = dayISO(new Date())
    const detail: ArtistDetail = {
      artist: artistSummary(state, artist),
      owned: theirs.filter((a) => !NOT_OWNED.has(a.status)),
      missing: theirs.filter((a) => MISSING.has(a.status)),
      upcoming: state.releases
        .filter((r) => r.artist_id === artist.id && r.date >= today)
        .sort((a, b) => a.date.localeCompare(b.date))
        .map((r): ArtistUpcoming => ({
          id: r.id,
          title: r.title,
          kind: r.kind,
          release_date: r.date,
          status: r.status,
          tidal_id: null,
          cover: r.cover,
        })),
    }
    return { status: 200, body: detail }
  }
  if ((m = route.match(/^GET \/api\/artists\/(\d+)\/tidal$/))) {
    const artist = state.artists.find((a) => a.id === Number(m![1]))
    if (!artist) throw new SimError(404, "Artist not found")
    if (!state.tidal.download) {
      throw new SimError(
        400,
        "Link the shared TIDAL download account to see TIDAL artist details."
      )
    }
    const tidal = state.providers.find((p) => p.provider === "tidal")
    if (
      artist.tidal_id &&
      tidal?.blocked_until &&
      new Date(tidal.blocked_until).getTime() > Date.now()
    ) {
      throw new SimError(
        503,
        "TIDAL is rate limiting requests. Try again in a few minutes."
      )
    }
    return { status: 200, body: artistTidal(artist) }
  }

  if ((m = route.match(/^POST \/api\/artists\/(\d+)\/tidal$/))) {
    const artist = state.artists.find((a) => a.id === Number(m![1]))
    if (!artist) throw new SimError(404, "Artist not found")
    const tidalId = body.tidal_id
    if (typeof tidalId !== "string" || !/^[1-9]\d*$/.test(tidalId)) {
      throw new SimError(422, "tidal_id must be a positive TIDAL artist id")
    }
    if (artist.tidal_id === tidalId) {
      return { status: 200, body: { id: artist.id, tidal_id: tidalId } }
    }
    if (artist.tidal_id !== null) {
      throw new SimError(
        409,
        "This library artist is already linked to a different TIDAL artist."
      )
    }
    if (!state.tidal.download) {
      throw new SimError(
        400,
        "Link the shared TIDAL download account to match artists."
      )
    }
    const tidal = state.providers.find((p) => p.provider === "tidal")
    const until = tidal?.blocked_until
      ? new Date(tidal.blocked_until).getTime()
      : 0
    if (until > Date.now()) {
      const error = new SimError(
        503,
        "TIDAL is busy right now. Try again in a little while."
      )
      error.retryAfter = Math.ceil((until - Date.now()) / 1000)
      throw error
    }
    if (!demoCatalog.artists.some((a) => a.id === tidalId)) {
      throw new SimError(404, "Artist not found on TIDAL")
    }
    if (
      state.artists.some((a) => a.id !== artist.id && a.tidal_id === tidalId)
    ) {
      throw new SimError(
        409,
        "This TIDAL artist is already linked to another library artist."
      )
    }
    artist.tidal_id = tidalId
    return { status: 200, body: { id: artist.id, tidal_id: tidalId } }
  }
  if ((m = route.match(/^GET \/api\/artists\/(\d+)\/resync$/))) {
    const artist = state.artists.find((a) => a.id === Number(m![1]))
    if (!artist) throw new SimError(404, "Artist not found")
    // The server asks TIDAL for the catalog, so a rate limit shows here.
    const tidal = state.providers.find((p) => p.provider === "tidal")
    const until = tidal?.blocked_until
      ? new Date(tidal.blocked_until).getTime()
      : 0
    if (artist.tidal_id && until > Date.now()) {
      const error = new SimError(
        503,
        "TIDAL is busy right now. Try again in a little while."
      )
      error.retryAfter = Math.ceil((until - Date.now()) / 1000)
      throw error
    }
    return { status: 200, body: resyncPreview(state, artist) }
  }
  if ((m = route.match(/^POST \/api\/artists\/(\d+)\/resync$/))) {
    const artist = state.artists.find((a) => a.id === Number(m![1]))
    if (!artist) throw new SimError(404, "Artist not found")
    if (typeof body.version !== "string" || !body.version) {
      throw new SimError(422, "version is required")
    }
    const preview = resyncPreview(state, artist)
    if (body.version !== preview.version) {
      throw new SimError(
        409,
        `${artist.name} changed since you opened this. Check what will happen again.`
      )
    }
    if (preview.blockers.length) throw new SimError(409, preview.blockers[0]!)
    // Like the server: an admin's re-sync also monitors the artist, on the
    // policy and release types the preview showed.
    startMonitoring(state, artist)
    artist.monitored = true
    artist.policy = preview.policy ?? "all"
    artist.release_types = preview.release_types as ApiReleaseType[]
    // Owned albums leave the library (to recycle); the ones in will_download
    // are wanted again, the rest (not_returning) are gone.
    const coming = new Set(preview.will_download.map((d) => d.tidal_id))
    const back = new Set<number>()
    for (const a of state.albums) {
      if (a.artist_id !== artist.id || NOT_OWNED.has(a.status)) continue
      if (a.tidal_id && coming.has(a.tidal_id)) {
        a.status = "wanted"
        back.add(a.id)
      }
    }
    state.albums = state.albums.filter(
      (a) =>
        a.artist_id !== artist.id || back.has(a.id) || NOT_OWNED.has(a.status)
    )
    fillWanted(state, artist)
    const job = addJob(state, {
      user_id: userId ?? SEED_OWNER,
      kind: "artist_resync",
      title: `Re-sync ${artist.name} from TIDAL`,
      status: "queued",
      progress: 0,
      created_at: new Date().toISOString(),
    })
    return { status: 202, body: { id: job.id } }
  }

  if (route === "GET /api/library") {
    const q = param("q").trim()
    const offset = Math.max(0, Number(param("offset")) || 0)
    const limit = Math.max(1, Math.min(500, Number(param("limit")) || 100))
    const albumsOut = state.albums
      .filter((a) => !q || matches(q, a.title, a.artist))
      .sort(
        (a, b) =>
          a.artist.localeCompare(b.artist) ||
          (a.date ?? "").localeCompare(b.date ?? "")
      )
    const reviewOut = state.review.filter(
      (r) => !q || matches(q, r.title, r.artist, r.album)
    )
    // Like the server: one offset/limit pages albums and review alike, and
    // each reports its own total.
    const listing: LibraryListing = {
      // Paged like the server's: the same offset/limit by name.
      artists: state.artists
        .filter((a) => !q || matches(q, a.name))
        .sort((a, b) => a.name.localeCompare(b.name) || a.id - b.id)
        .slice(offset, offset + limit),
      albums: albumsOut.slice(offset, offset + limit),
      review: reviewOut.slice(offset, offset + limit),
      total: albumsOut.length,
      review_total: reviewOut.length,
    }
    return { status: 200, body: listing }
  }
  if (route === "POST /api/library/import") {
    const job = addJob(state, {
      user_id: userId ?? SEED_OWNER,
      kind: "import",
      title: "Library import",
      status: "done",
      progress: 100,
      created_at: new Date().toISOString(),
      finished_at: new Date().toISOString(),
    })
    if (!state.imported) importSampleLibrary(state, false)
    return { status: 202, body: { id: job.id } }
  }
  if ((m = route.match(/^PATCH \/api\/library\/review\/(\d+)$/))) {
    const id = Number(m[1])
    const item = state.review.find((r) => r.id === id)
    if (!item) throw new SimError(404, "Review item not found")
    if (typeof body.mbid !== "string" || !UUID_RE.test(body.mbid)) {
      throw new SimError(422, "Enter a MusicBrainz ID (a UUID)")
    }
    state.review = state.review.filter((r) => r.id !== id)
    return { status: 200, body: { id } }
  }
  if ((m = route.match(/^POST \/api\/library\/review\/(\d+)\/ignore$/))) {
    const id = Number(m[1])
    if (!state.review.some((r) => r.id === id)) {
      throw new SimError(404, "Review item not found")
    }
    // The file stays put; it just isn't flagged again.
    state.review = state.review.filter((r) => r.id !== id)
    return { status: 200, body: { id } }
  }
  if ((m = route.match(/^GET \/api\/library\/review\/(\d+)\/file$/))) {
    const item = state.review.find((r) => r.id === Number(m![1]))
    if (!item) throw new SimError(404, "Review item not found")
    return { status: 200, body: reviewFileOf(item) }
  }
  if ((m = route.match(/^POST \/api\/library\/review\/(\d+)\/recycle$/))) {
    const id = Number(m[1])
    const item = state.review.find((r) => r.id === id)
    if (!item) throw new SimError(404, "Review item not found")
    if (typeof body.path !== "string" || typeof body.version !== "string") {
      throw new SimError(422, "path and version are required")
    }
    const file = reviewFileOf(item)
    if (body.path !== file.path || body.version !== file.version) {
      throw new SimError(
        409,
        "The file changed since you opened it. Check it again before recycling."
      )
    }
    state.review = state.review.filter((r) => r.id !== id)
    return { status: 200, body: { id } }
  }
  if (route === "POST /api/library/artists") {
    const tidalId = typeof body.tidal_id === "string" ? body.tidal_id : ""
    const name = typeof body.name === "string" ? body.name.trim() : ""
    if (!tidalId || !name)
      throw new SimError(422, "tidal_id and name are required")
    const issues: Issue[] = []
    if ("policy" in body && !POLICIES.includes(String(body.policy))) {
      issues.push({
        loc: ["body", "policy"],
        msg: "Unknown policy",
        type: "value_error",
      })
    }
    const types = body.release_types
    if ("release_types" in body) {
      if (
        !Array.isArray(types) ||
        types.some((t) => !TYPES.includes(String(t)))
      ) {
        issues.push({
          loc: ["body", "release_types"],
          msg: "Unknown release type",
          type: "value_error",
        })
      } else if (types.length === 0) {
        issues.push({
          loc: ["body", "release_types"],
          msg: "Pick at least one release type",
          type: "value_error",
        })
      }
    }
    if (issues.length) throw new SimValidation(issues)
    const policy = typeof body.policy === "string" ? body.policy : undefined
    const releaseTypes = Array.isArray(types)
      ? [...new Set(types as ApiReleaseType[])]
      : undefined
    let artist = state.artists.find((a) => a.tidal_id === tidalId)
    if (!artist) {
      // Link a library artist of the same name that has no TIDAL id yet
      // (e.g. from an import) rather than adding a second one.
      const lower = name.toLowerCase()
      const sameName = state.artists.filter(
        (a) => a.tidal_id === null && a.name.toLowerCase() === lower
      )
      if (sameName.length > 1) {
        throw new SimError(
          409,
          `Several library artists are named ${name}. An admin can use Match on TIDAL on the correct row in Library > Artists.`
        )
      }
      artist = sameName[0]
    }
    if (artist?.monitored) {
      throw new SimError(409, `${artist.name} is already monitored`)
    }
    checkArtistQuota(state, role, userId)
    if (needsApproval(state, role, userId)) {
      if (
        state.approvals.some(
          (a) =>
            a.target.type === "artist" &&
            (a.target.tidal_id === tidalId ||
              (artist !== undefined && a.target.artist_id === artist.id))
        )
      ) {
        throw new SimError(409, `${name} is already waiting for approval`)
      }
      const approval: SimApproval = {
        id: state.nextId++,
        kind: "artist",
        title: name,
        user: { id: userId!, name: userName(ctx.users, userId!) },
        created_at: new Date().toISOString(),
        target: {
          type: "artist",
          tidal_id: tidalId,
          name,
          artist_id: artist?.id,
          policy,
          release_types: releaseTypes,
        },
      }
      state.approvals.push(approval)
      notify(state, ADMIN_IDS, {
        kind: "approval",
        title: "Approval needed",
        body: `${approval.user.name} wants to monitor ${name}`,
      })
      return {
        status: 202,
        body: { id: approval.id, status: "pending_approval" },
      }
    }
    if (role === "member" && userId !== undefined) {
      memberUsage(state, userId).artists.push(new Date().toISOString())
    }
    if (!artist) {
      artist = {
        id: state.nextId++,
        name,
        tidal_id: tidalId,
        monitored: true,
        policy: "all",
        release_types: [...DEFAULT_RELEASE_TYPES],
      }
      state.artists.push(artist)
    }
    artist.tidal_id ??= tidalId
    startMonitoring(state, artist)
    artist.monitored = true
    if (policy) artist.policy = policy
    if (releaseTypes) artist.release_types = releaseTypes
    // Monitoring fills the wanted list from the artist's TIDAL catalog.
    fillWanted(state, artist)
    return { status: 201, body: { id: artist.id } }
  }
  if (route === "POST /api/downloads") {
    const tidalId = typeof body.tidal_id === "string" ? body.tidal_id : ""
    if (!state.tidal.download) {
      throw new SimError(
        409,
        "An admin needs to link the shared TIDAL download account in Settings to download."
      )
    }
    const entry = demoCatalog.albums.find((a) => a.id === tidalId)
    let row = state.albums.find((a) => a.tidal_id === tidalId)
    if (!entry && !row) throw new SimError(404, "Album not found on TIDAL")
    if (row && IN_FLIGHT.has(row.status)) {
      throw new SimError(409, `${row.title} is already in the queue`)
    }
    if (row?.status === "pending_approval") {
      throw new SimError(409, `${row.title} is already waiting for approval`)
    }
    if (row && !["wanted", "failed", "missing"].includes(row.status)) {
      throw new SimError(409, `${row.title} is already in your library`)
    }
    const gb = albumGb(row?.tracks ?? entry!.tracks)
    checkGbQuota(state, gb, role, userId)
    const pending = needsApproval(state, role, userId)
    const status = pending ? "pending_approval" : "queued"
    if (row) row.status = status
    else row = addAlbum(state, albumFromCatalog(entry!, status))
    const job = addJob(state, {
      user_id: userId ?? SEED_OWNER,
      kind: "download",
      title: downloadTitle(row.artist, row.title),
      status,
      progress: 0,
      created_at: new Date().toISOString(),
    })
    if (pending) {
      const approval: SimApproval = {
        id: state.nextId++,
        kind: "download",
        title: job.title,
        user: { id: userId!, name: userName(ctx.users, userId!) },
        created_at: job.created_at,
        target: { type: "download", job_id: job.id },
      }
      state.approvals.push(approval)
      notify(state, ADMIN_IDS, {
        kind: "approval",
        title: "Approval needed",
        body: `${approval.user.name} wants to download ${row.title}`,
      })
      return { status: 202, body: { id: job.id, status } }
    }
    if (role === "member" && userId !== undefined) {
      memberUsage(state, userId).gb += gb
    }
    return { status: 202, body: { id: job.id, status } }
  }

  if (route === "GET /api/jobs") {
    // History imports and discovery refreshes move along on each read.
    advanceImports(state.listening, state.jobs)
    advanceDiscovery(
      state.discovery,
      state.jobs,
      discoveryHost(state, role, userId, ctx)
    )
    // Admins see the household's jobs, members only the ones they started.
    const visible =
      role === "member" && userId !== undefined
        ? state.jobs.filter((j) => (j.user_id ?? SEED_OWNER) === userId)
        : state.jobs
    // Optional paging and an exact type filter; without them, every job.
    const kind = url.searchParams.get("kind") ?? ""
    const rawLimit = url.searchParams.get("limit")
    const rawOffset = url.searchParams.get("offset")
    const limit = rawLimit === null ? null : Number(rawLimit)
    const offset = rawOffset === null ? 0 : Number(rawOffset)
    if (
      limit !== null &&
      !(Number.isInteger(limit) && limit >= 1 && limit <= 100)
    ) {
      throw new SimError(422, "limit must be between 1 and 100")
    }
    if (!(Number.isInteger(offset) && offset >= 0)) {
      throw new SimError(422, "offset must be 0 or more")
    }
    const matching = visible
      .filter((j) => !kind || j.kind === kind)
      .sort((a, b) => b.created_at.localeCompare(a.created_at) || b.id - a.id)
    const page =
      limit === null
        ? matching.slice(offset)
        : matching.slice(offset, offset + limit)
    const listing: JobsListing = {
      total: matching.length,
      kinds: [...new Set(visible.map((j) => j.kind))].sort(),
      jobs: page.map((job): Job => {
        const out: SimJob = {
          ...job,
          started_at:
            job.started_at ??
            (NEVER_STARTED.has(job.status) ? null : job.created_at),
          attempts: job.attempts ?? (NEVER_STARTED.has(job.status) ? 0 : 1),
          priority: job.priority ?? (job.kind === "download" ? 5 : 3),
          warnings: job.warnings ?? [],
          next_run: job.next_run ?? null,
        }
        delete out.user_id
        delete out.runs
        delete out.retry_base
        return out
      }),
      downloads_enabled: state.tidal.download,
    }
    return { status: 200, body: listing }
  }
  if ((m = route.match(/^GET \/api\/jobs\/(\d+)\/runs$/))) {
    const job = state.jobs.find((j) => j.id === Number(m![1]))
    if (!job) throw new SimError(404, "Job not found")
    // Owner or admin, as on the server: anyone else gets 403.
    if (role === "member" && (job.user_id ?? SEED_OWNER) !== userId) {
      throw new SimError(403, "Forbidden")
    }
    return { status: 200, body: { items: jobRuns(job) } }
  }
  if ((m = route.match(/^POST \/api\/jobs\/(\d+)\/(\w+)$/))) {
    const job = state.jobs.find((j) => j.id === Number(m![1]))
    const action = m[2]!
    if (!job) throw new SimError(404, "Job not found")
    // Admins act on every job, members on their own; anyone else gets 403,
    // as on the server (and the runs endpoint).
    if (role === "member" && (job.user_id ?? SEED_OWNER) !== userId) {
      throw new SimError(403, "Forbidden")
    }
    const moves = JOB_MOVES[action]
    if (!moves) throw new SimError(404, `Unknown action ${action}`)
    if (job.status === "rejected") {
      throw new SimError(409, "An admin rejected this request.")
    }
    if (job.status === "pending_approval") {
      throw new SimError(409, "This request is waiting for admin approval.")
    }
    const next = moves[job.status]
    if (!next) {
      throw new SimError(409, `A ${job.status} job can't ${action}`)
    }
    if (next === "queued" && action === "retry") {
      if (job.kind === "download" && !state.tidal.download) {
        throw new SimError(409, "Link a TIDAL download account first.")
      }
      if (job.kind === "download") {
        // The owner's weekly GB quota is checked again, whoever retries.
        const owner = job.user_id ?? SEED_OWNER
        const cap = ADMIN_IDS.includes(owner)
          ? null
          : memberPrefs(state, owner).quota_gb_week
        const gb = albumGb(albumForJob(state, job)?.tracks ?? 0)
        if (cap !== null && memberUsage(state, owner).gb + gb > cap) {
          throw new SimError(429, "Weekly download quota reached")
        }
      }
      // Keep the runs so far; the retry starts its attempt count over at 1
      // and, as on the server, clears the job's own counter, start time and
      // the previous try's warnings.
      job.runs = jobRuns(job)
      job.retry_base = job.runs.length
      job.progress = 0
      job.error = null
      job.attempts = 0
      job.started_at = null
      job.warnings = []
      job.next_run = null
    }
    job.status = next
    job.finished_at = next === "cancelled" ? new Date().toISOString() : null
    const row = job.kind === "download" ? albumForJob(state, job) : undefined
    if (row) {
      if (next === "cancelled") row.status = "wanted"
      else if (next === "queued") row.status = "queued"
    }
    return { status: 200, body: { id: job.id } }
  }

  const m2 = handleMonitoring(state, method, url, body, ctx, role, userId)
  if (m2) return m2

  const m3 = handleListening(state.listening, {
    method,
    url,
    body,
    role,
    userId,
    users: ctx.users,
    origin: ctx.origin,
    artistId: (name) => state.artists.find((a) => a.name === name)?.id ?? null,
    addJob: (job) => addJob(state, job).id,
  })
  if (m3) {
    if (m3.status >= 400) {
      const detail = (m3.body as { detail?: unknown } | undefined)?.detail
      if (Array.isArray(detail)) throw new SimValidation(detail as Issue[])
      throw new SimError(m3.status, String(detail ?? "Request failed"))
    }
    return m3
  }

  const host = discoveryHost(state, role, userId, ctx)
  // Refreshes finish (and feeds change) whenever anything reads them.
  if (DISCOVERY_PATH.test(url.pathname)) {
    advanceDiscovery(state.discovery, state.jobs, host)
  }
  const m4 = handleDiscovery(state.discovery, { method, url, body }, host)
  if (m4) {
    if (m4.status >= 400) {
      const { detail, code } = (m4.body ?? {}) as {
        detail?: unknown
        code?: string
      }
      if (Array.isArray(detail)) throw new SimValidation(detail as Issue[])
      throw new SimError(m4.status, String(detail ?? "Request failed"), code)
    }
    return m4
  }

  // Review errors are returned, not thrown, so their bodies ({detail,
  // code} or a 422 list) go out as the server sends them and state they
  // touch (an artwork fetch that fails once) is saved.
  const m5 = handleReview(state.metaReview, { method, url, body })
  if (m5) return m5

  throw new SimError(404, `No fake route for ${method} ${url.pathname}`)
}

/* ------------------------------------------------------------------------ */
/* M4: discovery                                                            */
/* ------------------------------------------------------------------------ */

/** The library side of discovery: ownership, adds and one-album grabs. */
function discoveryHost(
  state: LibrarySimState,
  role: SimRole | undefined,
  userId: number | undefined,
  ctx: SimContext
): DiscoveryHost {
  const roleOf = (id: number) =>
    ctx.users.find((u) => u.id === id)?.role ?? "member"
  const artistId = (name: string) =>
    state.artists.find((a) => a.name === name)?.id ?? null
  return {
    users: ctx.users,
    role,
    userId,
    plays: (id) => artistPlays(state.listening, id),
    owned: (name, id) => {
      const artist = state.artists.find((a) => a.name === name)
      if (
        artist &&
        (artist.monitored ||
          state.albums.some((b) => b.artist_id === artist.id))
      ) {
        return true
      }
      return state.approvals.some(
        (a) =>
          a.user.id === id &&
          a.target.type === "artist" &&
          a.target.name === name
      )
    },
    needsApproval: (id) => needsApproval(state, roleOf(id), id),
    addJob: (job) => addJob(state, job).id,
    job: (id) => {
      const job = state.jobs.find((j) => j.id === id)
      return job
        ? { id: job.id, status: job.status, progress: job.progress }
        : null
    },
    addArtist: (id, name): DiscoverAddResult => {
      // An auto-added artist already has a library row (from its album).
      const existing = state.artists.find((a) => a.name === name)
      const tidalId =
        existing?.tidal_id ??
        demoCatalog.artists.find((a) => a.name === name)?.id ??
        `disc-${name.toLowerCase().replace(/[^a-z0-9]+/g, "-")}`
      if (existing && !existing.tidal_id) existing.tidal_id = tidalId
      const result = handleLibrary(
        state,
        "POST",
        "/api/library/artists",
        { tidal_id: tidalId, name },
        roleOf(id),
        id,
        ctx
      )
      return isPending(result.body)
        ? { status: "pending_approval", artist_id: null }
        : { status: "monitoring", artist_id: artistId(name) }
    },
    grab: (id, name, album): DiscoverGrabResult => {
      if (!state.tidal.download) {
        throw new SimError(
          409,
          "TIDAL isn't connected, so albums can't be grabbed yet.",
          "tidal_not_connected"
        )
      }
      const entry = demoCatalog.albums.find(
        (a) => a.artist === name && a.title === album.title
      )
      if (entry) {
        const result = handleLibrary(
          state,
          "POST",
          "/api/downloads",
          { tidal_id: entry.id },
          roleOf(id),
          id,
          ctx
        )
        const body = result.body as { id: number; status: string }
        return {
          status: isPending(body) ? "pending_approval" : "queued",
          artist_id: artistId(name),
          job_id: body.id,
        }
      }
      // Not in the demo catalog: queue it the way POST /api/downloads would.
      const memberRole = roleOf(id)
      const gb = albumGb(album.tracks)
      checkGbQuota(state, gb, memberRole, id)
      const pending = needsApproval(state, memberRole, id)
      const status = pending ? "pending_approval" : "queued"
      const row = addAlbum(state, {
        title: album.title,
        artist: name,
        tidal_id: `disc-${state.nextId}`,
        cover: album.cover,
        date: `${album.year}-01-01`,
        kind: "ALBUM",
        status,
        tracks: album.tracks,
        quality: "LOSSLESS",
      })
      const job = addJob(state, {
        user_id: id,
        kind: "download",
        title: downloadTitle(name, album.title),
        status,
        progress: 0,
        created_at: new Date().toISOString(),
      })
      if (pending) {
        const approval: SimApproval = {
          id: state.nextId++,
          kind: "download",
          title: job.title,
          user: { id, name: userName(ctx.users, id) },
          created_at: job.created_at,
          target: { type: "download", job_id: job.id },
        }
        state.approvals.push(approval)
        notify(state, ADMIN_IDS, {
          kind: "approval",
          title: "Approval needed",
          body: `${approval.user.name} wants to download ${row.title}`,
        })
      } else if (memberRole === "member") {
        memberUsage(state, id).gb += gb
      }
      return {
        status: pending ? "pending_approval" : "queued",
        artist_id: row.artist_id,
        job_id: job.id,
      }
    },
  }
}

const isPending = (body: unknown) =>
  typeof body === "object" &&
  body !== null &&
  (body as { status?: unknown }).status === "pending_approval"

function stripCatalog(entry: CatalogEntry): CatalogAlbum {
  return {
    id: entry.id,
    title: entry.title,
    artist: entry.artist,
    artist_id: entry.artist_id,
    cover: entry.cover,
    date: entry.date,
    kind: entry.kind,
  }
}

const LIBRARY_PATH =
  /^\/api\/(tidal|catalog|library|downloads|jobs|artists|wanted|calendar|notifications|settings|limits|schedules|approvals|users)(\/|\?|$)/
export const isLibraryPath = (path: string) =>
  LIBRARY_PATH.test(path) ||
  LISTENING_PATH.test(path) ||
  DISCOVERY_PATH.test(path) ||
  REVIEW_PATH.test(path)

/** A Transport for the library endpoints, backed by browser storage. */
export function createLibraryTransport(options: {
  seed: LibrarySeed
  store?: KeyValueStore
  key?: string
  /** Delay for writes, so pending states are visible. Reads are instant. */
  latencyMs?: number
  /** Caller's role; when set, admin-only routes answer 403 for members. */
  role?: () => SimRole | null | undefined
  /** Caller's user id; when set, members only see their own jobs. */
  userId?: () => number | null | undefined
  /** The household for /api/users (defaults to the demo users). */
  users?: () => User[]
}): Transport {
  const store = options.store ?? defaultStore()
  const key = options.key ?? DEMO_LIBRARY_KEY
  const load = (): LibrarySimState => {
    try {
      const raw = store.getItem(key)
      if (raw) {
        const parsed = JSON.parse(raw) as LibrarySimState
        if (parsed.version === 7) return parsed
      }
    } catch {
      // Corrupt state: start over.
    }
    return seedLibraryState(options.seed)
  }

  return async (path, init) => {
    const method = (init.method ?? "GET").toUpperCase()
    // The re-sync preview asks TIDAL on the server, so it is slower still.
    const asksTidal =
      method === "GET" && /^\/api\/artists\/\d+\/resync(\?|$)/.test(path)
    const wait = asksTidal
      ? (options.latencyMs ?? 0) * 3
      : method !== "GET"
        ? (options.latencyMs ?? 0)
        : 0
    if (wait) await new Promise((r) => setTimeout(r, wait))
    const state = load()
    let body: Record<string, unknown> = {}
    try {
      if (typeof FormData !== "undefined" && init.body instanceof FormData) {
        // Multipart (history import): fields by name, files as File.
        body = Object.fromEntries(init.body.entries())
      } else {
        body = init.body ? (JSON.parse(String(init.body)) as typeof body) : {}
      }
    } catch {
      return json(400, { detail: "Invalid JSON body" })
    }
    try {
      const result = handleLibrary(
        state,
        method,
        path,
        body,
        options.role?.() ?? undefined,
        options.userId?.() ?? undefined,
        {
          users: options.users?.() ?? demoHousehold,
          origin:
            typeof location !== "undefined"
              ? location.origin
              : "http://localhost",
        }
      )
      store.setItem(key, JSON.stringify(state))
      return json(result.status, result.body)
    } catch (error) {
      if (error instanceof SimError) {
        const res = json(
          error.status,
          error.code
            ? { detail: error.message, code: error.code }
            : { detail: error.message }
        )
        if (error.retryAfter !== undefined) {
          res.headers.set("Retry-After", String(error.retryAfter))
        }
        return res
      }
      if (error instanceof SimValidation) {
        return json(422, { detail: error.issues })
      }
      throw error
    }
  }
}

function defaultStore(): KeyValueStore {
  return typeof sessionStorage !== "undefined" ? sessionStorage : memoryStore()
}

/* ------------------------------------------------------------------------ */
/* Fake API (dev only)                                                      */
/* ------------------------------------------------------------------------ */

/**
 * A drawn stand-in for a Plex profile picture. Inline, so the demo never
 * fetches one (a real server answers /api/users/{id}/avatar?v=...).
 */
export const DEMO_AVATAR = `data:image/svg+xml,${encodeURIComponent(
  '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#f59e0b"/><stop offset="1" stop-color="#db2777"/></linearGradient></defs><rect width="64" height="64" fill="url(#g)"/><circle cx="32" cy="25" r="11" fill="#fff7ed"/><path d="M12 60c2-12 10-19 20-19s18 7 20 19z" fill="#fff7ed"/></svg>'
)}`

/** People who can sign in to the demo (bootstrap admin and configured). */
export const demoUsers: User[] = [
  {
    id: 1,
    name: "Alex Morgan",
    role: "admin",
    theme: "dark",
    plex_account_id: null,
    login_access: "bootstrap",
    avatar: null,
  },
  {
    id: 2,
    name: "Jordan Lee",
    role: "member",
    theme: "system",
    plex_account_id: 2_873_102,
    login_access: "configured",
    avatar: DEMO_AVATAR,
  },
  {
    id: 3,
    name: "Riley Chen",
    role: "member",
    theme: "light",
    plex_account_id: 3_390_447,
    login_access: "configured",
    avatar: null,
  },
]

/**
 * Plex listening profiles from account sync. Two are listening only (with
 * look-alike names, told apart by plex.tv id); one has an admin grant.
 */
export const demoProfiles: User[] = [
  {
    id: 4,
    name: "Sam Ortiz",
    role: "member",
    theme: "system",
    plex_account_id: 4_118_902,
    login_access: "profile",
    avatar: null,
  },
  {
    id: 5,
    name: "Sam O.",
    role: "member",
    theme: "system",
    plex_account_id: 5_602_177,
    login_access: "profile",
    avatar: null,
  },
  {
    id: 6,
    name: "Taylor Brooks",
    role: "member",
    theme: "system",
    plex_account_id: 4_870_215,
    login_access: "granted",
    avatar: null,
  },
]

/** Everyone on the admin Users page: sign-in accounts plus Plex profiles. */
export const demoHousehold: User[] = [...demoUsers, ...demoProfiles]

/**
 * "demo" (default): signed-in demo household with sample content.
 * "empty": a production-like session (demo: false) to preview empty states.
 */
export type FakeScenario = "demo" | "empty"
export const FAKE_SCENARIO_KEY = "musicbuddy.fake-scenario"
const FAKE_STATE_KEY = "musicbuddy.fake-state"

export interface FakeState {
  userId: number | null
  themes: Record<number, User["theme"]>
}

export interface KeyValueStore {
  getItem(key: string): string | null
  setItem(key: string, value: string): void
}

function memoryStore(): KeyValueStore {
  const map = new Map<string, string>()
  return {
    getItem: (k) => map.get(k) ?? null,
    setItem: (k, v) => void map.set(k, v),
  }
}

const json = (status: number, body?: unknown) =>
  new Response(body === undefined ? null : JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  })

export function createFakeTransport(options?: {
  store?: KeyValueStore
  scenario?: FakeScenario
  latencyMs?: number
}): Transport {
  const store =
    options?.store ??
    (typeof sessionStorage !== "undefined" ? sessionStorage : memoryStore())
  const csrf = "demo-csrf-token"

  const scenario = (): FakeScenario => {
    if (options?.scenario) return options.scenario
    const value =
      typeof localStorage !== "undefined"
        ? localStorage.getItem(FAKE_SCENARIO_KEY)
        : null
    return value === "empty" ? "empty" : "demo"
  }
  const load = (): FakeState => {
    try {
      const raw = store.getItem(FAKE_STATE_KEY)
      if (raw) return JSON.parse(raw) as FakeState
    } catch {
      // Corrupt state: start over.
    }
    return { userId: 1, themes: {} }
  }
  const save = (state: FakeState) =>
    store.setItem(FAKE_STATE_KEY, JSON.stringify(state))
  const currentUser = (state: FakeState) => {
    const user = demoUsers.find((u) => u.id === state.userId)
    return user ? { ...user, theme: state.themes[user.id] ?? user.theme } : null
  }

  return async (path, init) => {
    if (options?.latencyMs !== 0) {
      await new Promise((r) => setTimeout(r, options?.latencyMs ?? 120))
    }
    const method = (init.method ?? "GET").toUpperCase()
    const headers = new Headers(init.headers)
    const state = load()
    const user = currentUser(state)

    if (method !== "GET" && headers.get("X-CSRF-Token") !== csrf) {
      return json(403, { detail: "CSRF token missing or invalid" })
    }

    if (isLibraryPath(path)) {
      if (!user) return json(401, { detail: "Not signed in" })
      const seed: LibrarySeed = scenario() === "demo" ? "demo" : "empty"
      return createLibraryTransport({
        seed,
        store,
        key: `${FAKE_LIBRARY_KEY}.${seed}`,
        role: () => user.role,
        userId: () => user.id,
        users: () =>
          demoHousehold.map((u) => ({
            ...u,
            theme: state.themes[u.id] ?? u.theme,
          })),
      })(path, init)
    }

    switch (`${method} ${path}`) {
      case "GET /api/session": {
        const session: Session = {
          user,
          csrf,
          demo: scenario() === "demo",
          bootstrap: true,
        }
        return json(200, session)
      }
      case "GET /api/version":
        return json(200, { version: "0.1.0-dev" })
      case "POST /api/auth/bootstrap": {
        const body = JSON.parse(String(init.body ?? "{}")) as {
          username?: string
          password?: string
        }
        // "admin" is the real bootstrap account. The fake also lets a demo
        // member sign in by first name ("jordan"), to try account switches.
        const account =
          body.username === "admin"
            ? demoUsers[0]
            : demoUsers.find(
                (u) =>
                  u.role === "member" &&
                  u.name.split(" ")[0]!.toLowerCase() === body.username
              )
        if (!account || !body.password) {
          return json(401, { detail: "Invalid username or password" })
        }
        save({ ...state, userId: account.id })
        return json(204)
      }
      case "POST /api/auth/plex":
        // Real backend returns a plex.tv URL; its callback redirects to "/".
        save({ ...state, userId: 1 })
        return json(200, { url: "/" })
      case "POST /api/auth/logout":
        save({ ...state, userId: null })
        return json(204)
      case "PATCH /api/me/theme": {
        if (!user) return json(401, { detail: "Not signed in" })
        const body = JSON.parse(String(init.body ?? "{}")) as {
          theme?: unknown
        }
        if (!isThemePreference(body.theme)) {
          return json(422, { detail: "Invalid theme" })
        }
        save({ ...state, themes: { ...state.themes, [user.id]: body.theme } })
        return json(204)
      }
      default:
        return json(404, { detail: `No fake route for ${method} ${path}` })
    }
  }
}
