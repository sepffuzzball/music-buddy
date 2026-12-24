import { QueryClient } from "@tanstack/react-query"
import { describe, expect, it, vi } from "vitest"

import {
  ApiError,
  clearProtectedQueries,
  createApiClient,
  PROTECTED_QUERY_ROOTS,
  queryKeys,
  reviewTotal,
  trackSessionUser,
  type Job,
  type JobsListing,
  type LibraryListing,
  type Session,
  type Transport,
} from "@/api"
import {
  createFakeTransport,
  createLibraryTransport,
  type KeyValueStore,
} from "@/demo"
import {
  libraryKeys,
  mergeLibraryPages,
  nextLibraryOffset,
} from "@/hooks/use-library"
import {
  buildContent,
  buildQueue,
  confidencePercent,
  inLibrary,
  jobActions,
  jobKindLabel,
  jobKindOptions,
  jobsPageFallback,
  jobsRangeLabel,
  jobState,
  matchAlbum,
  numberRuns,
  parseMbid,
  policyLabel,
  qualityLabel,
} from "@/lib/library"

function memoryStore(): KeyValueStore {
  const map = new Map<string, string>()
  return {
    getItem: (k) => map.get(k) ?? null,
    setItem: (k, v) => void map.set(k, v),
  }
}

const jsonResponse = (status: number, body?: unknown) =>
  new Response(body === undefined ? null : JSON.stringify(body), { status })

const MBID = "f7da2770-bf72-3dea-8904-ff6135822724"

function simClient(seed: "demo" | "empty", store = memoryStore()) {
  return createApiClient(createLibraryTransport({ seed, store, key: "k" }))
}

const job = (over: Partial<Job>): Job => ({
  id: 1,
  kind: "download",
  title: "Artist – Title",
  status: "queued",
  progress: 0,
  error: null,
  created_at: "2026-01-01T00:00:00Z",
  finished_at: null,
  ...over,
})

describe("library api client", () => {
  it("builds the M1 routes with CSRF on mutations", async () => {
    const transport = vi.fn<Transport>(async (path) => {
      if (path === "/api/session") {
        const session: Session = {
          user: null,
          csrf: "tok",
          demo: false,
          bootstrap: false,
        }
        return jsonResponse(200, session)
      }
      return jsonResponse(200, { id: 7 })
    })
    const api = createApiClient(transport)
    await api.session()
    await api.library({ q: "tame impala", offset: 100, limit: 50 })
    await api.searchCatalog("a&b")
    await api.artistAlbums("12/3")
    await api.queueDownload("777")
    await api.addArtist("31", "Crumb")
    await api.resolveReview(4, MBID)
    await api.ignoreReview(4)
    await api.reviewFile(4)
    await api.recycleReview(4, { path: "A/B/c d.flac", version: "v1" })
    await api.jobAction(9, "pause")
    await api.disconnectTidal("download")
    await api.connectTidal("personal")
    await api.completeTidal("https://x/cb?code=1")
    await api.importLibrary()

    const calls = transport.mock.calls.slice(1).map(([path, init]) => ({
      path,
      method: init.method,
      csrf: new Headers(init.headers).get("X-CSRF-Token"),
      body: init.body ? JSON.parse(String(init.body)) : undefined,
    }))
    expect(calls).toEqual([
      {
        path: "/api/library?q=tame+impala&offset=100&limit=50",
        method: "GET",
        csrf: null,
        body: undefined,
      },
      {
        path: "/api/catalog?q=a%26b",
        method: "GET",
        csrf: null,
        body: undefined,
      },
      {
        path: "/api/catalog/artists/12%2F3/albums",
        method: "GET",
        csrf: null,
        body: undefined,
      },
      {
        path: "/api/downloads",
        method: "POST",
        csrf: "tok",
        body: { tidal_id: "777" },
      },
      {
        path: "/api/library/artists",
        method: "POST",
        csrf: "tok",
        body: { tidal_id: "31", name: "Crumb" },
      },
      {
        path: "/api/library/review/4",
        method: "PATCH",
        csrf: "tok",
        body: { mbid: MBID },
      },
      {
        path: "/api/library/review/4/ignore",
        method: "POST",
        csrf: "tok",
        body: undefined,
      },
      {
        path: "/api/library/review/4/file",
        method: "GET",
        csrf: null,
        body: undefined,
      },
      {
        path: "/api/library/review/4/recycle",
        method: "POST",
        csrf: "tok",
        body: { path: "A/B/c d.flac", version: "v1" },
      },
      {
        path: "/api/jobs/9/pause",
        method: "POST",
        csrf: "tok",
        body: undefined,
      },
      {
        path: "/api/tidal/download",
        method: "DELETE",
        csrf: "tok",
        body: undefined,
      },
      {
        path: "/api/tidal/connect",
        method: "POST",
        csrf: "tok",
        body: { kind: "personal" },
      },
      {
        path: "/api/tidal/complete",
        method: "POST",
        csrf: "tok",
        body: { redirect: "https://x/cb?code=1" },
      },
      {
        path: "/api/library/import",
        method: "POST",
        csrf: "tok",
        body: undefined,
      },
    ])
  })
})

