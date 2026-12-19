import * as React from "react"
import { Link, useNavigate, useSearch } from "@tanstack/react-router"
import { useQueryClient } from "@tanstack/react-query"
import {
  ChevronRight,
  CircleAlert,
  Clock3,
  Disc3,
  Download,
  ExternalLink,
  EyeOff,
  Headphones,
  Play,
  Plus,
  RefreshCw,
  RotateCcw,
  Sparkles,
  ThumbsDown,
  Unplug,
} from "lucide-react"

import {
  SNOOZE_DAYS,
  useCurrentUser,
  type DiscoverFeed,
  type DiscoverFeedback,
  type DiscoverItem,
  type DiscoverQuery,
  type DiscoverRefreshScope,
} from "@/api"
import { EmptyState } from "@/components/empty-state"
import { PageHeader } from "@/components/page-header"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardFooter,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Progress } from "@/components/ui/progress"
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Skeleton } from "@/components/ui/skeleton"
import { Spinner } from "@/components/ui/spinner"
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group"
import {
  useDiscoverAdd,
  useDiscoverFeed,
  useDiscoverFeedback,
  useDiscoverGrab,
  useHideRecommendation,
  useRefreshDiscover,
  useRestoreFeedback,
} from "@/hooks/use-discover"
import { libraryKeys, useLibraryClient } from "@/hooks/use-library"
import { useHouseholdUsers } from "@/hooks/use-monitoring"
import {
  discoverConflict,
  discoverSourceLabel,
  emptyFeedReason,
} from "@/lib/discover"
import { formatDate, initials, timeAgo } from "@/lib/format"
import { jobState } from "@/lib/library"
import { cn } from "@/lib/utils"

/** `/discover?scope=household` or (admins) `?scope=user&person=3`. */
export interface DiscoverSearch {
  scope?: "me" | "household" | "user"
  person?: number
}

export function validateDiscoverSearch(
  s: Record<string, unknown>
): DiscoverSearch {
  const person = Number(s.person)
  const scope = ["me", "household", "user"].includes(String(s.scope))
    ? (s.scope as DiscoverSearch["scope"])
    : undefined
  return {
    scope,
    person:
      Number.isInteger(person) && person > 0 && scope === "user"
        ? person
        : undefined,
  }
}

const TOP_TRACKS = 3

function ArtistImage({ item }: { item: DiscoverItem }) {
  return (
    <Avatar className="size-16 rounded-lg after:rounded-lg sm:size-20">
      {item.image && (
        <AvatarImage src={item.image} alt="" className="rounded-lg" />
      )}
      <AvatarFallback className="rounded-lg text-lg font-semibold">
        {initials(item.name)}
      </AvatarFallback>
    </Avatar>
  )
}

/** A full-height action button for the card's bottom tray (UI-05). */
function TrayButton({
  icon: Icon,
  label,
  busy,
  ...props
}: React.ComponentProps<typeof Button> & {
  icon: React.ComponentType
  label: string
  busy?: boolean
}) {
  return (
    <Button
      variant="ghost"
      className="h-auto min-h-14 flex-col gap-1 px-1.5 py-2 text-xs leading-tight whitespace-normal"
      {...props}
    >
      {busy ? <Spinner /> : <Icon />}
      {label}
    </Button>
  )
}

