/**
 * Pure mapping from the M1 API shapes (library, jobs) to the dashboard
 * content model the pages render. Kept free of React so it is unit tested.
 */
import type {
  Job,
  JobAction,
  JobsListing,
  LibraryAlbum,
  LibraryListing,
} from "@/api"
import {
  albums as demoAlbums,
  demoContent,
  emptyContent,
  type Album,
  type ArtistSummary,
  type DashboardContent,
  type FailedItem,
  type HistoryItem,
  type QueueItem,
  type ReviewItem,
  type WantedItem,
} from "@/demo"
import { timeUntil } from "@/lib/format"

export type JobState =
  | "queued"
  | "running"
  | "paused"
  | "approval"
  | "done"
  | "failed"
  | "cancelled"
  | "rejected"

const STATE_ALIASES: Record<string, JobState> = {
  queued: "queued",
  pending: "queued",
  waiting: "queued",
  running: "running",
  active: "running",
  downloading: "running",
  started: "running",
  paused: "paused",
  pending_approval: "approval",
  awaiting_approval: "approval",
  done: "done",
  ok: "done",
  success: "done",
  succeeded: "done",
  complete: "done",
  completed: "done",
  finished: "done",
  failed: "failed",
  error: "failed",
  errored: "failed",
  cancelled: "cancelled",
  canceled: "cancelled",
  rejected: "rejected",
  declined: "rejected",
}

/** Normalises the job status vocabulary; unknown values count as queued. */
export function jobState(status: string): JobState {
  return STATE_ALIASES[status.toLowerCase()] ?? "queued"
}

const ACTIONS: Record<JobState, JobAction[]> = {
  queued: ["pause", "cancel"],
  running: ["pause", "cancel"],
  paused: ["resume", "cancel"],
  // Decided in Downloads > Approvals, not with job controls.
  approval: [],
  failed: ["retry"],
  cancelled: ["retry"],
  // An admin said no: terminal, the server answers 409 to any action.
  rejected: [],
  done: [],
}

/** Controls that make sense for a job in its current state. */
export function jobActions(status: string): JobAction[] {
  return ACTIONS[jobState(status)]
}

export const isDownloadJob = (job: Pick<Job, "kind">) =>
  job.kind.toLowerCase().startsWith("download")

/** Rows per page on the Jobs page. */
export const JOBS_PAGE_SIZE = 25

/** "discography_sync" → "Discography sync". */
export function jobKindLabel(kind: string) {
  const text = kind.replaceAll("_", " ").trim().toLowerCase()
  return text ? text.charAt(0).toUpperCase() + text.slice(1) : kind
}

/**
 * Job type filter choices, sorted by label. The selected type stays listed
 * even after its last job is pruned, so the dropdown never shows a blank.
 */
export function jobKindOptions(kinds: readonly string[], selected?: string) {
  const all = new Set(kinds)
  if (selected) all.add(selected)
  return [...all]
    .map((value) => ({ value, label: jobKindLabel(value) }))
    .sort(
      (a, b) => a.label.localeCompare(b.label) || a.value.localeCompare(b.value)
    )
}

/** "1–25 of 60" for a page starting at `offset` with `count` rows. */
export function jobsRangeLabel(offset: number, count: number, total: number) {
  if (count === 0) return `0 of ${total}`
  const end = offset + count
  return `${offset + 1}–${end} of ${Math.max(total, end)}`
}

/**
 * Where to go when a page came back empty (jobs were pruned or finished
 * under it): the last page that still has rows, or null to stay put.
 */
export function jobsPageFallback(
  offset: number,
  count: number,
  total: number,
  pageSize = JOBS_PAGE_SIZE
): number | null {
  if (count > 0 || offset === 0) return null
  const last = total > 0 ? Math.floor((total - 1) / pageSize) * pageSize : 0
  return Math.min(last, Math.max(0, offset - pageSize))
}

export interface NumberedRun<T> {
  run: T
  /** One-based position in the job's history, oldest first. */
  number: number
  /** The server's attempt count dropped back to 1 at this run. */
  restarted: boolean
  key: string
}

/**
 * Numbers a job's runs (oldest first) by position: the server's `attempt`
 * is not unique within a job. It can repeat (provider or quota deferrals,
 * a worker shutdown) and starts over at 1 after a retry, so only a strict
 * drop back to 1 is flagged, without guessing why it happened.
 */
export function numberRuns<T extends { attempt: number; started_at: string }>(
  runs: readonly T[]
): NumberedRun<T>[] {
  return runs.map((run, i) => {
    const prev = runs[i - 1]
    return {
      run,
      number: i + 1,
      restarted: prev !== undefined && run.attempt === 1 && prev.attempt > 1,
      key: `${i + 1}:${run.started_at}`,
    }
  })
}

