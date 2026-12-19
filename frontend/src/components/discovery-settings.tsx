import * as React from "react"
import { Save, ShieldCheck } from "lucide-react"

import {
  DISCOVERY_CAP_MAX,
  type DiscoveryPrefs,
  type DiscoveryPrefsPatch,
  type User,
} from "@/api"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardDescription,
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
import {
  Field,
  FieldContent,
  FieldDescription,
  FieldError,
  FieldGroup,
  FieldLabel,
} from "@/components/ui/field"
import { Input } from "@/components/ui/input"
import { Progress } from "@/components/ui/progress"
import { Skeleton } from "@/components/ui/skeleton"
import { Slider } from "@/components/ui/slider"
import { Spinner } from "@/components/ui/spinner"
import { Switch } from "@/components/ui/switch"
import {
  useDiscoveryPrefs,
  useMemberDiscoveryPrefs,
  useUpdateDiscoveryPrefs,
} from "@/hooks/use-discover"
import { parseWeeklyCap, scoreHint } from "@/lib/discover"
import { fieldErrors } from "@/lib/monitoring"

/**
 * DIS-07 preferences. `who` is null for your own ("you"), or the member's
 * first name when an admin edits someone else's.
 */
export function DiscoveryPrefsForm({
  prefs,
  idPrefix,
  who,
  onSave,
  saving,
  serverErrors,
}: {
  prefs: DiscoveryPrefs
  idPrefix: string
  who: string | null
  onSave: (patch: DiscoveryPrefsPatch) => void
  saving: boolean
  serverErrors: Record<string, string>
}) {
  const [autoAdd, setAutoAdd] = React.useState(prefs.auto_add)
  const [minScore, setMinScore] = React.useState(prefs.min_score)
  const [capText, setCapText] = React.useState(String(prefs.weekly_cap))
  const cap = parseWeeklyCap(capText)
  const capError =
    cap === undefined
      ? `Enter a whole number from 0 to ${DISCOVERY_CAP_MAX}.`
      : serverErrors.weekly_cap
  const patch: DiscoveryPrefsPatch = {}
  if (autoAdd !== prefs.auto_add) patch.auto_add = autoAdd
  if (minScore !== prefs.min_score) patch.min_score = minScore
  if (cap !== undefined && cap !== prefs.weekly_cap) patch.weekly_cap = cap
  const dirty = Object.keys(patch).length > 0
  const id = (name: string) => `${idPrefix}-${name}`
  const used = prefs.auto_adds_this_week
  const shownCap = prefs.weekly_cap

  return (
    <form
      className="flex flex-col gap-6"
      onSubmit={(e) => {
        e.preventDefault()
        if (dirty && cap !== undefined) onSave(patch)
      }}
    >
      <FieldGroup>
        <Field orientation="horizontal">
          <FieldContent>
            <FieldLabel htmlFor={id("auto-add")}>
              Auto-add strong picks
            </FieldLabel>
            <FieldDescription>
              {who === null ? "Your" : `${who}'s`} best recommendations join the
              library on their own, starting with their most popular album.
              They're monitored fully if{" "}
              {who === null ? "you keep" : `${who} keeps`} playing them.
            </FieldDescription>
          </FieldContent>
          <Switch
            id={id("auto-add")}
            checked={autoAdd}
            onCheckedChange={setAutoAdd}
          />
        </Field>

        <Field data-invalid={serverErrors.min_score ? true : undefined}>
          <div className="flex items-baseline justify-between gap-3">
            <FieldLabel id={id("min-score-label")}>Minimum score</FieldLabel>
            <output
              htmlFor={id("min-score")}
              className="font-mono text-sm font-medium tabular-nums"
              aria-live="polite"
            >
              {minScore}
            </output>
          </div>
          <Slider
            id={id("min-score")}
            min={0}
            max={100}
            step={1}
            value={[minScore]}
            onValueChange={([v]) => setMinScore(v ?? 0)}
            aria-labelledby={id("min-score-label")}
            aria-describedby={id("min-score-hint")}
            className="py-2"
          />
          <FieldDescription id={id("min-score-hint")}>
            Every pick scores 0 to 100 from how much{" "}
            {who === null ? "you play" : `${who} plays`} similar artists.
            Auto-add only takes picks at or above this. {scoreHint(minScore)}
          </FieldDescription>
          {serverErrors.min_score && (
            <FieldError>{serverErrors.min_score}</FieldError>
          )}
        </Field>

        <Field data-invalid={capError ? true : undefined}>
          <FieldLabel htmlFor={id("weekly-cap")}>Weekly cap</FieldLabel>
          <div>
            <Input
              id={id("weekly-cap")}
              inputMode="numeric"
              value={capText}
              onChange={(e) => setCapText(e.target.value)}
              aria-invalid={capError ? true : undefined}
              aria-describedby={id("weekly-cap-hint")}
              className="w-24 tabular-nums"
            />
          </div>
          <FieldDescription id={id("weekly-cap-hint")}>
            At most this many automatic adds a week, 0 to {DISCOVERY_CAP_MAX}.
          </FieldDescription>
          {capError && <FieldError>{capError}</FieldError>}
        </Field>

        <div className="flex flex-col gap-2 rounded-lg bg-muted/60 p-3">
          <p className="flex justify-between gap-3 text-sm">
            <span className="text-muted-foreground">Auto-added this week</span>
            <span className="font-medium tabular-nums">
              {used} of {shownCap}
            </span>
          </p>
          <Progress
            value={shownCap ? Math.min(100, (used / shownCap) * 100) : 0}
            aria-label={`Auto-added this week: ${used} of ${shownCap}`}
          />
        </div>

        {prefs.needs_approval && (
          <Alert>
            <ShieldCheck />
            <AlertTitle>
              {who === null
                ? "An admin approves your adds"
                : `An admin approves ${who}'s adds`}
            </AlertTitle>
            <AlertDescription>
              Auto-adds and adds from Discover wait in the approval queue before
              anything is monitored or downloaded.
            </AlertDescription>
          </Alert>
        )}
      </FieldGroup>

      <div className="flex justify-end">
        <Button type="submit" disabled={!dirty || cap === undefined || saving}>
          {saving ? (
            <Spinner data-icon="inline-start" />
          ) : (
            <Save data-icon="inline-start" />
          )}
          Save
        </Button>
      </div>
    </form>
  )
}

