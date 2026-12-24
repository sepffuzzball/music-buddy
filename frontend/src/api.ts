import * as React from "react"
import {
  useMutation,
  useQuery,
  useQueryClient,
  type QueryClient,
} from "@tanstack/react-query"

import { createFakeTransport } from "@/demo"
import type { ThemePreference } from "@/lib/theme"

export type Role = "admin" | "member"

export interface User {
  id: number
  name: string
  role: Role
  theme: ThemePreference
  /** Admin view only (USR-04): this member's adds wait for an admin. */
  needs_approval?: boolean
  /** Admin view only (USR-05): weekly caps; null means no limit. */
  quota_artists_week?: number | null
  quota_gb_week?: number | null
  /** Admin view only: numeric plex.tv account id, when the person has one. */
  plex_account_id?: number | null
  /** Admin view only: how (or whether) this person may sign in. */
  login_access?: LoginAccess
  /**
   * Plex profile picture, a same-origin image URL (e.g.
   * /api/users/{id}/avatar?v=<hash>) that answers 404 when it can't be had.
   * Null without one; older servers omit it.
   */
  avatar?: string | null
}

/**
 * profile: listening-only (made by Plex account sync, can't sign in).
 * granted: an admin granted member sign-in.
 * configured: sign-in set by PLEX_ADMIN_IDS / PLEX_MEMBER_IDS.
 * bootstrap: the local bootstrap admin.
 */
export type LoginAccess = "profile" | "granted" | "configured" | "bootstrap"

export interface UserPatch {
  needs_approval?: boolean
  quota_artists_week?: number | null
  quota_gb_week?: number | null
  /** Grant (member) or revoke sign-in for a Plex profile; strict boolean. */
  plex_login_granted?: boolean
}

export interface Session {
  user: User | null
  csrf: string
  demo: boolean
  bootstrap: boolean
}

export interface VersionInfo {
  version: string
}

export type TidalKind = "personal" | "download"

export interface TidalStatus {
  personal: boolean
  download: boolean
  configured: boolean
}

export interface CatalogArtist {
  id: string
  name: string
}

export interface CatalogAlbum {
  id: string
  title: string
  artist: string
  artist_id: string
  cover: string | null
  date: string | null
  kind: string
}

export interface CatalogResults {
  artists: CatalogArtist[]
  albums: CatalogAlbum[]
}

export const RELEASE_TYPES = [
  "album",
  "ep",
  "single",
  "live",
  "compilation",
  "remix",
] as const
export type ReleaseType = (typeof RELEASE_TYPES)[number]

export const MONITOR_POLICIES = [
  "all",
  "albums",
  "albums_eps",
  "future",
] as const
export type MonitorPolicy = (typeof MONITOR_POLICIES)[number]

export interface LibraryArtist {
  id: number
  name: string
  tidal_id: string | null
  monitored: boolean
  policy: string
  /** LIB-02; older servers omit it (treat as album, EP and single). */
  release_types?: ReleaseType[]
}

export interface ArtistPatch {
  monitored?: boolean
  policy?: MonitorPolicy
  release_types?: ReleaseType[]
}

/** POST /api/library/artists extras; omitted fields keep server defaults. */
export type AddArtistOptions = Pick<ArtistPatch, "policy" | "release_types">

export interface ArtistMonitoring {
  id: number
  name: string
  tidal_id: string | null
  monitored: boolean
  policy: MonitorPolicy
  release_types: ReleaseType[]
}

/** LIB-03: a release a monitored artist has on TIDAL that the library lacks. */
export interface WantedRelease {
  id: number
  title: string
  artist: string
  artist_id: number
  kind: string
  date: string | null
  cover: string | null
  status: string
  tidal_id: string | null
}

export interface WantedListing {
  items: WantedRelease[]
  total: number
}

export const CALENDAR_STATUSES = [
  "announced",
  "available",
  "queued",
  "downloaded",
  "not_on_tidal",
  "skipped",
  "superseded",
] as const
export type CalendarStatus = (typeof CALENDAR_STATUSES)[number]

export interface CalendarRelease {
  id: number
  title: string
  artist: string
  artist_id: number
  kind: string
  /** YYYY-MM-DD */
  date: string
  status: CalendarStatus | (string & {})
  source: string
  cover: string | null
}

export interface CalendarQuery {
  /** YYYY-MM-DD, inclusive */
  start: string
  /** YYYY-MM-DD, inclusive */
  end: string
  artist_id?: number
  kind?: string
  user_id?: number
}

/**
 * CAL-02: whether the user has a feed link. The server never returns the
 * link itself here; it is shown once, from create or rotate.
 */
export interface CalendarFeed {
  exists: boolean
}

/** A freshly made feed link, from create or rotate. Never cache this. */
export interface CalendarFeedLink {
  url: string
}

export interface AppNotification {
  id: number
  kind: string
  title: string
  body: string
  created_at: string
  read: boolean
}

export interface NotificationsListing {
  items: AppNotification[]
  unread: number
}

export type SinglesPolicy = "replace" | "keep_both"

/* API-02 advanced settings; see backend core/settings_store.py. */
export const ARTWORK_SOURCES = ["tidal", "coverartarchive"] as const
export type ArtworkSource = (typeof ARTWORK_SOURCES)[number]
export const AUTOFIX_FIELDS = [
  "ids",
  "explicit",
  "artwork",
  "titles",
  "track_numbers",
] as const
export type AutofixField = (typeof AUTOFIX_FIELDS)[number]

/** Which provider is trusted for each kind of metadata (META-01). */
export interface MetadataAuthority {
  ids: "musicbrainz"
  structure: "musicbrainz"
  availability: "tidal"
  quality: "tidal"
  explicit: "tidal"
  /** Tried in order; at least one, no repeats. */
  artwork: ArtworkSource[]
}