/** Album statuses that mean "not (yet) in the library". */
const NOT_IN_LIBRARY = new Set([
  "wanted",
  "missing",
  "queued",
  "downloading",
  "failed",
  "skipped",
  "unavailable",
  "pending_approval",
])
const WANTED = new Set([
  "wanted",
  "missing",
  "queued",
  "downloading",
  "pending_approval",
])

export const inLibrary = (album: Pick<Album, "status">) =>
  !album.status || !NOT_IN_LIBRARY.has(album.status.toLowerCase())

export function qualityLabel(quality: string) {
  switch (quality.toUpperCase()) {
    case "HI_RES_LOSSLESS":
    case "HI_RES":
      return "Hi-Res FLAC"
    case "LOSSLESS":
      return "FLAC"
    case "":
      return "Unknown quality"
    default:
      return quality.replaceAll("_", " ").toLowerCase()
  }
}

const POLICIES: Record<string, string> = {
  all: "All releases",
  albums: "Albums only",
  albums_eps: "Albums and EPs",
  future: "Future releases only",
}

export const policyLabel = (policy: string | null) =>
  policy ? (POLICIES[policy] ?? policy.replaceAll("_", " ")) : null

/** Confidence from the API may be 0-1 or 0-100; the UI shows a percent. */
export function confidencePercent(confidence: number) {
  const pct = confidence <= 1 ? confidence * 100 : confidence
  return Math.round(Math.min(100, Math.max(0, pct)))
}

export function yearOf(date: string | null) {
  const year = date ? Number(date.slice(0, 4)) : NaN
  return Number.isFinite(year) && year > 0 ? year : null
}

export const MBID_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

/** Accepts a bare MBID or a musicbrainz.org URL that ends in one. */
export function parseMbid(input: string) {
  const match = input
    .trim()
    .match(/([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})/i)
  return match && MBID_RE.test(match[1]!) ? match[1]!.toLowerCase() : null
}

const kindLabel = (kind: string) =>
  kind ? kind.charAt(0).toUpperCase() + kind.slice(1).toLowerCase() : "Album"

const demoIndex = new Map(demoAlbums.map((a) => [`/art/${a.id}.jpg`, a]))

/**
 * Library row to the album model. Demo covers (/art/<slug>.jpg) pick up the
 * richer sample metadata, so the demo album dialog stays complete.
 */
export function albumFromLibrary(row: LibraryAlbum): Album {
  const base: Album = {
    id: `album-${row.id}`,
    title: row.title,
    artist: row.artist,
    year: yearOf(row.date),
    art: row.cover,
    tracks: row.tracks,
    quality: row.quality,
    genres: [],
  }
  const demo = row.cover ? demoIndex.get(row.cover) : undefined
  return {
    ...base,
    ...demo,
    libraryId: row.id,
    tidalId: row.tidal_id,
    status: row.status,
    kind: row.kind,
  }
}

/** Finds the album a download job is about ("Artist – Title" or "Title"). */
export function matchAlbum(title: string, albums: Album[]) {
  const t = title.toLowerCase()
  return (
    albums.find(
      (a) =>
        t.includes(a.title.toLowerCase()) && t.includes(a.artist.toLowerCase())
    ) ?? albums.find((a) => t === a.title.toLowerCase())
  )
}

/** "Artist – Title" when the album is known, else the raw job title. */
function jobSubject(job: Job, albums: Album[]) {
  const album = matchAlbum(job.title, albums)
  if (album) return { album, title: album.title, artist: album.artist }
  const [artist, ...rest] = job.title.split(/\s+[–-]\s+/)
  return rest.length
    ? { album, title: rest.join(" – "), artist: artist! }
    : { album, title: job.title, artist: "" }
}

/** A future next_run, or null when the job can run as soon as it is picked. */
export function deferredUntil(job: Pick<Job, "next_run">, now = Date.now()) {
  if (!job.next_run) return null
  const at = new Date(job.next_run)
  return Number.isFinite(at.getTime()) && at.getTime() > now ? at : null
}

function queueDetail(
  state: JobState,
  progress: number,
  album?: Album,
  nextRun?: Date | null
) {
  if (state === "paused") return "Paused"
  if (state === "queued" && nextRun) {
    const tracks = album?.tracks ? ` · ${album.tracks} tracks` : ""
    return `Waiting · next try ${timeUntil(nextRun)}${tracks}`
  }
  if (state === "approval") return "Waiting for admin approval"
  if (state === "running") {
    if (album?.tracks) {
      const track = Math.min(
        album.tracks,
        Math.max(1, Math.ceil((progress / 100) * album.tracks))
      )
      return `Track ${track} of ${album.tracks} · ${qualityLabel(String(album.quality))}`
    }
    return "Downloading"
  }
  return album?.tracks ? `Waiting · ${album.tracks} tracks` : "Waiting"
}

