import * as React from "react"
import { Link, useNavigate, useSearch } from "@tanstack/react-router"
import {
  Check,
  CircleAlert,
  Disc3,
  ExternalLink,
  EyeOff,
  FileSearch,
  Link2,
  ListFilter,
  ListTodo,
  MicVocal,
  RotateCw,
  Trash2,
} from "lucide-react"

import { useCurrentUser } from "@/api"
import { AlbumArt } from "@/components/album-art"
import { MatchTidalDialog, type MatchTarget } from "@/components/artist-match"
import { useAppUI } from "@/components/app-ui"
import { EmptyState } from "@/components/empty-state"
import {
  ImportLibraryButton,
  LibraryActions,
  QueueDownloadButton,
  SearchTidalButton,
} from "@/components/library-actions"
import { PageHeader } from "@/components/page-header"
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from "@/components/ui/alert-dialog"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  InputGroup,
  InputGroupAddon,
  InputGroupInput,
} from "@/components/ui/input-group"
import { Skeleton } from "@/components/ui/skeleton"
import { Spinner } from "@/components/ui/spinner"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { MetadataReview } from "@/components/metadata-review"
import { MonitorControl } from "@/components/monitor-dialog"
import { Avatar, AvatarFallback } from "@/components/ui/avatar"
import type { LibraryArtistSummary } from "@/api"
import type { Album, ReviewItem } from "@/demo"
import {
  errorMessage,
  useDebounced,
  useIgnoreReview,
  useLibraryPages,
  useRecycleReview,
  useArtists,
  useLibrarySummary,
  useResolveReview,
  useReviewActionPending,
  useReviewFile,
} from "@/hooks/use-library"
import { useServerSettings, useWanted } from "@/hooks/use-monitoring"
import { useReviewCounts } from "@/hooks/use-review"
import { initials } from "@/lib/format"
import { libraryContent, parseMbid, policyLabel, yearOf } from "@/lib/library"
import {
  RELEASE_TYPE_NOUNS,
  releaseTypeLabel,
  wantedStatus,
} from "@/lib/monitoring"
import { cn } from "@/lib/utils"

export const libraryTabs = ["artists", "albums", "wanted", "review"] as const
export type LibraryTab = (typeof libraryTabs)[number]

const gridClass =
  "grid grid-cols-2 gap-x-4 gap-y-6 sm:grid-cols-3 lg:grid-cols-5 2xl:grid-cols-6"

function GridSkeleton() {
  return (
    <ul className={gridClass} aria-hidden>
      {Array.from({ length: 10 }, (_, i) => (
        <li key={i} className="flex flex-col gap-2">
          <Skeleton className="aspect-square rounded-md" />
          <Skeleton className="h-4 w-3/4" />
          <Skeleton className="h-4 w-1/2" />
        </li>
      ))}
    </ul>
  )
}

function AlbumsGrid({
  albums,
  filtered,
  listRef,
}: {
  albums: Album[]
  filtered: boolean
  listRef?: React.Ref<HTMLUListElement>
}) {
  const { openAlbum } = useAppUI()
  if (!albums.length) {
    return filtered ? (
      <EmptyState
        icon={ListFilter}
        title="No matching albums"
        description="Try another title or artist, or search TIDAL for it."
      />
    ) : (
      <EmptyState
        icon={Disc3}
        title="Your library is empty"
        description="Import your Plex music folder, or search TIDAL to download your first album."
      >
        <div className="flex flex-wrap justify-center gap-2">
          <ImportLibraryButton />
          <SearchTidalButton />
        </div>
      </EmptyState>
    )
  }
  return (
    <ul ref={listRef} className={gridClass} aria-label="Albums">
      {albums.map((album) => (
        <li key={album.id}>
          <button
            type="button"
            onClick={() => openAlbum(album.id)}
            className="group flex w-full flex-col gap-2 rounded-lg text-left outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-4 focus-visible:ring-offset-background"
          >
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
                {album.artist}
                {album.year ? ` · ${album.year}` : ""}
              </span>
            </span>
          </button>
        </li>
      ))}
    </ul>
  )
}

/**
 * Cover (or initials) for an artist row. A plain lazy <img> over the
 * initials, not AvatarImage (which preloads every picture at once): it only
 * loads near the viewport and fades in, in a box whose size never changes.
 */
