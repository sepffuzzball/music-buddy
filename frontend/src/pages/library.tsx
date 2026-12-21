import * as React from "react"
import { Link, useNavigate, useSearch } from "@tanstack/react-router"
import {
  Check,
  CircleAlert,
  Disc3,
  ExternalLink,
  EyeOff,
  FileSearch,
  ListFilter,
  ListTodo,
  MicVocal,
  RotateCw,
  Trash2,
} from "lucide-react"

import { useCurrentUser } from "@/api"
import { AlbumArt } from "@/components/album-art"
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
import { MetadataReview } from "@/components/metadata-review"
import { MonitorControl } from "@/components/monitor-dialog"
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar"
import type { LibraryArtistSummary } from "@/api"
import type { Album, ReviewItem } from "@/demo"
import {
  errorMessage,
  useDebounced,
  useIgnoreReview,
  useLibraryPages,
  useRecycleReview,
  useArtistPages,
  useResolveReview,
  useReviewActionPending,
  useReviewFile,
} from "@/hooks/use-library"
import { useServerSettings, useWanted } from "@/hooks/use-monitoring"
import { useReviewCounts } from "@/hooks/use-review"
import { initials } from "@/lib/format"
import { libraryContent, parseMbid, policyLabel, yearOf } from "@/lib/library"
import { releaseTypeLabel, wantedStatus } from "@/lib/monitoring"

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
}: {
  albums: Album[]
  filtered: boolean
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
    <ul className={gridClass}>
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

/** Cover (or initials) for an artist row. */
function ArtistAvatar({
  name,
  src,
  className,
}: {
  name: string
  src: string | null
  className?: string
}) {
  return (
    // Decorative: the row's link is named by the artist.
    <Avatar className={className} aria-hidden>
      {src && <AvatarImage src={src} alt="" className="object-cover" />}
      <AvatarFallback className="bg-primary/12 text-xs font-semibold text-primary">
        {initials(name)}
      </AvatarFallback>
    </Avatar>
  )
}

function ArtistRow({ artist }: { artist: LibraryArtistSummary }) {
  const policy = artist.monitored ? policyLabel(artist.policy) : null
  return (
    <li className="flex items-center gap-3 rounded-xl bg-card p-3 ring-1 ring-foreground/10 transition-colors has-[a:hover]:bg-muted/40">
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

/**
 * Library > Artists: paged by name on the server. A sentinel near the end
 * loads the next page as it scrolls into view; "Show more" does the same
 * by keyboard and for anyone without IntersectionObserver.
 */
function ArtistsTab({ q }: { q: string }) {
  const pages = useArtistPages(q)
  const sentinel = React.useRef<HTMLDivElement>(null)
  const list = React.useRef<HTMLUListElement>(null)
  /** Row to focus once a "Show more" page lands (keyboard stays in place). */
  const focusRow = React.useRef<number | null>(null)
  const {
    hasNextPage,
    isFetchingNextPage,
    isFetchNextPageError,
    fetchNextPage,
  } = pages
  const loaded = pages.data?.items.length ?? 0

  React.useEffect(() => {
    const node = sentinel.current
    // Paused after a failed page until the user retries: no retry loop.
    if (
      !node ||
      !hasNextPage ||
      isFetchNextPageError ||
      typeof IntersectionObserver === "undefined"
    )
      return
    // Re-created after every page, so a sentinel still in view asks again;
    // paging stops once a page comes back empty (see nextArtistsOffset).
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((e) => e.isIntersecting) && !isFetchingNextPage) {
          void fetchNextPage()
        }
      },
      { rootMargin: "0px 0px 480px 0px" }
    )
    observer.observe(node)
    return () => observer.disconnect()
  }, [
    hasNextPage,
    isFetchingNextPage,
    isFetchNextPageError,
    fetchNextPage,
    loaded,
  ])

  // After "Show more", focus moves to the first new artist.
  React.useEffect(() => {
    const index = focusRow.current
    if (index === null || loaded <= index) return
    focusRow.current = null
    const links =
      list.current?.querySelectorAll<HTMLAnchorElement>(":scope > li > a") ?? []
    links[index]?.focus()
  }, [loaded])

  const showMore = () => {
    if (isFetchingNextPage) return
    focusRow.current = loaded
    void fetchNextPage()
  }

  if (pages.isPending) return <GridSkeleton />
  if (!pages.data) {
    return (
      <p role="alert" className="text-sm text-destructive">
        Couldn't load artists: {pages.error?.message}
      </p>
    )
  }
  const { items, total } = pages.data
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
        ref={list}
        className="grid gap-2 sm:grid-cols-2 xl:grid-cols-3"
        aria-label="Artists"
      >
        {items.map((artist) => (
          <ArtistRow key={artist.id} artist={artist} />
        ))}
      </ul>
      <div ref={sentinel} aria-hidden />
      <div className="flex flex-col items-center gap-2">
        <p
          className="text-xs text-muted-foreground tabular-nums"
          aria-live="polite"
        >
          Showing {items.length} of {total} {total === 1 ? "artist" : "artists"}
        </p>
        {isFetchNextPageError && (
          <Alert variant="destructive" className="max-w-md">
            <CircleAlert />
            <AlertTitle>Couldn't load more artists</AlertTitle>
            <AlertDescription>
              <p>{errorMessage(pages.error)}</p>
            </AlertDescription>
          </Alert>
        )}
        {hasNextPage && (
          // aria-disabled, not disabled, so focus stays on it while loading.
          <Button
            variant="outline"
            aria-disabled={isFetchingNextPage || undefined}
            onClick={showMore}
          >
            {isFetchingNextPage ? (
              <Spinner data-icon="inline-start" />
            ) : (
              isFetchNextPageError && <RotateCw data-icon="inline-start" />
            )}
            {isFetchNextPageError ? "Retry" : "Show more"}
          </Button>
        )}
      </div>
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

/** "Show more" under a paged tab; albums and review page independently. */
function ShowMore({
  shown,
  total,
  pages,
}: {
  shown: number
  total: number
  pages: ReturnType<typeof useLibraryPages>
}) {
  return (
    <div className="flex flex-col items-center gap-2">
      <p className="text-xs text-muted-foreground tabular-nums">
        Showing {shown} of {total}
      </p>
      <Button
        variant="outline"
        disabled={pages.isFetchingNextPage}
        onClick={() => void pages.fetchNextPage()}
      >
        {pages.isFetchingNextPage && <Spinner data-icon="inline-start" />}
        Show more
      </Button>
    </div>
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
  // Each tab runs only the query it filters: Artists pages artists, Albums
  // and Review filter the library listing. The unfiltered listing still
  // feeds the header and the Review badge everywhere.
  const libraryQ = tab === "albums" || tab === "review" ? q : ""
  const pages = useLibraryPages(libraryQ)
  const artistPages = useArtistPages(q, tab === "artists")
  const content = React.useMemo(() => libraryContent(pages.data), [pages.data])
  const loading = pages.isPending
  const owners = content.artists.filter((a) => a.albums > 0).length
  const filtering =
    tab === "artists"
      ? artistPages.isFetching &&
        !artistPages.isFetchingNextPage &&
        !artistPages.isPending
      : tab !== "wanted" &&
        pages.isFetching &&
        !pages.isFetchingNextPage &&
        !loading
  const admin = useCurrentUser().role === "admin"
  // Members only see import matches; tag and duplicate review is admin only.
  const counts = useReviewCounts(admin)
  const reviewCount =
    content.review.length +
    (counts.data ? counts.data.drift + counts.data.duplicate : 0)

  return (
    <>
      <PageHeader
        title="Library"
        description={
          content.library.length && !libraryQ
            ? `${content.library.length} albums by ${owners} artists, shared by the household.`
            : "Everything in your Plex music library, shared by the household."
        }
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
        <TabsContent value="artists">
          <ArtistsTab q={q} />
        </TabsContent>
        <TabsContent value="albums" className="flex flex-col gap-6">
          <LibraryError error={pages.error} />
          {loading ? (
            <GridSkeleton />
          ) : (
            <AlbumsGrid albums={content.library} filtered={Boolean(libraryQ)} />
          )}
          {pages.hasNextPage && pages.data?.moreAlbums && (
            <ShowMore
              shown={content.all.length}
              total={pages.data.total}
              pages={pages}
            />
          )}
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
                  {content.review.length > 0 && (
                    <Badge variant="secondary" className="tabular-nums">
                      {content.review.length}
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
            {loading ? (
              <GridSkeleton />
            ) : (
              <ReviewList review={content.review} admin={admin} />
            )}
            {pages.hasNextPage && pages.data?.moreReview && (
              <ShowMore
                shown={content.review.length}
                total={pages.data.review_total}
                pages={pages}
              />
            )}
          </section>
        </TabsContent>
      </Tabs>
    </>
  )
}
