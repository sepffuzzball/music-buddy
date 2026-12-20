import * as React from "react"
import { Link, useNavigate, useSearch } from "@tanstack/react-router"
import {
  ChartNoAxesColumn,
  ChevronRight,
  CircleAlert,
  Headphones,
  Table2,
} from "lucide-react"

import {
  STATS_RANGES,
  useCurrentUser,
  type ListeningStats,
  type RecentListen,
  type StatsQuery,
  type StatsRange,
} from "@/api"
import { AlbumArt } from "@/components/album-art"
import { EmptyState } from "@/components/empty-state"
import { PageHeader } from "@/components/page-header"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardAction,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Skeleton } from "@/components/ui/skeleton"
import {
  Table,
  TableBody,
  TableCaption,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import {
  browserTimeZone,
  useRecentListens,
  useStats,
} from "@/hooks/use-listening"
import { useHouseholdUsers } from "@/hooks/use-monitoring"
import { formatDate, timeAgo } from "@/lib/format"
import {
  clientLabel,
  formatListeningTime,
  hourLabel,
  peakIndex,
  RANGE_DESCRIPTIONS,
  RANGE_LABELS,
  sourceLabel,
  WEEKDAYS,
} from "@/lib/listening"

/** `/stats?scope=household&range=year` or `?scope=user&person=3`. */
export interface StatsSearch {
  scope?: "me" | "household" | "user"
  person?: number
  range?: StatsRange
}

export function validateStatsSearch(s: Record<string, unknown>): StatsSearch {
  const person = Number(s.person)
  const scope = ["me", "household", "user"].includes(String(s.scope))
    ? (s.scope as StatsSearch["scope"])
    : undefined
  return {
    scope,
    person:
      Number.isInteger(person) && person > 0 && scope === "user"
        ? person
        : undefined,
    range: STATS_RANGES.includes(s.range as StatsRange)
      ? (s.range as StatsRange)
      : undefined,
  }
}

const RECENT_LIMIT = 20

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <Card className="gap-1">
      <CardHeader>
        <CardDescription>{label}</CardDescription>
      </CardHeader>
      <CardContent>
        <p className="text-3xl font-semibold tracking-tight tabular-nums">
          {value}
        </p>
      </CardContent>
    </Card>
  )
}

function Plays({ n }: { n: number }) {
  return (
    <span className="shrink-0 text-muted-foreground tabular-nums">
      {n.toLocaleString("en")} {n === 1 ? "play" : "plays"}
    </span>
  )
}

function TopArtists({ items }: { items: ListeningStats["top_artists"] }) {
  const max = Math.max(1, ...items.map((a) => a.plays))
  return (
    <Card>
      <CardHeader>
        <CardTitle className="font-semibold">Top artists</CardTitle>
      </CardHeader>
      <CardContent>
        <ol className="flex flex-col gap-3.5" aria-label="Top artists">
          {items.slice(0, 6).map((a, i) => (
            <li key={a.name} className="flex flex-col gap-1.5">
              <div className="flex justify-between gap-3 text-sm">
                <span className="min-w-0 truncate">
                  <span className="mr-2 font-mono text-muted-foreground tabular-nums">
                    {i + 1}
                  </span>
                  {a.name}
                </span>
                <Plays n={a.plays} />
              </div>
              <div className="h-1.5 overflow-hidden rounded-full bg-muted">
                <div
                  className="h-full rounded-full bg-primary"
                  style={{ width: `${(a.plays / max) * 100}%` }}
                />
              </div>
            </li>
          ))}
        </ol>
      </CardContent>
    </Card>
  )
}

function TopAlbums({ items }: { items: ListeningStats["top_albums"] }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="font-semibold">Top albums</CardTitle>
      </CardHeader>
      <CardContent>
        <ol
          className="grid grid-cols-1 gap-4 sm:grid-cols-2"
          aria-label="Top albums"
        >
          {items.slice(0, 6).map((t) => (
            <li
              key={`${t.artist}-${t.title}`}
              className="flex min-w-0 items-center gap-3"
            >
              <AlbumArt src={t.cover} alt="" className="size-14 shrink-0" />
              <div className="min-w-0">
                <p className="truncate text-sm font-medium">{t.title}</p>
                <p className="truncate text-xs text-muted-foreground">
                  {t.artist}
                </p>
                <p className="text-xs">
                  <Plays n={t.plays} />
                </p>
              </div>
            </li>
          ))}
        </ol>
      </CardContent>
    </Card>
  )
}

