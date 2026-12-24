import * as React from "react"
import {
  keepPreviousData,
  useInfiniteQuery,
  useIsMutating,
  useMutation,
  useQuery,
  useQueryClient,
  type QueryKey,
} from "@tanstack/react-query"
import { toast } from "sonner"

import {
  api,
  ApiError,
  createApiClient,
  reviewTotal,
  useSession,
  type ApiClient,
  type JobAction,
  type LibraryListing,
  type MonitorPolicy,
  type ReleaseType,
  type ReviewFile,
  type Role,
  type TidalKind,
  type UserScope,
} from "@/api"
import { createLibraryTransport, DEMO_LIBRARY_KEY } from "@/demo"
import { JOBS_PAGE_SIZE, jobState } from "@/lib/library"

export const LIBRARY_PAGE_SIZE = 100

/** The value after it has stopped changing for `ms`, for search inputs. */
export function useDebounced<T>(value: T, ms = 250) {
  const [debounced, setDebounced] = React.useState(value)
  React.useEffect(() => {
    const id = window.setTimeout(() => setDebounced(value), ms)
    return () => window.clearTimeout(id)
  }, [value, ms])
  return debounced
}

const demoClients = new Map<string, ApiClient>()

/**
 * One simulated-library client per user, so it mimics admin-only routes and
 * per-user job lists.
 */
function demoClientFor(role: Role | null, userId: UserScope) {
  const id = `${role}:${userId}`
  let client = demoClients.get(id)
  if (!client) {
    client = createApiClient(
      createLibraryTransport({
        seed: "demo",
        key: DEMO_LIBRARY_KEY,
        latencyMs: 250,
        role: () => role,
        userId: () => userId,
      })
    )
    demoClients.set(id, client)
  }
  return client
}

/**
 * Demo sessions never reach the network for library data: they talk to the
 * simulated library in sessionStorage. Everyone else uses the real API.
 * `userId` scopes every query key, so cached data never crosses accounts.
 */
export function useLibraryClient() {
  const { data: session } = useSession()
  const userId: UserScope = session?.user?.id ?? null
  if (!session?.demo) return { client: api, mode: "live" as const, userId }
  const client = demoClientFor(session.user?.role ?? null, userId)
  return { client, mode: "demo" as const, userId }
}

type Mode = ReturnType<typeof useLibraryClient>["mode"]

/** Every key is `[root, userId, mode, ...]`; see PROTECTED_QUERY_ROOTS. */
export const libraryKeys = {
  tidal: (mode: Mode, userId: UserScope) => ["tidal", userId, mode] as const,
  catalogRoot: (mode: Mode, userId: UserScope) =>
    ["catalog", userId, mode] as const,
  catalog: (mode: Mode, userId: UserScope, q: string) =>
    ["catalog", userId, mode, q] as const,
  artistAlbums: (mode: Mode, userId: UserScope, id: string) =>
    ["catalog", userId, mode, "artist", id] as const,
  library: (mode: Mode, userId: UserScope) =>
    ["library", userId, mode] as const,
  jobs: (mode: Mode, userId: UserScope) => ["jobs", userId, mode] as const,
  wanted: (mode: Mode, userId: UserScope) => ["wanted", userId, mode] as const,
  calendar: (mode: Mode, userId: UserScope) =>
    ["calendar", userId, mode] as const,
  notifications: (mode: Mode, userId: UserScope) =>
    ["notifications", userId, mode] as const,
  settings: (mode: Mode, userId: UserScope) =>
    ["settings", userId, mode] as const,
  limits: (mode: Mode, userId: UserScope) => ["limits", userId, mode] as const,
  schedules: (mode: Mode, userId: UserScope) =>
    ["schedules", userId, mode] as const,
  approvals: (mode: Mode, userId: UserScope) =>
    ["approvals", userId, mode] as const,
  users: (mode: Mode, userId: UserScope) => ["users", userId, mode] as const,
  listening: (mode: Mode, userId: UserScope) =>
    ["listening", userId, mode] as const,
  plex: (mode: Mode, userId: UserScope) => ["plex", userId, mode] as const,
  discover: (mode: Mode, userId: UserScope) =>
    ["discover", userId, mode] as const,
  review: (mode: Mode, userId: UserScope) => ["review", userId, mode] as const,
}

export type LibraryKey = (mode: Mode, userId: UserScope) => QueryKey