describe("library mapping", () => {
  it("normalises job states and the controls they allow", () => {
    expect(jobState("RUNNING")).toBe("running")
    expect(jobState("succeeded")).toBe("done")
    expect(jobState("canceled")).toBe("cancelled")
    expect(jobState("mystery")).toBe("queued")
    expect(jobActions("running")).toEqual(["pause", "cancel"])
    expect(jobActions("paused")).toEqual(["resume", "cancel"])
    expect(jobActions("failed")).toEqual(["retry"])
    expect(jobActions("cancelled")).toEqual(["retry"])
    expect(jobActions("done")).toEqual([])
  })

  it("formats confidence, quality and policy", () => {
    expect(confidencePercent(0.714)).toBe(71)
    expect(confidencePercent(64)).toBe(64)
    expect(confidencePercent(140)).toBe(100)
    expect(qualityLabel("HI_RES_LOSSLESS")).toBe("Hi-Res FLAC")
    expect(qualityLabel("LOSSLESS")).toBe("FLAC")
    expect(policyLabel("albums_eps")).toBe("Albums and EPs")
    expect(policyLabel(null)).toBeNull()
  })

  it("accepts an MBID or a MusicBrainz URL and rejects the rest", () => {
    expect(parseMbid(MBID)).toBe(MBID)
    expect(
      parseMbid(` https://musicbrainz.org/release/${MBID.toUpperCase()} `)
    ).toBe(MBID)
    expect(parseMbid("not-a-uuid")).toBeNull()
    expect(parseMbid("")).toBeNull()
  })

  it("splits library albums from wanted and in-flight ones", () => {
    expect(inLibrary({ status: "present" })).toBe(true)
    expect(inLibrary({ status: "wanted" })).toBe(false)
    expect(inLibrary({ status: "downloading" })).toBe(false)
    expect(inLibrary({})).toBe(true)
  })

  it("matches download jobs to albums and orders the queue", () => {
    const albums = [
      {
        id: "a",
        title: "Jinx",
        artist: "Crumb",
        year: 2019,
        art: "/art/jinx.jpg",
        tracks: 10,
        quality: "LOSSLESS",
        genres: [],
      },
    ]
    expect(matchAlbum("Crumb – Jinx", albums)?.id).toBe("a")
    expect(matchAlbum("jinx", albums)?.id).toBe("a")
    expect(matchAlbum("Other – Thing", albums)).toBeUndefined()

    const { queue, history, failed } = buildQueue(
      [
        job({ id: 1, status: "queued", created_at: "2026-01-01T00:00:00Z" }),
        job({
          id: 2,
          title: "Crumb – Jinx",
          status: "running",
          progress: 64,
          created_at: "2026-01-02T00:00:00Z",
        }),
        job({ id: 3, status: "paused" }),
        job({ id: 4, status: "done", finished_at: "2026-01-03T00:00:00Z" }),
        job({ id: 5, status: "failed", error: "HTTP 429" }),
        job({ id: 6, status: "cancelled" }),
        job({ id: 7, kind: "import", status: "running" }),
      ],
      albums
    )
    expect(queue.map((q) => [q.jobId, q.status])).toEqual([
      [2, "downloading"],
      [1, "queued"],
      [3, "paused"],
    ])
    expect(queue[0]).toMatchObject({
      title: "Jinx",
      artist: "Crumb",
      art: "/art/jinx.jpg",
      detail: "Track 7 of 10 · FLAC",
    })
    expect(queue[1]).toMatchObject({ title: "Title", artist: "Artist" })
    expect(history.map((h) => h.jobId)).toEqual([4])
    expect(failed.map((f) => [f.jobId, f.reason, f.cancelled])).toEqual([
      [5, "HTTP 429", false],
      [6, "Cancelled before it finished.", true],
    ])
  })

  it("builds production content from the API only", () => {
    const listing: LibraryListing = {
      artists: [
        { id: 1, name: "Crumb", tidal_id: "9", monitored: true, policy: "all" },
      ],
      albums: [
        {
          id: 2,
          title: "Jinx",
          artist: "Crumb",
          artist_id: 1,
          tidal_id: "77",
          cover: "https://resources.example/cover.jpg",
          date: "2019-06-14",
          kind: "ALBUM",
          status: "present",
          tracks: 10,
          quality: "LOSSLESS",
        },
        {
          id: 3,
          title: "Ice Melt",
          artist: "Crumb",
          artist_id: 1,
          tidal_id: null,
          cover: null,
          date: null,
          kind: "ALBUM",
          status: "wanted",
          tracks: 10,
          quality: "LOSSLESS",
        },
      ],
      review: [
        { id: 5, title: "Kids", artist: "MGMT", album: "OS", confidence: 0.5 },
      ],
      total: 2,
    }
    const content = buildContent({
      demo: false,
      library: listing,
      jobs: { jobs: [], downloads_enabled: false },
    })
    expect(content.library.map((a) => a.title)).toEqual(["Jinx"])
    expect(content.library[0]).toMatchObject({ year: 2019, tidalId: "77" })
    expect(content.recent.map((a) => a.title)).toEqual(["Jinx"])
    expect(content.wanted).toMatchObject([
      { title: "Ice Melt", status: "Not on TIDAL", year: null },
    ])
    expect(content.artists[0]).toMatchObject({
      name: "Crumb",
      albums: 1,
      art: "https://resources.example/cover.jpg",
    })
    expect(content.review[0]!.confidence).toBe(50)
    expect(content.albums).toHaveLength(2)
  })
})

