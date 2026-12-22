import { describe, expect, it } from "vitest"

import { ApiError, createApiClient, type Transport } from "@/api"
import {
  createLibraryTransport,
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
