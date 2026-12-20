import { describe, expect, it, vi } from "vitest"

import {
  ApiError,
  createApiClient,
  IMPORT_MAX_BYTES,
  PROTECTED_QUERY_ROOTS,
  type Session,
  type Transport,
} from "@/api"
import {
  createLibraryTransport,
  isLibraryPath,
  type KeyValueStore,
  type SimRole,
} from "@/demo"
import { generateHistory, HISTORY_DAYS } from "@/demo-listening"
import { libraryKeys } from "@/hooks/use-library"
import {
  clientLabel,
  formatListeningTime,
  peakIndex,
  playbackPosition,
  sourceLabel,
} from "@/lib/listening"

function memoryStore(): KeyValueStore {
  const map = new Map<string, string>()
  return {
    getItem: (k) => map.get(k) ?? null,
    setItem: (k, v) => void map.set(k, v),
  }
}

/** One simulated caller; share `store` to share the household. */
function sim(
  seed: "demo" | "empty",
  {
    store = memoryStore(),
    role = "admin",
    userId = 1,
  }: { store?: KeyValueStore; role?: SimRole; userId?: number } = {}
) {
  return createApiClient(
    createLibraryTransport({
      seed,
      store,
      key: "k",
      role: () => role,
      userId: () => userId,
    })
  )
}

const status = async (p: Promise<unknown>) => {
  try {
    await p
    return 200
  } catch (e) {
    return e instanceof ApiError ? e.status : -1
  }
}

describe("listening helpers", () => {
  it("labels clients and sources, with a readable fallback", () => {
    expect(clientLabel("music_assistant")).toBe("Music Assistant")
    expect(clientLabel("plexamp")).toBe("Plexamp")
    expect(clientLabel("some_new_thing")).toBe("Some new thing")
    expect(sourceLabel("import_lastfm")).toBe("Last.fm import")
    expect(sourceLabel("")).toBe("Unknown")
  })

  it("moves the position on while playing, never past the end", () => {
    const at = "2026-12-18T10:00:00.000Z"
    const t = new Date(at).getTime()
    const item = {
      state: "playing" as const,
      position_ms: 10_000,
      duration_ms: 60_000,
      updated_at: at,
    }
    expect(playbackPosition(item, t + 5_000)).toBe(15_000)
    expect(playbackPosition(item, t + 600_000)).toBe(60_000)
    expect(playbackPosition({ ...item, state: "paused" }, t + 5_000)).toBe(
      10_000
    )
    expect(playbackPosition({ ...item, duration_ms: null }, t + 1_000)).toBe(
      11_000
    )
  })

  it("finds the peak bucket and formats listening time", () => {
    expect(peakIndex([0, 3, 9, 2])).toBe(2)
    expect(peakIndex([0, 0])).toBe(-1)
    expect(formatListeningTime(45 * 60_000)).toBe("45 min")
    expect(formatListeningTime(90 * 60_000)).toBe("1.5 h")
    expect(formatListeningTime(150 * 3_600_000)).toBe("150 h")
  })
})

describe("listening query keys", () => {
  it("scopes M3 queries by user so an account switch drops them", () => {
    for (const key of [libraryKeys.listening, libraryKeys.plex]) {
      const k = key("live", 9)
      expect(k[1]).toBe(9)
      expect(PROTECTED_QUERY_ROOTS).toContain(k[0])
    }
  })

  it("routes M3 paths to the simulated library, not /api/me/theme", () => {
    for (const path of [
      "/api/now-playing",
      "/api/stats?scope=me&range=week",
      "/api/listens/recent?scope=me",
      "/api/listens/import",
      "/api/me/listen-token",
      "/api/relay",
      "/api/relay/lastfm/connect",
      "/api/admin/plex-webhook",
      "/api/admin/plex-accounts/3",
    ])
      expect(isLibraryPath(path), path).toBe(true)
    expect(isLibraryPath("/api/me/theme")).toBe(false)
  })
})

describe("M3 api client", () => {
  it("builds the routes and uploads imports as multipart with CSRF", async () => {
    const calls: { path: string; init: RequestInit }[] = []
    const transport = vi.fn<Transport>(async (path, init) => {
      calls.push({ path, init })
      if (path === "/api/session") {
        const session: Session = {
          user: null,
          csrf: "tok",
          demo: false,
          bootstrap: false,
        }
        return new Response(JSON.stringify(session), { status: 200 })
      }
      return new Response(JSON.stringify({ id: 1, items: [] }), {
        status: 200,
      })
    })
    const client = createApiClient(transport)
    await client.session()
    await client.stats({ scope: "user", user_id: 3, range: "year" })
    await client.recentListens({ scope: "household", limit: 20 })
    await client.importListens(
      new File(["a,b"], "scrobbles.csv", { type: "text/csv" }),
      "lastfm_csv"
    )
    await client.mapPlexAccount(4, null)
    await client.unlinkRelay("lastfm")

    expect(calls[1]!.path).toBe("/api/stats?scope=user&user_id=3&range=year")
    expect(calls[2]!.path).toBe("/api/listens/recent?scope=household&limit=20")
    const upload = calls[3]!
    expect(upload.path).toBe("/api/listens/import")
    expect(upload.init.body).toBeInstanceOf(FormData)
    const headers = upload.init.headers as Record<string, string>
    expect(headers["Content-Type"]).toBeUndefined()
    expect(headers["X-CSRF-Token"]).toBe("tok")
    const form = upload.init.body as FormData
    expect(form.get("format")).toBe("lastfm_csv")
    expect((form.get("file") as File).name).toBe("scrobbles.csv")
    expect(calls[4]!.init.body).toBe(JSON.stringify({ user_id: null }))
    expect(calls[4]!.init.method).toBe("PATCH")
    expect(calls[5]!.path).toBe("/api/relay/lastfm")
    expect(calls[5]!.init.method).toBe("DELETE")
  })
})

