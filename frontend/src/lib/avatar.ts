import type { User } from "@/api"

/**
 * A person's avatar URL: the signed-in user's own from the session, anyone
 * else's from the household list (admins only get that list). Null when
 * unknown, so the caller shows initials.
 */
export function avatarFor(
  userId: number | null | undefined,
  me: Pick<User, "id" | "avatar"> | null | undefined,
  household: readonly Pick<User, "id" | "avatar">[] | undefined
): string | null {
  if (userId == null) return null
  if (me && me.id === userId && me.avatar !== undefined) return me.avatar
  return household?.find((u) => u.id === userId)?.avatar ?? null
}