describe("simulated library", () => {
  it("seeds the demo household with a running queue and review items", async () => {
    const api = simClient("demo")
    const [library, jobs, tidal] = await Promise.all([
      api.library(),
      api.jobs(),
      api.tidalStatus(),
    ])
    const content = buildContent({ demo: true, library, jobs })
    expect(
      content.queue.filter((q) => q.status === "downloading")
    ).toHaveLength(1)
    expect(content.queue[0]!.detail).toBe("Track 9 of 13 · Hi-Res FLAC")
    expect(content.recent).toHaveLength(6)
    expect(content.review).toHaveLength(3)
    // Jinx failed; Riley's Outer Peace request was rejected (no retry).
    expect(content.failed).toHaveLength(2)
    expect(content.failed.filter((f) => f.rejected)).toHaveLength(1)
    expect(content.wanted.map((w) => w.title)).toContain("Lonerism")
    // Demo albums keep their rich sample details for the album dialog.
    expect(content.albums.find((a) => a.id === "currents")?.label).toBe(
      "Modular Recordings"
    )
    expect(tidal).toEqual({ personal: true, download: true, configured: true })
  })

  it("queues a catalog album once", async () => {
    const api = simClient("demo")
    const { albums } = await api.searchCatalog("volcano")
    const volcano = albums[0]!
    expect(volcano).toMatchObject({ title: "Volcano", artist: "Jungle" })
    const { id } = await api.queueDownload(volcano.id)
    const { jobs } = await api.jobs()
    expect(jobs.find((j) => j.id === id)).toMatchObject({
      kind: "download",
      status: "queued",
      title: "Jungle – Volcano",
    })
    const library = await api.library({ q: "volcano" })
    expect(library.albums[0]).toMatchObject({ status: "queued" })
    await expect(api.queueDownload(volcano.id)).rejects.toMatchObject({
      status: 409,
    })
  })

  it("monitoring an artist fills the wanted list", async () => {
    const api = simClient("demo")
    const { artists } = await api.searchCatalog("jungle")
    await api.addArtist(artists[0]!.id, "Jungle")
    const library = await api.library({ q: "jungle" })
    expect(library.artists[0]).toMatchObject({
      name: "Jungle",
      monitored: true,
    })
    await expect(api.addArtist(artists[0]!.id, "Jungle")).rejects.toMatchObject(
      {
        status: 409,
      }
    )
  })

  it("adds an artist with the chosen policy and release types", async () => {
    const api = simClient("demo")
    const { artists } = await api.searchCatalog("jungle")
    await expect(
      api.addArtist(artists[0]!.id, "Jungle", {
        policy: "future",
        release_types: ["album", "live"],
      })
    ).resolves.toMatchObject({ id: expect.any(Number) })
    const library = await api.library({ q: "jungle" })
    expect(library.artists).toHaveLength(1)
    expect(library.artists[0]).toMatchObject({
      tidal_id: artists[0]!.id,
      monitored: true,
      policy: "future",
      release_types: ["album", "live"],
    })
    // Omitted fields keep the defaults.
    await api.addArtist("9001", "Floating Points")
    expect((await api.library({ q: "floating" })).artists[0]).toMatchObject({
      policy: "all",
      release_types: ["album", "ep", "single"],
    })
    await expect(
      api.addArtist("9002", "Nobody", { release_types: [] })
    ).rejects.toMatchObject({ status: 422 })
  })

  /** Puts library artists without a TIDAL id (e.g. imported) in the store. */
  async function withUnlinked(store: KeyValueStore, ...names: string[]) {
    await simClient("demo", store).library()
    const raw = JSON.parse(store.getItem("k")!) as {
      artists: LibraryListing["artists"]
      nextId: number
    }
    const ids = names.map((name) => {
      const id = raw.nextId++
      raw.artists.push({
        id,
        name,
        tidal_id: null,
        monitored: false,
        policy: "all",
        release_types: ["album", "ep", "single"],
      })
      return id
    })
    store.setItem("k", JSON.stringify(raw))
    return ids
  }

  const named = async (api: ReturnType<typeof simClient>, name: string) =>
    (await api.library({ q: name })).artists.filter(
      (a) => a.name.toLowerCase() === name.toLowerCase()
    )

  it("links a same-name library artist without a TIDAL id", async () => {
    const store = memoryStore()
    const [id] = await withUnlinked(store, "Floating Points")
    const api = simClient("demo", store)
    await expect(
      api.addArtist("4242", "floating points", { policy: "albums" })
    ).resolves.toEqual({ id })
    expect(await named(api, "Floating Points")).toEqual([
      expect.objectContaining({
        id,
        name: "Floating Points",
        tidal_id: "4242",
        monitored: true,
        policy: "albums",
      }),
    ])
  })

  it("refuses to guess between several unlinked same-name artists", async () => {
    const store = memoryStore()
    await withUnlinked(store, "Floating Points", "FLOATING POINTS")
    const api = simClient("demo", store)
    await expect(
      api.addArtist("4242", "Floating Points")
    ).rejects.toMatchObject({
      status: 409,
      message: expect.stringContaining(
        "Several library artists are named Floating Points. An admin can use Match on TIDAL on the correct row in Library > Artists."
      ),
    })
    expect(await named(api, "Floating Points")).toHaveLength(2)
  })

  it("keeps a member's chosen policy through approval", async () => {
    const store = memoryStore()
    const [id] = await withUnlinked(store, "Floating Points")
    const as = (role: "admin" | "member", userId: number) =>
      createApiClient(
        createLibraryTransport({
          seed: "demo",
          store,
          key: "k",
          role: () => role,
          userId: () => userId,
        })
      )
    // Demo member 3 needs approval.
    const member = as("member", 3)
    const admin = as("admin", 1)
    await expect(
      member.addArtist("4242", "Floating Points", {
        policy: "albums_eps",
        release_types: ["album"],
      })
    ).resolves.toMatchObject({ status: "pending_approval" })
    expect((await named(admin, "Floating Points"))[0]).toMatchObject({
      monitored: false,
      tidal_id: null,
    })
    const approval = (await admin.approvals()).items.find(
      (a) => a.title === "Floating Points"
    )!
    await admin.decideApproval(approval.id, "approve")
    expect(await named(admin, "Floating Points")).toEqual([
      expect.objectContaining({
        id,
        tidal_id: "4242",
        monitored: true,
        policy: "albums_eps",
        release_types: ["album"],
      }),
    ])
  })

  it("walks a job through pause, resume, cancel and retry", async () => {
    const api = simClient("demo")
    const running = (await api.jobs()).jobs.find(
      (j) => j.kind === "download" && j.status === "running"
    )!
    const status = async () =>
      (await api.jobs()).jobs.find((j) => j.id === running.id)!.status
    await api.jobAction(running.id, "pause")
    expect(await status()).toBe("paused")
    await expect(api.jobAction(running.id, "pause")).rejects.toEqual(
      new ApiError(409, "A paused job can't pause")
    )
    await api.jobAction(running.id, "resume")
    expect(await status()).toBe("queued")
    await api.jobAction(running.id, "cancel")
    expect(await status()).toBe("cancelled")
    await api.jobAction(running.id, "retry")
    expect(await status()).toBe("queued")
  })

  it("validates review matches", async () => {
    const api = simClient("demo")
    const { review } = await api.library()
    await expect(
      api.resolveReview(review[0]!.id, "nope")
    ).rejects.toMatchObject({
      status: 422,
    })
    await api.resolveReview(review[0]!.id, MBID)
    expect((await api.library()).review).toHaveLength(review.length - 1)
  })

  it("ignores a review track without touching anything else", async () => {
    const store = memoryStore()
    const api = simClient("demo", store)
    const { review, total } = await api.library()
    await expect(api.ignoreReview(review[0]!.id)).resolves.toEqual({
      id: review[0]!.id,
    })
    const after = await api.library()
    expect(after.review.map((r) => r.id)).toEqual(
      review.slice(1).map((r) => r.id)
    )
    expect(after.total).toBe(total)
    await expect(api.ignoreReview(review[0]!.id)).rejects.toMatchObject({
      status: 404,
    })
    // Persists for the next client on the same session store.
    expect((await simClient("demo", store).library()).review).toHaveLength(
      review.length - 1
    )
  })

  it("recycles a review file only with the path and version just read", async () => {
    const store = memoryStore()
    const api = simClient("demo", store)
    const { review } = await api.library()
    const kids = review.find((r) => r.title === "Kids")!
    const file = await api.reviewFile(kids.id)
    expect(file.path).toBe("MGMT/Oracular Spectacular/Kids.flac")
    expect(file.version).toEqual(expect.any(String))
    // Looking again gives the same answer and changes nothing.
    expect(await api.reviewFile(kids.id)).toEqual(file)
    expect((await api.library()).review).toHaveLength(review.length)

    await expect(
      api.recycleReview(kids.id, { ...file, version: "stale" })
    ).rejects.toMatchObject({ status: 409 })
    await expect(
      api.recycleReview(kids.id, { ...file, path: "MGMT/other.flac" })
    ).rejects.toMatchObject({ status: 409 })
    expect((await api.library()).review).toHaveLength(review.length)

    await expect(api.recycleReview(kids.id, file)).resolves.toEqual({
      id: kids.id,
    })
    expect(
      (await simClient("demo", store).library()).review.map((r) => r.id)
    ).not.toContain(kids.id)
    await expect(api.reviewFile(kids.id)).rejects.toMatchObject({
      status: 404,
    })
  })

  it("keeps review files and actions admin only", async () => {
    const store = memoryStore()
    const as = (role: "admin" | "member") =>
      createApiClient(
        createLibraryTransport({
          seed: "demo",
          store,
          key: "k",
          role: () => role,
        })
      )
    const member = as("member")
    const { review } = await member.library()
    const id = review[0]!.id
    const file = await as("admin").reviewFile(id)
    await expect(member.reviewFile(id)).rejects.toMatchObject({ status: 403 })
    await expect(member.ignoreReview(id)).rejects.toMatchObject({
      status: 403,
    })
    await expect(member.recycleReview(id, file)).rejects.toMatchObject({
      status: 403,
    })
    expect((await member.library()).review).toHaveLength(review.length)
  })

  it("starts empty and fills after linking TIDAL and importing", async () => {
    const store = memoryStore()
    const api = simClient("empty", store)
    expect((await api.library()).total).toBe(0)
    await expect(api.searchCatalog("tame")).rejects.toMatchObject({
      status: 409,
    })
    expect((await api.jobs()).downloads_enabled).toBe(false)

    await expect(api.completeTidal("x?code=1")).rejects.toMatchObject({
      status: 409,
    })
    const { url } = await api.connectTidal("download")
    await expect(api.completeTidal("https://nothing")).rejects.toMatchObject({
      status: 422,
    })
    await api.completeTidal(url)
    expect(await api.tidalStatus()).toMatchObject({ download: true })
    expect((await api.jobs()).downloads_enabled).toBe(true)

    await api.importLibrary()
    const listing = await api.library()
    expect(listing.total).toBeGreaterThan(10)
    expect(listing.review.length).toBeGreaterThan(0)

    // State persists in the store for the next client (another page load).
    const again = simClient("empty", store)
    expect((await again.library()).total).toBe(listing.total)
  })

  it("pages the library listing", async () => {
    const api = simClient("demo")
    const first = await api.library({ limit: 5 })
    const second = await api.library({ offset: 5, limit: 5 })
    expect(first.albums).toHaveLength(5)
    expect(second.albums[0]!.id).not.toBe(first.albums[0]!.id)
    expect(first.total).toBe(second.total)
  })
})

