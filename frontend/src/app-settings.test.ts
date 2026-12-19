import { describe, expect, it } from "vitest"

import { ApiError, createApiClient } from "@/api"
import {
  createLibraryTransport,
  type KeyValueStore,
  type SimRole,
} from "@/demo"
import {
  advancedSettings,
  checkNumber,
  defaultDiscoveryTuning,
  defaultLibraryMaintenance,
  defaultMetadata,
  DISCOVERY_SPECS,
  discoveryDraft,
  discoveryPatch,
  issueMap,
  libraryPatch,
  metadataDraft,
  metadataPatch,
  moveArtwork,
  validateDiscoveryTuning,
  validateLibraryMaintenance,
  validateMetadata,
} from "@/lib/app-settings"
import { fieldErrors } from "@/lib/monitoring"

function memoryStore(): KeyValueStore {
  const map = new Map<string, string>()
  return {
    getItem: (k) => map.get(k) ?? null,
    setItem: (k, v) => void map.set(k, v),
  }
}

const sim = (store = memoryStore(), role: SimRole = "admin") =>
  createApiClient(
    createLibraryTransport({
      seed: "demo",
      store,
      key: "k",
      role: () => role,
      userId: () => (role === "admin" ? 1 : 2),
    })
  )

const keys = (issues: { loc: (string | number)[] }[]) =>
  Object.keys(issueMap(issues as never))

describe("API-02 defaults match settings_store.py", () => {
  it("metadata", () => {
    expect(defaultMetadata()).toEqual({
      authority: {
        ids: "musicbrainz",
        structure: "musicbrainz",
        availability: "tidal",
        quality: "tidal",
        explicit: "tidal",
        artwork: ["tidal", "coverartarchive"],
      },
      autofix: ["ids", "explicit", "artwork"],
      nights: 7,
    })
  })

  it("library and discovery", () => {
    expect(defaultLibraryMaintenance()).toEqual({
      duplicates_policy: "review",
      upgrades_enabled: true,
    })
    expect(defaultDiscoveryTuning()).toEqual({
      source_weights: { listenbrainz: 1, lastfm: 0.8, tidal: 0.6 },
      half_life_days: 30,
      window_days: 90,
      max_seeds: 25,
      favorite_weight: 0.5,
      agreement_boost: 0.25,
      popularity_damping: 0.3,
      popularity_pivot: 100000,
      snooze_days: 30,
      promote_plays: 5,
      cache_days: 7,
      feed_size: 50,
    })
  })

  it("falls back to defaults when a server omits a group", () => {
    expect(advancedSettings({})).toEqual({
      metadata: defaultMetadata(),
      library: defaultLibraryMaintenance(),
      discovery: defaultDiscoveryTuning(),
    })
  })
})

describe("form mapping", () => {
  it("round-trips metadata and keeps the fixed authorities", () => {
    const saved = defaultMetadata()
    expect(metadataPatch(metadataDraft(saved), saved)).toEqual({
      metadata: saved,
    })
    const draft = metadataDraft({
      ...saved,
      authority: { ...saved.authority, artwork: ["coverartarchive"] },
      autofix: ["titles", "ids"],
    })
    // Disabled sources stay listed (after the enabled ones), off.
    expect(draft.artwork).toEqual([
      { source: "coverartarchive", enabled: true },
      { source: "tidal", enabled: false },
    ])
    // Autofix is kept in the server's canonical order.
    expect(draft.autofix).toEqual(["ids", "titles"])
    const patch = metadataPatch(
      { ...draft, artwork: moveArtwork(draft.artwork, 1, -1), nights: "3" },
      saved
    ).metadata
    expect(patch.authority).toEqual({
      ...saved.authority,
      artwork: ["coverartarchive"],
    })
    expect(patch.nights).toBe(3)
  })

  it("orders artwork sources", () => {
    const list = metadataDraft(defaultMetadata()).artwork
    const moved = moveArtwork(list, 0, 1)
    expect(moved.map((a) => a.source)).toEqual(["coverartarchive", "tidal"])
    expect(moveArtwork(list, 0, -1)).toBe(list)
    expect(moveArtwork(list, 1, 1)).toBe(list)
    const patch = metadataPatch(
      { ...metadataDraft(defaultMetadata()), artwork: moved },
      defaultMetadata()
    )
    expect(patch.metadata.authority.artwork).toEqual([
      "coverartarchive",
      "tidal",
    ])
  })

  it("round-trips discovery and library, blanks become null", () => {
    const d = defaultDiscoveryTuning()
    expect(discoveryPatch(discoveryDraft(d))).toEqual({ discovery: d })
    const draft = { ...discoveryDraft(d), feed_size: " " }
    expect(discoveryPatch(draft).discovery.feed_size).toBeNull()
    expect(libraryPatch(defaultLibraryMaintenance())).toEqual({
      library: defaultLibraryMaintenance(),
    })
  })
})