/** Whether another page is worth asking for: albums or review still short. */
export function nextLibraryOffset(
  pages: LibraryListing[],
  pageParams: unknown[],
  pageSize = LIBRARY_PAGE_SIZE
): number | undefined {
  const last = pages.at(-1)
  if (!last) return undefined
  // The server pages albums and review with the same offset, so an empty
  // page means both have run dry even if a total claims otherwise.
  if (last.albums.length === 0 && last.review.length === 0) return undefined
  const albums = pages.reduce((n, p) => n + p.albums.length, 0)
  const review = pages.reduce((n, p) => n + p.review.length, 0)
  const more = albums < last.total || review < reviewTotal(last)
  return more ? Number(pageParams.at(-1) ?? 0) + pageSize : undefined
}

/** The pages merged into one listing (deduped by id) plus what is left. */
export function mergeLibraryPages(pages: LibraryListing[]) {
  const byId = <T extends { id: number }>(rows: T[]) => [
    ...new Map(rows.map((r) => [r.id, r])).values(),
  ]
  const last = pages.at(-1)
  const listing = {
    albums: byId(pages.flatMap((p) => p.albums)),
    artists: byId(pages.flatMap((p) => p.artists)),
    review: byId(pages.flatMap((p) => p.review)),
    total: last?.total ?? 0,
    review_total: last ? reviewTotal(last) : 0,
  } satisfies LibraryListing
  return {
    ...listing,
    moreAlbums: listing.albums.length < listing.total,
    moreReview: listing.review.length < listing.review_total,
  }
}

export function errorMessage(error: unknown) {
  if (error instanceof ApiError) return error.message
  return error instanceof Error ? error.message : "Something went wrong"
}

export function useTidalStatus({ enabled = true }: { enabled?: boolean } = {}) {
  const { client, mode, userId } = useLibraryClient()
  return useQuery({
    queryKey: libraryKeys.tidal(mode, userId),
    queryFn: client.tidalStatus,
    staleTime: 30_000,
    enabled,
  })
}

/**
 * `minLength` 1 is for matching a library artist, whose name may be one
 * character; general search keeps 2. An empty query never searches.
 */
export function useCatalogSearch(
  q: string,
  { minLength = 2 }: { minLength?: 1 | 2 } = {}
) {
  const { client, mode, userId } = useLibraryClient()
  const query = q.trim()
  return useQuery({
    queryKey: libraryKeys.catalog(mode, userId, query),
    queryFn: () => client.searchCatalog(query),
    enabled: query.length >= minLength,
    staleTime: 60_000,
    retry: false,
    placeholderData: keepPreviousData,
  })
}

export function useArtistAlbums(artistId: string | null) {
  const { client, mode, userId } = useLibraryClient()
  return useQuery({
    queryKey: libraryKeys.artistAlbums(mode, userId, artistId ?? ""),
    queryFn: () => client.artistAlbums(artistId!),
    enabled: artistId !== null,
    staleTime: 60_000,
    retry: false,
  })
}

/** First page of the library: feeds Home, search and the album dialog. */
export function useLibrarySnapshot() {
  const { client, mode, userId } = useLibraryClient()
  return useQuery({
    queryKey: [...libraryKeys.library(mode, userId), "snapshot"],
    queryFn: () => client.library({ limit: LIBRARY_PAGE_SIZE }),
    staleTime: 15_000,
  })
}

/** The Library page: filtered, paged with "Show more". */
export function useLibraryPages(q: string, enabled = true) {
  const { client, mode, userId } = useLibraryClient()
  const query = q.trim()
  return useInfiniteQuery({
    enabled,
    queryKey: [...libraryKeys.library(mode, userId), "pages", query],
    queryFn: ({ pageParam }) =>
      client.library({ q: query, offset: pageParam, limit: LIBRARY_PAGE_SIZE }),
    initialPageParam: 0,
    // One quick retry; after that the page offers Retry instead of looping.
    retry: 1,
    // Albums and review page independently: keep going while either is short.
    getNextPageParam: (_last, pages, _param, params) =>
      nextLibraryOffset(pages, params),
    placeholderData: keepPreviousData,
    select: (data) => mergeLibraryPages(data.pages),
  })
}

/**
 * Library > Artists: every matching artist in one request, filtered on the
 * server, so the list (and its scrollbar) is complete from the start.
 */
export function useArtists(q: string, enabled = true) {
  const { client, mode, userId } = useLibraryClient()
  const query = q.trim()
  return useQuery({
    // Under library, so monitor and download changes refresh it.
    queryKey: [...libraryKeys.library(mode, userId), "artists", query],
    queryFn: () => client.artists({ q: query }),
    enabled,
    retry: 1,
    placeholderData: keepPreviousData,
  })
}

