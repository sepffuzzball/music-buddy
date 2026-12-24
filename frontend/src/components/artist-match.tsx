import * as React from "react"
import {
  ArrowLeft,
  ChevronRight,
  CircleAlert,
  Link2,
  RotateCw,
  Search,
} from "lucide-react"
import { toast } from "sonner"

import { ApiError, type CatalogArtist } from "@/api"
import { Hint, NotLinked } from "@/components/library-actions"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Avatar, AvatarFallback } from "@/components/ui/avatar"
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
import { Skeleton } from "@/components/ui/skeleton"
import { Spinner } from "@/components/ui/spinner"
import {
  errorMessage,
  useArtistAlbums,
  useCatalogSearch,
  useDebounced,
  useMatchTidalArtist,
  useTidalStatus,
} from "@/hooks/use-library"
import { initials } from "@/lib/format"
import { yearOf } from "@/lib/library"
import { releaseTypeLabel } from "@/lib/monitoring"

/** The library artist being matched. */
export interface MatchTarget {
  id: number
  name: string
}

type Match = ReturnType<typeof useMatchTidalArtist>

const PREVIEW_COUNT = 6

const sameName = (a: string, b: string) =>
  a.trim().localeCompare(b.trim(), undefined, { sensitivity: "base" }) === 0

/** With nothing left to return to, focus the page's heading instead. */
function focusHeading() {
  const h1 = document.querySelector<HTMLElement>("main h1, h1")
  if (!h1) return
  if (!h1.hasAttribute("tabindex")) h1.setAttribute("tabindex", "-1")
  h1.focus()
}

/**
 * Admin: link one library artist to a TIDAL artist. Search, review, then
 * an explicit "Link artist"; picking a result alone changes nothing. Files,
 * albums and monitoring stay as they are.
 */
export function MatchTidalDialog({
  artist,
  open,
  onOpenChange,
  fallbackFocus,
}: {
  artist: MatchTarget | null
  open: boolean
  onOpenChange: (open: boolean) => void
  /** Where focus goes on close when the opener is gone (e.g. after linking). */
  fallbackFocus?: () => HTMLElement | null
}) {
  const match = useMatchTidalArtist()
  const opener = React.useRef<HTMLElement | null>(null)
  const { reset } = match

  // Before Radix moves focus into the dialog, so this is still the opener.
  React.useLayoutEffect(() => {
    if (open) {
      opener.current = document.activeElement as HTMLElement | null
      reset()
    }
  }, [open, reset])

  const changeOpen = (next: boolean) => {
    // A link on its way can't be called back.
    if (!next && match.isPending) return
    onOpenChange(next)
  }

  return (
    <Dialog open={open && artist !== null} onOpenChange={changeOpen}>
      <DialogContent
        className="flex max-h-[min(42rem,calc(100svh-2rem))] flex-col gap-3 overflow-hidden sm:max-w-lg"
        onCloseAutoFocus={(e) => {
          // Radix only returns focus to a DialogTrigger; this has none.
          e.preventDefault()
          if (opener.current?.isConnected) return opener.current.focus()
          const next = fallbackFocus?.()
          if (next) next.focus()
          else focusHeading()
        }}
      >
        {artist && (
          // Keyed so each artist starts from its own name.
          <MatchBody
            key={artist.id}
            artist={artist}
            match={match}
            onClose={() => changeOpen(false)}
          />
        )}
      </DialogContent>
    </Dialog>
  )
}

function MatchBody({
  artist,
  match,
  onClose,
}: {
  artist: MatchTarget
  match: Match
  onClose: () => void
}) {
  const [input, setInput] = React.useState(artist.name)
  const [chosen, setChosen] = React.useState<CatalogArtist | null>(null)
  const searchBox = React.useRef<HTMLInputElement>(null)

  const back = () => {
    match.reset()
    setChosen(null)
    // After the results are back in place.
    requestAnimationFrame(() => searchBox.current?.focus())
  }

  return (
    <>
      <DialogHeader className="shrink-0 pr-8">
        <DialogTitle className="leading-snug break-words">
          Match {artist.name} on TIDAL
        </DialogTitle>
        <DialogDescription>
          Choose the TIDAL profile that matches your library artist. Files and
          monitoring stay as they are.
        </DialogDescription>
      </DialogHeader>
      {chosen ? (
        <Review
          artist={artist}
          chosen={chosen}
          match={match}
          onBack={back}
          onClose={onClose}
        />
      ) : (
        <Results
          artist={artist}
          input={input}
          onInput={setInput}
          searchBox={searchBox}
          onChoose={(a) => {
            match.reset()
            setChosen(a)
          }}
          onClose={onClose}
        />
      )}
    </>
  )
}