export interface MetadataSettings {
  authority: MetadataAuthority
  /** Fields fixed in place; the rest go to Review (META-03). */
  autofix: AutofixField[]
  /** The whole library is re-verified once every this many nights. */
  nights: number
}

export type DuplicatesPolicy = "review" | "keep_best"

export interface LibraryMaintenanceSettings {
  duplicates_policy: DuplicatesPolicy
  upgrades_enabled: boolean
}

export const DISCOVERY_SOURCE_KEYS = [
  "listenbrainz",
  "lastfm",
  "tidal",
] as const

export interface DiscoveryTuning {
  source_weights: Record<(typeof DISCOVERY_SOURCE_KEYS)[number], number>
  half_life_days: number
  window_days: number
  max_seeds: number
  favorite_weight: number
  agreement_boost: number
  popularity_damping: number
  popularity_pivot: number
  snooze_days: number
  promote_plays: number
  cache_days: number
  feed_size: number
}

/** GET/PATCH /api/settings (admin). Pairs are [min, max] seconds. */
export interface ServerSettings {
  musicbrainz_rps: number
  tidal_rps: number
  tidal_burst: number
  lastfm_rps: number
  download_concurrency: number
  track_pause_s: [number, number]
  album_pause_s: [number, number]
  bandwidth_mb_s: number
  daily_tracks: number
  daily_gb: number
  disk_min_free_pct: number
  quiet_hours_start: string | null
  quiet_hours_end: string | null
  timezone: string
  schedules: Record<string, string>
  /** Masked on read; PATCH replaces the whole list. */
  apprise_urls: string[]
  singles_policy: SinglesPolicy
  standard_only: boolean
  allow_lossy: boolean
  auto_download: boolean
  recycle_days: number
  review_threshold: number
  /**
   * Nested groups (API-02). PATCH replaces each one whole, so send the
   * complete object. Older servers omit them.
   */
  metadata?: MetadataSettings
  library?: LibraryMaintenanceSettings
  discovery?: DiscoveryTuning
}

export type SettingsPatch = Partial<ServerSettings>

export interface ProviderLimit {
  provider: string
  blocked_until: string | null
  consecutive_429: number
}

export interface Limits {
  usage_today: { tracks: number; bytes: number }
  caps: { tracks: number; gb: number }
  providers: ProviderLimit[]
  quiet_now: boolean
  disk_ok: boolean
  queue_depth: number
}

export interface Schedule {
  name: string
  cron: string
  last_run: string | null
  next_run: string | null
}

export interface Approval {
  id: number
  kind: string
  title: string
  user: { id: number; name: string }
  created_at: string
}

export type ApprovalDecision = "approve" | "reject"

export interface LibraryAlbum {
  id: number
  title: string
  artist: string
  artist_id: number
  tidal_id: string | null
  cover: string | null
  date: string | null
  kind: string
  status: string
  tracks: number
  quality: string
}

export interface ReviewEntry {
  id: number
  title: string
  artist: string
  album: string
  /** 0-1 or 0-100; see confidencePercent(). */
  confidence: number
}

export interface LibraryListing {
  artists: LibraryArtist[]
  albums: LibraryAlbum[]
  review: ReviewEntry[]
  /** Albums matching the filter, across all pages. */
  total: number
  /**
   * Review rows matching the filter, across all pages. Older servers omit
   * it; treat that as "this page is all there is" (see reviewTotal()).
   */
  review_total?: number
}

/**
 * A review track's file right now (GET /api/library/review/{id}/file, admin).
 * `path` is relative to the library root; `version` is an opaque fingerprint
 * the recycle request echoes back so a file that changed since is refused.
 */
export interface ReviewFile {
  path: string
  version: string
}

/** review_total, falling back to the rows in hand when a server omits it. */
export const reviewTotal = (listing: LibraryListing) =>
  listing.review_total ?? listing.review.length

export interface LibraryQuery {
  q?: string
  offset?: number
  limit?: number
}

/** One row of GET /api/library/artists (sorted by name). */
export interface LibraryArtistSummary {
  id: number
  name: string
  tidal_id: string | null
  mbid: string | null
  monitored: boolean
  policy: string
  release_types: ReleaseType[]
  /** Albums of theirs in the library (owned, not wanted). */
  albums: number
  cover: string | null
}

export interface ArtistListing {
  items: LibraryArtistSummary[]
  /** Artists matching the filter, across all pages. */
  total: number
}

/** GET /api/library/summary: whole-library counts, not just loaded pages. */
export interface LibrarySummary {
  artists: { total: number; monitored: number; in_library: number }
  albums: {
    /** Albums in the library (not wanted). */
    owned: number
    tracks: number
    /** Artists with at least one owned album. */
    artists: number
    /** Owned albums by kind; only kinds present (a missing key is 0). */
    by_kind: Record<string, number>
  }
  wanted: {
    /** Exactly the Wanted list; use this for the headline. */
    total: number
    /**
     * Monitored artists' albums in each status. Counted independently of
     * total, so they need not add up to it.
     */
    wanted: number
    queued: number
    downloading: number
    failed: number
    /** Monitored artists the wanted list comes from. */
    artists: number
  }
  upcoming: { total: number }
  review: { open: number }
}

/** A release the calendar expects from this artist. */
export interface ArtistUpcoming {
  id: number
  title: string
  kind: string
  /** YYYY-MM-DD, when known. */
  release_date: string | null
  status: string
  tidal_id: string | null
  cover: string | null
}

/** GET /api/artists/{id}: the artist page (404 when there is none). */
export interface ArtistDetail {
  artist: LibraryArtistSummary
  owned: LibraryAlbum[]
  /** Wanted, queued, downloading or failed releases. */
  missing: LibraryAlbum[]
  upcoming: ArtistUpcoming[]
}