describe("fake transport library routes", () => {
  const signedIn = (userId: number | null) => {
    const store = memoryStore()
    store.setItem(
      "musicbuddy.fake-state",
      JSON.stringify({ userId, themes: {} })
    )
    return store
  }

  it("requires a session and admin rights for admin routes", async () => {
    const out = createApiClient(
      createFakeTransport({
        store: signedIn(null),
        scenario: "empty",
        latencyMs: 0,
      })
    )
    await expect(out.library()).rejects.toMatchObject({ status: 401 })

    const member = createApiClient(
      createFakeTransport({
        store: signedIn(2),
        scenario: "empty",
        latencyMs: 0,
      })
    )
    await member.session()
    expect((await member.library()).total).toBe(0)
    await expect(member.importLibrary()).rejects.toMatchObject({ status: 403 })
  })

  it("serves the empty scenario through the production code path", async () => {
    const api = createApiClient(
      createFakeTransport({
        store: signedIn(1),
        scenario: "empty",
        latencyMs: 0,
      })
    )
    await api.session()
    await api.importLibrary()
    const { jobs } = await api.jobs()
    expect(jobs[0]).toMatchObject({ kind: "import", status: "done" })
  })
})

describe("identity-scoped query keys", () => {
  const fill = (client: QueryClient, key: readonly unknown[]) =>
    client.setQueryData(key, { cached: true })

  const seeded = () => {
    const client = new QueryClient()
    fill(client, queryKeys.session)
    fill(client, queryKeys.version)
    for (const userId of [1, 2]) {
      fill(client, queryKeys.users(userId))
      fill(client, libraryKeys.tidal("demo", userId))
      fill(client, libraryKeys.jobs("demo", userId))
      fill(client, [...libraryKeys.library("live", userId), "snapshot"])
      fill(client, libraryKeys.catalog("demo", userId, "jungle"))
      fill(client, libraryKeys.artistAlbums("demo", userId, "3100"))
    }
    return client
  }
  const keys = (client: QueryClient) =>
    client
      .getQueryCache()
      .getAll()
      .map((q) => q.queryKey)

  it("puts the user id in every protected key", () => {
    expect(libraryKeys.jobs("demo", 1)).not.toEqual(libraryKeys.jobs("demo", 2))
    const protectedKeys = keys(seeded()).filter((k) =>
      PROTECTED_QUERY_ROOTS.includes(String(k[0]))
    )
    expect(protectedKeys).toHaveLength(12)
    for (const key of protectedKeys) expect([1, 2]).toContain(key[1])
  })

  it("clears every protected query but keeps session and version", async () => {
    const client = seeded()
    await clearProtectedQueries(client)
    expect(keys(client)).toEqual([queryKeys.session, queryKeys.version])
  })

  it("keeps the current user's queries when asked to", async () => {
    const client = seeded()
    await clearProtectedQueries(client, 2)
    const left = keys(client).filter((k) =>
      PROTECTED_QUERY_ROOTS.includes(String(k[0]))
    )
    expect(left).toHaveLength(6)
    expect(left.every((k) => k[1] === 2)).toBe(true)
  })

  it("cancels in-flight protected fetches", async () => {
    const client = new QueryClient()
    let aborted = false
    void client
      .fetchQuery({
        queryKey: libraryKeys.jobs("live", 1),
        queryFn: ({ signal }) =>
          new Promise((_, reject) => {
            signal.addEventListener("abort", () => {
              aborted = true
              reject(new Error("aborted"))
            })
          }),
      })
      .catch(() => undefined)
    await clearProtectedQueries(client)
    expect(aborted).toBe(true)
    expect(keys(client)).toEqual([])
  })

  it("clears only when the session's user changes", async () => {
    const client = seeded()
    expect(trackSessionUser(client, 1)).toBe(false)
    expect(trackSessionUser(client, 1)).toBe(false)
    expect(keys(client)).toHaveLength(14)

    expect(trackSessionUser(client, 2)).toBe(true)
    await vi.waitFor(() => expect(keys(client)).toHaveLength(8))
    expect(keys(client).some((k) => k[1] === 1 && k[0] !== "session")).toBe(
      false
    )

    // Signing out (null) drops the rest too.
    expect(trackSessionUser(client, null)).toBe(true)
    await vi.waitFor(() =>
      expect(keys(client)).toEqual([queryKeys.session, queryKeys.version])
    )
  })
})

