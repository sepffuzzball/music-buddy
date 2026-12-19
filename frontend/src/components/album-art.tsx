import * as React from "react"
import { Disc3 } from "lucide-react"

import { cn } from "@/lib/utils"

/** Square cover image with a hairline edge and a quiet fallback. */
export function AlbumArt({
  src,
  alt,
  className,
  priority = false,
}: {
  src: string | null
  alt: string
  className?: string
  priority?: boolean
}) {
  const [failed, setFailed] = React.useState(false)
  return (
    <div
      className={cn(
        "relative aspect-square overflow-hidden rounded-md bg-muted after:pointer-events-none after:absolute after:inset-0 after:rounded-[inherit] after:ring-1 after:ring-foreground/10 after:ring-inset",
        className
      )}
    >
      {failed || !src ? (
        <div className="flex size-full items-center justify-center text-muted-foreground">
          <Disc3 className="size-1/3" aria-hidden />
          <span className="sr-only">{alt}</span>
        </div>
      ) : (
        <img
          src={src}
          alt={alt}
          loading={priority ? "eager" : "lazy"}
          decoding="async"
          onError={() => setFailed(true)}
          className="size-full object-cover"
        />
      )}
    </div>
  )
}
