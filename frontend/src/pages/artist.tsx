import * as React from "react"
import { Link, useParams } from "@tanstack/react-router"
import {
  ArrowLeft,
  CircleAlert,
  ExternalLink,
  Link2,
  MicVocal,
  RotateCw,
} from "lucide-react"

import {
  ApiError,
  useCurrentUser,
  type ArtistDetail,
  type ArtistTidal,
  type ArtistUpcoming,
  type LibraryAlbum,
} from "@/api"
import { AlbumArt } from "@/components/album-art"
import { MatchTidalDialog } from "@/components/artist-match"
import { ArtistResync } from "@/components/artist-resync"
import { useAppUI } from "@/components/app-ui"
import {
  CatalogAlbumRow,
  QueueDownloadButton,
  SearchTidalButton,
} from "@/components/library-actions"
import { MonitorControl } from "@/components/monitor-dialog"
import { PageHeader } from "@/components/page-header"
import { Section } from "@/components/section"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Empty,
  EmptyContent,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty"
import { Skeleton } from "@/components/ui/skeleton"
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group"
import {
  errorMessage,
  useArtistAlbums,
  useArtistDetail,
  useArtistTidal,
} from "@/hooks/use-library"
import { formatDate, formatDuration, initials, relativeDay } from "@/lib/format"
import { albumFromLibrary, policyLabel, yearOf } from "@/lib/library"
import { humanize, releaseTypeLabel, wantedStatus } from "@/lib/monitoring"
import { cn } from "@/lib/utils"

const gridClass =
  "grid grid-cols-2 gap-x-4 gap-y-6 sm:grid-cols-3 lg:grid-cols-5 2xl:grid-cols-6"

const plural = (n: number, one: string, many = `${one}s`) =>
  `${n} ${n === 1 ? one : many}`

/** "2026-12-24" as a local calendar day (no UTC shift). */
function localDay(iso: string) {
  const [y, m, d] = iso.split("-").map(Number)
  return y && m && d ? new Date(y, m - 1, d) : null
}

function BackLink() {
  return (
    <Button variant="ghost" size="sm" asChild className="-ml-2.5 self-start">
      <Link to="/library" search={{ tab: "artists" }}>
        <ArrowLeft data-icon="inline-start" />
        All artists
      </Link>
    </Button>
  )
}

/** What the TIDAL extras query came to, for the page to lay out. */
type TidalState =
  | { kind: "loading" }
  | { kind: "ready"; data: ArtistTidal }
  /** No TIDAL match for this artist. */
  | { kind: "unmatched" }
  /** The shared download account isn't linked (400). */
  | { kind: "off" }
  | { kind: "error"; message: string; retry: () => void; retrying: boolean }

function useTidalState(id: number, tidalId: string | null): TidalState {
  const tidal = useArtistTidal(id, tidalId !== null)
  if (tidalId === null) return { kind: "unmatched" }
  if (tidal.isPending) return { kind: "loading" }
  if (tidal.isError) {
    if (tidal.error instanceof ApiError && tidal.error.status === 400) {
      return { kind: "off" }
    }
    return {
      kind: "error",
      message: errorMessage(tidal.error),
      retry: () => void tidal.refetch(),
      retrying: tidal.isFetching,
    }
  }
  if (!tidal.data.linked) return { kind: "unmatched" }
  return { kind: "ready", data: tidal.data }
}

function ArtistPhoto({
  name,
  src,
  className,
}: {
  name: string
  src: string | null
  className?: string
}) {
  return (
    <Avatar className={cn("shadow-lg", className)}>
      {src && <AvatarImage src={src} alt={`${name}`} />}
      <AvatarFallback className="bg-primary/12 text-3xl font-semibold text-primary">
        {initials(name)}
      </AvatarFallback>
    </Avatar>
  )
}

