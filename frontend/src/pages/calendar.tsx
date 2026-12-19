import * as React from "react"
import { useNavigate, useSearch } from "@tanstack/react-router"
import { CalendarDays, ChevronLeft, ChevronRight, X } from "lucide-react"

import {
  RELEASE_TYPES,
  useCurrentUser,
  type CalendarRelease,
  type ReleaseType,
} from "@/api"
import { AlbumArt } from "@/components/album-art"
import { CalendarMonth } from "@/components/calendar-month"
import { ReleaseItem, ReleaseStatusBadge } from "@/components/calendar-release"
import { CalendarSubscribeButton } from "@/components/calendar-subscribe"
import { CalendarWeek } from "@/components/calendar-week"
import { EmptyState } from "@/components/empty-state"
import { PageHeader } from "@/components/page-header"
import { Button } from "@/components/ui/button"
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Skeleton } from "@/components/ui/skeleton"
import { Spinner } from "@/components/ui/spinner"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { useLibrarySnapshot } from "@/hooks/use-library"
import { useIsMobile } from "@/hooks/use-mobile"
import { useCalendar, useHouseholdUsers } from "@/hooks/use-monitoring"
import { formatDate, relativeDay } from "@/lib/format"
import {
  addMonths,
  CALENDAR_VIEWS,
  calendarRange,
  endOfWeek,
  parseISODate,
  releasesByDay,
  releaseTypeLabel,
  startOfDay,
  startOfMonth,
  startOfWeek,
  stepAnchor,
  toISODate,
  type CalendarView,
} from "@/lib/monitoring"

export interface CalendarSearch {
  view?: CalendarView
  /** YYYY-MM-DD: the selected day, which also picks the month or week. */
  date?: string
  artist?: number
  kind?: ReleaseType
  person?: number
}

const positiveInt = (v: unknown) => {
  const n = Number(v)
  return Number.isInteger(n) && n > 0 ? n : undefined
}

export function validateCalendarSearch(
  s: Record<string, unknown>
): CalendarSearch {
  return {
    view: CALENDAR_VIEWS.includes(s.view as CalendarView)
      ? (s.view as CalendarView)
      : undefined,
    date:
      typeof s.date === "string" && parseISODate(s.date) ? s.date : undefined,
    artist: positiveInt(s.artist),
    kind: RELEASE_TYPES.includes(s.kind as ReleaseType)
      ? (s.kind as ReleaseType)
      : undefined,
    person: positiveInt(s.person),
  }
}

function periodLabel(view: CalendarView, anchor: Date) {
  if (view === "month") {
    return formatDate(anchor, { month: "long", year: "numeric" })
  }
  if (view === "week") {
    const start = startOfWeek(anchor)
    const end = endOfWeek(anchor)
    const endText =
      start.getMonth() === end.getMonth()
        ? String(end.getDate())
        : formatDate(end)
    return `${formatDate(start)} – ${endText}, ${end.getFullYear()}`
  }
  const next = addMonths(startOfMonth(anchor), 1)
  return `${formatDate(anchor, { month: "short" })} – ${formatDate(next, {
    month: "short",
    year: "numeric",
  })}`
}

function FilterSelect({
  label,
  value,
  onChange,
  options,
}: {
  label: string
  value: string
  onChange: (value: string) => void
  options: { value: string; label: string }[]
}) {
  return (
    <Select value={value} onValueChange={onChange}>
      <SelectTrigger
        aria-label={label}
        className="min-w-0 flex-1 sm:w-44 sm:flex-none"
      >
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        <SelectGroup>
          {options.map((o) => (
            <SelectItem key={o.value} value={o.value}>
              {o.label}
            </SelectItem>
          ))}
        </SelectGroup>
      </SelectContent>
    </Select>
  )
}

