import { TriangleAlert } from "lucide-react"

import { useAppUI } from "@/components/app-ui"
import { AlbumArt } from "@/components/album-art"
import { Badge } from "@/components/ui/badge"
import { Progress } from "@/components/ui/progress"
import type { CalendarRelease } from "@/api"
import type { QueueItem } from "@/demo"
import { formatDate, relativeDay, timeAgo } from "@/lib/format"
import { parseISODate, releaseTypeLabel } from "@/lib/monitoring"

export function QueueRow({ item }: { item: QueueItem }) {
  const { openAlbum } = useAppUI()
  const active = item.status === "downloading"
  const art = <AlbumArt src={item.art} alt="" className="size-12" />
  return (
    <li className="flex items-center gap-3.5 py-2.5">
      {item.albumId ? (
        <button
          type="button"
          onClick={() => openAlbum(item.albumId!)}
          className="shrink-0 rounded-md outline-none focus-visible:ring-2 focus-visible:ring-ring"
          aria-label={`Show ${item.title} details`}
        >
          {art}
        </button>
      ) : (
        <div className="shrink-0">{art}</div>
      )}
      <div className="flex min-w-0 flex-1 flex-col gap-1.5">
        <div className="flex items-baseline justify-between gap-3">
          <div className="min-w-0">
            <p className="truncate text-sm font-medium">{item.title}</p>
            <p className="truncate text-xs text-muted-foreground">
              {item.artist ? `${item.artist} · ` : ""}
              Requested {timeAgo(item.requestedAt)}
            </p>
          </div>
          {active ? (
            <span className="font-mono text-xs text-primary tabular-nums">
              {item.progress}%
            </span>
          ) : (
            <Badge
              variant={
                item.status === "paused" || item.status === "approval"
                  ? "warning"
                  : "secondary"
              }
              className="capitalize"
            >
              {item.status === "approval" ? "Needs approval" : item.status}
            </Badge>
          )}
        </div>
        {active ? (
          <div className="flex flex-col gap-1">
            <Progress
              value={item.progress}
              aria-label={`${item.title} download progress`}
            />
            <p className="text-xs text-muted-foreground">{item.detail}</p>
          </div>
        ) : (
          <p className="text-xs text-muted-foreground">{item.detail}</p>
        )}
        {item.warnings?.length ? (
          <ul className="flex flex-col gap-0.5">
            {item.warnings.map((w) => (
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
      </div>
    </li>
  )
}

export function ReleaseRow({ release }: { release: CalendarRelease }) {
  const date = parseISODate(release.date) ?? new Date()
  return (
    <li className="flex items-center gap-3.5 py-2.5">
      <AlbumArt src={release.cover} alt="" className="size-12 shrink-0" />
      <div className="min-w-0 flex-1">
        <p className="truncate text-sm font-medium">{release.title}</p>
        <p className="truncate text-xs text-muted-foreground">
          {release.artist} · {releaseTypeLabel(release.kind)}
        </p>
      </div>
      <div className="flex shrink-0 flex-col items-end gap-1">
        <time
          dateTime={release.date}
          className="text-sm font-medium tabular-nums"
        >
          {formatDate(date)}
        </time>
        <span className="text-xs text-muted-foreground">
          {relativeDay(date)}
        </span>
      </div>
    </li>
  )
}