describe("validation mirrors the backend", () => {
  it("accepts the defaults", () => {
    expect(validateMetadata(defaultMetadata())).toEqual([])
    expect(validateLibraryMaintenance(defaultLibraryMaintenance())).toEqual([])
    expect(validateDiscoveryTuning(defaultDiscoveryTuning())).toEqual([])
  })

  it("checks numbers like pydantic's gt/ge/le and int", () => {
    const nights = { label: "", help: "", int: true, min: 1 }
    expect(checkNumber(null, nights)).toBe("Enter a number")
    expect(checkNumber(Number.NaN, nights)).toBe("Enter a number")
    expect(checkNumber(2.5, nights)).toBe("Enter a whole number")
    expect(checkNumber(0, nights)).toBe("Must be at least 1")
    expect(checkNumber(1, nights)).toBeNull()
    expect(checkNumber(0, DISCOVERY_SPECS.half_life_days)).toBe(
      "Must be greater than 0"
    )
    expect(checkNumber(0.1, DISCOVERY_SPECS.half_life_days)).toBeNull()
    expect(checkNumber(1.5, DISCOVERY_SPECS.favorite_weight)).toBe(
      "Must be between 0 and 1"
    )
    expect(checkNumber(0, DISCOVERY_SPECS.snooze_days)).toBeNull()
    expect(checkNumber(0, DISCOVERY_SPECS.popularity_pivot)).toBe(
      "Must be at least 1"
    )
  })

  it("rejects bad metadata at the server's locs", () => {
    const m = defaultMetadata()
    const issues = validateMetadata({
      ...m,
      nights: 0,
      autofix: ["ids", "ids"],
      authority: { ...m.authority, artwork: [], ids: "tidal" },
    })
    expect(keys(issues).sort()).toEqual([
      "metadata.authority.artwork",
      "metadata.authority.ids",
      "metadata.autofix",
      "metadata.nights",
    ])
    expect(
      issueMap(
        validateMetadata({
          ...m,
          authority: { ...m.authority, artwork: ["tidal", "tidal"] },
        })
      )["metadata.authority.artwork"]
    ).toBe("Each artwork source can be listed once")
    expect(keys(validateMetadata({ ...m, extra: 1 }))).toEqual([
      "metadata.extra",
    ])
    expect(keys(validateMetadata({ ...m, autofix: ["genres"] }))).toEqual([
      "metadata.autofix",
    ])
  })

  it("rejects bad library and discovery values", () => {
    expect(
      keys(
        validateLibraryMaintenance({
          duplicates_policy: "delete",
          upgrades_enabled: "yes",
        })
      )
    ).toEqual(["library.duplicates_policy", "library.upgrades_enabled"])
    const d = defaultDiscoveryTuning()
    expect(
      keys(
        validateDiscoveryTuning({
          ...d,
          source_weights: { ...d.source_weights, lastfm: -1 },
          half_life_days: 0,
          window_days: 1.5,
          feed_size: null,
        })
      ).sort()
    ).toEqual([
      "discovery.feed_size",
      "discovery.half_life_days",
      "discovery.source_weights.lastfm",
      "discovery.window_days",
    ])
    expect(
      issueMap(
        validateDiscoveryTuning({
          ...d,
          source_weights: { listenbrainz: 1, lastfm: 1 },
        })
      )
    ).toEqual({
      "discovery.source_weights":
        "source_weights must contain exactly listenbrainz, lastfm and tidal",
    })
  })

  it("reads server 422 locs for nested groups", () => {
    const error = new ApiError(422, "bad", [
      {
        loc: ["body", "discovery", "source_weights"],
        msg: "Value error, Source weight must be non-negative: tidal",
      },
      { loc: ["body", "metadata", "nights"], msg: "Input should be >= 1" },
    ])
    const errors = fieldErrors(error)
    expect(errors["discovery.source_weights"]).toBe(
      "Source weight must be non-negative: tidal"
    )
    expect(errors["metadata.nights"]).toBe("Input should be >= 1")
  })
})

describe("demo sim persists API-02 settings", () => {
  it("returns defaults, saves each group whole and keeps it", async () => {
    const store = memoryStore()
    const admin = sim(store)
    const s = await admin.settings()
    expect(s.metadata).toEqual(defaultMetadata())
    expect(s.library).toEqual(defaultLibraryMaintenance())
    expect(s.discovery).toEqual(defaultDiscoveryTuning())

    const metadata = {
      ...defaultMetadata(),
      autofix: ["titles" as const],
      nights: 14,
    }
    await admin.updateSettings({ metadata })
    await admin.updateSettings({
      library: { duplicates_policy: "keep_best", upgrades_enabled: false },
    })
    await admin.updateSettings({
      discovery: { ...defaultDiscoveryTuning(), feed_size: 20 },
    })
    const again = await sim(store).settings()
    expect(again.metadata).toEqual(metadata)
    expect(again.library).toEqual({
      duplicates_policy: "keep_best",
      upgrades_enabled: false,
    })
    expect(again.discovery?.feed_size).toBe(20)
    // Other settings are untouched.
    expect(again.timezone).toBe(s.timezone)
  })

  it("answers 422 with the server's locs and keeps the old value", async () => {
    const store = memoryStore()
    const admin = sim(store)
    const error = await admin
      .updateSettings({ metadata: { ...defaultMetadata(), nights: 0 } })
      .catch((e: unknown) => e)
    expect((error as ApiError).status).toBe(422)
    expect(fieldErrors(error)["metadata.nights"]).toBe("Must be at least 1")
    expect((await admin.settings()).metadata?.nights).toBe(7)
  })

  it("is admin only", async () => {
    const member = sim(memoryStore(), "member")
    const status = (p: Promise<unknown>) =>
      p.then(
        () => 200,
        (e: unknown) => (e instanceof ApiError ? e.status : -1)
      )
    expect(await status(member.settings())).toBe(403)
    expect(
      await status(
        member.updateSettings({ library: defaultLibraryMaintenance() })
      )
    ).toBe(403)
  })
})
