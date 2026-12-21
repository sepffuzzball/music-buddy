import { FolderOpen } from "lucide-react"

import { AlbumArt } from "@/components/album-art"
import { QueueDownloadButton } from "@/components/library-actions"
import { Badge } from "@/components/ui/badge"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
} from "@/components/ui/dialog"
import { ScrollArea } from "@/components/ui/scroll-area"
import { Separator } from "@/components/ui/separator"
import { tracklists, type Album } from "@/demo"
import { useLibraryContent } from "@/hooks/use-content"
import { formatBytes, formatDuration, timeAgo } from "@/lib/format"
import { inLibrary, qualityLabel } from "@/lib/library"

function Meta({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex flex-col gap-0.5">
      <dt className="text-xs text-muted-foreground">{label}</dt>
      <dd className="text-sm font-medium">{value}</dd>
    </div>
  )
}

const statusLabel: Record<string, string> = {
  wanted: "Wanted",
  missing: "Wanted",
  queued: "Queued",
  downloading: "Downloading",
  failed: "Download failed",
}

export function AlbumDialog({
  albumId,
  fallback,
  onOpenChange,
}: {
  albumId: string | null
  /** Shown when the library snapshot doesn't have the album (large libraries). */
  fallback?: Album
  onOpenChange: (open: boolean) => void
}) {
  const { albums } = useLibraryContent()
  const album = albumId
    ? (albums.find((a) => a.id === albumId) ??
      (fallback?.id === albumId ? fallback : undefined))
    : undefined
  const tracks = album ? tracklists[album.id] : undefined
  const owned = album ? inLibrary(album) : false
  const status = album?.status?.toLowerCase()

  return (
    <Dialog open={Boolean(album)} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[90svh] gap-0 overflow-hidden p-0 sm:max-w-2xl">
        {album && (
          <ScrollArea className="max-h-[90svh]">
            <div className="flex flex-col gap-6 p-5 sm:p-6">
              <div className="flex flex-col gap-5 sm:flex-row">
                <AlbumArt
                  src={album.art}
                  alt={`${album.title} cover`}
                  className="w-40 shrink-0 shadow-xl sm:w-48"
                />
                <div className="flex min-w-0 flex-col justify-end gap-2">
                  <p className="text-xs font-medium tracking-wider text-muted-foreground uppercase">
                    {album.kind && album.kind.toUpperCase() !== "ALBUM"
                      ? album.kind.toLowerCase()
                      : "Album"}
                    {album.year ? ` · ${album.year}` : ""}
                  </p>
                  <DialogTitle className="text-2xl leading-tight font-semibold tracking-tight sm:text-3xl">
                    {album.title}
                  </DialogTitle>
                  <DialogDescription className="text-base text-foreground/80">
                    {album.artist}
                  </DialogDescription>
                  <div className="flex flex-wrap gap-1.5 pt-1">
                    {!owned && status && (
                      <Badge variant="warning">
                        {statusLabel[status] ?? status}
                      </Badge>
                    )}
                    <Badge>{qualityLabel(String(album.quality))}</Badge>
                    {album.resolution && (
                      <Badge variant="secondary">{album.resolution}</Badge>
                    )}
                    {album.genres.map((g) => (
                      <Badge key={g} variant="outline">
                        {g}
                      </Badge>
                    ))}
                  </div>
                  {!owned && album.tidalId && (
                    <div className="pt-2">
                      <QueueDownloadButton
                        tidalId={album.tidalId}
                        title={album.title}
                        status={status}
                        variant="default"
                        size="default"
                      />
                    </div>
                  )}
                </div>
              </div>

              <dl className="grid grid-cols-2 gap-4 sm:grid-cols-4">
                <Meta label="Tracks" value={String(album.tracks)} />
                {album.length !== undefined && (
                  <Meta label="Length" value={formatDuration(album.length)} />
                )}
                {album.sizeBytes !== undefined && owned && (
                  <Meta label="Size" value={formatBytes(album.sizeBytes)} />
                )}
                {owned && (
                  <Meta
                    label="Added"
                    value={
                      album.addedAt
                        ? `${timeAgo(album.addedAt)}${album.addedBy ? ` · ${album.addedBy}` : ""}`
                        : "Library import"
                    }
                  />
                )}
                {album.label && <Meta label="Label" value={album.label} />}
              </dl>

              {owned && (
                <div className="flex flex-col gap-1.5 rounded-lg bg-muted/60 p-3 text-sm">
                  <div className="flex items-center gap-2 text-muted-foreground">
                    <FolderOpen className="size-4" aria-hidden />
                    <span>Library folder</span>
                  </div>
                  <code className="font-mono text-xs break-all">
                    {album.artist}/{album.title}
                    {album.year ? ` (${album.year})` : ""}/
                  </code>
                  {album.mbid && (
                    <code className="font-mono text-xs break-all text-muted-foreground">
                      MusicBrainz release group {album.mbid}
                    </code>
                  )}
                </div>
              )}

              {tracks && (
                <>
                  <Separator />
                  <ol className="flex flex-col" aria-label="Tracks">
                    {tracks.map((t, i) => (
                      <li
                        key={t.title}
                        className="flex items-center gap-4 rounded-md px-2 py-2 text-sm hover:bg-muted/60"
                      >
                        <span className="w-5 text-right font-mono text-xs text-muted-foreground tabular-nums">
                          {i + 1}
                        </span>
                        <span className="flex-1 truncate">{t.title}</span>
                        <span className="font-mono text-xs text-muted-foreground tabular-nums">
                          {formatDuration(t.length)}
                        </span>
                      </li>
                    ))}
                  </ol>
                </>
              )}
            </div>
          </ScrollArea>
        )}
      </DialogContent>
    </Dialog>
  )
}