describe("library paging", () => {
  async function pageThrough(pageSize: number) {
    const api = createApiClient(
      createLibraryTransport({
        seed: "backlog",
        store: memoryStore(),
        key: "k",
      })
    )
    const pages: LibraryListing[] = []
    const params: number[] = []
    let offset: number | undefined = 0
    const seen: ReturnType<typeof mergeLibraryPages>[] = []
    while (offset !== undefined) {
      params.push(offset)
      pages.push(await api.library({ offset, limit: pageSize }))
      seen.push(mergeLibraryPages(pages))
      offset = nextLibraryOffset(pages, params, pageSize)
    }
    return { pages, params, seen }
  }

  it("keeps fetching review after the albums run out", async () => {
    const { pages, params, seen } = await pageThrough(2)
    // backlog: 3 albums, 7 review rows.
    expect(pages[0]).toMatchObject({ total: 3, review_total: 7 })
    expect(params).toEqual([0, 2, 4, 6])
    expect(seen.map((s) => [s.albums.length, s.review.length])).toEqual([
      [2, 2],
      [3, 4],
      [3, 6],
      [3, 7],
    ])
    expect(seen.map((s) => [s.moreAlbums, s.moreReview])).toEqual([
      [true, true],
      [false, true],
      [false, true],
      [false, false],
    ])
  })

  it("stops on one page when everything fits", async () => {
    const { params, seen } = await pageThrough(100)
    expect(params).toEqual([0])
    expect(seen[0]).toMatchObject({ moreAlbums: false, moreReview: false })
  })

  it("treats a missing review_total as the rows in hand", () => {
    const page: LibraryListing = {
      artists: [],
      albums: [],
      review: [{ id: 1, title: "t", artist: "a", album: "b", confidence: 0.5 }],
      total: 0,
    }
    expect(reviewTotal(page)).toBe(1)
    expect(nextLibraryOffset([page], [0], 1)).toBeUndefined()
    expect(mergeLibraryPages([page])).toMatchObject({
      review_total: 1,
      moreReview: false,
    })
  })

  it("stops on an empty page even if a total says otherwise", () => {
    const page: LibraryListing = {
      artists: [],
      albums: [],
      review: [],
      total: 5,
      review_total: 5,
    }
    expect(nextLibraryOffset([page], [0])).toBeUndefined()
  })
})

