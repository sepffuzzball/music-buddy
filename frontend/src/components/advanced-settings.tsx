import { ArrowDown, ArrowUp } from "lucide-react"

import type { ServerSettings } from "@/api"
import {
  NumberField,
  Section,
  SwitchField,
  type Errors,
} from "@/components/settings-form"
import { Alert, AlertDescription } from "@/components/ui/alert"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import {
  Field,
  FieldContent,
  FieldDescription,
  FieldError,
  FieldGroup,
  FieldLabel,
  FieldLegend,
  FieldSet,
  FieldTitle,
} from "@/components/ui/field"
import { RadioGroup, RadioGroupItem } from "@/components/ui/radio-group"
import {
  advancedSettings,
  ARTWORK_LABELS,
  AUTOFIX_HELP,
  defaultDiscoveryTuning,
  defaultLibraryMaintenance,
  defaultMetadata,
  DISCOVERY_FIELDS,
  DISCOVERY_SPECS,
  discoveryDraft,
  discoveryPatch,
  DUPLICATE_POLICIES,
  issueMap,
  libraryPatch,
  metadataDraft,
  metadataPatch,
  moveArtwork,
  NIGHTS_SPEC,
  SOURCE_WEIGHT_SPEC,
  validateDiscoveryTuning,
  validateLibraryMaintenance,
  validateMetadata,
  type LibraryDraft,
  type NumberSpec,
} from "@/lib/app-settings"
import { AUTOFIX_FIELDS, DISCOVERY_SOURCE_KEYS } from "@/api"

/** A field's error: its own key, or one about one of its list items. */
const errorFor = (errors: Errors, key: string) =>
  errors[key] ??
  Object.entries(errors).find(([k]) => k.startsWith(`${key}.`))?.[1]

/**
 * Server messages no field shows (a whole-group error, say), so nothing
 * the server said is lost.
 */
function Unclaimed({
  errors,
  root,
  claimed,
}: {
  errors: Errors
  root: string
  claimed: string[]
}) {
  const messages = [
    ...new Set(
      Object.entries(errors)
        .filter(
          ([k]) =>
            (k === root || k.startsWith(`${root}.`)) &&
            !claimed.some((c) => k === c || k.startsWith(`${c}.`)) &&
            !Object.keys(errors).some((o) => o.startsWith(`${k}.`))
        )
        .map(([, msg]) => msg)
    ),
  ]
  if (!messages.length) return null
  return (
    <Alert variant="destructive">
      <AlertDescription>{messages.join(" ")}</AlertDescription>
    </Alert>
  )
}

function SpecField({
  id,
  spec,
  value,
  onChange,
  error,
}: {
  id: string
  spec: NumberSpec
  value: string
  onChange: (value: string) => void
  error?: string
}) {
  return (
    <NumberField
      id={id}
      label={spec.label}
      description={spec.help}
      unit={spec.unit}
      step={spec.int ? "1" : "any"}
      min={spec.min}
      max={spec.max}
      value={value}
      onChange={onChange}
      error={error}
    />
  )
}

/* ------------------------------------------------------------- metadata */

