/**
 * M3 simulation: listening history, stats, now playing, submission tokens,
 * relays, history imports and the Plex webhook (admin). Used by the
 * simulated library in src/demo.ts, so it runs in demo sessions and the dev
 * fake API alike. Nothing here makes a request: covers live in public/art/.
 *
 * Listens are generated from a seed time (deterministic, so they never have
 * to be stored); imports and account mappings are the only state.
 */
import type {
  ImportFormat,
  ListeningStats,
  ListenToken,
  ListenTokenStatus,
  NowPlayingItem,
  PlexAccount,
  PlexWebhookStatus,
  RecentListen,
  RelayStatus,
  StatsRange,
  User,
  UserRef,
} from "@/api"

const HOUR = 3_600_000
const DAY = 24 * HOUR

/** Weeks of generated history in the demo household. */
export const HISTORY_DAYS = 63

type TrackDef = readonly [title: string, seconds: number]

interface ReleaseDef {
  artist: string
  title: string
  tracks: readonly TrackDef[]
}

/** Releases the household plays; slugs match the covers in public/art/. */
const RELEASES: Record<string, ReleaseDef> = {
  currents: {
    artist: "Tame Impala",
    title: "Currents",
    tracks: [
      ["Let It Happen", 467],
      ["The Moment", 255],
      ["Yes I'm Changing", 270],
      ["Eventually", 318],
      ["The Less I Know the Better", 216],
      ["'Cause I'm a Man", 241],
    ],
  },
  "in-rainbows": {
    artist: "Radiohead",
    title: "In Rainbows",
    tracks: [
      ["15 Step", 237],
      ["Nude", 255],
      ["Weird Fishes/Arpeggi", 318],
      ["Reckoner", 290],
      ["House of Cards", 328],
    ],
  },
  "flower-boy": {
    artist: "Tyler, The Creator",
    title: "Flower Boy",
    tracks: [
      ["See You Again", 180],
      ["Who Dat Boy", 205],
      ["911 / Mr. Lonely", 255],
      ["Boredom", 320],
    ],
  },
  mordechai: {
    artist: "Khruangbin",
    title: "Mordechai",
    tracks: [
      ["First Class", 268],
      ["Time (You and I)", 312],
      ["So We Won't Forget", 211],
      ["Pelota", 213],
      ["If There Is No Question", 260],
    ],
  },
  dreamland: {
    artist: "Glass Animals",
    title: "Dreamland",
    tracks: [
      ["Heat Waves", 238],
      ["Tangerine", 191],
      ["Your Love (Déjà Vu)", 214],
    ],
  },
  suddenly: {
    artist: "Caribou",
    title: "Suddenly",
    tracks: [
      ["Sister", 155],
      ["Home", 186],
      ["You and I", 278],
      ["Never Come Back", 287],
    ],
  },
  "multi-love": {
    artist: "Unknown Mortal Orchestra",
    title: "Multi-Love",
    tracks: [
      ["Multi-Love", 296],
      ["Can't Keep Checking My Phone", 252],
      ["Necessary Evil", 289],
    ],
  },
  ram: {
    artist: "Daft Punk",
    title: "Random Access Memories",
    tracks: [
      ["Give Life Back to Music", 274],
      ["Instant Crush", 337],
      ["Lose Yourself to Dance", 353],
      ["Get Lucky", 369],
    ],
  },
  blonde: {
    artist: "Frank Ocean",
    title: "Blonde",
    tracks: [
      ["Nikes", 314],
      ["Ivy", 249],
      ["Pink + White", 184],
      ["Self Control", 249],
      ["Nights", 307],
    ],
  },
  gkmc: {
    artist: "Kendrick Lamar",
    title: "good kid, m.A.A.d city",
    tracks: [
      ["Backseat Freestyle", 212],
      ["Money Trees", 386],
      ["Swimming Pools (Drank)", 313],
    ],
  },
  punisher: {
    artist: "Phoebe Bridgers",
    title: "Punisher",
    tracks: [
      ["Garden Song", 221],
      ["Kyoto", 184],
      ["Punisher", 222],
      ["I Know the End", 344],
    ],
  },
  rumours: {
    artist: "Fleetwood Mac",
    title: "Rumours",
    tracks: [
      ["Dreams", 257],
      ["Never Going Back Again", 134],
      ["Go Your Own Way", 223],
      ["The Chain", 270],
    ],
  },
  "oracular-spectacular": {
    artist: "MGMT",
    title: "Oracular Spectacular",
    tracks: [
      ["Time to Pretend", 261],
      ["Electric Feel", 229],
      ["Kids", 302],
    ],
  },
  "salad-days": {
    artist: "Mac DeMarco",
    title: "Salad Days",
    tracks: [
      ["Salad Days", 155],
      ["Let Her Go", 230],
      ["Chamber of Reflection", 231],
    ],
  },
  "i-i": {
    artist: "Bon Iver",
    title: "i,i",
    tracks: [
      ["Hey, Ma", 216],
      ["Naeem", 254],
    ],
  },
  "99-9": {
    artist: "KAYTRANADA",
    title: "99.9%",
    tracks: [
      ["Glowed Up", 226],
      ["Lite Spots", 254],
      ["You're the One", 233],
    ],
  },
  simbi: {
    artist: "Little Simz",
    title: "Sometimes I Might Be Introvert",
    tracks: [
      ["Introvert", 341],
      ["Woman", 237],
      ["I Love You, I Hate You", 288],
    ],
  },
  "actual-life-3": {
    artist: "Fred again..",
    title: "Actual Life 3",
    tracks: [
      ["Kyle (i found you)", 244],
      ["Danielle (smile on my face)", 192],
      ["Delilah (pull me out of this)", 268],
    ],
  },
}

