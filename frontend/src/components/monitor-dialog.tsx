import * as React from "react"
import { Check, Eye, Plus } from "lucide-react"

import { RELEASE_TYPES, type MonitorPolicy, type ReleaseType } from "@/api"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import {
  Field,
  FieldContent,
  FieldDescription,
  FieldError,
  FieldLabel,
  FieldLegend,
  FieldSet,
  FieldTitle,
} from "@/components/ui/field"
import { RadioGroup, RadioGroupItem } from "@/components/ui/radio-group"
import { Spinner } from "@/components/ui/spinner"
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group"
import { useUpdateArtist } from "@/hooks/use-monitoring"
import {
  DEFAULT_RELEASE_TYPES,
  isMonitorPolicy,
  POLICY_OPTIONS,
  releaseTypeLabel,
} from "@/lib/monitoring"

export interface MonitorTarget {
  /** Library artist id (PATCH /api/artists/{id}). */
  id: number
  name: string
  monitored: boolean
  policy: string | null
  releaseTypes?: ReleaseType[]
}

/** The policy and release-type choices, shared by monitor and add dialogs. */
export function MonitorFields({
  slug,
  policy,
  onPolicyChange,
  types,
  onTypesChange,
}: {
  /** Unique per dialog: prefixes the radio ids. */
  slug: string
  policy: MonitorPolicy
  onPolicyChange: (policy: MonitorPolicy) => void
  types: ReleaseType[]
  onTypesChange: (types: ReleaseType[]) => void
}) {
  const noTypes = types.length === 0
  return (
    <>
      <FieldSet>
        <FieldLegend variant="label">Policy</FieldLegend>
        <RadioGroup
          value={policy}
          onValueChange={(v) => isMonitorPolicy(v) && onPolicyChange(v)}
          aria-label="Policy"
        >
          {POLICY_OPTIONS.map((option) => {
            const id = `${slug}-${option.value}`
            return (
              <FieldLabel key={option.value} htmlFor={id}>
                <Field orientation="horizontal">
                  <FieldContent>
                    <FieldTitle>{option.label}</FieldTitle>
                    <FieldDescription>{option.description}</FieldDescription>
                  </FieldContent>
                  <RadioGroupItem value={option.value} id={id} />
                </Field>
              </FieldLabel>
            )
          })}
        </RadioGroup>
      </FieldSet>
      <FieldSet data-invalid={noTypes || undefined}>
        <FieldLegend variant="label">Release types</FieldLegend>
        <FieldDescription>
          Album, EP and single are on by default.
        </FieldDescription>
        <ToggleGroup
          type="multiple"
          variant="outline"
          size="sm"
          spacing={2}
          value={types}
          onValueChange={(v) => onTypesChange(v as ReleaseType[])}
          aria-label="Release types"
          aria-invalid={noTypes || undefined}
          className="flex-wrap"
        >
          {RELEASE_TYPES.map((type) => (
            <ToggleGroupItem
              key={type}
              value={type}
              aria-label={releaseTypeLabel(type)}
            >
              {types.includes(type) && <Check data-icon="inline-start" />}
              {releaseTypeLabel(type)}
            </ToggleGroupItem>
          ))}
        </ToggleGroup>
        {noTypes && <FieldError>Pick at least one release type.</FieldError>}
      </FieldSet>
    </>
  )
}

/** LIB-02: monitor or not, a policy and which release types count. */
export function MonitorDialog({
  artist,
  open,
  onOpenChange,
}: {
  artist: MonitorTarget
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  const update = useUpdateArtist()
  const [policy, setPolicy] = React.useState<MonitorPolicy>(
    isMonitorPolicy(artist.policy) ? artist.policy : "all"
  )
  const [types, setTypes] = React.useState<ReleaseType[]>(
    artist.releaseTypes?.length ? artist.releaseTypes : DEFAULT_RELEASE_TYPES
  )
  const noTypes = types.length === 0
  const slug = `monitor-${artist.id}`

  const save = (monitored: boolean) =>
    update.mutate(
      {
        id: artist.id,
        name: artist.name,
        patch: monitored
          ? { monitored, policy, release_types: types }
          : { monitored },
      },
      { onSuccess: () => onOpenChange(false) }
    )

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[92svh] overflow-y-auto sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>
            {artist.monitored ? "Monitoring" : "Monitor"} {artist.name}
          </DialogTitle>
          <DialogDescription>
            Missing releases that match go to Wanted and download as soon as
            TIDAL has them.
          </DialogDescription>
        </DialogHeader>
        <form
          id={slug}
          className="flex flex-col gap-6"
          onSubmit={(e) => {
            e.preventDefault()
            if (!noTypes) save(true)
          }}
        >
          <MonitorFields
            slug={slug}
            policy={policy}
            onPolicyChange={setPolicy}
            types={types}
            onTypesChange={setTypes}
          />
        </form>
        <DialogFooter className="gap-2 sm:justify-between">
          {artist.monitored ? (
            <Button
              type="button"
              variant="ghost"
              disabled={update.isPending}
              onClick={() => save(false)}
            >
              Stop monitoring
            </Button>
          ) : (
            <span />
          )}
          <div className="flex flex-col-reverse gap-2 sm:flex-row">
            <Button
              type="button"
              variant="outline"
              onClick={() => onOpenChange(false)}
            >
              Cancel
            </Button>
            <Button
              type="submit"
              form={slug}
              disabled={update.isPending || noTypes}
            >
              {update.isPending && <Spinner data-icon="inline-start" />}
              {artist.monitored ? "Save" : "Monitor"}
            </Button>
          </div>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

/** Artist row control: opens the monitor dialog. */
export function MonitorControl({ artist }: { artist: MonitorTarget }) {
  const [open, setOpen] = React.useState(false)
  return (
    <>
      {artist.monitored ? (
        <Button
          size="sm"
          variant="secondary"
          onClick={() => setOpen(true)}
          aria-label={`Monitoring settings for ${artist.name}`}
        >
          <Eye data-icon="inline-start" />
          Monitored
        </Button>
      ) : (
        <Button
          size="sm"
          variant="outline"
          onClick={() => setOpen(true)}
          aria-label={`Monitor ${artist.name}`}
        >
          <Plus data-icon="inline-start" />
          Monitor
        </Button>
      )}
      {open && (
        <MonitorDialog artist={artist} open={open} onOpenChange={setOpen} />
      )}
    </>
  )
}
