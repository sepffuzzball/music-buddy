import * as React from "react"

import { useIsDemo } from "@/api"
import type { DashboardContent } from "@/demo"
import { useJobs, useLibrarySnapshot } from "@/hooks/use-library"
import { buildContent } from "@/lib/library"

export interface ContentState extends DashboardContent {
  /** True until the first library and job listings arrive. */
  loading: boolean
  /** Whether a TIDAL download account is linked. */
  downloadsEnabled: boolean
}

/**
 * Library, downloads and jobs come from the API (or the simulated library in
 * demo sessions). The remaining static extras are sample data in demo
 * sessions and empty in production. Discovery has its own hooks
 * (use-discover).
 */
export function useContent(): ContentState {
  const demo = useIsDemo()
  const library = useLibrarySnapshot()
  const jobs = useJobs()
  return React.useMemo(
    () => ({
      ...buildContent({ demo, library: library.data, jobs: jobs.data }),
      loading: library.isPending || jobs.isPending,
      downloadsEnabled: jobs.data?.downloads_enabled ?? false,
    }),
    [demo, library.data, library.isPending, jobs.data, jobs.isPending]
  )
}

/**
 * Library-only view for globally mounted surfaces (search, album dialogs).
 * Skips the unpaged jobs subscription so it never fetches the full job
 * history; job-derived fields (jobs, queue) are empty here.
 */
export function useLibraryContent(): Omit<ContentState, "downloadsEnabled"> {
  const demo = useIsDemo()
  const library = useLibrarySnapshot()
  return React.useMemo(
    () => ({
      ...buildContent({ demo, library: library.data, jobs: undefined }),
      loading: library.isPending,
    }),
    [demo, library.data, library.isPending]
  )
}