function TopTracks({ items }: { items: ListeningStats["top_tracks"] }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="font-semibold">Top tracks</CardTitle>
      </CardHeader>
      <CardContent>
        <ol className="flex flex-col divide-y" aria-label="Top tracks">
          {items.slice(0, 8).map((t, i) => (
            <li
              key={`${t.artist}-${t.title}`}
              className="flex items-center gap-3 py-2 text-sm first:pt-0 last:pb-0"
            >
              <span className="w-5 shrink-0 font-mono text-muted-foreground tabular-nums">
                {i + 1}
              </span>
              <span className="flex min-w-0 flex-1 flex-col">
                <span className="truncate font-medium">{t.title}</span>
                <span className="truncate text-muted-foreground">
                  {t.artist}
                </span>
              </span>
              <Plays n={t.plays} />
            </li>
          ))}
        </ol>
      </CardContent>
    </Card>
  )
}

/** 24 bars; screen readers (and anyone who asks) get the table instead. */
function HourChart({ byHour }: { byHour: number[] }) {
  const [table, setTable] = React.useState(false)
  const tz = browserTimeZone()
  const max = Math.max(1, ...byHour)
  const peak = peakIndex(byHour)
  const captionId = React.useId()
  return (
    <Card>
      <CardHeader>
        <CardTitle className="font-semibold">Listening by hour</CardTitle>
        <CardDescription id={captionId}>
          {peak >= 0
            ? `Busiest around ${hourLabel(peak)} (${byHour[peak]} plays)`
            : "No plays in this range"}
        </CardDescription>
        <CardAction>
          <Button
            variant="ghost"
            size="sm"
            aria-pressed={table}
            onClick={() => setTable((t) => !t)}
          >
            {table ? (
              <ChartNoAxesColumn data-icon="inline-start" />
            ) : (
              <Table2 data-icon="inline-start" />
            )}
            {table ? "Chart" : "Table"}
          </Button>
        </CardAction>
      </CardHeader>
      <CardContent>
        {!table && (
          <div aria-hidden>
            <div className="flex h-36 items-end gap-0.5 sm:gap-1.5">
              {byHour.map((v, hour) => (
                <div
                  key={hour}
                  className="flex-1 rounded-t-sm bg-chart-1/85 transition-colors hover:bg-chart-1"
                  style={{ height: `${Math.max(3, (v / max) * 100)}%` }}
                  title={`${hourLabel(hour)} · ${v} plays`}
                />
              ))}
            </div>
            <div className="mt-2 flex justify-between font-mono text-xs text-muted-foreground">
              <span>00</span>
              <span>06</span>
              <span>12</span>
              <span>18</span>
              <span>23</span>
            </div>
          </div>
        )}
        <div className={table ? "max-h-72 overflow-y-auto" : "sr-only"}>
          <Table aria-describedby={captionId}>
            <TableCaption className="sr-only">
              Plays by hour of day
            </TableCaption>
            <TableHeader>
              <TableRow>
                <TableHead scope="col">Hour</TableHead>
                <TableHead scope="col" className="text-right">
                  Plays
                </TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {byHour.map((v, hour) => (
                <TableRow key={hour}>
                  <TableCell className="font-mono tabular-nums">
                    {hourLabel(hour)}
                  </TableCell>
                  <TableCell className="text-right tabular-nums">{v}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
        {tz && (
          <p className="mt-3 text-sm text-muted-foreground">
            Times shown in {tz}
          </p>
        )}
      </CardContent>
    </Card>
  )
}

/** Seven labelled rows: readable as text, no table needed. */
function WeekdayChart({ byWeekday }: { byWeekday: number[] }) {
  const max = Math.max(1, ...byWeekday)
  const peak = peakIndex(byWeekday)
  return (
    <Card>
      <CardHeader>
        <CardTitle className="font-semibold">Listening by weekday</CardTitle>
        <CardDescription>
          {peak >= 0
            ? `${WEEKDAYS[peak]}s are the busiest`
            : "No plays in this range"}
        </CardDescription>
      </CardHeader>
      <CardContent>
        <ul className="flex flex-col gap-2" aria-label="Plays by weekday">
          {WEEKDAYS.map((day, i) => {
            const v = byWeekday[i] ?? 0
            return (
              <li
                key={day}
                className="grid grid-cols-[2.5rem_1fr_3.5rem] items-center gap-3 text-sm"
              >
                <span className="text-muted-foreground">
                  <abbr title={day} className="no-underline">
                    {day.slice(0, 3)}
                  </abbr>
                </span>
                <span
                  className="h-2.5 overflow-hidden rounded-full bg-muted"
                  aria-hidden
                >
                  <span
                    className="block h-full rounded-full bg-chart-2"
                    style={{ width: `${(v / max) * 100}%` }}
                  />
                </span>
                <span className="text-right tabular-nums">
                  {v.toLocaleString("en")}
                  <span className="sr-only"> plays</span>
                </span>
              </li>
            )
          })}
        </ul>
      </CardContent>
    </Card>
  )
}

function NewArtists({ items }: { items: ListeningStats["new_artists"] }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="font-semibold">New this month</CardTitle>
        <CardDescription>
          {items.length
            ? "Artists played for the first time this month"
            : "No new artists yet this month"}
        </CardDescription>
      </CardHeader>
      {items.length > 0 && (
        <CardContent>
          <ul className="flex flex-col divide-y" aria-label="New artists">
            {items.slice(0, 8).map((a) => (
              <li
                key={a.name}
                className="flex items-center justify-between gap-3 py-2 text-sm first:pt-0 last:pb-0"
              >
                <span className="truncate font-medium">{a.name}</span>
                <span className="shrink-0 text-muted-foreground">
                  First played {formatDate(new Date(a.first_played))}
                </span>
              </li>
            ))}
          </ul>
        </CardContent>
      )}
    </Card>
  )
}

function ListenRow({
  listen,
  showUser,
}: {
  listen: RecentListen
  showUser: boolean
}) {
  const at = new Date(listen.listened_at)
  return (
    <li className="flex flex-col gap-1.5 py-3 first:pt-0 last:pb-0 sm:flex-row sm:items-center sm:gap-4">
      <div className="flex min-w-0 flex-1 flex-col">
        <p className="truncate text-sm font-medium">{listen.track}</p>
        <p className="truncate text-sm text-muted-foreground">
          {listen.artist}
          {listen.release ? ` · ${listen.release}` : ""}
        </p>
      </div>
      <div className="flex flex-wrap items-center gap-1.5 sm:justify-end">
        {showUser && (
          <span className="mr-1 text-xs text-muted-foreground">
            {listen.user?.name ?? "Unattributed"}
          </span>
        )}
        <Badge variant="outline">{clientLabel(listen.client)}</Badge>
        <Badge variant="secondary">{sourceLabel(listen.source)}</Badge>
        {!listen.matched && (
          <Tooltip>
            <TooltipTrigger asChild>
              <Badge variant="warning" tabIndex={0}>
                <CircleAlert data-icon="inline-start" aria-hidden />
                Unmatched
              </Badge>
            </TooltipTrigger>
            <TooltipContent>
              Not matched to a known recording yet
            </TooltipContent>
          </Tooltip>
        )}
        <time
          dateTime={listen.listened_at}
          title={at.toLocaleString("en")}
          className="w-16 text-right text-xs text-muted-foreground tabular-nums"
        >
          {timeAgo(at)}
        </time>
      </div>
    </li>
  )
}

function RecentListens({
  query,
  showUser,
}: {
  query: Omit<StatsQuery, "range">
  showUser: boolean
}) {
  const recent = useRecentListens({ ...query, limit: RECENT_LIMIT })
  const items = recent.data?.items ?? []
  const unmatched = items.some((l) => !l.matched)
  return (
    <Card>
      <CardHeader>
        <CardTitle className="font-semibold">Recent listens</CardTitle>
        <CardDescription>
          Every play MusicBuddy received, newest first
        </CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col gap-4">
        {recent.isPending ? (
          <div className="flex flex-col gap-3" aria-hidden>
            <Skeleton className="h-10" />
            <Skeleton className="h-10" />
            <Skeleton className="h-10" />
          </div>
        ) : recent.isError ? (
          <p role="alert" className="text-sm text-destructive">
            Couldn't load recent listens: {recent.error.message}
          </p>
        ) : items.length ? (
          <>
            <ul className="flex flex-col divide-y" aria-label="Recent listens">
              {items.map((l) => (
                <ListenRow key={l.id} listen={l} showUser={showUser} />
              ))}
            </ul>
            {unmatched && (
              <p className="text-xs text-muted-foreground">
                Unmatched listens count toward these stats already. They are
                matched to a recording in the background, or stay as played if
                no match is found.
              </p>
            )}
          </>
        ) : (
          <p className="text-sm text-muted-foreground">No listens yet.</p>
        )}
      </CardContent>
    </Card>
  )
}

function StatsSkeleton() {
  return (
    <div className="flex flex-col gap-6" aria-hidden>
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
        <Skeleton className="h-28" />
        <Skeleton className="h-28" />
        <Skeleton className="h-28" />
      </div>
      <div className="grid gap-6 lg:grid-cols-2">
        <Skeleton className="h-80" />
        <Skeleton className="h-80" />
      </div>
    </div>
  )
}

function StatsBody({
  query,
  showUser,
}: {
  query: StatsQuery
  showUser: boolean
}) {
  const stats = useStats(query)
  const { range, ...scope } = query

  if (stats.isPending) return <StatsSkeleton />
  if (stats.isError) {
    return (
      <Alert variant="destructive">
        <CircleAlert />
        <AlertTitle>Couldn't load stats</AlertTitle>
        <AlertDescription>{stats.error.message}</AlertDescription>
      </Alert>
    )
  }
  const data = stats.data
  if (!data.total_plays) {
    return (
      <>
        <EmptyState
          icon={Headphones}
          title={
            range === "all"
              ? "No listening history yet"
              : `No listens in ${RANGE_DESCRIPTIONS[range]}`
          }
          description="Stats fill in as plays arrive from Plex, Plexamp and Music Assistant, or from an imported history."
        >
          <Button asChild variant="outline">
            <Link to="/settings" hash="listening">
              Set up listening
              <ChevronRight data-icon="inline-end" />
            </Link>
          </Button>
        </EmptyState>
        {range !== "all" && <RecentListens query={scope} showUser={showUser} />}
      </>
    )
  }

  return (
    <div
      className="flex flex-col gap-6 transition-opacity data-[stale=true]:opacity-60"
      data-stale={stats.isPlaceholderData}
      aria-busy={stats.isPlaceholderData}
    >
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
        <Stat label="Plays" value={data.total_plays.toLocaleString("en")} />
        <Stat
          label="Time listened"
          value={formatListeningTime(data.total_ms)}
        />
        <Stat
          label="New artists this month"
          value={String(data.new_artists.length)}
        />
      </div>

      <div className="grid gap-6 lg:grid-cols-2">
        <TopArtists items={data.top_artists} />
        <TopAlbums items={data.top_albums} />
      </div>

      <div className="grid gap-6 lg:grid-cols-2">
        <HourChart byHour={data.by_hour} />
        <WeekdayChart byWeekday={data.by_weekday} />
      </div>

      <div className="grid gap-6 lg:grid-cols-2">
        <TopTracks items={data.top_tracks} />
        <NewArtists items={data.new_artists} />
      </div>

      <RecentListens query={scope} showUser={showUser} />
    </div>
  )
}

export function StatsPage() {
  const user = useCurrentUser()
  const admin = user.role === "admin"
  const search: StatsSearch = useSearch({ from: "/stats" })
  const navigate = useNavigate({ from: "/stats" })
  const users = useHouseholdUsers(admin)

  const range: StatsRange = search.range ?? "month"
  // Members can't look at one person; fall back to their own stats.
  const scope: StatsQuery["scope"] =
    search.scope === "user" && (!admin || !search.person)
      ? "me"
      : (search.scope ?? "me")
  const person = scope === "user" ? search.person : undefined
  const others = (users.data ?? []).filter((u) => u.id !== user.id)
  const personName = others.find((u) => u.id === person)?.name

  const set = (patch: Partial<StatsSearch>) =>
    void navigate({
      search: (prev: StatsSearch) => ({ ...prev, ...patch }),
      replace: true,
    })

  const query: StatsQuery =
    scope === "user" ? { scope, user_id: person, range } : { scope, range }

  const who =
    scope === "household"
      ? "The household's listening"
      : scope === "user"
        ? `${personName ?? "This person"}'s listening`
        : "Your listening"

  return (
    <>
      <PageHeader
        title="Stats"
        description={`${who} over ${RANGE_DESCRIPTIONS[range]}.`}
      >
        <div className="flex w-full flex-wrap items-center gap-2 sm:w-auto">
          <ToggleGroup
            type="single"
            variant="outline"
            value={scope === "user" ? "" : scope}
            onValueChange={(v) =>
              v &&
              set({
                scope: v as "me" | "household",
                person: undefined,
              })
            }
            aria-label="Whose stats"
          >
            <ToggleGroupItem value="me">Me</ToggleGroupItem>
            <ToggleGroupItem value="household">Household</ToggleGroupItem>
          </ToggleGroup>
          {admin && others.length > 0 && (
            <Select
              value={person ? String(person) : ""}
              onValueChange={(v) => set({ scope: "user", person: Number(v) })}
            >
              <SelectTrigger
                aria-label="One person's stats"
                className="min-w-0 flex-1 sm:w-44 sm:flex-none"
              >
                <SelectValue placeholder="One person…" />
              </SelectTrigger>
              <SelectContent>
                <SelectGroup>
                  {others.map((u) => (
                    <SelectItem key={u.id} value={String(u.id)}>
                      {u.name}
                    </SelectItem>
                  ))}
                </SelectGroup>
              </SelectContent>
            </Select>
          )}
        </div>
      </PageHeader>

      <Tabs
        value={range}
        onValueChange={(v) => set({ range: v as StatsRange })}
        className="gap-5"
      >
        <TabsList aria-label="Time range">
          {STATS_RANGES.map((r) => (
            <TabsTrigger key={r} value={r}>
              {RANGE_LABELS[r]}
            </TabsTrigger>
          ))}
        </TabsList>
        <TabsContent value={range} className="flex flex-col gap-6">
          <StatsBody query={query} showUser={scope === "household"} />
        </TabsContent>
      </Tabs>
    </>
  )
}
