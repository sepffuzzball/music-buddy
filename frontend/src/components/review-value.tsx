import type { DriftValueType } from "@/api"
import { describeValue, type ValueRole } from "@/lib/review-values"
import { cn } from "@/lib/utils"

/**
 * One side of a tag difference (META-03), drawn by value_type: text, an
 * artwork thumbnail or a list of IDs. Never puts an object in the tree;
 * unknown shapes come out as a JSON summary (see describeValue).
 */
export function ReviewValue({
  type,
  value,
  role,
  className,
}: {
  type: DriftValueType | (string & {}) | undefined
  value: unknown
  role: ValueRole
  className?: string
}) {
  const d = describeValue(type, value, role)
  if (d.kind === "image") {
    return (
      <img
        src={d.url}
        alt={role === "current" ? "Current artwork" : "Proposed artwork"}
        loading="lazy"
        decoding="async"
        width={96}
        height={96}
        className={cn(
          "size-24 rounded-md object-cover ring-1 ring-foreground/10",
          className
        )}
      />
    )
  }
  if (d.kind === "ids") {
    return (
      <ul className={cn("flex flex-col gap-1", className)}>
        {d.rows.map((r) => (
          <li key={r.key} className="flex min-w-0 flex-col">
            <span className="text-xs font-normal text-muted-foreground">
              {r.label}
            </span>
            <span
              className={cn(
                "text-xs break-all",
                r.value === null
                  ? "font-normal text-muted-foreground"
                  : "font-mono"
              )}
            >
              {r.value ?? "Not set"}
            </span>
          </li>
        ))}
      </ul>
    )
  }
  return (
    <span
      className={cn(
        "break-words",
        d.empty && "font-normal text-muted-foreground",
        className
      )}
    >
      {d.text}
    </span>
  )
}
