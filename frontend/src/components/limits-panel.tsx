import { Link } from "@tanstack/react-router"
import { HardDrive, ListOrdered, Moon } from "lucide-react"

import { Badge } from "@/components/ui/badge"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { Progress } from "@/components/ui/progress"
import { Skeleton } from "@/components/ui/skeleton"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { useLimits, useSchedules } from "@/hooks/use-monitoring"
import { formatBytes, timeAgo, timeUntil } from "@/lib/format"
import { backoffLeft, humanize, usagePercent } from "@/lib/monitoring"

const PROVIDER_NAMES: Record<string, string> = {
  tidal: "TIDAL",
  musicbrainz: "MusicBrainz",
  lastfm: "Last.fm",
  plex: "Plex",
}

function Meter({
  label,
  used,
  cap,
  text,
}: {
  label: string
  used: number
  cap: number
  text: string
}) {
  const pct = usagePercent(used, cap)
  return (
    <div className="flex flex-col gap-1.5">
      <div className="flex items-baseline justify-between gap-2 text-sm">
        <span className="font-medium">{label}</span>
        <span className="text-muted-foreground tabular-nums">{text}</span>
      </div>
      <Progress value={pct} aria-label={`${label}: ${pct}% of today's cap`} />
    </div>
  )
}

/** JOB-04 / DL limits: today's usage against caps, backoff and guards. */
export function LimitsPanel() {
  const { data, isPending, isError, error } = useLimits(true)
  if (isPending) {
    return (
      <div className="grid gap-4 md:grid-cols-3" aria-hidden>
        <Skeleton className="h-40 rounded-xl" />
        <Skeleton className="h-40 rounded-xl" />
        <Skeleton className="h-40 rounded-xl" />
      </div>
    )
  }
  if (isError) {
    return (
      <p role="alert" className="text-sm text-destructive">
        Couldn't load limits: {error.message}
      </p>
    )
  }
  const usedGb = data.usage_today.bytes / 1024 ** 3
  return (
    <section aria-label="Limits" className="grid gap-4 md:grid-cols-3">
      <Card size="sm">
        <CardHeader>
          <CardTitle className="font-semibold">Today</CardTitle>
          <CardDescription>
            Daily caps keep downloads looking like normal listening.
          </CardDescription>
        </CardHeader>
        <CardContent className="flex flex-col gap-4">
          <Meter
            label="Tracks"
            used={data.usage_today.tracks}
            cap={data.caps.tracks}
            text={`${data.usage_today.tracks} of ${data.caps.tracks}`}
          />
          <Meter
            label="Data"
            used={usedGb}
            cap={data.caps.gb}
            text={`${formatBytes(data.usage_today.bytes)} of ${data.caps.gb} GB`}
          />
        </CardContent>
      </Card>
      <Card size="sm">
        <CardHeader>
          <CardTitle className="font-semibold">Providers</CardTitle>
          <CardDescription>
            Rate-limit backoff after repeated HTTP 429 answers.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <ul className="flex flex-col divide-y">
            {data.providers.map((p) => {
              const left = backoffLeft(p.blocked_until)
              const name = PROVIDER_NAMES[p.provider] ?? humanize(p.provider)
              return (
                <li
                  key={p.provider}
                  className="flex items-center justify-between gap-2 py-2 first:pt-0 last:pb-0"
                >
                  <span className="text-sm font-medium">{name}</span>
                  <span className="flex flex-col items-end gap-0.5">
                    {left ? (
                      <Badge variant="warning">Paused · {left}</Badge>
                    ) : (
                      <Badge variant="soft">OK</Badge>
                    )}
                    {p.consecutive_429 > 0 && (
                      <span className="text-xs text-muted-foreground tabular-nums">
                        {p.consecutive_429}× HTTP 429 in a row
                      </span>
                    )}
                  </span>
                </li>
              )
            })}
          </ul>
        </CardContent>
      </Card>
      <Card size="sm">
        <CardHeader>
          <CardTitle className="font-semibold">Guards</CardTitle>
          <CardDescription>
            Downloads wait while any of these says so.{" "}
            <Link
              to="/settings"
              hash="quiet-hours"
              className="text-primary underline-offset-4 hover:underline"
            >
              Change in Settings
            </Link>
          </CardDescription>
        </CardHeader>
        <CardContent>
          <ul className="flex flex-col divide-y text-sm">
            <li className="flex items-center justify-between gap-2 py-2 first:pt-0">
              <span className="flex items-center gap-2">
                <Moon className="size-4 text-muted-foreground" aria-hidden />
                Quiet hours
              </span>
              {data.quiet_now ? (
                <Badge variant="warning">Active now</Badge>
              ) : (
                <Badge variant="secondary">Not now</Badge>
              )}
            </li>
            <li className="flex items-center justify-between gap-2 py-2">
              <span className="flex items-center gap-2">
                <HardDrive
                  className="size-4 text-muted-foreground"
                  aria-hidden
                />
                Disk space
              </span>
              {data.disk_ok ? (
                <Badge variant="soft">OK</Badge>
              ) : (
                <Badge variant="destructive">Low, paused</Badge>
              )}
            </li>
            <li className="flex items-center justify-between gap-2 py-2 last:pb-0">
              <span className="flex items-center gap-2">
                <ListOrdered
                  className="size-4 text-muted-foreground"
                  aria-hidden
                />
                Queue depth
              </span>
              <span className="font-medium tabular-nums">
                {data.queue_depth}
              </span>
            </li>
          </ul>
        </CardContent>
      </Card>
    </section>
  )
}

export function SchedulesTable() {
  const { data, isPending, isError, error } = useSchedules(true)
  return (
    <section aria-label="Schedules" className="flex flex-col gap-3">
      <h2 className="text-base font-semibold">Schedules</h2>
      {isPending ? (
        <Skeleton className="h-32 rounded-xl" />
      ) : isError ? (
        <p role="alert" className="text-sm text-destructive">
          Couldn't load schedules: {error.message}
        </p>
      ) : !data.items.length ? (
        <p className="text-sm text-muted-foreground">No scheduled jobs.</p>
      ) : (
        <div className="overflow-x-auto rounded-xl bg-card ring-1 ring-foreground/10">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead className="pl-4">Job</TableHead>
                <TableHead>Schedule</TableHead>
                <TableHead className="hidden sm:table-cell">Last run</TableHead>
                <TableHead className="pr-4">Next run</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {data.items.map((s) => (
                <TableRow key={s.name}>
                  <TableCell className="pl-4 font-medium">
                    {humanize(s.name)}
                  </TableCell>
                  <TableCell>
                    <code className="font-mono text-xs">{s.cron}</code>
                  </TableCell>
                  <TableCell className="hidden text-muted-foreground sm:table-cell">
                    {s.last_run ? timeAgo(new Date(s.last_run)) : "Never"}
                  </TableCell>
                  <TableCell className="pr-4 text-muted-foreground">
                    {s.next_run ? (
                      <time dateTime={s.next_run}>
                        {timeUntil(new Date(s.next_run))}
                      </time>
                    ) : (
                      "–"
                    )}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      )}
    </section>
  )
}