/** Whole-library counts for the overview; refreshed by library mutations. */
export function useLibrarySummary() {
  const { client, mode, userId } = useLibraryClient()
  return useQuery({
    queryKey: [...libraryKeys.library(mode, userId), "summary"],
    queryFn: client.librarySummary,
    staleTime: 15_000,
    retry: 1,
  })
}

const isStatus = (error: unknown, ...statuses: number[]) =>
  error instanceof ApiError && statuses.includes(error.status)

/**
 * Library artists by name for the global search (server-side, so artists
 * past the first library page are found too). Short queries don't run.
 */
export function useArtistSearch(q: string, limit = 8) {
  const { client, mode, userId } = useLibraryClient()
  const query = q.trim()
  return useQuery({
    queryKey: [
      ...libraryKeys.library(mode, userId),
      "artist-search",
      query,
      limit,
    ],
    queryFn: () => client.artists({ q: query, limit }),
    enabled: query.length >= 2,
    staleTime: 15_000,
    retry: false,
    placeholderData: keepPreviousData,
  })
}

/** The artist page; a 404 is final (no retries). */
export function useArtistDetail(id: number | null) {
  const { client, mode, userId } = useLibraryClient()
  return useQuery({
    queryKey: [...libraryKeys.library(mode, userId), "artist", id],
    queryFn: () => client.artist(id!),
    enabled: id !== null,
    retry: (count, error) => !isStatus(error, 400, 404) && count < 2,
  })
}

/**
 * TIDAL photo, bio and popular tracks for the artist page. Loaded on its
 * own so a TIDAL problem never holds up the library sections; the page
 * offers a retry instead of retrying here.
 */
export function useArtistTidal(id: number | null, enabled = true) {
  const { client, mode, userId } = useLibraryClient()
  return useQuery({
    queryKey: ["artists", userId, mode, id, "tidal"],
    queryFn: () => client.artistTidal(id!),
    enabled: id !== null && enabled,
    staleTime: 5 * 60_000,
    retry: false,
  })
}

/**
 * Admin: link a library artist to a TIDAL artist. Leaves monitoring, policy
 * and local albums alone. Errors (including 409 conflicts) go to the caller;
 * a 409 still refreshes the library so another tab's link shows.
 */
export function useMatchTidalArtist() {
  const { client, mode, userId } = useLibraryClient()
  const queryClient = useQueryClient()
  const invalidate = (artistId: number) =>
    Promise.all([
      queryClient.invalidateQueries({
        queryKey: libraryKeys.library(mode, userId),
      }),
      queryClient.invalidateQueries({
        queryKey: ["artists", userId, mode, artistId, "tidal"],
      }),
    ])
  return useMutation({
    mutationFn: (vars: { artistId: number; tidalId: string }) =>
      client.matchTidalArtist(vars.artistId, vars.tidalId),
    onSuccess: (_result, vars) => invalidate(vars.artistId),
    onError: async (error, vars) => {
      if (error instanceof ApiError && error.status === 409) {
        await invalidate(vars.artistId)
      }
    },
  })
}

export function useJobs() {
  const { client, mode, userId } = useLibraryClient()
  return useQuery({
    queryKey: libraryKeys.jobs(mode, userId),
    queryFn: client.jobs,
    staleTime: 5_000,
    // Live progress while something is in flight on a real server.
    refetchInterval: (query) =>
      mode === "live" &&
      query.state.data?.jobs.some((j) =>
        ["queued", "running"].includes(jobState(j.status))
      )
        ? 4_000
        : false,
  })
}

/**
 * One page of jobs for the Jobs page, optionally of one type. Keyed under
 * jobs, so job mutations refresh it too; polls while a listed job is queued
 * or running on a real server.
 */
export function useJobsPage({
  kind,
  offset,
  limit = JOBS_PAGE_SIZE,
}: {
  kind?: string
  offset: number
  limit?: number
}) {
  const { client, mode, userId } = useLibraryClient()
  return useQuery({
    queryKey: [
      ...libraryKeys.jobs(mode, userId),
      "page",
      kind ?? "",
      offset,
      limit,
    ],
    queryFn: () => client.jobsPage({ kind, offset, limit }),
    staleTime: 5_000,
    // No placeholder rows: a page never shows (or acts on) another page's,
    // filter's or account's jobs while it loads.
    refetchInterval: (query) =>
      mode === "live" &&
      query.state.data?.jobs.some((j) =>
        ["queued", "running"].includes(jobState(j.status))
      )
        ? 4_000
        : false,
  })
}