function ArtistAvatar({
  name,
  src,
  className,
}: {
  name: string
  src: string | null
  className?: string
}) {
  const [state, setState] = React.useState<"loading" | "loaded" | "failed">(
    "loading"
  )
  return (
    // Decorative: the row's link is named by the artist.
    <Avatar className={className} aria-hidden>
      <AvatarFallback className="bg-primary/12 text-xs font-semibold text-primary">
        {initials(name)}
      </AvatarFallback>
      {src && state !== "failed" && (
        <img
          src={src}
          alt=""
          loading="lazy"
          decoding="async"
          width={48}
          height={48}
          data-state={state}
          onLoad={() => setState("loaded")}
          onError={() => setState("failed")}
          className="absolute inset-0 size-full rounded-full object-cover opacity-0 transition-opacity duration-200 data-[state=loaded]:opacity-100"
        />
      )}
    </Avatar>
  )
}

function ArtistRow({
  artist,
  onMatch,
}: {
  artist: LibraryArtistSummary
  /** Admins, for artists with no TIDAL link yet. */
  onMatch?: () => void
}) {
  const policy = artist.monitored ? policyLabel(artist.policy) : null
  return (
    // content-visibility skips layout and paint for rows far off screen, so
    // thousands stay cheap; the intrinsic size (48px content + 24px padding,
    // one 72px row) keeps the scrollbar true; "auto" remembers real sizes.
    <li
      data-artist-row={artist.id}
      className="@container/row flex items-center gap-3 rounded-xl bg-card p-3 ring-1 ring-foreground/10 transition-colors [contain-intrinsic-size:auto_48px] [content-visibility:auto] has-[a:hover]:bg-muted/40"
    >
      <Link
        to="/library/artists/$artistId"
        params={{ artistId: String(artist.id) }}
        className="group flex min-w-0 flex-1 items-center gap-3 rounded-lg outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-card"
      >
        <ArtistAvatar
          name={artist.name}
          src={artist.cover}
          className="size-12"
        />
        <span className="min-w-0 flex-1">
          <span className="block truncate text-sm font-medium group-hover:underline group-hover:underline-offset-4">
            {artist.name}
          </span>
          <span className="block truncate text-xs text-muted-foreground">
            {artist.albums} {artist.albums === 1 ? "album" : "albums"}
            {policy ? ` · ${policy}` : ""}
          </span>
        </span>
      </Link>
      {onMatch && (
        // Icon-only until the row has room for the words.
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              size="sm"
              variant="outline"
              aria-label={`Match ${artist.name} on TIDAL`}
              className="@max-[28rem]/row:px-1.5"
              onClick={onMatch}
            >
              <Link2 />
              <span className="hidden @min-[28rem]/row:inline">
                Match on TIDAL
              </span>
            </Button>
          </TooltipTrigger>
          <TooltipContent>Match on TIDAL</TooltipContent>
        </Tooltip>
      )}
      <MonitorControl
        artist={{
          id: artist.id,
          name: artist.name,
          monitored: artist.monitored,
          policy: artist.policy,
          releaseTypes: artist.release_types,
        }}
      />
    </li>
  )
}

/** Library > Artists: every matching artist, in one request. */
function ArtistsTab({ q }: { q: string }) {
  const artists = useArtists(q)
  const admin = useCurrentUser().role === "admin"
  // One dialog for the tab; kept after close so it animates out with content.
  const [match, setMatch] = React.useState<MatchTarget | null>(null)
  const [matchOpen, setMatchOpen] = React.useState(false)

  if (artists.isPending) return <GridSkeleton />
  if (!artists.data) {
    return (
      <Alert variant="destructive" className="max-w-lg">
        <CircleAlert />
        <AlertTitle>Couldn't load artists</AlertTitle>
        <AlertDescription>
          <p>{errorMessage(artists.error)}</p>
          <Button
            variant="outline"
            size="sm"
            className="mt-1"
            aria-disabled={artists.isFetching || undefined}
            onClick={() => !artists.isFetching && void artists.refetch()}
          >
            {artists.isFetching ? (
              <Spinner data-icon="inline-start" />
            ) : (
              <RotateCw data-icon="inline-start" />
            )}
            Retry
          </Button>
        </AlertDescription>
      </Alert>
    )
  }
  const { items } = artists.data
  if (!items.length) {
    return q ? (
      <EmptyState
        icon={ListFilter}
        title="No matching artists"
        description="Try another name, or search TIDAL for them."
      />
    ) : (
      <EmptyState
        icon={MicVocal}
        title="No artists yet"
        description="Artists are grouped from your library after the first import, or added from TIDAL."
      >
        <SearchTidalButton variant="outline" />
      </EmptyState>
    )
  }
  return (
    <div className="flex flex-col gap-4">
      <ul
        className="grid gap-2 sm:grid-cols-2 xl:grid-cols-3"
        aria-label="Artists"
      >
        {items.map((artist) => (
          <ArtistRow
            key={artist.id}
            artist={artist}
            onMatch={
              admin && artist.tidal_id === null
                ? () => {
                    setMatch({ id: artist.id, name: artist.name })
                    setMatchOpen(true)
                  }
                : undefined
            }
          />
        ))}
      </ul>
      {admin && (
        <MatchTidalDialog
          artist={match}
          open={matchOpen}
          onOpenChange={setMatchOpen}
          fallbackFocus={() =>
            match
              ? document.querySelector<HTMLElement>(
                  `[data-artist-row="${match.id}"] a`
                )
              : null
          }
        />
      )}
      <p className="text-xs text-muted-foreground">
        Monitoring an artist adds their missing releases to{" "}
        <Link
          to="/library"
          search={{ tab: "wanted" }}
          className="text-primary underline-offset-4 hover:underline"
        >
          Wanted
        </Link>
        .
      </p>
    </div>
  )
}

