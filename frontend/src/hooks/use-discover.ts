/**
 * M4 data: the discovery feed, its actions and feedback, refreshes, and
 * per-person auto-add preferences. Same client and key scheme as
 * use-library: demo sessions talk to the simulated library, everyone else
 * to the API, and every key is `["discover", userId, mode, ...]`.
 */
import * as React from "react"
import {
  keepPreviousData,
  useMutation,
  useQuery,
  useQueryClient,
  type QueryClient,
  type QueryKey,
} from "@tanstack/react-query"
import { toast } from "sonner"

import {
  ApiError,
  SNOOZE_DAYS,
  type DiscoverFeed,
  type DiscoverFeedbackKind,
  type DiscoverItem,
  type DiscoverQuery,
  type DiscoverRefreshScope,
  type DiscoveryPrefs,
  type DiscoveryPrefsPatch,
} from "@/api"
import {
  errorMessage,
  libraryKeys,
  useLibraryClient,
  useLibraryMutation,
  type LibraryKey,
} from "@/hooks/use-library"
import { discoverConflict } from "@/lib/discover"

/** How often a feed is re-read while it is being rebuilt. */
export const DISCOVER_POLL_MS = 1_500

const feedRoot = (key: readonly unknown[]): QueryKey => [...key, "feed"]

export function useDiscoverFeed(query: DiscoverQuery, enabled = true) {
  const { client, mode, userId } = useLibraryClient()
  return useQuery({
    queryKey: [...feedRoot(libraryKeys.discover(mode, userId)), query],
    queryFn: () => client.discover(query),
    enabled,
    placeholderData: keepPreviousData,
    staleTime: 60_000,
    refetchInterval: (q) =>
      q.state.data?.refreshing ? DISCOVER_POLL_MS : false,
  })
}

export function useDiscoverFeedback(enabled = true) {
  const { client, mode, userId } = useLibraryClient()
  return useQuery({
    queryKey: [...libraryKeys.discover(mode, userId), "feedback"],
    queryFn: client.discoverFeedback,
    enabled,
  })
}

/** Where an item sat in each cached feed, to put it back on undo. */
type Placement = [QueryKey, number][]

/**
 * Takes an artist out of every cached feed. In-flight reads are cancelled
 * first, or they would land (or revert) with the artist still in them.
 */
async function removeFromFeeds(
  queryClient: QueryClient,
  root: QueryKey,
  artistKey: string
): Promise<Placement> {
  await queryClient.cancelQueries({ queryKey: root })
  const placed: Placement = []
  for (const [key, data] of queryClient.getQueriesData<DiscoverFeed>({
    queryKey: root,
  })) {
    const index = data?.items.findIndex((i) => i.artist_key === artistKey)
    if (!data || index === undefined || index < 0) continue
    placed.push([key, index])
    queryClient.setQueryData<DiscoverFeed>(key, {
      ...data,
      items: data.items.filter((i) => i.artist_key !== artistKey),
    })
  }
  return placed
}

function restoreToFeeds(
  queryClient: QueryClient,
  item: DiscoverItem,
  placed: Placement
) {
  for (const [key, index] of placed) {
    queryClient.setQueryData<DiscoverFeed>(key, (old) => {
      if (!old || old.items.some((i) => i.artist_key === item.artist_key)) {
        return old
      }
      const items = [...old.items]
      items.splice(Math.min(index, items.length), 0, item)
      return { ...old, items }
    })
  }
}

/** Everything an add or grab can change elsewhere in the app. */
const AFTER_ADD: LibraryKey[] = [
  libraryKeys.discover,
  libraryKeys.library,
  libraryKeys.jobs,
  libraryKeys.wanted,
  libraryKeys.calendar,
  libraryKeys.approvals,
  libraryKeys.notifications,
]

function useAfterAdd() {
  const { mode, userId } = useLibraryClient()
  const queryClient = useQueryClient()
  return React.useCallback(
    async (item: DiscoverItem) => {
      await removeFromFeeds(
        queryClient,
        feedRoot(libraryKeys.discover(mode, userId)),
        item.artist_key
      )
      await Promise.all(
        AFTER_ADD.map((key) =>
          queryClient.invalidateQueries({ queryKey: key(mode, userId) })
        )
      )
    },
    [queryClient, mode, userId]
  )
}

export const APPROVAL_TOAST = "Waiting for admin approval"

/**
 * Add & monitor (DIS-06). Members who need approval queue it (USR-04).
 * Errors, 409s included, toast the server's detail as is.
 */
export function useDiscoverAdd() {
  const { client } = useLibraryClient()
  const afterAdd = useAfterAdd()
  return useMutation({
    mutationFn: (item: DiscoverItem) => client.discoverAdd(item.id),
    onSuccess: async (result, item) => {
      if (result.status === "pending_approval") {
        toast(APPROVAL_TOAST, {
          description: `An admin approves adding ${item.name} before it's monitored.`,
        })
      } else {
        toast.success(`Monitoring ${item.name}`, {
          description: "New releases will be picked up as they land.",
        })
      }
      await afterAdd(item)
    },
    onError: (error) => toast.error(errorMessage(error)),
  })
}

