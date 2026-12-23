import { describe, expect, it } from "vitest"

import {
  ApiError,
  createApiClient,
  retryAfterSeconds,
  type Transport,
} from "@/api"
import { previewErrorText } from "@/components/artist-resync"
import { groupByKind, kindCounts } from "@/lib/monitoring"
import {
  createLibraryTransport,
  DEMO_MONITOR_START,
  UNLINKED_DEMO_ARTIST,
  type KeyValueStore,
  type LibrarySimState,
} from "@/demo"

function memoryStore(): KeyValueStore {
  const map = new Map<string, string>()
  return {
    getItem: (k) => map.get(k) ?? null,
    setItem: (k, v) => void map.set(k, v),
  }
}

function sim(seed: "demo" | "empty" = "demo", store = memoryStore()) {
  return {
    store,
    api: createApiClient(createLibraryTransport({ seed, store, key: "k" })),
  }
}

/** Edits the stored simulated library (after it has been seeded). */
function patch(store: KeyValueStore, edit: (s: LibrarySimState) => void) {
  const state = JSON.parse(store.getItem("k")!) as LibrarySimState
  edit(state)
  store.setItem("k", JSON.stringify(state))
}

describe("artist API client", () => {
  it("calls the artist endpoints", async () => {
    const calls: string[] = []
    const transport: Transport = async (path, init) => {
      calls.push(`${init.method} ${path}`)
      return new Response(JSON.stringify({ items: [], total: 0 }))
    }
    const api = createApiClient(transport)
    await api.artists({ q: "a&b" })
    await api.artists({ q: "zep", limit: 8 })
    await api.artists()
    await api.librarySummary()
    await api.artist(7)
    await api.artistTidal(7)
    expect(calls).toEqual([
      "GET /api/library/artists?q=a%26b",
      "GET /api/library/artists?q=zep&limit=8",
      "GET /api/library/artists?",
      "GET /api/library/summary",
      "GET /api/artists/7",
      "GET /api/artists/7/tidal",
    ])
  })
})