/**
 * Scroll-to-load for a paged list: a sentinel near the end fetches the next
 * page as it comes into view. A failed page pauses it until the user
 * retries (no retry loop). After "Show more" or Retry by hand, focus moves
 * to the first new item, so keyboard users carry on where the list grew.
 */
function useScrollPaging({
  hasMore,
  fetching,
  failed,
  fetchNext,
  loaded,
  itemSelector,
}: {
  hasMore: boolean
  fetching: boolean
  failed: boolean
  fetchNext: () => void
  /** Items rendered so far. */
  loaded: number
  /** Focusable items, relative to the list element. */
  itemSelector: string
}) {
  const sentinel = React.useRef<HTMLDivElement>(null)
  const list = React.useRef<HTMLUListElement>(null)
  const focusItem = React.useRef<number | null>(null)

  React.useEffect(() => {
    const node = sentinel.current
    if (
      !node ||
      !hasMore ||
      failed ||
      fetching ||
      typeof IntersectionObserver === "undefined"
    )
      return
    // Re-created after every page, so a sentinel still in view asks again.
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((e) => e.isIntersecting)) fetchNext()
      },
      { rootMargin: "0px 0px 600px 0px" }
    )
    observer.observe(node)
    return () => observer.disconnect()
  }, [hasMore, failed, fetching, fetchNext, loaded])

  React.useEffect(() => {
    const index = focusItem.current
    if (index === null || loaded <= index) return
    focusItem.current = null
    list.current?.querySelectorAll<HTMLElement>(itemSelector)[index]?.focus()
  }, [loaded, itemSelector])

  const showMore = () => {
    if (fetching) return
    focusItem.current = loaded
    fetchNext()
  }
  return { sentinel, list, showMore }
}

/** Under a scroll-loaded list: progress, a page error, Show more or Retry. */
function PagingFooter({
  shown,
  total,
  noun,
  hasMore,
  fetching,
  error,
  onMore,
  sentinel,
}: {
  shown: number
  total: number
  noun: [one: string, many: string]
  hasMore: boolean
  fetching: boolean
  error: Error | null
  onMore: () => void
  sentinel: React.RefObject<HTMLDivElement | null>
}) {
  return (
    <>
      <div ref={sentinel} aria-hidden />
      <div className="flex flex-col items-center gap-2">
        <p
          className="text-xs text-muted-foreground tabular-nums"
          aria-live="polite"
        >
          Showing {shown} of {total} {total === 1 ? noun[0] : noun[1]}
        </p>
        {error && (
          <Alert variant="destructive" className="max-w-md">
            <CircleAlert />
            <AlertTitle>Couldn't load more {noun[1]}</AlertTitle>
            <AlertDescription>
              <p>{errorMessage(error)}</p>
            </AlertDescription>
          </Alert>
        )}
        {hasMore && (
          // aria-disabled, not disabled, so focus stays on it while loading.
          <Button
            variant="outline"
            aria-disabled={fetching || undefined}
            onClick={onMore}
          >
            {fetching ? (
              <Spinner data-icon="inline-start" />
            ) : (
              error && <RotateCw data-icon="inline-start" />
            )}
            {error ? "Retry" : "Show more"}
          </Button>
        )}
      </div>
    </>
  )
}