export interface ArtistTopTrack {
  id: string
  title: string
  url: string
  album: string | null
  /** Seconds. */
  duration: number | null
}

/**
 * GET /api/artists/{id}/tidal: extras from TIDAL. 400 when the shared
 * download account isn't linked, 503 while TIDAL rate limits, 502 when
 * TIDAL fails. `linked` is false when the artist has no TIDAL match.
 */
/** A release a re-sync would download from TIDAL. */
export interface ResyncDownload {
  tidal_id: string
  title: string
  /** Release kind, e.g. "album", "ep". */
  kind: string
  release_date: string | null
}

/**
 * GET /api/artists/{id}/resync: what a re-sync from TIDAL would do. The
 * server asks TIDAL for it, so it can be slow, 503 (busy, Retry-After) or
 * 502.
 */
export interface ArtistResyncPreview {
  /** Owned albums (and their tracks) that move to the recycle folder. */
  albums: number
  tracks: number
  /** Size on disk, when the server knows it. */
  bytes: number | null
  /** Album folders, at most 50; albums says how many there are in all. */
  paths: string[]
  /** Reasons it can't run now (text to show); empty when it can. */
  blockers: string[]
  /** What downloads again under the current policy, as TIDAL has it. */
  will_download: ResyncDownload[]
  /** Owned albums that leave and don't come back under the policy. */
  not_returning: { id: number; title: string }[]
  /** The monitoring the downloads follow. */
  policy: string | null
  release_types: string[]
  /** Echo to POST so the server can tell the preview is still current. */
  version: string
}

export interface ArtistTidal {
  linked: boolean
  image: string | null
  bio: string | null
  top_tracks: ArtistTopTrack[]
  tidal_url: string | null
}

export interface Job {
  id: number
  kind: string
  title: string
  status: string
  progress: number
  error: string | null
  created_at: string
  finished_at: string | null
  /** M2 additions; older servers omit them. */
  started_at?: string | null
  attempts?: number
  priority?: number
  warnings?: string[]
  /**
   * When a waiting job runs next. Downloads held back by quiet hours, caps,
   * a TIDAL pause or a quota stay "queued" with this in the future.
   */
  next_run?: string | null
}

export const JOB_RUN_STATUSES = [
  "running",
  "done",
  "failed",
  "stopped",
  "deferred",
] as const
export type JobRunStatus = (typeof JOB_RUN_STATUSES)[number]

/**
 * One attempt at a job (GET /api/jobs/{id}/runs; owner or admin). Runs
 * arrive oldest first. `attempt` counts within a retry cycle, so it starts
 * over at 1 after a manual retry and is not unique within a job.
 */
export interface JobRun {
  attempt: number
  status: JobRunStatus | (string & {})
  error: string | null
  started_at: string
  finished_at: string | null
}

export interface JobsListing {
  jobs: Job[]
  downloads_enabled: boolean
  /** Jobs matching the query before paging; older servers omit it. */
  total?: number
  /** Every job type this user can see, regardless of filter and page. */
  kinds?: string[]
}

/** Optional paging for GET /api/jobs; no arguments lists every job. */
export interface JobsQuery {
  /** Exact job type, e.g. "download". */
  kind?: string
  /** 1-100. */
  limit?: number
  offset?: number
}

export type JobAction = "pause" | "resume" | "retry" | "cancel"

/** What the library, download and job mutations answer with. */
export interface Created {
  id: number
  /** "pending_approval" when an admin has to approve it first (USR-04). */
  status?: string
}

/** 202 from PATCH /api/artists/{id}: an admin has to approve it (USR-04). */
export interface PendingApproval {
  /** The approval job's id. */
  id: number
  status: "pending_approval"
}

export const isPendingApproval = (result: unknown): result is PendingApproval =>
  typeof result === "object" &&
  result !== null &&
  (result as { status?: unknown }).status === "pending_approval"

/* ------------------------------------------------------------------------ */
/* M3: listening history, stats, now playing and integrations               */
/* ------------------------------------------------------------------------ */

export interface UserRef {
  id: number
  name: string
}

export const LISTEN_CLIENTS = [
  "plexamp",
  "plex",
  "music_assistant",
  "other",
] as const
export type ListenClient = (typeof LISTEN_CLIENTS)[number]

/** One active player (SCR-07 home hero). `user` is null when unattributed. */
export interface NowPlayingItem {
  user: UserRef | null
  artist: string
  track: string
  release: string | null
  cover: string | null
  state: "playing" | "paused"
  /** Position at `updated_at`. */
  position_ms: number
  duration_ms: number | null
  client: ListenClient | (string & {})
  player: string | null
  updated_at: string
}

export const STATS_SCOPES = ["me", "household", "user"] as const
export type StatsScope = (typeof STATS_SCOPES)[number]
export const STATS_RANGES = ["week", "month", "year", "all"] as const
export type StatsRange = (typeof STATS_RANGES)[number]

export interface StatsQuery {
  scope: StatsScope
  /** Only with scope "user" (admins). */
  user_id?: number
  range: StatsRange
  /** Viewer IANA time zone; defaults to the server setting. */
  tz?: string
}

export interface ListeningStats {
  top_artists: { name: string; artist_id: number | null; plays: number }[]
  top_albums: {
    title: string
    artist: string
    plays: number
    cover: string | null
  }[]
  top_tracks: { title: string; artist: string; plays: number }[]
  /** 24 buckets, hour 0 first. */
  by_hour: number[]
  /** 7 buckets, Monday first. */
  by_weekday: number[]
  new_artists: { name: string; first_played: string }[]
  total_plays: number
  total_ms: number
}

