import { useNavigate, useSearch } from "@tanstack/react-router"
import {
  Ban,
  CircleCheck,
  Download,
  RotateCcw,
  TriangleAlert,
} from "lucide-react"

import { useCurrentUser } from "@/api"
import { AlbumArt } from "@/components/album-art"
import { ApprovalsList } from "@/components/approvals-list"
import { useAppUI } from "@/components/app-ui"
import { EmptyState } from "@/components/empty-state"
import {
  DownloadsOffNotice,
  SearchTidalButton,
} from "@/components/library-actions"
import { PageHeader } from "@/components/page-header"
import { QueueRow } from "@/components/rows"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent } from "@/components/ui/card"
import { Skeleton } from "@/components/ui/skeleton"
import { Spinner } from "@/components/ui/spinner"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import type { FailedItem } from "@/demo"
import { useContent } from "@/hooks/use-content"
import { useJobAction } from "@/hooks/use-library"
import { useApprovals } from "@/hooks/use-monitoring"
import { timeAgo } from "@/lib/format"

export const downloadTabs = ["queue", "history", "failed", "approvals"] as const
export type DownloadTab = (typeof downloadTabs)[number]

function ListSkeleton() {
  return (
    <Card aria-hidden>
      <CardContent className="flex flex-col gap-4">
        {Array.from({ length: 3 }, (_, i) => (
          <div key={i} className="flex items-center gap-3.5">
            <Skeleton className="size-12 rounded-md" />
            <div className="flex flex-1 flex-col gap-2">
              <Skeleton className="h-4 w-1/3" />
              <Skeleton className="h-3 w-1/2" />
            </div>
          </div>
        ))}
      </CardContent>
    </Card>
  )
}

function RetryButton({ item }: { item: FailedItem }) {
  const action = useJobAction()
  return (
    <Button
      size="sm"
      variant="outline"
      disabled={action.isPending}
      aria-label={`Retry ${item.title}`}
      onClick={() =>
        action.mutate({ id: item.jobId, action: "retry", title: item.title })
      }
    >
      {action.isPending ? (
        <Spinner data-icon="inline-start" />
      ) : (
        <RotateCcw data-icon="inline-start" />
      )}
      Retry
    </Button>
  )
}

function FailedList({ items }: { items: FailedItem[] }) {
  if (!items.length) {
    return (
      <EmptyState
        icon={CircleCheck}
        title="No failed downloads"
        description="If a download fails after its retries, or an admin turns a request down, it lands here with the reason."
      />
    )
  }
  return (
    <ul className="flex flex-col gap-2">
      {items.map((item) => {
        const quiet = item.cancelled || item.rejected
        const verb = item.rejected
          ? "Rejected"
          : item.cancelled
            ? "Cancelled"
            : "Failed"
        return (
          <li
            key={item.id}
            className="flex flex-col gap-3 rounded-xl bg-card p-4 ring-1 ring-foreground/10 sm:flex-row sm:items-center"
          >
            <AlbumArt src={item.art} alt="" className="size-12 shrink-0" />
            <div className="min-w-0 flex-1">
              <p className="truncate text-sm font-medium">
                {item.title}{" "}
                {item.artist && (
                  <span className="text-muted-foreground">· {item.artist}</span>
                )}
              </p>
              <p
                className={
                  quiet
                    ? "mt-0.5 text-xs text-muted-foreground"
                    : "mt-0.5 flex items-start gap-1.5 text-xs text-destructive"
                }
              >
                {!quiet && (
                  <TriangleAlert
                    className="mt-px size-3.5 shrink-0"
                    aria-hidden
                  />
                )}
                {item.reason}
              </p>
              <p className="mt-0.5 text-xs text-muted-foreground">
                {verb} {timeAgo(item.failedAt)}
              </p>
            </div>
            {item.rejected ? (
              // Terminal: an admin declined it, so there is nothing to retry.
              <Badge
                variant="destructive"
                className="self-start sm:self-center"
              >
                <Ban data-icon="inline-start" />
                Rejected
              </Badge>
            ) : (
              // Members only see their own downloads, so they may retry them.
              <RetryButton item={item} />
            )}
          </li>
        )
      })}
    </ul>
  )
}