/**
 * A job's attempts, loaded on demand (pass `enabled` once the row is
 * expanded). Keyed under jobs, so job mutations refresh it too. `version`
 * (e.g. the job's status and attempt count) refetches an open list when the
 * job moves on, as polling only refreshes the jobs list itself.
 */
export function useJobRuns(id: number, enabled: boolean, version = "") {
  const { client, mode, userId } = useLibraryClient()
  return useQuery({
    queryKey: [...libraryKeys.jobs(mode, userId), "runs", id, version],
    queryFn: () => client.jobRuns(id),
    enabled,
    staleTime: 10_000,
  })
}

export function useLibraryMutation<TVars, TResult>(
  run: (client: ApiClient, vars: TVars) => Promise<TResult>,
  options: {
    /** Groups mutations, e.g. to tell whether any of a kind is in flight. */
    mutationKey?: QueryKey
    invalidates: LibraryKey[]
    success?: (result: TResult, vars: TVars) => string | null
    /** Return true when the error is shown elsewhere (e.g. inline). */
    handleError?: (error: unknown, vars: TVars) => boolean
  }
) {
  const { client, mode, userId } = useLibraryClient()
  const queryClient = useQueryClient()
  return useMutation({
    mutationKey: options.mutationKey,
    mutationFn: (vars: TVars) => run(client, vars),
    onSuccess: async (result, vars) => {
      const message = options.success?.(result, vars)
      if (message) toast.success(message)
      await Promise.all(
        options.invalidates.map((key) =>
          queryClient.invalidateQueries({ queryKey: key(mode, userId) })
        )
      )
    },
    onError: (error, vars) => {
      if (!options.handleError?.(error, vars)) toast.error(errorMessage(error))
    },
  })
}

/** Toast text for adds that may wait for an admin (USR-04). */
export const pendingApproval = (result: { status?: string } | undefined) =>
  result?.status === "pending_approval"

/** Download account sign-in (admin): answers with the TIDAL URL to open. */
export function useConnectTidal() {
  return useLibraryMutation((c, kind: TidalKind) => c.connectTidal(kind), {
    invalidates: [],
  })
}

/**
 * Personal account (any user): sends this tab to TIDAL. The server callback
 * links it and redirects back to /settings, so there is nothing to paste.
 */
export function useConnectPersonalTidal() {
  return useLibraryMutation((c) => c.connectTidal("personal"), {
    invalidates: [],
    success: (result) => {
      window.location.assign(result.url)
      return null
    },
  })
}

export function useCompleteTidal() {
  return useLibraryMutation(
    (c, redirect: string) => c.completeTidal(redirect),
    {
      invalidates: [
        libraryKeys.tidal,
        libraryKeys.jobs,
        libraryKeys.catalogRoot,
      ],
      success: () => "TIDAL account linked",
    }
  )
}

export function useDisconnectTidal() {
  return useLibraryMutation((c, kind: TidalKind) => c.disconnectTidal(kind), {
    invalidates: [libraryKeys.tidal, libraryKeys.jobs, libraryKeys.catalogRoot],
    success: (_r, kind) =>
      kind === "download"
        ? "Shared download account unlinked"
        : "Your TIDAL account is unlinked",
  })
}

export function useImportLibrary() {
  return useLibraryMutation((c) => c.importLibrary(), {
    invalidates: [libraryKeys.library, libraryKeys.jobs],
    success: () => "Library import started",
  })
}

/**
 * Shared by every import-match action (match, ignore, recycle), so the page
 * can hold off new ones while one is in flight (see useReviewActionPending).
 */
export const REVIEW_ACTION_KEY = ["library-review-action"] as const

/** Whether any import-match action is in flight, on any row. */
export function useReviewActionPending() {
  return useIsMutating({ mutationKey: REVIEW_ACTION_KEY }) > 0
}

export function useResolveReview() {
  return useLibraryMutation(
    (c, vars: { id: number; mbid: string; label: string }) =>
      c.resolveReview(vars.id, vars.mbid),
    {
      mutationKey: REVIEW_ACTION_KEY,
      invalidates: [libraryKeys.library],
      success: (_r, vars) => `Matched ${vars.label}`,
    }
  )
}

/** Admin: keep the file and stop flagging it, even on re-import. */
export function useIgnoreReview() {
  return useLibraryMutation(
    (c, vars: { id: number; label: string }) => c.ignoreReview(vars.id),
    {
      mutationKey: REVIEW_ACTION_KEY,
      invalidates: [libraryKeys.library],
      success: (_r, vars) => `Ignored ${vars.label}; the file stays as is`,
    }
  )
}

