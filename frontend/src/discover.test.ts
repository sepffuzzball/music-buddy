import { existsSync } from "node:fs"
import { resolve } from "node:path"
import { afterEach, describe, expect, it, vi } from "vitest"

import {
  ApiError,
  createApiClient,
  PROTECTED_QUERY_ROOTS,
  type DiscoverItem,
} from "@/api"
import {
  createLibraryTransport,
  isLibraryPath,
  type KeyValueStore,
  type SimRole,
} from "@/demo"
import {
  advanceDiscovery,
  IDENTITY_CONFLICT_DETAIL,
  DISCOVER_REFRESH_COOLDOWN_MS,
  DISCOVER_REFRESH_MS,
  PROMOTE_PLAYS,
  seedDiscovery,
  type DiscoveryHost,
} from "@/demo-discovery"
import { libraryKeys } from "@/hooks/use-library"
import {
  discoverConflict,
  discoverSourceLabel,
  emptyFeedReason,
  parseWeeklyCap,
  scoreHint,
} from "@/lib/discover"

const publicDir = resolve(import.meta.dirname, "../public")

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

const names = (items: DiscoverItem[]) => items.map((i) => i.name)

afterEach(() => {
  vi.useRealTimers()
})

describe("discovery helpers", () => {
  it("parses the weekly cap as a whole number from 0 to 20", () => {
    expect(parseWeeklyCap("0")).toBe(0)
    expect(parseWeeklyCap(" 20 ")).toBe(20)
    expect(parseWeeklyCap("21")).toBeUndefined()
    expect(parseWeeklyCap("2.5")).toBeUndefined()
    expect(parseWeeklyCap("-1")).toBeUndefined()
    expect(parseWeeklyCap("")).toBeUndefined()
  })

  it("explains scores and labels sources", () => {
    expect(scoreHint(95)).toMatch(/strongest/)
    expect(scoreHint(10)).toMatch(/Almost anything/)
    expect(discoverSourceLabel("lastfm")).toBe("Last.fm")
    expect(discoverSourceLabel("listenbrainz")).toBe("ListenBrainz")
    expect(discoverSourceLabel("something")).toBe("something")
  })

  it("tells the empty states apart", () => {
    const at = "2026-12-18T00:00:00Z"
    // The server's reason wins whenever it is there.
    expect(
      emptyFeedReason({ computed_at: at, empty_reason: "no_history" }, 4)
    ).toBe("no_history")
    expect(
      emptyFeedReason({ computed_at: null, empty_reason: "all_hidden" }, 0)
    ).toBe("all_hidden")
    // Older servers omit it (or send null): fall back to a guess.
    expect(emptyFeedReason({ computed_at: null }, 3)).toBe("not_computed")
    expect(emptyFeedReason({ computed_at: at, empty_reason: null }, 2)).toBe(
      "all_hidden"
    )
    expect(emptyFeedReason({ computed_at: at }, 0)).toBe("no_history")
  })

  it("keeps each 409's own words and spots the TIDAL one", () => {
    const tidal = new ApiError(
      409,
      "TIDAL isn't connected, so albums can't be grabbed yet."
    )
    expect(discoverConflict(tidal)).toEqual({
      detail: "TIDAL isn't connected, so albums can't be grabbed yet.",
      tidal: true,
      code: null,
    })
    const identity = new ApiError(409, IDENTITY_CONFLICT_DETAIL)
    expect(discoverConflict(identity)).toEqual({
      detail: IDENTITY_CONFLICT_DETAIL,
      tidal: false,
      code: null,
    })
    expect(discoverConflict(new ApiError(429, "Slow down"))).toBeNull()
    expect(discoverConflict(new Error("boom"))).toBeNull()
  })

  it("trusts the 409's code over its wording", () => {
    const reworded = new ApiError(
      409,
      "Link a TIDAL download account first.",
      undefined,
      "tidal_not_connected"
    )
    expect(discoverConflict(reworded)).toEqual({
      detail: "Link a TIDAL download account first.",
      tidal: true,
      code: "tidal_not_connected",
    })
    const lookalike = new ApiError(
      409,
      "TIDAL isn't connected to this artist twice.",
      undefined,
      "artist_identity_conflict"
    )
    expect(discoverConflict(lookalike)?.tidal).toBe(false)
  })

  it("reads `code` from the error body, top level or inside detail", async () => {
    const respond = (body: unknown) =>
      createApiClient(
        async () =>
          new Response(JSON.stringify(body), {
            status: 409,
            headers: { "Content-Type": "application/json" },
          })
      )
    for (const body of [
      { detail: "Nope", code: "artist_identity_conflict" },
      { detail: { message: "Nope", code: "artist_identity_conflict" } },
    ]) {
      const error = await respond(body)
        .discoverAdd(1)
        .catch((e: unknown) => e)
      expect((error as ApiError).message).toBe("Nope")
      expect((error as ApiError).code).toBe("artist_identity_conflict")
    }
  })

  it("scopes discovery keys by user and mode", () => {
    const key = libraryKeys.discover("demo", 2)
    expect(key).toEqual(["discover", 2, "demo"])
    expect(PROTECTED_QUERY_ROOTS).toContain(key[0])
    for (const path of [
      "/api/discover?scope=me",
      "/api/discover/feedback",
      "/api/me/discovery-prefs",
      "/api/admin/users/3/discovery-prefs",
    ]) {
      expect(isLibraryPath(path), path).toBe(true)
    }
  })
})