/** Library > Albums: the library listing, loaded page by page on scroll. */
function AlbumsTab({
  pages,
  albums,
  shown,
  filtered,
}: {
  pages: ReturnType<typeof useLibraryPages>
  albums: Album[]
  /** Listing rows loaded (owned and not), against the server's total. */
  shown: number
  filtered: boolean
}) {
  const hasMore = Boolean(pages.hasNextPage && pages.data?.moreAlbums)
  const { fetchNextPage } = pages
  const fetchNext = React.useCallback(
    () => void fetchNextPage(),
    [fetchNextPage]
  )
  const paging = useScrollPaging({
    hasMore,
    fetching: pages.isFetchingNextPage,
    failed: pages.isFetchNextPageError,
    fetchNext,
    loaded: albums.length,
    itemSelector: ":scope > li > button",
  })
  if (pages.isPending) return <GridSkeleton />
  if (!pages.data) return <LibraryError error={pages.error} />
  return (
    <>
      <AlbumsGrid albums={albums} filtered={filtered} listRef={paging.list} />
      {shown > 0 && (
        <PagingFooter
          shown={shown}
          total={pages.data.total}
          noun={["album", "albums"]}
          hasMore={hasMore}
          fetching={pages.isFetchingNextPage}
          error={pages.isFetchNextPageError ? pages.error : null}
          onMore={paging.showMore}
          sentinel={paging.sentinel}
        />
      )}
    </>
  )
}

function WantedTable({ q }: { q: string }) {
  const wanted = useWanted()
  if (wanted.isPending) return <GridSkeleton />
  if (wanted.isError) {
    return (
      <p role="alert" className="text-sm text-destructive">
        Couldn't load the wanted list: {wanted.error.message}
      </p>
    )
  }
  const { total } = wanted.data
  const needle = q.toLowerCase()
  const items = needle
    ? wanted.data.items.filter((w) =>
        `${w.title} ${w.artist}`.toLowerCase().includes(needle)
      )
    : wanted.data.items
  if (!items.length && needle) {
    return (
      <EmptyState
        icon={ListFilter}
        title="No matching releases"
        description="Try another title or artist."
      />
    )
  }
  if (!items.length) {
    return (
      <EmptyState
        icon={ListTodo}
        title="Nothing wanted"
        description="Monitor an artist and the releases you don't have yet are listed here."
      >
        <SearchTidalButton variant="outline" />
      </EmptyState>
    )
  }
  return (
    <div className="flex flex-col gap-6">
      <div className="overflow-hidden rounded-xl ring-1 ring-foreground/10">
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>Release</TableHead>
              <TableHead className="hidden sm:table-cell">Type</TableHead>
              <TableHead className="hidden sm:table-cell">Year</TableHead>
              <TableHead className="text-right">Status</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {items.map((w) => {
              const status = wantedStatus(w.status, w.tidal_id)
              const year = yearOf(w.date)
              return (
                <TableRow key={w.id}>
                  <TableCell className="whitespace-normal">
                    <div className="flex items-center gap-3">
                      <AlbumArt
                        src={w.cover}
                        alt=""
                        className="hidden size-10 shrink-0 sm:block"
                      />
                      <div className="min-w-0">
                        <p className="font-medium">{w.title}</p>
                        <p className="text-xs text-muted-foreground">
                          {w.artist}
                          <span className="sm:hidden">
                            {" "}
                            · {releaseTypeLabel(w.kind)}
                            {year ? ` · ${year}` : ""}
                          </span>
                        </p>
                      </div>
                    </div>
                  </TableCell>
                  <TableCell className="hidden sm:table-cell">
                    {releaseTypeLabel(w.kind)}
                  </TableCell>
                  <TableCell className="hidden tabular-nums sm:table-cell">
                    {year ?? "–"}
                  </TableCell>
                  <TableCell className="text-right">
                    {status.label === "Missing" && w.tidal_id ? (
                      <QueueDownloadButton
                        tidalId={w.tidal_id}
                        title={w.title}
                        status="wanted"
                      />
                    ) : (
                      <Badge variant={status.tone}>{status.label}</Badge>
                    )}
                  </TableCell>
                </TableRow>
              )
            })}
          </TableBody>
        </Table>
      </div>
      {wanted.hasNextPage && (
        <div className="flex flex-col items-center gap-2">
          <p className="text-xs text-muted-foreground tabular-nums">
            Showing {items.length} of {total}
          </p>
          <Button
            variant="outline"
            disabled={wanted.isFetchingNextPage}
            onClick={() => void wanted.fetchNextPage()}
          >
            {wanted.isFetchingNextPage && <Spinner data-icon="inline-start" />}
            Show more
          </Button>
        </div>
      )}
    </div>
  )
}

