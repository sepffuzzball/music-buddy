import * as React from "react"
import { useNavigate } from "@tanstack/react-router"
import { defaultFilter } from "cmdk"
import {
  Disc3,
  Keyboard,
  Monitor,
  Moon,
  Plus,
  Settings,
  Sun,
  UserRound,
} from "lucide-react"

import { useCurrentUser } from "@/api"
import { AlbumArt } from "@/components/album-art"
import { useAppUI } from "@/components/app-ui"
import {
  AddArtistDialog,
  type AddArtistTarget,
} from "@/components/library-actions"
import { navItems } from "@/components/nav"
import { useTheme } from "@/components/theme-provider"
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
  CommandSeparator,
  CommandShortcut,
} from "@/components/ui/command"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
} from "@/components/ui/dialog"
import { Spinner } from "@/components/ui/spinner"
import { useLibraryContent } from "@/hooks/use-content"
import {
  useArtistSearch,
  useCatalogSearch,
  useDebounced,
  useLibrarySnapshot,
  useTidalStatus,
} from "@/hooks/use-library"

/** cmdk values of TIDAL rows start with this; see searchFilter. */
const TIDAL_VALUE = "tidal-artist:"

/**
 * cmdk's filter, except TIDAL rows (already matched by the catalog) always
 * pass with the lowest score, so their group sorts below library results.
 */
function searchFilter(value: string, search: string, keywords?: string[]) {
  if (value.startsWith(TIDAL_VALUE)) return search.trim() ? 1e-9 : 0
  return defaultFilter(value, search, keywords)
}

/**
 * TIDAL artists for the global search, once the query settles. Quiet when
 * closed, the query is short, or the shared download account isn't linked.
 */
function useTidalArtists(open: boolean, input: string) {
  const q = useDebounced(input.trim(), 300)
  const active = open && q.length >= 2 && input.trim().length >= 2
  const tidal = useTidalStatus({ enabled: active })
  const linked = tidal.data?.download === true
  const search = useCatalogSearch(active && linked ? q : "")
  const { data: snapshot } = useLibrarySnapshot()
  const monitored = React.useMemo(() => {
    const byId = new Map<string, boolean>()
    for (const a of snapshot?.artists ?? []) {
      if (a.tidal_id) byId.set(a.tidal_id, a.monitored)
    }
    return byId
  }, [snapshot])

  if (!active || !tidal.data) {
    return { state: "off" as const, artists: [], monitored, q }
  }
  if (!linked) return { state: "unlinked" as const, artists: [], monitored, q }
  // Any catalog failure is left out of the palette, never toasted.
  if (search.error) return { state: "off" as const, artists: [], monitored, q }
  if (search.isPending || search.isPlaceholderData || search.isFetching) {
    // Keep showing the previous rows while the next query loads.
    const prev = search.data?.artists.filter((a) => !monitored.get(a.id))
    if (!prev?.length) {
      return { state: "loading" as const, artists: [], monitored, q }
    }
    return { state: "ready" as const, artists: prev, monitored, q }
  }
  const artists = search.data.artists.filter((a) => !monitored.get(a.id))
  return {
    state: artists.length ? ("ready" as const) : ("empty" as const),
    artists,
    monitored,
    q,
  }
}

