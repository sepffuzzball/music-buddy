import * as React from "react"
import { useNavigate } from "@tanstack/react-router"
import {
  CircleAlert,
  Ellipsis,
  Eye,
  History,
  RefreshCw,
  RotateCw,
  TriangleAlert,
} from "lucide-react"
import { toast } from "sonner"

import { ApiError, type ArtistResyncPreview } from "@/api"
import { MonitorDialog, type MonitorTarget } from "@/components/monitor-dialog"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuGroup,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { Skeleton } from "@/components/ui/skeleton"
import { Spinner } from "@/components/ui/spinner"
import {
  errorMessage,
  useArtistResync,
  useArtistResyncPreview,
} from "@/hooks/use-library"
import { useServerSettings } from "@/hooks/use-monitoring"
import { formatBytes } from "@/lib/format"
import {
  groupByKind,
  kindCount,
  kindCounts,
  POLICY_OPTIONS,
} from "@/lib/monitoring"

const count = (n: number, one: string, many = `${one}s`) =>
  `${n.toLocaleString()} ${n === 1 ? one : many}`

const policyName = (policy: string | null) =>
  POLICY_OPTIONS.find((o) => o.value === policy)?.label ?? "All releases"

/** Wait from Retry-After, in words: "about 30 seconds", "about 2 minutes". */
function waitText(seconds: number) {
  if (seconds < 60) return `about ${count(Math.max(1, seconds), "second")}`
  if (seconds < 3600) return `about ${count(Math.ceil(seconds / 60), "minute")}`
  return `about ${count(Math.round(seconds / 3600), "hour")}`
}

/** Why the preview failed, in words; TIDAL trouble gets its own text. */
export function previewErrorText(error: unknown) {
  if (error instanceof ApiError && error.status === 503) {
    return error.retryAfter
      ? `TIDAL is busy right now. Try again in ${waitText(error.retryAfter)}.`
      : "TIDAL is busy right now. Try again in a moment."
  }
  if (error instanceof ApiError && error.status === 502) {
    return "TIDAL didn't answer properly, so we can't tell what would download. Try again."
  }
  return `Couldn't check what would change: ${errorMessage(error)}`
}

function retentionText(days: number | undefined) {
  if (days === undefined)
    return "They stay there for the retention period set in Settings, then they're deleted for good."
  if (days === 0) return "They're deleted for good at the next recycle purge."
  return `They stay there for ${count(days, "day")}, then they're deleted for good.`
}

