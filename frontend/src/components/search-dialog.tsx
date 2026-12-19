import { useNavigate } from "@tanstack/react-router"
import { Disc3, Keyboard, Monitor, Moon, Sun, UserRound } from "lucide-react"

import { useCurrentUser } from "@/api"
import { AlbumArt } from "@/components/album-art"
import { useAppUI } from "@/components/app-ui"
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
import { useContent } from "@/hooks/use-content"

export function SearchDialog({
  open,
  onOpenChange,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  const navigate = useNavigate()
  const user = useCurrentUser()
  const { library, artists } = useContent()
  const { openAlbum, openShortcuts } = useAppUI()
  const { setTheme } = useTheme()

  const run = (fn: () => void) => {
    onOpenChange(false)
    fn()
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        className="top-[18%] translate-y-0 overflow-hidden p-0 sm:max-w-xl"
        showCloseButton={false}
      >
        <DialogTitle className="sr-only">Search</DialogTitle>
        <DialogDescription className="sr-only">
          Search albums, artists and pages
        </DialogDescription>
        <Command>
          <CommandInput placeholder="Search albums, artists, pages…" />
          <CommandList className="max-h-[min(60vh,420px)]">
            <CommandEmpty>No results found.</CommandEmpty>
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
            {artists.length > 0 && (
              <CommandGroup heading="Artists">
                {artists.map((artist) => (
                  <CommandItem
                    key={artist.id}
                    value={`artist ${artist.name}`}
                    onSelect={() =>
                      run(() =>
                        navigate({
                          to: "/library",
                          search: { tab: "artists" },
                        })
                      )
                    }
                  >
                    <Disc3 />
                    <span>{artist.name}</span>
                    <span className="text-muted-foreground">
                      {artist.albums} {artist.albums === 1 ? "album" : "albums"}
                    </span>
                  </CommandItem>
                ))}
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
  )
}