export const LISTEN_SOURCES = [
  "plex_webhook",
  "plex_history",
  "listenbrainz",
  "import_listenbrainz",
  "import_lastfm",
] as const
export type ListenSource = (typeof LISTEN_SOURCES)[number]

export interface RecentListen {
  id: number
  user: UserRef | null
  artist: string
  track: string
  release: string | null
  listened_at: string
  source: ListenSource | (string & {})
  client: ListenClient | (string & {})
  /** False until the listen is matched to a known recording. */
  matched: boolean
}

export interface RecentListensQuery {
  scope: StatsScope
  user_id?: number
  limit?: number
}

export const IMPORT_FORMATS = ["listenbrainz_zip", "lastfm_csv"] as const
export type ImportFormat = (typeof IMPORT_FORMATS)[number]
/** Uploads above this answer 413. */
export const IMPORT_MAX_BYTES = 200 * 1024 * 1024

/** INT-11: whether a submission token exists; the token itself is never re-sent. */
export interface ListenTokenStatus {
  exists: boolean
  submit_url: string
}

/** A freshly made token, from create or rotate. Shown once; never cache it. */
export interface ListenToken {
  token: string
  submit_url: string
}

/** INT-18: forwarding each person's listens to their own profiles. */
export interface RelayStatus {
  lastfm: { configured: boolean; linked: boolean; username: string | null }
  listenbrainz: { linked: boolean; username: string | null }
}

export type RelayTarget = "lastfm" | "listenbrainz"

/** INT-06/07 (admin). The webhook URL is a secret shown once. */
export interface PlexWebhookStatus {
  exists: boolean
  account_zero_warning: boolean
}

export interface PlexAccount {
  id: number
  /** Server-local account id from the webhook payload (owner is 1). */
  server_account_id: number
  name: string
  plex_account_id: number | string | null
  user: UserRef | null
  unattributed_listens: number
}

/* ------------------------------------------------------------------------ */
/* M4: discovery feed, feedback and auto-add preferences                    */
/* ------------------------------------------------------------------------ */

export const DISCOVER_SOURCES = ["listenbrainz", "lastfm", "tidal"] as const
export type DiscoverSource = (typeof DISCOVER_SOURCES)[number]

/** me | household for everyone; user (with user_id) for admins only. */
export interface DiscoverQuery {
  scope: StatsScope
  user_id?: number
}

/** DIS-06: one recommended artist. Score is 0-100. */
export interface DiscoverItem {
  id: number
  artist_key: string
  name: string
  image: string | null
  genres: string[]
  top_tracks: { title: string; url: string }[]
  tidal_url: string | null
  score: number
  /** DIS-05: "Because you played Artist A (42 plays) and Artist B". */
  explanation: string
  sources: (DiscoverSource | (string & {}))[]
}

export interface DiscoverFeed {
  items: DiscoverItem[]
  /** When this feed was last computed; null before the first run. */
  computed_at: string | null
  /** A refresh (nightly or on demand) is running for this feed. */
  refreshing: boolean
  /**
   * The latest refresh job for this scope, for its progress. Household
   * refreshes have no owner, so members never see them in /api/jobs: this
   * is the only place to follow them.
   */
  refresh_job?: DiscoverRefreshJob | null
  /**
   * Why `items` is empty; null when it isn't. Older servers omit it (see
   * emptyFeedReason in lib/discover).
   */
  empty_reason?: DiscoverEmptyReason | null
}

export interface DiscoverRefreshJob {
  id: number
  status: string
  /** 0-100 */
  progress: number
}

export type DiscoverEmptyReason = "not_computed" | "no_history" | "all_hidden"

export type DiscoverRefreshScope = "me" | "household"

export interface DiscoverAddResult {
  status: "monitoring" | "pending_approval"
  /** Null while an admin still has to approve the add. */
  artist_id: number | null
}

export interface DiscoverGrabResult {
  status: "queued" | "pending_approval" | "no_album"
  artist_id: number | null
  job_id: number | null
}

export type DiscoverFeedbackKind = "dismissed" | "snoozed"

/** An artist hidden from the feed: "not interested" or "later". */
export interface DiscoverFeedback {
  artist_key: string
  name: string
  kind: DiscoverFeedbackKind
  /** Snoozes only: when the artist may come back. */
  until: string | null
}

/** DIS-07 per person; needs_approval (USR-04) is read-only here. */
export interface DiscoveryPrefs {
  auto_add: boolean
  min_score: number
  weekly_cap: number
  needs_approval: boolean
  auto_adds_this_week: number
}

export type DiscoveryPrefsPatch = Partial<
  Pick<DiscoveryPrefs, "auto_add" | "min_score" | "weekly_cap">
>

/** Weekly auto-add cap bounds (DIS-07). */
export const DISCOVERY_CAP_MAX = 20
/** How long "Later" hides an artist. */
export const SNOOZE_DAYS = 30

/* ------------------------------------------------------------------------ */
/* M5: metadata review (META-03) and duplicates (LIB-05), admin only         */
/* ------------------------------------------------------------------------ */

export const META_REVIEW_KINDS = ["drift", "duplicate"] as const
export type MetaReviewKind = (typeof META_REVIEW_KINDS)[number]
export type MetaReviewStatus = "open" | "applied" | "dismissed"
export type MetaReviewSource = "musicbrainz" | "tidal" | "coverartarchive"

export interface TrackQuality {
  codec: string | null
  bit_depth: number | null
  sample_rate: number | null
  bitrate: number | null
}

/** One copy of a duplicated recording. */
export interface DuplicateCandidate {
  track_id: number
  album_id: number
  album_title: string
  artist: string
  disc: number
  number: number
  title: string
  path: string
  quality: TrackQuality
  /** False when the file is gone from disk: it can't be the one kept. */
  exists: boolean
}