/**
 * Admin: where a review track's file is right now. A mutation, not a query,
 * on purpose: it runs only when the recycle dialog opens and is never cached,
 * so the dialog never shows (or confirms) a path from an earlier look.
 * Errors are shown inline in the dialog.
 */
export function useReviewFile() {
  return useLibraryMutation((c, id: number) => c.reviewFile(id), {
    invalidates: [],
    handleError: () => true,
  })
}

/**
 * Admin: what re-syncing an artist from TIDAL would do. A mutation, so it
 * is asked fresh each time the dialog opens and never served from cache.
 */
export function useArtistResyncPreview() {
  return useLibraryMutation((c, id: number) => c.artistResyncPreview(id), {
    invalidates: [],
    handleError: () => true,
  })
}

/**
 * Admin: start the re-sync previewed (by version). Errors are left to the
 * dialog to show inline; the library, artist page, summary, wanted list
 * and jobs all refresh.
 */
export function useArtistResync() {
  return useLibraryMutation(
    (c, vars: { id: number; version: string }) =>
      c.artistResync(vars.id, vars.version),
    {
      invalidates: [
        libraryKeys.library,
        libraryKeys.jobs,
        libraryKeys.wanted,
        libraryKeys.calendar,
      ],
      handleError: () => true,
    }
  )
}

/** Admin: move the file to recycle, echoing the path and version shown. */
export function useRecycleReview() {
  return useLibraryMutation(
    (c, vars: { id: number; file: ReviewFile; label: string }) =>
      c.recycleReview(vars.id, vars.file),
    {
      mutationKey: REVIEW_ACTION_KEY,
      invalidates: [libraryKeys.library],
      success: (_r, vars) => `Moved ${vars.label} to the recycle folder`,
      handleError: (error, vars) => {
        toast.error(`Couldn't recycle ${vars.label}`, {
          description: errorMessage(error),
        })
        return true
      },
    }
  )
}

export function useAddArtist({
  inlineConflicts = false,
}: {
  /** Leave 409s (e.g. an ambiguous name) to the caller to show inline. */
  inlineConflicts?: boolean
} = {}) {
  return useLibraryMutation(
    (
      c,
      vars: {
        tidalId: string
        name: string
        policy?: MonitorPolicy
        releaseTypes?: ReleaseType[]
      }
    ) =>
      c.addArtist(vars.tidalId, vars.name, {
        policy: vars.policy,
        release_types: vars.releaseTypes,
      }),
    {
      handleError: (error) =>
        inlineConflicts && error instanceof ApiError && error.status === 409,
      invalidates: [
        libraryKeys.library,
        libraryKeys.wanted,
        libraryKeys.approvals,
        libraryKeys.calendar,
      ],
      success: (r, vars) =>
        pendingApproval(r)
          ? `${vars.name}: waiting for admin approval`
          : `Monitoring ${vars.name}`,
    }
  )
}

export function useQueueDownload() {
  return useLibraryMutation(
    (c, vars: { tidalId: string; title: string }) =>
      c.queueDownload(vars.tidalId),
    {
      invalidates: [
        libraryKeys.library,
        libraryKeys.jobs,
        libraryKeys.wanted,
        libraryKeys.approvals,
        libraryKeys.limits,
      ],
      success: (r, vars) =>
        pendingApproval(r)
          ? `${vars.title}: waiting for admin approval`
          : `${vars.title} added to the download queue`,
    }
  )
}

const actionVerb: Record<JobAction, string> = {
  pause: "Paused",
  resume: "Resumed",
  retry: "Retrying",
  cancel: "Cancelled",
}

export function useJobAction() {
  return useLibraryMutation(
    (c, vars: { id: number; action: JobAction; title: string }) =>
      c.jobAction(vars.id, vars.action),
    {
      invalidates: [libraryKeys.jobs, libraryKeys.library, libraryKeys.wanted],
      success: (_r, vars) => `${actionVerb[vars.action]}: ${vars.title}`,
      // 409 (wrong state, rejected, waiting for approval) and 429 (weekly
      // quota on retry) carry the server's reason; show it under the job.
      handleError: (error, vars) => {
        if (
          !(error instanceof ApiError) ||
          (error.status !== 409 && error.status !== 429)
        ) {
          return false
        }
        toast.error(`Couldn't ${vars.action} ${vars.title}`, {
          description: error.message,
        })
        return true
      },
    }
  )
}