describe("fake transport accounts", () => {
  it("lets a member sign in and only see their own jobs", async () => {
    const store = memoryStore()
    const api = createApiClient(
      createFakeTransport({ store, scenario: "empty", latencyMs: 0 })
    )
    await api.session()
    await api.bootstrapLogin("admin", "pw")
    await api.session()
    await api.importLibrary()
    expect((await api.jobs()).jobs).toHaveLength(1)

    await api.logout()
    await expect(api.bootstrapLogin("nobody", "pw")).rejects.toMatchObject({
      status: 401,
    })
    await api.bootstrapLogin("jordan", "pw")
    const session = await api.session()
    expect(session.user).toMatchObject({ id: 2, role: "member" })
    expect((await api.jobs()).jobs).toEqual([])
  })

  it("never leaks the owner field", async () => {
    const api = createApiClient(
      createLibraryTransport({
        seed: "demo",
        store: memoryStore(),
        key: "k",
        role: () => "admin",
        userId: () => 1,
      })
    )
    const { jobs } = await api.jobs()
    expect(jobs.length).toBeGreaterThan(0)
    for (const j of jobs) expect(j).not.toHaveProperty("user_id")
  })
})

/** A demo-seeded store with `extra` more admin download jobs in it. */
async function seededStore(extra: number, owner?: number) {
  const store = memoryStore()
  await simClient("demo", store).jobs()
  const state = JSON.parse(store.getItem("k")!) as {
    nextId: number
    jobs: (Job & { user_id?: number })[]
  }
  for (let i = 0; i < extra; i++) {
    state.jobs.push({
      ...job({
        id: state.nextId++,
        kind: "metadata_verify",
        title: `Old verify ${i + 1}`,
        status: "done",
        progress: 100,
        // Older than every seeded job, newest first.
        created_at: new Date(
          Date.UTC(2020, 0, 1, 0, 0, 0) - i * 60_000
        ).toISOString(),
      }),
      ...(owner ? { user_id: owner } : {}),
    })
  }
  store.setItem("k", JSON.stringify(state))
  return store
}

