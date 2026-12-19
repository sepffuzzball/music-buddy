/**
 * M4 simulation: the discovery feed (DIS-05 to DIS-09), feedback, refresh
 * jobs and per-person auto-add preferences. Used by the simulated library in
 * src/demo.ts, so it runs in demo sessions and the dev fake API alike.
 *
 * Picks are worked out on every read from the generated listening history
 * (src/demo-listening.ts), so only feedback, preferences, refresh runs and
 * auto-add counts are stored. Images live in public/art/; links point at
 * TIDAL searches and are only followed if someone clicks one. Nothing here
 * makes a request.
 */
import type {
  DiscoverAddResult,
  DiscoverFeed,
  DiscoverFeedback,
  DiscoverGrabResult,
  DiscoverItem,
  DiscoverRefreshJob,
  DiscoverSource,
  DiscoveryPrefs,
  User,
} from "@/api"

const DAY = 86_400_000
const WEEK = 7 * DAY

/** How long a simulated refresh takes. */
export const DISCOVER_REFRESH_MS = 4_000
/** Asking again this soon after a refresh answers 429. */
export const DISCOVER_REFRESH_COOLDOWN_MS = 20_000
/** Fewer plays than this and there is nothing to go on. */
export const DISCOVER_MIN_PLAYS = 25
const FEED_SIZE = 12

interface Candidate {
  key: string
  name: string
  /** Cover in public/art/, or null to show initials. */
  slug: string | null
  genres: string[]
  /** Artists whose plays lead here, strongest first. */
  seeds: string[]
  tracks: string[]
  /** The album "Grab one album" fetches; null when TIDAL has none. */
  album: { title: string; year: number; tracks: number } | null
  sources: DiscoverSource[]
  /** 0-1: how close the match is beyond play counts. */
  affinity: number
  /** False when the artist isn't on TIDAL (no links). */
  onTidal: boolean
  /** Matches two library entries: Add and Grab answer 409 until fixed. */
  identityConflict?: boolean
}

export const IDENTITY_CONFLICT_DETAIL =
  "This artist matches two different library entries. An admin needs to fix them before it can be added."

