import { describe, expect, it, vi } from "vitest"

import {
  ApiError,
  createApiClient,
  isPendingApproval,
  PROTECTED_QUERY_ROOTS,
  type Session,
  type Transport,
} from "@/api"
import {
  createLibraryTransport,
  isQuietNow,
  seedLibraryState,
  type KeyValueStore,
  type SimRole,
} from "@/demo"
import { libraryKeys } from "@/hooks/use-library"
import { isValidCron, nextRun, parseCron } from "@/lib/cron"
import { buildQueue, jobActions, jobState } from "@/lib/library"
import {
  addMonths,
  backoffLeft,
  calendarRange,
  fieldErrors,
  gridKeyTarget,
  monthGrid,
  parseISODate,
  parseQuota,
  releasesByDay,
  releaseStatus,
  stepAnchor,
  toISODate,
  usagePercent,
  wantedStatus,
} from "@/lib/monitoring"

function memoryStore(): KeyValueStore {
  const map = new Map<string, string>()
  return {
    getItem: (k) => map.get(k) ?? null,
    setItem: (k, v) => void map.set(k, v),
  }
}

/** A simulated client for one caller; share `store` to share the household. */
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

const local = (y: number, m: number, d: number, h = 0, min = 0) =>
  new Date(y, m - 1, d, h, min)

describe("cron", () => {
  it("accepts five fields, ranges, steps, lists and shortcuts", () => {
    for (const ok of [
      "0 */6 * * *",
      "15 * * * *",
      "30 3 * * 1-5",
      "0 4 * * 0,7",
      "0-30/10 8 1 1 *",
      "@daily",
      "@weekly",
    ]) {
      expect(isValidCron(ok), ok).toBe(true)
    }
    for (const bad of [
      "",
      "* * * *",
      "60 * * * *",
      "* 24 * * *",
      "* * 0 * *",
      "*/0 * * * *",
      "5-1 * * * *",
      "a b c d e",
    ]) {
      expect(isValidCron(bad), bad).toBe(false)
    }
    expect(parseCron("0 0 * * 7")!.dow.has(0)).toBe(true)
  })

  it("finds the next run strictly after the given time", () => {
    const from = local(2026, 12, 17, 10, 30)
    expect(nextRun("0 */6 * * *", from)).toEqual(local(2026, 12, 17, 12, 0))
    expect(nextRun("30 3 * * *", from)).toEqual(local(2026, 12, 18, 3, 30))
    expect(nextRun("30 10 * * *", from)).toEqual(local(2026, 12, 18, 10, 30))
    // 2026-12-17 is a Thursday; next Sunday is the 20th.
    expect(nextRun("@weekly", from)).toEqual(local(2026, 12, 20, 0, 0))
    // Day-of-month OR weekday when both are restricted.
    expect(nextRun("0 9 1 * 5", from)).toEqual(local(2026, 12, 18, 9, 0))
    expect(nextRun("0 0 30 2 *", from)).toBeNull()
    expect(nextRun("nope", from)).toBeNull()
  })
})