export function buildQueue(jobs: Job[], albums: Album[]) {
  const queue: QueueItem[] = []
  const history: HistoryItem[] = []
  const failed: FailedItem[] = []
  for (const job of jobs) {
    if (!isDownloadJob(job)) continue
    const state = jobState(job.status)
    const { album, title, artist } = jobSubject(job, albums)
    const common = {
      id: `job-${job.id}`,
      jobId: job.id,
      title,
      artist,
      art: album?.art ?? null,
      albumId: album?.id,
    }
    if (
      state === "queued" ||
      state === "running" ||
      state === "paused" ||
      state === "approval"
    ) {
      queue.push({
        ...common,
        status:
          state === "running"
            ? "downloading"
            : state === "paused" || state === "approval"
              ? state
              : "queued",
        progress: Math.round(job.progress),
        detail: queueDetail(state, job.progress, album, deferredUntil(job)),
        warnings: job.warnings ?? [],
        requestedAt: new Date(job.created_at),
      })
    } else if (state === "done") {
      history.push({
        ...common,
        finishedAt: new Date(job.finished_at ?? job.created_at),
        detail: album
          ? `${album.tracks} tracks · ${qualityLabel(String(album.quality))}`
          : "Downloaded",
      })
    } else {
      failed.push({
        ...common,
        failedAt: new Date(job.finished_at ?? job.created_at),
        reason:
          job.error ??
          (state === "cancelled"
            ? "Cancelled before it finished."
            : state === "rejected"
              ? "Not approved by an admin."
              : "Failed"),
        cancelled: state === "cancelled",
        rejected: state === "rejected",
      })
    }
  }
  const order: Record<QueueItem["status"], number> = {
    downloading: 0,
    queued: 1,
    paused: 2,
    approval: 3,
  }
  queue.sort(
    (a, b) =>
      order[a.status] - order[b.status] ||
      a.requestedAt.getTime() - b.requestedAt.getTime()
  )
  history.sort((a, b) => b.finishedAt.getTime() - a.finishedAt.getTime())
  failed.sort((a, b) => b.failedAt.getTime() - a.failedAt.getTime())
  return { queue, history, failed }
}

export function wantedStatus(album: Album): WantedItem["status"] {
  const status = album.status?.toLowerCase()
  if (status === "queued") return "Queued"
  if (status === "downloading") return "Downloading"
  if (!album.tidalId) return "Not on TIDAL"
  return "Missing"
}

/** Library listing to albums, artists, wanted and review lists. */
export function libraryContent(listing: LibraryListing | undefined) {
  const all = (listing?.albums ?? []).map(albumFromLibrary)
  const library = all.filter(inLibrary)
  const artists: ArtistSummary[] = (listing?.artists ?? []).map((a) => {
    const theirs = library.filter((al) => al.artist === a.name)
    return {
      id: `artist-${a.id}`,
      name: a.name,
      albums: theirs.length,
      monitored: a.monitored,
      policy: a.policy,
      tidalId: a.tidal_id,
      libraryId: a.id,
      releaseTypes: a.release_types,
      art:
        theirs.find((al) => al.art)?.art ??
        all.find((al) => al.artist === a.name && al.art)?.art ??
        null,
    }
  })
  const wanted: WantedItem[] = all
    .filter((a) => WANTED.has(a.status?.toLowerCase() ?? ""))
    .map((a) => ({
      id: a.id,
      albumId: a.id,
      artist: a.artist,
      title: a.title,
      year: a.year,
      type: kindLabel(a.kind ?? ""),
      status: wantedStatus(a),
      tidalId: a.tidalId ?? null,
    }))
  const review: ReviewItem[] = (listing?.review ?? []).map((r) => ({
    id: r.id,
    title: r.title,
    artist: r.artist,
    album: r.album,
    confidence: confidencePercent(r.confidence),
  }))
  return { all, library, artists, wanted, review }
}

/**
 * Everything the dashboard renders. Demo sessions keep the static extras
 * (now playing, calendar, stats); production starts empty and
 * fills from the API.
 */
export function buildContent({
  demo,
  library,
  jobs,
}: {
  demo: boolean
  library: LibraryListing | undefined
  jobs: JobsListing | undefined
}): DashboardContent {
  const base = demo ? demoContent : emptyContent
  const lib = libraryContent(library)
  const jobList = jobs?.jobs ?? []
  const downloads = buildQueue(jobList, lib.all)
  const recent = demo
    ? base.recent
    : [...lib.library]
        .sort((a, b) => (b.libraryId ?? 0) - (a.libraryId ?? 0))
        .slice(0, 6)
  const known = new Map<string, Album>()
  for (const a of [...lib.all, ...recent]) known.set(a.id, a)
  return {
    ...base,
    recent,
    library: lib.library,
    albums: [...known.values()],
    artists: lib.artists,
    wanted: lib.wanted,
    review: lib.review,
    jobs: jobList,
    ...downloads,
  }
}
