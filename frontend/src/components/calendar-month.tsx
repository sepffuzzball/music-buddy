import * as React from "react"

import type { CalendarRelease } from "@/api"
import { formatDate } from "@/lib/format"
import {
  gridKeyTarget,
  monthGrid,
  releaseStatus,
  sameDay,
  sameMonth,
  toISODate,
} from "@/lib/monitoring"
import { cn } from "@/lib/utils"

const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
const WEEKDAY_NAMES = [
  "Monday",
  "Tuesday",
  "Wednesday",
  "Thursday",
  "Friday",
  "Saturday",
  "Sunday",
]

const plural = (n: number) => (n === 1 ? "1 release" : `${n} releases`)

/**
 * Month grid (CAL-02). One roving tab stop: arrows move a day or a week,
 * Home/End jump to the week's ends, PageUp/PageDown change month. The
 * selected day's releases are listed under the grid by the page.
 */
export function CalendarMonth({
  anchor,
  selected,
  onSelect,
  byDay,
  today = new Date(),
}: {
  anchor: Date
  selected: Date
  onSelect: (day: Date) => void
  byDay: Map<string, CalendarRelease[]>
  today?: Date
}) {
  const grid = React.useMemo(() => monthGrid(anchor), [anchor])
  const tableRef = React.useRef<HTMLTableElement>(null)
  const moved = React.useRef(false)
  const selectedISO = toISODate(selected)

  React.useEffect(() => {
    if (!moved.current) return
    moved.current = false
    tableRef.current
      ?.querySelector<HTMLElement>(`[data-date="${selectedISO}"]`)
      ?.focus()
  }, [selectedISO])

  // Keep the tab stop inside the visible month.
  const focusISO = grid.some((w) => w.some((d) => sameDay(d, selected)))
    ? selectedISO
    : toISODate(grid[0]!.find((d) => sameMonth(d, anchor))!)

  return (
    <table
      ref={tableRef}
      role="grid"
      aria-label={formatDate(anchor, { month: "long", year: "numeric" })}
      className="w-full table-fixed border-separate border-spacing-0 overflow-hidden rounded-xl bg-card ring-1 ring-foreground/10"
      onKeyDown={(e) => {
        const target = gridKeyTarget(e.key, selected)
        if (target) {
          e.preventDefault()
          moved.current = true
          onSelect(target)
        }
      }}
    >
      <thead>
        <tr>
          {WEEKDAYS.map((d, i) => (
            <th
              key={d}
              scope="col"
              abbr={WEEKDAY_NAMES[i]}
              className="border-b px-1 py-2 text-center text-xs font-medium text-muted-foreground"
            >
              <span aria-hidden className="sm:hidden">
                {d.charAt(0)}
              </span>
              <span className="max-sm:sr-only">{d}</span>
            </th>
          ))}
        </tr>
      </thead>
      <tbody>
        {grid.map((week) => (
          <tr key={toISODate(week[0]!)}>
            {week.map((day) => {
              const iso = toISODate(day)
              const releases = byDay.get(iso) ?? []
              const inMonth = sameMonth(day, anchor)
              const isToday = sameDay(day, today)
              const isSelected = iso === selectedISO
              return (
                <td
                  key={iso}
                  role="gridcell"
                  data-date={iso}
                  tabIndex={iso === focusISO ? 0 : -1}
                  aria-selected={isSelected}
                  aria-current={isToday ? "date" : undefined}
                  aria-label={`${formatDate(day, {
                    weekday: "long",
                    month: "long",
                    day: "numeric",
                  })}${isToday ? " (today)" : ""}, ${
                    releases.length ? plural(releases.length) : "no releases"
                  }`}
                  onClick={() => onSelect(day)}
                  className={cn(
                    "h-16 cursor-pointer border-r border-b p-1 align-top outline-none last:border-r-0 focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset sm:h-28 sm:p-1.5",
                    "[tr:last-child>&]:border-b-0",
                    !inMonth && "bg-muted/40 text-muted-foreground",
                    isSelected && "bg-primary/10"
                  )}
                >
                  <div aria-hidden className="flex h-full flex-col gap-1">
                    <span
                      className={cn(
                        "flex size-6 items-center justify-center self-center rounded-full text-xs font-medium tabular-nums sm:self-start",
                        isToday && "bg-primary text-primary-foreground",
                        isSelected && !isToday && "ring-2 ring-primary"
                      )}
                    >
                      {day.getDate()}
                    </span>
                    {releases.length > 0 && (
                      <>
                        {/* Phones: a dot per release (max three). */}
                        <span className="flex justify-center gap-0.5 sm:hidden">
                          {releases.slice(0, 3).map((r) => (
                            <span
                              key={r.id}
                              className="size-1.5 rounded-full bg-primary"
                            />
                          ))}
                        </span>
                        <ul className="hidden min-w-0 flex-col gap-0.5 sm:flex">
                          {releases.slice(0, 2).map((r) => (
                            <li
                              key={r.id}
                              className={cn(
                                "truncate rounded-sm px-1.5 py-0.5 text-[0.7rem] leading-tight",
                                releaseStatus(r.status).tone === "outline"
                                  ? "bg-muted text-muted-foreground line-through"
                                  : "bg-primary/12 text-foreground"
                              )}
                            >
                              {r.artist}: {r.title}
                            </li>
                          ))}
                          {releases.length > 2 && (
                            <li className="px-1.5 text-[0.7rem] text-muted-foreground">
                              +{releases.length - 2} more
                            </li>
                          )}
                        </ul>
                      </>
                    )}
                  </div>
                </td>
              )
            })}
          </tr>
        ))}
      </tbody>
    </table>
  )
}
