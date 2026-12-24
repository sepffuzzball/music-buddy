import * as React from "react"
import { Link } from "@tanstack/react-router"
import {
  ArrowLeft,
  Check,
  ChevronRight,
  Download,
  FolderInput,
  Plus,
  Search,
  TriangleAlert,
} from "lucide-react"

import {
  ApiError,
  useCurrentUser,
  type CatalogAlbum,
  type CatalogArtist,
  type MonitorPolicy,
  type ReleaseType,
} from "@/api"
import { AlbumArt } from "@/components/album-art"
import { MonitorFields } from "@/components/monitor-dialog"
import { Avatar, AvatarFallback } from "@/components/ui/avatar"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import {
  InputGroup,
  InputGroupAddon,
  InputGroupInput,
} from "@/components/ui/input-group"
import { ScrollArea } from "@/components/ui/scroll-area"
import { Spinner } from "@/components/ui/spinner"
import {
  errorMessage,
  useAddArtist,
  useArtistAlbums,
  useCatalogSearch,
  useDebounced,
  useImportLibrary,
  useJobs,
  useLibrarySnapshot,
  useQueueDownload,
  useTidalStatus,
} from "@/hooks/use-library"
import { initials } from "@/lib/format"
import { inLibrary, yearOf } from "@/lib/library"
import { DEFAULT_RELEASE_TYPES } from "@/lib/monitoring"

/** Where each TIDAL id already sits in the library, for result badges. */
function useLibraryIndex() {
  const { data } = useLibrarySnapshot()
  return React.useMemo(() => {
    const albums = new Map<string, string>()
    const artists = new Map<string, boolean>()
    for (const a of data?.albums ?? []) {
      if (a.tidal_id) albums.set(a.tidal_id, a.status)
    }
    for (const a of data?.artists ?? []) {
      if (a.tidal_id) artists.set(a.tidal_id, a.monitored)
    }
    return { albums, artists }
  }, [data])
}

/** Queue one album; shows where it already is instead when it can't be. */
export function QueueDownloadButton({
  tidalId,
  title,
  status,
  size = "sm",
  variant = "outline",
}: {
  tidalId: string
  title: string
  status?: string
  size?: "sm" | "default"
  variant?: "outline" | "default"
}) {
  const queue = useQueueDownload()
  const { data: jobs } = useJobs()
  const lower = status?.toLowerCase()
  if (lower === "queued" || lower === "downloading") {
    return (
      <Badge variant="soft">
        {lower === "queued" ? "Queued" : "Downloading"}
      </Badge>
    )
  }
  if (lower && inLibrary({ status: lower })) {
    return (
      <Badge variant="secondary">
        <Check data-icon="inline-start" />
        In library
      </Badge>
    )
  }
  const off = jobs ? !jobs.downloads_enabled : false
  return (
    <Button
      size={size}
      variant={variant}
      disabled={queue.isPending || off}
      title={
        off ? "An admin needs to link the shared download account" : undefined
      }
      aria-label={`Download ${title}`}
      onClick={() => queue.mutate({ tidalId, title })}
    >
      {queue.isPending ? (
        <Spinner data-icon="inline-start" />
      ) : (
        <Download data-icon="inline-start" />
      )}
      Download
    </Button>
  )
}

/** A TIDAL artist to add, as the catalog names it. */
export interface AddArtistTarget {
  tidalId: string
  name: string
}

/**
 * Add a TIDAL artist with a policy and release types chosen up front. Members
 * may get "waiting for approval" (toasted by useAddArtist); a 409, e.g. a name
 * several library artists share, shows here.
 */
