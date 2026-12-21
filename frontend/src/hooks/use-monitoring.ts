/**
 * M2 data: calendar, wanted list, monitoring, notifications, approvals,
 * server settings, limits and schedules. Same client and key scheme as
 * use-library: demo sessions talk to the simulated library, everyone else
 * to the API, and every key is scoped by the signed-in user.
 */
import {
  keepPreviousData,
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query"
import { toast } from "sonner"

import {
  ApiError,
  isPendingApproval,
  type ApprovalDecision,
  type ArtistPatch,
  type CalendarQuery,
  type NotificationsListing,
  type SettingsPatch,
  type UserPatch,
  useSession,
} from "@/api"
import {
  errorMessage,
  libraryKeys,
  useLibraryClient,
  useLibraryMutation,
} from "@/hooks/use-library"
import { avatarFor } from "@/lib/avatar"

export const WANTED_PAGE_SIZE = 100

export function useWanted() {
  const { client, mode, userId } = useLibraryClient()
  return useInfiniteQuery({
    queryKey: libraryKeys.wanted(mode, userId),
    queryFn: ({ pageParam }) =>
      client.wanted({ offset: pageParam, limit: WANTED_PAGE_SIZE }),
    initialPageParam: 0,
    getNextPageParam: (last, pages, lastParam) => {
      const seen = pages.reduce((n, p) => n + p.items.length, 0)
      return last.items.length && seen < last.total
        ? lastParam + WANTED_PAGE_SIZE
        : undefined
    },
    select: (data) => ({
      items: [
        ...new Map(
          data.pages.flatMap((p) => p.items).map((i) => [i.id, i])
        ).values(),
      ],
      total: data.pages.at(-1)?.total ?? 0,
    }),
  })
}

export function useCalendar(query: CalendarQuery) {
  const { client, mode, userId } = useLibraryClient()
  return useQuery({
    queryKey: [...libraryKeys.calendar(mode, userId), query],
    queryFn: () => client.calendar(query),
    placeholderData: keepPreviousData,
    staleTime: 60_000,
  })
}

export function useCalendarFeed(enabled = true) {
  const { client, mode, userId } = useLibraryClient()
  return useQuery({
    queryKey: [...libraryKeys.calendar(mode, userId), "feed"],
    queryFn: client.calendarFeed,
    enabled,
  })
}

/**
 * Creates (`"create"`) or replaces (`"rotate"`) the feed link. The link is a
 * secret shown once: callers keep it in component state from `onSuccess`.
 * `gcTime: 0` drops the result from the mutation cache as soon as the
 * component lets go, and only the `{exists}` query is refreshed.
 */
export function useIssueCalendarFeed() {
  const { client, mode, userId } = useLibraryClient()
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (action: "create" | "rotate") =>
      action === "create"
        ? client.createCalendarFeed()
        : client.rotateCalendarFeed(),
    gcTime: 0,
    onSuccess: (_link, action) => {
      toast.success(
        action === "create"
          ? "Calendar link created"
          : "New calendar link ready"
      )
    },
    onError: (error) => toast.error(errorMessage(error)),
    onSettled: () =>
      queryClient.invalidateQueries({
        queryKey: [...libraryKeys.calendar(mode, userId), "feed"],
      }),
  })
}

export function useNotifications() {
  const { client, mode, userId } = useLibraryClient()
  return useQuery({
    queryKey: libraryKeys.notifications(mode, userId),
    queryFn: () => client.notifications(),
    staleTime: 30_000,
    refetchInterval: mode === "live" ? 60_000 : false,
  })
}

/** Marks some (or all) read; the badge drops at once and rolls back on error. */
export function useMarkNotificationsRead() {
  const { client, mode, userId } = useLibraryClient()
  const queryClient = useQueryClient()
  const key = libraryKeys.notifications(mode, userId)
  return useMutation({
    mutationFn: (ids?: number[]) => client.markNotificationsRead(ids),
    onMutate: async (ids) => {
      await queryClient.cancelQueries({ queryKey: key })
      const previous = queryClient.getQueryData<NotificationsListing>(key)
      if (previous) {
        const match = (id: number) => !ids || ids.includes(id)
        const items = previous.items.map((n) =>
          match(n.id) ? { ...n, read: true } : n
        )
        const cleared = previous.items.filter(
          (n) => !n.read && match(n.id)
        ).length
        queryClient.setQueryData<NotificationsListing>(key, {
          items,
          unread: Math.max(0, previous.unread - cleared),
        })
      }
      return { previous }
    },
    onError: (error, _ids, context) => {
      if (context?.previous) queryClient.setQueryData(key, context.previous)
      toast.error(errorMessage(error))
    },
    onSettled: () => queryClient.invalidateQueries({ queryKey: key }),
  })
}