const roleClient = (
  store: KeyValueStore,
  role: "admin" | "member",
  userId: number
) =>
  createApiClient(
    createLibraryTransport({
      seed: "demo",
      store,
      key: "k",
      role: () => role,
      userId: () => userId,
    })
  )

describe("jobs paging", () => {
  it("keeps the unpaged route and builds the paged one", async () => {
    const transport = vi.fn<Transport>(async () =>
      jsonResponse(200, { jobs: [], downloads_enabled: true })
    )
    const api = createApiClient(transport)
    await api.jobs()
    await api.jobsPage({ kind: "download", offset: 25, limit: 25 })
    await api.jobsPage({ offset: 0, limit: 25 })
    expect(transport.mock.calls.map(([path]) => path)).toEqual([
      "/api/jobs",
      "/api/jobs?kind=download&limit=25&offset=25",
      "/api/jobs?limit=25&offset=0",
    ])
  })

  it("pages the simulated jobs newest first with a total and every type", async () => {
    const store = await seededStore(40)
    const api = roleClient(store, "admin", 1)
    const all = await api.jobs()
    const first = await api.jobsPage({ offset: 0, limit: 25 })
    const second = await api.jobsPage({ offset: 25, limit: 25 })
    expect(first.total).toBe(all.jobs.length)
    expect(all.jobs.length).toBeGreaterThan(50)
    expect(first.jobs).toHaveLength(25)
    expect(second.jobs).toHaveLength(25)
    expect([...first.jobs, ...second.jobs].map((j) => j.id)).toEqual(
      all.jobs.slice(0, 50).map((j) => j.id)
    )
    const created = all.jobs.map((j) => j.created_at)
    expect(created).toEqual([...created].sort().reverse())
    // The unpaged listing still answers with every job.
    expect(all.total).toBe(all.jobs.length)
    expect(first.kinds).toEqual(
      expect.arrayContaining(["download", "import", "metadata_verify"])
    )
    expect(first.kinds).toEqual([...first.kinds!].sort())
    // Past the end: an empty page, but the total still says how many.
    const beyond = await api.jobsPage({ offset: 500, limit: 25 })
    expect(beyond).toMatchObject({ jobs: [], total: all.jobs.length })
  })

  it("filters by exact type without narrowing the type list", async () => {
    const store = await seededStore(30)
    const api = roleClient(store, "admin", 1)
    const page = await api.jobsPage({ kind: "metadata_verify", limit: 25 })
    expect(page.total).toBe(31)
    expect(page.jobs).toHaveLength(25)
    expect(new Set(page.jobs.map((j) => j.kind))).toEqual(
      new Set(["metadata_verify"])
    )
    expect(page.kinds).toContain("download")
    const none = await api.jobsPage({ kind: "METADATA_VERIFY", limit: 25 })
    expect(none).toMatchObject({ jobs: [], total: 0 })
  })

  it("rejects out-of-range paging", async () => {
    const api = roleClient(memoryStore(), "admin", 1)
    await expect(api.jobsPage({ limit: 0 })).rejects.toMatchObject({
      status: 422,
    })
    await expect(api.jobsPage({ limit: 101 })).rejects.toMatchObject({
      status: 422,
    })
    await expect(api.jobsPage({ offset: -1, limit: 5 })).rejects.toMatchObject({
      status: 422,
    })
  })

  it("scopes totals and types to a member's own jobs", async () => {
    const store = await seededStore(30)
    const jordan = roleClient(store, "member", 2)
    const page: JobsListing = await jordan.jobsPage({ limit: 25 })
    // The admin's 30 extra jobs and seeded history stay out of view.
    expect(page.total).toBe(page.jobs.length)
    expect(page.jobs.length).toBeGreaterThan(0)
    expect(page.jobs.every((j) => j.kind === "download")).toBe(true)
    expect(page.kinds).toEqual(["download"])
    expect(
      await jordan.jobsPage({ kind: "metadata_verify", limit: 25 })
    ).toMatchObject({ jobs: [], total: 0, kinds: ["download"] })
    for (const j of page.jobs) expect(j).not.toHaveProperty("user_id")
  })

  it("labels ranges, types and pages", () => {
    expect(jobsRangeLabel(0, 25, 60)).toBe("1–25 of 60")
    expect(jobsRangeLabel(50, 10, 60)).toBe("51–60 of 60")
    expect(jobsRangeLabel(0, 0, 0)).toBe("0 of 0")
    expect(jobKindLabel("discography_sync")).toBe("Discography sync")
    expect(jobKindLabel("DOWNLOAD")).toBe("Download")
    expect(
      jobKindOptions(["link_health", "download"], "recycle_purge").map(
        (o) => o.label
      )
    ).toEqual(["Download", "Link health", "Recycle purge"])
  })

  it("steps back from a page that was pruned empty", () => {
    expect(jobsPageFallback(0, 0, 0)).toBeNull()
    expect(jobsPageFallback(25, 3, 28)).toBeNull()
    // Page 3 emptied and only 30 left: go to page 2.
    expect(jobsPageFallback(50, 0, 30)).toBe(25)
    // Everything gone: back to the first page.
    expect(jobsPageFallback(75, 0, 0)).toBe(0)
    // A server that claims more but answers nothing never loops forward.
    expect(jobsPageFallback(50, 0, 80)).toBe(25)
  })
})