/** A long bio starts clamped, with a toggle to read the rest. */
function Bio({ text }: { text: string }) {
  const [open, setOpen] = React.useState(false)
  const id = React.useId()
  const long = text.length > 280
  return (
    <div className="flex flex-col items-start gap-1.5">
      <p
        id={id}
        className={cn(
          "max-w-prose text-sm leading-relaxed text-foreground/85",
          long && !open && "line-clamp-4"
        )}
      >
        {text}
      </p>
      {long && (
        <Button
          variant="link"
          size="sm"
          className="h-auto px-0"
          aria-expanded={open}
          aria-controls={id}
          onClick={() => setOpen((o) => !o)}
        >
          {open ? "Show less" : "Read more"}
        </Button>
      )}
    </div>
  )
}

function Hero({ detail, tidal }: { detail: ArtistDetail; tidal: TidalState }) {
  const { artist } = detail
  const image = tidal.kind === "ready" ? tidal.data.image : null
  const bio = tidal.kind === "ready" ? tidal.data.bio : null
  const policy = policyLabel(artist.policy)
  return (
    <section
      aria-labelledby="artist-about"
      className="flex flex-col gap-5 sm:flex-row sm:items-start sm:gap-7"
    >
      <ArtistPhoto
        name={artist.name}
        src={image ?? artist.cover}
        className="size-28 sm:size-36"
      />
      <div className="flex min-w-0 flex-1 flex-col gap-3">
        <h2 id="artist-about" className="sr-only">
          About {artist.name}
        </h2>
        <div className="flex flex-wrap items-center gap-1.5">
          <Badge variant={artist.monitored ? "soft" : "secondary"}>
            {artist.monitored ? "Monitored" : "Not monitored"}
          </Badge>
          {artist.monitored && policy && (
            <Badge variant="outline">{policy}</Badge>
          )}
          {artist.monitored &&
            artist.release_types.map((t) => (
              <Badge key={t} variant="outline">
                {releaseTypeLabel(t)}
              </Badge>
            ))}
        </div>
        {tidal.kind === "loading" ? (
          <div className="flex max-w-prose flex-col gap-2" aria-hidden>
            <Skeleton className="h-4 w-full" />
            <Skeleton className="h-4 w-11/12" />
            <Skeleton className="h-4 w-2/3" />
          </div>
        ) : bio ? (
          <Bio text={bio} />
        ) : null}
      </div>
    </section>
  )
}

/** Where TIDAL sections would be, when they can't be shown. */
function TidalNotice({
  name,
  tidal,
  onMatch,
}: {
  name: string
  tidal: TidalState
  /** Admins match the artist explicitly; members only search. */
  onMatch?: () => void
}) {
  const admin = useCurrentUser().role === "admin"
  if (tidal.kind === "unmatched") {
    return (
      <div className="flex flex-col items-start gap-3 rounded-xl bg-muted/50 p-4 sm:flex-row sm:items-center">
        <p className="flex-1 text-sm text-muted-foreground">
          {name} isn't matched to a TIDAL artist yet, so there's no photo,
          popular tracks or discography here.
          {!onMatch && " An admin can match them to the right TIDAL artist."}
        </p>
        {onMatch ? (
          <Button variant="outline" size="sm" onClick={onMatch}>
            <Link2 data-icon="inline-start" />
            Match on TIDAL
          </Button>
        ) : (
          <SearchTidalButton variant="outline" size="sm" initialQuery={name}>
            Find on TIDAL
          </SearchTidalButton>
        )}
      </div>
    )
  }
  if (tidal.kind === "off") {
    return admin ? (
      <p className="text-sm text-muted-foreground">
        Link the shared TIDAL download account in{" "}
        <Link
          to="/settings"
          className="text-primary underline-offset-4 hover:underline"
        >
          Settings
        </Link>{" "}
        to see this artist's photo, popular tracks and discography.
      </p>
    ) : null
  }
  if (tidal.kind === "error") {
    return (
      <RetryAlert
        title="Couldn't load TIDAL details"
        message={tidal.message}
        onRetry={tidal.retry}
        retrying={tidal.retrying}
      />
    )
  }
  return null
}