describe("calendar dates", () => {
  it("builds Monday-first month grids that cover the month", () => {
    const grid = monthGrid(local(2026, 12, 17))
    expect(grid[0]![0]).toEqual(local(2026, 11, 30))
    expect(grid.at(-1)![6]).toEqual(local(2027, 1, 3))
    expect(grid.every((w) => w.length === 7)).toBe(true)
    expect(grid.flat().filter((d) => d.getMonth() === 11)).toHaveLength(31)
  })

  it("asks the server for the right range per view", () => {
    const anchor = local(2026, 12, 17)
    expect(calendarRange("week", anchor)).toEqual({
      start: "2026-12-14",
      end: "2026-12-20",
    })
    expect(calendarRange("month", anchor)).toEqual({
      start: "2026-11-30",
      end: "2027-01-03",
    })
    expect(calendarRange("list", anchor)).toEqual({
      start: "2026-12-01",
      end: "2027-01-31",
    })
  })

  it("moves through the grid with the keyboard", () => {
    const day = local(2026, 12, 17)
    expect(gridKeyTarget("ArrowRight", day)).toEqual(local(2026, 12, 18))
    expect(gridKeyTarget("ArrowUp", day)).toEqual(local(2026, 12, 10))
    expect(gridKeyTarget("Home", day)).toEqual(local(2026, 12, 14))
    expect(gridKeyTarget("End", day)).toEqual(local(2026, 12, 20))
    expect(gridKeyTarget("PageDown", day)).toEqual(local(2027, 1, 17))
    expect(gridKeyTarget("Enter", day)).toBeNull()
    expect(stepAnchor("week", day, -1)).toEqual(local(2026, 12, 10))
  })

  it("clamps month steps and parses only real dates", () => {
    expect(addMonths(local(2027, 1, 31), 1)).toEqual(local(2027, 2, 28))
    expect(parseISODate("2026-02-30")).toBeNull()
    expect(parseISODate("x")).toBeNull()
    expect(toISODate(parseISODate("2026-12-01")!)).toBe("2026-12-01")
  })

  it("groups releases by day, sorted by artist", () => {
    const r = (id: number, date: string, artist: string) => ({
      id,
      title: `t${id}`,
      artist,
      artist_id: id,
      kind: "album",
      date,
      status: "announced",
      source: "musicbrainz",
      cover: null,
    })
    const byDay = releasesByDay([
      r(1, "2026-12-02", "Zed"),
      r(2, "2026-12-02", "Abe"),
      r(3, "2026-12-05", "Mia"),
    ])
    expect(byDay.get("2026-12-02")!.map((x) => x.artist)).toEqual([
      "Abe",
      "Zed",
    ])
    expect(byDay.get("2026-12-05")).toHaveLength(1)
  })
})

describe("labels and inputs", () => {
  it("labels release and wanted statuses", () => {
    expect(releaseStatus("not_on_tidal")).toEqual({
      label: "Not on TIDAL",
      tone: "warning",
    })
    expect(releaseStatus("brand_new").label).toBe("Brand new")
    expect(wantedStatus("wanted", "123").label).toBe("Missing")
    expect(wantedStatus("wanted", null).label).toBe("Not on TIDAL")
    expect(wantedStatus("pending_approval", "1").label).toBe(
      "Waiting for approval"
    )
  })

  it("parses quota inputs: blank is no limit", () => {
    expect(parseQuota("")).toBeNull()
    expect(parseQuota(" 5 ")).toBe(5)
    expect(parseQuota("2.5")).toBeUndefined()
    expect(parseQuota("2.5", { decimals: true })).toBe(2.5)
    expect(parseQuota("-1")).toBeUndefined()
  })

  it("maps FastAPI 422 details to fields", () => {
    const error = new ApiError(422, "x", [
      { loc: ["body", "track_pause_s", 1], msg: "Value error, Too long" },
      { loc: ["body", "schedules", "sync"], msg: "Bad cron" },
      { loc: ["body", "tidal_rps"], msg: "Too fast" },
    ])
    expect(fieldErrors(error)).toEqual({
      "track_pause_s.1": "Too long",
      track_pause_s: "Too long",
      "schedules.sync": "Bad cron",
      schedules: "Bad cron",
      tidal_rps: "Too fast",
    })
    expect(fieldErrors(new ApiError(409, "nope"))).toEqual({})
  })

  it("formats backoff and usage", () => {
    const now = new Date("2026-12-17T10:00:00Z")
    expect(backoffLeft(null, now)).toBeNull()
    expect(backoffLeft("2026-12-17T09:00:00Z", now)).toBeNull()
    expect(backoffLeft("2026-12-17T10:35:00Z", now)).toBe("35 min")
    expect(backoffLeft("2026-12-17T12:10:00Z", now)).toBe("2 h 10 min")
    expect(usagePercent(50, 400)).toBe(13)
    expect(usagePercent(900, 400)).toBe(100)
    expect(usagePercent(5, 0)).toBe(0)
  })

  it("knows quiet hours, including ones that cross midnight", () => {
    const tz = "UTC"
    const at = (h: number) => new Date(Date.UTC(2026, 11, 17, h, 30))
    const s = {
      quiet_hours_start: "23:00",
      quiet_hours_end: "07:00",
      timezone: tz,
    }
    expect(isQuietNow(s, at(23))).toBe(true)
    expect(isQuietNow(s, at(3))).toBe(true)
    expect(isQuietNow(s, at(12))).toBe(false)
    expect(
      isQuietNow(
        { ...s, quiet_hours_start: null, quiet_hours_end: null },
        at(3)
      )
    ).toBe(false)
  })

  it("treats pending_approval jobs as waiting, without controls", () => {
    expect(jobState("pending_approval")).toBe("approval")
    expect(jobActions("pending_approval")).toEqual([])
    const { queue } = buildQueue(
      [
        {
          id: 1,
          kind: "download",
          title: "A – B",
          status: "pending_approval",
          progress: 0,
          error: null,
          created_at: "2026-01-01T00:00:00Z",
          finished_at: null,
        },
      ],
      []
    )
    expect(queue[0]).toMatchObject({
      status: "approval",
      detail: "Waiting for admin approval",
    })
  })

  it("scopes every M2 query by user and drops it on account switch", () => {
    for (const key of [
      libraryKeys.wanted,
      libraryKeys.calendar,
      libraryKeys.notifications,
      libraryKeys.settings,
      libraryKeys.limits,
      libraryKeys.schedules,
      libraryKeys.approvals,
      libraryKeys.users,
    ]) {
      const k = key("demo", 7)
      expect(k[1]).toBe(7)
      expect(PROTECTED_QUERY_ROOTS).toContain(k[0])
    }
  })
})