/** None of these are in the demo library; Men I Trust waits for approval. */
const CANDIDATES: Candidate[] = [
  {
    key: "jungle",
    name: "Jungle",
    slug: "volcano",
    genres: ["Neo soul", "Disco"],
    seeds: ["Khruangbin", "Daft Punk", "Glass Animals", "Caribou"],
    tracks: ["Back On 74", "Casio", "Busy Earnin'"],
    album: { title: "Volcano", year: 2023, tracks: 14 },
    sources: ["listenbrainz", "lastfm", "tidal"],
    affinity: 0.95,
    onTidal: true,
  },
  {
    key: "men-i-trust",
    name: "Men I Trust",
    slug: "oncle-jazz",
    genres: ["Dream pop", "Indie"],
    seeds: ["Mac DeMarco", "Khruangbin", "Unknown Mortal Orchestra"],
    tracks: ["Show Me How", "Tailwhip", "Seven"],
    album: { title: "Oncle Jazz", year: 2019, tracks: 24 },
    sources: ["listenbrainz", "tidal"],
    affinity: 0.9,
    onTidal: true,
  },
  {
    key: "four-tet",
    name: "Four Tet",
    slug: null,
    genres: ["Electronic"],
    seeds: ["Caribou", "Fred again..", "Bon Iver"],
    tracks: ["Baby", "Two Thousand and Seventeen", "Teenage Birdsong"],
    album: { title: "Sixteen Oceans", year: 2020, tracks: 16 },
    sources: ["listenbrainz", "lastfm"],
    affinity: 0.85,
    onTidal: true,
  },
  {
    key: "big-thief",
    name: "Big Thief",
    slug: null,
    genres: ["Indie folk"],
    seeds: ["Phoebe Bridgers", "Bon Iver", "Radiohead"],
    tracks: ["Not", "Simulation Swarm", "Paul"],
    album: {
      title: "Dragon New Warm Mountain I Believe in You",
      year: 2022,
      tracks: 20,
    },
    sources: ["lastfm", "tidal"],
    affinity: 0.8,
    onTidal: true,
  },
  {
    key: "thundercat",
    name: "Thundercat",
    slug: null,
    genres: ["Funk", "Jazz fusion"],
    seeds: ["Kendrick Lamar", "KAYTRANADA", "Tyler, The Creator"],
    tracks: ["Them Changes", "Dragonball Durag", "Funny Thing"],
    album: { title: "It Is What It Is", year: 2020, tracks: 15 },
    sources: ["listenbrainz", "lastfm", "tidal"],
    affinity: 0.88,
    onTidal: true,
  },
  {
    key: "steve-lacy",
    name: "Steve Lacy",
    slug: null,
    genres: ["R&B", "Funk"],
    seeds: ["Frank Ocean", "Tyler, The Creator", "KAYTRANADA"],
    tracks: ["Bad Habit", "Dark Red", "Static"],
    album: { title: "Gemini Rights", year: 2022, tracks: 10 },
    sources: ["listenbrainz", "tidal"],
    affinity: 0.84,
    onTidal: true,
  },
  {
    key: "phoenix",
    name: "Phoenix",
    slug: null,
    genres: ["Indie pop"],
    seeds: ["Daft Punk", "MGMT", "Tame Impala"],
    tracks: ["1901", "Lisztomania", "Entertainment"],
    album: { title: "Wolfgang Amadeus Phoenix", year: 2009, tracks: 10 },
    sources: ["lastfm"],
    affinity: 0.7,
    onTidal: true,
    identityConflict: true,
  },
  {
    key: "mild-high-club",
    name: "Mild High Club",
    slug: null,
    genres: ["Psychedelic pop"],
    seeds: ["Mac DeMarco", "Tame Impala", "Unknown Mortal Orchestra"],
    tracks: ["Homage", "Skiptracing", "Head Out"],
    album: null,
    sources: ["listenbrainz"],
    affinity: 0.76,
    onTidal: true,
  },
  {
    key: "bonobo",
    name: "Bonobo",
    slug: null,
    genres: ["Downtempo", "Electronic"],
    seeds: ["Caribou", "Khruangbin", "Fred again.."],
    tracks: ["Kerala", "Cirrus", "Rosewood"],
    album: { title: "Fragments", year: 2022, tracks: 12 },
    sources: ["listenbrainz", "lastfm"],
    affinity: 0.74,
    onTidal: true,
  },
  {
    key: "sault",
    name: "SAULT",
    slug: null,
    genres: ["Soul"],
    seeds: ["Little Simz", "Frank Ocean", "Khruangbin"],
    tracks: [],
    album: null,
    sources: ["lastfm"],
    affinity: 0.72,
    onTidal: false,
  },
]

const candidateById = (id: number) => CANDIDATES[id - 100]
const itemId = (c: Candidate) => 100 + CANDIDATES.indexOf(c)

const tidalSearch = (q: string) =>
  `https://tidal.com/search?q=${encodeURIComponent(q)}`

interface StoredPrefs {
  auto_add: boolean
  min_score: number
  weekly_cap: number
}

export interface DiscoverySimState {
  /** When each feed ("me:<id>" or "household") was last computed. */
  computed: Record<string, string>
  /** Refresh jobs still in flight: job id to the feed they rebuild. */
  refreshes: Record<string, { feed: string; user_id: number }>
  /** When each feed was last asked to refresh, for the 429. */
  lastRefresh: Record<string, number>
  /** The latest refresh job per feed, for refresh_job. */
  lastJob: Record<string, number>
  /** Hidden artists per user id. */
  feedback: Record<string, DiscoverFeedback[]>
  prefs: Record<string, StoredPrefs>
  /** Auto-adds per user id (DIS-07), newest last. */
  autoAdds: Record<string, SimAutoAdd[]>
}

/**
 * An auto-added artist: one album was grabbed, and the artist is only
 * monitored once that person has played them PROMOTE_PLAYS times.
 */
export interface SimAutoAdd {
  at: string
  name: string
  promoted: boolean
}

/** Plays of an auto-added artist before it is monitored (DIS-07). */
export const PROMOTE_PLAYS = 5

const DEFAULT_PREFS: StoredPrefs = {
  auto_add: false,
  min_score: 80,
  weekly_cap: 2,
}

