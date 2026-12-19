import * as React from "react"
import { Link, type LinkProps } from "@tanstack/react-router"
import { ChevronRight } from "lucide-react"

import { Button } from "@/components/ui/button"

/** A titled block on a page with an optional "View all" link. */
export function Section({
  title,
  description,
  viewAll,
  children,
  className,
}: {
  title: string
  description?: string
  viewAll?: LinkProps & { label?: string }
  children: React.ReactNode
  className?: string
}) {
  const id = React.useId()
  return (
    <section aria-labelledby={id} className={className}>
      <div className="mb-4 flex items-end justify-between gap-4">
        <div className="flex flex-col gap-0.5">
          <h2 id={id} className="text-lg font-semibold tracking-tight">
            {title}
          </h2>
          {description && (
            <p className="text-sm text-muted-foreground">{description}</p>
          )}
        </div>
        {viewAll && <ViewAllLink {...viewAll} />}
      </div>
      {children}
    </section>
  )
}

export function ViewAllLink({
  label = "View all",
  ...link
}: LinkProps & { label?: string }) {
  return (
    <Button
      asChild
      variant="ghost"
      size="sm"
      className="-mr-2 text-muted-foreground hover:text-foreground"
    >
      <Link {...link}>
        {label}
        <ChevronRight data-icon="inline-end" />
      </Link>
    </Button>
  )
}