/** What the dialog shows once the preview has come back. */
function PreviewBody({
  name,
  monitored,
  preview,
  recycleDays,
  onChangePolicy,
}: {
  name: string
  /** From the artist page; re-syncing monitors them if not yet. */
  monitored: boolean
  preview: ArtistResyncPreview
  recycleDays: number | undefined
  onChangePolicy: () => void
}) {
  const more = preview.albums - preview.paths.length
  const future = preview.policy === "future"
  const groups = groupByKind(preview.will_download)
  const moved = [
    count(preview.albums, "album"),
    count(preview.tracks, "track"),
    preview.bytes === null ? null : formatBytes(preview.bytes),
  ]
    .filter(Boolean)
    .join(" · ")

  return (
    <div className="flex min-w-0 flex-col gap-4 text-sm">
      {preview.blockers.length > 0 && (
        <Alert variant="destructive">
          <CircleAlert />
          <AlertTitle>This can't run right now</AlertTitle>
          <AlertDescription>
            <ul className="flex list-disc flex-col gap-1 pl-4 break-words">
              {preview.blockers.map((b) => (
                <li key={b}>{b}</li>
              ))}
            </ul>
          </AlertDescription>
        </Alert>
      )}
      {preview.not_returning.length > 0 && (
        <Alert className="*:[svg]:text-warning">
          <TriangleAlert />
          <AlertTitle>
            {preview.not_returning.length === 1
              ? "1 album won't come back"
              : `${count(preview.not_returning.length, "album")} won't come back`}
          </AlertTitle>
          <AlertDescription>
            <p>
              These albums aren't on TIDAL under the current policy and won't
              come back:
            </p>
            <ul
              aria-label="Albums that won't come back"
              className="flex max-h-28 list-disc flex-col gap-0.5 overflow-y-auto pl-4 font-medium break-words text-foreground"
            >
              {preview.not_returning.map((a) => (
                <li key={a.id}>{a.title}</li>
              ))}
            </ul>
          </AlertDescription>
        </Alert>
      )}
      <section
        aria-labelledby="resync-recycle"
        className="flex min-w-0 flex-col gap-1.5"
      >
        <h3
          id="resync-recycle"
          className="text-xs font-medium text-muted-foreground"
        >
          Moves to the recycle folder
        </h3>
        <p className="font-medium tabular-nums">{moved}</p>
        <p className="text-muted-foreground">{retentionText(recycleDays)}</p>
        {preview.paths.length > 0 && (
          <>
            <ul
              aria-label="Album folders"
              // Scrolls by keyboard too.
              tabIndex={0}
              className="flex max-h-36 flex-col gap-1 overflow-y-auto rounded-md bg-muted px-2.5 py-2 font-mono text-xs break-all whitespace-pre-wrap outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              {preview.paths.map((p) => (
                <li key={p}>{p}</li>
              ))}
            </ul>
            {more > 0 && (
              <p className="text-xs text-muted-foreground">
                and {count(more, "more folder")}
              </p>
            )}
          </>
        )}
      </section>
      <section
        aria-labelledby="resync-download"
        className="flex min-w-0 flex-col gap-1.5"
      >
        <h3
          id="resync-download"
          className="text-xs font-medium text-muted-foreground"
        >
          Downloads again from TIDAL
        </h3>
        <p>
          <span className="font-medium tabular-nums">
            {groups.length ? kindCounts(groups) : "Nothing"}
          </span>
          , following the “{policyName(preview.policy)}” policy.
        </p>
        {groups.length > 0 && (
          <div
            role="region"
            aria-label="Releases to download"
            // Scrolls by keyboard too.
            tabIndex={0}
            className="flex max-h-44 flex-col gap-3 overflow-y-auto rounded-md bg-muted px-2.5 py-2 outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            {groups.map((g) => (
              <div key={g.kind} className="flex flex-col gap-1">
                <h4 className="text-xs font-medium text-muted-foreground">
                  {kindCount(g.kind, g.items.length)}
                </h4>
                <ul className="flex flex-col gap-0.5 text-sm break-words">
                  {g.items.map((r) => (
                    <li key={r.tidal_id}>
                      {r.title}
                      {r.release_date && (
                        <span className="text-muted-foreground tabular-nums">
                          {" "}
                          · {r.release_date.slice(0, 4)}
                        </span>
                      )}
                    </li>
                  ))}
                </ul>
              </div>
            ))}
          </div>
        )}
        {future && (
          <div className="flex flex-col items-start gap-2 text-muted-foreground">
            <p>
              {name} is set to “Future releases only”, so only releases that
              came out after monitoring started download. To bring older albums
              back, change the policy first.
            </p>
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={onChangePolicy}
            >
              Change monitoring
            </Button>
          </div>
        )}
      </section>
      {!monitored && (
        <p className="flex items-start gap-2">
          <Eye aria-hidden className="mt-0.5 size-4 shrink-0" />
          This also starts monitoring {name}, so new releases download
          automatically.
        </p>
      )}
      <p className="flex items-start gap-2 text-muted-foreground">
        <History aria-hidden className="mt-0.5 size-4 shrink-0" />
        Listening history is kept. Plays re-attach to the tracks as each album
        finishes downloading.
      </p>
    </div>
  )
}

/**
 * Admin: "Re-sync from TIDAL" in the artist's overflow menu. The dialog
 * asks for a fresh preview on every open and confirms with its version.
 */