function ListView({ items }: { items: CalendarRelease[] }) {
  const months = React.useMemo(() => {
    const groups = new Map<string, CalendarRelease[]>()
    for (const r of items) {
      const d = parseISODate(r.date)
      if (!d) continue
      const key = formatDate(d, { month: "long", year: "numeric" })
      groups.set(key, [...(groups.get(key) ?? []), r])
    }
    return [...groups.entries()]
  }, [items])

  return (
    <div className="flex flex-col gap-8">
      {months.map(([month, releases]) => (
        <section key={month} aria-label={month} className="flex flex-col gap-3">
          <h2 className="text-sm font-semibold tracking-wide text-muted-foreground uppercase">
            {month}
          </h2>
          <ol className="flex flex-col gap-2">
            {releases.map((r) => {
              const date = parseISODate(r.date)!
              return (
                <li
                  key={r.id}
                  className="flex items-center gap-3 rounded-xl bg-card p-3 ring-1 ring-foreground/10 sm:gap-4 sm:p-4"
                >
                  <time
                    dateTime={r.date}
                    className="flex w-10 shrink-0 flex-col items-center leading-none sm:w-12"
                  >
                    <span className="text-xs text-muted-foreground uppercase">
                      {formatDate(date, { weekday: "short" })}
                    </span>
                    <span className="text-2xl font-semibold tabular-nums">
                      {date.getDate()}
                    </span>
                  </time>
                  <AlbumArt
                    src={r.cover}
                    alt=""
                    className="size-12 shrink-0 sm:size-14"
                  />
                  <div className="min-w-0 flex-1">
                    <p className="truncate font-medium">{r.title}</p>
                    <p className="truncate text-sm text-muted-foreground">
                      {r.artist} · {releaseTypeLabel(r.kind)}
                    </p>
                    <div className="mt-1 sm:hidden">
                      <ReleaseStatusBadge status={r.status} />
                    </div>
                  </div>
                  <div className="hidden flex-col items-end gap-1 sm:flex">
                    <ReleaseStatusBadge status={r.status} />
                    <span className="text-xs text-muted-foreground">
                      {relativeDay(date)}
                    </span>
                  </div>
                </li>
              )
            })}
          </ol>
        </section>
      ))}
    </div>
  )
}

function DayDetails({
  day,
  releases,
}: {
  day: Date
  releases: CalendarRelease[]
}) {
  const label = formatDate(day, {
    weekday: "long",
    month: "long",
    day: "numeric",
  })
  return (
    <section
      aria-label={`Releases on ${label}`}
      className="flex flex-col gap-3"
    >
      <h2 className="text-sm font-semibold">
        {label}{" "}
        <span className="font-normal text-muted-foreground">
          · {relativeDay(day)}
        </span>
      </h2>
      {releases.length ? (
        <ul className="grid gap-2 md:grid-cols-2">
          {releases.map((r) => (
            <ReleaseItem key={r.id} release={r} />
          ))}
        </ul>
      ) : (
        <p className="text-sm text-muted-foreground">
          No releases on this day.
        </p>
      )}
    </section>
  )
}