function MetadataSection({ s }: { s: ServerSettings }) {
  const saved = advancedSettings(s).metadata
  const initial = metadataDraft(saved)
  const toPatch = (d: typeof initial) => metadataPatch(d, saved)
  return (
    <Section
      id="metadata"
      title="Metadata"
      description="Where tags come from, which ones fix themselves, and how often the library is checked."
      initial={initial}
      defaults={metadataDraft(defaultMetadata())}
      collapsible
      toPatch={toPatch}
      validate={(d) => issueMap(validateMetadata(toPatch(d).metadata))}
    >
      {({ draft, set, errors }) => {
        const artworkError = errorFor(errors, "metadata.authority.artwork")
        const autofixError = errorFor(errors, "metadata.autofix")
        return (
          <FieldGroup>
            <Unclaimed
              errors={errors}
              root="metadata"
              claimed={[
                "metadata.authority.artwork",
                "metadata.autofix",
                "metadata.nights",
              ]}
            />
            <FieldSet>
              <FieldLegend variant="label">Sources of truth</FieldLegend>
              <FieldDescription>
                Fixed by the server: each kind of tag comes from one provider.
              </FieldDescription>
              <dl className="grid gap-2 text-sm sm:grid-cols-2">
                <div className="flex flex-col gap-0.5 rounded-lg bg-muted px-3 py-2">
                  <dt className="text-xs text-muted-foreground">
                    IDs and release structure
                  </dt>
                  <dd>MusicBrainz</dd>
                </div>
                <div className="flex flex-col gap-0.5 rounded-lg bg-muted px-3 py-2">
                  <dt className="text-xs text-muted-foreground">
                    Availability, quality and explicit flag
                  </dt>
                  <dd>TIDAL</dd>
                </div>
              </dl>
            </FieldSet>

            <FieldSet data-invalid={artworkError ? true : undefined}>
              <FieldLegend variant="label">Artwork sources</FieldLegend>
              <FieldDescription id="set-meta-artwork-desc">
                Tried from the top; turn one off to skip it. At least one stays
                on.
              </FieldDescription>
              <ol
                className="flex flex-col gap-2"
                aria-describedby="set-meta-artwork-desc"
              >
                {draft.artwork.map((item, index) => {
                  const id = `set-meta-artwork-${item.source}`
                  const label = ARTWORK_LABELS[item.source]
                  return (
                    <li
                      key={item.source}
                      className="flex items-center gap-3 rounded-lg px-3 py-2 ring-1 ring-border"
                    >
                      <span className="w-4 text-xs text-muted-foreground tabular-nums">
                        {index + 1}.
                      </span>
                      <Checkbox
                        id={id}
                        checked={item.enabled}
                        aria-invalid={artworkError ? true : undefined}
                        onCheckedChange={(v) =>
                          set({
                            artwork: draft.artwork.map((a) =>
                              a.source === item.source
                                ? { ...a, enabled: v === true }
                                : a
                            ),
                          })
                        }
                      />
                      <FieldLabel htmlFor={id} className="min-w-0 flex-1">
                        {label}
                      </FieldLabel>
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon-sm"
                        disabled={index === 0}
                        aria-label={`Move ${label} up`}
                        onClick={() =>
                          set({
                            artwork: moveArtwork(draft.artwork, index, -1),
                          })
                        }
                      >
                        <ArrowUp />
                      </Button>
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon-sm"
                        disabled={index === draft.artwork.length - 1}
                        aria-label={`Move ${label} down`}
                        onClick={() =>
                          set({ artwork: moveArtwork(draft.artwork, index, 1) })
                        }
                      >
                        <ArrowDown />
                      </Button>
                    </li>
                  )
                })}
              </ol>
              {artworkError && <FieldError>{artworkError}</FieldError>}
            </FieldSet>

            <FieldSet data-invalid={autofixError ? true : undefined}>
              <FieldLegend variant="label">Fix automatically</FieldLegend>
              <FieldDescription>
                Checked tags are corrected in place. The rest wait in Library ›
                Review.
              </FieldDescription>
              <FieldGroup data-slot="checkbox-group" className="gap-3">
                {AUTOFIX_FIELDS.map((field) => {
                  const id = `set-meta-autofix-${field}`
                  const help = AUTOFIX_HELP[field]
                  return (
                    <Field key={field} orientation="horizontal">
                      <Checkbox
                        id={id}
                        checked={draft.autofix.includes(field)}
                        onCheckedChange={(v) =>
                          set({
                            autofix:
                              v === true
                                ? [...draft.autofix, field]
                                : draft.autofix.filter((f) => f !== field),
                          })
                        }
                      />
                      <FieldContent>
                        <FieldLabel htmlFor={id}>{help.label}</FieldLabel>
                        <FieldDescription>{help.help}</FieldDescription>
                      </FieldContent>
                    </Field>
                  )
                })}
              </FieldGroup>
              {autofixError && <FieldError>{autofixError}</FieldError>}
            </FieldSet>

            <div className="grid gap-5 sm:grid-cols-2">
              <SpecField
                id="set-meta-nights"
                spec={NIGHTS_SPEC}
                value={draft.nights}
                onChange={(v) => set({ nights: v })}
                error={errors["metadata.nights"]}
              />
            </div>
          </FieldGroup>
        )
      }}
    </Section>
  )
}

/* ---------------------------------------------------------- maintenance */