/** How a drift item's current and proposed values are shaped. */
export const DRIFT_VALUE_TYPES = [
  "text",
  "number",
  "bool",
  "track_position",
  "image",
  "ids",
  "availability",
  "info",
] as const
export type DriftValueType = (typeof DRIFT_VALUE_TYPES)[number]

export interface TrackPosition {
  disc: number
  number: number
}

/**
 * current / proposed per value_type: text string; number int; bool
 * boolean; track_position {disc, number}; image {url}; ids {key: id};
 * availability {available}; info string. Any of them may be null.
 */
export type DriftValue =
  | string
  | number
  | boolean
  | TrackPosition
  | { url: string }
  | Record<string, string | null>
  | { available: boolean }
  | null

/**
 * A tag that differs from its source (drift: field, current, proposed) or a
 * recording held more than once (duplicate: candidates).
 */
export interface MetaReviewItem {
  id: number
  kind: MetaReviewKind
  status: MetaReviewStatus
  album: { id: number; title: string; artist: string } | null
  track: { id: number; title: string; disc: number; number: number } | null
  field: string | null
  /** Drift only; unknown types are shown as a JSON summary. */
  value_type?: DriftValueType | (string & {})
  /** Drift only: false is informational (Dismiss only, never applied). */
  actionable?: boolean
  current: DriftValue | unknown
  proposed: DriftValue | unknown
  source: MetaReviewSource | (string & {}) | null
  candidates: DuplicateCandidate[]
  recommended_track_id: number | null
  /** Duplicates only: the copies may be different recordings. */
  ambiguous?: boolean
  created_at: string
}

/** Error codes review actions answer with (409, 502). */
export type MetaReviewErrorCode =
  | "not_actionable"
  | "artwork_fetch_failed"
  | "keeper_missing"
  | "keeper_changed"

export interface MetaReviewListing {
  items: MetaReviewItem[]
  next_cursor: string | null
}

export interface MetaReviewQuery {
  kind?: MetaReviewKind | "all"
  status?: MetaReviewStatus
  limit?: number
  cursor?: string
}

export interface MetaReviewCounts {
  drift: number
  duplicate: number
}

/** Same signature as window.fetch so the fake can stand in for the network. */
export type Transport = (path: string, init: RequestInit) => Promise<Response>

export class ApiError extends Error {
  readonly status: number
  /** The raw `detail`, e.g. FastAPI's 422 list of `{loc, msg}`. */
  readonly detail: unknown
  /** A machine-readable reason some errors carry, e.g. discovery 409s. */
  readonly code: string | undefined
  /** Seconds from a Retry-After header (e.g. TIDAL busy, 503), if any. */
  readonly retryAfter: number | undefined

  constructor(
    status: number,
    message: string,
    detail?: unknown,
    code?: string,
    retryAfter?: number
  ) {
    super(message)
    this.name = "ApiError"
    this.status = status
    this.detail = detail
    this.code = code
    this.retryAfter = retryAfter
  }
}

/** Retry-After as seconds: a number of seconds or an HTTP date. */
export function retryAfterSeconds(
  value: string | null,
  now = Date.now()
): number | undefined {
  if (!value) return undefined
  const text = value.trim()
  if (/^\d+$/.test(text)) return Number(text)
  const at = Date.parse(text)
  return Number.isNaN(at)
    ? undefined
    : Math.max(0, Math.ceil((at - now) / 1000))
}

interface ValidationIssue {
  loc?: unknown[]
  msg?: string
}

/**
 * An error body's `code`: at the top level (`{detail, code}`) or inside an
 * object detail (`{detail: {message, code}}`).
 */
function errorCode(data: { detail?: unknown; code?: unknown }) {
  if (typeof data.code === "string") return data.code
  const detail = data.detail as { code?: unknown } | null | undefined
  if (detail && typeof detail === "object" && typeof detail.code === "string")
    return detail.code
  return undefined
}

/** First message of a FastAPI-style validation list, for the toast. */
function detailMessage(detail: unknown): string | null {
  if (typeof detail === "string") return detail
  if (detail && typeof detail === "object" && !Array.isArray(detail)) {
    const { message, msg } = detail as { message?: unknown; msg?: unknown }
    if (typeof message === "string") return message
    if (typeof msg === "string") return msg
  }
  if (Array.isArray(detail)) {
    const first = detail[0] as ValidationIssue | undefined
    if (first && typeof first.msg === "string") return first.msg
  }
  return null
}

const qs = (params: Record<string, string | number | boolean | undefined>) =>
  new URLSearchParams(
    Object.entries(params)
      .filter(([, v]) => v !== undefined && v !== "")
      .map(([k, v]) => [k, String(v)])
  ).toString()

const MUTATING = new Set(["POST", "PUT", "PATCH", "DELETE"])

