import { Check, Download, MicVocal, ShieldCheck, X } from "lucide-react"

import type { Approval } from "@/api"
import { EmptyState } from "@/components/empty-state"
import { Avatar, AvatarFallback } from "@/components/ui/avatar"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Skeleton } from "@/components/ui/skeleton"
import { Spinner } from "@/components/ui/spinner"
import { useApprovals, useDecideApproval } from "@/hooks/use-monitoring"
import { initials, timeAgo } from "@/lib/format"
import { humanize } from "@/lib/monitoring"

function ApprovalRow({ item }: { item: Approval }) {
  const decide = useDecideApproval()
  const busy = decide.isPending
  const Icon = item.kind === "artist" ? MicVocal : Download
  const what = item.kind === "artist" ? "Monitor artist" : humanize(item.kind)
  return (
    <li className="flex flex-col gap-3 rounded-xl bg-card p-4 ring-1 ring-foreground/10 sm:flex-row sm:items-center">
      <div className="flex min-w-0 flex-1 items-center gap-3">
        <span className="flex size-10 shrink-0 items-center justify-center rounded-md bg-muted text-primary">
          <Icon className="size-4" aria-hidden />
        </span>
        <div className="min-w-0">
          <p className="truncate text-sm font-medium">{item.title}</p>
          <p className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-muted-foreground">
            <Badge variant="secondary">{what}</Badge>
            <span className="inline-flex items-center gap-1.5">
              <Avatar className="size-4">
                <AvatarFallback className="bg-muted text-[0.5rem] font-semibold">
                  {initials(item.user.name)}
                </AvatarFallback>
              </Avatar>
              {item.user.name}
            </span>
            <span>· {timeAgo(new Date(item.created_at))}</span>
          </p>
        </div>
      </div>
      <div className="flex gap-2 sm:shrink-0">
        <Button
          variant="outline"
          className="flex-1 sm:flex-none"
          disabled={busy}
          aria-label={`Reject ${item.title}`}
          onClick={() =>
            decide.mutate({
              id: item.id,
              decision: "reject",
              title: item.title,
            })
          }
        >
          {busy && decide.variables?.decision === "reject" ? (
            <Spinner data-icon="inline-start" />
          ) : (
            <X data-icon="inline-start" />
          )}
          Reject
        </Button>
        <Button
          className="flex-1 sm:flex-none"
          disabled={busy}
          aria-label={`Approve ${item.title}`}
          onClick={() =>
            decide.mutate({
              id: item.id,
              decision: "approve",
              title: item.title,
            })
          }
        >
          {busy && decide.variables?.decision === "approve" ? (
            <Spinner data-icon="inline-start" />
          ) : (
            <Check data-icon="inline-start" />
          )}
          Approve
        </Button>
      </div>
    </li>
  )
}

/** USR-04: members' adds that wait for an admin. */
export function ApprovalsList() {
  const approvals = useApprovals(true)
  if (approvals.isPending) {
    return (
      <div className="flex flex-col gap-2" aria-hidden>
        <Skeleton className="h-16 rounded-xl" />
        <Skeleton className="h-16 rounded-xl" />
      </div>
    )
  }
  if (approvals.isError) {
    return (
      <p role="alert" className="text-sm text-destructive">
        Couldn't load approvals: {approvals.error.message}
      </p>
    )
  }
  if (!approvals.data.items.length) {
    return (
      <EmptyState
        icon={ShieldCheck}
        title="Nothing to approve"
        description="When a member who needs approval adds an album or artist, it waits here for you."
      />
    )
  }
  return (
    <ul className="flex flex-col gap-2">
      {approvals.data.items.map((item) => (
        <ApprovalRow key={item.id} item={item} />
      ))}
    </ul>
  )
}