/**
 * Grab one album (DIS-06). "no_album" keeps the card and is shown on it, as
 * is any 409 (TIDAL not connected, identity conflict), with the server's
 * own words (see discoverConflict).
 */
export function useDiscoverGrab() {
  const { client } = useLibraryClient()
  const afterAdd = useAfterAdd()
  return useMutation({
    mutationFn: (item: DiscoverItem) => client.discoverGrab(item.id),
    onSuccess: async (result, item) => {
      if (result.status === "no_album") return
      if (result.status === "pending_approval") {
        toast(APPROVAL_TOAST, {
          description: `An admin approves the album by ${item.name} before it downloads.`,
        })
      } else {
        toast.success(`Grabbing an album by ${item.name}`, {
          description: "It's in the download queue.",
        })
      }
      await afterAdd(item)
    },
    onError: (error) => {
      if (!discoverConflict(error)) toast.error(errorMessage(error))
    },
  })
}

/**
 * Later / Not interested: the card goes at once, with an Undo toast that
 * puts it back and deletes the feedback. A failed request restores it.
 */
export function useHideRecommendation() {
  const { client, mode, userId } = useLibraryClient()
  const queryClient = useQueryClient()
  return React.useCallback(
    (item: DiscoverItem, kind: DiscoverFeedbackKind) => {
      const root = libraryKeys.discover(mode, userId)
      const removed = removeFromFeeds(
        queryClient,
        feedRoot(root),
        item.artist_key
      )
      const feedbackKey = [...root, "feedback"]
      const request: Promise<boolean> = removed.then(async (placed) => {
        try {
          await (kind === "snoozed"
            ? client.discoverSnooze(item.id, SNOOZE_DAYS)
            : client.discoverDismiss(item.id))
        } catch (error) {
          restoreToFeeds(queryClient, item, placed)
          toast.error(errorMessage(error))
          return false
        }
        void queryClient.invalidateQueries({ queryKey: feedbackKey })
        return true
      })
      const undo = async () => {
        restoreToFeeds(queryClient, item, await removed)
        // Wait for the hide to land before taking it back.
        if (!(await request)) return
        try {
          await client.restoreDiscoverFeedback(item.artist_key)
          toast.success(`${item.name} is back in your picks`)
        } catch (error) {
          toast.error(errorMessage(error))
        }
        await queryClient.invalidateQueries({ queryKey: root })
      }
      const message =
        kind === "snoozed"
          ? `${item.name} hidden for ${SNOOZE_DAYS} days`
          : `You won't see ${item.name} again`
      toast(message, {
        description: "Restore it any time from Hidden artists.",
        action: { label: "Undo", onClick: () => void undo() },
      })
      return { request, undo }
    },
    [client, queryClient, mode, userId]
  )
}

/** Restore from the Hidden artists list. */
export function useRestoreFeedback() {
  return useLibraryMutation(
    (c, vars: { artistKey: string; name: string }) =>
      c.restoreDiscoverFeedback(vars.artistKey),
    {
      invalidates: [libraryKeys.discover],
      success: (_r, vars) => `${vars.name} can be suggested again`,
    }
  )
}

/** On demand refresh (DIS-09); 429 when asked again too soon. */
export function useRefreshDiscover() {
  return useLibraryMutation(
    (c, scope: DiscoverRefreshScope) => c.refreshDiscover(scope),
    { invalidates: [libraryKeys.discover] }
  )
}

export function useDiscoveryPrefs() {
  const { client, mode, userId } = useLibraryClient()
  return useQuery({
    queryKey: [...libraryKeys.discover(mode, userId), "prefs"],
    queryFn: client.discoveryPrefs,
  })
}

/** Admins: one member's preferences (Users page). */
export function useMemberDiscoveryPrefs(memberId: number | null) {
  const { client, mode, userId } = useLibraryClient()
  return useQuery({
    queryKey: [...libraryKeys.discover(mode, userId), "member-prefs", memberId],
    queryFn: () => client.memberDiscoveryPrefs(memberId!),
    enabled: memberId !== null,
  })
}

/**
 * Saves your own preferences, or (with `memberId`, admins) a member's.
 * 422s are shown inline by the form.
 */
export function useUpdateDiscoveryPrefs() {
  return useLibraryMutation<
    { patch: DiscoveryPrefsPatch; memberId?: number; name?: string },
    DiscoveryPrefs
  >(
    (c, vars) =>
      vars.memberId === undefined
        ? c.updateDiscoveryPrefs(vars.patch)
        : c.updateMemberDiscoveryPrefs(vars.memberId, vars.patch),
    {
      invalidates: [libraryKeys.discover],
      success: (_r, vars) =>
        vars.name
          ? `Saved discovery settings for ${vars.name}`
          : "Discovery settings saved",
      handleError: (error) => error instanceof ApiError && error.status === 422,
    }
  )
}