const cover = (slug: string) => `/art/${slug}.jpg`

/** A route a listen takes into MusicBuddy (INT-06, INT-11). */
interface Route {
  client: string
  source: string
  /** Plex account (sim id) the webhook reports; attribution follows the mapping. */
  account?: number
  weight: number
}

interface Taste {
  slug: string
  weight: number
  /** First played this many days ago; omit for "always". */
  since?: number
}

interface Profile {
  /** Fixed attribution for non-Plex routes; null for guests. */
  userId: number | null
  perDay: [number, number]
  /** 24 relative weights. */
  hours: number[]
  taste: Taste[]
  routes: Route[]
}

const curve = (peaks: [hour: number, weight: number][]) =>
  Array.from({ length: 24 }, (_, h) =>
    peaks.reduce(
      (sum, [peak, w]) =>
        sum +
        w *
          Math.exp(
            -((Math.min(Math.abs(h - peak), 24 - Math.abs(h - peak)) / 2) ** 2)
          ),
      0.05
    )
  )

const PROFILES: Profile[] = [
  {
    userId: 1,
    perDay: [3, 9],
    hours: curve([
      [7, 3],
      [12, 1],
      [20, 4],
    ]),
    taste: [
      { slug: "in-rainbows", weight: 9 },
      { slug: "rumours", weight: 6 },
      { slug: "ram", weight: 6 },
      { slug: "suddenly", weight: 5 },
      { slug: "i-i", weight: 3 },
      { slug: "oracular-spectacular", weight: 2 },
      { slug: "actual-life-3", weight: 7, since: 9 },
    ],
    routes: [
      { client: "plexamp", source: "plex_webhook", account: 1, weight: 5 },
      { client: "plex", source: "plex_history", account: 1, weight: 1 },
    ],
  },
  {
    userId: 2,
    perDay: [5, 13],
    hours: curve([
      [9, 1],
      [18, 3],
      [22, 4],
    ]),
    taste: [
      { slug: "currents", weight: 12 },
      { slug: "mordechai", weight: 8 },
      { slug: "salad-days", weight: 5 },
      { slug: "ram", weight: 4 },
      { slug: "multi-love", weight: 4 },
      { slug: "suddenly", weight: 3 },
      { slug: "dreamland", weight: 6, since: 12 },
    ],
    routes: [
      { client: "plexamp", source: "plex_webhook", account: 2, weight: 4 },
      { client: "music_assistant", source: "listenbrainz", weight: 3 },
    ],
  },
  {
    userId: 3,
    perDay: [2, 10],
    hours: curve([
      [13, 3],
      [16, 4],
      [23, 2],
    ]),
    taste: [
      { slug: "punisher", weight: 9 },
      { slug: "blonde", weight: 8 },
      { slug: "gkmc", weight: 5 },
      { slug: "99-9", weight: 4 },
      { slug: "flower-boy", weight: 4 },
      { slug: "simbi", weight: 7, since: 6 },
    ],
    routes: [
      { client: "music_assistant", source: "listenbrainz", weight: 5 },
      // Riley's Plex account isn't mapped yet: these stay unattributed.
      { client: "plexamp", source: "plex_webhook", account: 3, weight: 2 },
    ],
  },
  {
    // Guest access on: Plex reports account 0 (INT-07).
    userId: null,
    perDay: [0, 1],
    hours: curve([[20, 1]]),
    taste: [
      { slug: "dreamland", weight: 2 },
      { slug: "currents", weight: 1 },
    ],
    routes: [
      { client: "plexamp", source: "plex_webhook", account: 4, weight: 1 },
    ],
  },
]