export function AddArtistDialog({
  artist,
  open,
  onOpenChange,
}: {
  artist: AddArtistTarget | null
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  return (
    <Dialog open={open && artist !== null} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[92svh] overflow-y-auto sm:max-w-lg">
        {artist && (
          // Keyed so each artist starts from the defaults.
          <AddArtistForm
            key={artist.tidalId}
            artist={artist}
            onDone={() => onOpenChange(false)}
          />
        )}
      </DialogContent>
    </Dialog>
  )
}

function AddArtistForm({
  artist,
  onDone,
}: {
  artist: AddArtistTarget
  onDone: () => void
}) {
  const add = useAddArtist({ inlineConflicts: true })
  const [policy, setPolicy] = React.useState<MonitorPolicy>("all")
  const [types, setTypes] = React.useState<ReleaseType[]>(DEFAULT_RELEASE_TYPES)
  const noTypes = types.length === 0
  const slug = `add-artist-${artist.tidalId}`
  const conflict =
    add.error instanceof ApiError && add.error.status === 409
      ? add.error.message
      : null

  return (
    <>
      <DialogHeader>
        <DialogTitle>Add {artist.name}</DialogTitle>
        <DialogDescription>
          Monitor this TIDAL artist. Missing releases that match go to Wanted
          and download as soon as TIDAL has them.
        </DialogDescription>
      </DialogHeader>
      <form
        id={slug}
        className="flex flex-col gap-6"
        onSubmit={(e) => {
          e.preventDefault()
          if (noTypes || add.isPending) return
          add.mutate(
            {
              tidalId: artist.tidalId,
              name: artist.name,
              policy,
              releaseTypes: types,
            },
            { onSuccess: onDone }
          )
        }}
      >
        <MonitorFields
          slug={slug}
          policy={policy}
          onPolicyChange={setPolicy}
          types={types}
          onTypesChange={setTypes}
        />
        {conflict && (
          <Alert variant="destructive">
            <TriangleAlert />
            <AlertTitle>Couldn't add {artist.name}</AlertTitle>
            <AlertDescription>
              <p>{conflict}</p>
            </AlertDescription>
          </Alert>
        )}
      </form>
      <DialogFooter className="gap-2">
        <Button type="button" variant="outline" onClick={onDone}>
          Cancel
        </Button>
        <Button type="submit" form={slug} disabled={add.isPending || noTypes}>
          {add.isPending ? (
            <Spinner data-icon="inline-start" />
          ) : (
            <Plus data-icon="inline-start" />
          )}
          Add artist
        </Button>
      </DialogFooter>
    </>
  )
}

/** Monitor an artist: opens AddArtistDialog to pick policy and types. */
export function MonitorArtistButton({
  tidalId,
  name,
  monitored,
}: {
  tidalId: string
  name: string
  monitored?: boolean
}) {
  const [open, setOpen] = React.useState(false)
  if (monitored) {
    return (
      <Badge variant="soft">
        <Check data-icon="inline-start" />
        Monitored
      </Badge>
    )
  }
  return (
    <>
      <Button
        size="sm"
        variant="outline"
        aria-label={`Monitor ${name}`}
        onClick={() => setOpen(true)}
      >
        <Plus data-icon="inline-start" />
        Monitor
      </Button>
      <AddArtistDialog
        artist={{ tidalId, name }}
        open={open}
        onOpenChange={setOpen}
      />
    </>
  )
}

/** A TIDAL release with its download action (or where it already is). */
export function CatalogAlbumRow({
  album,
  status,
}: {
  album: CatalogAlbum
  status?: string
}) {
  const year = yearOf(album.date)
  return (
    <li className="flex items-center gap-3 py-2">
      <AlbumArt src={album.cover} alt="" className="size-11 shrink-0" />
      <div className="min-w-0 flex-1">
        <p className="truncate text-sm font-medium">{album.title}</p>
        <p className="truncate text-xs text-muted-foreground">
          {album.artist}
          {year ? ` · ${year}` : ""}
          {album.kind ? ` · ${album.kind.toLowerCase()}` : ""}
        </p>
      </div>
      <QueueDownloadButton
        tidalId={album.id}
        title={album.title}
        status={status}
      />
    </li>
  )
}

function ArtistRow({
  artist,
  monitored,
  onBrowse,
}: {
  artist: CatalogArtist
  monitored?: boolean
  onBrowse: () => void
}) {
  return (
    <li className="flex items-center gap-3 py-2">
      <Avatar className="size-11">
        <AvatarFallback className="bg-primary/12 text-xs font-semibold text-primary">
          {initials(artist.name)}
        </AvatarFallback>
      </Avatar>
      <button
        type="button"
        onClick={onBrowse}
        className="group flex min-w-0 flex-1 items-center gap-1 rounded-md text-left outline-none focus-visible:ring-2 focus-visible:ring-ring"
        aria-label={`Show albums by ${artist.name}`}
      >
        <span className="truncate text-sm font-medium group-hover:underline">
          {artist.name}
        </span>
        <ChevronRight
          className="size-4 shrink-0 text-muted-foreground"
          aria-hidden
        />
      </button>
      <MonitorArtistButton
        tidalId={artist.id}
        name={artist.name}
        monitored={monitored}
      />
    </li>
  )
}

function Heading({ children }: { children: React.ReactNode }) {
  return (
    <h3 className="pt-3 pb-1 text-xs font-medium tracking-wider text-muted-foreground uppercase">
      {children}
    </h3>
  )
}

export function Hint({ children }: { children: React.ReactNode }) {
  return (
    <p className="py-10 text-center text-sm text-muted-foreground">
      {children}
    </p>
  )
}

/** Catalog search runs on the shared download account, never a personal one. */
export function NotLinked({ onNavigate }: { onNavigate: () => void }) {
  const user = useCurrentUser()
  return (
    <Alert className="mt-3">
      <TriangleAlert />
      <AlertTitle>TIDAL isn't linked yet</AlertTitle>
      <AlertDescription>
        <p>
          {user.role === "admin"
            ? "Link the shared download account to search TIDAL and download albums."
            : "Search and downloads start once an admin links the shared TIDAL download account."}{" "}
          <Link to="/settings" onClick={onNavigate}>
            Open Settings
          </Link>
        </p>
      </AlertDescription>
    </Alert>
  )
}

function ArtistAlbums({
  artist,
  onBack,
  statusOf,
}: {
  artist: CatalogArtist
  onBack: () => void
  statusOf: (id: string) => string | undefined
}) {
  const { data, isPending, error } = useArtistAlbums(artist.id)
  return (
    <div>
      <div className="flex items-center gap-2 pt-3">
        <Button size="sm" variant="ghost" onClick={onBack}>
          <ArrowLeft data-icon="inline-start" />
          All results
        </Button>
      </div>
      <Heading>Albums by {artist.name}</Heading>
      {isPending ? (
        <Hint>
          <Spinner className="mx-auto" />
        </Hint>
      ) : error ? (
        <Hint>{errorMessage(error)}</Hint>
      ) : data.length ? (
        <ul className="flex flex-col divide-y">
          {data.map((album) => (
            <CatalogAlbumRow
              key={album.id}
              album={album}
              status={statusOf(album.id)}
            />
          ))}
        </ul>
      ) : (
        <Hint>TIDAL has no albums for {artist.name}.</Hint>
      )}
    </div>
  )
}

/** Search TIDAL to monitor artists and queue lossless album downloads. */
export function TidalSearchDialog({
  open,
  onOpenChange,
  initialQuery = "",
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  /** What the search box starts with, e.g. an artist's name. */
  initialQuery?: string
}) {
  const [input, setInput] = React.useState(initialQuery)
  const [artist, setArtist] = React.useState<CatalogArtist | null>(null)
  const q = useDebounced(input)
  const tidal = useTidalStatus()
  // The shared download account powers the catalog; personal links never do.
  const linked = tidal.data ? tidal.data.download : true
  // Only while open: a prefilled box must not search in the background.
  const search = useCatalogSearch(linked && open ? q : "")
  const index = useLibraryIndex()
  const statusOf = (id: string) => index.albums.get(id)

  const close = () => onOpenChange(false)

  let body: React.ReactNode
  if (!linked) body = <NotLinked onNavigate={close} />
  else if (artist) {
    body = (
      <ArtistAlbums
        artist={artist}
        onBack={() => setArtist(null)}
        statusOf={statusOf}
      />
    )
  } else if (q.trim().length < 2) {
    body = <Hint>Type an artist or album name.</Hint>
  } else if (search.isPending) {
    body = (
      <Hint>
        <Spinner className="mx-auto" />
        <span className="sr-only">Searching TIDAL</span>
      </Hint>
    )
  } else if (search.error) {
    body = <Hint>{errorMessage(search.error)}</Hint>
  } else if (!search.data.artists.length && !search.data.albums.length) {
    body = <Hint>Nothing on TIDAL matches “{q.trim()}”.</Hint>
  } else {
    body = (
      <div aria-live="polite">
        {search.data.artists.length > 0 && (
          <section aria-label="Artists">
            <Heading>Artists</Heading>
            <ul className="flex flex-col divide-y">
              {search.data.artists.map((a) => (
                <ArtistRow
                  key={a.id}
                  artist={a}
                  monitored={index.artists.get(a.id)}
                  onBrowse={() => setArtist(a)}
                />
              ))}
            </ul>
          </section>
        )}
        {search.data.albums.length > 0 && (
          <section aria-label="Albums">
            <Heading>Albums</Heading>
            <ul className="flex flex-col divide-y">
              {search.data.albums.map((album) => (
                <CatalogAlbumRow
                  key={album.id}
                  album={album}
                  status={statusOf(album.id)}
                />
              ))}
            </ul>
          </section>
        )}
      </div>
    )
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        onOpenChange(next)
        if (!next) {
          setInput(initialQuery)
          setArtist(null)
        }
      }}
    >
      <DialogContent className="top-[8%] max-h-[84svh] translate-y-0 grid-rows-[auto_auto_minmax(0,1fr)] gap-3 overflow-hidden sm:top-[12%] sm:max-w-xl">
        <DialogHeader>
          <DialogTitle>Search TIDAL</DialogTitle>
          <DialogDescription>
            Monitor artists and download albums in lossless FLAC.
          </DialogDescription>
        </DialogHeader>
        <InputGroup>
          <InputGroupAddon>
            <Search aria-hidden />
          </InputGroupAddon>
          <InputGroupInput
            autoFocus
            value={input}
            onChange={(e) => {
              setInput(e.target.value)
              setArtist(null)
            }}
            placeholder="Artist or album"
            aria-label="Search TIDAL"
            type="search"
          />
          {search.isFetching && linked && (
            <InputGroupAddon align="inline-end">
              <Spinner />
            </InputGroupAddon>
          )}
        </InputGroup>
        <ScrollArea className="-mx-4 min-h-0 px-4">{body}</ScrollArea>
      </DialogContent>
    </Dialog>
  )
}