export function createApiClient(transport: Transport) {
  let csrf: string | undefined

  async function request<T>(
    method: string,
    path: string,
    body?: unknown
  ): Promise<T> {
    const headers: Record<string, string> = { Accept: "application/json" }
    // Multipart bodies set their own Content-Type (with the boundary).
    const form = typeof FormData !== "undefined" && body instanceof FormData
    if (body !== undefined && !form)
      headers["Content-Type"] = "application/json"
    if (MUTATING.has(method) && csrf) headers["X-CSRF-Token"] = csrf

    const res = await transport(path, {
      method,
      headers,
      credentials: "same-origin",
      body:
        body === undefined
          ? undefined
          : form
            ? (body as FormData)
            : JSON.stringify(body),
    })
    if (!res.ok) {
      let message = res.statusText || `Request failed (${res.status})`
      let detail: unknown
      let code: string | undefined
      try {
        const data = (await res.json()) as { detail?: unknown; code?: unknown }
        detail = data.detail
        code = errorCode(data)
        message = detailMessage(data.detail) ?? message
      } catch {
        // Non-JSON error body: keep the status text.
      }
      // Plain-string details are already the message; keep structured ones.
      throw new ApiError(
        res.status,
        message,
        typeof detail === "string" ? undefined : detail,
        code,
        retryAfterSeconds(res.headers.get("Retry-After"))
      )
    }
    if (res.status === 204) return undefined as T
    const text = await res.text()
    return (text ? JSON.parse(text) : undefined) as T
  }

  return {
    async session() {
      const session = await request<Session>("GET", "/api/session")
      csrf = session.csrf
      return session
    },
    version: () => request<VersionInfo>("GET", "/api/version"),
    users: () => request<User[]>("GET", "/api/users"),
    bootstrapLogin: (username: string, password: string) =>
      request<void>("POST", "/api/auth/bootstrap", { username, password }),
    plexLogin: () => request<{ url: string }>("POST", "/api/auth/plex"),
    logout: () => request<void>("POST", "/api/auth/logout"),
    setTheme: (theme: ThemePreference) =>
      request<void>("PATCH", "/api/me/theme", { theme }),

    tidalStatus: () => request<TidalStatus>("GET", "/api/tidal"),
    /**
     * Starts a TIDAL sign-in. "personal" (any user; favorites for discovery
     * only): navigate this tab to `url`; the server callback links it and
     * returns to /settings. "download" (admin; the shared account that powers
     * catalog search and downloads): open `url`, then paste the address TIDAL
     * ends on into completeTidal().
     */
    connectTidal: (kind: TidalKind) =>
      request<{ url: string }>("POST", "/api/tidal/connect", { kind }),
    /** Admin only: finishes the shared download account sign-in. */
    completeTidal: (redirect: string) =>
      request<void>("POST", "/api/tidal/complete", { redirect }),
    disconnectTidal: (kind: TidalKind) =>
      request<void>("DELETE", `/api/tidal/${kind}`),
    searchCatalog: (q: string) =>
      request<CatalogResults>(
        "GET",
        `/api/catalog?${new URLSearchParams({ q }).toString()}`
      ),
    artistAlbums: (artistId: string) =>
      request<CatalogAlbum[]>(
        "GET",
        `/api/catalog/artists/${encodeURIComponent(artistId)}/albums`
      ),
    library: ({ q = "", offset = 0, limit = 100 }: LibraryQuery = {}) =>
      request<LibraryListing>(
        "GET",
        `/api/library?${new URLSearchParams({
          q,
          offset: String(offset),
          limit: String(limit),
        }).toString()}`
      ),
    /**
     * Library artists by name. Without a limit the server answers every
     * matching artist at once; with one (1-100), that page.
     */
    artists: ({ q = "", offset, limit }: LibraryQuery = {}) =>
      request<ArtistListing>(
        "GET",
        `/api/library/artists?${qs({ q, offset, limit })}`
      ),
    /** Household-wide counts for the Library overview. */
    librarySummary: () =>
      request<LibrarySummary>("GET", "/api/library/summary"),
    artist: (id: number) => request<ArtistDetail>("GET", `/api/artists/${id}`),
    artistTidal: (id: number) =>
      request<ArtistTidal>("GET", `/api/artists/${id}/tidal`),
    /** Admin: link a library artist to a TIDAL artist, identity only. */
    matchTidalArtist: (artistId: number, tidalId: string) =>
      request<{ id: number; tidal_id: string }>(
        "POST",
        `/api/artists/${artistId}/tidal`,
        { tidal_id: tidalId }
      ),
    /** Admin: what a re-sync from TIDAL would move and download. */
    artistResyncPreview: (id: number) =>
      request<ArtistResyncPreview>("GET", `/api/artists/${id}/resync`),
    /**
     * Admin: start the re-sync shown by artistResyncPreview(); send its
     * version. 409 (with a reason) when it went stale or is blocked.
     */
    artistResync: (id: number, version: string) =>
      request<Created>("POST", `/api/artists/${id}/resync`, { version }),
    importLibrary: () => request<Created>("POST", "/api/library/import"),
    resolveReview: (id: number, mbid: string) =>
      request<Created>("PATCH", `/api/library/review/${id}`, { mbid }),
    /** Admin: keep the file as is and stop flagging it, even on re-import. */
    ignoreReview: (id: number) =>
      request<Created>("POST", `/api/library/review/${id}/ignore`),
    /** Admin: where a review track's file is now, to confirm a recycle. */
    reviewFile: (id: number) =>
      request<ReviewFile>("GET", `/api/library/review/${id}/file`),
    /** Admin: move the file to the recycle folder; send reviewFile() as is. */
    recycleReview: (id: number, file: ReviewFile) =>
      request<Created>("POST", `/api/library/review/${id}/recycle`, {
        path: file.path,
        version: file.version,
      }),
    /**
     * Omitted policy/release types keep the server defaults. 409 carries a
     * readable reason (e.g. several unlinked library artists share the name).
     */
    addArtist: (
      tidalId: string,
      name: string,
      options: AddArtistOptions = {}
    ) =>
      request<Created>("POST", "/api/library/artists", {
        tidal_id: tidalId,
        name,
        ...(options.policy ? { policy: options.policy } : {}),
        ...(options.release_types
          ? { release_types: options.release_types }
          : {}),
      }),
    queueDownload: (tidalId: string) =>
      request<Created>("POST", "/api/downloads", { tidal_id: tidalId }),
    jobs: () => request<JobsListing>("GET", "/api/jobs"),
    /** The Jobs page: one page of jobs, optionally of a single type. */
    jobsPage: ({ kind, limit, offset }: JobsQuery) =>
      request<JobsListing>("GET", `/api/jobs?${qs({ kind, limit, offset })}`),
    jobAction: (id: number, action: JobAction) =>
      request<Created>("POST", `/api/jobs/${id}/${action}`),
    jobRuns: (id: number) =>
      request<{ items: JobRun[] }>("GET", `/api/jobs/${id}/runs`),

    /**
     * 200 with the artist, or 202 with a PendingApproval when a member who
     * needs approval turns monitoring on (the artist stays unmonitored).
     */
    updateArtist: (id: number, patch: ArtistPatch) =>
      request<ArtistMonitoring | PendingApproval>(
        "PATCH",
        `/api/artists/${id}`,
        patch
      ),
    wanted: ({
      offset = 0,
      limit = 100,
    }: { offset?: number; limit?: number } = {}) =>
      request<WantedListing>("GET", `/api/wanted?${qs({ offset, limit })}`),
    calendar: (query: CalendarQuery) =>
      request<{ items: CalendarRelease[] }>(
        "GET",
        `/api/calendar?${qs({ ...query })}`
      ),
    calendarFeed: () => request<CalendarFeed>("GET", "/api/calendar/feed"),
    createCalendarFeed: () =>
      request<CalendarFeedLink>("POST", "/api/calendar/feed"),
    rotateCalendarFeed: () =>
      request<CalendarFeedLink>("POST", "/api/calendar/feed/rotate"),
    notifications: (unread?: boolean) =>
      request<NotificationsListing>(
        "GET",
        `/api/notifications${unread ? "?unread=true" : ""}`
      ),
    markNotificationsRead: (ids?: number[]) =>
      request<void>("POST", "/api/notifications/read", ids ? { ids } : {}),
    settings: () => request<ServerSettings>("GET", "/api/settings"),
    updateSettings: (patch: SettingsPatch) =>
      request<ServerSettings>("PATCH", "/api/settings", patch),
    testNotifications: () =>
      request<void>("POST", "/api/settings/notifications/test"),
    limits: () => request<Limits>("GET", "/api/limits"),
    schedules: () => request<{ items: Schedule[] }>("GET", "/api/schedules"),
    approvals: () => request<{ items: Approval[] }>("GET", "/api/approvals"),
    decideApproval: (id: number, decision: ApprovalDecision) =>
      request<void>("POST", `/api/approvals/${id}/${decision}`),
    updateUser: (id: number, patch: UserPatch) =>
      request<User>("PATCH", `/api/users/${id}`, patch),

    nowPlaying: () =>
      request<{ items: NowPlayingItem[] }>("GET", "/api/now-playing"),
    stats: (query: StatsQuery) =>
      request<ListeningStats>("GET", `/api/stats?${qs({ ...query })}`),
    recentListens: (query: RecentListensQuery) =>
      request<{ items: RecentListen[] }>(
        "GET",
        `/api/listens/recent?${qs({ ...query })}`
      ),
    /** Multipart upload; progress via the jobs list (kind listen_import). */
    importListens: (file: File, format: ImportFormat) => {
      const body = new FormData()
      body.append("format", format)
      body.append("file", file, file.name)
      return request<{ id: number }>("POST", "/api/listens/import", body)
    },
    listenToken: () =>
      request<ListenTokenStatus>("GET", "/api/me/listen-token"),
    /** Creates or rotates; the old token stops working at once. */
    issueListenToken: () =>
      request<ListenToken>("POST", "/api/me/listen-token"),
    relay: () => request<RelayStatus>("GET", "/api/relay"),
    /** Navigate this tab to `url`; Last.fm returns to /settings. */
    connectLastfm: () =>
      request<{ url: string }>("POST", "/api/relay/lastfm/connect"),
    linkListenBrainz: (token: string) =>
      request<{ linked: boolean; username: string | null }>(
        "POST",
        "/api/relay/listenbrainz",
        { token }
      ),
    unlinkRelay: (target: RelayTarget) =>
      request<void>("DELETE", `/api/relay/${target}`),
    plexWebhook: () =>
      request<PlexWebhookStatus>("GET", "/api/admin/plex-webhook"),
    rotatePlexWebhook: () =>
      request<{ url: string }>("POST", "/api/admin/plex-webhook/rotate"),
    plexAccounts: () =>
      request<{ items: PlexAccount[] }>("GET", "/api/admin/plex-accounts"),
    mapPlexAccount: (id: number, userId: number | null) =>
      request<PlexAccount>("PATCH", `/api/admin/plex-accounts/${id}`, {
        user_id: userId,
      }),

    discover: (query: DiscoverQuery) =>
      request<DiscoverFeed>("GET", `/api/discover?${qs({ ...query })}`),
    /** 202 with the refresh job; 429 when refreshed too recently. */
    refreshDiscover: (scope: DiscoverRefreshScope) =>
      request<{ id: number }>("POST", "/api/discover/refresh", { scope }),
    discoverAdd: (id: number) =>
      request<DiscoverAddResult>("POST", `/api/discover/${id}/add`),
    /** 409 when no TIDAL download account is linked. */
    discoverGrab: (id: number) =>
      request<DiscoverGrabResult>("POST", `/api/discover/${id}/grab`),
    discoverDismiss: (id: number) =>
      request<{ ok: boolean }>("POST", `/api/discover/${id}/dismiss`),
    discoverSnooze: (id: number, days?: number) =>
      request<{ ok: boolean; until: string }>(
        "POST",
        `/api/discover/${id}/snooze`,
        days === undefined ? {} : { days }
      ),
    discoverFeedback: () =>
      request<{ items: DiscoverFeedback[] }>("GET", "/api/discover/feedback"),
    restoreDiscoverFeedback: (artistKey: string) =>
      request<void>(
        "DELETE",
        `/api/discover/feedback/${encodeURIComponent(artistKey)}`
      ),
    discoveryPrefs: () =>
      request<DiscoveryPrefs>("GET", "/api/me/discovery-prefs"),
    updateDiscoveryPrefs: (patch: DiscoveryPrefsPatch) =>
      request<DiscoveryPrefs>("PATCH", "/api/me/discovery-prefs", patch),
    memberDiscoveryPrefs: (userId: number) =>
      request<DiscoveryPrefs>(
        "GET",
        `/api/admin/users/${userId}/discovery-prefs`
      ),
    updateMemberDiscoveryPrefs: (userId: number, patch: DiscoveryPrefsPatch) =>
      request<DiscoveryPrefs>(
        "PATCH",
        `/api/admin/users/${userId}/discovery-prefs`,
        patch
      ),

    reviewItems: (query: MetaReviewQuery = {}) =>
      request<MetaReviewListing>("GET", `/api/review?${qs({ ...query })}`),
    reviewCounts: () => request<MetaReviewCounts>("GET", "/api/review/counts"),
    /** Drift: writes the proposed tag. 409 once it isn't open. */
    applyDrift: (id: number) =>
      request<unknown>("POST", `/api/review/${id}/apply`, {}),
    /** Duplicate: keeps one copy; the others go to the recycle folder. */
    keepDuplicate: (id: number, keepTrackId: number) =>
      request<unknown>("POST", `/api/review/${id}/apply`, {
        keep_track_id: keepTrackId,
      }),
    dismissReview: (id: number) =>
      request<unknown>("POST", `/api/review/${id}/dismiss`),
  }
}

