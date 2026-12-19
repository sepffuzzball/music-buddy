import * as React from "react"
import { Link } from "@tanstack/react-router"
import {
  Ban,
  ChevronRight,
  Clock,
  ListChecks,
  Pause,
  Play,
  RotateCcw,
  TriangleAlert,
  type LucideIcon,
} from "lucide-react"

import { useCurrentUser, type Job, type JobAction, type JobRun } from "@/api"
import { EmptyState } from "@/components/empty-state"
import { ImportLibraryButton } from "@/components/library-actions"
import { LimitsPanel, SchedulesTable } from "@/components/limits-panel"
import { PageHeader } from "@/components/page-header"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Progress } from "@/components/ui/progress"
import { Skeleton } from "@/components/ui/skeleton"
import { Spinner } from "@/components/ui/spinner"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { useContent } from "@/hooks/use-content"
import { cn } from "@/lib/utils"
import { errorMessage, useJobAction, useJobRuns } from "@/hooks/use-library"
import { timeAgo, timeUntil } from "@/lib/format"
import {
  deferredUntil,
  jobActions,
  jobState,
  type JobState,
} from "@/lib/library"

const actionMeta: Record<JobAction, { label: string; icon: LucideIcon }> = {
  pause: { label: "Pause", icon: Pause },
  resume: { label: "Resume", icon: Play },
  retry: { label: "Retry", icon: RotateCcw },
  cancel: { label: "Cancel", icon: Ban },
}

const kindLabel = (kind: string) => {
  const text = kind.replaceAll("_", " ").toLowerCase()
  return text.charAt(0).toUpperCase() + text.slice(1)
}

function elapsed(from: string, to: string) {
  const s = Math.max(
    0,
    Math.round((new Date(to).getTime() - new Date(from).getTime()) / 1000)
  )
  if (s < 60) return `${s}s`
  const m = Math.floor(s / 60)
  if (m < 60) return `${m}m ${String(s % 60).padStart(2, "0")}s`
  return `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, "0")}m`
}

function duration(job: Job, state: JobState) {
  if (!job.finished_at) return state === "running" ? "running" : "–"
  // Never started (e.g. rejected before it ran): no time to show.
  if (!job.started_at && state === "rejected") return "–"
  return elapsed(job.started_at ?? job.created_at, job.finished_at)
}

function StatusBadge({ job, state }: { job: Job; state: JobState }) {
  switch (state) {
    case "running":
      return (
        <div className="flex min-w-24 flex-col gap-1.5">
          <Badge variant="soft">
            <Spinner data-icon="inline-start" />
            Running
            <span className="tabular-nums">{Math.round(job.progress)}%</span>
          </Badge>
          <Progress
            value={job.progress}
            className="h-1"
            aria-label={`${job.title} progress`}
          />
        </div>
      )
    case "queued":
      return <Badge variant="secondary">Queued</Badge>
    case "paused":
      return <Badge variant="warning">Paused</Badge>
    case "approval":
      return <Badge variant="warning">Waiting for approval</Badge>
    case "failed":
      return <Badge variant="destructive">Failed</Badge>
    case "cancelled":
      return <Badge variant="outline">Cancelled</Badge>
    case "rejected":
      return <Badge variant="destructive">Rejected</Badge>
    default:
      return <Badge variant="secondary">Done</Badge>
  }
}

function JobControls({ job }: { job: Job }) {
  const run = useJobAction()
  const actions = jobActions(job.status)
  if (!actions.length) return null
  return (
    <div className="flex justify-end gap-1">
      {actions.map((action) => {
        const { label, icon: Icon } = actionMeta[action]
        const busy = run.isPending && run.variables?.action === action
        return (
          <Tooltip key={action}>
            <TooltipTrigger asChild>
              <Button
                size="icon-sm"
                variant="ghost"
                disabled={run.isPending}
                aria-label={`${label} ${job.title}`}
                onClick={() =>
                  run.mutate({ id: job.id, action, title: job.title })
                }
              >
                {busy ? <Spinner /> : <Icon />}
              </Button>
            </TooltipTrigger>
            <TooltipContent>{label}</TooltipContent>
          </Tooltip>
        )
      })}
    </div>
  )
}