/**
 * Confirms moving one review track's file to the recycle folder. The file's
 * path is looked up fresh each time the dialog opens; confirming is only
 * possible once that lookup succeeded, and sends exactly what was shown.
 */
function RecycleReviewDialog({
  item,
  label,
  busy,
}: {
  item: ReviewItem
  label: string
  /** Another import-match action is in flight. */
  busy: boolean
}) {
  const [open, setOpen] = React.useState(false)
  const preview = useReviewFile()
  const recycle = useRecycleReview()
  const settings = useServerSettings(open)
  const recycleDays = settings.data?.recycle_days
  const file = preview.isSuccess ? preview.data : undefined
  const { mutate: lookUp, reset } = preview

  const look = React.useCallback(() => {
    reset()
    lookUp(item.id)
  }, [item.id, lookUp, reset])

  const retention =
    recycleDays === undefined
      ? "for the retention period set in Settings, then it's deleted for good"
      : recycleDays === 0
        ? "and is deleted for good at the next recycle purge"
        : `for ${recycleDays} ${recycleDays === 1 ? "day" : "days"}, then it's deleted for good`

  return (
    <AlertDialog
      open={open}
      onOpenChange={(next) => {
        // Stay open while the move is in flight; it can't be called back.
        if (recycle.isPending) return
        setOpen(next)
        if (next) look()
        else reset()
      }}
    >
      <AlertDialogTrigger asChild>
        <Button
          type="button"
          variant="destructive"
          disabled={busy}
          aria-label={`Move ${label} to recycle`}
        >
          <Trash2 data-icon="inline-start" />
          Move to recycle
        </Button>
      </AlertDialogTrigger>
      <AlertDialogContent className="data-[size=default]:sm:max-w-lg">
        <AlertDialogHeader>
          <AlertDialogTitle>
            Move this file to the recycle folder?
          </AlertDialogTitle>
          <AlertDialogDescription>
            The file below moves to the recycle folder {retention}. Until then
            you can restore it from there. The track leaves the library and this
            list.
          </AlertDialogDescription>
        </AlertDialogHeader>
        <dl className="flex min-w-0 flex-col gap-3 text-sm">
          <div className="flex min-w-0 flex-col gap-0.5">
            <dt className="text-xs text-muted-foreground">Track</dt>
            <dd className="font-medium break-words">
              {label}
              <span className="block text-xs font-normal text-muted-foreground">
                Best guess: {item.album}
              </span>
            </dd>
          </div>
          <div className="flex min-w-0 flex-col gap-1">
            <dt className="text-xs text-muted-foreground">
              File, in the library folder
            </dt>
            <dd aria-live="polite" aria-busy={preview.isPending || undefined}>
              {file ? (
                <code className="block rounded-md bg-muted px-2.5 py-2 font-mono text-xs break-all whitespace-pre-wrap">
                  {file.path}
                </code>
              ) : preview.isError ? (
                <div className="flex flex-col items-start gap-2">
                  <p role="alert" className="text-sm text-destructive">
                    Couldn't find the file: {errorMessage(preview.error)}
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
                <span className="flex items-center gap-2 text-xs text-muted-foreground">
                  <Spinner />
                  Looking up the file…
                </span>
              )}
            </dd>
          </div>
        </dl>
        <AlertDialogFooter>
          <AlertDialogCancel disabled={recycle.isPending}>
            Cancel
          </AlertDialogCancel>
          <Button
            type="button"
            variant="destructive"
            disabled={!file || busy}
            onClick={() => {
              if (!file) return
              recycle.mutate(
                { id: item.id, file, label },
                {
                  onSuccess: () => setOpen(false),
                  // The file may have changed: look again before another go.
                  onError: look,
                }
              )
            }}
          >
            {recycle.isPending && <Spinner data-icon="inline-start" />}
            Move file to recycle
          </Button>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  )
}