export function SearchDialog({
  open,
  onOpenChange,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  const navigate = useNavigate()
  const user = useCurrentUser()
  const { library, artists } = useLibraryContent()
  const { openAlbum, openShortcuts } = useAppUI()
  const { setTheme } = useTheme()
  const [input, setInput] = React.useState("")
  const [adding, setAdding] = React.useState<AddArtistTarget | null>(null)
  // Bumped to close search without its exit animation when handing off to
  // the add dialog, so an early Escape reaches that dialog (see AppUI).
  const [dialogKey, setDialogKey] = React.useState(0)
  const tidal = useTidalArtists(open, input)
  // Library artists: the server's name search once the query settles (it
  // reaches past the first library page), the snapshot until then.
  const artistQ = useDebounced(input.trim(), 300)
  const artistSearch = useArtistSearch(open ? artistQ : "")
  const libraryArtists =
    open && artistQ.length >= 2 && artistSearch.data
      ? artistSearch.data.items.map((a) => ({
          key: `found-${a.id}`,
          id: a.id as number | undefined,
          name: a.name,
          albums: a.albums,
        }))
      : artists.map((a) => ({
          key: a.id,
          id: a.libraryId,
          name: a.name,
          albums: a.albums,
        }))
  const isAdmin = user.role === "admin"
  // Hidden for members when TIDAL isn't linked; a one-line hint for admins.
  const showTidal =
    tidal.state !== "off" && (tidal.state !== "unlinked" || isAdmin)

  const setOpen = (next: boolean) => {
    onOpenChange(next)
    if (!next) setInput("")
  }

  const run = (fn: () => void) => {
    setOpen(false)
    fn()
  }

  return (
    <>
      <Dialog key={dialogKey} open={open} onOpenChange={setOpen}>
        <DialogContent
          className="top-[18%] translate-y-0 overflow-hidden p-0 sm:max-w-xl"
          showCloseButton={false}
        >
          <DialogTitle className="sr-only">Search</DialogTitle>
          <DialogDescription className="sr-only">
            Search albums, artists and pages
          </DialogDescription>
          <Command filter={searchFilter}>
            <CommandInput
              placeholder="Search albums, artists, pages…"
              value={input}
              onValueChange={setInput}
            />
            <CommandList className="max-h-[min(60vh,420px)]">
              {/* With TIDAL shown, its group says when nothing matches. */}
              {!showTidal && <CommandEmpty>No results found.</CommandEmpty>}
              {library.length > 0 && (
                <CommandGroup heading="Albums">
                  {library.map((album) => (
                    <CommandItem
                      key={album.id}
                      value={`${album.title} ${album.artist}`}
                      onSelect={() => openAlbum(album.id)}
                    >
                      <AlbumArt
                        src={album.art}
                        alt=""
                        className="size-7 shrink-0 rounded-sm"
                      />
                      <span className="truncate">{album.title}</span>
                      <span className="truncate text-muted-foreground">
                        {album.artist}
                      </span>
                    </CommandItem>
                  ))}
                </CommandGroup>
              )}
              {libraryArtists.length > 0 && (
                <CommandGroup heading="Artists">
                  {libraryArtists.map((artist) => (
                    <CommandItem
                      key={artist.key}
                      value={`artist ${artist.name}`}
                      onSelect={() =>
                        run(() =>
                          artist.id === undefined
                            ? navigate({
                                to: "/library",
                                search: { tab: "artists" },
                              })
                            : navigate({
                                to: "/library/artists/$artistId",
                                params: { artistId: String(artist.id) },
                              })
                        )
                      }
                    >
                      <Disc3 />
                      <span>{artist.name}</span>
                      <span className="text-muted-foreground">
                        {artist.albums}{" "}
                        {artist.albums === 1 ? "album" : "albums"}
                      </span>
                    </CommandItem>
                  ))}
                </CommandGroup>
              )}
              {showTidal && (
                <CommandGroup heading="TIDAL artists" forceMount>
                  {tidal.state === "unlinked" ? (
                    <CommandItem
                      value={`${TIDAL_VALUE}link-settings`}
                      onSelect={() => run(() => navigate({ to: "/settings" }))}
                      className="text-muted-foreground"
                    >
                      <Settings />
                      Link the TIDAL download account in Settings to add new
                      artists
                    </CommandItem>
                  ) : tidal.state === "loading" ? (
                    <div
                      role="status"
                      className="flex items-center gap-2 px-2 py-1.5 text-sm text-muted-foreground"
                    >
                      <Spinner />
                      Searching TIDAL…
                    </div>
                  ) : tidal.state === "empty" ? (
                    <p
                      role="status"
                      className="px-2 py-1.5 text-sm text-muted-foreground"
                    >
                      No new artists on TIDAL match “{tidal.q}”.
                    </p>
                  ) : (
                    tidal.artists.map((artist) => (
                      <CommandItem
                        key={artist.id}
                        value={`${TIDAL_VALUE}${artist.id}`}
                        onSelect={() => {
                          setOpen(false)
                          setDialogKey((k) => k + 1)
                          setAdding({ tidalId: artist.id, name: artist.name })
                        }}
                      >
                        <Plus />
                        <span className="truncate">{artist.name}</span>
                        {/* Present but unmonitored ones say so. */}
                        <CommandShortcut className="tracking-normal">
                          {tidal.monitored.has(artist.id)
                            ? "In library"
                            : "Add"}
                        </CommandShortcut>
                      </CommandItem>
                    ))
                  )}
                </CommandGroup>
              )}
              <CommandSeparator />
              <CommandGroup heading="Pages">
                {navItems
                  .filter((item) => !item.adminOnly || user.role === "admin")
                  .map((item) => (
                    <CommandItem
                      key={item.to}
                      value={`page ${item.title}`}
                      onSelect={() => run(() => navigate({ to: item.to }))}
                    >
                      <item.icon />
                      <span>{item.title}</span>
                      <CommandShortcut>
                        G {item.key.toUpperCase()}
                      </CommandShortcut>
                    </CommandItem>
                  ))}
                <CommandItem
                  value="page Profile account"
                  onSelect={() => run(() => navigate({ to: "/profile" }))}
                >
                  <UserRound />
                  <span>Profile</span>
                </CommandItem>
              </CommandGroup>
              <CommandSeparator />
              <CommandGroup heading="Actions">
                <CommandItem
                  value="theme light"
                  onSelect={() => run(() => setTheme("light"))}
                >
                  <Sun />
                  Use light theme
                </CommandItem>
                <CommandItem
                  value="theme dark"
                  onSelect={() => run(() => setTheme("dark"))}
                >
                  <Moon />
                  Use dark theme
                </CommandItem>
                <CommandItem
                  value="theme system"
                  onSelect={() => run(() => setTheme("system"))}
                >
                  <Monitor />
                  Match system theme
                </CommandItem>
                <CommandItem
                  value="keyboard shortcuts help"
                  onSelect={() => run(openShortcuts)}
                >
                  <Keyboard />
                  Keyboard shortcuts
                  <CommandShortcut>?</CommandShortcut>
                </CommandItem>
              </CommandGroup>
            </CommandList>
          </Command>
        </DialogContent>
      </Dialog>
      <AddArtistDialog
        artist={adding}
        open={adding !== null}
        onOpenChange={(next) => !next && setAdding(null)}
      />
    </>
  )
}