export interface SimListen {
  id: number
  /** Fixed attribution; null means "follow the Plex account mapping". */
  user_id: number | null
  account_id: number | null
  artist: string
  track: string
  release: string
  cover: string | null
  duration_ms: number
  /** Epoch ms. */
  at: number
  source: string
  client: string
  matched: boolean
}

export interface SimPlexAccount {
  id: number
  server_account_id: number
  name: string
  plex_account_id: number | null
  user_id: number | null
}

export interface SimNowPlaying {
  /** Fixed attribution, or via the Plex account mapping. */
  user_id: number | null
  account_id: number | null
  slug: string
  track: number
  state: "playing" | "paused"
  position_ms: number
  /** Epoch ms the position was taken at. */
  updated_at: number
  client: string
  player: string
}

export interface ListeningSimState {
  /** Seed time for the generated history; null means no history. */
  epoch: number | null
  imported: SimListen[]
  nextListenId: number
  nowPlaying: SimNowPlaying[]
  /** Submission token per user id. */
  tokens: Record<string, string>
  relays: Record<string, { lastfm: string | null; listenbrainz: string | null }>
  lastfmConfigured: boolean
  webhook: string | null
  accounts: SimPlexAccount[]
  /** Import jobs still in flight: job id to what they bring in. */
  imports: Record<
    string,
    { user_id: number; format: ImportFormat; listens: number }
  >
}

export function seedListening(
  seed: "demo" | "empty" | "backlog",
  now = Date.now()
): ListeningSimState {
  const base: ListeningSimState = {
    epoch: null,
    imported: [],
    nextListenId: 1_000_000,
    nowPlaying: [],
    tokens: {},
    relays: {},
    lastfmConfigured: false,
    webhook: null,
    accounts: [],
    imports: {},
  }
  if (seed !== "demo") return base
  return {
    ...base,
    epoch: now,
    lastfmConfigured: true,
    tokens: { "2": "demo-listen-token-jordan" },
    relays: { "1": { lastfm: "alexmorgan", listenbrainz: null } },
    webhook: "demo-plex-webhook",
    accounts: [
      {
        id: 1,
        server_account_id: 1,
        name: "alex.morgan",
        plex_account_id: 1_204_331,
        user_id: 1,
      },
      {
        id: 2,
        server_account_id: 2,
        name: "jordanlee",
        plex_account_id: 2_873_102,
        user_id: 2,
      },
      {
        id: 3,
        server_account_id: 3,
        name: "riley.c",
        plex_account_id: 3_390_447,
        user_id: null,
      },
      {
        id: 4,
        server_account_id: 0,
        name: "Account 0 (guest access)",
        plex_account_id: null,
        user_id: null,
      },
    ],
    nowPlaying: [
      {
        user_id: null,
        account_id: 2,
        slug: "currents",
        track: 0,
        state: "playing",
        position_ms: 134_000,
        updated_at: now,
        client: "plexamp",
        player: "Living Room",
      },
      {
        user_id: 3,
        account_id: null,
        slug: "punisher",
        track: 1,
        state: "paused",
        position_ms: 71_000,
        updated_at: now,
        client: "music_assistant",
        player: "Kitchen",
      },
    ],
  }
}

