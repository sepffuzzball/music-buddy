import {
  Bell,
  BellRing,
  CircleAlert,
  Download,
  ShieldCheck,
  Sparkle,
  type LucideIcon,
} from "lucide-react"

import type { AppNotification } from "@/api"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Empty,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty"
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover"
import { Separator } from "@/components/ui/separator"
import { Skeleton } from "@/components/ui/skeleton"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import {
  useMarkNotificationsRead,
  useNotifications,
} from "@/hooks/use-monitoring"
import { timeAgo } from "@/lib/format"
import { cn } from "@/lib/utils"

const kindIcons: Record<string, LucideIcon> = {
  download: Download,
  release: Sparkle,
  failure: CircleAlert,
  error: CircleAlert,
  approval: ShieldCheck,
  test: BellRing,
}

function NotificationRow({
  n,
  onRead,
}: {
  n: AppNotification
  onRead: () => void
}) {
  const Icon = kindIcons[n.kind] ?? Bell
  const failure = n.kind === "failure" || n.kind === "error"
  return (
    <li>
      <button
        type="button"
        onClick={onRead}
        aria-label={`${n.title}${n.read ? "" : ", unread"}`}
        className="flex w-full gap-3 rounded-md p-2.5 text-left outline-none hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring"
      >
        <span
          className={cn(
            "mt-0.5 flex size-7 shrink-0 items-center justify-center rounded-md bg-muted",
            failure ? "text-destructive" : "text-primary"
          )}
        >
          <Icon className="size-4" aria-hidden />
        </span>
        <span className="flex min-w-0 flex-1 flex-col gap-0.5">
          <span className="flex items-center gap-2 text-sm font-medium">
            <span className="truncate">{n.title}</span>
            {!n.read && (
              <span
                className="size-1.5 shrink-0 rounded-full bg-primary"
                aria-hidden
              />
            )}
          </span>
          <span className="text-xs text-muted-foreground">{n.body}</span>
          <span className="text-xs text-muted-foreground">
            {timeAgo(new Date(n.created_at))}
          </span>
        </span>
      </button>
    </li>
  )
}

/** Header bell: real notifications with an unread badge (M2). */
export function NotificationsMenu() {
  const { data, isPending, isError } = useNotifications()
  const mark = useMarkNotificationsRead()
  const items = data?.items ?? []
  const unread = data?.unread ?? 0

  return (
    <Popover>
      <Tooltip>
        <TooltipTrigger asChild>
          <PopoverTrigger asChild>
            <Button
              variant="ghost"
              size="icon"
              className="relative"
              aria-label={
                unread ? `Notifications, ${unread} unread` : "Notifications"
              }
            >
              <Bell />
              {unread > 0 && (
                <Badge
                  className="absolute -top-0.5 -right-0.5 h-4 min-w-4 px-1 text-[0.625rem] tabular-nums ring-2 ring-background"
                  aria-hidden
                >
                  {unread > 9 ? "9+" : unread}
                </Badge>
              )}
            </Button>
          </PopoverTrigger>
        </TooltipTrigger>
        <TooltipContent>Notifications</TooltipContent>
      </Tooltip>
      <PopoverContent
        align="end"
        className="w-[min(20rem,calc(100vw-2rem))] gap-0 p-0"
      >
        <div className="flex items-center justify-between px-4 py-3">
          <p className="text-sm font-semibold">Notifications</p>
          {items.length > 0 && (
            <Button
              variant="link"
              size="sm"
              className="h-auto p-0"
              disabled={unread === 0}
              onClick={() => mark.mutate(undefined)}
            >
              Mark all read
            </Button>
          )}
        </div>
        <Separator />
        {isPending ? (
          <div className="flex flex-col gap-2 p-3" aria-hidden>
            <Skeleton className="h-12" />
            <Skeleton className="h-12" />
          </div>
        ) : isError ? (
          <p role="alert" className="p-4 text-sm text-muted-foreground">
            Couldn't load notifications. They'll appear here again shortly.
          </p>
        ) : items.length === 0 ? (
          <Empty className="py-8">
            <EmptyHeader>
              <EmptyMedia variant="icon">
                <Bell />
              </EmptyMedia>
              <EmptyTitle>You're all caught up</EmptyTitle>
              <EmptyDescription>
                Downloads, new releases and failures will show up here.
              </EmptyDescription>
            </EmptyHeader>
          </Empty>
        ) : (
          <div className="max-h-[min(26rem,70svh)] overflow-y-auto">
            <ul className="flex flex-col p-1.5">
              {items.map((n) => (
                <NotificationRow
                  key={n.id}
                  n={n}
                  onRead={() => !n.read && mark.mutate([n.id])}
                />
              ))}
            </ul>
          </div>
        )}
      </PopoverContent>
    </Popover>
  )
}