describe("M2 api client", () => {
  it("builds the new routes and sends CSRF on mutations", async () => {
    const transport = vi.fn<Transport>(async (path) => {
      if (path === "/api/session") {
        const session: Session = {
          user: null,
          csrf: "tok",
          demo: false,
          bootstrap: false,
        }
        return new Response(JSON.stringify(session), { status: 200 })
      }
      return new Response("{}", { status: 200 })
    })
    const api = createApiClient(transport)
    await api.session()
    await api.calendar({
      start: "2026-12-01",
      end: "2026-12-31",
      kind: "ep",
      user_id: 2,
    })
    await api.wanted({ offset: 100, limit: 50 })
    await api.updateArtist(4, { policy: "albums" })
    await api.decideApproval(9, "reject")
    await api.markNotificationsRead([1, 2])
    const calls = transport.mock.calls.map(([path, init]) => ({
      path,
      method: init.method,
      csrf: (init.headers as Record<string, string>)["X-CSRF-Token"],
      body: init.body,
    }))
    expect(calls.slice(1)).toEqual([
      {
        path: "/api/calendar?start=2026-12-01&end=2026-12-31&kind=ep&user_id=2",
        method: "GET",
        csrf: undefined,
        body: undefined,
      },
      {
        path: "/api/wanted?offset=100&limit=50",
        method: "GET",
        csrf: undefined,
        body: undefined,
      },
      {
        path: "/api/artists/4",
        method: "PATCH",
        csrf: "tok",
        body: '{"policy":"albums"}',
      },
      {
        path: "/api/approvals/9/reject",
        method: "POST",
        csrf: "tok",
        body: undefined,
      },
      {
        path: "/api/notifications/read",
        method: "POST",
        csrf: "tok",
        body: '{"ids":[1,2]}',
      },
    ])
  })

  it("keeps structured 422 details on the error", async () => {
    const detail = [{ loc: ["body", "daily_gb"], msg: "Too big" }]
    const api = createApiClient(
      async () => new Response(JSON.stringify({ detail }), { status: 422 })
    )
    const error = await api.settings().catch((e: unknown) => e)
    expect(error).toBeInstanceOf(ApiError)
    expect((error as ApiError).message).toBe("Too big")
    expect((error as ApiError).detail).toEqual(detail)
  })
})