/** Small deterministic PRNG, so the household's history is stable. */
function mulberry32(seed: number) {
  let a = seed >>> 0
  return () => {
    a = (a + 0x6d2b79f5) >>> 0
    let t = a
    t = Math.imul(t ^ (t >>> 15), t | 1)
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61)
    return ((t ^ (t >>> 14)) >>> 0) / 4_294_967_296
  }
}

function pick<T>(rand: () => number, items: T[], weight: (t: T) => number) {
  const total = items.reduce((n, t) => n + weight(t), 0)
  let r = rand() * total
  for (const item of items) {
    r -= weight(item)
    if (r <= 0) return item
  }
  return items[items.length - 1]!
}

const startOfDay = (ms: number) => {
  const d = new Date(ms)
  return new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime()
}

const generated = new Map<number, SimListen[]>()

/** The seeded household history, newest first. */
export function generateHistory(epoch: number): SimListen[] {
  const cached = generated.get(epoch)
  if (cached) return cached
  const rand = mulberry32(epoch % 2_147_483_647)
  const out: SimListen[] = []
  let id = 1
  const today = startOfDay(epoch)
  for (let d = 0; d < HISTORY_DAYS; d++) {
    const day = today - d * DAY
    const weekday = new Date(day).getDay()
    const weekend = weekday === 0 || weekday === 6
    for (const profile of PROFILES) {
      const [lo, hi] = profile.perDay
      const count = Math.round((lo + rand() * (hi - lo)) * (weekend ? 1.4 : 1))
      const taste = profile.taste.filter(
        (t) => t.since === undefined || d <= t.since
      )
      const hours = profile.hours.map((w, h) => ({ h, w }))
      for (let i = 0; i < count; i++) {
        const { h } = pick(rand, hours, (x) => x.w)
        const at =
          day +
          h * HOUR +
          Math.floor(rand() * 60) * 60_000 +
          Math.floor(rand() * 60) * 1000
        if (at > epoch) continue
        const { slug } = pick(rand, taste, (t) => t.weight)
        const release = RELEASES[slug]!
        const [track, seconds] =
          release.tracks[Math.floor(rand() * release.tracks.length)]!
        const route = pick(rand, profile.routes, (r) => r.weight)
        out.push({
          id: id++,
          user_id: route.account === undefined ? profile.userId : null,
          account_id: route.account ?? null,
          artist: release.artist,
          track,
          release: release.title,
          cover: cover(slug),
          duration_ms: seconds * 1000,
          at,
          source: route.source,
          client: route.client,
          matched: rand() > 0.06,
        })
      }
    }
  }
  out.sort((a, b) => b.at - a.at)
  generated.set(epoch, out)
  return out
}

function allListens(ls: ListeningSimState): SimListen[] {
  const base = ls.epoch === null ? [] : generateHistory(ls.epoch)
  if (!ls.imported.length) return base
  return [...base, ...ls.imported].sort((a, b) => b.at - a.at)
}

/** Who a listen counts for: fixed, or whoever its Plex account maps to. */
function attributedTo(
  ls: ListeningSimState,
  l: { user_id: number | null; account_id: number | null }
) {
  if (l.user_id !== null) return l.user_id
  if (l.account_id === null) return null
  return ls.accounts.find((a) => a.id === l.account_id)?.user_id ?? null
}

/**
 * Plays per artist so far, for one person or (null) the whole household.
 * Discovery (src/demo-discovery.ts) builds its picks and explanations on it.
 */
export function artistPlays(
  ls: ListeningSimState,
  userId: number | null,
  now = Date.now()
): Map<string, number> {
  const counts = new Map<string, number>()
  for (const l of allListens(ls)) {
    if (l.at > now) continue
    if (userId !== null && attributedTo(ls, l) !== userId) continue
    counts.set(l.artist, (counts.get(l.artist) ?? 0) + 1)
  }
  return counts
}

