import * as React from "react"
import {
  Check,
  CircleAlert,
  CopyCheck,
  Info,
  Layers,
  Tags,
  TriangleAlert,
  X,
} from "lucide-react"

import type { MetaReviewItem } from "@/api"
import { EmptyState } from "@/components/empty-state"
import { ReviewValue } from "@/components/review-value"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from "@/components/ui/alert-dialog"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { RadioGroup, RadioGroupItem } from "@/components/ui/radio-group"
import { Skeleton } from "@/components/ui/skeleton"
import { Spinner } from "@/components/ui/spinner"
import { useServerSettings } from "@/hooks/use-monitoring"
import {
  useApplyDrift,
  useBulkApplyDrift,
  inlineReviewError,
  useDismissReview,
  useKeepDuplicate,
  useReviewCounts,
  useReviewItems,
} from "@/hooks/use-review"
import { timeAgo } from "@/lib/format"
import {
  canKeep,
  defaultKeep,
  isActionable,
  isLossless,
  qualityLabel,
  recommendedCopy,
  reviewLabel,
  reviewSourceLabel,
  reviewSubject,
} from "@/lib/review"
import { cn } from "@/lib/utils"

/** Fallback when settings haven't loaded (the server default). */
const RECYCLE_DAYS = 14

function SectionHeading({
  id,
  title,
  description,
  count,
  children,
}: {
  id: string
  title: string
  description: string
  count: number | undefined
  children?: React.ReactNode
}) {
  return (
    <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
      <div className="flex min-w-0 flex-col gap-0.5">
        <div className="flex items-center gap-2">
          <h2 id={id} className="text-base font-semibold">
            {title}
          </h2>
          {count !== undefined && count > 0 && (
            <Badge variant="secondary" className="tabular-nums">
              {count}
              <span className="sr-only"> open</span>
            </Badge>
          )}
        </div>
        <p className="text-sm text-muted-foreground">{description}</p>
      </div>
      {children}
    </div>
  )
}

function ListSkeleton() {
  return (
    <ul className="flex flex-col gap-2" aria-hidden>
      {Array.from({ length: 2 }, (_, i) => (
        <li key={i}>
          <Skeleton className="h-28 rounded-xl" />
        </li>
      ))}
    </ul>
  )
}

function MoreButton({
  pending,
  onClick,
}: {
  pending: boolean
  onClick: () => void
}) {
  return (
    <div className="flex justify-center">
      <Button variant="outline" disabled={pending} onClick={onClick}>
        {pending && <Spinner data-icon="inline-start" />}
        Show more
      </Button>
    </div>
  )
}

/* ---------------------------------------------------------------- drift */

/** A row action's error the server wants shown in place (409, 502). */
function RowError({ error }: { error: unknown }) {
  const message = inlineReviewError(error)
  if (!message) return null
  return (
    <p
      role="alert"
      className="flex items-start gap-2 rounded-lg bg-destructive/10 px-3 py-2 text-sm text-destructive dark:bg-destructive/20"
    >
      <CircleAlert aria-hidden className="mt-0.5 size-4 shrink-0" />
      {message}
    </p>
  )
}