export type ApiClient = ReturnType<typeof createApiClient>

// Dev without VITE_API_PROXY uses the fake; builds always hit the same origin.
const transport: Transport = __MB_FAKE_API__
  ? createFakeTransport()
  : (path, init) => fetch(path, init)

export const api = createApiClient(transport)

/** Who a protected query belongs to; null before anyone signs in. */
export type UserScope = number | null

export const queryKeys = {
  session: ["session"] as const,
  version: ["version"] as const,
  users: (userId: UserScope) => ["users", userId] as const,
}

/**
 * Roots of every query whose data depends on who is signed in. Their keys
 * are `[root, userId, ...]`, and they are dropped whenever the user changes,
 * so a same-tab account switch never shows the previous user's data.
 */
export const PROTECTED_QUERY_ROOTS: readonly string[] = [
  "users",
  "tidal",
  "jobs",
  "library",
  "catalog",
  "artists",
  "wanted",
  "calendar",
  "notifications",
  "settings",
  "limits",
  "schedules",
  "approvals",
  "listening",
  "plex",
  "discover",
  "review",
]

/**
 * Cancels in-flight requests for, and forgets, every protected query; with
 * `keep`, the queries already scoped to that user are left alone.
 */
export async function clearProtectedQueries(
  queryClient: QueryClient,
  keep?: UserScope
) {
  const filters = {
    predicate: ({ queryKey }: { queryKey: readonly unknown[] }) =>
      PROTECTED_QUERY_ROOTS.includes(String(queryKey[0])) &&
      (keep === undefined || queryKey[1] !== keep),
  }
  await queryClient.cancelQueries(filters)
  queryClient.removeQueries(filters)
}