function ReviewRow({ item, admin }: { item: ReviewItem; admin: boolean }) {
  const resolve = useResolveReview()
  const ignore = useIgnoreReview()
  const busy = useReviewActionPending()
  const [value, setValue] = React.useState("")
  const [touched, setTouched] = React.useState(false)
  const mbid = parseMbid(value)
  const invalid = touched && value.trim() !== "" && !mbid
  const inputId = `mbid-${item.id}`
  const errorId = `${inputId}-error`
  const ignoreHintId = `${inputId}-ignore-hint`
  const label = `${item.artist} · ${item.title}`
  const lookup = `https://musicbrainz.org/search?type=recording&query=${encodeURIComponent(
    `${item.title} ${item.artist}`
  )}`

  return (
    <li className="flex flex-col gap-3 rounded-xl bg-card p-4 ring-1 ring-foreground/10 lg:flex-row lg:items-center">
      <div className="min-w-0 flex-1">
        <p className="truncate text-sm font-medium">{label}</p>
        <p className="mt-0.5 truncate text-xs text-muted-foreground">
          Best guess: {item.album}
        </p>
      </div>
      <Badge
        variant="warning"
        className="self-start tabular-nums lg:self-center"
      >
        {item.confidence}% match
      </Badge>
      {admin ? (
        <form
          className="flex flex-col gap-1.5 lg:w-[30rem]"
          onSubmit={(e) => {
            e.preventDefault()
            setTouched(true)
            if (mbid && !busy) resolve.mutate({ id: item.id, mbid, label })
          }}
        >
          <label htmlFor={inputId} className="sr-only">
            MusicBrainz ID for {label}
          </label>
          <div className="flex gap-2">
            <InputGroup className="flex-1">
              <InputGroupInput
                id={inputId}
                value={value}
                onChange={(e) => setValue(e.target.value)}
                onBlur={() => setTouched(true)}
                placeholder="MusicBrainz ID or URL"
                aria-invalid={invalid || undefined}
                aria-describedby={invalid ? errorId : undefined}
                className="font-mono text-xs"
                autoComplete="off"
                spellCheck={false}
              />
              <InputGroupAddon align="inline-end">
                <a
                  href={lookup}
                  target="_blank"
                  rel="noreferrer noopener"
                  className="flex items-center rounded-sm text-muted-foreground outline-none hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring"
                  aria-label={`Look up ${label} on MusicBrainz (opens in a new tab)`}
                >
                  <ExternalLink className="size-4" aria-hidden />
                </a>
              </InputGroupAddon>
            </InputGroup>
            <Button
              type="submit"
              size="lg"
              disabled={busy || !mbid}
              aria-label={`Match ${label}`}
            >
              {resolve.isPending ? (
                <Spinner data-icon="inline-start" />
              ) : (
                <Check data-icon="inline-start" />
              )}
              Match
            </Button>
          </div>
          {invalid && (
            <p id={errorId} className="text-xs text-destructive">
              That isn't a MusicBrainz ID. Paste the UUID or the page address.
            </p>
          )}
          <div className="mt-1 flex flex-col gap-2 sm:flex-row sm:items-center">
            <p
              id={ignoreHintId}
              className="text-xs text-muted-foreground sm:mr-auto"
            >
              Ignore keeps the file as it is and stops flagging it, even on a
              re-import.
            </p>
            <div className="flex shrink-0 gap-2">
              <Button
                type="button"
                variant="outline"
                disabled={busy}
                onClick={() => ignore.mutate({ id: item.id, label })}
                aria-label={`Ignore ${label}`}
                aria-describedby={ignoreHintId}
              >
                {ignore.isPending ? (
                  <Spinner data-icon="inline-start" />
                ) : (
                  <EyeOff data-icon="inline-start" />
                )}
                Ignore
              </Button>
              <RecycleReviewDialog item={item} label={label} busy={busy} />
            </div>
          </div>
        </form>
      ) : (
        <p className="text-xs text-muted-foreground lg:w-48 lg:text-right">
          An admin confirms the match.
        </p>
      )}
    </li>
  )
}

function ReviewList({
  review,
  admin,
}: {
  review: ReviewItem[]
  admin: boolean
}) {
  if (!review.length) {
    return (
      <EmptyState
        icon={FileSearch}
        title="Nothing to review"
        description="Files matched with low confidence during import wait here for a quick check."
        className={admin ? "p-6" : undefined}
      />
    )
  }
  return (
    <ul className="flex flex-col gap-2">
      {review.map((item) => (
        <ReviewRow key={item.id} item={item} admin={admin} />
      ))}
    </ul>
  )
}

const count = (n: number, one: string, many = `${one}s`) =>
  `${n.toLocaleString()} ${n === 1 ? one : many}`

const KIND_NAMES = RELEASE_TYPE_NOUNS
const KIND_ORDER = Object.keys(KIND_NAMES)

