import { describe, expect, it } from "vitest"

import { DEMO_AVATAR, demoHousehold, demoUsers } from "@/demo"
import { avatarFor } from "@/lib/avatar"

const me = { id: 1, avatar: "/api/users/1/avatar?v=a" }
const household = [
  me,
  { id: 2, avatar: "/api/users/2/avatar?v=b" },
  { id: 3, avatar: null },
]

describe("avatarFor", () => {
  it("uses the session for the signed-in user", () => {
    expect(avatarFor(1, me, undefined)).toBe("/api/users/1/avatar?v=a")
  })

  it("finds others in the household list", () => {
    expect(avatarFor(2, me, household)).toBe("/api/users/2/avatar?v=b")
  })

  it("is null without one, for unknown people, or without the list", () => {
    expect(avatarFor(3, me, household)).toBeNull()
    expect(avatarFor(9, me, household)).toBeNull()
    expect(avatarFor(2, me, undefined)).toBeNull()
    expect(avatarFor(null, me, household)).toBeNull()
    expect(avatarFor(undefined, null, undefined)).toBeNull()
  })

  it("falls back to the list when the session omits it (older servers)", () => {
    expect(avatarFor(2, { id: 2 }, household)).toBe("/api/users/2/avatar?v=b")
  })
})

describe("demo avatars", () => {
  it("gives one person an inline picture and the rest none", () => {
    const withAvatar = demoHousehold.filter((u) => u.avatar)
    expect(withAvatar.map((u) => u.name)).toEqual(["Jordan Lee"])
    expect(DEMO_AVATAR).toMatch(/^data:image\/svg\+xml,/)
    for (const u of demoUsers) expect(u).toHaveProperty("avatar")
  })
})