function RetryAlert({
  title,
  message,
  onRetry,
  retrying,
}: {
  title: string
  message: string
  onRetry: () => void
  retrying: boolean
}) {
  return (
    <Alert>
      <CircleAlert />
      <AlertTitle>{title}</AlertTitle>
      <AlertDescription>
        <p>{message}</p>
        <Button
          variant="outline"
          size="sm"
          className="mt-1"
          disabled={retrying}
          onClick={onRetry}
        >
          <RotateCw data-icon="inline-start" />
          Try again
        </Button>
      </AlertDescription>
    </Alert>
  )
}

function PopularTracks({ data }: { data: ArtistTidal }) {
  if (!data.top_tracks.length) return null
  return (
    <Section title="Popular on TIDAL">
      <ol className="grid gap-x-8 lg:grid-cols-2">
        {data.top_tracks.slice(0, 10).map((track, i) => (
          <li
            key={track.id}
            className="flex items-center gap-3 border-b py-2.5"
          >
            <span className="w-5 shrink-0 text-right text-sm text-muted-foreground tabular-nums">
              {i + 1}
            </span>
            <div className="min-w-0 flex-1">
              <a
                href={track.url}
                target="_blank"
                rel="noreferrer noopener"
                className="block truncate rounded-sm text-sm font-medium outline-none hover:underline hover:underline-offset-4 focus-visible:ring-2 focus-visible:ring-ring"
              >
                {track.title}
                <span className="sr-only"> (opens TIDAL in a new tab)</span>
              </a>
              {track.album && (
                <p className="truncate text-xs text-muted-foreground">
                  {track.album}
                </p>
              )}
            </div>
            {track.duration !== null && (
              <span className="shrink-0 text-xs text-muted-foreground tabular-nums">
                {formatDuration(track.duration)}
              </span>
            )}
            <ExternalLink
              className="size-3.5 shrink-0 text-muted-foreground"
              aria-hidden
            />
          </li>
        ))}
      </ol>
    </Section>
  )
}

function ReleaseLine({
  cover,
  title,
  detail,
  children,
}: {
  cover: string | null
  title: string
  detail: string
  children: React.ReactNode
}) {
  return (
    <li className="flex items-center gap-3 py-2.5">
      <AlbumArt src={cover} alt="" className="size-11 shrink-0" />
      <div className="min-w-0 flex-1">
        <p className="truncate text-sm font-medium">{title}</p>
        <p className="truncate text-xs text-muted-foreground">{detail}</p>
      </div>
      <div className="flex shrink-0 items-center gap-2">{children}</div>
    </li>
  )
}

const upcomingTone = (status: string) =>
  status === "available" || status === "queued"
    ? ("soft" as const)
    : status === "not_on_tidal"
      ? ("warning" as const)
      : ("secondary" as const)

function Upcoming({ items }: { items: ArtistUpcoming[] }) {
  if (!items.length) return null
  return (
    <Section title="Upcoming releases">
      <ul className="flex flex-col divide-y">
        {items.map((r) => {
          const day = r.release_date ? localDay(r.release_date) : null
          const when = day
            ? `${formatDate(day, { month: "short", day: "numeric", year: "numeric" })} (${relativeDay(day)})`
            : "Date to be announced"
          return (
            <ReleaseLine
              key={r.id}
              cover={r.cover}
              title={r.title}
              detail={`${releaseTypeLabel(r.kind)} · ${when}`}
            >
              <Badge variant={upcomingTone(r.status)}>
                {humanize(r.status)}
              </Badge>
            </ReleaseLine>
          )
        })}
      </ul>
    </Section>
  )
}

