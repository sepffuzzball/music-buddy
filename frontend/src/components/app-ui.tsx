import * as React from "react"
import { useNavigate } from "@tanstack/react-router"

import { useCurrentUser } from "@/api"
import type { Album } from "@/demo"
import { AlbumDialog } from "@/components/album-dialog"
import { navItems } from "@/components/nav"
import { SearchDialog } from "@/components/search-dialog"
import { ShortcutsDialog } from "@/components/shortcuts-dialog"

interface AppUI {
  openSearch: () => void
  openShortcuts: () => void
  /**
   * Opens the album dialog. Pass the album too when the caller already has
   * it (e.g. the artist page), so albums outside the library snapshot open.
   */
  openAlbum: (albumId: string, album?: Album) => void
}

const AppUIContext = React.createContext<AppUI | null>(null)

export function isEditableTarget(target: EventTarget | null) {
  if (!(target instanceof HTMLElement)) return false
  return (
    target.isContentEditable ||
    target.closest("input, textarea, select, [contenteditable='true']") !== null
  )
}

/** Global dialogs and keyboard shortcuts for the signed-in app shell. */
export function AppUIProvider({ children }: { children: React.ReactNode }) {
  const navigate = useNavigate()
  const user = useCurrentUser()
  const [searchOpen, setSearchOpen] = React.useState(false)
  const [shortcutsOpen, setShortcutsOpen] = React.useState(false)
  const [opened, setOpened] = React.useState<{
    id: string
    album?: Album
  } | null>(null)
  // Bumped to close search at once, skipping its exit animation.
  const [searchKey, setSearchKey] = React.useState(0)

  const value = React.useMemo<AppUI>(() => {
    // Search handing off to another dialog: a closing Radix dialog stays a
    // dismissable layer until its exit animation ends, and can still be the
    // top layer then, so an Escape pressed right away dismissed the closing
    // search instead of the new dialog. Remounting search closed removes
    // its layer in the same commit, leaving the new dialog the only one.
    const handOff = () => {
      setSearchOpen(false)
      setSearchKey((k) => k + 1)
    }
    return {
      openSearch: () => setSearchOpen(true),
      openShortcuts: () => {
        handOff()
        setShortcutsOpen(true)
      },
      openAlbum: (id, album) => {
        handOff()
        setOpened({ id, album })
      },
    }
  }, [])

  React.useEffect(() => {
    let pendingG: number | undefined
    const onKey = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault()
        setSearchOpen((open) => !open)
        return
      }
      if (event.metaKey || event.ctrlKey || event.altKey) return
      if (isEditableTarget(event.target)) return
      if (document.querySelector("[role=dialog]")) return

      if (pendingG !== undefined) {
        window.clearTimeout(pendingG)
        pendingG = undefined
        const item = navItems.find((n) => n.key === event.key.toLowerCase())
        if (item && (!item.adminOnly || user.role === "admin")) {
          event.preventDefault()
          void navigate({ to: item.to })
        }
        return
      }
      if (event.key === "/") {
        event.preventDefault()
        setSearchOpen(true)
      } else if (event.key === "?") {
        event.preventDefault()
        setShortcutsOpen(true)
      } else if (event.key === "g") {
        pendingG = window.setTimeout(() => (pendingG = undefined), 1200)
      }
    }
    window.addEventListener("keydown", onKey)
    return () => {
      window.removeEventListener("keydown", onKey)
      window.clearTimeout(pendingG)
    }
  }, [navigate, user.role])

  return (
    <AppUIContext value={value}>
      {children}
      <SearchDialog
        key={searchKey}
        open={searchOpen}
        onOpenChange={setSearchOpen}
      />
      <ShortcutsDialog open={shortcutsOpen} onOpenChange={setShortcutsOpen} />
      <AlbumDialog
        albumId={opened?.id ?? null}
        fallback={opened?.album}
        onOpenChange={(open) => !open && setOpened(null)}
      />
    </AppUIContext>
  )
}

export function useAppUI() {
  const ctx = React.useContext(AppUIContext)
  if (!ctx) throw new Error("useAppUI must be used inside AppUIProvider")
  return ctx
}