function LibraryMaintenanceSection({ s }: { s: ServerSettings }) {
  const initial: LibraryDraft = { ...advancedSettings(s).library }
  return (
    <Section
      id="library-maintenance"
      title="Library maintenance"
      description="What happens to duplicate copies and to albums TIDAL has in better quality."
      initial={initial}
      defaults={defaultLibraryMaintenance()}
      collapsible
      toPatch={libraryPatch}
      validate={(d) =>
        issueMap(validateLibraryMaintenance(libraryPatch(d).library))
      }
    >
      {({ draft, set, errors }) => {
        const policyError = errors["library.duplicates_policy"]
        return (
          <FieldGroup>
            <Unclaimed
              errors={errors}
              root="library"
              claimed={[
                "library.duplicates_policy",
                "library.upgrades_enabled",
              ]}
            />
            <FieldSet data-invalid={policyError ? true : undefined}>
              <FieldLegend variant="label">Duplicates</FieldLegend>
              <FieldDescription>
                The same recording found in more than one edition.
              </FieldDescription>
              <RadioGroup
                value={draft.duplicates_policy}
                onValueChange={(v) =>
                  set({
                    duplicates_policy: v as LibraryDraft["duplicates_policy"],
                  })
                }
              >
                {DUPLICATE_POLICIES.map((o) => (
                  <FieldLabel key={o.value} htmlFor={`set-dupes-${o.value}`}>
                    <Field orientation="horizontal">
                      <FieldContent>
                        <FieldTitle>{o.label}</FieldTitle>
                        <FieldDescription>{o.help}</FieldDescription>
                      </FieldContent>
                      <RadioGroupItem
                        value={o.value}
                        id={`set-dupes-${o.value}`}
                      />
                    </Field>
                  </FieldLabel>
                ))}
              </RadioGroup>
              {policyError && <FieldError>{policyError}</FieldError>}
            </FieldSet>
            <SwitchField
              id="set-upgrades"
              label="Quality upgrades"
              description="The quality scan queues a better version when TIDAL has one."
              checked={draft.upgrades_enabled}
              onChange={(v) => set({ upgrades_enabled: v })}
            />
            {errors["library.upgrades_enabled"] && (
              <FieldError>{errors["library.upgrades_enabled"]}</FieldError>
            )}
          </FieldGroup>
        )
      }}
    </Section>
  )
}

/* ------------------------------------------------------------ discovery */

function DiscoveryTuningSection({ s }: { s: ServerSettings }) {
  const initial = discoveryDraft(advancedSettings(s).discovery)
  return (
    <Section
      id="discovery-tuning"
      title="Discovery tuning"
      description="How recommendations are scored. The defaults suit most households."
      initial={initial}
      defaults={discoveryDraft(defaultDiscoveryTuning())}
      collapsible
      toPatch={discoveryPatch}
      validate={(d) =>
        issueMap(validateDiscoveryTuning(discoveryPatch(d).discovery))
      }
    >
      {({ draft, set, errors }) => {
        const weightsError = errors["discovery.source_weights"]
        return (
          <FieldGroup>
            <Unclaimed
              errors={errors}
              root="discovery"
              claimed={[
                "discovery.source_weights",
                ...DISCOVERY_FIELDS.map((f) => `discovery.${f}`),
              ]}
            />
            <FieldSet data-invalid={weightsError ? true : undefined}>
              <FieldLegend variant="label">Source weights</FieldLegend>
              <FieldDescription>
                How much each provider's similar artists count. 0 ignores one.
              </FieldDescription>
              <div className="grid gap-5 sm:grid-cols-3">
                {DISCOVERY_SOURCE_KEYS.map((key) => (
                  <SpecField
                    key={key}
                    id={`set-disc-weight-${key}`}
                    spec={SOURCE_WEIGHT_SPEC[key]}
                    value={draft.source_weights[key]}
                    onChange={(v) =>
                      set({
                        source_weights: { ...draft.source_weights, [key]: v },
                      })
                    }
                    error={errors[`discovery.source_weights.${key}`]}
                  />
                ))}
              </div>
              {weightsError &&
                !DISCOVERY_SOURCE_KEYS.some(
                  (k) => errors[`discovery.source_weights.${k}`]
                ) && <FieldError>{weightsError}</FieldError>}
            </FieldSet>
            <div className="grid gap-5 sm:grid-cols-2">
              {DISCOVERY_FIELDS.map((key) => (
                <SpecField
                  key={key}
                  id={`set-disc-${key.replaceAll("_", "-")}`}
                  spec={DISCOVERY_SPECS[key]}
                  value={draft[key]}
                  onChange={(v) => set({ [key]: v } as Partial<typeof draft>)}
                  error={errors[`discovery.${key}`]}
                />
              ))}
            </div>
          </FieldGroup>
        )
      }}
    </Section>
  )
}

/** Admin-only advanced settings (API-02), collapsed until opened. */
export function AdvancedSettingsSections({ s }: { s: ServerSettings }) {
  const groups = advancedSettings(s)
  const key = (part: unknown) => JSON.stringify(part)
  return (
    <section
      aria-labelledby="advanced-settings"
      className="flex flex-col gap-4"
    >
      <div className="flex flex-col gap-0.5 pt-2">
        <h2 id="advanced-settings" className="text-base font-semibold">
          Advanced
        </h2>
        <p className="text-sm text-muted-foreground">
          Fine-tuning for metadata, library upkeep and recommendations. Each
          card has a Reset to defaults.
        </p>
      </div>
      <MetadataSection key={key(groups.metadata)} s={s} />
      <LibraryMaintenanceSection key={key(groups.library)} s={s} />
      <DiscoveryTuningSection key={key(groups.discovery)} s={s} />
    </section>
  )
}