/** "120 albums · 14 EPs · 3 singles", largest kinds in the usual order. */
function kindBreakdown(byKind: Record<string, number>) {
  return Object.entries(byKind)
    .filter(([, n]) => n > 0)
    .sort(([a], [b]) => {
      const rank = (k: string) =>
        KIND_ORDER.includes(k) ? KIND_ORDER.indexOf(k) : KIND_ORDER.length
      return rank(a) - rank(b) || a.localeCompare(b)
    })
    .map(([kind, n]) => {
      const [one, many] = KIND_NAMES[kind] ?? [
        releaseTypeLabel(kind).toLowerCase(),
        `${releaseTypeLabel(kind).toLowerCase()}s`,
      ]
      return count(n, one, many)
    })
    .join(" · ")
}

function Stat({
  value,
  label,
  tone,
}: {
  value: number
  label: React.ReactNode
  tone?: "destructive"
}) {
  return (
    <div className="flex flex-col-reverse">
      <dt
        className={cn(
          "text-xs text-muted-foreground",
          tone === "destructive" && value > 0 && "text-destructive"
        )}
      >
        {label}
      </dt>
      <dd
        className={cn(
          "text-xl leading-tight font-semibold tabular-nums",
          tone === "destructive" && value > 0 && "text-destructive"
        )}
      >
        {value.toLocaleString()}
      </dd>
    </div>
  )
}

/**
 * Whole-library counts for the open tab, from GET /api/library/summary
 * (never from the pages loaded so far). Hidden on error rather than wrong.
 */
function LibraryOverview({
  tab,
  summary,
}: {
  tab: LibraryTab
  summary: ReturnType<typeof useLibrarySummary>
}) {
  const label = `${tab.charAt(0).toUpperCase()}${tab.slice(1)} overview`
  if (summary.isPending) {
    return (
      <div className="flex gap-6" aria-hidden>
        {Array.from({ length: 3 }, (_, i) => (
          <div key={i} className="flex flex-col gap-1.5">
            <Skeleton className="h-6 w-12" />
            <Skeleton className="h-3 w-20" />
          </div>
        ))}
      </div>
    )
  }
  if (!summary.data) {
    return (
      <p className="text-xs text-muted-foreground">
        Library counts aren't available right now.
      </p>
    )
  }
  const { artists, albums, wanted, upcoming, review } = summary.data
  let stats: React.ReactNode
  let note: React.ReactNode = null
  if (tab === "artists") {
    stats = (
      <>
        <Stat value={artists.total} label="artists" />
        <Stat value={artists.monitored} label="monitored" />
        <Stat value={artists.in_library} label="with albums in your library" />
      </>
    )
  } else if (tab === "albums") {
    stats = (
      <>
        <Stat value={albums.owned} label="albums in your library" />
        <Stat value={albums.tracks} label="tracks" />
        <Stat value={albums.artists} label="artists" />
      </>
    )
    // Only worth a line when there is more than one kind.
    note =
      Object.values(albums.by_kind).filter((n) => n > 0).length > 1
        ? kindBreakdown(albums.by_kind)
        : null
  } else if (tab === "wanted") {
    stats = (
      <>
        <Stat value={wanted.total} label="wanted releases" />
        <Stat value={wanted.artists} label="monitored artists" />
        <Stat value={wanted.queued} label="queued" />
        <Stat value={wanted.downloading} label="downloading" />
        <Stat value={wanted.failed} label="failed" tone="destructive" />
      </>
    )
    note =
      upcoming.total > 0 ? (
        <>
          {count(upcoming.total, "upcoming release")} on the{" "}
          <Link
            to="/calendar"
            className="text-primary underline-offset-4 hover:underline"
          >
            calendar
          </Link>
          .
        </>
      ) : null
  } else {
    stats = <Stat value={review.open} label="tracks to check" />
    note =
      "Tracks matched with low confidence during import; confirm or fix them so tags stay right."
  }
  return (
    <section aria-label={label} className="flex flex-col gap-2">
      <dl className="flex flex-wrap gap-x-8 gap-y-3">{stats}</dl>
      {note && <p className="text-xs text-muted-foreground">{note}</p>}
    </section>
  )
}

/** The library listing failed; shown on the tabs that render it. */
function LibraryError({ error }: { error: Error | null }) {
  if (!error) return null
  return (
    <p role="alert" className="text-sm text-destructive">
      Couldn't load the library: {error.message}
    </p>
  )
}