describe("simulated M2 endpoints", () => {
  it("seeds releases across this month and next with cached covers", () => {
    const state = seedLibraryState("demo")
    const now = new Date()
    const months = new Set(state.releases.map((r) => r.date.slice(0, 7)))
    expect(months).toContain(toISODate(now).slice(0, 7))
    expect(months).toContain(toISODate(addMonths(now, 1)).slice(0, 7))
    expect(seedLibraryState("empty").releases).toEqual([])
  })

  it("filters the calendar by range, type and person", async () => {
    const api = sim("demo")
    const range = calendarRange("list", new Date())
    const all = (await api.calendar(range)).items
    expect(all.length).toBeGreaterThan(10)
    expect(all.every((r) => r.date >= range.start && r.date <= range.end)).toBe(
      true
    )
    const eps = (await api.calendar({ ...range, kind: "ep" })).items
    expect(eps.length).toBeGreaterThan(0)
    expect(eps.every((r) => r.kind === "ep")).toBe(true)
    const riley = (await api.calendar({ ...range, user_id: 3 })).items
    expect(riley.length).toBeLessThan(all.length)
    expect(riley).not.toHaveProperty("0.user_ids")
  })

  it("creates and rotates the calendar feed without re-exposing it", async () => {
    const api = sim("empty")
    expect(await api.calendarFeed()).toEqual({ exists: false })
    const first = await api.createCalendarFeed()
    expect(first.url).toMatch(/\/calendar\.ics\?token=\w+/)
    expect(await api.calendarFeed()).toEqual({ exists: true })
    await expect(api.createCalendarFeed()).rejects.toMatchObject({
      status: 409,
    })
    const second = await api.rotateCalendarFeed()
    expect(second.url).toMatch(/\/calendar\.ics\?token=\w+/)
    expect(second.url).not.toBe(first.url)
    const after = await api.calendarFeed()
    expect(after).toEqual({ exists: true })
    expect(JSON.stringify(after)).not.toContain("token")
  })

  it("counts and marks notifications read per user", async () => {
    const store = memoryStore()
    const alex = sim("demo", { store })
    const jordan = sim("demo", { store, role: "member", userId: 2 })
    expect((await alex.notifications()).unread).toBe(3)
    const [first] = (await alex.notifications()).items
    await alex.markNotificationsRead([first!.id])
    expect((await alex.notifications()).unread).toBe(2)
    await alex.markNotificationsRead()
    expect((await alex.notifications(true)).items).toEqual([])
    expect((await jordan.notifications()).unread).toBe(3)
  })

  it("validates settings with field locations and masks Apprise URLs", async () => {
    const api = sim("demo")
    const settings = await api.settings()
    expect(settings.apprise_urls).toEqual([
      "discord://••••••",
      "mailto://••••••",
    ])
    const error = (await api
      .updateSettings({
        download_concurrency: 3,
        track_pause_s: [10, 5],
        quiet_hours_start: "25:00",
        schedules: { link_health: "every hour" },
        apprise_urls: ["nope"],
      })
      .catch((e: unknown) => e)) as ApiError
    expect(error.status).toBe(422)
    expect(Object.keys(fieldErrors(error))).toEqual(
      expect.arrayContaining([
        "download_concurrency",
        "track_pause_s.1",
        "quiet_hours_start",
        "schedules.link_health",
        "apprise_urls.0",
      ])
    )
    const saved = await api.updateSettings({
      daily_tracks: 250,
      apprise_urls: ["ntfy://household"],
    })
    expect(saved.daily_tracks).toBe(250)
    expect(saved.apprise_urls).toEqual(["ntfy://••••••"])
    await api.testNotifications()
    expect((await api.notifications()).items[0]!.title).toBe(
      "Test notification"
    )
  })

  it("keeps admin routes away from members", async () => {
    const member = sim("demo", { role: "member", userId: 2 })
    for (const call of [
      () => member.settings(),
      () => member.limits(),
      () => member.schedules(),
      () => member.approvals(),
      () => member.users(),
      () => member.updateUser(2, { quota_gb_week: null }),
    ]) {
      await expect(call()).rejects.toMatchObject({ status: 403 })
    }
  })

  it("reports limits and schedules", async () => {
    const api = sim("demo")
    const limits = await api.limits()
    expect(limits.caps).toEqual({ tracks: 500, gb: 25 })
    expect(limits.usage_today.tracks).toBeGreaterThan(0)
    expect(limits.providers.find((p) => p.provider === "lastfm")).toMatchObject(
      {
        consecutive_429: 2,
      }
    )
    expect(limits.queue_depth).toBeGreaterThan(0)
    const { items } = await api.schedules()
    expect(items.map((s) => s.name)).toContain("discography_sync")
    for (const s of items) expect(new Date(s.next_run!) > new Date()).toBe(true)
  })

  it("adds attempts, priority and warnings to jobs", async () => {
    const { jobs } = await sim("demo").jobs()
    expect(jobs.every((j) => typeof j.attempts === "number")).toBe(true)
    expect(
      jobs.find((j) => j.title.includes("Dreamland"))!.warnings
    ).toHaveLength(1)
    expect(jobs.find((j) => j.title.includes("i,i"))!.priority).toBe(8)
  })

  it("monitors with a policy and only lists monitored artists as wanted", async () => {
    const api = sim("demo")
    const { artists } = await api.library({ q: "Tame Impala" })
    const tame = artists.find((a) => a.name === "Tame Impala")!
    expect(tame.release_types).toEqual(["album", "ep", "single"])
    const before = await api.wanted()
    expect(before.items.some((w) => w.title === "Lonerism")).toBe(true)
    const off = await api.updateArtist(tame.id, { monitored: false })
    expect(off).toMatchObject({ monitored: false })
    const after = await api.wanted()
    expect(after.items.some((w) => w.title === "Lonerism")).toBe(false)
    expect(after.total).toBe(before.total - 2)
    await expect(
      api.updateArtist(tame.id, { release_types: [] })
    ).rejects.toMatchObject({ status: 422 })
    const on = await api.updateArtist(tame.id, {
      monitored: true,
      policy: "future",
      release_types: ["album", "live"],
    })
    expect(on).toMatchObject({
      policy: "future",
      release_types: ["album", "live"],
    })
  })

  it("enforces weekly artist quotas with 429", async () => {
    const store = memoryStore()
    const jordan = sim("demo", { store, role: "member", userId: 2 })
    const admin = sim("demo", { store })
    await admin.updateUser(2, { quota_artists_week: 2 })
    const { artists } = await jordan.searchCatalog("jungle")
    await expect(
      jordan.addArtist(artists[0]!.id, "Jungle")
    ).rejects.toMatchObject({ status: 429 })
    await admin.updateUser(2, { quota_artists_week: null })
    await expect(jordan.addArtist(artists[0]!.id, "Jungle")).resolves.toEqual({
      id: expect.any(Number),
    })
  })

  it("enforces weekly GB quotas with 429", async () => {
    const store = memoryStore()
    const jordan = sim("demo", { store, role: "member", userId: 2 })
    await sim("demo", { store }).updateUser(2, { quota_gb_week: 1 })
    const { albums } = await jordan.searchCatalog("volcano")
    await expect(jordan.queueDownload(albums[0]!.id)).rejects.toMatchObject({
      status: 429,
      message: expect.stringMatching(/Weekly download quota reached/),
    })
  })

  it("sends members who need approval to the admin queue", async () => {
    const store = memoryStore()
    const riley = sim("demo", { store, role: "member", userId: 3 })
    const admin = sim("demo", { store })
    const { albums } = await riley.searchCatalog("volcano")
    const created = await riley.queueDownload(albums[0]!.id)
    expect(created.status).toBe("pending_approval")
    const pendingJob = (await riley.jobs()).jobs.find(
      (j) => j.id === created.id
    )
    expect(pendingJob!.status).toBe("pending_approval")

    const { items } = await admin.approvals()
    const approval = items.find((a) => a.title.includes("Volcano"))!
    expect(approval.user).toEqual({ id: 3, name: "Riley Chen" })
    expect(approval).not.toHaveProperty("target")
    await admin.decideApproval(approval.id, "approve")
    expect(
      (await admin.jobs()).jobs.find((j) => j.id === created.id)!.status
    ).toBe("queued")
    expect((await riley.notifications()).items[0]!.title).toMatch(/^Approved/)

    const artist = (await admin.approvals()).items.find(
      (a) => a.kind === "artist"
    )!
    await admin.decideApproval(artist.id, "reject")
    expect(
      (await admin.approvals()).items.some((a) => a.id === artist.id)
    ).toBe(false)
    await expect(
      admin.decideApproval(artist.id, "approve")
    ).rejects.toMatchObject({ status: 404 })
  })

  it("answers 202 when a member who needs approval monitors an artist", async () => {
    const store = memoryStore()
    const riley = sim("demo", { store, role: "member", userId: 3 })
    const admin = sim("demo", { store })
    const { artists } = await riley.library({ q: "Fleetwood Mac" })
    const fleetwood = artists.find((a) => a.name === "Fleetwood Mac")!
    expect(fleetwood.monitored).toBe(false)
    const pending = await riley.updateArtist(fleetwood.id, {
      monitored: true,
      policy: "albums",
      release_types: ["album"],
    })
    expect(isPendingApproval(pending)).toBe(true)
    expect(pending).toEqual({
      id: expect.any(Number),
      status: "pending_approval",
    })
    const still = (await riley.library({ q: "Fleetwood Mac" })).artists[0]!
    expect(still.monitored).toBe(false)
    await expect(
      riley.updateArtist(fleetwood.id, { monitored: true })
    ).rejects.toMatchObject({ status: 409 })

    const approval = (await admin.approvals()).items.find(
      (a) => a.title === "Fleetwood Mac"
    )!
    expect(approval.id).toBe(pending.id)
    await admin.decideApproval(approval.id, "approve")
    const after = (await admin.library({ q: "Fleetwood Mac" })).artists[0]!
    expect(after).toMatchObject({
      monitored: true,
      policy: "albums",
      release_types: ["album"],
    })
    // Admins and members without approval still get the artist back.
    const off = await admin.updateArtist(fleetwood.id, { monitored: false })
    expect(isPendingApproval(off)).toBe(false)
  })

  it("answers 429 on a member's artist quota before asking for approval", async () => {
    const store = memoryStore()
    const riley = sim("demo", { store, role: "member", userId: 3 })
    await sim("demo", { store }).updateUser(3, { quota_artists_week: 1 })
    const { artists } = await riley.library({ q: "Daft Punk" })
    await expect(
      riley.updateArtist(artists[0]!.id, { monitored: true })
    ).rejects.toMatchObject({
      status: 429,
      message: expect.stringMatching(/Weekly artist quota reached/),
    })
  })

  it("refuses to approve past the member's weekly quota with 409", async () => {
    const store = memoryStore()
    const admin = sim("demo", { store })
    await admin.updateUser(3, { quota_artists_week: 1 })
    const artist = (await admin.approvals()).items.find(
      (a) => a.kind === "artist"
    )!
    await expect(
      admin.decideApproval(artist.id, "approve")
    ).rejects.toMatchObject({
      status: 409,
      message: "Member's weekly quota reached",
    })
    // Still waiting; rejecting is always allowed.
    expect(
      (await admin.approvals()).items.some((a) => a.id === artist.id)
    ).toBe(true)
    await admin.decideApproval(artist.id, "reject")
  })

  it("rejected downloads are terminal", async () => {
    const store = memoryStore()
    const admin = sim("demo", { store })
    const riley = sim("demo", { store, role: "member", userId: 3 })
    const approval = (await admin.approvals()).items.find(
      (a) => a.kind === "download"
    )!
    await admin.decideApproval(approval.id, "reject")
    const job = (await riley.jobs()).jobs.find(
      (j) => j.title === approval.title
    )!
    expect(job.status).toBe("rejected")
    expect(jobState(job.status)).toBe("rejected")
    expect(jobActions(job.status)).toEqual([])
    for (const action of ["retry", "resume", "cancel"] as const) {
      await expect(admin.jobAction(job.id, action)).rejects.toMatchObject({
        status: 409,
      })
    }
    // Riley also has an older rejected request from the seed.
    const { failed } = buildQueue((await riley.jobs()).jobs, [])
    expect(failed.filter((f) => f.rejected)).toHaveLength(2)
    expect(failed.every((f) => f.rejected && !f.cancelled)).toBe(true)
  })

  it("lists a job's attempts for the owner or an admin", async () => {
    const store = memoryStore()
    const admin = sim("demo", { store })
    const { jobs } = await admin.jobs()
    const jinx = jobs.find((j) => j.title.includes("Jinx"))!
    const { items } = await admin.jobRuns(jinx.id)
    expect(items.map((r) => r.status)).toEqual(["failed", "deferred", "failed"])
    expect(items.map((r) => r.attempt)).toEqual([1, 2, 3])
    expect(items[1]!.error).toMatch(/Daily track cap/)
    const dreamland = jobs.find((j) => j.title.includes("Dreamland"))!
    expect(
      (await admin.jobRuns(dreamland.id)).items.map((r) => r.status)
    ).toEqual(["deferred", "done"])
    expect(jobs.some((j) => "runs" in j)).toBe(false)

    // Retrying keeps the history.
    await admin.jobAction(jinx.id, "retry")
    expect((await admin.jobRuns(jinx.id)).items).toHaveLength(3)

    // Members: their own jobs only.
    const riley = sim("demo", { store, role: "member", userId: 3 })
    await expect(riley.jobRuns(jinx.id)).rejects.toMatchObject({
      status: 403,
      message: "Forbidden",
    })
    const own = (await riley.jobs()).jobs[0]!
    await expect(riley.jobRuns(own.id)).resolves.toEqual({ items: [] })
  })

  it("lets members control only their own jobs", async () => {
    const store = memoryStore()
    const admin = sim("demo", { store })
    const jordan = sim("demo", { store, role: "member", userId: 2 })
    const riley = sim("demo", { store, role: "member", userId: 3 })
    const own = (await jordan.jobs()).jobs
    expect(own.map((j) => j.title)).toEqual(["HAIM – Women in Music Pt. III"])
    const haim = own[0]!
    expect(jobActions(haim.status)).toEqual(["pause", "cancel"])
    await jordan.jobAction(haim.id, "pause")
    await jordan.jobAction(haim.id, "resume")
    await jordan.jobAction(haim.id, "cancel")
    expect((await jordan.jobs()).jobs[0]!.status).toBe("cancelled")
    await jordan.jobAction(haim.id, "retry")
    expect((await jordan.jobs()).jobs[0]!.status).toBe("queued")

    // Someone else's job is forbidden, whatever the action.
    const all = (await admin.jobs()).jobs
    const jinx = all.find((j) => j.title.includes("Jinx"))!
    const parcels = all.find((j) => j.title === "Parcels – Parcels")!
    for (const [client, id] of [
      [jordan, jinx.id],
      [jordan, parcels.id],
      [riley, haim.id],
    ] as const) {
      await expect(client.jobAction(id, "cancel")).rejects.toMatchObject({
        status: 403,
        message: "Forbidden",
      })
      await expect(client.jobAction(id, "retry")).rejects.toMatchObject({
        status: 403,
        message: "Forbidden",
      })
    }
    // A job that doesn't exist is still 404.
    for (const client of [jordan, admin]) {
      await expect(client.jobAction(999_999, "cancel")).rejects.toMatchObject({
        status: 404,
      })
    }
    // Admins still control every job.
    await admin.jobAction(haim.id, "pause")
  })

  it("refuses actions on rejected and pending-approval jobs with 409", async () => {
    const store = memoryStore()
    const riley = sim("demo", { store, role: "member", userId: 3 })
    const admin = sim("demo", { store })
    const jobs = (await riley.jobs()).jobs
    const rejected = jobs.find((j) => j.status === "rejected")!
    const pending = jobs.find((j) => j.status === "pending_approval")!
    for (const job of [rejected, pending]) {
      expect(jobActions(job.status)).toEqual([])
      for (const action of ["pause", "resume", "retry", "cancel"] as const) {
        await expect(riley.jobAction(job.id, action)).rejects.toMatchObject({
          status: 409,
        })
        await expect(admin.jobAction(job.id, action)).rejects.toMatchObject({
          status: 409,
        })
      }
    }
    await expect(riley.jobAction(rejected.id, "retry")).rejects.toMatchObject({
      message: "An admin rejected this request.",
    })
    await expect(riley.jobAction(pending.id, "cancel")).rejects.toMatchObject({
      message: "This request is waiting for admin approval.",
    })
  })

  it("re-checks the owner's weekly GB quota when a download is retried", async () => {
    const store = memoryStore()
    const admin = sim("demo", { store })
    const jordan = sim("demo", { store, role: "member", userId: 2 })
    const haim = (await jordan.jobs()).jobs[0]!
    await jordan.jobAction(haim.id, "cancel")
    // Jordan has used 1.2 GB this week.
    await admin.updateUser(2, { quota_gb_week: 1 })
    for (const client of [jordan, admin]) {
      await expect(client.jobAction(haim.id, "retry")).rejects.toMatchObject({
        status: 429,
        message: "Weekly download quota reached",
      })
    }
    expect((await jordan.jobs()).jobs[0]!.status).toBe("cancelled")
    // Admins' own downloads have no quota.
    const jinx = (await admin.jobs()).jobs.find((j) =>
      j.title.includes("Jinx")
    )!
    await admin.jobAction(jinx.id, "retry")
    await admin.updateUser(2, { quota_gb_week: null })
    await jordan.jobAction(haim.id, "retry")
    expect((await jordan.jobs()).jobs[0]!.status).toBe("queued")
  })

  it("keeps held-back downloads queued with a future next_run", async () => {
    const { jobs } = await sim("demo").jobs()
    const waiting = jobs.find((j) => j.title.includes("Introvert"))!
    expect(waiting.status).toBe("queued")
    expect(new Date(waiting.next_run!).getTime()).toBeGreaterThan(Date.now())
    expect(waiting.warnings![0]).toMatch(/Daily track cap/)
    const { queue } = buildQueue(jobs, [])
    const row = queue.find((q) => q.jobId === waiting.id)!
    expect(row.status).toBe("queued")
    expect(row.detail).toMatch(/^Waiting · next try in \d+h/)
    expect(row.warnings).toHaveLength(1)
  })

  it("validates user quota edits", async () => {
    const api = sim("demo")
    await expect(
      api.updateUser(2, { quota_artists_week: 1.5 })
    ).rejects.toMatchObject({ status: 422 })
    const saved = await api.updateUser(2, {
      needs_approval: true,
      quota_gb_week: 12.5,
    })
    expect(saved).toMatchObject({ needs_approval: true, quota_gb_week: 12.5 })
    const users = await api.users()
    expect(users.find((u) => u.id === 2)).toMatchObject({
      needs_approval: true,
    })
  })

  it("lists Plex listening profiles with their plex.tv ids", async () => {
    const users = await sim("demo").users()
    const access = Object.fromEntries(
      users.map((u) => [u.name, [u.login_access, u.plex_account_id]])
    )
    expect(access).toMatchObject({
      "Alex Morgan": ["bootstrap", null],
      "Jordan Lee": ["configured", 2_873_102],
      "Sam Ortiz": ["profile", 4_118_902],
      "Sam O.": ["profile", 5_602_177],
      "Taylor Brooks": ["granted", 4_870_215],
    })
  })

  it("grants and revokes profile login, persisted per session", async () => {
    const store = memoryStore()
    const api = sim("demo", { store })
    const granted = await api.updateUser(4, { plex_login_granted: true })
    expect(granted).toMatchObject({ id: 4, login_access: "granted" })
    // Revoke keeps quotas and everything else about the profile.
    await api.updateUser(6, { quota_artists_week: 3 })
    const revoked = await api.updateUser(6, { plex_login_granted: false })
    expect(revoked).toMatchObject({
      login_access: "profile",
      quota_artists_week: 3,
    })
    const again = await sim("demo", { store }).users()
    expect(again.find((u) => u.id === 4)?.login_access).toBe("granted")
    expect(again.find((u) => u.id === 6)?.login_access).toBe("profile")
  })

  it("refuses login changes for configured and bootstrap people", async () => {
    const api = sim("demo")
    await expect(
      api.updateUser(2, { plex_login_granted: false })
    ).rejects.toMatchObject({
      status: 409,
      message: expect.stringMatching(/PLEX_ADMIN_IDS or PLEX_MEMBER_IDS/),
    })
    await expect(
      api.updateUser(1, { plex_login_granted: true })
    ).rejects.toMatchObject({ status: 409 })
    await expect(
      api.updateUser(4, {
        plex_login_granted: "yes" as unknown as boolean,
      })
    ).rejects.toMatchObject({ status: 422 })
    expect((await api.users()).find((u) => u.id === 4)?.login_access).toBe(
      "profile"
    )
  })

  it("refuses login changes for disabled profiles", async () => {
    const store = memoryStore()
    const state = seedLibraryState("demo")
    state.disabledUsers = { "5": true }
    store.setItem("k", JSON.stringify(state))
    await expect(
      sim("demo", { store }).updateUser(5, { plex_login_granted: true })
    ).rejects.toMatchObject({
      status: 409,
      message: expect.stringMatching(/is disabled/),
    })
  })

  it("only lets admins change login grants", async () => {
    const member = sim("demo", { role: "member", userId: 2 })
    await expect(
      member.updateUser(4, { plex_login_granted: true })
    ).rejects.toMatchObject({ status: 403 })
  })
})