describe("simulated discovery", () => {
  it("gives each person and the household their own picks", async () => {
    const store = memoryStore()
    const alex = await sim("demo", { store }).discover({ scope: "me" })
    const riley = await sim("demo", {
      store,
      role: "member",
      userId: 3,
    }).discover({ scope: "me" })
    const household = await sim("demo", { store }).discover({
      scope: "household",
    })
    for (const feed of [alex, riley, household]) {
      expect(feed.items.length).toBeGreaterThan(2)
      expect(feed.computed_at).not.toBeNull()
      expect(feed.refreshing).toBe(false)
    }
    expect(names(alex.items)).not.toEqual(names(riley.items))
    expect(alex.items[0]!.explanation).toMatch(
      /^Because you played .+ \(\d+ plays?\)/
    )
    expect(household.items[0]!.explanation).toMatch(
      /^Because the household played/
    )
    // Riley asked for Men I Trust already; Alex dismissed Phoenix.
    expect(names(riley.items)).not.toContain("Men I Trust")
    expect(names(alex.items)).not.toContain("Phoenix")
    // Scores are 0-100 and sorted.
    const scores = alex.items.map((i) => i.score)
    expect([...scores].sort((a, b) => b - a)).toEqual(scores)
    for (const s of scores) expect(s).toBeGreaterThanOrEqual(0)
    for (const s of scores) expect(s).toBeLessThanOrEqual(100)
  })

  it("uses only local images and lets admins pick one person", async () => {
    const admin = sim("demo")
    const feed = await admin.discover({ scope: "user", user_id: 3 })
    expect(feed.items[0]!.explanation).toMatch(/^Because Riley played/)
    const all = [
      ...feed.items,
      ...(await admin.discover({ scope: "household" })).items,
    ]
    expect(all.some((i) => i.image === null)).toBe(true)
    for (const item of all) {
      if (item.image === null) continue
      expect(item.image).toMatch(/^\/art\//)
      expect(existsSync(resolve(publicDir, `.${item.image}`))).toBe(true)
    }
  })

  it("keeps members out of one-person feeds and admin routes", async () => {
    const member = sim("demo", { role: "member", userId: 2 })
    expect(await status(member.discover({ scope: "user", user_id: 1 }))).toBe(
      403
    )
    expect(await status(member.memberDiscoveryPrefs(3))).toBe(403)
    expect(
      await status(member.updateMemberDiscoveryPrefs(3, { auto_add: true }))
    ).toBe(403)
    expect(await status(member.discover({ scope: "household" }))).toBe(200)
    expect(await status(sim("demo").memberDiscoveryPrefs(99))).toBe(404)
  })

  it("refreshes as a job that finishes, then rate limits", async () => {
    vi.useFakeTimers()
    const start = new Date("2026-12-18T12:00:00Z").getTime()
    vi.setSystemTime(start)
    const client = sim("empty")
    const before = await client.discover({ scope: "me" })
    expect(before).toEqual({
      items: [],
      computed_at: null,
      refreshing: false,
      refresh_job: null,
      empty_reason: "not_computed",
    })

    const { id } = await client.refreshDiscover("me")
    expect((await client.discover({ scope: "me" })).refreshing).toBe(true)
    // Asking again while it runs answers with the same job.
    expect((await client.refreshDiscover("me")).id).toBe(id)

    vi.setSystemTime(start + DISCOVER_REFRESH_MS / 2)
    const halfway = (await client.jobs()).jobs.find((j) => j.id === id)!
    expect(halfway.kind).toBe("discovery_refresh")
    expect(halfway.status).toBe("running")
    expect(halfway.progress).toBeGreaterThan(20)
    expect(halfway.progress).toBeLessThan(100)

    vi.setSystemTime(start + DISCOVER_REFRESH_MS + 10)
    const after = await client.discover({ scope: "me" })
    expect(after.refreshing).toBe(false)
    expect(after.computed_at).not.toBeNull()
    // No listening history in the empty household: nothing to go on.
    expect(after.items).toEqual([])
    expect(after.empty_reason).toBe("no_history")
    expect((await client.jobs()).jobs.find((j) => j.id === id)!.status).toBe(
      "done"
    )

    expect(await status(client.refreshDiscover("me"))).toBe(429)
    vi.setSystemTime(start + DISCOVER_REFRESH_COOLDOWN_MS + 1)
    expect(await status(client.refreshDiscover("me"))).toBe(200)
  })

  it("follows a member's household refresh through the feed only", async () => {
    vi.useFakeTimers()
    const start = new Date("2026-12-18T12:00:00Z").getTime()
    vi.setSystemTime(start)
    const store = memoryStore()
    const jordan = sim("demo", { store, role: "member", userId: 2 })
    const admin = sim("demo", { store })
    expect((await jordan.discover({ scope: "household" })).refresh_job).toBe(
      null
    )
    const { id } = await jordan.refreshDiscover("household")
    // Ownerless: members never see it in /api/jobs; admins do.
    expect((await jordan.jobs()).jobs.map((j) => j.id)).not.toContain(id)
    expect((await admin.jobs()).jobs.map((j) => j.id)).toContain(id)

    vi.setSystemTime(start + DISCOVER_REFRESH_MS / 2)
    const halfway = await jordan.discover({ scope: "household" })
    expect(halfway.refreshing).toBe(true)
    expect(halfway.refresh_job).toMatchObject({ id, status: "running" })
    expect(halfway.refresh_job!.progress).toBeGreaterThan(20)
    expect(halfway.refresh_job!.progress).toBeLessThan(100)
    // Another person's own feed isn't affected.
    expect((await jordan.discover({ scope: "me" })).refreshing).toBe(false)

    vi.setSystemTime(start + DISCOVER_REFRESH_MS + 10)
    const done = await jordan.discover({ scope: "household" })
    expect(done.refreshing).toBe(false)
    expect(done.refresh_job).toEqual({ id, status: "done", progress: 100 })
    expect(new Date(done.computed_at!).getTime()).toBeGreaterThan(start)
    // A personal refresh is the member's own job.
    vi.setSystemTime(start + DISCOVER_REFRESH_COOLDOWN_MS + 1)
    const mine = await jordan.refreshDiscover("me")
    expect((await jordan.jobs()).jobs.map((j) => j.id)).toContain(mine.id)
  })

  it("adds and grabs, with approvals for members who need them", async () => {
    const store = memoryStore()
    const admin = sim("demo", { store })
    const jungle = (await admin.discover({ scope: "me" })).items.find(
      (i) => i.name === "Jungle"
    )!
    const added = await admin.discoverAdd(jungle.id)
    expect(added.status).toBe("monitoring")
    expect(added.artist_id).toEqual(expect.any(Number))
    const library = await admin.library()
    expect(library.artists.find((a) => a.name === "Jungle")?.monitored).toBe(
      true
    )
    expect(names((await admin.discover({ scope: "me" })).items)).not.toContain(
      "Jungle"
    )

    const riley = sim("demo", { store, role: "member", userId: 3 })
    const pick = (await riley.discover({ scope: "me" })).items[0]!
    const pending = await riley.discoverAdd(pick.id)
    expect(pending).toEqual({ status: "pending_approval", artist_id: null })
    const approvals = await admin.approvals()
    expect(approvals.items.map((a) => a.title)).toContain(pick.name)
    expect(names((await riley.discover({ scope: "me" })).items)).not.toContain(
      pick.name
    )

    const another = (await riley.discover({ scope: "me" })).items.find(
      (i) => i.name !== "Mild High Club" && i.name !== "SAULT"
    )!
    const grabbed = await riley.discoverGrab(another.id)
    expect(grabbed.status).toBe("pending_approval")
    expect(grabbed.job_id).toEqual(expect.any(Number))
  })

  it("grabs one album, or says there is none", async () => {
    const store = memoryStore()
    const jordan = sim("demo", { store, role: "member", userId: 2 })
    const items = (await jordan.discover({ scope: "me" })).items
    const mhc = items.find((i) => i.name === "Mild High Club")!
    expect(await jordan.discoverGrab(mhc.id)).toEqual({
      status: "no_album",
      artist_id: null,
      job_id: null,
    })
    const other = items.find((i) => i.name === "Jungle")!
    const result = await jordan.discoverGrab(other.id)
    expect(result.status).toBe("queued")
    const job = (await jordan.jobs()).jobs.find((j) => j.id === result.job_id)
    expect(job?.title).toMatch(/^Jungle – /)
  })

  it("answers 409 with the identity conflict for Add and Grab", async () => {
    const store = memoryStore()
    const jordan = sim("demo", { store, role: "member", userId: 2 })
    const phoenix = (await jordan.discover({ scope: "me" })).items.find(
      (i) => i.name === "Phoenix"
    )!
    for (const call of [
      () => jordan.discoverAdd(phoenix.id),
      () => jordan.discoverGrab(phoenix.id),
    ]) {
      const error = await call().catch((e: unknown) => e)
      expect(error).toBeInstanceOf(ApiError)
      expect((error as ApiError).status).toBe(409)
      expect((error as ApiError).message).toBe(IDENTITY_CONFLICT_DETAIL)
      expect(discoverConflict(error)?.tidal).toBe(false)
      expect((error as ApiError).code).toBe("artist_identity_conflict")
    }
    // Nothing was added, and the pick stays in the feed.
    const library = await sim("demo", { store }).library()
    expect(library.artists.some((a) => a.name === "Phoenix")).toBe(false)
    expect(names((await jordan.discover({ scope: "me" })).items)).toContain(
      "Phoenix"
    )
  })

  it("answers 409 to a grab without TIDAL", async () => {
    const store = memoryStore()
    const admin = sim("demo", { store })
    await admin.disconnectTidal("download")
    const item = (await admin.discover({ scope: "me" })).items.find(
      (i) => i.name === "Jungle"
    )!
    const error = await admin.discoverGrab(item.id).catch((e: unknown) => e)
    expect((error as ApiError).status).toBe(409)
    expect(discoverConflict(error)).toEqual({
      detail: "TIDAL isn't connected, so albums can't be grabbed yet.",
      tidal: true,
      code: "tidal_not_connected",
    })
  })

  it("snoozes, dismisses and restores", async () => {
    const client = sim("demo")
    const [first, second] = (await client.discover({ scope: "me" })).items
    const snoozed = await client.discoverSnooze(first!.id, 30)
    expect(new Date(snoozed.until).getTime()).toBeGreaterThan(
      Date.now() + 29 * 86_400_000
    )
    await client.discoverDismiss(second!.id)
    const feed = await client.discover({ scope: "me" })
    expect(names(feed.items)).not.toContain(first!.name)
    expect(names(feed.items)).not.toContain(second!.name)
    expect(feed.empty_reason).toBeNull()
    // Hidden from the household blend too.
    expect(
      names((await client.discover({ scope: "household" })).items)
    ).not.toContain(second!.name)

    const hidden = (await client.discoverFeedback()).items
    expect(hidden).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ name: first!.name, kind: "snoozed" }),
        expect.objectContaining({
          name: second!.name,
          kind: "dismissed",
          until: null,
        }),
        expect.objectContaining({ name: "Phoenix", kind: "dismissed" }),
      ])
    )
    await client.restoreDiscoverFeedback(first!.artist_key)
    expect(names((await client.discover({ scope: "me" })).items)).toContain(
      first!.name
    )
    expect(await status(client.restoreDiscoverFeedback("nobody"))).toBe(404)
    expect(await status(client.discoverSnooze(first!.id, 0))).toBe(422)
  })

  it("saves preferences and validates them", async () => {
    const store = memoryStore()
    const riley = sim("demo", { store, role: "member", userId: 3 })
    const prefs = await riley.discoveryPrefs()
    expect(prefs).toMatchObject({
      auto_add: false,
      needs_approval: true,
      auto_adds_this_week: 0,
    })
    const saved = await riley.updateDiscoveryPrefs({
      auto_add: true,
      min_score: 60,
      weekly_cap: 4,
    })
    expect(saved).toMatchObject({
      auto_add: true,
      min_score: 60,
      weekly_cap: 4,
    })
    for (const bad of [
      { min_score: 101 },
      { min_score: 5.5 },
      { weekly_cap: 21 },
      { weekly_cap: -1 },
    ]) {
      expect(
        await status(riley.updateDiscoveryPrefs(bad)),
        bad.toString()
      ).toBe(422)
    }
    // Admins see and change the same settings.
    const admin = sim("demo", { store })
    expect(await admin.memberDiscoveryPrefs(3)).toMatchObject({
      min_score: 60,
      weekly_cap: 4,
    })
    await admin.updateMemberDiscoveryPrefs(3, { weekly_cap: 1 })
    expect((await riley.discoveryPrefs()).weekly_cap).toBe(1)
    expect(
      (await sim("demo", { store, role: "member", userId: 2 }).discoveryPrefs())
        .auto_adds_this_week
    ).toBe(1)
  })

  it("says when everything is hidden", async () => {
    const client = sim("demo", { role: "member", userId: 3 })
    for (const item of (await client.discover({ scope: "me" })).items) {
      await client.discoverDismiss(item.id)
    }
    const feed = await client.discover({ scope: "me" })
    expect(feed.items).toEqual([])
    expect(feed.empty_reason).toBe("all_hidden")
  })

  it("auto-adds one album per strong pick, up to the cap", async () => {
    vi.useFakeTimers()
    const start = Date.now()
    const store = memoryStore()
    const admin = sim("demo", { store })
    const jordan = sim("demo", { store, role: "member", userId: 2 })
    await jordan.updateDiscoveryPrefs({ min_score: 0, weekly_cap: 3 })
    const jobsBefore = (await jordan.jobs()).jobs.length
    await jordan.refreshDiscover("me")
    vi.setSystemTime(start + DISCOVER_REFRESH_MS + 10)
    await jordan.discover({ scope: "me" })
    // One seeded add this week, so two more fit under the cap of 3.
    expect((await jordan.discoveryPrefs()).auto_adds_this_week).toBe(3)
    const downloads = (await jordan.jobs()).jobs.filter(
      (j) => j.kind === "download" && j.status === "queued"
    )
    expect((await jordan.jobs()).jobs.length).toBe(jobsBefore + 3)
    expect(downloads.length).toBeGreaterThanOrEqual(2)
    // The artists are in the library with one album, but not monitored.
    const library = await admin.library()
    const added = downloads
      .map((j) => j.title.split(" – ")[0]!)
      .filter((name) => !["Glass Animals"].includes(name))
      .slice(0, 2)
    for (const name of added) {
      const artist = library.artists.find((a) => a.name === name)
      expect(artist, name).toBeDefined()
      expect(artist!.monitored, name).toBe(false)
      expect(
        library.albums.filter((b) => b.artist_id === artist!.id)
      ).toHaveLength(1)
    }
  })

  it("sends auto-added albums for approval when a member needs it", async () => {
    vi.useFakeTimers()
    const start = Date.now()
    const store = memoryStore()
    const riley = sim("demo", { store, role: "member", userId: 3 })
    await riley.updateDiscoveryPrefs({
      auto_add: true,
      min_score: 0,
      weekly_cap: 2,
    })
    await riley.refreshDiscover("me")
    vi.setSystemTime(start + DISCOVER_REFRESH_MS + 10)
    await riley.discover({ scope: "me" })
    expect((await riley.discoveryPrefs()).auto_adds_this_week).toBe(2)
    const approvals = (await sim("demo", { store }).approvals()).items.filter(
      (a) => a.user.id === 3
    )
    expect(approvals.filter((a) => a.kind === "download")).toHaveLength(3)
    // Only the seeded artist request; auto-adds never ask to monitor.
    expect(approvals.filter((a) => a.kind === "artist")).toHaveLength(1)
  })

  it("monitors an auto-added artist after enough plays", () => {
    const ds = seedDiscovery("empty")
    ds.autoAdds["2"] = [
      { at: new Date().toISOString(), name: "Jungle", promoted: false },
      { at: new Date().toISOString(), name: "Four Tet", promoted: false },
    ]
    const added: string[] = []
    const host: DiscoveryHost = {
      users: [],
      plays: () =>
        new Map([
          ["Jungle", PROMOTE_PLAYS],
          ["Four Tet", PROMOTE_PLAYS - 1],
        ]),
      owned: () => false,
      needsApproval: () => false,
      addJob: () => 1,
      job: () => null,
      addArtist: (_id, name) => {
        added.push(name)
        return { status: "monitoring", artist_id: 1 }
      },
      grab: () => ({ status: "queued", artist_id: 1, job_id: 1 }),
    }
    advanceDiscovery(ds, [], host)
    advanceDiscovery(ds, [], host)
    expect(added).toEqual(["Jungle"])
    expect(ds.autoAdds["2"]!.map((a) => a.promoted)).toEqual([true, false])
  })
})