export function LibraryPage() {
  const search = useSearch({ from: "/library" })
  const navigate = useNavigate({ from: "/library" })
  const tab = search.tab ?? "artists"
  const [filter, setFilter] = React.useState("")
  const q = useDebounced(filter.trim())
  const summary = useLibrarySummary()
  // Each tab runs only what it shows: Artists asks for every matching
  // artist; Albums and Review page the (filtered) library listing.
  const listingTab = tab === "albums" || tab === "review"
  const pages = useLibraryPages(q, listingTab)
  const artists = useArtists(q, tab === "artists")
  const content = React.useMemo(() => libraryContent(pages.data), [pages.data])
  const filtering =
    tab === "artists"
      ? artists.isFetching && !artists.isPending
      : listingTab &&
        pages.isFetching &&
        !pages.isFetchingNextPage &&
        !pages.isPending
  const admin = useCurrentUser().role === "admin"
  // Members only see import matches; tag and duplicate review is admin only.
  const counts = useReviewCounts(admin)
  const reviewCount =
    (summary.data?.review.open ?? 0) +
    (counts.data ? counts.data.drift + counts.data.duplicate : 0)

  return (
    <>
      <PageHeader
        title="Library"
        description="Your Plex music library, shared by the household."
      >
        <LibraryActions />
      </PageHeader>
      <Tabs
        value={tab}
        onValueChange={(value) =>
          void navigate({ search: { tab: value as LibraryTab } })
        }
        className="gap-5"
      >
        <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <TabsList>
            <TabsTrigger value="artists">Artists</TabsTrigger>
            <TabsTrigger value="albums">Albums</TabsTrigger>
            <TabsTrigger value="wanted">Wanted</TabsTrigger>
            <TabsTrigger value="review">
              Review
              {reviewCount > 0 && (
                <Badge
                  variant="warning"
                  className="h-4 min-w-4 px-1 text-[0.65rem] tabular-nums"
                >
                  {reviewCount}
                  <span className="sr-only"> to review</span>
                </Badge>
              )}
            </TabsTrigger>
          </TabsList>
          <InputGroup className="sm:w-64">
            <InputGroupAddon>
              <ListFilter aria-hidden />
            </InputGroupAddon>
            <InputGroupInput
              type="search"
              value={filter}
              onChange={(e) => setFilter(e.target.value)}
              placeholder="Filter library"
              aria-label="Filter library"
            />
            {filtering && (
              <InputGroupAddon align="inline-end">
                <Spinner />
              </InputGroupAddon>
            )}
          </InputGroup>
        </div>
        <LibraryOverview tab={tab} summary={summary} />
        <TabsContent value="artists">
          <ArtistsTab q={q} />
        </TabsContent>
        <TabsContent value="albums" className="flex flex-col gap-6">
          <AlbumsTab
            pages={pages}
            albums={content.library}
            shown={content.all.length}
            filtered={Boolean(q)}
          />
        </TabsContent>
        <TabsContent value="wanted">
          <WantedTable q={q} />
        </TabsContent>
        <TabsContent value="review" className="flex flex-col gap-10">
          <LibraryError error={pages.error} />
          {admin && <MetadataReview />}
          <section
            aria-labelledby={admin ? "review-imports" : undefined}
            aria-label={admin ? undefined : "Import matches"}
            className="flex flex-col gap-4"
          >
            {admin && (
              <div className="flex flex-col gap-0.5">
                <div className="flex items-center gap-2">
                  <h2 id="review-imports" className="text-base font-semibold">
                    Import matches
                  </h2>
                  {(summary.data?.review.open ?? 0) > 0 && (
                    <Badge variant="secondary" className="tabular-nums">
                      {summary.data!.review.open}
                      <span className="sr-only"> open</span>
                    </Badge>
                  )}
                </div>
                <p className="text-sm text-muted-foreground">
                  Files matched with low confidence during import. Paste the
                  right MusicBrainz ID to match them, ignore them, or move the
                  file to the recycle folder.
                </p>
              </div>
            )}
            {pages.isPending ? (
              <GridSkeleton />
            ) : (
              <ReviewList review={content.review} admin={admin} />
            )}
            {pages.hasNextPage && pages.data?.moreReview && (
              <div className="flex flex-col items-center gap-2">
                <p className="text-xs text-muted-foreground tabular-nums">
                  Showing {content.review.length} of {pages.data.review_total}
                </p>
                <Button
                  variant="outline"
                  disabled={pages.isFetchingNextPage}
                  onClick={() => void pages.fetchNextPage()}
                >
                  {pages.isFetchingNextPage && (
                    <Spinner data-icon="inline-start" />
                  )}
                  Show more
                </Button>
              </div>
            )}
          </section>
        </TabsContent>
      </Tabs>
    </>
  )
}