function Missing({ albums }: { albums: LibraryAlbum[] }) {
  if (!albums.length) return null
  return (
    <Section
      title="Missing from library"
      description="Releases you want that aren't in the library yet."
    >
      <ul className="flex flex-col divide-y">
        {albums.map((a) => {
          const year = yearOf(a.date)
          const failed = a.status.toLowerCase() === "failed"
          const status = wantedStatus(a.status, a.tidal_id)
          const canDownload =
            a.tidal_id !== null && (failed || status.label === "Missing")
          return (
            <ReleaseLine
              key={a.id}
              cover={a.cover}
              title={a.title}
              detail={`${releaseTypeLabel(a.kind)}${year ? ` · ${year}` : ""}`}
            >
              {failed ? (
                <Badge variant="destructive">Download failed</Badge>
              ) : (
                <Badge variant={status.tone}>{status.label}</Badge>
              )}
              {canDownload && (
                <QueueDownloadButton
                  tidalId={a.tidal_id!}
                  title={a.title}
                  status="wanted"
                />
              )}
            </ReleaseLine>
          )
        })}
      </ul>
    </Section>
  )
}

function Owned({ albums }: { albums: LibraryAlbum[] }) {
  const { openAlbum } = useAppUI()
  if (!albums.length) {
    return (
      <Section title="In your library">
        <p className="text-sm text-muted-foreground">
          None of their albums are in the library yet.
        </p>
      </Section>
    )
  }
  return (
    <Section
      title="In your library"
      description={plural(albums.length, "album")}
    >
      <ul className={gridClass}>
        {albums.map((row) => {
          const album = albumFromLibrary(row)
          const body = (
            <>
              <AlbumArt
                src={album.art}
                alt={`${album.title} cover`}
                className="transition duration-300 group-hover:-translate-y-1 group-hover:shadow-lg"
              />
              <span className="min-w-0">
                <span className="block truncate text-sm font-medium">
                  {album.title}
                </span>
                <span className="block truncate text-sm text-muted-foreground">
                  {releaseTypeLabel(row.kind)}
                  {album.year ? ` · ${album.year}` : ""}
                </span>
              </span>
            </>
          )
          return (
            <li key={row.id}>
              {/* Passed along, so albums outside the library snapshot open. */}
              <button
                type="button"
                onClick={() => openAlbum(album.id, album)}
                className="group flex w-full flex-col gap-2 rounded-lg text-left outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-4 focus-visible:ring-offset-background"
              >
                {body}
              </button>
            </li>
          )
        })}
      </ul>
    </Section>
  )
}

const KIND_ORDER = ["album", "ep", "single", "live", "compilation", "remix"]
const kindRank = (kind: string) => {
  const i = KIND_ORDER.indexOf(kind)
  return i === -1 ? KIND_ORDER.length : i
}

/**
 * The TIDAL discography, loaded only once its section nears the viewport
 * (or on "Show discography"), so opening an artist costs one TIDAL call.
 */
function Discography({
  ready,
  ...props
}: {
  tidalId: string
  detail: ArtistDetail
  /** False while sections above still load and the layout can jump. */
  ready: boolean
}) {
  const [active, setActive] = React.useState(false)
  const region = React.useRef<HTMLDivElement>(null)

  React.useEffect(() => {
    const node = region.current
    if (
      active ||
      !ready ||
      !node ||
      typeof IntersectionObserver === "undefined"
    )
      return
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((e) => e.isIntersecting)) setActive(true)
      },
      { rootMargin: "0px 0px 400px 0px" }
    )
    observer.observe(node)
    return () => observer.disconnect()
  }, [active, ready])

  return (
    // Kept across the swap, so focus from the button lands here, not lost.
    <div ref={region} tabIndex={-1} className="outline-none">
      {active ? (
        <DiscographyList {...props} />
      ) : (
        <Section title="Discography on TIDAL">
          <div className="flex flex-col items-start gap-2">
            <p className="text-sm text-muted-foreground">
              Every release TIDAL has for this artist, with what's already in
              your library marked.
            </p>
            <Button
              variant="outline"
              size="sm"
              onClick={() => {
                setActive(true)
                region.current?.focus()
              }}
            >
              Show discography
            </Button>
          </div>
        </Section>
      )}
    </div>
  )
}

