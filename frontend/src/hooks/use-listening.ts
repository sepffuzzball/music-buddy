/**
 * M3 data: now playing, stats, recent listens, the submission token,
 * relays, history imports and (admins) the Plex webhook and account
 * mapping. Same client and key scheme as use-library: demo sessions talk to
 * the simulated library, everyone else to the API, and every key is scoped
 * by the signed-in user.
 */
import * as React from "react"
import {
  keepPreviousData,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query"
import { toast } from "sonner"

import {
  ApiError,
  type ImportFormat,
  type ListenToken,
  type RecentListensQuery,
  type RelayTarget,
  type StatsQuery,
} from "@/api"
import {
  errorMessage,
  libraryKeys,
  useLibraryClient,
  useLibraryMutation,
} from "@/hooks/use-library"
import { jobState } from "@/lib/library"

/** How often Home asks who is playing (SCR-07). */
export const NOW_PLAYING_POLL_MS = 15_000

export function useNowPlaying() {
  const { client, mode, userId } = useLibraryClient()
  return useQuery({
    queryKey: [...libraryKeys.listening(mode, userId), "now-playing"],
    queryFn: client.nowPlaying,
    refetchInterval: NOW_PLAYING_POLL_MS,
    staleTime: 5_000,
  })
}

/** The viewer's browser time zone, if it reports one. */
export function browserTimeZone(): string | undefined {
  try {
    const zone = Intl.DateTimeFormat().resolvedOptions().timeZone
    return zone || undefined
  } catch {
    return undefined
  }
}

export function useStats(query: StatsQuery, enabled = true) {
  const { client, mode, userId } = useLibraryClient()
  const tz = browserTimeZone()
  const scoped = tz ? { ...query, tz } : query
  return useQuery({
    queryKey: [...libraryKeys.listening(mode, userId), "stats", scoped],
    queryFn: () => client.stats(scoped),
    enabled,
    placeholderData: keepPreviousData,
    staleTime: 60_000,
  })
}

export function useRecentListens(query: RecentListensQuery, enabled = true) {
  const { client, mode, userId } = useLibraryClient()
  return useQuery({
    queryKey: [...libraryKeys.listening(mode, userId), "recent", query],
    queryFn: () => client.recentListens(query),
    enabled,
    placeholderData: keepPreviousData,
    staleTime: 30_000,
  })
}

export function useListenToken() {
  const { client, mode, userId } = useLibraryClient()
  return useQuery({
    queryKey: [...libraryKeys.listening(mode, userId), "token"],
    queryFn: client.listenToken,
  })
}

/**
 * Creates or rotates the submission token. It is a secret shown once:
 * callers keep it in component state from `onSuccess`, the mutation cache
 * drops it (`gcTime: 0`), and only the `{exists}` query is refreshed.
 */
export function useIssueListenToken() {
  const { client, mode, userId } = useLibraryClient()
  const queryClient = useQueryClient()
  return useMutation<ListenToken, Error, "create" | "rotate">({
    mutationFn: () => client.issueListenToken(),
    gcTime: 0,
    onSuccess: (_token, action) =>
      toast.success(
        action === "create" ? "Submission token created" : "New token ready"
      ),
    onError: (error) => toast.error(errorMessage(error)),
    onSettled: () =>
      queryClient.invalidateQueries({
        queryKey: [...libraryKeys.listening(mode, userId), "token"],
      }),
  })
}

export function useRelay() {
  const { client, mode, userId } = useLibraryClient()
  return useQuery({
    queryKey: [...libraryKeys.listening(mode, userId), "relay"],
    queryFn: client.relay,
  })
}

const relayKey = libraryKeys.listening

/** Sends this tab to Last.fm; its callback returns to /settings. */
export function useConnectLastfm() {
  return useLibraryMutation((c) => c.connectLastfm(), {
    invalidates: [relayKey],
    success: (result) => {
      window.location.assign(result.url)
      return null
    },
  })
}

/** 400 (token refused) is shown inline by the form. */
export function useLinkListenBrainz() {
  return useLibraryMutation((c, token: string) => c.linkListenBrainz(token), {
    invalidates: [relayKey],
    success: (r) =>
      r.username
        ? `Relaying to ListenBrainz as ${r.username}`
        : "ListenBrainz linked",
    handleError: (error) =>
      error instanceof ApiError && [400, 422].includes(error.status),
  })
}

const relayName: Record<RelayTarget, string> = {
  lastfm: "Last.fm",
  listenbrainz: "ListenBrainz",
}

export function useUnlinkRelay() {
  return useLibraryMutation((c, target: RelayTarget) => c.unlinkRelay(target), {
    invalidates: [relayKey],
    success: (_r, target) => `${relayName[target]} unlinked`,
  })
}

/** 413 and validation errors are shown inline by the import form. */
export function useImportListens() {
  return useLibraryMutation(
    (c, vars: { file: File; format: ImportFormat }) =>
      c.importListens(vars.file, vars.format),
    {
      invalidates: [libraryKeys.jobs],
      success: () => "History import started",
      handleError: (error) =>
        error instanceof ApiError && [400, 413, 422].includes(error.status),
    }
  )
}

/**
 * One job from the jobs list, polled while it runs (the list polls on its
 * own only on live servers). Finishing an import refreshes stats.
 */
export function useJob(id: number | null) {
  const { client, mode, userId } = useLibraryClient()
  const query = useQuery({
    queryKey: libraryKeys.jobs(mode, userId),
    queryFn: client.jobs,
    enabled: id !== null,
    refetchInterval: (q) => {
      const job = q.state.data?.jobs.find((j) => j.id === id)
      return job && ["queued", "running"].includes(jobState(job.status))
        ? 2_000
        : false
    },
  })
  const job = query.data?.jobs.find((j) => j.id === id)
  const done = job ? jobState(job.status) === "done" : false
  const queryClient = useQueryClient()
  React.useEffect(() => {
    if (done)
      void queryClient.invalidateQueries({
        queryKey: libraryKeys.listening(mode, userId),
      })
  }, [done, queryClient, mode, userId])
  return { ...query, job }
}

export function usePlexWebhook(enabled: boolean) {
  const { client, mode, userId } = useLibraryClient()
  return useQuery({
    queryKey: [...libraryKeys.plex(mode, userId), "webhook"],
    queryFn: client.plexWebhook,
    enabled,
  })
}

/** The webhook URL is a secret shown once; see useIssueListenToken. */
export function useRotatePlexWebhook() {
  const { client, mode, userId } = useLibraryClient()
  const queryClient = useQueryClient()
  return useMutation<{ url: string }, Error, "create" | "rotate">({
    mutationFn: () => client.rotatePlexWebhook(),
    gcTime: 0,
    onSuccess: (_r, action) =>
      toast.success(
        action === "create" ? "Webhook URL created" : "New webhook URL ready"
      ),
    onError: (error) => toast.error(errorMessage(error)),
    onSettled: () =>
      queryClient.invalidateQueries({
        queryKey: [...libraryKeys.plex(mode, userId), "webhook"],
      }),
  })
}

export function usePlexAccounts(enabled: boolean) {
  const { client, mode, userId } = useLibraryClient()
  return useQuery({
    queryKey: [...libraryKeys.plex(mode, userId), "accounts"],
    queryFn: client.plexAccounts,
    enabled,
  })
}

/** Remapping re-attributes listens, so stats and history refresh too. */
export function useMapPlexAccount() {
  return useLibraryMutation(
    (c, vars: { id: number; userId: number | null; label: string }) =>
      c.mapPlexAccount(vars.id, vars.userId),
    {
      invalidates: [libraryKeys.plex, libraryKeys.listening],
      success: (r, vars) =>
        r.user
          ? `${vars.label} now counts for ${r.user.name}`
          : `${vars.label} unassigned`,
    }
  )
}