export function seedDiscovery(
  seed: "demo" | "empty" | "backlog",
  now = Date.now()
): DiscoverySimState {
  const base: DiscoverySimState = {
    computed: {},
    refreshes: {},
    lastRefresh: {},
    lastJob: {},
    feedback: {},
    prefs: {},
    autoAdds: {},
  }
  if (seed !== "demo") return base
  const at = (hours: number) => new Date(now - hours * 3_600_000).toISOString()
  return {
    ...base,
    // The nightly run (DIS-09) went through a few hours ago.
    computed: {
      "me:1": at(5),
      "me:2": at(5),
      "me:3": at(5),
      household: at(5),
    },
    feedback: {
      "1": [
        {
          artist_key: "phoenix",
          name: "Phoenix",
          kind: "dismissed",
          until: null,
        },
      ],
    },
    prefs: {
      "2": { auto_add: true, min_score: 85, weekly_cap: 3 },
      "3": { auto_add: false, min_score: 75, weekly_cap: 2 },
    },
    // Jordan's auto-add earlier this week has since been played enough.
    autoAdds: { "2": [{ at: at(40), name: "Glass Animals", promoted: true }] },
  }
}

/** What the discovery routes need from the rest of the simulated server. */
export interface DiscoveryHost {
  users: User[]
  role?: "admin" | "member"
  userId?: number
  now?: number
  /** Plays per artist for one person, or (null) the household. */
  plays: (userId: number | null) => Map<string, number>
  /** In the library already, or waiting for this person's approval. */
  owned: (name: string, userId: number) => boolean
  needsApproval: (userId: number) => boolean
  /** Household refreshes have no owner (admins see them, members don't). */
  addJob: (job: {
    user_id?: number
    kind: string
    title: string
    status: string
    progress: number
    created_at: string
  }) => number
  /** A job's current state, or null if it's gone. */
  job: (id: number) => DiscoverRefreshJob | null
  /** Monitors the artist as that person (approvals and quotas apply). */
  addArtist: (userId: number, name: string) => DiscoverAddResult
  /** Queues one album as that person; throws 409 without TIDAL. */
  grab: (
    userId: number,
    name: string,
    album: { title: string; year: number; tracks: number; cover: string | null }
  ) => DiscoverGrabResult
}

export type SimResult = { status: number; body?: unknown }

const fail = (status: number, detail: string, code?: string): SimResult => ({
  status,
  body: code ? { detail, code } : { detail },
})

const invalid = (field: string, msg: string): SimResult => ({
  status: 422,
  body: { detail: [{ loc: ["body", field], msg, type: "value_error" }] },
})

const prefsFor = (ds: DiscoverySimState, userId: number): StoredPrefs =>
  ds.prefs[String(userId)] ?? { ...DEFAULT_PREFS }

function autoAddsThisWeek(ds: DiscoverySimState, userId: number, now: number) {
  const key = String(userId)
  // Old adds are forgotten once promoted; the rest wait for plays.
  const kept = (ds.autoAdds[key] ?? []).filter(
    (a) => !a.promoted || now - new Date(a.at).getTime() < WEEK
  )
  ds.autoAdds[key] = kept
  return kept.filter((a) => now - new Date(a.at).getTime() < WEEK).length
}

function hiddenKeys(ds: DiscoverySimState, userId: number, now: number) {
  return new Set(
    (ds.feedback[String(userId)] ?? [])
      .filter(
        (f) =>
          f.kind === "dismissed" ||
          (f.until !== null && new Date(f.until).getTime() > now)
      )
      .map((f) => f.artist_key)
  )
}

const firstName = (users: User[], id: number) =>
  users.find((u) => u.id === id)?.name.split(" ")[0] ?? `User ${id}`

/**
 * One feed's picks. `subject` is whose history counts (null for the
 * household blend, DIS-08); hidden artists are the feed owner's, or the
 * viewer's for the household.
 */