function DriftRow({
  item,
  selected,
  onSelect,
  busy,
}: {
  item: MetaReviewItem
  selected: boolean
  onSelect: (checked: boolean) => void
  busy: boolean
}) {
  const apply = useApplyDrift()
  const dismiss = useDismissReview()
  const subject = reviewSubject(item)
  const label = reviewLabel(item)
  const checkboxId = `drift-${item.id}`
  const pending = apply.isPending || dismiss.isPending || busy
  const actionable = isActionable(item)
  const source = reviewSourceLabel(item.source)
  // Informational values aren't proposals: an empty one is just not set.
  const otherRole = actionable ? "proposed" : "current"

  return (
    <li
      className="flex flex-col gap-3 rounded-xl bg-card p-4 text-card-foreground ring-1 ring-foreground/10"
      aria-label={`${item.field ?? "Tag"}: ${subject.title}`}
    >
      <div className="flex items-start gap-3">
        {actionable ? (
          <Checkbox
            id={checkboxId}
            checked={selected}
            onCheckedChange={(v) => onSelect(v === true)}
            disabled={pending}
            aria-label={`Select ${label}`}
            className="mt-0.5"
          />
        ) : (
          <Info
            aria-hidden
            className="mt-0.5 size-4 shrink-0 text-muted-foreground"
          />
        )}
        <div className="min-w-0 flex-1">
          <p className="text-sm font-medium break-words">
            <span className="text-muted-foreground">{item.field}</span>
            <span aria-hidden className="text-muted-foreground">
              {" · "}
            </span>
            {subject.title}
          </p>
          {subject.context && (
            <p className="mt-0.5 truncate text-xs text-muted-foreground">
              {subject.context}
            </p>
          )}
        </div>
        <div className="flex shrink-0 flex-wrap justify-end gap-1">
          {!actionable && <Badge variant="secondary">For information</Badge>}
          <Badge variant="outline">{source}</Badge>
        </div>
      </div>
      <dl className="grid gap-2 sm:grid-cols-2 sm:pl-7">
        <div className="flex min-w-0 flex-col gap-1 rounded-lg bg-muted px-3 py-2">
          <dt className="text-xs text-muted-foreground">
            {actionable ? "Current" : "In your library"}
          </dt>
          <dd className="text-sm">
            <ReviewValue
              type={item.value_type}
              value={item.current}
              role="current"
            />
          </dd>
        </div>
        <div
          className={cn(
            "flex min-w-0 flex-col gap-1 rounded-lg px-3 py-2 ring-1",
            actionable ? "ring-primary/50" : "ring-border"
          )}
        >
          <dt className="text-xs text-muted-foreground">
            {actionable ? `Proposed by ${source}` : `On ${source}`}
          </dt>
          <dd className="text-sm font-medium">
            <ReviewValue
              type={item.value_type}
              value={item.proposed}
              role={otherRole}
            />
          </dd>
        </div>
      </dl>
      <div className="sm:pl-7">
        <RowError error={apply.error} />
      </div>
      <div className="flex flex-wrap items-center justify-end gap-2">
        <span className="mr-auto text-xs text-muted-foreground sm:pl-7">
          {actionable
            ? `Found ${timeAgo(new Date(item.created_at))}`
            : `Nothing to apply. Found ${timeAgo(new Date(item.created_at))}`}
        </span>
        <Button
          variant="ghost"
          size="sm"
          disabled={pending}
          onClick={() => dismiss.mutate({ id: item.id, label })}
          aria-label={`Dismiss ${label}`}
        >
          {dismiss.isPending ? (
            <Spinner data-icon="inline-start" />
          ) : (
            <X data-icon="inline-start" />
          )}
          Dismiss
        </Button>
        {actionable && (
          <Button
            size="sm"
            disabled={pending}
            onClick={() => apply.mutate({ id: item.id, label })}
            aria-label={`Apply ${label}`}
          >
            {apply.isPending ? (
              <Spinner data-icon="inline-start" />
            ) : (
              <Check data-icon="inline-start" />
            )}
            Apply
          </Button>
        )}
      </div>
    </li>
  )
}

function TagDifferences({ count }: { count: number | undefined }) {
  const items = useReviewItems("drift", true)
  const bulk = useBulkApplyDrift()
  const [selected, setSelected] = React.useState<Set<number>>(new Set())
  const rows = React.useMemo(() => items.data ?? [], [items.data])

  // Only actionable rows can be selected; forget selections that have left
  // the list (applied, dismissed) or stopped being actionable.
  const visible = React.useMemo(
    () => new Set(rows.filter(isActionable).map((r) => r.id)),
    [rows]
  )
  const chosen = [...selected].filter((id) => visible.has(id))
  const all = visible.size > 0 && chosen.length === visible.size
  const some = chosen.length > 0 && !all

  const toggle = (id: number, on: boolean) =>
    setSelected((prev) => {
      const next = new Set(prev)
      if (on) next.add(id)
      else next.delete(id)
      return next
    })

  return (
    <section aria-labelledby="review-drift" className="flex flex-col gap-4">
      <SectionHeading
        id="review-drift"
        title="Tag differences"
        description="Tags that differ from their source and weren't set to fix themselves."
        count={count}
      >
        {visible.size > 0 && (
          <div className="flex flex-wrap items-center gap-3">
            <label className="flex items-center gap-2 text-sm">
              <Checkbox
                checked={all ? true : some ? "indeterminate" : false}
                onCheckedChange={(v) =>
                  setSelected(v === true ? new Set(visible) : new Set())
                }
                disabled={bulk.isPending}
              />
              Select all
            </label>
            <Button
              size="sm"
              disabled={!chosen.length || bulk.isPending}
              onClick={() =>
                bulk.mutate(chosen, { onSettled: () => setSelected(new Set()) })
              }
            >
              {bulk.isPending ? (
                <Spinner data-icon="inline-start" />
              ) : (
                <CopyCheck data-icon="inline-start" />
              )}
              Apply selected
              <span className="tabular-nums">({chosen.length})</span>
            </Button>
          </div>
        )}
      </SectionHeading>
      {items.isPending ? (
        <ListSkeleton />
      ) : items.isError ? (
        <p role="alert" className="text-sm text-destructive">
          Couldn't load tag differences: {items.error.message}
        </p>
      ) : rows.length === 0 ? (
        <EmptyState
          icon={Tags}
          title="Tags match their sources"
          description="When a tag drifts from MusicBrainz, TIDAL or the Cover Art Archive and isn't set to fix itself, it waits here."
          className="p-6"
        />
      ) : (
        <>
          <ul className="flex flex-col gap-2">
            {rows.map((item) => (
              <DriftRow
                key={item.id}
                item={item}
                selected={selected.has(item.id)}
                onSelect={(on) => toggle(item.id, on)}
                busy={bulk.isPending && selected.has(item.id)}
              />
            ))}
          </ul>
          {items.hasNextPage && (
            <MoreButton
              pending={items.isFetchingNextPage}
              onClick={() => void items.fetchNextPage()}
            />
          )}
        </>
      )}
    </section>
  )
}