function HistoryList() {
  const { history } = useContent()
  const { openAlbum } = useAppUI()
  if (!history.length) {
    return (
      <EmptyState
        icon={CircleCheck}
        title="No downloads yet"
        description="Finished downloads are listed here with when they reached Plex."
      />
    )
  }
  return (
    <Card>
      <CardContent>
        <ul className="flex flex-col divide-y">
          {history.map((h) => (
            <li key={h.id} className="flex items-center gap-3.5 py-2.5">
              {h.albumId ? (
                <button
                  type="button"
                  onClick={() => openAlbum(h.albumId!)}
                  className="shrink-0 rounded-md outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  aria-label={`Show ${h.title} details`}
                >
                  <AlbumArt src={h.art} alt="" className="size-10" />
                </button>
              ) : (
                <AlbumArt src={h.art} alt="" className="size-10 shrink-0" />
              )}
              <div className="min-w-0 flex-1">
                <p className="truncate text-sm font-medium">{h.title}</p>
                <p className="truncate text-xs text-muted-foreground">
                  {h.artist ? `${h.artist} · ` : ""}
                  {h.detail}
                </p>
              </div>
              <Badge variant="soft">In Plex</Badge>
              <span className="hidden w-16 text-right text-xs text-muted-foreground sm:block">
                {timeAgo(h.finishedAt)}
              </span>
            </li>
          ))}
        </ul>
      </CardContent>
    </Card>
  )
}

export function DownloadsPage() {
  const search = useSearch({ from: "/downloads" })
  const navigate = useNavigate({ from: "/downloads" })
  const user = useCurrentUser()
  const admin = user.role === "admin"
  const approvals = useApprovals(admin)
  const pending = approvals.data?.items.length ?? 0
  const tab =
    search.tab === "approvals" && !admin ? "queue" : (search.tab ?? "queue")
  const { queue, failed, loading, downloadsEnabled } = useContent()

  return (
    <>
      <PageHeader
        title="Downloads"
        description="Lossless FLAC from TIDAL, tagged and filed into Plex. Paced to stay under the daily caps."
      >
        <SearchTidalButton />
      </PageHeader>
      {!loading && !downloadsEnabled && <DownloadsOffNotice />}
      <Tabs
        value={tab}
        onValueChange={(value) =>
          void navigate({ search: { tab: value as DownloadTab } })
        }
        className="gap-5"
      >
        <TabsList>
          <TabsTrigger value="queue">
            Queue
            {queue.length > 0 && (
              <span className="text-xs text-muted-foreground tabular-nums">
                {queue.length}
              </span>
            )}
          </TabsTrigger>
          <TabsTrigger value="history">History</TabsTrigger>
          <TabsTrigger value="failed">
            Failed
            {failed.length > 0 && (
              <span className="text-xs text-muted-foreground tabular-nums">
                {failed.length}
              </span>
            )}
          </TabsTrigger>
          {admin && (
            <TabsTrigger value="approvals">
              Approvals
              {pending > 0 && (
                <Badge
                  variant="warning"
                  className="h-4 min-w-4 px-1 text-[0.65rem] tabular-nums"
                >
                  {pending}
                  <span className="sr-only"> waiting</span>
                </Badge>
              )}
            </TabsTrigger>
          )}
        </TabsList>
        <TabsContent value="queue">
          {loading ? (
            <ListSkeleton />
          ) : queue.length ? (
            <Card>
              <CardContent>
                <ul className="flex flex-col divide-y">
                  {queue.map((item) => (
                    <QueueRow key={item.id} item={item} />
                  ))}
                </ul>
              </CardContent>
            </Card>
          ) : (
            <EmptyState
              icon={Download}
              title="Queue is empty"
              description="Requested albums and new releases wait here while they download."
            >
              <SearchTidalButton variant="outline" />
            </EmptyState>
          )}
        </TabsContent>
        <TabsContent value="history">
          {loading ? <ListSkeleton /> : <HistoryList />}
        </TabsContent>
        <TabsContent value="failed">
          {loading ? <ListSkeleton /> : <FailedList items={failed} />}
        </TabsContent>
        {admin && (
          <TabsContent value="approvals">
            <ApprovalsList />
          </TabsContent>
        )}
      </Tabs>
    </>
  )
}