const userRef = (users: User[], id: number | null): UserRef | null => {
  if (id === null) return null
  const user = users.find((u) => u.id === id)
  return user ? { id: user.id, name: user.name } : { id, name: `User ${id}` }
}

const RANGE_MS: Record<StatsRange, number> = {
  week: 7 * DAY,
  month: 30 * DAY,
  year: 365 * DAY,
  all: Number.POSITIVE_INFINITY,
}

export interface ListeningRequest {
  method: string
  url: URL
  body: Record<string, unknown>
  role?: "admin" | "member"
  userId?: number
  users: User[]
  origin: string
  /** Library artist id by name, for top artists. */
  artistId: (name: string) => number | null
  /** Adds a job to the simulated jobs list and returns its id. */
  addJob: (job: {
    user_id: number
    kind: string
    title: string
    status: string
    progress: number
    created_at: string
  }) => number
  now?: number
}

export type SimResult = { status: number; body?: unknown }

const fail = (status: number, detail: string): SimResult => ({
  status,
  body: { detail },
})

const randomToken = () =>
  Array.from({ length: 5 }, () => Math.random().toString(36).slice(2, 8)).join(
    ""
  )

const UUID_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

const MAX_IMPORT = 200 * 1024 * 1024

/** Resolves scope/user_id like the server: members can't pick a person. */
function scopeFilter(
  ls: ListeningSimState,
  req: ListeningRequest,
  me: number
): ((l: SimListen) => boolean) | SimResult {
  const p = (k: string) => req.url.searchParams.get(k) ?? ""
  const scope = p("scope") || "me"
  if (scope === "household") return () => true
  if (scope === "me") return (l) => attributedTo(ls, l) === me
  if (scope === "user") {
    if (req.role === "member") return fail(403, "Admins only")
    const id = Number(p("user_id"))
    if (!Number.isInteger(id) || id <= 0)
      return fail(422, "user_id is required with scope=user")
    if (!req.users.some((u) => u.id === id)) return fail(404, "User not found")
    return (l) => attributedTo(ls, l) === id
  }
  return fail(422, "scope must be me, household or user")
}

const WEEKDAY_INDEX: Record<string, number> = {
  Sun: 6,
  Mon: 0,
  Tue: 1,
  Wed: 2,
  Thu: 3,
  Fri: 4,
  Sat: 5,
}

interface ZonedParts {
  year: number
  month: number
  day: number
  hour: number
  minute: number
  weekday: number
}

function zonedParts(at: number, tz: string): ZonedParts | null {
  try {
    const parts = new Intl.DateTimeFormat("en-US", {
      timeZone: tz,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hourCycle: "h23",
      weekday: "short",
    }).formatToParts(new Date(at))
    const value = (type: string) =>
      parts.find((part) => part.type === type)?.value ?? ""
    const weekday = WEEKDAY_INDEX[value("weekday")]
    const year = Number(value("year"))
    const month = Number(value("month"))
    const day = Number(value("day"))
    const hour = Number(value("hour"))
    const minute = Number(value("minute"))
    if (
      weekday === undefined ||
      !Number.isInteger(year) ||
      !Number.isInteger(month) ||
      !Number.isInteger(day) ||
      !Number.isInteger(hour) ||
      !Number.isInteger(minute)
    ) {
      return null
    }
    return { year, month, day, hour, minute, weekday }
  } catch {
    return null
  }
}

function monthStart(at: number, tz: string | null): number {
  const d = new Date(at)
  const fallback = new Date(d.getFullYear(), d.getMonth(), 1).getTime()
  if (!tz) return fallback
  const local = zonedParts(at, tz)
  if (!local) return fallback
  const wall = Date.UTC(local.year, local.month - 1, 1)
  const wallLocal = zonedParts(wall, tz)
  if (!wallLocal) return fallback
  const offset =
    Date.UTC(
      wallLocal.year,
      wallLocal.month - 1,
      wallLocal.day,
      wallLocal.hour,
      wallLocal.minute
    ) - wall
  return wall - offset
}

