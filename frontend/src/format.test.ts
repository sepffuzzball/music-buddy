import { describe, expect, it } from "vitest"

import {
  daysFromNow,
  formatBytes,
  formatDuration,
  initials,
  relativeDay,
  timeAgo,
} from "@/lib/format"

describe("formatDuration", () => {
  it("formats minutes and hours", () => {
    expect(formatDuration(0)).toBe("0:00")
    expect(formatDuration(467)).toBe("7:47")
    expect(formatDuration(3725)).toBe("1:02:05")
    expect(formatDuration(-5)).toBe("0:00")
  })
})

describe("relative dates", () => {
  const now = new Date(2026, 11, 17, 15, 0)

  it("labels calendar days", () => {
    expect(relativeDay(new Date(2026, 11, 17, 23, 59), now)).toBe("Today")
    expect(relativeDay(new Date(2026, 11, 18, 0, 1), now)).toBe("Tomorrow")
    expect(relativeDay(new Date(2026, 11, 16), now)).toBe("Yesterday")
    expect(relativeDay(new Date(2026, 11, 23), now)).toBe("in 6 days")
    expect(relativeDay(new Date(2026, 11, 14), now)).toBe("3 days ago")
  })

  it("labels recent events", () => {
    const ago = (minutes: number) => new Date(now.getTime() - minutes * 60000)
    expect(timeAgo(ago(0), now)).toBe("just now")
    expect(timeAgo(ago(12), now)).toBe("12m ago")
    expect(timeAgo(ago(120), now)).toBe("2h ago")
    expect(timeAgo(ago(26 * 60), now)).toBe("yesterday")
    expect(timeAgo(ago(72 * 60), now)).toBe("3d ago")
  })

  it("adds days", () => {
    expect(relativeDay(daysFromNow(2, now), now)).toBe("in 2 days")
  })
})

describe("misc formatting", () => {
  it("formats bytes", () => {
    expect(formatBytes(512)).toBe("512 B")
    expect(formatBytes(812_000_000)).toBe("774 MB")
    expect(formatBytes(1_610_000_000)).toBe("1.5 GB")
  })

  it("builds initials", () => {
    expect(initials("Alex Morgan")).toBe("AM")
    expect(initials("  jordan  ")).toBe("J")
    expect(initials("Mary Ann Lee")).toBe("MA")
  })
})