/* ----------------------------------------------------------- duplicates */

function DuplicateGroup({
  item,
  recycleDays,
}: {
  item: MetaReviewItem
  recycleDays: number
}) {
  const keep = useKeepDuplicate()
  const dismiss = useDismissReview()
  const [picked, setPicked] = React.useState(() => defaultKeep(item))
  const subject = reviewSubject(item)
  const label = reviewLabel(item)
  const headingId = `dupe-${item.id}`
  // After a refetch the picked copy may have gone missing: pick again.
  const kept = item.candidates.find((c) => c.track_id === picked && canKeep(c))
  const choice = kept?.track_id ?? null
  const others = item.candidates.filter((c) => c.track_id !== choice)
  const recommended = recommendedCopy(item)
  const pending = keep.isPending || dismiss.isPending
  const noteId = `${headingId}-note`

  return (
    <li
      aria-labelledby={headingId}
      className="flex flex-col gap-3 rounded-xl bg-card p-4 text-card-foreground ring-1 ring-foreground/10"
    >
      <div className="flex items-start gap-3">
        <div className="min-w-0 flex-1">
          <h3 id={headingId} className="text-sm font-medium break-words">
            {subject.title}
          </h3>
          {subject.context && (
            <p className="mt-0.5 truncate text-xs text-muted-foreground">
              {subject.context}
            </p>
          )}
        </div>
        <Badge variant="secondary" className="shrink-0 tabular-nums">
          {item.candidates.length} copies
        </Badge>
      </div>
      {item.ambiguous && (
        <p
          id={noteId}
          className="flex items-start gap-2 rounded-lg bg-warning/15 px-3 py-2 text-sm text-warning"
        >
          <TriangleAlert aria-hidden className="mt-0.5 size-4 shrink-0" />
          These may be different recordings. Check before keeping one.
        </p>
      )}
      <RadioGroup
        value={choice === null ? "" : String(choice)}
        onValueChange={(v) => setPicked(Number(v))}
        aria-label={`Copy of ${label} to keep`}
        aria-describedby={item.ambiguous ? noteId : undefined}
        disabled={pending}
        className="gap-2"
      >
        {item.candidates.map((c) => {
          const id = `${headingId}-${c.track_id}`
          const missing = !canKeep(c)
          const position = `${c.disc > 1 ? `${c.disc}-` : ""}${String(c.number).padStart(2, "0")}`
          return (
            <label
              key={c.track_id}
              htmlFor={id}
              className={cn(
                "flex items-start gap-3 rounded-lg px-3 py-2.5 ring-1 ring-border transition-colors has-data-[state=checked]:ring-primary",
                missing
                  ? "cursor-not-allowed bg-muted/50"
                  : "cursor-pointer hover:bg-accent hover:text-accent-foreground"
              )}
            >
              <RadioGroupItem
                id={id}
                value={String(c.track_id)}
                disabled={missing}
                className="mt-0.5"
              />
              <span className="flex min-w-0 flex-1 flex-col gap-1">
                <span className="flex flex-wrap items-center gap-x-2 gap-y-1 text-sm font-medium">
                  {c.album_title}
                  {c.track_id === recommended && (
                    <Badge variant="soft">Recommended</Badge>
                  )}
                  {!isLossless(c.quality) && (
                    <Badge variant="warning">Lossy</Badge>
                  )}
                  {missing && <Badge variant="destructive">File missing</Badge>}
                </span>
                <span className="text-xs text-muted-foreground">
                  {c.artist} · track {position}
                  {c.title !== subject.title && ` · ${c.title}`}
                </span>
                <span className="text-xs text-muted-foreground tabular-nums">
                  {qualityLabel(c.quality)}
                </span>
                <span className="font-mono text-xs break-all text-muted-foreground">
                  {c.path}
                </span>
              </span>
            </label>
          )
        })}
      </RadioGroup>
      <RowError error={keep.error} />
      <div className="flex flex-wrap items-center justify-end gap-2">
        <span className="mr-auto text-xs text-muted-foreground">
          Found {timeAgo(new Date(item.created_at))}
        </span>
        <Button
          variant="ghost"
          size="sm"
          disabled={pending}
          onClick={() => dismiss.mutate({ id: item.id, label })}
          aria-label={`Dismiss duplicates of ${label}`}
        >
          {dismiss.isPending ? (
            <Spinner data-icon="inline-start" />
          ) : (
            <X data-icon="inline-start" />
          )}
          Dismiss
        </Button>
        <AlertDialog>
          <AlertDialogTrigger asChild>
            <Button
              size="sm"
              disabled={pending || !kept}
              aria-label={`Keep the selected copy of ${label}`}
            >
              {keep.isPending ? (
                <Spinner data-icon="inline-start" />
              ) : (
                <Check data-icon="inline-start" />
              )}
              Keep selected
            </Button>
          </AlertDialogTrigger>
          <AlertDialogContent className="data-[size=default]:sm:max-w-md">
            <AlertDialogHeader>
              <AlertDialogTitle>
                Keep the {kept?.album_title} copy?
              </AlertDialogTitle>
              <AlertDialogDescription>
                The other{" "}
                {others.length === 1 ? "copy" : `${others.length} copies`} of “
                {subject.title}” move to the recycle folder for {recycleDays}{" "}
                days, then they're deleted for good. Until then you can restore
                them from there.
              </AlertDialogDescription>
            </AlertDialogHeader>
            <ul className="flex flex-col gap-1.5 text-sm">
              {others.map((c) => (
                <li key={c.track_id} className="flex min-w-0 flex-col">
                  <span>{c.album_title}</span>
                  <span className="text-xs text-muted-foreground">
                    {canKeep(c)
                      ? qualityLabel(c.quality)
                      : "File missing; only its library entry goes"}
                  </span>
                </li>
              ))}
            </ul>
            <AlertDialogFooter>
              <AlertDialogCancel>Cancel</AlertDialogCancel>
              <AlertDialogAction
                onClick={() =>
                  kept &&
                  keep.mutate({ id: item.id, keep: kept.track_id, label })
                }
              >
                Keep this copy
              </AlertDialogAction>
            </AlertDialogFooter>
          </AlertDialogContent>
        </AlertDialog>
      </div>
    </li>
  )
}