describe("job runs", () => {
  const run = (attempt: number, minute: number) => ({
    attempt,
    started_at: `2026-01-01T00:${String(minute).padStart(2, "0")}:00Z`,
  })

  it("numbers runs by position and flags only a drop back to 1", () => {
    const numbered = numberRuns([
      run(1, 0),
      run(2, 1),
      run(1, 5),
      run(2, 6),
      run(1, 9),
    ])
    expect(numbered.map((r) => r.number)).toEqual([1, 2, 3, 4, 5])
    expect(numbered.map((r) => r.restarted)).toEqual([
      false,
      false,
      true,
      false,
      true,
    ])
    const keys = numbered.map((r) => r.key)
    expect(new Set(keys).size).toBe(keys.length)
  })

  it("doesn't call repeated attempt numbers a restart", () => {
    // Provider or quota deferrals and worker shutdowns repeat a number.
    const deferred = numberRuns([run(1, 0), run(1, 3), run(2, 4), run(2, 7)])
    expect(deferred.map((r) => r.number)).toEqual([1, 2, 3, 4])
    expect(deferred.map((r) => r.restarted)).toEqual([
      false,
      false,
      false,
      false,
    ])
    // Only a strict drop back to 1 counts, not 3 → 2.
    expect(
      numberRuns([run(2, 0), run(3, 1), run(2, 2), run(1, 3)]).map(
        (r) => r.restarted
      )
    ).toEqual([false, false, false, true])
    const keys = deferred.map((r) => r.key)
    expect(new Set(keys).size).toBe(keys.length)
  })

  it("restarts the simulated attempt count after a retry", async () => {
    const store = memoryStore()
    const api = roleClient(store, "admin", 1)
    const { jobs } = await api.jobs()
    const sync = jobs.find((j) => j.kind === "discography_sync")!
    const { items } = await api.jobRuns(sync.id)
    expect(items.map((r) => r.attempt)).toEqual([1, 2, 1])
    expect(items.at(-1)!.status).toBe("running")
    const started = items.map((r) => r.started_at)
    expect(started).toEqual([...started].sort())
    expect(sync.warnings!.length).toBeGreaterThan(1)

    // Jinx failed after three tries, with a warning from the last one.
    const jinx = jobs.find((j) => j.title.includes("Jinx"))!
    expect((await api.jobRuns(jinx.id)).items.map((r) => r.attempt)).toEqual([
      1, 2, 3,
    ])
    const edit = (change: (job: Job) => void) => {
      const state = JSON.parse(store.getItem("k")!) as { jobs: Job[] }
      change(state.jobs.find((j) => j.id === jinx.id)!)
      store.setItem("k", JSON.stringify(state))
    }
    edit((j) => (j.warnings = ["Track 4 was only available in 16-bit."]))
    await api.jobAction(jinx.id, "retry")
    // Like the server, a retry clears the job's counter, start and warnings.
    expect((await api.jobs()).jobs.find((j) => j.id === jinx.id)).toMatchObject(
      { status: "queued", attempts: 0, started_at: null, warnings: [] }
    )

    // The worker picks it up now.
    const startedNow = new Date().toISOString()
    edit((j) => {
      j.status = "running"
      j.started_at = startedNow
    })
    const after = (await api.jobRuns(jinx.id)).items
    expect(after.map((r) => r.attempt)).toEqual([1, 2, 3, 1])
    expect(after.at(-1)!.started_at).toBe(startedNow)
    const afterStarts = after.map((r) => r.started_at)
    expect(afterStarts).toEqual([...afterStarts].sort())
    expect(numberRuns(after).map((r) => [r.number, r.restarted])).toEqual([
      [1, false],
      [2, false],
      [3, false],
      [4, true],
    ])
    const listed = (await api.jobs()).jobs.find((j) => j.id === jinx.id)!
    expect(listed).not.toHaveProperty("retry_base")
  })
})