function PrefsSkeleton() {
  return (
    <div className="flex flex-col gap-4" aria-hidden>
      <Skeleton className="h-10" />
      <Skeleton className="h-16" />
      <Skeleton className="h-16" />
    </div>
  )
}

const prefsKey = (p: DiscoveryPrefs) =>
  `${p.auto_add}-${p.min_score}-${p.weekly_cap}-${p.auto_adds_this_week}-${p.needs_approval}`

/** Settings > Discovery, for everyone. */
export function DiscoveryCard() {
  const prefs = useDiscoveryPrefs()
  const update = useUpdateDiscoveryPrefs()
  const [errors, setErrors] = React.useState<Record<string, string>>({})

  return (
    <Card id="discovery" className="scroll-mt-6">
      <CardHeader>
        <CardTitle className="font-semibold">Discovery</CardTitle>
        <CardDescription>
          Let your strongest recommendations add themselves. Picks you add by
          hand from Discover aren't counted.
        </CardDescription>
      </CardHeader>
      <CardContent>
        {prefs.isPending ? (
          <PrefsSkeleton />
        ) : prefs.isError ? (
          <p role="alert" className="text-sm text-destructive">
            Couldn't load discovery settings: {prefs.error.message}
          </p>
        ) : (
          <DiscoveryPrefsForm
            key={prefsKey(prefs.data)}
            prefs={prefs.data}
            idPrefix="discovery"
            who={null}
            saving={update.isPending}
            serverErrors={errors}
            onSave={(patch) =>
              update.mutate(
                { patch },
                {
                  onSuccess: () => setErrors({}),
                  onError: (e) => setErrors(fieldErrors(e)),
                }
              )
            }
          />
        )}
      </CardContent>
    </Card>
  )
}

/** Admins (Users page): one member's discovery preferences. */
export function MemberDiscoveryDialog({
  user,
  open,
  onOpenChange,
}: {
  user: User
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  const prefs = useMemberDiscoveryPrefs(open ? user.id : null)
  const update = useUpdateDiscoveryPrefs()
  const [errors, setErrors] = React.useState<Record<string, string>>({})
  const first = user.name.split(" ")[0] ?? user.name

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[calc(100dvh-2rem)] overflow-y-auto sm:max-w-md">
        <DialogHeader>
          <DialogTitle>Discovery for {user.name}</DialogTitle>
          <DialogDescription>
            Auto-add settings for {first}'s recommendations.
          </DialogDescription>
        </DialogHeader>
        {prefs.isPending ? (
          <PrefsSkeleton />
        ) : prefs.isError ? (
          <p role="alert" className="text-sm text-destructive">
            Couldn't load {first}'s settings: {prefs.error.message}
          </p>
        ) : (
          <DiscoveryPrefsForm
            key={prefsKey(prefs.data)}
            prefs={prefs.data}
            idPrefix={`member-discovery-${user.id}`}
            who={first}
            saving={update.isPending}
            serverErrors={errors}
            onSave={(patch) =>
              update.mutate(
                { patch, memberId: user.id, name: user.name },
                {
                  onSuccess: () => {
                    setErrors({})
                    onOpenChange(false)
                  },
                  onError: (e) => setErrors(fieldErrors(e)),
                }
              )
            }
          />
        )}
      </DialogContent>
    </Dialog>
  )
}