function RunBadge({ status }: { status: JobRun["status"] }) {
  switch (status) {
    case "running":
      return (
        <Badge variant="soft">
          <Spinner data-icon="inline-start" />
          Running
        </Badge>
      )
    case "done":
      return <Badge variant="secondary">Done</Badge>
    case "failed":
      return <Badge variant="destructive">Failed</Badge>
    case "deferred":
      return <Badge variant="warning">Deferred</Badge>
    case "stopped":
      return <Badge variant="outline">Stopped</Badge>
    default:
      return (
        <Badge variant="outline" className="capitalize">
          {status.replaceAll("_", " ")}
        </Badge>
      )
  }
}

/** The attempts list, fetched the first time the row is opened. */
function JobAttempts({ job, id }: { job: Job; id: string }) {
  const runs = useJobRuns(job.id, true)
  return (
    <div
      id={id}
      role="region"
      aria-label={`Attempts for ${job.title}`}
      className="flex flex-col gap-2 py-1"
    >
      <p className="text-xs font-medium text-muted-foreground">Attempts</p>
      {runs.isPending ? (
        <div className="flex flex-col gap-2" aria-hidden>
          <Skeleton className="h-9 rounded-md" />
          <Skeleton className="h-9 rounded-md" />
        </div>
      ) : runs.isError ? (
        <p role="alert" className="text-xs text-destructive">
          Couldn't load attempts: {errorMessage(runs.error)}
        </p>
      ) : runs.data.items.length ? (
        <ol className="flex flex-col divide-y rounded-lg bg-background ring-1 ring-foreground/10">
          {runs.data.items.map((run) => (
            <li
              key={run.attempt}
              className="flex flex-col gap-1 px-3 py-2 sm:flex-row sm:items-start sm:gap-3"
            >
              <div className="flex shrink-0 items-center gap-2 sm:w-44">
                <span className="text-sm font-medium tabular-nums">
                  #{run.attempt}
                </span>
                <RunBadge status={run.status} />
              </div>
              <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                <p className="text-xs text-muted-foreground">
                  <time dateTime={run.started_at}>
                    Started {timeAgo(new Date(run.started_at))}
                  </time>
                  {run.finished_at ? (
                    <>
                      {" · "}
                      <span className="font-mono">
                        {elapsed(run.started_at, run.finished_at)}
                      </span>
                    </>
                  ) : null}
                </p>
                {run.error && (
                  <p
                    className={
                      run.status === "deferred"
                        ? "text-xs break-words text-muted-foreground"
                        : "text-xs break-words text-destructive"
                    }
                  >
                    {run.error}
                  </p>
                )}
              </div>
            </li>
          ))}
        </ol>
      ) : (
        <p className="text-xs text-muted-foreground">
          No attempts yet. It runs when its turn comes.
        </p>
      )}
    </div>
  )
}

function attemptsLabel(job: Job) {
  const parts = []
  if (job.attempts !== undefined) {
    parts.push(job.attempts === 1 ? "1 attempt" : `${job.attempts} attempts`)
  }
  if (job.priority !== undefined) parts.push(`priority ${job.priority}`)
  return parts.join(" · ")
}

/**
 * Every listed job can be controlled: admins see the household's jobs, and
 * the server only lists members their own (it refuses anyone else's). The
 * job's state decides which controls show; rejected and pending-approval
 * jobs get none.
 */
