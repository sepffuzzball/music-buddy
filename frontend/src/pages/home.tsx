import * as React from "react"
import {
  CalendarDays,
  Disc3,
  Download,
  Pause,
  Radio,
  Speaker,
} from "lucide-react"

import { useCurrentUser, type NowPlayingItem } from "@/api"
import { AlbumArt } from "@/components/album-art"
import { useAppUI } from "@/components/app-ui"
import { EmptyState } from "@/components/empty-state"
import { Equalizer } from "@/components/equalizer"
import { SearchTidalButton } from "@/components/library-actions"
import { PageHeader } from "@/components/page-header"
import { QueueRow, ReleaseRow } from "@/components/rows"
import { Section, ViewAllLink } from "@/components/section"
import { Avatar, AvatarFallback } from "@/components/ui/avatar"
import { HouseholdAvatar } from "@/components/user-avatar"
import { Badge } from "@/components/ui/badge"
import {
  Card,
  CardAction,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { Skeleton } from "@/components/ui/skeleton"
import type { Album } from "@/demo"
import { useContent } from "@/hooks/use-content"
import { useNowPlaying } from "@/hooks/use-listening"
import { useCalendar } from "@/hooks/use-monitoring"
import { formatDuration, timeAgo } from "@/lib/format"
import { clientLabel, playbackPosition } from "@/lib/listening"
import { addDays, startOfDay, toISODate } from "@/lib/monitoring"
import { cn } from "@/lib/utils"

function greeting(now = new Date()) {
  const h = now.getHours()
  if (h < 5) return "Late night listening"
  if (h < 12) return "Good morning"
  if (h < 18) return "Good afternoon"
  return "Good evening"
}

/** The clock, ticking once a second while `active`. */
function useNow(active: boolean) {
  const [now, setNow] = React.useState(() => Date.now())
  React.useEffect(() => {
    if (!active) return
    const id = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(id)
  }, [active])
  return now
}

/** Position and length in seconds, moving on while the track plays. */
function usePlayback(item: NowPlayingItem) {
  const now = useNow(item.state === "playing")
  const position = playbackPosition(item, now) / 1000
  const duration = item.duration_ms ? item.duration_ms / 1000 : null
  return { position, duration }
}

const listenerName = (item: NowPlayingItem) =>
  item.user?.name ?? "Unattributed Plex account"

const deviceLabel = (item: NowPlayingItem) =>
  [clientLabel(item.client), item.player].filter(Boolean).join(" · ")

/** The library album this item is from, for the album dialog. */
function useLibraryAlbum(item: NowPlayingItem): Album | undefined {
  const { albums } = useContent()
  return React.useMemo(() => {
    if (!item.release) return undefined
    const key = (a: string, t: string) =>
      `${a.toLowerCase()}\u0000${t.toLowerCase()}`
    const want = key(item.artist, item.release)
    return albums.find((a) => key(a.artist, a.title) === want)
  }, [albums, item.artist, item.release])
}

function NowPlayingHero({ item }: { item: NowPlayingItem }) {
  const titleId = React.useId()
  const { openAlbum } = useAppUI()
  const album = useLibraryAlbum(item)
  const { position, duration } = usePlayback(item)
  const playing = item.state === "playing"
  const pct = duration ? (position / duration) * 100 : 0
  const art = (
    <AlbumArt
      src={item.cover}
      alt={item.release ? `${item.release} cover` : `${item.track} cover`}
      priority
      className="shadow-[0_24px_60px_-12px_rgb(0_0_0/0.7)] transition-transform duration-300 group-hover:-translate-y-1"
    />
  )

  return (
    <section
      aria-labelledby={titleId}
      className="relative isolate overflow-hidden rounded-xl bg-hero text-hero-foreground ring-1 ring-foreground/10"
    >
      {item.cover && (
        <img
          src={item.cover}
          alt=""
          aria-hidden
          className="absolute inset-y-0 right-0 -z-20 h-full w-full scale-110 [mask-image:linear-gradient(to_right,transparent_0%,black_35%)] object-cover object-center blur-[2px] md:w-[72%] md:[mask-image:linear-gradient(to_right,transparent_0%,black_42%)]"
        />
      )}
      {/* Fade the artwork into the charcoal panel and lift the type off it. */}
      <div
        className="absolute inset-0 -z-10 bg-linear-to-r from-hero via-hero/80 to-hero/10 md:via-hero/55"
        aria-hidden
      />
      <div
        className="absolute inset-0 -z-10 bg-linear-to-t from-hero/85 via-hero/10 to-transparent"
        aria-hidden
      />
      <div
        className="absolute -top-32 -left-24 -z-10 size-[28rem] rounded-full bg-chart-3/25 blur-3xl"
        aria-hidden
      />

      <div className="flex flex-col gap-6 p-5 sm:p-8 md:min-h-[22rem] md:flex-row md:items-end md:gap-9 lg:p-10">
        {album ? (
          <button
            type="button"
            onClick={() => openAlbum(album.id)}
            className="group w-36 shrink-0 rounded-md outline-none focus-visible:ring-2 focus-visible:ring-hero-accent focus-visible:ring-offset-4 focus-visible:ring-offset-hero sm:w-44 lg:w-60"
            aria-label={`Show ${album.title} by ${album.artist}`}
          >
            {art}
          </button>
        ) : (
          <div className="w-36 shrink-0 sm:w-44 lg:w-60">{art}</div>
        )}

        <div className="flex max-w-2xl min-w-0 flex-1 flex-col gap-4">
          <p className="flex items-center gap-2.5 text-xs font-semibold tracking-[0.2em] text-hero-accent">
            {playing ? (
              <Equalizer />
            ) : (
              <Pause className="size-3.5" aria-hidden />
            )}
            {playing ? "NOW PLAYING" : "PAUSED"}
          </p>
          <div className="flex flex-col gap-2">
            <h2
              id={titleId}
              className="text-4xl leading-[1.02] font-bold tracking-tight text-balance break-words sm:text-5xl lg:text-6xl"
            >
              {item.track}
            </h2>
            <p className="text-base text-hero-muted sm:text-lg">
              <span className="font-medium text-hero-foreground">
                {item.artist}
              </span>
              {item.release && (
                <>
                  <span aria-hidden> · </span>
                  <span className="sr-only">from </span>
                  {item.release}
                </>
              )}
            </p>
          </div>

          {duration !== null && (
            <div className="flex max-w-lg flex-col gap-1.5">
              <div
                role="progressbar"
                aria-label="Track position"
                aria-valuemin={0}
                aria-valuemax={Math.round(duration)}
                aria-valuenow={Math.round(position)}
                aria-valuetext={`${formatDuration(position)} of ${formatDuration(duration)}`}
                className="h-1 overflow-hidden rounded-full bg-hero-foreground/15"
              >
                <div
                  className={cn(
                    "h-full rounded-full bg-hero-accent",
                    playing && "transition-[width] duration-1000 ease-linear"
                  )}
                  style={{ width: `${pct}%` }}
                />
              </div>
              <div className="flex justify-between font-mono text-xs text-hero-muted tabular-nums">
                <span>{formatDuration(position)}</span>
                <span>{formatDuration(duration)}</span>
              </div>
            </div>
          )}

          <div className="flex flex-wrap items-center gap-x-5 gap-y-2 text-sm text-hero-muted">
            <span className="flex items-center gap-2">
              {item.user ? (
                <HouseholdAvatar
                  user={item.user}
                  className="size-6"
                  fallbackClassName="bg-hero-accent/20 text-[0.65rem] font-semibold text-hero-accent"
                />
              ) : (
                <Avatar className="size-6">
                  <AvatarFallback className="bg-hero-accent/20 text-[0.65rem] font-semibold text-hero-accent">
                    ?
                  </AvatarFallback>
                </Avatar>
              )}
              <span>
                <span className="font-medium text-hero-foreground">
                  {listenerName(item)}
                </span>{" "}
                {playing ? "is listening" : "paused"}
              </span>
            </span>
            <span className="flex items-center gap-1.5">
              <Speaker className="size-4" aria-hidden />
              {deviceLabel(item)}
            </span>
            {album?.resolution && (
              <span className="hidden items-center gap-1.5 sm:flex">
                <Disc3 className="size-4" aria-hidden />
                {album.resolution} FLAC
              </span>
            )}
          </div>
        </div>
      </div>
    </section>
  )
}

/** Everyone else playing right now, one compact row each. */
function OtherListener({ item }: { item: NowPlayingItem }) {
  const { position, duration } = usePlayback(item)
  const playing = item.state === "playing"
  return (
    <li className="flex min-w-0 items-center gap-3 rounded-lg bg-card p-3 ring-1 ring-foreground/10">
      <AlbumArt src={item.cover} alt="" className="size-14 shrink-0" />
      <div className="flex min-w-0 flex-1 flex-col gap-1">
        <div className="flex min-w-0 items-center gap-2">
          <p className="truncate text-sm font-medium">{item.track}</p>
          {playing ? (
            <Equalizer className="h-3 shrink-0 text-primary" />
          ) : (
            <Badge variant="secondary">Paused</Badge>
          )}
        </div>
        <p className="truncate text-sm text-muted-foreground">
          {item.artist}
          {item.release ? ` · ${item.release}` : ""}
        </p>
        <p className="text-xs text-muted-foreground">
          <span className="font-medium text-foreground">
            {listenerName(item)}
          </span>{" "}
          · {deviceLabel(item)}
          {duration !== null && (
            <span className="font-mono tabular-nums">
              {" "}
              · {formatDuration(position)} / {formatDuration(duration)}
            </span>
          )}
        </p>
      </div>
    </li>
  )
}

function NowPlayingSection() {
  const { data, isPending, isError, error } = useNowPlaying()
  const items = data?.items ?? []

  if (isPending) {
    return (
      <Skeleton className="h-[26rem] rounded-xl md:h-[22rem]" aria-hidden />
    )
  }
  if (!items.length) {
    return (
      <EmptyState
        icon={Radio}
        className="min-h-64 border-solid bg-card"
        title={
          isError ? "Now playing is unavailable" : "Nothing playing right now"
        }
        description={
          isError
            ? `MusicBuddy couldn't ask who is listening (${error.message}). It tries again shortly.`
            : "When someone in the household plays music in Plexamp or Music Assistant, it shows up here."
        }
      />
    )
  }
  const [first, ...others] = items
  return (
    <div className="flex flex-col gap-3">
      <NowPlayingHero item={first!} />
      {others.length > 0 && (
        <section aria-label="Also listening" className="flex flex-col gap-2">
          <h2 className="text-sm font-medium text-muted-foreground">
            Also listening
          </h2>
          <ul className="grid gap-3 md:grid-cols-2">
            {others.map((item, i) => (
              <OtherListener
                key={`${item.user?.id ?? "anon"}-${item.player ?? i}`}
                item={item}
              />
            ))}
          </ul>
        </section>
      )}
    </div>
  )
}

function AlbumTile({ album }: { album: Album }) {
  const { openAlbum } = useAppUI()
  return (
    <li className="snap-start">
      <button
        type="button"
        onClick={() => openAlbum(album.id)}
        className="group flex w-full flex-col gap-2.5 rounded-lg text-left outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-4 focus-visible:ring-offset-background"
      >
        <AlbumArt
          src={album.art}
          alt={`${album.title} cover`}
          className="shadow-sm transition duration-300 group-hover:-translate-y-1 group-hover:shadow-lg"
        />
        <span className="flex min-w-0 flex-col gap-0.5">
          <span className="truncate text-sm font-medium">{album.title}</span>
          <span className="truncate text-sm text-muted-foreground">
            {album.artist}
          </span>
          {album.addedAt && (
            <span className="truncate text-xs text-muted-foreground">
              {timeAgo(album.addedAt)}
              {album.addedBy ? ` · ${album.addedBy}` : ""}
            </span>
          )}
        </span>
      </button>
    </li>
  )
}

/** Next releases from the calendar: announced or just out, five at most. */
function useUpcoming() {
  const today = React.useMemo(() => startOfDay(new Date()), [])
  const query = useCalendar({
    start: toISODate(today),
    end: toISODate(addDays(today, 45)),
  })
  return {
    ...query,
    data: query.data?.items
      .filter((r) => ["announced", "available"].includes(r.status))
      .slice(0, 5),
  }
}

export function HomePage() {
  const user = useCurrentUser()
  const content = useContent()
  const upcomingQuery = useUpcoming()
  const upcoming = upcomingQuery.data ?? []
  const firstName = user.name.split(" ")[0]

  return (
    <>
      <PageHeader
        title="Home"
        description={`${greeting()}, ${firstName}. Here's what the household is up to.`}
      />

      <NowPlayingSection />

      <Section
        title="Recently added"
        description={
          content.recent.length
            ? `${content.recent.length} albums landed in Plex lately`
            : undefined
        }
        viewAll={{ to: "/library", search: { tab: "albums" } }}
      >
        {content.loading && !content.recent.length ? (
          <div
            className="grid grid-cols-2 gap-4 md:grid-cols-3 xl:grid-cols-6"
            aria-hidden
          >
            {Array.from({ length: 6 }, (_, i) => (
              <Skeleton key={i} className="aspect-square rounded-md" />
            ))}
          </div>
        ) : content.recent.length ? (
          <ul className="-mx-4 scrollbar-none grid snap-x scroll-px-4 auto-cols-[42%] grid-flow-col gap-4 overflow-x-auto px-4 pb-2 sm:auto-cols-[28%] md:mx-0 md:grid-flow-row md:grid-cols-3 md:overflow-visible md:px-0 md:pb-0 xl:grid-cols-6 xl:gap-5">
            {content.recent.map((album) => (
              <AlbumTile key={album.id} album={album} />
            ))}
          </ul>
        ) : (
          <EmptyState
            icon={Disc3}
            title="No albums yet"
            description="Albums appear here as soon as they are imported or downloaded into your Plex library."
          />
        )}
      </Section>

      <div className="grid gap-6 lg:grid-cols-2">
        <Card className="gap-2">
          <CardHeader>
            <CardTitle className="text-base font-semibold">
              Download queue
            </CardTitle>
            <CardDescription>
              {content.queue.length
                ? `${content.queue.length} ${content.queue.length === 1 ? "album" : "albums"} · one at a time, lossless only`
                : "Lossless downloads into your library"}
            </CardDescription>
            <CardAction>
              <ViewAllLink to="/downloads" />
            </CardAction>
          </CardHeader>
          <CardContent>
            {content.loading ? (
              <div className="flex flex-col gap-3 py-2" aria-hidden>
                <Skeleton className="h-12" />
                <Skeleton className="h-12" />
              </div>
            ) : content.queue.length ? (
              <ul className="flex flex-col divide-y">
                {content.queue.map((item) => (
                  <QueueRow key={item.id} item={item} />
                ))}
              </ul>
            ) : (
              <EmptyState
                icon={Download}
                className="border-none"
                title="Queue is empty"
                description="Requested albums and new releases wait here while they download."
              >
                <SearchTidalButton variant="outline" />
              </EmptyState>
            )}
          </CardContent>
        </Card>

        <Card className="gap-2">
          <CardHeader>
            <CardTitle className="text-base font-semibold">
              Upcoming releases
            </CardTitle>
            <CardDescription>
              {upcoming.length
                ? "From artists the household monitors"
                : "New music from monitored artists"}
            </CardDescription>
            <CardAction>
              <ViewAllLink to="/calendar" />
            </CardAction>
          </CardHeader>
          <CardContent>
            {upcomingQuery.isPending ? (
              <div className="flex flex-col gap-3 py-2" aria-hidden>
                <Skeleton className="h-12" />
                <Skeleton className="h-12" />
              </div>
            ) : upcoming.length ? (
              <ul className="flex flex-col divide-y">
                {upcoming.map((release) => (
                  <ReleaseRow key={release.id} release={release} />
                ))}
              </ul>
            ) : (
              <EmptyState
                icon={CalendarDays}
                className="border-none"
                title="No upcoming releases"
                description="Monitor an artist and their announced releases are listed here."
              />
            )}
          </CardContent>
        </Card>
      </div>
    </>
  )
}
