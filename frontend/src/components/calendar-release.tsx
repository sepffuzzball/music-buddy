import type { CalendarRelease } from "@/api"
import { AlbumArt } from "@/components/album-art"
import { Badge } from "@/components/ui/badge"
import { releaseStatus, releaseTypeLabel } from "@/lib/monitoring"
import { cn } from "@/lib/utils"

export function ReleaseStatusBadge({ status }: { status: string }) {
  const meta = releaseStatus(status)
  return <Badge variant={meta.tone}>{meta.label}</Badge>
}

/** One release: cover, title, artist · type and its status. */
export function ReleaseItem({
  release,
  compact = false,
  className,
}: {
  release: CalendarRelease
  compact?: boolean
  className?: string
}) {
  return (
    <li
      className={cn(
        "flex items-center gap-3 rounded-xl bg-card p-3 ring-1 ring-foreground/10",
        compact && "flex-col items-start gap-2 p-2.5",
        className
      )}
    >
      <div
        className={cn("flex min-w-0 items-center gap-3", compact && "w-full")}
      >
        <AlbumArt
          src={release.cover}
          alt=""
          className={cn(
            "shrink-0",
            // Seven narrow week columns: the title matters more than art.
            compact ? "size-10 lg:hidden 2xl:block" : "size-12"
          )}
        />
        <div className="min-w-0 flex-1">
          <p
            className={cn(
              "font-medium",
              compact ? "line-clamp-3 text-sm break-words" : "truncate"
            )}
          >
            {release.title}
          </p>
          <p className="truncate text-xs text-muted-foreground">
            {release.artist} · {releaseTypeLabel(release.kind)}
          </p>
        </div>
      </div>
      <div className={cn(!compact && "ml-auto shrink-0")}>
        <ReleaseStatusBadge status={release.status} />
      </div>
    </li>
  )
}