function DiscographyList({
  tidalId,
  detail,
}: {
  tidalId: string
  detail: ArtistDetail
}) {
  const albums = useArtistAlbums(tidalId)
  const [kind, setKind] = React.useState("all")
  const statusOf = React.useMemo(() => {
    const map = new Map<string, string>()
    for (const a of [...detail.owned, ...detail.missing]) {
      if (a.tidal_id) map.set(a.tidal_id, a.status)
    }
    return map
  }, [detail])

  if (albums.isPending) {
    return (
      <Section title="Discography on TIDAL">
        <div className="flex flex-col gap-3" aria-hidden>
          {Array.from({ length: 4 }, (_, i) => (
            <div key={i} className="flex items-center gap-3">
              <Skeleton className="size-11 rounded-md" />
              <div className="flex flex-1 flex-col gap-1.5">
                <Skeleton className="h-4 w-1/3" />
                <Skeleton className="h-3 w-1/5" />
              </div>
            </div>
          ))}
        </div>
      </Section>
    )
  }
  if (albums.isError) {
    // Not linked (400/409) is explained once, above; stay quiet here.
    if (
      albums.error instanceof ApiError &&
      [400, 409].includes(albums.error.status)
    ) {
      return null
    }
    return (
      <Section title="Discography on TIDAL">
        <RetryAlert
          title="Couldn't load the discography"
          message={errorMessage(albums.error)}
          onRetry={() => void albums.refetch()}
          retrying={albums.isFetching}
        />
      </Section>
    )
  }

  const kinds = [...new Set(albums.data.map((a) => a.kind.toLowerCase()))].sort(
    (a, b) => kindRank(a) - kindRank(b)
  )
  const active = kinds.includes(kind) ? kind : "all"
  const shown = albums.data
    .filter((a) => active === "all" || a.kind.toLowerCase() === active)
    .sort((a, b) => (b.date ?? "").localeCompare(a.date ?? ""))
  const ownedCount = albums.data.filter((a) => {
    const s = statusOf.get(a.id)
    return s !== undefined && !["wanted", "missing", "failed"].includes(s)
  }).length

  return (
    <Section
      title="Discography on TIDAL"
      description={
        albums.data.length
          ? `${plural(albums.data.length, "release")} · ${ownedCount} in your library or on the way`
          : undefined
      }
    >
      {albums.data.length === 0 ? (
        <p className="text-sm text-muted-foreground">
          TIDAL lists no releases for this artist.
        </p>
      ) : (
        <div className="flex flex-col gap-3">
          {kinds.length > 1 && (
            <ToggleGroup
              type="single"
              variant="outline"
              size="sm"
              value={active}
              onValueChange={(v) => v && setKind(v)}
              aria-label="Release type"
              className="flex-wrap"
            >
              <ToggleGroupItem value="all">All</ToggleGroupItem>
              {kinds.map((k) => (
                <ToggleGroupItem key={k} value={k}>
                  {releaseTypeLabel(k)}
                </ToggleGroupItem>
              ))}
            </ToggleGroup>
          )}
          <ul className="flex flex-col divide-y">
            {shown.map((album) => (
              <CatalogAlbumRow
                key={album.id}
                album={album}
                status={statusOf.get(album.id)}
              />
            ))}
          </ul>
        </div>
      )}
    </Section>
  )
}

function ArtistNotFound() {
  return (
    <>
      <div className="flex flex-col gap-2">
        <BackLink />
        <PageHeader title="Artist not found" />
      </div>
      <Empty className="border border-dashed">
        <EmptyHeader>
          <EmptyMedia variant="icon">
            <MicVocal />
          </EmptyMedia>
          <EmptyTitle>This artist isn't in the library</EmptyTitle>
          <EmptyDescription>
            They may have been removed, or the link is old.
          </EmptyDescription>
        </EmptyHeader>
        <EmptyContent>
          <Button asChild>
            <Link to="/library" search={{ tab: "artists" }}>
              Browse artists
            </Link>
          </Button>
        </EmptyContent>
      </Empty>
    </>
  )
}