function feedItems(
  ds: DiscoverySimState,
  feed: string,
  viewer: number,
  host: DiscoveryHost,
  now: number
): Pick<DiscoverFeed, "items" | "empty_reason"> {
  if (!ds.computed[feed]) return { items: [], empty_reason: "not_computed" }
  const subject = feed === "household" ? null : Number(feed.split(":")[1])
  const plays = host.plays(subject)
  let total = 0
  for (const n of plays.values()) total += n
  if (total < DISCOVER_MIN_PLAYS) {
    return { items: [], empty_reason: "no_history" }
  }
  let hiddenHits = 0
  const hidden = hiddenKeys(ds, subject ?? viewer, now)
  const who =
    subject === null
      ? "the household"
      : subject === viewer
        ? "you"
        : firstName(host.users, subject)

  const scored = CANDIDATES.flatMap((c) => {
    if (host.owned(c.name, subject ?? viewer)) return []
    const seeds = c.seeds
      .map((name) => ({ name, plays: plays.get(name) ?? 0 }))
      .filter((s) => s.plays > 0)
      .sort((a, b) => b.plays - a.plays)
    if (!seeds.length) return []
    if (hidden.has(c.key)) {
      hiddenHits++
      return []
    }
    const raw =
      seeds.reduce((sum, s) => sum + Math.sqrt(s.plays), 0) *
      (0.6 + 0.4 * c.affinity)
    return [{ c, seeds, raw }]
  })
  if (!scored.length) {
    return {
      items: [],
      empty_reason: hiddenHits ? "all_hidden" : "no_history",
    }
  }
  const max = Math.max(1, ...scored.map((s) => s.raw))
  const items = scored
    .map(({ c, seeds, raw }): DiscoverItem => {
      const [a, b] = seeds
      return {
        id: itemId(c),
        artist_key: c.key,
        name: c.name,
        image: c.slug ? `/art/${c.slug}.jpg` : null,
        genres: c.genres,
        top_tracks: c.onTidal
          ? c.tracks.map((title) => ({
              title,
              url: tidalSearch(`${c.name} ${title}`),
            }))
          : [],
        tidal_url: c.onTidal ? tidalSearch(c.name) : null,
        score: Math.min(
          100,
          Math.round(38 + 52 * (raw / max) + 9 * c.affinity)
        ),
        explanation: `Because ${who} played ${a!.name} (${a!.plays} ${
          a!.plays === 1 ? "play" : "plays"
        })${b ? ` and ${b.name}` : ""}`,
        sources: c.sources,
      }
    })
    .sort((x, y) => y.score - x.score || x.name.localeCompare(y.name))
    .slice(0, FEED_SIZE)
  return { items, empty_reason: null }
}

/**
 * DIS-07: after a personal refresh, strong picks (up to the weekly cap)
 * get their most popular album grabbed; the artist is not monitored yet.
 * Picks with no album on TIDAL are skipped.
 */
function autoAdd(
  ds: DiscoverySimState,
  userId: number,
  host: DiscoveryHost,
  now: number
) {
  const prefs = prefsFor(ds, userId)
  if (!prefs.auto_add) return
  let room = prefs.weekly_cap - autoAddsThisWeek(ds, userId, now)
  const { items } = feedItems(ds, `me:${userId}`, userId, host, now)
  for (const item of items) {
    if (room <= 0) break
    if (item.score < prefs.min_score) continue
    const c = CANDIDATES.find((x) => x.key === item.artist_key)
    if (!c?.album || c.identityConflict) continue
    try {
      host.grab(userId, c.name, {
        ...c.album,
        cover: c.slug ? `/art/${c.slug}.jpg` : null,
      })
    } catch {
      continue // No TIDAL, or the download quota is reached: skip it.
    }
    ;(ds.autoAdds[String(userId)] ??= []).push({
      at: new Date(now).toISOString(),
      name: c.name,
      promoted: false,
    })
    room--
  }
}

/**
 * DIS-07: an auto-added artist becomes monitored once its person has played
 * it PROMOTE_PLAYS times. Approvals still apply (USR-04).
 */
function promoteAutoAdds(ds: DiscoverySimState, host: DiscoveryHost) {
  for (const [key, adds] of Object.entries(ds.autoAdds)) {
    const waiting = adds.filter((a) => !a.promoted)
    if (!waiting.length) continue
    const userId = Number(key)
    const plays = host.plays(userId)
    for (const add of waiting) {
      if ((plays.get(add.name) ?? 0) < PROMOTE_PLAYS) continue
      try {
        host.addArtist(userId, add.name)
      } catch {
        // Already monitored or waiting for approval: nothing more to do.
      }
      add.promoted = true
    }
  }
}

