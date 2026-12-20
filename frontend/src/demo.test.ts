import { existsSync } from "node:fs"
import { resolve } from "node:path"
import { describe, expect, it } from "vitest"

import {
  albums,
  demoCatalog,
  demoContent,
  emptyContent,
  getAlbum,
  seedLibraryState,
  tracklists,
} from "@/demo"

const publicDir = resolve(import.meta.dirname, "../public")

function collectStrings(value: unknown, out: string[] = []): string[] {
  if (typeof value === "string") out.push(value)
  else if (Array.isArray(value)) value.forEach((v) => collectStrings(v, out))
  else if (value && typeof value === "object" && !(value instanceof Date))
    Object.values(value).forEach((v) => collectStrings(v, out))
  return out
}

describe("demo content", () => {
  it("only references locally cached artwork", () => {
    const strings = collectStrings({
      albums,
      demoContent,
      demoCatalog,
      seed: seedLibraryState("demo"),
    })
    expect(strings.filter((s) => /^https?:\/\//.test(s))).toEqual([])
    const images = strings.filter((s) => s.startsWith("/art/"))
    expect(images.length).toBeGreaterThan(20)
    for (const image of images) {
      expect(existsSync(resolve(publicDir, `.${image}`)), image).toBe(true)
    }
  })

  it("has unique album ids and resolvable references", () => {
    const ids = albums.map((a) => a.id)
    expect(new Set(ids).size).toBe(ids.length)
    for (const ref of Object.keys(tracklists))
      expect(() => getAlbum(ref)).not.toThrow()
    expect(() => getAlbum("nope")).toThrow()
  })

  it("shows six recent additions", () => {
    expect(demoContent.recent).toHaveLength(6)
  })

  it("has upcoming releases in the future", () => {
    const now = Date.now()
    for (const r of demoContent.upcoming) {
      expect(r.date.getTime()).toBeGreaterThan(now)
    }
  })

  it("ships an empty production content set", () => {
    for (const [key, value] of Object.entries(emptyContent)) {
      if (Array.isArray(value)) expect(value, key).toEqual([])
    }
  })

  it("seeds a manually retried job with several warnings", () => {
    const { jobs } = seedLibraryState("demo")
    const sync = jobs.find((j) => j.kind === "discography_sync")!
    // Its running try restarts at attempt 1 after the two seeded failures.
    expect(sync.runs).toHaveLength(2)
    expect(sync.retry_base).toBe(2)
    expect(sync.warnings!.length).toBeGreaterThan(1)
    for (const j of jobs) {
      const started = (j.runs ?? []).map((r) => r.started_at)
      expect(started).toEqual([...started].sort())
    }
  })

  it("gives every catalog album a unique id", () => {
    const ids = demoCatalog.albums.map((a) => a.id)
    expect(new Set(ids).size).toBe(ids.length)
    const artistIds = new Set(demoCatalog.artists.map((a) => a.id))
    for (const a of demoCatalog.albums) expect(artistIds).toContain(a.artist_id)
  })
})