function RecommendationCard({
  item,
  canHide,
  admin,
}: {
  item: DiscoverItem
  /** Later / Not interested only on your own feeds. */
  canHide: boolean
  admin: boolean
}) {
  const add = useDiscoverAdd()
  const grab = useDiscoverGrab()
  const hide = useHideRecommendation()
  const busy = add.isPending || grab.isPending
  const noAlbum = grab.data?.status === "no_album"
  const conflict = grab.isError ? discoverConflict(grab.error) : null
  const titleId = `rec-${item.artist_key}`

  return (
    <Card className="h-full" aria-labelledby={titleId} role="article">
      <CardHeader>
        <div className="flex items-start gap-3">
          <ArtistImage item={item} />
          <div className="flex min-w-0 flex-1 flex-col gap-1.5">
            <div className="flex items-start justify-between gap-2">
              <CardTitle className="min-w-0 text-base leading-snug font-semibold break-words">
                <h2 id={titleId}>{item.name}</h2>
              </CardTitle>
              <Badge variant="soft" className="tabular-nums">
                Score {item.score}
              </Badge>
            </div>
            {item.genres.length > 0 && (
              <ul className="flex flex-wrap gap-1" aria-label="Genres">
                {item.genres.map((g) => (
                  <li key={g}>
                    <Badge variant="outline">{g}</Badge>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </div>
      </CardHeader>

      <CardContent className="flex flex-1 flex-col gap-3">
        <p className="text-sm text-muted-foreground">{item.explanation}</p>

        {item.top_tracks.length > 0 && (
          <ol
            className="-mx-2 flex flex-col"
            aria-label={`Top tracks by ${item.name}`}
          >
            {item.top_tracks.slice(0, TOP_TRACKS).map((t) => (
              <li key={t.title}>
                <a
                  href={t.url}
                  target="_blank"
                  rel="noreferrer noopener"
                  className="flex min-h-10 items-center gap-2.5 rounded-md px-2 text-sm transition-colors outline-none hover:bg-muted focus-visible:ring-3 focus-visible:ring-ring/50"
                >
                  <Play
                    className="size-3.5 shrink-0 text-muted-foreground"
                    aria-hidden
                  />
                  <span className="min-w-0 flex-1 truncate">{t.title}</span>
                  <span className="sr-only">(opens TIDAL)</span>
                </a>
              </li>
            ))}
          </ol>
        )}

        <div className="mt-auto flex flex-wrap items-center justify-between gap-2">
          <ul
            className="flex flex-wrap items-center gap-1"
            aria-label="Picked using"
          >
            {item.sources.map((s) => (
              <li key={s}>
                <Badge variant="secondary">{discoverSourceLabel(s)}</Badge>
              </li>
            ))}
          </ul>
          {item.tidal_url && (
            <Button asChild variant="outline" size="sm" className="h-9">
              <a
                href={item.tidal_url}
                target="_blank"
                rel="noreferrer noopener"
              >
                Open in TIDAL
                <ExternalLink data-icon="inline-end" />
              </a>
            </Button>
          )}
        </div>

        {noAlbum && (
          <Alert>
            <Disc3 />
            <AlertTitle>No album to grab</AlertTitle>
            <AlertDescription>
              TIDAL has no full album by {item.name} yet. Add &amp; monitor to
              catch the next one.
            </AlertDescription>
          </Alert>
        )}
        {conflict?.tidal && (
          <Alert variant="destructive">
            <Unplug />
            <AlertTitle>{conflict.detail}</AlertTitle>
            {admin && (
              <AlertDescription>
                <Link
                  to="/settings"
                  className="font-medium underline underline-offset-4"
                >
                  Open settings
                </Link>
              </AlertDescription>
            )}
          </Alert>
        )}
        {conflict && !conflict.tidal && (
          <Alert>
            <CircleAlert />
            <AlertTitle>Can't grab {item.name} yet</AlertTitle>
            <AlertDescription>{conflict.detail}</AlertDescription>
          </Alert>
        )}
      </CardContent>

      <CardFooter className="mt-auto flex-col items-stretch gap-2">
        <Button
          className="h-11 w-full"
          disabled={busy}
          onClick={() => add.mutate(item)}
        >
          {add.isPending ? (
            <Spinner data-icon="inline-start" />
          ) : (
            <Plus data-icon="inline-start" />
          )}
          Add &amp; monitor
        </Button>
        <div
          className={cn("grid gap-1", canHide ? "grid-cols-3" : "grid-cols-1")}
        >
          <TrayButton
            icon={Download}
            label="Grab one album"
            busy={grab.isPending}
            disabled={busy || noAlbum}
            onClick={() => grab.mutate(item)}
          />
          {canHide && (
            <>
              <TrayButton
                icon={Clock3}
                label="Later"
                aria-label={`Later: hide ${item.name} for ${SNOOZE_DAYS} days`}
                disabled={busy}
                onClick={() => hide(item, "snoozed")}
              />
              <TrayButton
                icon={ThumbsDown}
                label="Not interested"
                aria-label={`Not interested in ${item.name}`}
                disabled={busy}
                onClick={() => hide(item, "dismissed")}
              />
            </>
          )}
        </div>
      </CardFooter>
    </Card>
  )
}

function FeedSkeleton() {
  return (
    <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-3" aria-hidden>
      {[0, 1, 2].map((i) => (
        <Skeleton key={i} className="h-96 rounded-xl" />
      ))}
    </div>
  )
}

function feedbackLabel(f: DiscoverFeedback) {
  if (f.kind === "dismissed") return "Not interested"
  return f.until ? `Later, until ${formatDate(new Date(f.until))}` : "Later"
}

function HiddenArtistsDialog({
  open,
  onOpenChange,
  items,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  items: DiscoverFeedback[]
}) {
  const restore = useRestoreFeedback()
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[calc(100dvh-2rem)] overflow-y-auto sm:max-w-md">
        <DialogHeader>
          <DialogTitle>Hidden artists</DialogTitle>
          <DialogDescription>
            Artists you skipped. Restore one to let it come back in your picks.
          </DialogDescription>
        </DialogHeader>
        {items.length === 0 ? (
          <p className="py-6 text-center text-sm text-muted-foreground">
            Nothing hidden.
          </p>
        ) : (
          <ul className="flex flex-col divide-y" aria-label="Hidden artists">
            {items.map((f) => {
              const pending =
                restore.isPending &&
                restore.variables?.artistKey === f.artist_key
              return (
                <li
                  key={f.artist_key}
                  className="flex items-center gap-3 py-2.5 first:pt-0 last:pb-0"
                >
                  <Avatar className="size-9">
                    <AvatarFallback className="text-xs font-semibold">
                      {initials(f.name)}
                    </AvatarFallback>
                  </Avatar>
                  <div className="min-w-0 flex-1">
                    <p className="truncate font-medium">{f.name}</p>
                    <p className="text-xs text-muted-foreground">
                      {feedbackLabel(f)}
                    </p>
                  </div>
                  <Button
                    variant="outline"
                    className="h-10 sm:h-8"
                    disabled={pending}
                    aria-label={`Restore ${f.name}`}
                    onClick={() =>
                      restore.mutate({ artistKey: f.artist_key, name: f.name })
                    }
                  >
                    {pending ? (
                      <Spinner data-icon="inline-start" />
                    ) : (
                      <RotateCcw data-icon="inline-start" />
                    )}
                    Restore
                  </Button>
                </li>
              )
            })}
          </ul>
        )}
      </DialogContent>
    </Dialog>
  )
}

/**
 * The feed is the source of truth for refreshes: `refreshing` and
 * `refresh_job` (it polls while refreshing). /api/jobs can't be used:
 * household refreshes have no owner, so members never see them there.
 */
function useFeedRefresh(
  scope: DiscoverRefreshScope | null,
  feed: DiscoverFeed | undefined
) {
  const refresh = useRefreshDiscover()
  const { mode, userId } = useLibraryClient()
  const queryClient = useQueryClient()
  const serverRefreshing = Boolean(feed?.refreshing)
  const job = feed?.refresh_job ?? null
  const active =
    job !== null && ["queued", "running"].includes(jobState(job.status))

  // A finished refresh may have auto-added picks: refresh what that touches.
  const was = React.useRef(serverRefreshing)
  React.useEffect(() => {
    if (was.current && !serverRefreshing) {
      for (const key of [
        libraryKeys.discover,
        libraryKeys.library,
        libraryKeys.jobs,
        libraryKeys.approvals,
      ]) {
        void queryClient.invalidateQueries({ queryKey: key(mode, userId) })
      }
    }
    was.current = serverRefreshing
  }, [serverRefreshing, queryClient, mode, userId])

  return {
    start: () => scope && refresh.mutate(scope),
    // The mutation stays pending until the feed has been re-read.
    refreshing: serverRefreshing || refresh.isPending,
    progress: serverRefreshing && active ? job.progress : null,
  }
}

export function DiscoverPage() {
  const user = useCurrentUser()
  const admin = user.role === "admin"
  const search: DiscoverSearch = useSearch({ from: "/discover" })
  const navigate = useNavigate({ from: "/discover" })
  const users = useHouseholdUsers(admin)
  const [hiddenOpen, setHiddenOpen] = React.useState(false)

  // Members can't look at one person; fall back to their own picks.
  const scope: DiscoverQuery["scope"] =
    search.scope === "user" && (!admin || !search.person)
      ? "me"
      : (search.scope ?? "me")
  const person = scope === "user" ? search.person : undefined
  const others = (users.data ?? []).filter((u) => u.id !== user.id)
  const personName = others.find((u) => u.id === person)?.name
  const personFirst = personName?.split(" ")[0] ?? "This person"

  const set = (patch: Partial<DiscoverSearch>) =>
    void navigate({
      search: (prev: DiscoverSearch) => ({ ...prev, ...patch }),
      replace: true,
    })

  const query: DiscoverQuery =
    scope === "user" ? { scope, user_id: person } : { scope }
  const feed = useDiscoverFeed(query)
  const feedback = useDiscoverFeedback()
  const hidden = feedback.data?.items ?? []
  const refreshScope: DiscoverRefreshScope | null =
    scope === "user" ? null : scope
  const refresh = useFeedRefresh(refreshScope, feed.data)
  const refreshing = refresh.refreshing
  const computedAt = feed.data?.computed_at
    ? new Date(feed.data.computed_at)
    : null

  const description =
    scope === "household"
      ? "A blend of everyone's listening: artists the household doesn't own yet."
      : scope === "user"
        ? `Artists ${personFirst} doesn't own yet, picked from ${personFirst}'s listening.`
        : "Artists you don't own yet, picked from what you've been playing."

  const refreshButton = refreshScope && (
    <Button
      variant="outline"
      className="h-10 sm:h-8"
      disabled={refreshing}
      onClick={refresh.start}
    >
      <RefreshCw
        data-icon="inline-start"
        className={cn(refreshing && "animate-spin motion-reduce:animate-none")}
      />
      {refreshing ? "Refreshing…" : "Refresh"}
    </Button>
  )

  let body: React.ReactNode
  if (feed.isPending) body = <FeedSkeleton />
  else if (feed.isError) {
    body = (
      <Alert variant="destructive">
        <CircleAlert />
        <AlertTitle>Couldn't load recommendations</AlertTitle>
        <AlertDescription>{feed.error.message}</AlertDescription>
      </Alert>
    )
  } else if (feed.data.items.length === 0) {
    const whose =
      scope === "household"
        ? "the household's"
        : scope === "user"
          ? `${personFirst}'s`
          : "your"
    if (refreshing) body = <FeedSkeleton />
    else {
      const reason = emptyFeedReason(
        feed.data,
        scope === "user" ? 0 : hidden.length
      )
      body =
        reason === "not_computed" ? (
          <EmptyState
            icon={Sparkles}
            title="No recommendations yet"
            description={`Picks are worked out every night from ${whose} listening.${
              refreshScope ? " Refresh to work them out now." : ""
            }`}
          >
            {refreshButton}
          </EmptyState>
        ) : reason === "no_history" ? (
          <EmptyState
            icon={Headphones}
            title="Not enough listening history"
            description={`Discover needs more plays to go on. Picks show up once ${whose} history from Plex, Plexamp or an import builds up.`}
          >
            <Button asChild variant="outline" className="h-10 sm:h-8">
              <Link to="/settings" hash="listening">
                Set up listening
                <ChevronRight data-icon="inline-end" />
              </Link>
            </Button>
          </EmptyState>
        ) : (
          <EmptyState
            icon={EyeOff}
            title="You've hidden everything for now"
            description="Every pick here is hidden. Restore an artist, or refresh for new picks."
          >
            <Button
              variant="outline"
              className="h-10 sm:h-8"
              onClick={() => setHiddenOpen(true)}
            >
              <EyeOff data-icon="inline-start" />
              Hidden artists
            </Button>
            {refreshButton}
          </EmptyState>
        )
    }
  } else {
    body = (
      <ul
        className="grid gap-4 transition-opacity data-[stale=true]:opacity-60 sm:grid-cols-2 xl:grid-cols-3"
        data-stale={feed.isPlaceholderData}
        aria-busy={feed.isPlaceholderData}
        aria-label="Recommendations"
      >
        {feed.data.items.map((item) => (
          <li key={item.artist_key}>
            <RecommendationCard
              item={item}
              canHide={scope !== "user"}
              admin={admin}
            />
          </li>
        ))}
      </ul>
    )
  }

  return (
    <>
      <PageHeader title="Discover" description={description}>
        <div className="flex w-full flex-wrap items-center gap-2 sm:w-auto">
          <ToggleGroup
            type="single"
            variant="outline"
            value={scope === "user" ? "" : scope}
            onValueChange={(v) =>
              v && set({ scope: v as "me" | "household", person: undefined })
            }
            aria-label="Whose picks"
          >
            <ToggleGroupItem value="me" className="h-10 sm:h-8">
              For you
            </ToggleGroupItem>
            <ToggleGroupItem value="household" className="h-10 sm:h-8">
              Household
            </ToggleGroupItem>
          </ToggleGroup>
          {admin && others.length > 0 && (
            <Select
              value={person ? String(person) : ""}
              onValueChange={(v) => set({ scope: "user", person: Number(v) })}
            >
              <SelectTrigger
                aria-label="One person's picks"
                className="min-w-0 flex-1 data-[size=default]:h-10 sm:w-44 sm:flex-none sm:data-[size=default]:h-8"
              >
                <SelectValue placeholder="One person…" />
              </SelectTrigger>
              <SelectContent>
                <SelectGroup>
                  {others.map((u) => (
                    <SelectItem key={u.id} value={String(u.id)}>
                      {u.name}
                    </SelectItem>
                  ))}
                </SelectGroup>
              </SelectContent>
            </Select>
          )}
        </div>
      </PageHeader>

      <div className="flex flex-col gap-2">
        <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-2">
          <p className="text-sm text-muted-foreground" aria-live="polite">
            {refreshing
              ? "Working out new picks…"
              : computedAt
                ? `Updated ${timeAgo(computedAt)}`
                : "Not worked out yet"}
          </p>
          <div className="flex items-center gap-2">
            <Button
              variant="ghost"
              className="h-10 sm:h-8"
              onClick={() => setHiddenOpen(true)}
            >
              <EyeOff data-icon="inline-start" />
              Hidden artists
              {hidden.length > 0 && (
                <Badge variant="secondary" className="tabular-nums">
                  {hidden.length}
                </Badge>
              )}
            </Button>
            {refreshButton}
          </div>
        </div>
        {refreshing && refresh.progress !== null && (
          <Progress
            value={refresh.progress}
            aria-label="Refreshing recommendations"
          />
        )}
        {scope === "user" && (
          <p className="text-xs text-muted-foreground">
            Viewing {personFirst}'s picks. Later and Not interested only apply
            to your own feeds.
          </p>
        )}
      </div>

      {body}

      <HiddenArtistsDialog
        open={hiddenOpen}
        onOpenChange={setHiddenOpen}
        items={hidden}
      />
    </>
  )
}
