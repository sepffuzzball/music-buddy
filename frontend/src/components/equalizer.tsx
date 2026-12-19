import { cn } from "@/lib/utils"

const delays = [0, -420, -180, -640]

/** Animated level bars; static under prefers-reduced-motion. */
export function Equalizer({ className }: { className?: string }) {
  return (
    <span
      className={cn("inline-flex h-3.5 items-end gap-[3px]", className)}
      aria-hidden
    >
      {delays.map((delay, i) => (
        <span
          key={i}
          className="h-full w-[3px] origin-bottom animate-eq rounded-full bg-current"
          style={{ animationDelay: `${delay}ms` }}
        />
      ))}
    </span>
  )
}