function Results({
  artist,
  input,
  onInput,
  searchBox,
  onChoose,
  onClose,
}: {
  artist: MatchTarget
  input: string
  onInput: (value: string) => void
  searchBox: React.RefObject<HTMLInputElement | null>
  onChoose: (artist: CatalogArtist) => void
  onClose: () => void
}) {
  const q = useDebounced(input)
  const tidal = useTidalStatus()
  // The shared download account powers the catalog; personal links never do.
  const linked = tidal.data ? tidal.data.download : true
  // One letter is a real artist name here; only a blank box never searches.
  const search = useCatalogSearch(linked ? q : "", { minLength: 1 })
  // Results for an older query (or kept while a new one loads) can't be picked.
  const stale = input.trim() !== q.trim() || search.isPlaceholderData

  let body: React.ReactNode
  if (!linked) body = <NotLinked onNavigate={onClose} />
  else if (!q.trim()) {
    body = <Hint>Type the artist's name to search TIDAL.</Hint>
  } else if (search.isError) {
    body = (
      <div className="flex flex-col items-center gap-3 py-8 text-center">
        <p role="alert" className="text-sm text-muted-foreground">
          {errorMessage(search.error)}
        </p>
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={search.isFetching}
          onClick={() => void search.refetch()}
        >
          <RotateCw data-icon="inline-start" />
          Try again
        </Button>
      </div>
    )
  } else if (search.isPending) {
    body = (
      <Hint>
        <Spinner className="mx-auto" />
        <span className="sr-only">Searching TIDAL</span>
      </Hint>
    )
  } else if (!search.data.artists.length) {
    body = <Hint>No TIDAL artists match “{q.trim()}”.</Hint>
  } else {
    body = (
      <ul
        aria-label="TIDAL artists"
        aria-busy={stale || undefined}
        className="-mx-2 flex flex-col"
      >
        {search.data.artists.map((a) => (
          <li key={a.id}>
            <button
              type="button"
              disabled={stale}
              onClick={() => onChoose(a)}
              aria-label={`Review ${a.name}, TIDAL ID ${a.id}`}
              className="group flex w-full items-center gap-3 rounded-lg px-2 py-2 text-left transition-colors outline-none hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring disabled:pointer-events-none disabled:opacity-50"
            >
              <Avatar className="size-10" aria-hidden>
                <AvatarFallback className="bg-primary/12 text-xs font-semibold text-primary">
                  {initials(a.name)}
                </AvatarFallback>
              </Avatar>
              <span className="min-w-0 flex-1">
                <span className="block truncate text-sm font-medium">
                  {a.name}
                </span>
                <span className="block truncate font-mono text-xs text-muted-foreground tabular-nums">
                  TIDAL ID {a.id}
                </span>
              </span>
              {sameName(a.name, artist.name) && (
                <Badge variant="secondary" className="shrink-0">
                  Same name
                </Badge>
              )}
              <ChevronRight
                className="size-4 shrink-0 text-muted-foreground"
                aria-hidden
              />
            </button>
          </li>
        ))}
      </ul>
    )
  }

  return (
    <>
      {linked && (
        <InputGroup className="shrink-0">
          <InputGroupAddon>
            <Search aria-hidden />
          </InputGroupAddon>
          <InputGroupInput
            ref={searchBox}
            autoFocus
            value={input}
            onChange={(e) => onInput(e.target.value)}
            placeholder="Artist name"
            aria-label="Search TIDAL artists"
            type="search"
          />
          {linked && search.isFetching && (
            <InputGroupAddon align="inline-end">
              <Spinner />
              <span className="sr-only">Searching TIDAL</span>
            </InputGroupAddon>
          )}
        </InputGroup>
      )}
      <div
        aria-live="polite"
        className="-mx-4 min-h-0 flex-1 overflow-y-auto px-4"
      >
        {body}
      </div>
      <DialogFooter className="shrink-0">
        <Button type="button" variant="outline" onClick={onClose}>
          Cancel
        </Button>
      </DialogFooter>
    </>
  )
}

