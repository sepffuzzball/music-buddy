import type { CalendarRelease } from "@/api"
import { ReleaseItem } from "@/components/calendar-release"
import { formatDate } from "@/lib/format"
import { sameDay, toISODate, weekDays } from "@/lib/monitoring"
import { cn } from "@/lib/utils"

/**
 * One week, Monday first (CAL-02). Seven columns on wide screens; on phones
 * the days stack so it scrolls with one thumb, and empty days stay short.
 */
export function CalendarWeek({
  anchor,
  byDay,
  today = new Date(),
}: {
  anchor: Date
  byDay: Map<string, CalendarRelease[]>
  today?: Date
}) {
  return (
    <ol className="grid gap-3 lg:grid-cols-7 lg:gap-2">
      {weekDays(anchor).map((day) => {
        const iso = toISODate(day)
        const releases = byDay.get(iso) ?? []
        const isToday = sameDay(day, today)
        const label = formatDate(day, {
          weekday: "long",
          month: "long",
          day: "numeric",
        })
        return (
          <li key={iso} className="min-w-0">
            <section
              aria-label={isToday ? `${label} (today)` : label}
              className={cn(
                "flex h-full flex-col gap-2 rounded-xl p-2 lg:min-h-48 lg:bg-muted/40",
                isToday && "ring-1 ring-primary/50"
              )}
            >
              <h3 className="flex items-baseline gap-2 px-1">
                <span className="text-xs font-medium text-muted-foreground uppercase">
                  {formatDate(day, { weekday: "short" })}
                </span>
                <span
                  className={cn(
                    "text-lg font-semibold tabular-nums",
                    isToday && "text-primary"
                  )}
                >
                  {day.getDate()}
                </span>
                {isToday && (
                  <span className="text-xs text-muted-foreground">Today</span>
                )}
              </h3>
              {releases.length ? (
                <ul className="flex flex-col gap-2">
                  {releases.map((r) => (
                    <ReleaseItem key={r.id} release={r} compact />
                  ))}
                </ul>
              ) : (
                <p className="px-1 text-xs text-muted-foreground">
                  No releases
                </p>
              )}
            </section>
          </li>
        )
      })}
    </ol>
  )
}
