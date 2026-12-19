import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query"
import { toast } from "sonner"

import { ApiError, type MetaReviewErrorCode, type MetaReviewKind } from "@/api"
import {
  errorMessage,
  libraryKeys,
  useLibraryClient,
} from "@/hooks/use-library"

export const REVIEW_PAGE_SIZE = 50

/** Open tag differences and duplicates (admin only; pass `enabled`). */
export function useReviewCounts(enabled: boolean) {
  const { client, mode, userId } = useLibraryClient()
  return useQuery({
    queryKey: [...libraryKeys.review(mode, userId), "counts"],
    queryFn: client.reviewCounts,
    enabled,
    staleTime: 15_000,
  })
}

/** One kind's open items, paged by the server's cursor. */
export function useReviewItems(kind: MetaReviewKind, enabled: boolean) {
  const { client, mode, userId } = useLibraryClient()
  return useInfiniteQuery({
    queryKey: [...libraryKeys.review(mode, userId), "items", kind],
    queryFn: ({ pageParam }) =>
      client.reviewItems({
        kind,
        status: "open",
        limit: REVIEW_PAGE_SIZE,
        cursor: pageParam,
      }),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
    enabled,
    select: (data) => data.pages.flatMap((p) => p.items),
  })
}

/** 409: someone else already applied or dismissed it. */
const alreadyHandled = (error: unknown) =>
  error instanceof ApiError && error.status === 409

export const ARTWORK_FETCH_FAILED =
  "Couldn't fetch the artwork. Try again later."

/** Review errors the row shows itself, next to the item, not as a toast. */
const INLINE_CODES: ReadonlySet<string> = new Set<MetaReviewErrorCode>([
  "not_actionable",
  "artwork_fetch_failed",
  "keeper_missing",
  "keeper_changed",
])

export const reviewErrorCode = (error: unknown) =>
  error instanceof ApiError ? error.code : undefined

/** What to tell the admin about a failed review action. */
export function reviewErrorMessage(error: unknown) {
  return reviewErrorCode(error) === "artwork_fetch_failed"
    ? ARTWORK_FETCH_FAILED
    : errorMessage(error)
}

/** The inline message for a row's failed action, or null for toasts. */
export function inlineReviewError(error: unknown): string | null {
  const code = reviewErrorCode(error)
  return code && INLINE_CODES.has(code) ? reviewErrorMessage(error) : null
}

/**
 * A review action: refreshes the list and counts afterwards, including on
 * a 409, since the item has moved on either way.
 */
function useReviewMutation<TVars>(
  run: (
    client: ReturnType<typeof useLibraryClient>["client"],
    vars: TVars
  ) => Promise<unknown>,
  success: (vars: TVars) => string
) {
  const { client, mode, userId } = useLibraryClient()
  const queryClient = useQueryClient()
  const refresh = () =>
    Promise.all([
      queryClient.invalidateQueries({
        queryKey: libraryKeys.review(mode, userId),
      }),
      queryClient.invalidateQueries({
        queryKey: libraryKeys.library(mode, userId),
      }),
    ])
  return useMutation({
    mutationFn: (vars: TVars) => run(client, vars),
    onSuccess: async (_r, vars) => {
      toast.success(success(vars))
      await refresh()
    },
    onError: async (error) => {
      if (inlineReviewError(error) !== null) {
        // Shown in the row. A 409 means the item changed (a copy went
        // missing, it turned informational): fetch it again. A 502 leaves
        // it as it was, for another try.
        if (alreadyHandled(error)) await refresh()
        return
      }
      if (alreadyHandled(error)) {
        toast("Already handled", {
          description: `${errorMessage(error)} The list is up to date now.`,
        })
        await refresh()
        return
      }
      toast.error(errorMessage(error))
    },
  })
}

export function useApplyDrift() {
  return useReviewMutation(
    (c, vars: { id: number; label: string }) => c.applyDrift(vars.id),
    (vars) => `Updated ${vars.label}`
  )
}

export function useDismissReview() {
  return useReviewMutation(
    (c, vars: { id: number; label: string }) => c.dismissReview(vars.id),
    (vars) => `Dismissed ${vars.label}`
  )
}

export function useKeepDuplicate() {
  return useReviewMutation(
    (c, vars: { id: number; keep: number; label: string }) =>
      c.keepDuplicate(vars.id, vars.keep),
    (vars) => `Kept one copy of ${vars.label}`
  )
}

/**
 * Applies several tag differences one after another. Resolves with how
 * many went through and how many had already been handled or failed.
 */
export function useBulkApplyDrift() {
  const { client, mode, userId } = useLibraryClient()
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: async (ids: number[]) => {
      let applied = 0
      const failed: string[] = []
      for (const id of ids) {
        try {
          await client.applyDrift(id)
          applied++
        } catch (error) {
          failed.push(reviewErrorMessage(error))
        }
      }
      return { applied, failed }
    },
    onSuccess: async ({ applied, failed }) => {
      if (applied) {
        toast.success(
          `Applied ${applied} tag ${applied === 1 ? "change" : "changes"}`
        )
      }
      if (failed.length) {
        toast.error(
          `${failed.length} ${failed.length === 1 ? "change" : "changes"} didn't apply`,
          { description: failed[0] }
        )
      }
      await Promise.all([
        queryClient.invalidateQueries({
          queryKey: libraryKeys.review(mode, userId),
        }),
        queryClient.invalidateQueries({
          queryKey: libraryKeys.library(mode, userId),
        }),
      ])
    },
    onError: (error) => toast.error(errorMessage(error)),
  })
}