function Review({
  artist,
  chosen,
  match,
  onBack,
  onClose,
}: {
  artist: MatchTarget
  chosen: CatalogArtist
  match: Match
  onBack: () => void
  onClose: () => void
}) {
  const headingId = React.useId()
  const region = React.useRef<HTMLElement>(null)
  // The one preview query; Releases only draws it.
  const albums = useArtistAlbums(chosen.id)
  const pending = match.isPending
  // Wait for the first preview, so the choice is checked before it's made.
  const previewing = albums.isPending
  const error = match.error
  const conflict = error instanceof ApiError && error.status === 409
  // This library artist got linked meanwhile (the hook has refreshed it):
  // another result can't help, so only closing is offered.
  const linkedMeanwhile =
    conflict && /library artist is already linked/i.test(error.message)
  const blocked = pending || previewing || linkedMeanwhile

  // Focus the review, not the action, so a held Enter can't confirm.
  React.useEffect(() => {
    region.current?.focus()
  }, [])

  const link = () => {
    if (blocked) return
    match.mutate(
      { artistId: artist.id, tidalId: chosen.id },
      {
        onSuccess: () => {
          toast.success(`Linked ${artist.name} to TIDAL`, {
            description: sameName(chosen.name, artist.name)
              ? "Files and monitoring are unchanged."
              : `Matched to ${chosen.name}. Files and monitoring are unchanged.`,
          })
          onClose()
        },
      }
    )
  }

  return (
    <>
      <section
        ref={region}
        tabIndex={-1}
        aria-labelledby={headingId}
        aria-busy={previewing || undefined}
        className="-mx-4 flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto px-4 outline-none"
      >
        <h3 id={headingId} className="sr-only">
          Review the match
        </h3>
        <dl className="grid grid-cols-[auto_minmax(0,1fr)] items-baseline gap-x-4 gap-y-3 rounded-lg bg-muted/50 p-3">
          <dt className="text-xs text-muted-foreground">In your library</dt>
          <dd className="text-sm font-medium break-words">{artist.name}</dd>
          <dt className="text-xs text-muted-foreground">TIDAL artist</dt>
          <dd className="flex min-w-0 flex-col gap-0.5">
            <span className="text-sm font-medium break-words">
              {chosen.name}
            </span>
            <span className="font-mono text-xs break-all text-muted-foreground tabular-nums">
              TIDAL ID {chosen.id}
            </span>
          </dd>
        </dl>
        <Releases albums={albums} />
        <p className="text-sm text-muted-foreground">
          Check the artist and releases before linking. This won't move or
          replace any albums.
        </p>
        {error && (
          <Alert variant="destructive">
            <CircleAlert />
            <AlertTitle>Couldn't link {artist.name}</AlertTitle>
            <AlertDescription>
              <p className="break-words">
                {errorMessage(error)}
                {conflict && !linkedMeanwhile
                  ? " Go back and choose another result."
                  : null}
              </p>
            </AlertDescription>
          </Alert>
        )}
      </section>
      <DialogFooter className="shrink-0">
        <Button
          type="button"
          variant="ghost"
          className="sm:mr-auto"
          disabled={pending || linkedMeanwhile}
          onClick={onBack}
        >
          <ArrowLeft data-icon="inline-start" />
          Back to results
        </Button>
        <Button
          type="button"
          variant="outline"
          disabled={pending}
          onClick={onClose}
        >
          {linkedMeanwhile ? "Close" : "Cancel"}
        </Button>
        <Button type="button" disabled={blocked} onClick={link}>
          {pending ? (
            <Spinner data-icon="inline-start" />
          ) : (
            <Link2 data-icon="inline-start" />
          )}
          Link artist
        </Button>
      </DialogFooter>
    </>
  )
}

/** A few of the chosen artist's releases, read-only, to tell them apart. */
function Releases({ albums }: { albums: ReturnType<typeof useArtistAlbums> }) {
  const headingId = React.useId()

  let body: React.ReactNode
  if (albums.isPending) {
    body = (
      <div className="flex flex-col gap-2" aria-hidden>
        <Skeleton className="h-4 w-2/3" />
        <Skeleton className="h-4 w-1/2" />
        <Skeleton className="h-4 w-3/5" />
      </div>
    )
  } else if (albums.isError) {
    body = (
      <p className="text-sm text-muted-foreground">
        Couldn't load their releases ({errorMessage(albums.error)}). You can
        still link them.
      </p>
    )
  } else if (!albums.data.length) {
    body = (
      <p className="text-sm text-muted-foreground">
        TIDAL lists no releases for this artist.
      </p>
    )
  } else {
    const shown = [...albums.data]
      .sort((a, b) => (b.date ?? "").localeCompare(a.date ?? ""))
      .slice(0, PREVIEW_COUNT)
    const more = albums.data.length - shown.length
    body = (
      <>
        <ul aria-labelledby={headingId} className="flex flex-col gap-1 text-sm">
          {shown.map((a) => {
            const year = yearOf(a.date)
            return (
              <li key={a.id} className="flex min-w-0 items-baseline gap-2">
                <span className="min-w-0 truncate">{a.title}</span>
                <span className="shrink-0 text-xs text-muted-foreground tabular-nums">
                  {[
                    year,
                    a.kind ? releaseTypeLabel(a.kind.toLowerCase()) : null,
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </span>
              </li>
            )
          })}
        </ul>
        {more > 0 && (
          <p className="text-xs text-muted-foreground">
            and {more} more on TIDAL
          </p>
        )}
      </>
    )
  }

  return (
    <div
      className="flex flex-col gap-2"
      aria-busy={albums.isPending || undefined}
    >
      <h4 id={headingId} className="text-xs font-medium text-muted-foreground">
        Releases on TIDAL
      </h4>
      {body}
    </div>
  )
}