function JobRow({ job }: { job: Job }) {
  const [open, setOpen] = React.useState(false)
  const state = jobState(job.status)
  const kind = kindLabel(job.kind)
  const showKind = kind.toLowerCase() !== job.title.toLowerCase()
  const nextRun = state === "queued" ? deferredUntil(job) : null
  const panelId = `job-${job.id}-attempts`
  const columns = 7
  return (
    <>
      <TableRow>
        <TableCell className="max-w-[14rem] pl-4 whitespace-normal sm:max-w-md">
          <p className="font-medium break-words">{job.title}</p>
          <p
            className={
              showKind
                ? "text-xs text-muted-foreground"
                : "text-xs text-muted-foreground sm:hidden"
            }
          >
            {showKind && kind}
            <span className="sm:hidden">
              {showKind && " · "}
              {timeAgo(new Date(job.created_at))}
            </span>
          </p>
          {job.error && (
            <p className="mt-1 text-xs text-destructive">{job.error}</p>
          )}
          {nextRun && (
            <p className="mt-1 flex items-center gap-1.5 text-xs text-muted-foreground">
              <Clock className="size-3.5 shrink-0" aria-hidden />
              <time dateTime={job.next_run!}>
                Next try {timeUntil(nextRun)}
              </time>
            </p>
          )}
          {job.warnings?.length ? (
            <ul className="mt-1 flex flex-col gap-0.5">
              {job.warnings.map((w) => (
                <li
                  key={w}
                  className="flex items-start gap-1.5 text-xs text-muted-foreground"
                >
                  <TriangleAlert
                    className="mt-px size-3.5 shrink-0 text-warning"
                    aria-hidden
                  />
                  <span>
                    <span className="sr-only">Warning: </span>
                    {w}
                  </span>
                </li>
              ))}
            </ul>
          ) : null}
          <p className="mt-1 text-xs text-muted-foreground md:hidden">
            {attemptsLabel(job)}
          </p>
          <Button
            variant="ghost"
            size="xs"
            className="mt-1 -ml-2"
            aria-expanded={open}
            aria-controls={open ? panelId : undefined}
            aria-label={`${open ? "Hide" : "Show"} attempts for ${job.title}`}
            onClick={() => setOpen((v) => !v)}
          >
            <ChevronRight
              data-icon="inline-start"
              className={cn("transition-transform", open && "rotate-90")}
            />
            Attempts
          </Button>
        </TableCell>
        <TableCell>
          <StatusBadge job={job} state={state} />
        </TableCell>
        <TableCell className="hidden text-muted-foreground sm:table-cell">
          {job.started_at
            ? timeAgo(new Date(job.started_at))
            : ["queued", "paused", "approval"].includes(state)
              ? "Not yet"
              : "–"}
        </TableCell>
        <TableCell className="hidden font-mono text-xs md:table-cell">
          {duration(job, state)}
        </TableCell>
        <TableCell className="hidden tabular-nums md:table-cell">
          {job.attempts ?? "–"}
        </TableCell>
        <TableCell className="hidden tabular-nums lg:table-cell">
          {job.priority ?? "–"}
        </TableCell>
        <TableCell className="pr-4 text-right">
          <JobControls job={job} />
        </TableCell>
      </TableRow>
      {open && (
        <TableRow className="bg-muted/50 hover:bg-muted/50">
          <TableCell
            colSpan={columns}
            className="max-w-0 px-4 whitespace-normal"
          >
            <JobAttempts job={job} id={panelId} />
          </TableCell>
        </TableRow>
      )}
    </>
  )
}

export function JobsPage() {
  const { jobs, loading, downloadsEnabled } = useContent()
  const user = useCurrentUser()
  const admin = user.role === "admin"

  return (
    <>
      <PageHeader
        title="Jobs"
        description="Background work: imports, downloads, syncs and clean-up. Pause, resume, retry or cancel as needed."
      >
        {admin && <ImportLibraryButton />}
      </PageHeader>
      {admin && <LimitsPanel />}
      {!loading && !downloadsEnabled && jobs.length > 0 && (
        <p className="text-sm text-muted-foreground">
          Download jobs wait until a TIDAL download account is linked in{" "}
          <Link
            to="/settings"
            className="text-primary underline-offset-4 hover:underline"
          >
            Settings
          </Link>
          .
        </p>
      )}
      {loading ? (
        <div className="flex flex-col gap-3" aria-hidden>
          {Array.from({ length: 4 }, (_, i) => (
            <Skeleton key={i} className="h-12 rounded-lg" />
          ))}
        </div>
      ) : jobs.length ? (
        <div className="overflow-x-auto rounded-xl bg-card ring-1 ring-foreground/10">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead className="pl-4">Job</TableHead>
                <TableHead>Status</TableHead>
                <TableHead className="hidden sm:table-cell">Started</TableHead>
                <TableHead className="hidden md:table-cell">Duration</TableHead>
                <TableHead className="hidden md:table-cell">Attempts</TableHead>
                <TableHead className="hidden lg:table-cell">Priority</TableHead>
                <TableHead className="pr-4 text-right">
                  <span className="sr-only">Actions</span>
                </TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {jobs.map((job) => (
                <JobRow key={job.id} job={job} />
              ))}
            </TableBody>
          </Table>
        </div>
      ) : (
        <EmptyState
          icon={ListChecks}
          title="No jobs yet"
          description="Imports, downloads and scheduled work show up here with their progress and errors."
        />
      )}
      {admin && <SchedulesTable />}
    </>
  )
}