function Duplicates({ count }: { count: number | undefined }) {
  const items = useReviewItems("duplicate", true)
  const settings = useServerSettings(true)
  const recycleDays = settings.data?.recycle_days ?? RECYCLE_DAYS
  const rows = items.data ?? []
  return (
    <section aria-labelledby="review-dupes" className="flex flex-col gap-4">
      <SectionHeading
        id="review-dupes"
        title="Duplicates"
        description="The same recording in more than one edition, matched by ISRC and MusicBrainz ID. Pick the copy to keep."
        count={count}
      />
      {items.isPending ? (
        <ListSkeleton />
      ) : items.isError ? (
        <p role="alert" className="text-sm text-destructive">
          Couldn't load duplicates: {items.error.message}
        </p>
      ) : rows.length === 0 ? (
        <EmptyState
          icon={Layers}
          title="No duplicates"
          description="Each recording is in the library once. Copies found across editions show up here."
          className="p-6"
        />
      ) : (
        <>
          <ul className="flex flex-col gap-2">
            {rows.map((item) => (
              <DuplicateGroup
                key={item.id}
                item={item}
                recycleDays={recycleDays}
              />
            ))}
          </ul>
          {items.hasNextPage && (
            <MoreButton
              pending={items.isFetchingNextPage}
              onClick={() => void items.fetchNextPage()}
            />
          )}
        </>
      )}
    </section>
  )
}

/** Library > Review for admins (META-03, LIB-05). */
export function MetadataReview() {
  const counts = useReviewCounts(true)
  return (
    <>
      <TagDifferences count={counts.data?.drift} />
      <Duplicates count={counts.data?.duplicate} />
    </>
  )
}