/**
 * PATCH an artist. A member who needs approval gets a 202 instead of the
 * artist: it stays unmonitored, and an admin decides in Approvals.
 * Weekly quotas (429) and other errors toast.
 */
export function useUpdateArtist() {
  return useLibraryMutation(
    (c, vars: { id: number; name: string; patch: ArtistPatch }) =>
      c.updateArtist(vars.id, vars.patch),
    {
      invalidates: [
        libraryKeys.library,
        libraryKeys.wanted,
        libraryKeys.calendar,
        libraryKeys.approvals,
      ],
      success: (r, vars) => {
        if (isPendingApproval(r)) {
          toast.info("Waiting for admin approval", {
            description: `${vars.name} is monitored once an admin approves.`,
          })
          return null
        }
        return r.monitored
          ? `Monitoring ${r.name}`
          : `Stopped monitoring ${r.name}`
      },
    }
  )
}

export function useServerSettings(enabled: boolean) {
  const { client, mode, userId } = useLibraryClient()
  return useQuery({
    queryKey: libraryKeys.settings(mode, userId),
    queryFn: client.settings,
    enabled,
  })
}

/** 422s are shown inline by the form, so they don't toast. */
export function useUpdateSettings() {
  return useLibraryMutation(
    (c, vars: { patch: SettingsPatch; section: string }) =>
      c.updateSettings(vars.patch),
    {
      invalidates: [
        libraryKeys.settings,
        libraryKeys.limits,
        libraryKeys.schedules,
      ],
      success: (_r, vars) => `${vars.section} saved`,
      handleError: (error) =>
        error instanceof Error && "status" in error && error.status === 422,
    }
  )
}

export function useTestNotifications() {
  return useLibraryMutation((c) => c.testNotifications(), {
    invalidates: [libraryKeys.notifications],
    success: () => "Test notification sent",
  })
}

export function useLimits(enabled: boolean) {
  const { client, mode, userId } = useLibraryClient()
  return useQuery({
    queryKey: libraryKeys.limits(mode, userId),
    queryFn: client.limits,
    enabled,
    refetchInterval: mode === "live" && enabled ? 30_000 : false,
  })
}

export function useSchedules(enabled: boolean) {
  const { client, mode, userId } = useLibraryClient()
  return useQuery({
    queryKey: libraryKeys.schedules(mode, userId),
    queryFn: client.schedules,
    enabled,
  })
}

export function useApprovals(enabled: boolean) {
  const { client, mode, userId } = useLibraryClient()
  return useQuery({
    queryKey: libraryKeys.approvals(mode, userId),
    queryFn: client.approvals,
    enabled,
  })
}

/**
 * Approve or reject. Approving can answer 409 when the member's weekly
 * quota is used up; that toasts with the item's name and the request stays
 * in the list.
 */
export function useDecideApproval() {
  return useLibraryMutation(
    (c, vars: { id: number; decision: ApprovalDecision; title: string }) =>
      c.decideApproval(vars.id, vars.decision),
    {
      invalidates: [
        libraryKeys.approvals,
        libraryKeys.jobs,
        libraryKeys.library,
        libraryKeys.wanted,
        libraryKeys.notifications,
      ],
      success: (_r, vars) =>
        vars.decision === "approve"
          ? `Approved: ${vars.title}`
          : `Rejected: ${vars.title}`,
      handleError: (error, vars) => {
        if (!(error instanceof ApiError) || error.status !== 409) return false
        toast.error(`Couldn't approve ${vars.title}`, {
          description: errorMessage(error),
        })
        return true
      },
    }
  )
}

export function useHouseholdUsers(enabled: boolean) {
  const { client, mode, userId } = useLibraryClient()
  return useQuery({
    queryKey: libraryKeys.users(mode, userId),
    queryFn: client.users,
    enabled,
  })
}

/**
 * A household member's avatar URL: yours from the session, others' from the
 * household list, which only admins can read (members get null for others).
 */
export function useUserAvatar(userId: number | null | undefined) {
  const { data: session } = useSession()
  const me = session?.user
  const users = useHouseholdUsers(
    me?.role === "admin" && userId != null && userId !== me.id
  )
  return avatarFor(userId, me, users.data)
}

export function useUpdateUser() {
  return useLibraryMutation(
    (c, vars: { id: number; name: string; patch: UserPatch }) =>
      c.updateUser(vars.id, vars.patch),
    {
      invalidates: [libraryKeys.users],
      success: (_r, vars) =>
        vars.patch.plex_login_granted === true
          ? `${vars.name} can sign in now`
          : vars.patch.plex_login_granted === false
            ? `${vars.name} can no longer sign in`
            : `Saved ${vars.name}`,
    }
  )
}