function stats(
  ls: ListeningSimState,
  listens: SimListen[],
  range: StatsRange,
  req: ListeningRequest,
  now: number,
  tz: string | null
): ListeningStats {
  const since = now - RANGE_MS[range]
  const inRange = listens.filter((l) => l.at >= since && l.at <= now)
  const count = <K>(key: (l: SimListen) => K) => {
    const map = new Map<string, { key: K; plays: number }>()
    for (const l of inRange) {
      const k = key(l)
      const id = JSON.stringify(k)
      const row = map.get(id) ?? { key: k, plays: 0 }
      row.plays++
      map.set(id, row)
    }
    return [...map.values()].sort((a, b) => b.plays - a.plays).slice(0, 10)
  }
  const byHour = Array.from({ length: 24 }, () => 0)
  const byWeekday = Array.from({ length: 7 }, () => 0)
  let totalMs = 0
  for (const l of inRange) {
    const local = tz ? zonedParts(l.at, tz) : null
    if (local) {
      byHour[local.hour]!++
      byWeekday[local.weekday]!++
    } else {
      const d = new Date(l.at)
      byHour[d.getHours()]!++
      byWeekday[(d.getDay() + 6) % 7]!++
    }
    totalMs += l.duration_ms
  }
  // Artists whose first play (in this scope, ever) falls in this month.
  const first = new Map<string, number>()
  for (const l of listens) {
    if (l.at > now) continue
    const seen = first.get(l.artist)
    if (seen === undefined || l.at < seen) first.set(l.artist, l.at)
  }
  const monthStartAt = monthStart(now, tz)
  void ls
  return {
    top_artists: count((l) => l.artist).map(({ key, plays }) => ({
      name: key,
      artist_id: req.artistId(key),
      plays,
    })),
    top_albums: count((l) => [l.release, l.artist, l.cover] as const).map(
      ({ key: [title, artist, art], plays }) => ({
        title,
        artist,
        plays,
        cover: art,
      })
    ),
    top_tracks: count((l) => [l.track, l.artist] as const).map(
      ({ key: [title, artist], plays }) => ({ title, artist, plays })
    ),
    by_hour: byHour,
    by_weekday: byWeekday,
    new_artists: [...first]
      .filter(([, at]) => at >= monthStartAt)
      .sort((a, b) => b[1] - a[1])
      .map(([name, at]) => ({
        name,
        first_played: new Date(at).toISOString(),
      })),
    total_plays: inRange.length,
    total_ms: totalMs,
  }
}

/** Finishes import jobs over ~8 s, adding their listens when done. */
export function advanceImports(
  ls: ListeningSimState,
  jobs: {
    id: number
    kind: string
    status: string
    progress: number
    created_at: string
    finished_at: string | null
    error: string | null
  }[],
  now = Date.now()
) {
  for (const job of jobs) {
    const pending = ls.imports[String(job.id)]
    if (job.kind !== "listen_import" || !pending) continue
    if (job.status !== "running" && job.status !== "queued") continue
    const elapsed = now - new Date(job.created_at).getTime()
    job.status = "running"
    job.progress = Math.min(100, Math.round((elapsed / 8000) * 100))
    if (job.progress < 100) continue
    job.status = "done"
    job.finished_at = new Date(now).toISOString()
    const rand = mulberry32(job.id * 7919)
    const slugs = Object.keys(RELEASES)
    for (let i = 0; i < pending.listens; i++) {
      const slug = slugs[Math.floor(rand() * slugs.length)]!
      const release = RELEASES[slug]!
      const [track, seconds] =
        release.tracks[Math.floor(rand() * release.tracks.length)]!
      // Older history: from just before the seeded weeks back about a year.
      const back = HISTORY_DAYS + 5 + Math.floor(rand() * 300)
      ls.imported.push({
        id: ls.nextListenId++,
        user_id: pending.user_id,
        account_id: null,
        artist: release.artist,
        track,
        release: release.title,
        cover: cover(slug),
        duration_ms: seconds * 1000,
        at: now - back * DAY - Math.floor(rand() * DAY),
        source:
          pending.format === "lastfm_csv"
            ? "import_lastfm"
            : "import_listenbrainz",
        client: "other",
        matched: rand() > 0.1,
      })
    }
    delete ls.imports[String(job.id)]
  }
}