export function CalendarPage() {
  const search = useSearch({ from: "/calendar" })
  const navigate = useNavigate({ from: "/calendar" })
  const isMobile = useIsMobile()
  const user = useCurrentUser()
  const admin = user.role === "admin"
  // Phones open on the list: it reads top to bottom with one thumb (UI-05).
  const view: CalendarView = search.view ?? (isMobile ? "list" : "month")
  const today = React.useMemo(() => startOfDay(new Date()), [])
  const anchor = React.useMemo(
    () => parseISODate(search.date) ?? today,
    [search.date, today]
  )
  const range = calendarRange(view, anchor)
  const calendar = useCalendar({
    ...range,
    artist_id: search.artist,
    kind: search.kind,
    user_id: search.person,
  })
  const items = React.useMemo(() => calendar.data?.items ?? [], [calendar.data])
  const byDay = React.useMemo(() => releasesByDay(items), [items])

  const users = useHouseholdUsers(admin)
  const library = useLibrarySnapshot()
  const artists = React.useMemo(
    () =>
      (library.data?.artists ?? [])
        .filter((a) => a.monitored)
        .sort((a, b) => a.name.localeCompare(b.name)),
    [library.data]
  )

  const set = (patch: Partial<CalendarSearch>, replace = false) =>
    void navigate({
      search: (prev: CalendarSearch) => ({ ...prev, ...patch }),
      replace,
    })
  const filtered = Boolean(search.artist || search.kind || search.person)

  const people = admin
    ? (users.data ?? []).map((u) => ({
        value: String(u.id),
        label: u.id === user.id ? `${u.name} (you)` : u.name,
      }))
    : [{ value: String(user.id), label: "Just me" }]

  return (
    <>
      <PageHeader
        title="Calendar"
        description="Announced and upcoming releases from monitored artists. They download as soon as TIDAL has them."
      >
        <CalendarSubscribeButton />
      </PageHeader>
      <Tabs
        value={view}
        onValueChange={(v) => set({ view: v as CalendarView })}
        className="gap-5"
      >
        <div className="flex flex-col gap-3">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <TabsList>
              <TabsTrigger value="month">Month</TabsTrigger>
              <TabsTrigger value="week">Week</TabsTrigger>
              <TabsTrigger value="list">List</TabsTrigger>
            </TabsList>
            <div className="flex items-center gap-1">
              <Button
                variant="ghost"
                size="icon"
                aria-label={`Previous ${view === "week" ? "week" : "month"}`}
                onClick={() =>
                  set({ date: toISODate(stepAnchor(view, anchor, -1)) })
                }
              >
                <ChevronLeft />
              </Button>
              <p
                className="min-w-32 text-center text-sm font-medium tabular-nums"
                aria-live="polite"
              >
                {periodLabel(view, anchor)}
              </p>
              <Button
                variant="ghost"
                size="icon"
                aria-label={`Next ${view === "week" ? "week" : "month"}`}
                onClick={() =>
                  set({ date: toISODate(stepAnchor(view, anchor, 1)) })
                }
              >
                <ChevronRight />
              </Button>
              <Button
                variant="outline"
                size="sm"
                className="ml-1"
                onClick={() => set({ date: undefined })}
              >
                Today
              </Button>
            </div>
          </div>
          <div
            className="flex flex-wrap items-center gap-2"
            role="group"
            aria-label="Filters"
          >
            <FilterSelect
              label="Person"
              value={search.person ? String(search.person) : "all"}
              onChange={(v) =>
                set({ person: v === "all" ? undefined : Number(v) })
              }
              options={[{ value: "all", label: "Everyone" }, ...people]}
            />
            <FilterSelect
              label="Artist"
              value={search.artist ? String(search.artist) : "all"}
              onChange={(v) =>
                set({ artist: v === "all" ? undefined : Number(v) })
              }
              options={[
                { value: "all", label: "All artists" },
                ...artists.map((a) => ({ value: String(a.id), label: a.name })),
              ]}
            />
            <FilterSelect
              label="Release type"
              value={search.kind ?? "all"}
              onChange={(v) =>
                set({ kind: v === "all" ? undefined : (v as ReleaseType) })
              }
              options={[
                { value: "all", label: "All types" },
                ...RELEASE_TYPES.map((t) => ({
                  value: t,
                  label: releaseTypeLabel(t),
                })),
              ]}
            />
            {filtered && (
              <Button
                variant="ghost"
                size="sm"
                onClick={() =>
                  set({ person: undefined, artist: undefined, kind: undefined })
                }
              >
                <X data-icon="inline-start" />
                Clear
              </Button>
            )}
            {calendar.isFetching && !calendar.isPending && (
              <Spinner aria-label="Updating" />
            )}
          </div>
        </div>
        {calendar.isError && (
          <p role="alert" className="text-sm text-destructive">
            Couldn't load the calendar: {calendar.error.message}
          </p>
        )}
        <TabsContent value="month" className="flex flex-col gap-6">
          <CalendarMonth
            anchor={anchor}
            selected={anchor}
            today={today}
            byDay={byDay}
            onSelect={(day) => set({ date: toISODate(day) }, true)}
          />
          <DayDetails
            day={anchor}
            releases={byDay.get(toISODate(anchor)) ?? []}
          />
        </TabsContent>
        <TabsContent value="week" className="flex flex-col gap-4">
          {calendar.isPending ? (
            <Skeleton className="h-48 rounded-xl" />
          ) : (
            <CalendarWeek anchor={anchor} byDay={byDay} today={today} />
          )}
        </TabsContent>
        <TabsContent value="list">
          {calendar.isPending ? (
            <div className="flex flex-col gap-2" aria-hidden>
              <Skeleton className="h-20 rounded-xl" />
              <Skeleton className="h-20 rounded-xl" />
              <Skeleton className="h-20 rounded-xl" />
            </div>
          ) : items.length ? (
            <ListView items={items} />
          ) : (
            <EmptyState
              icon={CalendarDays}
              title={filtered ? "No matching releases" : "No upcoming releases"}
              description={
                filtered
                  ? "Nothing matches these filters in this period. Clear them or look further ahead."
                  : "Once you monitor artists, their announced singles, EPs and albums are listed here."
              }
            />
          )}
        </TabsContent>
      </Tabs>
    </>
  )
}