describe("demo artist endpoints", () => {
  it("answers every artist by name without a limit", async () => {
    const { api } = sim()
    const all = await api.artists()
    expect(all.total).toBeGreaterThanOrEqual(60)
    expect(all.items).toHaveLength(all.total)
    const names = all.items.map((a) => a.name)
    expect(names).toEqual([...names].sort((a, b) => a.localeCompare(b)))
    expect(new Set(names).size).toBe(names.length)
    // A limit still pages (the global search asks for 8).
    expect((await api.artists({ limit: 8 })).items).toHaveLength(8)
    expect((await api.artists({ offset: all.total, limit: 50 })).items).toEqual(
      []
    )
  })

  it("filters by name on the server and counts owned albums", async () => {
    const { api } = sim()
    const { items, total } = await api.artists({ q: "tame impala" })
    expect(total).toBe(1)
    expect(items[0]).toMatchObject({
      name: "Tame Impala",
      monitored: true,
      cover: "/art/currents.jpg",
    })
    // Currents is owned; Lonerism and The Slow Rush are only wanted.
    expect(items[0]!.albums).toBe(1)
  })

  it("refuses a limit outside 1-100", async () => {
    const { api } = sim()
    await expect(api.artists({ limit: 101 })).rejects.toMatchObject({
      status: 422,
    })
    await expect(api.artists({ limit: 0 })).rejects.toMatchObject({
      status: 422,
    })
  })

  it("returns owned, missing and upcoming releases for one artist", async () => {
    const { api } = sim()
    const [tame] = (await api.artists({ q: "tame impala" })).items
    const detail = await api.artist(tame!.id)
    expect(detail.artist.name).toBe("Tame Impala")
    expect(detail.owned.map((a) => a.title)).toEqual(["Currents"])
    expect(detail.missing.map((a) => a.title).sort()).toEqual([
      "Lonerism",
      "The Slow Rush",
    ])
    const today = new Date()
    const todayISO = `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, "0")}-${String(today.getDate()).padStart(2, "0")}`
    for (const r of detail.upcoming) {
      expect(r.release_date! >= todayISO).toBe(true)
    }
  })

  it("answers 404 for an unknown artist", async () => {
    const { api } = sim()
    const error = await api.artist(99_999).catch((e: unknown) => e)
    expect(error).toBeInstanceOf(ApiError)
    expect((error as ApiError).status).toBe(404)
  })

  it("has TIDAL extras for some artists and a link for every match", async () => {
    const { api } = sim()
    const [tame] = (await api.artists({ q: "tame impala" })).items
    const extras = await api.artistTidal(tame!.id)
    expect(extras.linked).toBe(true)
    expect(extras.bio).toMatch(/Perth/)
    expect(extras.image).toBe("/art/currents.jpg")
    expect(extras.top_tracks.length).toBeGreaterThan(3)
    expect(extras.top_tracks[0]).toMatchObject({
      title: "The Less I Know the Better",
      duration: 216,
    })
    expect(extras.tidal_url).toContain(tame!.tidal_id!)
    // Every link stays a plain https URL; nothing is fetched from TIDAL.
    for (const t of extras.top_tracks) expect(t.url).toMatch(/^https:\/\//)

    const [shelf] = (await api.artists({ q: "amber static" })).items
    expect(await api.artistTidal(shelf!.id)).toMatchObject({
      linked: true,
      bio: null,
      top_tracks: [],
    })
    expect(await api.artistAlbums(shelf!.tidal_id!)).toEqual([])
  })

  it("has one artist without a TIDAL match", async () => {
    const { api } = sim()
    const { items } = await api.artists({ q: UNLINKED_DEMO_ARTIST })
    expect(items[0]).toMatchObject({ tidal_id: null, albums: 1 })
    expect(await api.artistTidal(items[0]!.id)).toEqual({
      linked: false,
      image: null,
      bio: null,
      top_tracks: [],
      tidal_url: null,
    })
  })

  it("answers 400 without the download account and 503 when rate limited", async () => {
    const { api, store } = sim()
    const [tame] = (await api.artists({ q: "tame impala" })).items
    patch(store, (s) => {
      s.providers = s.providers.map((p) =>
        p.provider === "tidal"
          ? { ...p, blocked_until: new Date(Date.now() + 60_000).toISOString() }
          : p
      )
    })
    await expect(api.artistTidal(tame!.id)).rejects.toMatchObject({
      status: 503,
    })
    patch(store, (s) => {
      s.tidal.download = false
    })
    await expect(api.artistTidal(tame!.id)).rejects.toMatchObject({
      status: 400,
    })
    // The library sections never depend on TIDAL.
    expect((await api.artist(tame!.id)).owned).toHaveLength(1)
  })

  it("starts empty in the empty scenario", async () => {
    const { api } = sim("empty")
    expect(await api.artists()).toEqual({ items: [], total: 0 })
  })
})

describe("demo library summary", () => {
  const todayISO = () => {
    const d = new Date()
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`
  }

  it("agrees with the listings it summarizes", async () => {
    const { api } = sim()
    const summary = await api.librarySummary()
    const { items: artists } = await api.artists()
    expect(summary.artists).toEqual({
      total: artists.length,
      monitored: artists.filter((a) => a.monitored).length,
      in_library: artists.filter((a) => a.albums > 0).length,
    })

    const details = await Promise.all(artists.map((a) => api.artist(a.id)))
    const owned = details.flatMap((d) => d.owned)
    expect(summary.albums.owned).toBe(owned.length)
    expect(summary.albums.tracks).toBe(owned.reduce((n, a) => n + a.tracks, 0))
    expect(summary.albums.artists).toBe(summary.artists.in_library)
    expect(
      Object.values(summary.albums.by_kind).reduce((n, k) => n + k, 0)
    ).toBe(owned.length)
    expect(summary.upcoming.total).toBe(
      details.reduce((n, d) => n + d.upcoming.length, 0)
    )
    for (const d of details) {
      for (const r of d.upcoming)
        expect(r.release_date! >= todayISO()).toBe(true)
    }

    const wanted = await api.wanted({ limit: 500 })
    expect(summary.wanted.total).toBe(wanted.total)
    expect(summary.wanted.artists).toBe(
      new Set(wanted.items.map((w) => w.artist_id)).size
    )
    // Buckets count monitored artists' albums by status (not a split of
    // total, so they aren't asserted to add up).
    const monitoredIds = new Set(
      artists.filter((a) => a.monitored).map((a) => a.id)
    )
    const albums = details
      .filter((d) => monitoredIds.has(d.artist.id))
      .flatMap((d) => d.missing)
    const by = (...s: string[]) =>
      albums.filter((a) => s.includes(a.status)).length
    expect(summary.wanted.wanted).toBe(by("wanted", "missing"))
    expect(summary.wanted.queued).toBe(by("queued"))
    expect(summary.wanted.downloading).toBe(by("downloading"))
    expect(summary.wanted.failed).toBe(by("failed"))

    const library = await api.library({ limit: 500 })
    expect(summary.review.open).toBe(library.review_total)
    // The demo has something in every group, so the overview has content.
    expect(summary.wanted.total).toBeGreaterThan(0)
    expect(summary.upcoming.total).toBeGreaterThan(0)
    expect(summary.review.open).toBeGreaterThan(0)
  })

  it("follows changes: a queued download moves to queued", async () => {
    const { api } = sim()
    const before = await api.librarySummary()
    const [tame] = (await api.artists({ q: "tame impala" })).items
    const lonerism = (await api.artist(tame!.id)).missing.find(
      (a) => a.title === "Lonerism"
    )!
    await api.queueDownload(lonerism.tidal_id!)
    const after = await api.librarySummary()
    expect(after.wanted.queued).toBe(before.wanted.queued + 1)
    expect(after.wanted.wanted).toBe(before.wanted.wanted - 1)
  })

  it("is all zeros in the empty scenario", async () => {
    const { api } = sim("empty")
    const summary = await api.librarySummary()
    expect(summary.artists.total).toBe(0)
    expect(summary.albums).toEqual({
      owned: 0,
      tracks: 0,
      artists: 0,
      by_kind: {},
    })
    expect(summary.review.open).toBe(0)
  })
})

describe("artist re-sync", () => {
  const admin = (store = memoryStore(), role: "admin" | "member" = "admin") =>
    createApiClient(
      createLibraryTransport({
        seed: "demo",
        store,
        key: "k",
        role: () => role,
        userId: () => (role === "admin" ? 1 : 2),
      })
    )

  async function tame(api: ReturnType<typeof admin>) {
    const [artist] = (await api.artists({ q: "tame impala" })).items
    return artist!
  }

  it("calls the re-sync endpoints with the preview version", async () => {
    const calls: string[] = []
    const transport: Transport = async (path, init) => {
      calls.push(`${init.method} ${path} ${init.body ?? ""}`.trim())
      return new Response(JSON.stringify({ id: 1 }))
    }
    const api = createApiClient(transport)
    await api.artistResyncPreview(7)
    await api.artistResync(7, "v1")
    expect(calls).toEqual([
      "GET /api/artists/7/resync",
      'POST /api/artists/7/resync {"version":"v1"}',
    ])
  })

  it("previews the owned albums, their folders and the policy", async () => {
    const api = admin()
    const artist = await tame(api)
    const { owned } = await api.artist(artist.id)
    const preview = await api.artistResyncPreview(artist.id)
    expect(preview.albums).toBe(owned.length)
    expect(preview.albums).toBeGreaterThan(0)
    expect(preview.tracks).toBe(owned.reduce((n, a) => n + a.tracks, 0))
    expect(preview.bytes).toBeGreaterThan(0)
    expect(preview.paths).toContain("Tame Impala/Currents (2015)")
    expect(preview.blockers).toEqual([])
    expect(preview.policy).toBe(artist.policy ?? "all")
    expect(preview.release_types).toEqual(artist.release_types)
    // The same state gives the same version.
    expect((await api.artistResyncPreview(artist.id)).version).toBe(
      preview.version
    )
  })

  it("lists at most 50 folders but counts every album", async () => {
    const store = memoryStore()
    const api = admin(store)
    const artist = await tame(api)
    patch(store, (s) => {
      for (let i = 0; i < 60; i++) {
        s.albums.push({
          id: s.nextId++,
          title: `Tape ${i}`,
          artist: "Tame Impala",
          artist_id: artist.id,
          tidal_id: null,
          cover: null,
          date: "2001-01-01",
          kind: "ALBUM",
          status: "present",
          tracks: 10,
          quality: "LOSSLESS",
        })
      }
    })
    const preview = await api.artistResyncPreview(artist.id)
    expect(preview.paths).toHaveLength(50)
    expect(preview.albums).toBeGreaterThan(60)
  })

  it("moves owned albums out, wants them again and queues a job", async () => {
    const api = admin()
    const artist = await tame(api)
    const before = await api.artist(artist.id)
    const { version } = await api.artistResyncPreview(artist.id)
    const { id } = await api.artistResync(artist.id, version)
    const after = await api.artist(artist.id)
    expect(after.owned).toEqual([])
    expect(after.artist.albums).toBe(0)
    // Under "all releases", every owned album with a TIDAL id is wanted again.
    for (const album of before.owned.filter((a) => a.tidal_id)) {
      expect(after.missing.find((a) => a.id === album.id)?.status).toBe(
        "wanted"
      )
    }
    const job = (await api.jobs()).jobs.find((j) => j.id === id)
    expect(job).toMatchObject({ kind: "artist_resync", status: "queued" })
  })

  it("brings nothing old back under future releases only", async () => {
    const store = memoryStore()
    const api = admin(store)
    const artist = await tame(api)
    const before = await api.artist(artist.id)
    patch(store, (s) => {
      s.artists.find((a) => a.id === artist.id)!.policy = "future"
    })
    const preview = await api.artistResyncPreview(artist.id)
    expect(preview.policy).toBe("future")
    await api.artistResync(artist.id, preview.version)
    const after = await api.artist(artist.id)
    expect(after.owned).toEqual([])
    const ownedIds = new Set(before.owned.map((a) => a.id))
    expect(after.missing.filter((a) => ownedIds.has(a.id))).toEqual([])
  })

  it("starts monitoring an artist who wasn't monitored", async () => {
    const store = memoryStore()
    const api = admin(store)
    const artist = await tame(api)
    patch(store, (s) => {
      const a = s.artists.find((x) => x.id === artist.id)!
      a.monitored = false
    })
    expect((await api.artist(artist.id)).artist.monitored).toBe(false)
    const preview = await api.artistResyncPreview(artist.id)
    await api.artistResync(artist.id, preview.version)
    const after = await api.artist(artist.id)
    expect(after.artist).toMatchObject({
      monitored: true,
      policy: preview.policy,
      release_types: preview.release_types,
    })
    // So its wanted albums are on the Wanted list.
    const wanted = await api.wanted({ limit: 500 })
    expect(wanted.items.some((w) => w.title === "Currents")).toBe(true)
  })

  it("answers 409 when the preview is stale", async () => {
    const store = memoryStore()
    const api = admin(store)
    const artist = await tame(api)
    const { version } = await api.artistResyncPreview(artist.id)
    patch(store, (s) => {
      const a = s.albums.find(
        (x) => x.artist_id === artist.id && x.title === "Currents"
      )!
      a.tracks += 1
    })
    const error = await api.artistResync(artist.id, version).catch((e) => e)
    expect(error).toBeInstanceOf(ApiError)
    expect((error as ApiError).status).toBe(409)
    expect((await api.artist(artist.id)).owned.length).toBeGreaterThan(0)
  })

  it("reports blockers and refuses to run while blocked", async () => {
    const store = memoryStore()
    const api = admin(store)
    const artist = await tame(api)
    patch(store, (s) => {
      s.albums.find(
        (x) => x.artist_id === artist.id && x.title === "Lonerism"
      )!.status = "downloading"
    })
    const preview = await api.artistResyncPreview(artist.id)
    expect(preview.blockers).toEqual([
      expect.stringMatching(/still in progress/),
    ])
    const error = await api
      .artistResync(artist.id, preview.version)
      .catch((e) => e)
    expect((error as ApiError).status).toBe(409)
    expect((await api.artist(artist.id)).owned.length).toBeGreaterThan(0)

    const [marigold] = (await api.artists({ q: UNLINKED_DEMO_ARTIST })).items
    expect(
      (await api.artistResyncPreview(marigold!.id)).blockers.join(" ")
    ).toMatch(/isn't matched to a TIDAL artist/)
  })

  it("is admin only", async () => {
    const store = memoryStore()
    const artist = await tame(admin(store))
    const member = admin(store, "member")
    for (const call of [
      () => member.artistResyncPreview(artist.id),
      () => member.artistResync(artist.id, "x"),
    ]) {
      const error = await call().catch((e) => e)
      expect((error as ApiError).status).toBe(403)
    }
  })
})

describe("re-sync preview from TIDAL", () => {
  const api = (store = memoryStore()) =>
    createApiClient(
      createLibraryTransport({
        seed: "demo",
        store,
        key: "k",
        role: () => "admin",
        userId: () => 1,
      })
    )
  const titles = (p: { will_download: { title: string }[] }) =>
    p.will_download.map((d) => d.title)

  async function setup(edit?: (s: LibrarySimState, id: number) => void) {
    const store = memoryStore()
    const client = api(store)
    const [tame] = (await client.artists({ q: "tame impala" })).items
    if (edit) patch(store, (s) => edit(s, tame!.id))
    return { client, store, id: tame!.id }
  }

  it("lists the catalog the policy takes, oldest first", async () => {
    const { client, id } = await setup()
    const preview = await client.artistResyncPreview(id)
    expect(titles(preview)).toEqual([
      "Innerspeaker",
      "Lonerism",
      "Currents",
      "The Slow Rush",
    ])
    expect(preview.will_download[0]).toMatchObject({
      kind: "album",
      release_date: "2010-01-01",
    })
    expect(preview.will_download[0]!.tidal_id).toEqual(expect.any(String))
    expect(preview.not_returning).toEqual([])
  })

  it("albums and albums_eps ignore release types; all follows them", async () => {
    const singlesOnly =
      (policy: string) => (s: LibrarySimState, id: number) => {
        const a = s.artists.find((x) => x.id === id)!
        a.policy = policy
        a.release_types = ["single"]
      }
    for (const policy of ["albums", "albums_eps"]) {
      const { client, id } = await setup(singlesOnly(policy))
      expect((await client.artistResyncPreview(id)).will_download).toHaveLength(
        4
      )
    }
    const { client, id } = await setup(singlesOnly("all"))
    const preview = await client.artistResyncPreview(id)
    expect(preview.will_download).toEqual([])
    expect(preview.not_returning.map((a) => a.title)).toEqual(["Currents"])
  })

  it("future takes only releases after monitoring started", async () => {
    const { client, id } = await setup((s, artistId) => {
      s.artists.find((x) => x.id === artistId)!.policy = "future"
      s.monitoredSince = { [artistId]: "2016-06-01T00:00:00.000Z" }
    })
    const preview = await client.artistResyncPreview(id)
    expect(titles(preview)).toEqual(["The Slow Rush"])
    expect(preview.not_returning.map((a) => a.title)).toEqual(["Currents"])
    // Without a recorded start, the demo counts from DEMO_MONITOR_START.
    const later = await setup((s, artistId) => {
      s.artists.find((x) => x.id === artistId)!.policy = "future"
    })
    expect(DEMO_MONITOR_START > "2020-01-01").toBe(true)
    expect(
      (await later.client.artistResyncPreview(later.id)).will_download
    ).toEqual([])
  })

  it("owned albums TIDAL doesn't have are not returning", async () => {
    const { client, id } = await setup((s, artistId) => {
      s.albums.push({
        id: s.nextId++,
        title: "Bootleg",
        artist: "Tame Impala",
        artist_id: artistId,
        tidal_id: null,
        cover: null,
        date: "2011-01-01",
        kind: "LIVE",
        status: "present",
        tracks: 9,
        quality: "LOSSLESS",
      })
    })
    const preview = await client.artistResyncPreview(id)
    expect(preview.not_returning.map((a) => a.title)).toEqual(["Bootleg"])
    // Confirming drops it for good; Currents is wanted again.
    await client.artistResync(id, preview.version)
    const after = await client.artist(id)
    expect(after.missing.some((a) => a.title === "Bootleg")).toBe(false)
    expect(after.missing.some((a) => a.title === "Currents")).toBe(true)
  })

  it("blocks a folder with other files in it", async () => {
    const client = api()
    const [caribou] = (await client.artists({ q: "caribou" })).items
    const preview = await client.artistResyncPreview(caribou!.id)
    expect(preview.blockers).toEqual([
      expect.stringMatching(/^Caribou\/Suddenly \(2020\) also holds files/),
    ])
    expect(preview.blockers[0]).toContain("liner-notes.pdf")
    const error = await client
      .artistResync(caribou!.id, preview.version)
      .catch((e) => e)
    expect((error as ApiError).status).toBe(409)
  })

  it("answers 503 with Retry-After while TIDAL is busy", async () => {
    const { client, id } = await setup((s) => {
      for (const p of s.providers) {
        if (p.provider === "tidal")
          p.blocked_until = new Date(Date.now() + 90_000).toISOString()
      }
    })
    const error = (await client
      .artistResyncPreview(id)
      .catch((e) => e)) as ApiError
    expect(error.status).toBe(503)
    expect(error.retryAfter).toBeGreaterThan(80)
    expect(error.retryAfter).toBeLessThanOrEqual(90)
    expect(previewErrorText(error)).toBe(
      "TIDAL is busy right now. Try again in about 2 minutes."
    )
  })
})

describe("re-sync display helpers", () => {
  it("reads Retry-After as seconds or a date", () => {
    expect(retryAfterSeconds("30")).toBe(30)
    expect(retryAfterSeconds(null)).toBeUndefined()
    expect(retryAfterSeconds("soon")).toBeUndefined()
    const now = Date.parse("2026-12-23T10:00:00Z")
    expect(retryAfterSeconds("Wed, 23 Dec 2026 10:01:00 GMT", now)).toBe(60)
  })

  it("explains TIDAL errors", () => {
    expect(
      previewErrorText(new ApiError(503, "x", undefined, undefined, 20))
    ).toBe("TIDAL is busy right now. Try again in about 20 seconds.")
    expect(
      previewErrorText(new ApiError(503, "x", undefined, undefined, 3600))
    ).toBe("TIDAL is busy right now. Try again in about 1 hour.")
    expect(previewErrorText(new ApiError(503, "x"))).toBe(
      "TIDAL is busy right now. Try again in a moment."
    )
    expect(previewErrorText(new ApiError(502, "Bad gateway"))).toMatch(
      /^TIDAL didn't answer properly/
    )
    expect(previewErrorText(new ApiError(500, "Boom"))).toBe(
      "Couldn't check what would change: Boom"
    )
  })

  it("groups releases by kind in the usual order", () => {
    const groups = groupByKind([
      { kind: "single", t: 1 },
      { kind: "album", t: 2 },
      { kind: "EP", t: 3 },
      { kind: "album", t: 4 },
      { kind: "mixtape", t: 5 },
    ])
    expect(groups.map((g) => [g.kind, g.items.map((i) => i.t)])).toEqual([
      ["album", [2, 4]],
      ["ep", [3]],
      ["single", [1]],
      ["mixtape", [5]],
    ])
    expect(kindCounts(groups)).toBe("2 albums, 1 EP, 1 single, 1 mixtape")
  })
})