describe("listening simulation", () => {
  it("generates several weeks of household history, deterministically", () => {
    const epoch = new Date(2026, 11, 18, 12).getTime()
    const a = generateHistory(epoch)
    expect(a.length).toBeGreaterThan(500)
    expect(a.every((l) => l.at <= epoch)).toBe(true)
    const oldest = Math.min(...a.map((l) => l.at))
    expect(epoch - oldest).toBeGreaterThan((HISTORY_DAYS - 2) * 86_400_000)
    expect(generateHistory(epoch)).toBe(a)
    expect(a.every((l) => !/^https?:/.test(l.cover ?? ""))).toBe(true)
  })

  it("shows now playing for two listeners, playing first", async () => {
    const { items } = await sim("demo").nowPlaying()
    expect(items).toHaveLength(2)
    expect(items[0]).toMatchObject({
      track: "Let It Happen",
      state: "playing",
      client: "plexamp",
      player: "Living Room",
      user: { id: 2, name: "Jordan Lee" },
    })
    expect(items[1]!.state).toBe("paused")
    expect(items[0]!.position_ms).toBeLessThan(items[0]!.duration_ms!)
    expect((await sim("empty").nowPlaying()).items).toEqual([])
  })

  it("narrows stats by range and scope", async () => {
    const api = sim("demo")
    const week = await api.stats({ scope: "household", range: "week" })
    const month = await api.stats({ scope: "household", range: "month" })
    const me = await api.stats({ scope: "me", range: "month" })
    expect(week.total_plays).toBeGreaterThan(0)
    expect(month.total_plays).toBeGreaterThan(week.total_plays)
    expect(me.total_plays).toBeLessThan(month.total_plays)
    expect(month.by_hour).toHaveLength(24)
    expect(month.by_weekday).toHaveLength(7)
    expect(month.by_hour.reduce((a, b) => a + b, 0)).toBe(month.total_plays)
    expect(month.by_weekday.reduce((a, b) => a + b, 0)).toBe(month.total_plays)
    expect(month.top_artists[0]!.plays).toBeGreaterThanOrEqual(
      month.top_artists[1]!.plays
    )
    const empty = await sim("empty").stats({ scope: "me", range: "all" })
    expect(empty.total_plays).toBe(0)
    expect(empty.new_artists).toEqual([])
  })

  it("buckets simulated stats by the requested time zone", async () => {
    const api = sim("demo")
    const utc = await api.stats({
      scope: "household",
      range: "all",
      tz: "UTC",
    })
    const newYork = await api.stats({
      scope: "household",
      range: "all",
      tz: "America/New_York",
    })
    expect(newYork.total_plays).toBe(utc.total_plays)
    expect(newYork.by_hour.reduce((a, b) => a + b, 0)).toBe(newYork.total_plays)
    expect(newYork.by_weekday.reduce((a, b) => a + b, 0)).toBe(
      newYork.total_plays
    )
    expect(newYork.by_hour).not.toEqual(utc.by_hour)
    expect(newYork.by_weekday).not.toEqual(utc.by_weekday)
  })

  it("lets admins see one person, and members only me or household", async () => {
    const store = memoryStore()
    const admin = sim("demo", { store })
    const riley = await admin.stats({ scope: "user", user_id: 3, range: "all" })
    expect(riley.total_plays).toBeGreaterThan(0)
    const member = sim("demo", { store, role: "member", userId: 2 })
    expect(
      await status(member.stats({ scope: "user", user_id: 3, range: "all" }))
    ).toBe(403)
    expect(
      await status(member.recentListens({ scope: "user", user_id: 3 }))
    ).toBe(403)
    expect(await status(member.plexWebhook())).toBe(403)
    expect(await status(member.plexAccounts())).toBe(403)
    expect(await status(member.rotatePlexWebhook())).toBe(403)
    const household = await member.stats({ scope: "household", range: "all" })
    expect(household.total_plays).toBeGreaterThan(0)
  })

  it("never re-sends a submission token; rotating replaces it", async () => {
    const api = sim("demo", { role: "member", userId: 3 })
    const before = await api.listenToken()
    expect(before).toEqual({
      exists: false,
      submit_url: expect.any(String) as string,
    })
    const first = await api.issueListenToken()
    expect(first.token.length).toBeGreaterThan(10)
    const after = await api.listenToken()
    expect(after.exists).toBe(true)
    expect(JSON.stringify(after)).not.toContain(first.token)
    const second = await api.issueListenToken()
    expect(second.token).not.toBe(first.token)
  })

  it("links and unlinks relays; refuses a bad ListenBrainz token", async () => {
    const api = sim("demo", { role: "member", userId: 2 })
    expect(await status(api.linkListenBrainz("nope"))).toBe(400)
    const linked = await api.linkListenBrainz(
      "6f1c0a3e-2b7d-4c8e-9f10-0a1b2c3d4e5f"
    )
    expect(linked).toEqual({ linked: true, username: "jordanlee" })
    expect((await api.relay()).listenbrainz.linked).toBe(true)
    await api.unlinkRelay("listenbrainz")
    expect((await api.relay()).listenbrainz.linked).toBe(false)
    await api.connectLastfm()
    expect((await api.relay()).lastfm.linked).toBe(true)

    const bare = sim("empty")
    expect((await bare.relay()).lastfm.configured).toBe(false)
    expect(await status(bare.connectLastfm())).toBe(409)
  })

  it("imports history as a job that finishes and adds older listens", async () => {
    vi.useFakeTimers({ now: new Date(2026, 11, 18, 12) })
    try {
      const api = sim("empty")
      const file = new File(["x".repeat(64)], "listens.zip")
      const { id } = await api.importListens(file, "listenbrainz_zip")
      let job = (await api.jobs()).jobs.find((j) => j.id === id)!
      expect(job.kind).toBe("listen_import")
      expect(job.status).toBe("running")
      vi.advanceTimersByTime(4_000)
      job = (await api.jobs()).jobs.find((j) => j.id === id)!
      expect(job.progress).toBeGreaterThan(0)
      expect(job.progress).toBeLessThan(100)
      vi.advanceTimersByTime(5_000)
      job = (await api.jobs()).jobs.find((j) => j.id === id)!
      expect(job.status).toBe("done")
      const all = await api.stats({ scope: "me", range: "all" })
      const year = await api.stats({ scope: "me", range: "year" })
      expect(all.total_plays).toBeGreaterThanOrEqual(120)
      expect(year.total_plays).toBeLessThanOrEqual(all.total_plays)
      const recent = await api.recentListens({ scope: "me", limit: 5 })
      expect(recent.items[0]!.source).toBe("import_listenbrainz")
    } finally {
      vi.useRealTimers()
    }
  })

  it("answers 413 over 200 MiB and 422 for an unknown format", async () => {
    const api = sim("empty")
    const big = new File(["x"], "huge.zip")
    Object.defineProperty(big, "size", { value: IMPORT_MAX_BYTES + 1 })
    expect(await status(api.importListens(big, "listenbrainz_zip"))).toBe(413)
    expect(
      await status(
        api.importListens(new File(["x"], "a.csv"), "nope" as "lastfm_csv")
      )
    ).toBe(422)
  })

  it("re-attributes a Plex account's plays when an admin maps it", async () => {
    const api = sim("demo")
    const webhook = await api.plexWebhook()
    expect(webhook).toEqual({ exists: true, account_zero_warning: true })
    const { items } = await api.plexAccounts()
    const riley = items.find((a) => a.name === "riley.c")!
    expect(riley.user).toBeNull()
    expect(riley.unattributed_listens).toBeGreaterThan(0)
    const before = await api.stats({ scope: "user", user_id: 3, range: "all" })
    const mapped = await api.mapPlexAccount(riley.id, 3)
    expect(mapped.user).toEqual({ id: 3, name: "Riley Chen" })
    expect(mapped.unattributed_listens).toBe(0)
    const after = await api.stats({ scope: "user", user_id: 3, range: "all" })
    expect(after.total_plays).toBe(
      before.total_plays + riley.unattributed_listens
    )
    // Mapping account 0 to someone clears the warning.
    const zero = items.find((a) => a.server_account_id === 0)!
    await api.mapPlexAccount(zero.id, 1)
    expect((await api.plexWebhook()).account_zero_warning).toBe(false)
    expect(await status(api.mapPlexAccount(999, null))).toBe(404)
  })

  it("rotates the webhook URL and only shows it in the response", async () => {
    const api = sim("empty")
    expect(await api.plexWebhook()).toEqual({
      exists: false,
      account_zero_warning: false,
    })
    const { url } = await api.rotatePlexWebhook()
    expect(url).toMatch(/\/hooks\/plex\/\w+$/)
    const after = await api.plexWebhook()
    expect(after.exists).toBe(true)
    expect(JSON.stringify(after)).not.toContain(url)
  })
})