export function SearchTidalButton({
  variant = "default",
  size,
  initialQuery,
  children = "Search TIDAL",
}: {
  variant?: "default" | "outline"
  size?: "sm" | "default"
  /** Prefills the search, e.g. with an artist's name. */
  initialQuery?: string
  children?: React.ReactNode
}) {
  const [open, setOpen] = React.useState(false)
  return (
    <>
      <Button variant={variant} size={size} onClick={() => setOpen(true)}>
        <Search data-icon="inline-start" />
        {children}
      </Button>
      <TidalSearchDialog
        open={open}
        onOpenChange={setOpen}
        initialQuery={initialQuery}
      />
    </>
  )
}

/** Admin-only: scan the library folder and match files to MusicBrainz. */
export function ImportLibraryButton({
  variant = "outline",
}: {
  variant?: "default" | "outline"
}) {
  const user = useCurrentUser()
  const run = useImportLibrary()
  if (user.role !== "admin") return null
  return (
    <Button
      variant={variant}
      disabled={run.isPending}
      onClick={() => run.mutate(undefined)}
    >
      {run.isPending ? (
        <Spinner data-icon="inline-start" />
      ) : (
        <FolderInput data-icon="inline-start" />
      )}
      Import library
    </Button>
  )
}

/** Header actions for the Library page. */
export function LibraryActions() {
  return (
    <div className="flex flex-wrap items-center gap-2">
      <ImportLibraryButton />
      <SearchTidalButton />
    </div>
  )
}

/** Shown where downloads are offered but no download account is linked. */
export function DownloadsOffNotice() {
  const user = useCurrentUser()
  return (
    <Alert>
      <TriangleAlert />
      <AlertTitle>Downloads are off</AlertTitle>
      <AlertDescription>
        <p>
          {user.role === "admin" ? (
            <>
              Link the shared TIDAL download account in{" "}
              <Link to="/settings">Settings</Link> to search TIDAL and start the
              queue.
            </>
          ) : (
            <>
              Search and downloads start once an admin links the shared TIDAL
              download account. <Link to="/settings">See Settings</Link>
            </>
          )}
        </p>
      </AlertDescription>
    </Alert>
  )
}
