import { readFileSync } from "node:fs"

import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { createElement } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { describe, expect, it } from "vitest"

import {
  ApiError,
  createApiClient,
  queryKeys,
  type MetaReviewCounts,
  type MetaReviewListing,
  type Session,
} from "@/api"
import { MetadataReview } from "@/components/metadata-review"
import { ReviewValue } from "@/components/review-value"
import { libraryKeys } from "@/hooks/use-library"
import { ARTWORK_FETCH_FAILED, inlineReviewError } from "@/hooks/use-review"
import {
  describeValue,
  idLabel,
  safeImageUrl,
  summarize,
  valueText,
} from "@/lib/review-values"

/** A real backend capture of /api/review for the wire contract. */
const fixture = JSON.parse(
  readFileSync(
    new URL("./__fixtures__/review-backend.json", import.meta.url),
    "utf8"
  )
) as {
  counts: MetaReviewCounts
  drift: MetaReviewListing
  duplicate: MetaReviewListing
  errors: Record<string, { status: number; body: unknown }>
}

/** Hand-written edge cases kept out of the real backend capture. */
const handCases = JSON.parse(
  readFileSync(
    new URL("./__fixtures__/review-hand-cases.json", import.meta.url),
    "utf8"
  )
) as { drift: MetaReviewListing }

const driftItem = (field: string) => {
  const item = fixture.drift.items.find((entry) => entry.field === field)
  if (!item) throw new Error(`Missing fixture drift item: ${field}`)
  return item
}

const normalDuplicate = () => {
  const item = fixture.duplicate.items.find(
    (entry) =>
      !entry.ambiguous &&
      entry.candidates.every((candidate) => candidate.exists)
  )
  if (!item) throw new Error("Missing normal duplicate group")
  return item
}

const missingDuplicate = () => {
  const item = fixture.duplicate.items.find((entry) =>
    entry.candidates.some((candidate) => !candidate.exists)
  )
  if (!item) throw new Error("Missing missing-file duplicate group")
  return item
}

const ambiguousDuplicate = () => {
  const item = fixture.duplicate.items.find((entry) => entry.ambiguous)
  if (!item) throw new Error("Missing ambiguous duplicate group")
  return item
}

const html = (
  type: string | undefined,
  value: unknown,
  role: "current" | "proposed" = "proposed"
) => renderToStaticMarkup(createElement(ReviewValue, { type, value, role }))

