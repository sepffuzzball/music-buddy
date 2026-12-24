import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { createElement } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { describe, expect, it, vi } from "vitest"

import {
  ApiError,
  createApiClient,
  queryKeys,
  retryAfterSeconds,
  type Session,
  type Transport,
} from "@/api"
import { previewErrorText } from "@/components/artist-resync"
import { libraryKeys, useMatchTidalArtist } from "@/hooks/use-library"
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

  it("posts an explicit TIDAL match for a library artist", async () => {
    const calls: string[] = []
    const transport: Transport = async (path, init) => {
      calls.push(`${init.method} ${path} ${init.body ?? ""}`.trim())
      return new Response(JSON.stringify({ id: 7, tidal_id: "3100" }))
    }
    const api = createApiClient(transport)
    await expect(api.matchTidalArtist(7, "3100")).resolves.toEqual({
      id: 7,
      tidal_id: "3100",
    })
    expect(calls).toEqual(['POST /api/artists/7/tidal {"tidal_id":"3100"}'])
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

describe("demo explicit TIDAL match", () => {
  const client = (store = memoryStore(), role: "admin" | "member" = "admin") =>
    createApiClient(
      createLibraryTransport({
        seed: "demo",
        store,
        key: "k",
        role: () => role,
        userId: () => (role === "admin" ? 1 : 2),
      })
    )

  const localArtist = async (api: ReturnType<typeof client>, name: string) => {
    const { items } = await api.artists({ q: name })
    return items.find((a) => a.name === name)!
  }

  const catalogArtist = async (
    api: ReturnType<typeof client>,
    name: string
  ) => {
    const { artists } = await api.searchCatalog(name)
    return artists.find((a) => a.name === name)!
  }

  const stateOf = (store: KeyValueStore) =>
    JSON.parse(store.getItem("k")!) as LibrarySimState

  it("finds Marigold Choir and its coverless release in catalog search", async () => {
    const { api } = sim()
    const { artists, albums } = await api.searchCatalog(UNLINKED_DEMO_ARTIST)
    expect(artists).toContainEqual(
      expect.objectContaining({ name: UNLINKED_DEMO_ARTIST })
    )
    expect(albums).toEqual([
      expect.objectContaining({
        title: "Songs from the Hayloft",
        artist: UNLINKED_DEMO_ARTIST,
        cover: null,
      }),
    ])
    // Only the local library release exists; catalog search adds nothing.
    expect(
      (await api.library({ q: "Songs from the Hayloft" })).albums
    ).toHaveLength(1)
  })

  it("links an unmonitored artist and changes only its tidal_id", async () => {
    const store = memoryStore()
    const api = client(store)
    const marigold = await localArtist(api, UNLINKED_DEMO_ARTIST)
    const target = await catalogArtist(api, UNLINKED_DEMO_ARTIST)
    const beforeDetail = await api.artist(marigold.id)
    const before = stateOf(store)

    await expect(api.matchTidalArtist(marigold.id, target.id)).resolves.toEqual(
      { id: marigold.id, tidal_id: target.id }
    )

    const after = stateOf(store)
    expect(after.artists).toEqual(
      before.artists.map((a) =>
        a.id === marigold.id ? { ...a, tidal_id: target.id } : a
      )
    )
    expect(after.albums).toEqual(before.albums)
    expect(after.jobs).toEqual(before.jobs)
    expect(after.artists.find((a) => a.id === marigold.id)).toMatchObject({
      name: UNLINKED_DEMO_ARTIST,
      tidal_id: target.id,
      monitored: false,
      policy: "all",
      release_types: beforeDetail.artist.release_types,
    })
    const detail = await api.artist(marigold.id)
    expect(detail.artist.name).toBe(UNLINKED_DEMO_ARTIST)
    expect(detail.owned).toEqual(beforeDetail.owned)
    expect(detail.missing).toEqual(beforeDetail.missing)
    expect(detail.upcoming).toEqual(beforeDetail.upcoming)
    expect(
      after.albums.filter((a) => a.title === "Songs from the Hayloft")
    ).toHaveLength(1)
  })

  it("links a monitored artist without changing monitoring or local albums", async () => {
    const store = memoryStore()
    const api = client(store)
    const marigold = await localArtist(api, UNLINKED_DEMO_ARTIST)
    const target = await catalogArtist(api, UNLINKED_DEMO_ARTIST)
    patch(store, (s) => {
      const a = s.artists.find((x) => x.id === marigold.id)!
      a.monitored = true
      a.policy = "future"
      a.release_types = ["single"]
    })
    const beforeDetail = await api.artist(marigold.id)
    const before = stateOf(store)

    await api.matchTidalArtist(marigold.id, target.id)

    const after = stateOf(store)
    expect(after.artists).toEqual(
      before.artists.map((a) =>
        a.id === marigold.id ? { ...a, tidal_id: target.id } : a
      )
    )
    expect(after.albums).toEqual(before.albums)
    expect(after.jobs).toEqual(before.jobs)
    expect(after.artists.find((a) => a.id === marigold.id)).toMatchObject({
      name: UNLINKED_DEMO_ARTIST,
      tidal_id: target.id,
      monitored: true,
      policy: "future",
      release_types: ["single"],
    })
    const detail = await api.artist(marigold.id)
    expect(detail.owned).toEqual(beforeDetail.owned)
    expect(detail.missing).toEqual(beforeDetail.missing)
    expect(detail.upcoming).toEqual(beforeDetail.upcoming)
  })

  it("is idempotent when the same link is posted again", async () => {
    const store = memoryStore()
    const api = client(store)
    const marigold = await localArtist(api, UNLINKED_DEMO_ARTIST)
    const target = await catalogArtist(api, UNLINKED_DEMO_ARTIST)
    const first = await api.matchTidalArtist(marigold.id, target.id)
    const saved = store.getItem("k")

    await expect(api.matchTidalArtist(marigold.id, target.id)).resolves.toEqual(
      first
    )
    expect(store.getItem("k")).toBe(saved)
  })

  it("answers 409 for a different link or a TIDAL id linked elsewhere", async () => {
    const api = client()
    const marigold = await localArtist(api, UNLINKED_DEMO_ARTIST)
    const radiohead = await localArtist(api, "Radiohead")
    const marigoldTarget = await catalogArtist(api, UNLINKED_DEMO_ARTIST)
    const radioheadTarget = await catalogArtist(api, "Radiohead")

    const relink = await api
      .matchTidalArtist(radiohead.id, marigoldTarget.id)
      .catch((e: unknown) => e)
    expect(relink).toMatchObject({
      status: 409,
      message:
        "This library artist is already linked to a different TIDAL artist.",
    })

    const reuse = await api
      .matchTidalArtist(marigold.id, radioheadTarget.id)
      .catch((e: unknown) => e)
    expect(reuse).toMatchObject({
      status: 409,
      message: "This TIDAL artist is already linked to another library artist.",
    })
    expect((await api.artist(marigold.id)).artist.tidal_id).toBeNull()
    expect((await api.artist(radiohead.id)).artist.tidal_id).toBe(
      radioheadTarget.id
    )
  })

  it("answers 404 for a missing library artist or unknown TIDAL artist", async () => {
    const api = client()
    const marigold = await localArtist(api, UNLINKED_DEMO_ARTIST)
    await expect(api.matchTidalArtist(99_999, "3100")).rejects.toMatchObject({
      status: 404,
    })
    await expect(
      api.matchTidalArtist(marigold.id, "99999999")
    ).rejects.toMatchObject({ status: 404 })
    expect((await api.artist(marigold.id)).artist.tidal_id).toBeNull()
  })

  it("accepts only a canonical positive string tidal_id", async () => {
    const api = client()
    const marigold = await localArtist(api, UNLINKED_DEMO_ARTIST)
    for (const tidalId of [
      "0",
      "0123",
      " 123",
      "123 ",
      "",
      "12a",
      "-1",
      "1.5",
      123 as unknown as string,
    ]) {
      await expect(
        api.matchTidalArtist(marigold.id, tidalId)
      ).rejects.toMatchObject({ status: 422 })
    }
    expect((await api.artist(marigold.id)).artist.tidal_id).toBeNull()
  })

  it("is admin only", async () => {
    const store = memoryStore()
    const admin = client(store)
    const marigold = await localArtist(admin, UNLINKED_DEMO_ARTIST)
    const target = await catalogArtist(admin, UNLINKED_DEMO_ARTIST)
    const member = client(store, "member")
    await expect(
      member.matchTidalArtist(marigold.id, target.id)
    ).rejects.toMatchObject({ status: 403 })
    expect((await admin.artist(marigold.id)).artist.tidal_id).toBeNull()
  })

  it("requires the shared download account and reports TIDAL rate limits", async () => {
    const store = memoryStore()
    const api = client(store)
    const marigold = await localArtist(api, UNLINKED_DEMO_ARTIST)
    const target = await catalogArtist(api, UNLINKED_DEMO_ARTIST)
    patch(store, (s) => {
      s.tidal.download = false
    })
    await expect(
      api.matchTidalArtist(marigold.id, target.id)
    ).rejects.toMatchObject({ status: 400 })

    patch(store, (s) => {
      s.tidal.download = true
      s.providers = s.providers.map((p) =>
        p.provider === "tidal"
          ? { ...p, blocked_until: new Date(Date.now() + 60_000).toISOString() }
          : p
      )
    })
    const error = (await api
      .matchTidalArtist(marigold.id, target.id)
      .catch((e: unknown) => e)) as ApiError
    expect(error).toBeInstanceOf(ApiError)
    expect(error.status).toBe(503)
    expect(error.retryAfter).toBeGreaterThan(0)
    expect((await api.artist(marigold.id)).artist.tidal_id).toBeNull()
  })

  it("reads TIDAL extras from the linked ID, not the local display name", async () => {
    const store = memoryStore()
    const api = client(store)
    const marigold = await localArtist(api, UNLINKED_DEMO_ARTIST)
    const tame = await localArtist(api, "Tame Impala")
    const tameTidalId = tame.tidal_id!
    patch(store, (s) => {
      s.artists.find((a) => a.id === tame.id)!.tidal_id = null
    })

    await api.matchTidalArtist(marigold.id, tameTidalId)

    const detail = await api.artist(marigold.id)
    expect(detail.artist.name).toBe(UNLINKED_DEMO_ARTIST)
    expect(detail.artist.tidal_id).toBe(tameTidalId)
    const extras = await api.artistTidal(marigold.id)
    expect(extras.linked).toBe(true)
    expect(extras.bio).toMatch(/Perth/)
    expect(extras.image).toBe("/art/currents.jpg")
    expect(extras.top_tracks.length).toBeGreaterThan(3)
    expect(extras.tidal_url).toContain(tameTidalId)
    // The rest of the demo, including shelf artists, stays as before.
    const [shelf] = (await api.artists({ q: "Amber Static" })).items
    expect(await api.artistTidal(shelf!.id)).toMatchObject({
      linked: true,
      bio: null,
      top_tracks: [],
    })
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

describe("useMatchTidalArtist", () => {
  function setup(matchStatus = 200) {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { staleTime: Infinity, retry: false } },
    })
    const session: Session = {
      user: { id: 1, name: "Admin", role: "admin", theme: "light" },
      csrf: "t",
      demo: false,
      bootstrap: false,
    }
    queryClient.setQueryData(queryKeys.session, session)
    const library = libraryKeys.library("live", 1)
    const refreshed = [
      [...library, "snapshot"],
      [...library, "pages", ""],
      [...library, "artist", 7],
      [...library, "artists", ""],
      ["artists", 1, "live", 7, "tidal"],
    ] as const
    for (const key of refreshed) queryClient.setQueryData(key, {})
    const untouched = libraryKeys.wanted("live", 1)
    queryClient.setQueryData(untouched, {})
    let hook: ReturnType<typeof useMatchTidalArtist> | undefined
    function Probe() {
      hook = useMatchTidalArtist()
      return null
    }
    renderToStaticMarkup(
      createElement(
        QueryClientProvider,
        { client: queryClient },
        createElement(Probe)
      )
    )
    const fetchMock = vi.fn(async () => {
      const body =
        matchStatus === 200
          ? { id: 7, tidal_id: "3100" }
          : {
              detail:
                "This library artist is already linked to a different TIDAL artist.",
            }
      return new Response(JSON.stringify(body), {
        status: matchStatus,
        headers: { "Content-Type": "application/json" },
      })
    })
    const invalidated = (key: readonly unknown[]) =>
      queryClient.getQueryState(key)?.isInvalidated === true
    return { hook: hook!, fetchMock, refreshed, untouched, invalidated }
  }

  it("invalidates the library and that artist's TIDAL extras on success", async () => {
    const { hook, fetchMock, refreshed, untouched, invalidated } = setup()
    const original = globalThis.fetch
    globalThis.fetch = fetchMock as typeof fetch
    try {
      await expect(
        hook.mutateAsync({ artistId: 7, tidalId: "3100" })
      ).resolves.toEqual({ id: 7, tidal_id: "3100" })
    } finally {
      globalThis.fetch = original
    }
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/artists/7/tidal",
      expect.objectContaining({ method: "POST", body: '{"tidal_id":"3100"}' })
    )
    for (const key of refreshed)
      expect(invalidated(key), String(key)).toBe(true)
    expect(invalidated(untouched)).toBe(false)
  })

  it("invalidates the same keys on 409 and leaves the error to the caller", async () => {
    const { hook, fetchMock, refreshed, untouched, invalidated } = setup(409)
    const original = globalThis.fetch
    globalThis.fetch = fetchMock as typeof fetch
    let error: unknown
    try {
      await hook.mutateAsync({ artistId: 7, tidalId: "3100" }).catch((e) => {
        error = e
      })
    } finally {
      globalThis.fetch = original
    }
    expect(error).toBeInstanceOf(ApiError)
    expect(error).toMatchObject({
      status: 409,
      message:
        "This library artist is already linked to a different TIDAL artist.",
    })
    for (const key of refreshed)
      expect(invalidated(key), String(key)).toBe(true)
    expect(invalidated(untouched)).toBe(false)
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