/** Last user id each client has seen, to spot an account switch. */
const lastUserIds = new WeakMap<QueryClient, UserScope>()

/**
 * Records the session's user id and clears protected queries when it
 * differs from the one seen before. Returns whether anything was cleared.
 */
export function trackSessionUser(
  queryClient: QueryClient,
  userId: UserScope
): boolean {
  const changed =
    lastUserIds.has(queryClient) && lastUserIds.get(queryClient) !== userId
  lastUserIds.set(queryClient, userId)
  if (changed) void clearProtectedQueries(queryClient, userId)
  return changed
}

export function useSession() {
  const queryClient = useQueryClient()
  const query = useQuery({
    queryKey: queryKeys.session,
    queryFn: api.session,
    staleTime: 60_000,
    retry: 1,
  })
  const userId = query.data ? (query.data.user?.id ?? null) : undefined
  React.useEffect(() => {
    if (userId !== undefined) trackSessionUser(queryClient, userId)
  }, [queryClient, userId])
  return query
}

/** The signed-in user's id, for scoping query keys. */
export function useUserScope(): UserScope {
  return useSession().data?.user?.id ?? null
}

/** The signed-in user; only call below the auth gate. */
export function useCurrentUser() {
  const { data } = useSession()
  if (!data?.user) throw new Error("useCurrentUser used without a session")
  return data.user
}

export function useIsDemo() {
  return useSession().data?.demo ?? false
}

export function useVersion() {
  return useQuery({
    queryKey: queryKeys.version,
    queryFn: api.version,
    staleTime: Infinity,
  })
}

export function useUsers(enabled: boolean) {
  const userId = useUserScope()
  return useQuery({
    queryKey: queryKeys.users(userId),
    queryFn: api.users,
    enabled,
  })
}

/** After sign-in or sign-out: nothing cached may outlive the old identity. */
async function refreshSession(queryClient: QueryClient) {
  await clearProtectedQueries(queryClient)
  await queryClient.invalidateQueries({ queryKey: queryKeys.session })
}

export function useBootstrapLogin() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (vars: { username: string; password: string }) =>
      api.bootstrapLogin(vars.username, vars.password),
    onSuccess: () => refreshSession(queryClient),
  })
}

export function usePlexLogin() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: api.plexLogin,
    // plex.tv sends the browser back to "/" after the PIN flow.
    onSuccess: async ({ url }) => {
      await clearProtectedQueries(queryClient)
      window.location.assign(url)
    },
  })
}

export function useLogout() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: api.logout,
    onSuccess: () => refreshSession(queryClient),
  })
}