/** Text only, tags and entities folded, for readable assertions. */
const text = (markup: string) =>
  markup
    .replace(/<[^>]+>/g, " ")
    .replace(/&#x27;/g, "'")
    .replace(/&quot;/g, '"')
    .replace(/&amp;/g, "&")
    .replace(/\s+/g, " ")
    .trim()

describe("drift value renderers (META-03)", () => {
  it("text and info", () => {
    expect(text(html("text", "Let It Happen"))).toBe("Let It Happen")
    expect(text(html("info", "Deluxe edition on TIDAL"))).toBe(
      "Deluxe edition on TIDAL"
    )
    expect(text(html("text", null, "current"))).toBe("Not set")
    expect(text(html("text", null, "proposed"))).toBe("Remove")
    expect(text(html("text", "", "current"))).toBe("Not set")
    // No value_type (older servers): strings still show as text.
    expect(text(html(undefined, "2007-10-10"))).toBe("2007-10-10")
  })

  it("number and bool", () => {
    expect(text(html("number", 2016))).toBe("2016")
    expect(text(html("number", 0))).toBe("0")
    expect(text(html("bool", true))).toBe("Yes")
    expect(text(html("bool", false))).toBe("No")
    expect(text(html("bool", null, "current"))).toBe("Not set")
  })

  it("track_position", () => {
    expect(text(html("track_position", { disc: 2, number: 7 }))).toBe(
      "Disc 2, track 7"
    )
    expect(text(html("track_position", null, "current"))).toBe("Not set")
  })

  it("image: a thumbnail for safe URLs only", () => {
    const img = html("image", { url: "/art/currents.jpg" })
    expect(img).toMatch(/^<img /)
    expect(img).toContain('src="/art/currents.jpg"')
    expect(img).toContain('alt="Proposed artwork"')
    expect(html("image", { url: "/a.jpg" }, "current")).toContain(
      'alt="Current artwork"'
    )
    expect(text(html("image", null, "current"))).toBe("No artwork")
    expect(text(html("image", null, "proposed"))).toBe("Remove artwork")
    // A script URL never becomes an <img>; it's shown as text.
    const bad = html("image", { url: "javascript:alert(1)" })
    expect(bad).not.toContain("<img")
    expect(text(bad)).toBe('{"url":"javascript:alert(1)"}')
    expect(safeImageUrl("https://example.org/a.jpg")).toBe(
      "https://example.org/a.jpg"
    )
    expect(safeImageUrl("//evil.example/a.jpg")).toBeNull()
    expect(safeImageUrl("data:image/png;base64,AAAA")).toBeNull()
  })

  it("ids: one labelled row per key, missing ones say so", () => {
    const out = html("ids", {
      musicbrainz_recording: "00000000-0000-4000-8000-000000000001",
      isrc: null,
      discogs_master_id: "123",
    })
    expect(out).toContain("<ul")
    expect(text(out)).toBe(
      "MusicBrainz recording 00000000-0000-4000-8000-000000000001 ISRC Not set Discogs master ID 123"
    )
    expect(idLabel("tidal")).toBe("TIDAL")
    expect(text(html("ids", {}, "current"))).toBe("Not set")
  })

  it("availability", () => {
    expect(text(html("availability", { available: true }))).toBe("Available")
    expect(text(html("availability", { available: false }))).toBe(
      "Not available"
    )
  })

  it("unknown types and malformed values become a JSON summary", () => {
    expect(text(html("catalog_entry", { label: "X", catno: "1" }))).toBe(
      '{"label":"X","catno":"1"}'
    )
    expect(text(html("track_position", { disc: 1 }))).toBe('{"disc":1}')
    expect(text(html("number", "12"))).toBe('"12"')
    expect(text(html("bool", { yes: 1 }))).toBe('{"yes":1}')
    expect(text(html("availability", "yes"))).toBe('"yes"')
    expect(text(html("text", ["a", "b"]))).toBe('["a","b"]')
    expect(summarize("x".repeat(200)).length).toBe(120)
    expect(describeValue("whatever", 3, "current")).toEqual({
      kind: "text",
      text: "3",
    })
  })

  it("has a plain-text form for labels", () => {
    expect(valueText("image", { url: "/a.jpg" }, "proposed")).toBe(
      "Artwork image"
    )
    expect(valueText("ids", { isrc: "ZZ1", tidal: null }, "current")).toBe(
      "ISRC: ZZ1, TIDAL: Not set"
    )
  })
})

/* ---------------------------------------------- backend fixture → UI */

/** Serves the fixture like the backend would, through the real client. */
function fixtureTransport() {
  const calls: string[] = []
  const transport = async (path: string, init: RequestInit) => {
    const method = init.method ?? "GET"
    calls.push(`${method} ${path}`)
    const url = new URL(path, "http://localhost")
    const reply = (status: number, body: unknown) =>
      new Response(JSON.stringify(body), {
        status,
        headers: { "Content-Type": "application/json" },
      })
    if (method === "GET" && url.pathname === "/api/review/counts") {
      return reply(200, fixture.counts)
    }
    if (method === "GET" && url.pathname === "/api/review") {
      const kind = url.searchParams.get("kind") as "drift" | "duplicate"
      if (kind === "drift") {
        return reply(200, {
          items: [...fixture.drift.items, ...handCases.drift.items],
          next_cursor: fixture.drift.next_cursor,
        })
      }
      return reply(200, fixture[kind])
    }
    const m = url.pathname.match(/^\/api\/review\/(\d+)\/apply$/)
    if (method === "POST" && m) {
      const body = JSON.parse(String(init.body ?? "{}")) as {
        keep_track_id?: number
      }
      const id = Number(m[1])
      const artworkId = driftItem("artwork").id
      const infoId = driftItem("availability").id
      const normal = normalDuplicate()
      const missing = missingDuplicate()
      const missingTrackId = missing.candidates.find((c) => !c.exists)?.track_id
      const changedKeepId = normal.candidates[0]?.track_id
      const error =
        id === artworkId
          ? fixture.errors.artwork_fetch_failed
          : id === infoId
            ? fixture.errors.not_actionable
            : id === normal.id && body.keep_track_id === changedKeepId
              ? fixture.errors.keeper_changed
              : id === missing.id && body.keep_track_id === missingTrackId
                ? fixture.errors.keeper_missing
                : null
      return error
        ? reply(error.status, error.body)
        : reply(200, { id, status: "applied" })
    }
    return reply(404, { detail: "Not in the fixture" })
  }
  return { transport, calls }
}

async function renderReview() {
  const { transport } = fixtureTransport()
  const client = createApiClient(transport)
  const [counts, drift, duplicate] = await Promise.all([
    client.reviewCounts(),
    client.reviewItems({ kind: "drift", status: "open", limit: 50 }),
    client.reviewItems({ kind: "duplicate", status: "open", limit: 50 }),
  ])
  const qc = new QueryClient({
    defaultOptions: { queries: { staleTime: Infinity, retry: false } },
  })
  const session: Session = {
    user: { id: 1, name: "Admin", role: "admin", theme: "light" },
    csrf: "t",
    demo: false,
    bootstrap: false,
  }
  qc.setQueryData(queryKeys.session, session)
  const review = libraryKeys.review("live", 1)
  qc.setQueryData([...review, "counts"], counts)
  for (const [kind, listing] of [
    ["drift", drift],
    ["duplicate", duplicate],
  ] as const) {
    qc.setQueryData([...review, "items", kind], {
      pages: [listing],
      pageParams: [undefined],
    })
  }
  qc.setQueryData(libraryKeys.settings("live", 1), { recycle_days: 14 })
  return renderToStaticMarkup(
    createElement(
      QueryClientProvider,
      { client: qc },
      createElement(MetadataReview)
    )
  )
}

/** The markup of one row: from its opening <li> to the next row's. */
function row(markup: string, start: string) {
  const at = markup.indexOf(start)
  expect(at, start).toBeGreaterThan(-1)
  const li = markup.lastIndexOf("<li", at)
  // Rows are cards; lists inside a row (IDs) don't end it.
  const next = markup.indexOf("rounded-xl bg-card", at + start.length)
  return markup.slice(
    li,
    next === -1 ? undefined : markup.lastIndexOf("<li", next)
  )
}

describe("backend review fixture through the client into the UI", () => {
  it("renders every value_type without objects as children", async () => {
    const markup = await renderReview()
    expect(markup).not.toContain("[object Object]")
    const drift = (field: string) => text(row(markup, `aria-label="${field}: `))

    expect(drift("title")).toContain("Opening track")
    expect(drift("title")).toContain("Proposed by MusicBrainz Opening Track")
    expect(drift("track_count")).toMatch(/In your library 3 .*On MusicBrainz 4/)
    expect(drift("explicit")).toMatch(/Current No .*Yes/)
    expect(
      text(row(markup, 'aria-label="track_numbers: Second Track"'))
    ).toMatch(/Disc 1, track 3 .*Disc 1, track 2/)
    // Malformed position: a JSON summary, not a crash.
    expect(
      text(row(markup, 'aria-label="track_position: Fifth Track"'))
    ).toContain('{"disc":1}')
    const art = row(markup, 'aria-label="artwork: ')
    expect(text(art)).toContain("No artwork")
    expect(art).toContain('src="https://resources.tidal.com/cover.jpg"')
    expect(drift("ids")).toContain("Db old-recording-1 Tag old-tag-1")
    expect(drift("ids")).toContain("MusicBrainz ID recording-1")
    expect(drift("label")).toContain(
      '{"label":"Example Records","catno":"EX-002"}'
    )
  })

  it("shows informational items without Apply or selection", async () => {
    const markup = await renderReview()
    for (const field of ["availability", "track_mapping", "track_count"]) {
      const r = row(markup, `aria-label="${field}: `)
      expect(text(r)).toContain("For information")
      expect(r).not.toContain('aria-label="Apply ')
      expect(r).not.toContain('aria-label="Select ')
      expect(r).toContain('aria-label="Dismiss ')
    }
    const avail = text(row(markup, 'aria-label="availability: '))
    expect(avail).toMatch(/In your library Available On TIDAL Not available/)
    // Actionable ones keep both.
    const title = row(markup, 'aria-label="title: Opening track"')
    expect(title).toContain('aria-label="Apply title on Opening track"')
    expect(title).toContain('aria-label="Select title on Opening track"')
  })

  it("disables missing copies and holds back on ambiguous groups", async () => {
    const markup = await renderReview()
    const normal = normalDuplicate()
    const normalRecommended = normal.candidates.find(
      (c) => c.track_id === normal.recommended_track_id
    )!
    const shared = row(markup, `id="dupe-${normal.id}"`)
    expect(text(shared)).not.toContain("File missing")
    expect(text(shared)).toContain("Recommended")
    expect(text(shared)).not.toContain("These may be different recordings")
    expect(shared).toMatch(
      new RegExp(
        `aria-checked="true"[^>]*id="dupe-${normal.id}-${normalRecommended.track_id}"|id="dupe-${normal.id}-${normalRecommended.track_id}"[^>]*aria-checked="true"`
      )
    )

    const missing = missingDuplicate()
    const missingCopy = missing.candidates.find((c) => !c.exists)!
    const missingRecommended = missing.candidates.find(
      (c) => c.track_id === missing.recommended_track_id
    )!
    const withMissing = row(markup, `id="dupe-${missing.id}"`)
    expect(text(withMissing)).toContain("File missing")
    // The missing copy's radio is disabled; the recommended one is picked.
    expect(withMissing).toMatch(
      new RegExp(
        `id="dupe-${missing.id}-${missingCopy.track_id}"[^>]*disabled=""|disabled=""[^>]*id="dupe-${missing.id}-${missingCopy.track_id}"`
      )
    )
    expect(withMissing).toMatch(
      new RegExp(
        `aria-checked="true"[^>]*id="dupe-${missing.id}-${missingRecommended.track_id}"|id="dupe-${missing.id}-${missingRecommended.track_id}"[^>]*aria-checked="true"`
      )
    )

    const ambiguous = ambiguousDuplicate()
    const maybe = row(markup, `id="dupe-${ambiguous.id}"`)
    expect(text(maybe)).toContain(
      "These may be different recordings. Check before keeping one."
    )
    expect(text(maybe)).not.toContain("Recommended")
    expect(maybe).not.toContain('aria-checked="true"')
    // Nothing picked, so nothing to keep yet.
    expect(maybe).toMatch(
      /<button[^>]*disabled=""[^>]*aria-label="Keep the selected copy of this track"/
    )
    // Each copy's own position and title.
    expect(text(maybe)).toContain(
      "Example Artist · track 08 · Maybe Same (Live)"
    )
  })

  it("maps the error codes to inline messages", async () => {
    const client = createApiClient(fixtureTransport().transport)
    const fail = (p: Promise<unknown>) =>
      p.then(
        () => null,
        (e: unknown) => e as ApiError
      )
    const artItem = driftItem("artwork")
    const infoItem = driftItem("availability")
    const normal = normalDuplicate()
    const missing = missingDuplicate()
    const missingCopy = missing.candidates.find((c) => !c.exists)!
    const changedKeep = normal.candidates[0]!
    const art = await fail(client.applyDrift(artItem.id))
    expect([art?.status, art?.code]).toEqual([502, "artwork_fetch_failed"])
    expect(inlineReviewError(art)).toBe(ARTWORK_FETCH_FAILED)
    expect(ARTWORK_FETCH_FAILED).toBe(
      "Couldn't fetch the artwork. Try again later."
    )
    const info = await fail(client.applyDrift(infoItem.id))
    expect([info?.status, info?.code]).toEqual([409, "not_actionable"])
    expect(inlineReviewError(info)).toBe("This item is informational.")
    const missingError = await fail(
      client.keepDuplicate(missing.id, missingCopy.track_id)
    )
    expect(inlineReviewError(missingError)).toBe(
      "The copy you chose is no longer there. Rescan duplicates and try again."
    )
    const changed = await fail(
      client.keepDuplicate(normal.id, changedKeep.track_id)
    )
    expect([changed?.status, changed?.code]).toEqual([409, "keeper_changed"])
    expect(inlineReviewError(changed)).toBe(
      "The duplicate group changed since it was loaded"
    )
    // Other failures still toast.
    expect(inlineReviewError(new ApiError(409, "Already applied"))).toBeNull()
    expect(await fail(client.applyDrift(driftItem("title").id))).toBeNull()
  })
})