/** Routes the M3 endpoints; null when the route is not one of them. */
export function handleListening(
  ls: ListeningSimState,
  req: ListeningRequest
): SimResult | null {
  const { method, url, body } = req
  const now = req.now ?? Date.now()
  const route = `${method} ${url.pathname}`
  const me = req.userId ?? 1
  const p = (k: string) => url.searchParams.get(k) ?? ""
  let m: RegExpMatchArray | null

  if (url.pathname.startsWith("/api/admin/") && req.role === "member") {
    return fail(403, "Admins only")
  }

  if (route === "GET /api/now-playing") {
    const items: NowPlayingItem[] = ls.nowPlaying.map((np) => {
      const release = RELEASES[np.slug]!
      const [track, seconds] = release.tracks[np.track % release.tracks.length]!
      const duration = seconds * 1000
      const position =
        np.state === "playing"
          ? (np.position_ms + Math.max(0, now - np.updated_at)) % duration
          : Math.min(np.position_ms, duration)
      return {
        user: userRef(req.users, attributedTo(ls, np)),
        artist: release.artist,
        track,
        release: release.title,
        cover: cover(np.slug),
        state: np.state,
        position_ms: position,
        duration_ms: duration,
        client: np.client,
        player: np.player,
        updated_at: new Date(now).toISOString(),
      }
    })
    // Playing before paused, as the server orders them.
    items.sort(
      (a, b) => Number(b.state === "playing") - Number(a.state === "playing")
    )
    return { status: 200, body: { items } }
  }

  if (route === "GET /api/stats") {
    const filter = scopeFilter(ls, req, me)
    if (typeof filter !== "function") return filter
    const range = (p("range") || "month") as StatsRange
    if (!(range in RANGE_MS))
      return fail(422, "range must be week, month, year or all")
    const tz = p("tz") || null
    return {
      status: 200,
      body: stats(ls, allListens(ls).filter(filter), range, req, now, tz),
    }
  }

  if (route === "GET /api/listens/recent") {
    const filter = scopeFilter(ls, req, me)
    if (typeof filter !== "function") return filter
    const limit = Math.max(1, Math.min(200, Number(p("limit")) || 50))
    const items: RecentListen[] = allListens(ls)
      .filter((l) => l.at <= now && filter(l))
      .slice(0, limit)
      .map((l) => ({
        id: l.id,
        user: userRef(req.users, attributedTo(ls, l)),
        artist: l.artist,
        track: l.track,
        release: l.release,
        listened_at: new Date(l.at).toISOString(),
        source: l.source,
        client: l.client,
        matched: l.matched,
      }))
    return { status: 200, body: { items } }
  }

  if (route === "POST /api/listens/import") {
    const format = body.format
    const file = body.file
    if (format !== "listenbrainz_zip" && format !== "lastfm_csv") {
      return fail(422, "format must be listenbrainz_zip or lastfm_csv")
    }
    if (!file || typeof file !== "object" || !("size" in file)) {
      return fail(422, "Choose a file to upload")
    }
    const { size, name } = file as { size: number; name?: string }
    if (size > MAX_IMPORT) {
      return fail(413, "That file is over 200 MiB")
    }
    if (size === 0) return fail(422, "That file is empty")
    const id = req.addJob({
      user_id: me,
      kind: "listen_import",
      title: `Listening history import${name ? ` (${name})` : ""}`,
      status: "running",
      progress: 0,
      created_at: new Date(now).toISOString(),
    })
    ls.imports[String(id)] = {
      user_id: me,
      format,
      listens: 120 + Math.floor(Math.random() * 80),
    }
    return { status: 202, body: { id } }
  }

  const submitUrl = `${req.origin}/`
  if (route === "GET /api/me/listen-token") {
    const status: ListenTokenStatus = {
      exists: Boolean(ls.tokens[String(me)]),
      submit_url: submitUrl,
    }
    return { status: 200, body: status }
  }
  if (route === "POST /api/me/listen-token") {
    const token = `${randomToken()}`
    ls.tokens[String(me)] = token
    const out: ListenToken = { token, submit_url: submitUrl }
    return { status: 200, body: out }
  }

  const relay = (ls.relays[String(me)] ??= {
    lastfm: null,
    listenbrainz: null,
  })
  if (route === "GET /api/relay") {
    const status: RelayStatus = {
      lastfm: {
        configured: ls.lastfmConfigured,
        linked: relay.lastfm !== null,
        username: relay.lastfm,
      },
      listenbrainz: {
        linked: relay.listenbrainz !== null,
        username: relay.listenbrainz,
      },
    }
    return { status: 200, body: status }
  }
  const handle = () =>
    (req.users.find((u) => u.id === me)?.name ?? "listener")
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "")
  if (route === "POST /api/relay/lastfm/connect") {
    if (!ls.lastfmConfigured) {
      return fail(409, "Last.fm isn't configured on this server")
    }
    // A real server sends the browser to Last.fm, whose callback links the
    // account and returns to /settings. Locally the round trip is instant.
    relay.lastfm = handle()
    return { status: 200, body: { url: "/settings" } }
  }
  if (route === "POST /api/relay/listenbrainz") {
    const token = typeof body.token === "string" ? body.token.trim() : ""
    if (!UUID_RE.test(token)) {
      return fail(400, "ListenBrainz didn't accept that token")
    }
    relay.listenbrainz = handle()
    return { status: 200, body: { linked: true, username: relay.listenbrainz } }
  }
  if ((m = route.match(/^DELETE \/api\/relay\/(lastfm|listenbrainz)$/))) {
    relay[m[1] as "lastfm" | "listenbrainz"] = null
    return { status: 204 }
  }

  if (route === "GET /api/admin/plex-webhook") {
    const zeroId = ls.accounts.find((a) => a.server_account_id === 0)?.id
    const recent = now - 30 * DAY
    const status: PlexWebhookStatus = {
      exists: ls.webhook !== null,
      account_zero_warning:
        zeroId !== undefined &&
        allListens(ls).some(
          (l) =>
            l.account_id === zeroId &&
            l.at >= recent &&
            attributedTo(ls, l) === null
        ),
    }
    return { status: 200, body: status }
  }
  if (route === "POST /api/admin/plex-webhook/rotate") {
    ls.webhook = randomToken()
    return {
      status: 200,
      body: { url: `${req.origin}/hooks/plex/${ls.webhook}` },
    }
  }
  const accountOut = (a: SimPlexAccount): PlexAccount => ({
    id: a.id,
    server_account_id: a.server_account_id,
    name: a.name,
    plex_account_id: a.plex_account_id,
    user: userRef(req.users, a.user_id),
    unattributed_listens:
      a.user_id === null
        ? allListens(ls).filter(
            (l) => l.user_id === null && l.account_id === a.id
          ).length
        : 0,
  })
  if (route === "GET /api/admin/plex-accounts") {
    const items = [...ls.accounts]
      .sort((a, b) => a.server_account_id - b.server_account_id)
      .map(accountOut)
    return { status: 200, body: { items } }
  }
  if ((m = route.match(/^PATCH \/api\/admin\/plex-accounts\/(\d+)$/))) {
    const account = ls.accounts.find((a) => a.id === Number(m![1]))
    if (!account) return fail(404, "Plex account not found")
    const userId = body.user_id
    if (userId !== null && typeof userId !== "number") {
      return {
        status: 422,
        body: {
          detail: [
            {
              loc: ["body", "user_id"],
              msg: "Pick a member or no one",
              type: "value_error",
            },
          ],
        },
      }
    }
    if (userId !== null && !req.users.some((u) => u.id === userId)) {
      return fail(404, "User not found")
    }
    account.user_id = userId
    return { status: 200, body: accountOut(account) }
  }

  return null
}

export const LISTENING_PATH =
  /^\/api\/(now-playing|stats|listens|me\/listen-token|relay|admin\/plex-)/
