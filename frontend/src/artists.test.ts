import { describe, expect, it } from "vitest"

import {
  ApiError,
  createApiClient,
  type ArtistListing,
  type LibraryArtistSummary,
  type Transport,
} from "@/api"
import {
  createLibraryTransport,
  UNLINKED_DEMO_ARTIST,
  type KeyValueStore,
  type LibrarySimState,
} from "@/demo"
import {
  ARTISTS_PAGE_SIZE,
  mergeArtistPages,
  nextArtistsOffset,
} from "@/hooks/use-library"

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

const row = (id: number): LibraryArtistSummary => ({
  id,
  name: `Artist ${id}`,
  tidal_id: null,
  mbid: null,
  monitored: false,
  policy: "all",
  release_types: ["album"],
  albums: 0,
  cover: null,
})

const page = (ids: number[], total: number): ArtistListing => ({
  items: ids.map(row),
  total,
})

describe("artist paging", () => {
  it("asks for the next page until the total is in hand", () => {
    const first = page([1, 2], 5)
    expect(nextArtistsOffset([first], [0], 2)).toBe(2)
    expect(nextArtistsOffset([first, page([3, 4], 5)], [0, 2], 2)).toBe(4)
    expect(
      nextArtistsOffset([first, page([3, 4], 5), page([5], 5)], [0, 2, 4], 2)
    ).toBeUndefined()
  })

  it("stops on an empty page even when the total claims more", () => {
    expect(
      nextArtistsOffset([page([1, 2], 9), page([], 9)], [0, 2], 2)
    ).toBeUndefined()
    expect(nextArtistsOffset([], [])).toBeUndefined()
  })

  it("uses the Artists tab page size by default", () => {
    expect(ARTISTS_PAGE_SIZE).toBe(50)
    expect(nextArtistsOffset([page([1], 60)], [0])).toBe(50)
  })

  it("merges pages by id and never shows more than the total", () => {
    const merged = mergeArtistPages([page([1, 2], 3), page([2, 3, 4], 3)])
    expect(merged.items.map((a) => a.id)).toEqual([1, 2, 3, 4])
    expect(merged.total).toBe(4)
  })
})

describe("artist API client", () => {
  it("calls the artist endpoints", async () => {
    const calls: string[] = []
    const transport: Transport = async (path, init) => {
      calls.push(`${init.method} ${path}`)
      return new Response(JSON.stringify({ items: [], total: 0 }))
    }
    const api = createApiClient(transport)
    await api.artists({ q: "a&b", offset: 50, limit: 50 })
    await api.artist(7)
    await api.artistTidal(7)
    expect(calls).toEqual([
      "GET /api/library/artists?q=a%26b&offset=50&limit=50",
      "GET /api/artists/7",
      "GET /api/artists/7/tidal",
    ])
  })
})

describe("demo artist endpoints", () => {
  it("pages 60+ artists by name with a total", async () => {
    const { api } = sim()
    const first = await api.artists({ offset: 0, limit: 50 })
    expect(first.total).toBeGreaterThanOrEqual(60)
    expect(first.items).toHaveLength(50)
    const second = await api.artists({ offset: 50, limit: 50 })
    expect(second.items).toHaveLength(first.total - 50)
    const names = [...first.items, ...second.items].map((a) => a.name)
    expect(names).toEqual([...names].sort((a, b) => a.localeCompare(b)))
    expect(new Set(names).size).toBe(names.length)
    expect(
      (await api.artists({ offset: first.total, limit: 50 })).items
    ).toEqual([])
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