function ArtistLoaded({ detail }: { detail: ArtistDetail }) {
  const { artist } = detail
  const tidal = useTidalState(artist.id, artist.tidal_id)
  const tidalUrl = tidal.kind === "ready" ? tidal.data.tidal_url : null
  const admin = useCurrentUser().role === "admin"
  const [matchOpen, setMatchOpen] = React.useState(false)
  const target = {
    id: artist.id,
    name: artist.name,
    monitored: artist.monitored,
    policy: artist.policy,
    releaseTypes: artist.release_types,
  }
  const stats = [
    plural(artist.albums, "album") + " in your library",
    detail.missing.length ? `${detail.missing.length} missing` : null,
    detail.upcoming.length ? `${detail.upcoming.length} upcoming` : null,
  ]
    .filter(Boolean)
    .join(" · ")
  // TIDAL sections stay away when TIDAL can't be asked.
  const showTidal =
    artist.tidal_id !== null &&
    tidal.kind !== "off" &&
    tidal.kind !== "unmatched"

  return (
    <>
      <div className="flex flex-col gap-2">
        <BackLink />
        <PageHeader title={artist.name} description={stats}>
          <div className="flex flex-wrap items-center gap-2">
            <MonitorControl artist={target} />
            {tidalUrl && (
              <Button variant="outline" size="sm" asChild>
                <a href={tidalUrl} target="_blank" rel="noreferrer noopener">
                  Open in TIDAL
                  <ExternalLink data-icon="inline-end" />
                  <span className="sr-only"> (opens in a new tab)</span>
                </a>
              </Button>
            )}
            {/* Re-sync needs a TIDAL artist; until one's linked, match it. */}
            {admin && artist.tidal_id !== null && (
              <ArtistResync artist={target} />
            )}
          </div>
        </PageHeader>
      </div>
      <Hero detail={detail} tidal={tidal} />
      <TidalNotice
        name={artist.name}
        tidal={tidal}
        onMatch={admin ? () => setMatchOpen(true) : undefined}
      />
      {tidal.kind === "ready" && <PopularTracks data={tidal.data} />}
      <Upcoming items={detail.upcoming} />
      <Missing albums={detail.missing} />
      <Owned albums={detail.owned} />
      {showTidal && (
        <Discography
          tidalId={artist.tidal_id!}
          detail={detail}
          ready={tidal.kind !== "loading"}
        />
      )}
      {admin && (
        <MatchTidalDialog
          artist={{ id: artist.id, name: artist.name }}
          open={matchOpen}
          onOpenChange={setMatchOpen}
        />
      )}
    </>
  )
}

export function ArtistPage() {
  const { artistId } = useParams({ from: "/library/artists/$artistId" })
  const id = /^\d+$/.test(artistId) ? Number(artistId) : null
  const detail = useArtistDetail(id)

  if (id === null) return <ArtistNotFound />
  if (detail.isPending) {
    return (
      <>
        <div className="flex flex-col gap-2">
          <BackLink />
          <PageHeader title="Artist" />
        </div>
        <div className="flex items-center gap-6" aria-hidden>
          <Skeleton className="size-28 rounded-full sm:size-36" />
          <div className="flex flex-1 flex-col gap-2">
            <Skeleton className="h-5 w-40" />
            <Skeleton className="h-4 w-2/3" />
            <Skeleton className="h-4 w-1/2" />
          </div>
        </div>
      </>
    )
  }
  if (detail.isError) {
    if (detail.error instanceof ApiError && detail.error.status === 404) {
      return <ArtistNotFound />
    }
    return (
      <>
        <div className="flex flex-col gap-2">
          <BackLink />
          <PageHeader title="Artist" />
        </div>
        <RetryAlert
          title="Couldn't load this artist"
          message={errorMessage(detail.error)}
          onRetry={() => void detail.refetch()}
          retrying={detail.isFetching}
        />
      </>
    )
  }
  return <ArtistLoaded key={detail.data.artist.id} detail={detail.data} />
}