/** Moves refresh jobs along (done after DISCOVER_REFRESH_MS). */
export function advanceDiscovery(
  ds: DiscoverySimState,
  jobs: {
    id: number
    kind: string
    status: string
    progress: number
    created_at: string
    finished_at: string | null
  }[],
  host: DiscoveryHost
) {
  const now = host.now ?? Date.now()
  promoteAutoAdds(ds, host)
  for (const job of jobs) {
    const pending = ds.refreshes[String(job.id)]
    if (job.kind !== "discovery_refresh" || !pending) continue
    if (job.status !== "running" && job.status !== "queued") {
      delete ds.refreshes[String(job.id)]
      continue
    }
    const elapsed = now - new Date(job.created_at).getTime()
    job.status = "running"
    job.progress = Math.min(
      100,
      Math.max(5, Math.round((elapsed / DISCOVER_REFRESH_MS) * 100))
    )
    if (job.progress < 100) continue
    job.status = "done"
    job.finished_at = new Date(now).toISOString()
    ds.computed[pending.feed] = new Date(now).toISOString()
    delete ds.refreshes[String(job.id)]
    if (pending.feed.startsWith("me:")) {
      autoAdd(ds, Number(pending.feed.slice(3)), host, now)
    }
  }
}

function prefsOut(
  ds: DiscoverySimState,
  userId: number,
  host: DiscoveryHost,
  now: number
): DiscoveryPrefs {
  return {
    ...prefsFor(ds, userId),
    needs_approval: host.needsApproval(userId),
    auto_adds_this_week: autoAddsThisWeek(ds, userId, now),
  }
}

function patchPrefs(
  ds: DiscoverySimState,
  userId: number,
  body: Record<string, unknown>
): SimResult | null {
  const next = { ...prefsFor(ds, userId) }
  if ("auto_add" in body) {
    if (typeof body.auto_add !== "boolean") {
      return invalid("auto_add", "Must be true or false")
    }
    next.auto_add = body.auto_add
  }
  if ("min_score" in body) {
    const v = body.min_score
    if (typeof v !== "number" || !Number.isInteger(v) || v < 0 || v > 100) {
      return invalid("min_score", "Enter a whole number from 0 to 100")
    }
    next.min_score = v
  }
  if ("weekly_cap" in body) {
    const v = body.weekly_cap
    if (typeof v !== "number" || !Number.isInteger(v) || v < 0 || v > 20) {
      return invalid("weekly_cap", "Enter a whole number from 0 to 20")
    }
    next.weekly_cap = v
  }
  ds.prefs[String(userId)] = next
  return null
}

