import { describe, expect, it } from "vitest"

import { ApiError, createApiClient, PROTECTED_QUERY_ROOTS } from "@/api"
import {
  createFakeTransport,
  createLibraryTransport,
  isLibraryPath,
  type KeyValueStore,
  type SimRole,
} from "@/demo"
import { libraryKeys } from "@/hooks/use-library"
import {
  canKeep,
  defaultKeep,
  isActionable,
  isLossless,
  qualityLabel,
  recommendedCopy,
  reviewLabel,
  reviewSourceLabel,
  reviewSubject,
} from "@/lib/review"

function memoryStore(): KeyValueStore {
  const map = new Map<string, string>()
  return {
    getItem: (k) => map.get(k) ?? null,
    setItem: (k, v) => void map.set(k, v),
  }
}

function sim(
  seed: "demo" | "empty",
  {
    store = memoryStore(),
    role = "admin",
  }: { store?: KeyValueStore; role?: SimRole } = {}
) {
  return createApiClient(
    createLibraryTransport({
      seed,
      store,
      key: "k",
      role: () => role,
      userId: () => (role === "admin" ? 1 : 2),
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

describe("metadata review sim (META-03, LIB-05)", () => {
  it("seeds every drift value shape and three duplicate groups", async () => {
    const admin = sim("demo")
    expect(await admin.reviewCounts()).toEqual({ drift: 9, duplicate: 3 })
    const drift = await admin.reviewItems({ kind: "drift" })
    expect(drift.items).toHaveLength(9)
    expect(new Set(drift.items.map((i) => i.value_type))).toEqual(
      new Set([
        "text",
        "number",
        "bool",
        "track_position",
        "image",
        "ids",
        "availability",
      ])
    )
    const info = drift.items.filter((i) => i.actionable === false)
    expect(info.map((i) => i.value_type)).toEqual(["availability"])
    expect(
      drift.items.find((i) => i.value_type === "track_position")!.proposed
    ).toEqual({ disc: 1, number: 5 })
    expect(drift.items.every((i) => i.kind === "drift")).toBe(true)
    expect(drift.items.every((i) => i.status === "open")).toBe(true)
    const dupes = await admin.reviewItems({ kind: "duplicate" })
    expect(dupes.items).toHaveLength(3)
    for (const d of dupes.items) {
      expect(d.candidates.length).toBeGreaterThan(1)
      const rec = d.candidates.find(
        (c) => c.track_id === d.recommended_track_id
      )
      expect(rec?.exists).toBe(true)
      for (const c of d.candidates) {
        expect(Object.keys(c).sort()).toEqual(
          [
            "album_id",
            "album_title",
            "artist",
            "disc",
            "exists",
            "number",
            "path",
            "quality",
            "title",
            "track_id",
          ].sort()
        )
      }
    }
    expect(dupes.items.filter((d) => d.ambiguous)).toHaveLength(1)
    expect(
      dupes.items.flatMap((d) => d.candidates).filter((c) => !c.exists)
    ).toHaveLength(1)
    expect((await admin.reviewItems({ kind: "all" })).items).toHaveLength(12)
  })

  it("starts empty without sample content", async () => {
    const admin = sim("empty")
    expect(await admin.reviewCounts()).toEqual({ drift: 0, duplicate: 0 })
    expect(await admin.reviewItems()).toEqual({ items: [], next_cursor: null })
  })

  it("pages with the cursor", async () => {
    const admin = sim("demo")
    const first = await admin.reviewItems({ kind: "all", limit: 8 })
    expect(first.items).toHaveLength(8)
    expect(first.next_cursor).not.toBeNull()
    const second = await admin.reviewItems({
      kind: "all",
      limit: 8,
      cursor: first.next_cursor!,
    })
    expect(second.items).toHaveLength(4)
    expect(second.next_cursor).toBeNull()
    const ids = [...first.items, ...second.items].map((i) => i.id)
    expect(new Set(ids).size).toBe(12)
  })

  it("applies and dismisses tag differences, then answers 409", async () => {
    const admin = sim("demo")
    const [a, b] = (await admin.reviewItems({ kind: "drift" })).items.filter(
      (i) => i.actionable && i.value_type !== "image"
    )
    await admin.applyDrift(a!.id)
    await admin.dismissReview(b!.id)
    expect(await admin.reviewCounts()).toEqual({ drift: 7, duplicate: 3 })
    expect(await status(admin.applyDrift(a!.id))).toBe(409)
    expect(await status(admin.dismissReview(b!.id))).toBe(409)
    const applied = await admin.reviewItems({ status: "applied" })
    expect(applied.items.map((i) => i.id)).toEqual([a!.id])
    const dismissed = await admin.reviewItems({ status: "dismissed" })
    expect(dismissed.items.map((i) => i.id)).toEqual([b!.id])
  })

  it("keeps one duplicate copy and needs a valid choice", async () => {
    const admin = sim("demo")
    const [group] = (await admin.reviewItems({ kind: "duplicate" })).items
    expect(await status(admin.keepDuplicate(group!.id, 12345))).toBe(422)
    await admin.keepDuplicate(group!.id, group!.recommended_track_id!)
    expect((await admin.reviewCounts()).duplicate).toBe(2)
    expect(
      await status(admin.keepDuplicate(group!.id, group!.recommended_track_id!))
    ).toBe(409)
  })

  it("answers the error codes the UI shows inline", async () => {
    const admin = sim("demo")
    const code = (p: Promise<unknown>) =>
      p.then(
        () => null,
        (e: unknown) =>
          e instanceof ApiError ? `${e.status} ${e.code}: ${e.message}` : e
      )
    const drift = (await admin.reviewItems({ kind: "drift" })).items
    const info = drift.find((i) => i.actionable === false)!
    expect(await code(admin.applyDrift(info.id))).toMatch(
      /^409 not_actionable: /
    )
    await admin.dismissReview(info.id)

    // The artwork fetch fails once, the item stays open, a retry works.
    const art = drift.find((i) => i.value_type === "image")!
    expect(await code(admin.applyDrift(art.id))).toMatch(
      /^502 artwork_fetch_failed: /
    )
    expect(
      (await admin.reviewItems({ kind: "drift" })).items.map((i) => i.id)
    ).toContain(art.id)
    expect(await code(admin.applyDrift(art.id))).toBeNull()

    const tlikb = (await admin.reviewItems({ kind: "duplicate" })).items.find(
      (d) => d.candidates.some((c) => !c.exists)
    )!
    const gone = tlikb.candidates.find((c) => !c.exists)!
    expect(await code(admin.keepDuplicate(tlikb.id, gone.track_id))).toBe(
      "409 keeper_missing: That copy's file is missing from disk. Pick another copy."
    )
    expect((await admin.reviewCounts()).duplicate).toBe(3)
  })

  it("is admin only", async () => {
    const store = memoryStore()
    const member = sim("demo", { store, role: "member" })
    expect(await status(member.reviewCounts())).toBe(403)
    expect(await status(member.reviewItems())).toBe(403)
    const [item] = (await sim("demo", { store }).reviewItems()).items
    expect(await status(member.applyDrift(item!.id))).toBe(403)
    expect(await status(member.dismissReview(item!.id))).toBe(403)
    expect(await sim("demo", { store }).reviewCounts()).toEqual({
      drift: 9,
      duplicate: 3,
    })
  })

  it("routes through the dev fake and needs the CSRF token to change", async () => {
    expect(isLibraryPath("/api/review")).toBe(true)
    expect(isLibraryPath("/api/review/counts")).toBe(true)
    expect(isLibraryPath("/api/review?kind=drift")).toBe(true)
    const transport = createFakeTransport({
      store: memoryStore(),
      scenario: "demo",
      latencyMs: 0,
    })
    const res = await transport("/api/review/9001/apply", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    })
    expect(res.status).toBe(403)
    const client = createApiClient(transport)
    await client.session()
    const item = (await client.reviewItems({ kind: "drift" })).items.find(
      (i) => i.value_type === "text"
    )
    await client.applyDrift(item!.id)
    expect((await client.reviewCounts()).drift).toBe(8)
  })

  it("scopes review keys by user", () => {
    const key = libraryKeys.review("demo", 1)
    expect(key).toEqual(["review", 1, "demo"])
    expect(PROTECTED_QUERY_ROOTS).toContain(key[0])
  })
})

describe("review labels", () => {
  it("describes quality", () => {
    expect(
      qualityLabel({
        codec: "flac",
        bit_depth: 24,
        sample_rate: 96000,
        bitrate: null,
      })
    ).toBe("FLAC · 24-bit · 96 kHz")
    expect(
      qualityLabel({
        codec: "AAC",
        bit_depth: null,
        sample_rate: 44100,
        bitrate: 320,
      })
    ).toBe("AAC · 320 kbps · 44.1 kHz")
    expect(
      qualityLabel({
        codec: null,
        bit_depth: null,
        sample_rate: null,
        bitrate: null,
      })
    ).toBe("Unknown quality")
    expect(
      isLossless({
        codec: "AAC",
        bit_depth: null,
        sample_rate: null,
        bitrate: 256,
      })
    ).toBe(false)
  })

  it("names sources, subjects and the default pick", async () => {
    expect(reviewSourceLabel("coverartarchive")).toBe("Cover Art Archive")
    expect(reviewSourceLabel("discogs")).toBe("discogs")
    expect(reviewSourceLabel(null)).toBe("Unknown source")
    const items = (await sim("demo").reviewItems({ kind: "all" })).items
    const track = items.find((i) => i.kind === "drift" && i.track)!
    expect(reviewSubject(track).title).toBe(track.track!.title)
    expect(reviewSubject(track).context).toMatch(/· track \d\d$/)
    const album = items.find((i) => i.kind === "drift" && !i.track)!
    expect(reviewSubject(album).context).toBeNull()
    expect(reviewLabel(album)).toContain(album.field!.toLowerCase())
    const dupe = items.find((i) => i.kind === "duplicate" && !i.ambiguous)!
    expect(defaultKeep(dupe)).toBe(dupe.recommended_track_id)
    expect(recommendedCopy(dupe)).toBe(dupe.recommended_track_id)
    expect(defaultKeep({ ...dupe, recommended_track_id: null })).toBe(
      dupe.candidates[0]!.track_id
    )
    // Ambiguous: no recommendation and nothing preselected.
    const ambiguous = items.find((i) => i.ambiguous)!
    expect(ambiguous.recommended_track_id).not.toBeNull()
    expect(recommendedCopy(ambiguous)).toBeNull()
    expect(defaultKeep(ambiguous)).toBeNull()
    // A missing file is never recommended or preselected.
    const first = dupe.candidates[0]!
    const withGone = {
      ...dupe,
      recommended_track_id: first.track_id,
      candidates: [{ ...first, exists: false }, ...dupe.candidates.slice(1)],
    }
    expect(canKeep(withGone.candidates[0]!)).toBe(false)
    expect(recommendedCopy(withGone)).toBeNull()
    expect(defaultKeep(withGone)).toBe(dupe.candidates[1]!.track_id)
    expect(isActionable(items.find((i) => i.actionable === false)!)).toBe(false)
    expect(isActionable(dupe)).toBe(false)
    expect(isActionable(track)).toBe(true)
  })
})