export function ArtistResync({ artist }: { artist: MonitorTarget }) {
  const navigate = useNavigate()
  const [open, setOpen] = React.useState(false)
  const [monitorOpen, setMonitorOpen] = React.useState(false)
  const trigger = React.useRef<HTMLButtonElement>(null)
  const preview = useArtistResyncPreview()
  const resync = useArtistResync()
  const settings = useServerSettings(open)
  const data = preview.isSuccess ? preview.data : undefined
  const { mutate: lookUp, reset } = preview
  const { reset: resetResync } = resync

  const look = React.useCallback(() => {
    reset()
    lookUp(artist.id)
  }, [artist.id, lookUp, reset])

  const changeOpen = (next: boolean) => {
    // It can't be called back once it's on its way.
    if (resync.isPending) return
    setOpen(next)
    if (next) {
      resetResync()
      look()
    } else {
      reset()
    }
  }

  const confirm = () => {
    if (!data || data.blockers.length) return
    resync.mutate(
      { id: artist.id, version: data.version },
      {
        onSuccess: () => {
          setOpen(false)
          reset()
          toast.success("Re-sync started", {
            description: `${artist.name}: albums move to recycle, then download again.`,
            action: {
              label: "View jobs",
              onClick: () => void navigate({ to: "/jobs" }),
            },
          })
        },
        // Stale or newly blocked: show what it is now.
        onError: (error) => {
          if (error instanceof ApiError && error.status === 409) look()
        },
      }
    )
  }

  const blocked = Boolean(data?.blockers.length)

  return (
    <>
      <DropdownMenu modal={false}>
        <DropdownMenuTrigger asChild>
          <Button
            ref={trigger}
            variant="outline"
            size="icon-sm"
            aria-label={`More actions for ${artist.name}`}
          >
            <Ellipsis />
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end" className="w-52">
          <DropdownMenuGroup>
            <DropdownMenuItem onSelect={() => changeOpen(true)}>
              <RefreshCw />
              Re-sync from TIDAL…
            </DropdownMenuItem>
          </DropdownMenuGroup>
        </DropdownMenuContent>
      </DropdownMenu>
      <AlertDialog open={open} onOpenChange={changeOpen}>
        <AlertDialogContent
          className="max-h-[92svh] overflow-y-auto data-[size=default]:sm:max-w-lg"
          onCloseAutoFocus={(e) => {
            // Back to the menu button, not the (closed) menu item.
            e.preventDefault()
            if (!monitorOpen) trigger.current?.focus()
          }}
        >
          <AlertDialogHeader>
            <AlertDialogTitle>
              Re-sync {artist.name} from TIDAL?
            </AlertDialogTitle>
            <AlertDialogDescription>
              Their albums in the library move to the recycle folder, then
              download again from TIDAL. Use it when files are damaged or tagged
              wrong.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <div
            aria-live="polite"
            aria-busy={preview.isPending || undefined}
            className="min-w-0"
          >
            {data ? (
              <PreviewBody
                name={artist.name}
                monitored={artist.monitored}
                preview={data}
                recycleDays={settings.data?.recycle_days}
                onChangePolicy={() => {
                  changeOpen(false)
                  setMonitorOpen(true)
                }}
              />
            ) : preview.isError ? (
              <div className="flex flex-col items-start gap-2">
                <p role="alert" className="text-sm text-destructive">
                  {previewErrorText(preview.error)}
                </p>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={look}
                >
                  <RotateCw data-icon="inline-start" />
                  Try again
                </Button>
              </div>
            ) : (
              <div className="flex flex-col gap-2">
                <span className="flex items-center gap-2 text-xs text-muted-foreground">
                  <Spinner />
                  Checking TIDAL for what would download again…
                </span>
                <Skeleton className="h-4 w-40" />
                <Skeleton className="h-20 w-full" />
                <Skeleton className="h-4 w-2/3" />
              </div>
            )}
          </div>
          {resync.isError && (
            <Alert variant="destructive">
              <CircleAlert />
              <AlertTitle>Couldn't start the re-sync</AlertTitle>
              <AlertDescription>
                <p>{errorMessage(resync.error)}</p>
              </AlertDescription>
            </Alert>
          )}
          <AlertDialogFooter>
            <AlertDialogCancel disabled={resync.isPending}>
              Cancel
            </AlertDialogCancel>
            <Button
              type="button"
              variant="destructive"
              disabled={!data || blocked || resync.isPending}
              onClick={confirm}
            >
              {resync.isPending ? (
                <Spinner data-icon="inline-start" />
              ) : (
                <RefreshCw data-icon="inline-start" />
              )}
              {data && data.albums > 0
                ? `Re-sync ${count(data.albums, "album")}`
                : "Re-sync"}
            </Button>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
      {monitorOpen && (
        <MonitorDialog
          artist={artist}
          open={monitorOpen}
          onOpenChange={setMonitorOpen}
        />
      )}
    </>
  )
}