/** Routes the M4 endpoints; null when the route is not one of them. */
export function handleDiscovery(
  ds: DiscoverySimState,
  req: {
    method: string
    url: URL
    body: Record<string, unknown>
  },
  host: DiscoveryHost
): SimResult | null {
  const { method, url, body } = req
  const now = host.now ?? Date.now()
  const route = `${method} ${url.pathname}`
  const me = host.userId ?? 1
  const admin = host.role !== "member"
  let m: RegExpMatchArray | null

  if (url.pathname.startsWith("/api/admin/") && !admin) {
    return fail(403, "Admins only")
  }

  if (route === "GET /api/discover") {
    const scope = url.searchParams.get("scope") || "me"
    let feed: string
    if (scope === "me") feed = `me:${me}`
    else if (scope === "household") feed = "household"
    else if (scope === "user") {
      if (!admin) return fail(403, "Admins only")
      const id = Number(url.searchParams.get("user_id"))
      if (!Number.isInteger(id) || id <= 0) {
        return fail(422, "user_id is required with scope=user")
      }
      if (!host.users.some((u) => u.id === id)) {
        return fail(404, "User not found")
      }
      feed = `me:${id}`
    } else return fail(422, "scope must be me, household or user")
    const out: DiscoverFeed = {
      ...feedItems(ds, feed, me, host, now),
      computed_at: ds.computed[feed] ?? null,
      refreshing: Object.values(ds.refreshes).some((r) => r.feed === feed),
      refresh_job:
        ds.lastJob[feed] === undefined ? null : host.job(ds.lastJob[feed]),
    }
    return { status: 200, body: out }
  }

  if (route === "POST /api/discover/refresh") {
    const scope = body.scope ?? "me"
    if (scope !== "me" && scope !== "household") {
      return invalid("scope", "scope must be me or household")
    }
    const feed = scope === "me" ? `me:${me}` : "household"
    const running = Object.entries(ds.refreshes).find(
      ([, r]) => r.feed === feed
    )
    if (running) return { status: 202, body: { id: Number(running[0]) } }
    const last = ds.lastRefresh[feed]
    if (last !== undefined && now - last < DISCOVER_REFRESH_COOLDOWN_MS) {
      const wait = Math.ceil(
        (DISCOVER_REFRESH_COOLDOWN_MS - (now - last)) / 1000
      )
      return fail(
        429,
        `Recommendations were refreshed moments ago. Try again in ${wait} s.`
      )
    }
    ds.lastRefresh[feed] = now
    // Like the server: a household refresh belongs to no one, so members
    // can only follow it through GET /api/discover.
    const id = host.addJob({
      user_id: scope === "me" ? me : undefined,
      kind: "discovery_refresh",
      title:
        scope === "me"
          ? "Refresh your recommendations"
          : "Refresh household recommendations",
      status: "running",
      progress: 5,
      created_at: new Date(now).toISOString(),
    })
    ds.refreshes[String(id)] = { feed, user_id: me }
    ds.lastJob[feed] = id
    return { status: 202, body: { id } }
  }

  if (route === "GET /api/discover/feedback") {
    const hidden = hiddenKeys(ds, me, now)
    const items = (ds.feedback[String(me)] ?? []).filter((f) =>
      hidden.has(f.artist_key)
    )
    ds.feedback[String(me)] = items
    return { status: 200, body: { items } }
  }
  if ((m = route.match(/^DELETE \/api\/discover\/feedback\/(.+)$/))) {
    const key = decodeURIComponent(m[1]!)
    const list = ds.feedback[String(me)] ?? []
    if (!list.some((f) => f.artist_key === key)) {
      return fail(404, "That artist isn't hidden")
    }
    ds.feedback[String(me)] = list.filter((f) => f.artist_key !== key)
    return { status: 204 }
  }

  if (
    (m = route.match(
      /^POST \/api\/discover\/(\d+)\/(add|grab|dismiss|snooze)$/
    ))
  ) {
    const c = candidateById(Number(m[1]))
    if (!c) return fail(404, "Recommendation not found")
    const action = m[2]!
    if (c.identityConflict && (action === "add" || action === "grab")) {
      return fail(409, IDENTITY_CONFLICT_DETAIL, "artist_identity_conflict")
    }
    if (action === "add") {
      return { status: 200, body: host.addArtist(me, c.name) }
    }
    if (action === "grab") {
      if (!c.album) {
        const out: DiscoverGrabResult = {
          status: "no_album",
          artist_id: null,
          job_id: null,
        }
        return { status: 200, body: out }
      }
      return {
        status: 200,
        body: host.grab(me, c.name, {
          ...c.album,
          cover: c.slug ? `/art/${c.slug}.jpg` : null,
        }),
      }
    }
    const list = (ds.feedback[String(me)] ?? []).filter(
      (f) => f.artist_key !== c.key
    )
    if (action === "dismiss") {
      list.push({
        artist_key: c.key,
        name: c.name,
        kind: "dismissed",
        until: null,
      })
      ds.feedback[String(me)] = list
      return { status: 200, body: { ok: true } }
    }
    const days = body.days ?? 30
    if (
      typeof days !== "number" ||
      !Number.isInteger(days) ||
      days < 1 ||
      days > 365
    ) {
      return invalid("days", "Enter a whole number of days from 1 to 365")
    }
    const until = new Date(now + days * DAY).toISOString()
    list.push({ artist_key: c.key, name: c.name, kind: "snoozed", until })
    ds.feedback[String(me)] = list
    return { status: 200, body: { ok: true, until } }
  }

  if (route === "GET /api/me/discovery-prefs") {
    return { status: 200, body: prefsOut(ds, me, host, now) }
  }
  if (route === "PATCH /api/me/discovery-prefs") {
    const error = patchPrefs(ds, me, body)
    if (error) return error
    return { status: 200, body: prefsOut(ds, me, host, now) }
  }
  if (
    (m = route.match(
      /^(GET|PATCH) \/api\/admin\/users\/(\d+)\/discovery-prefs$/
    ))
  ) {
    const id = Number(m[2])
    if (!host.users.some((u) => u.id === id)) return fail(404, "User not found")
    if (m[1] === "PATCH") {
      const error = patchPrefs(ds, id, body)
      if (error) return error
    }
    return { status: 200, body: prefsOut(ds, id, host, now) }
  }

  return null
}

export const DISCOVERY_PATH =
  /^\/api\/(discover|me\/discovery-prefs|admin\/users\/\d+\/discovery-prefs)(\/|\?|$)/
