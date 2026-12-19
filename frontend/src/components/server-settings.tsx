import { BellRing, Trash2 } from "lucide-react"

import type { ServerSettings, SinglesPolicy } from "@/api"
import { AdvancedSettingsSections } from "@/components/advanced-settings"
import {
  NumberField,
  Section,
  SwitchField,
  type Errors,
} from "@/components/settings-form"
import { Button } from "@/components/ui/button"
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
import { InputGroup, InputGroupInput } from "@/components/ui/input-group"
import { RadioGroup, RadioGroupItem } from "@/components/ui/radio-group"
import { Skeleton } from "@/components/ui/skeleton"
import { Spinner } from "@/components/ui/spinner"
import { Textarea } from "@/components/ui/textarea"
import {
  useServerSettings,
  useTestNotifications,
  useUpdateSettings,
} from "@/hooks/use-monitoring"
import { nextRun } from "@/lib/cron"
import { timeUntil } from "@/lib/format"
import { humanize } from "@/lib/monitoring"

/**
 * Blank number fields go to the server as null on purpose: it answers 422
 * and the error shows next to the field, like any other invalid value.
 */
const toNumber = (text: string) => (text.trim() === "" ? null : Number(text))
const str = (n: number | null | undefined) =>
  n === null || n === undefined ? "" : String(n)

/** A [min, max] pause pair; errors may point at either end. */
function RangeField({
  id,
  legend,
  description,
  value,
  onChange,
  errors,
  field,
}: {
  id: string
  legend: string
  description: string
  value: [string, string]
  onChange: (value: [string, string]) => void
  errors: Errors
  field: string
}) {
  return (
    <FieldSet>
      <FieldLegend variant="label">{legend}</FieldLegend>
      <FieldDescription>{description}</FieldDescription>
      <div className="grid grid-cols-2 gap-3">
        <NumberField
          id={`${id}-min`}
          label="Minimum"
          unit="s"
          min={0}
          value={value[0]}
          onChange={(v) => onChange([v, value[1]])}
          error={
            errors[`${field}.0`] ??
            (errors[`${field}.1`] ? undefined : errors[field])
          }
        />
        <NumberField
          id={`${id}-max`}
          label="Maximum"
          unit="s"
          min={0}
          value={value[1]}
          onChange={(v) => onChange([value[0], v])}
          error={errors[`${field}.1`]}
        />
      </div>
    </FieldSet>
  )
}

/* ------------------------------------------------------------------------ */
/* Sections                                                                  */
/* ------------------------------------------------------------------------ */

function DownloadsSection({ s }: { s: ServerSettings }) {
  const initial = {
    auto_download: s.auto_download,
    standard_only: s.standard_only,
    allow_lossy: s.allow_lossy,
    download_concurrency: str(s.download_concurrency),
    daily_tracks: str(s.daily_tracks),
    daily_gb: str(s.daily_gb),
    bandwidth_mb_s: str(s.bandwidth_mb_s),
    disk_min_free_pct: str(s.disk_min_free_pct),
    recycle_days: str(s.recycle_days),
    review_threshold: str(s.review_threshold),
  }
  return (
    <Section
      id="downloads"
      title="Downloads & quality"
      description="What downloads automatically, in which quality, and how much per day."
      initial={initial}
      toPatch={(d) => ({
        auto_download: d.auto_download,
        standard_only: d.standard_only,
        allow_lossy: d.allow_lossy,
        download_concurrency: toNumber(d.download_concurrency)!,
        daily_tracks: toNumber(d.daily_tracks)!,
        daily_gb: toNumber(d.daily_gb)!,
        bandwidth_mb_s: toNumber(d.bandwidth_mb_s)!,
        disk_min_free_pct: toNumber(d.disk_min_free_pct)!,
        recycle_days: toNumber(d.recycle_days)!,
        review_threshold: toNumber(d.review_threshold)!,
      })}
    >
      {({ draft, set, errors }) => (
        <FieldGroup>
          <SwitchField
            id="set-auto-download"
            label="Download new releases automatically"
            description="Monitored artists' new releases download as soon as TIDAL has them."
            checked={draft.auto_download}
            onChange={(v) => set({ auto_download: v })}
          />
          <SwitchField
            id="set-standard-only"
            label="Standard editions only"
            description="Skip deluxe, expanded and anniversary editions when the standard one exists."
            checked={draft.standard_only}
            onChange={(v) => set({ standard_only: v })}
          />
          <SwitchField
            id="set-allow-lossy"
            label="Allow lossy fallback"
            description="Accept AAC when no lossless copy exists. Off keeps the library FLAC only."
            checked={draft.allow_lossy}
            onChange={(v) => set({ allow_lossy: v })}
          />
          <div className="grid gap-5 sm:grid-cols-2">
            <NumberField
              id="set-concurrency"
              label="Parallel downloads"
              description="1 or 2."
              step="1"
              min={1}
              max={2}
              value={draft.download_concurrency}
              onChange={(v) => set({ download_concurrency: v })}
              error={errors.download_concurrency}
            />
            <NumberField
              id="set-bandwidth"
              label="Bandwidth limit"
              description="0 means no limit."
              unit="MB/s"
              min={0}
              value={draft.bandwidth_mb_s}
              onChange={(v) => set({ bandwidth_mb_s: v })}
              error={errors.bandwidth_mb_s}
            />
            <NumberField
              id="set-daily-tracks"
              label="Daily track cap"
              unit="tracks"
              step="1"
              min={1}
              value={draft.daily_tracks}
              onChange={(v) => set({ daily_tracks: v })}
              error={errors.daily_tracks}
            />
            <NumberField
              id="set-daily-gb"
              label="Daily data cap"
              unit="GB"
              min={0}
              value={draft.daily_gb}
              onChange={(v) => set({ daily_gb: v })}
              error={errors.daily_gb}
            />
            <NumberField
              id="set-disk"
              label="Pause below free disk"
              unit="%"
              step="1"
              min={1}
              max={50}
              value={draft.disk_min_free_pct}
              onChange={(v) => set({ disk_min_free_pct: v })}
              error={errors.disk_min_free_pct}
            />
            <NumberField
              id="set-recycle"
              label="Keep replaced files"
              description="Days in the recycle bin before they are purged."
              unit="days"
              step="1"
              min={0}
              value={draft.recycle_days}
              onChange={(v) => set({ recycle_days: v })}
              error={errors.recycle_days}
            />
            <NumberField
              id="set-review"
              label="Review threshold"
              description="Import matches below this confidence (0.5 to 1) go to Review."
              step="0.01"
              min={0.5}
              max={1}
              value={draft.review_threshold}
              onChange={(v) => set({ review_threshold: v })}
              error={errors.review_threshold}
            />
          </div>
        </FieldGroup>
      )}
    </Section>
  )
}

function RateLimitsSection({ s }: { s: ServerSettings }) {
  const initial = {
    musicbrainz_rps: str(s.musicbrainz_rps),
    tidal_rps: str(s.tidal_rps),
    tidal_burst: str(s.tidal_burst),
    lastfm_rps: str(s.lastfm_rps),
    track_pause_s: [str(s.track_pause_s[0]), str(s.track_pause_s[1])] as [
      string,
      string,
    ],
    album_pause_s: [str(s.album_pause_s[0]), str(s.album_pause_s[1])] as [
      string,
      string,
    ],
  }
  const pair = (p: [string, string]) =>
    [toNumber(p[0])!, toNumber(p[1])!] as [number, number]
  return (
    <Section
      id="rate-limits"
      title="Rate limits"
      description="Requests per second per provider, and random pauses between downloads so traffic looks like listening."
      initial={initial}
      toPatch={(d) => ({
        musicbrainz_rps: toNumber(d.musicbrainz_rps)!,
        tidal_rps: toNumber(d.tidal_rps)!,
        tidal_burst: toNumber(d.tidal_burst)!,
        lastfm_rps: toNumber(d.lastfm_rps)!,
        track_pause_s: pair(d.track_pause_s),
        album_pause_s: pair(d.album_pause_s),
      })}
    >
      {({ draft, set, errors }) => (
        <FieldGroup>
          <div className="grid gap-5 sm:grid-cols-2">
            <NumberField
              id="set-mb-rps"
              label="MusicBrainz"
              description="At most 1 per second."
              unit="req/s"
              min={0.1}
              max={1}
              value={draft.musicbrainz_rps}
              onChange={(v) => set({ musicbrainz_rps: v })}
              error={errors.musicbrainz_rps}
            />
            <NumberField
              id="set-lastfm-rps"
              label="Last.fm"
              unit="req/s"
              min={0.1}
              value={draft.lastfm_rps}
              onChange={(v) => set({ lastfm_rps: v })}
              error={errors.lastfm_rps}
            />
            <NumberField
              id="set-tidal-rps"
              label="TIDAL"
              unit="req/s"
              min={0.1}
              value={draft.tidal_rps}
              onChange={(v) => set({ tidal_rps: v })}
              error={errors.tidal_rps}
            />
            <NumberField
              id="set-tidal-burst"
              label="TIDAL burst"
              description="Requests allowed back to back."
              step="1"
              min={1}
              value={draft.tidal_burst}
              onChange={(v) => set({ tidal_burst: v })}
              error={errors.tidal_burst}
            />
          </div>
          <RangeField
            id="set-track-pause"
            legend="Pause between tracks"
            description="A random wait in this range after each track."
            value={draft.track_pause_s}
            onChange={(v) => set({ track_pause_s: v })}
            errors={errors}
            field="track_pause_s"
          />
          <RangeField
            id="set-album-pause"
            legend="Pause between albums"
            description="A random wait in this range after each album."
            value={draft.album_pause_s}
            onChange={(v) => set({ album_pause_s: v })}
            errors={errors}
            field="album_pause_s"
          />
        </FieldGroup>
      )}
    </Section>
  )
}

const TIME_ZONES: string[] =
  typeof Intl.supportedValuesOf === "function"
    ? Intl.supportedValuesOf("timeZone")
    : []

function QuietHoursSection({ s }: { s: ServerSettings }) {
  const initial = {
    enabled: s.quiet_hours_start !== null && s.quiet_hours_end !== null,
    start: s.quiet_hours_start ?? "01:00",
    end: s.quiet_hours_end ?? "07:00",
    timezone: s.timezone,
  }
  return (
    <Section
      id="quiet-hours"
      title="Quiet hours & time zone"
      description="No downloads start during quiet hours. Schedules and daily caps follow this time zone."
      initial={initial}
      toPatch={(d) => ({
        quiet_hours_start: d.enabled ? d.start : null,
        quiet_hours_end: d.enabled ? d.end : null,
        timezone: d.timezone.trim(),
      })}
    >
      {({ draft, set, errors }) => (
        <FieldGroup>
          <SwitchField
            id="set-quiet"
            label="Quiet hours"
            description="Pause new downloads overnight or while the household streams."
            checked={draft.enabled}
            onChange={(v) => set({ enabled: v })}
          />
          {draft.enabled && (
            <div className="grid grid-cols-2 gap-3">
              {(["start", "end"] as const).map((key) => {
                const field = `quiet_hours_${key}`
                const id = `set-quiet-${key}`
                const error = errors[field]
                return (
                  <Field key={key} data-invalid={error ? true : undefined}>
                    <FieldLabel htmlFor={id}>
                      {key === "start" ? "From" : "Until"}
                    </FieldLabel>
                    <InputGroup>
                      <InputGroupInput
                        id={id}
                        type="time"
                        value={draft[key]}
                        onChange={(e) => set({ [key]: e.target.value })}
                        aria-invalid={error ? true : undefined}
                        aria-describedby={error ? `${id}-error` : undefined}
                      />
                    </InputGroup>
                    {error && (
                      <FieldError id={`${id}-error`}>{error}</FieldError>
                    )}
                  </Field>
                )
              })}
            </div>
          )}
          <Field data-invalid={errors.timezone ? true : undefined}>
            <FieldLabel htmlFor="set-timezone">Time zone</FieldLabel>
            <InputGroup>
              <InputGroupInput
                id="set-timezone"
                list="set-timezone-list"
                value={draft.timezone}
                onChange={(e) => set({ timezone: e.target.value })}
                autoComplete="off"
                spellCheck={false}
                aria-invalid={errors.timezone ? true : undefined}
                aria-describedby={
                  errors.timezone ? "set-timezone-error" : "set-timezone-desc"
                }
              />
            </InputGroup>
            <datalist id="set-timezone-list">
              {TIME_ZONES.map((tz) => (
                <option key={tz} value={tz} />
              ))}
            </datalist>
            <FieldDescription id="set-timezone-desc">
              A name like Europe/Berlin or America/New_York.
            </FieldDescription>
            {errors.timezone && (
              <FieldError id="set-timezone-error">{errors.timezone}</FieldError>
            )}
          </Field>
        </FieldGroup>
      )}
    </Section>
  )
}

function SchedulesSection({ s }: { s: ServerSettings }) {
  const initial = { ...s.schedules }
  const names = Object.keys(initial).sort()
  return (
    <Section
      id="schedules"
      title="Schedules"
      description="When background jobs run, as five-field cron expressions (minute hour day month weekday)."
      initial={initial}
      toPatch={(d) => ({
        schedules: Object.fromEntries(
          Object.entries(d).map(([k, v]) => [k, v.trim()])
        ),
      })}
    >
      {({ draft, set, errors }) => (
        <FieldGroup className="gap-4">
          {names.map((name) => {
            const id = `set-schedule-${name}`
            const error = errors[`schedules.${name}`]
            const next = nextRun(draft[name] ?? "")
            return (
              <Field
                key={name}
                orientation="responsive"
                data-invalid={error ? true : undefined}
              >
                <FieldContent>
                  <FieldLabel htmlFor={id}>{humanize(name)}</FieldLabel>
                  <FieldDescription id={`${id}-desc`}>
                    {next
                      ? `Next run ${timeUntil(next)}`
                      : "Not a valid schedule yet"}
                  </FieldDescription>
                  {error && <FieldError id={`${id}-error`}>{error}</FieldError>}
                </FieldContent>
                <InputGroup className="sm:max-w-56">
                  <InputGroupInput
                    id={id}
                    value={draft[name] ?? ""}
                    onChange={(e) => set({ [name]: e.target.value })}
                    className="font-mono text-xs"
                    autoComplete="off"
                    spellCheck={false}
                    aria-invalid={error ? true : undefined}
                    aria-describedby={
                      error ? `${id}-error ${id}-desc` : `${id}-desc`
                    }
                  />
                </InputGroup>
              </Field>
            )
          })}
        </FieldGroup>
      )}
    </Section>
  )
}

function NotificationsSection({ s }: { s: ServerSettings }) {
  const test = useTestNotifications()
  const clear = useUpdateSettings()
  const initial = { replacement: "" }
  const saved = s.apprise_urls
  return (
    <Section
      id="notifications"
      title="Notifications"
      description="Send downloads, new releases and failures through Apprise (Discord, email, ntfy, Pushover and more)."
      initial={initial}
      toPatch={(d) => ({
        apprise_urls: d.replacement
          .split("\n")
          .map((l) => l.trim())
          .filter(Boolean),
      })}
      extraActions={
        <Button
          type="button"
          variant="outline"
          disabled={test.isPending || saved.length === 0}
          onClick={() => test.mutate(undefined)}
        >
          {test.isPending ? (
            <Spinner data-icon="inline-start" />
          ) : (
            <BellRing data-icon="inline-start" />
          )}
          Send test
        </Button>
      }
    >
      {({ draft, set, errors }) => (
        <FieldGroup>
          <Field>
            <FieldTitle>Saved URLs</FieldTitle>
            {saved.length ? (
              <div className="flex flex-col gap-2">
                <ul className="flex flex-col gap-1">
                  {saved.map((url, i) => (
                    <li
                      key={`${url}-${i}`}
                      className="rounded-md bg-muted px-2.5 py-1.5 font-mono text-xs"
                    >
                      {url}
                    </li>
                  ))}
                </ul>
                <div>
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    disabled={clear.isPending}
                    onClick={() =>
                      clear.mutate({
                        patch: { apprise_urls: [] },
                        section: "Notifications",
                      })
                    }
                  >
                    <Trash2 data-icon="inline-start" />
                    Remove all
                  </Button>
                </div>
              </div>
            ) : (
              <FieldDescription>
                None yet. Notifications only show in the app.
              </FieldDescription>
            )}
          </Field>
          <Field data-invalid={errors.apprise_urls ? true : undefined}>
            <FieldLabel htmlFor="set-apprise">
              {saved.length ? "Replace with" : "Apprise URLs"}
            </FieldLabel>
            <Textarea
              id="set-apprise"
              rows={3}
              value={draft.replacement}
              onChange={(e) => set({ replacement: e.target.value })}
              placeholder={"discord://webhook_id/webhook_token\nntfy://topic"}
              className="font-mono text-xs"
              autoComplete="off"
              spellCheck={false}
              aria-invalid={errors.apprise_urls ? true : undefined}
              aria-describedby={
                errors.apprise_urls
                  ? "set-apprise-error set-apprise-desc"
                  : "set-apprise-desc"
              }
            />
            <FieldDescription id="set-apprise-desc">
              One per line. URLs are write-only: once saved they are never shown
              again, and saving replaces the whole list.
            </FieldDescription>
            {errors.apprise_urls && (
              <FieldError id="set-apprise-error">
                {errors.apprise_urls}
              </FieldError>
            )}
          </Field>
        </FieldGroup>
      )}
    </Section>
  )
}

const SINGLES: { value: SinglesPolicy; label: string; description: string }[] =
  [
    {
      value: "replace",
      label: "Replace singles with the album",
      description:
        "When an album includes earlier singles, the singles move to the recycle bin.",
    },
    {
      value: "keep_both",
      label: "Keep both",
      description: "Singles stay next to the album that contains them.",
    },
  ]

function SinglesSection({ s }: { s: ServerSettings }) {
  return (
    <Section
      id="singles"
      title="Singles policy"
      description="What happens to singles once their album arrives."
      initial={{ singles_policy: s.singles_policy }}
      toPatch={(d) => d}
    >
      {({ draft, set, errors }) => (
        <FieldSet data-invalid={errors.singles_policy ? true : undefined}>
          <FieldLegend className="sr-only">Singles policy</FieldLegend>
          <RadioGroup
            value={draft.singles_policy}
            onValueChange={(v) => set({ singles_policy: v as SinglesPolicy })}
          >
            {SINGLES.map((o) => (
              <FieldLabel key={o.value} htmlFor={`set-singles-${o.value}`}>
                <Field orientation="horizontal">
                  <FieldContent>
                    <FieldTitle>{o.label}</FieldTitle>
                    <FieldDescription>{o.description}</FieldDescription>
                  </FieldContent>
                  <RadioGroupItem
                    value={o.value}
                    id={`set-singles-${o.value}`}
                  />
                </Field>
              </FieldLabel>
            ))}
          </RadioGroup>
          {errors.singles_policy && (
            <FieldError>{errors.singles_policy}</FieldError>
          )}
        </FieldSet>
      )}
    </Section>
  )
}

/** Admin-only server settings (M2). Each card saves on its own. */
export function ServerSettingsSections() {
  const { data, isPending, isError, error } = useServerSettings(true)
  if (isPending) {
    return (
      <div className="flex flex-col gap-6" aria-hidden>
        <Skeleton className="h-64 rounded-xl" />
        <Skeleton className="h-48 rounded-xl" />
      </div>
    )
  }
  if (isError) {
    return (
      <p role="alert" className="text-sm text-destructive">
        Couldn't load server settings: {error.message}
      </p>
    )
  }
  // Keys reset each card's draft when the saved settings change.
  const key = (part: unknown) => JSON.stringify(part)
  return (
    <>
      <DownloadsSection
        key={key([
          data.auto_download,
          data.standard_only,
          data.allow_lossy,
          data.download_concurrency,
          data.daily_tracks,
          data.daily_gb,
          data.bandwidth_mb_s,
          data.disk_min_free_pct,
          data.recycle_days,
          data.review_threshold,
        ])}
        s={data}
      />
      <RateLimitsSection
        key={key([
          data.musicbrainz_rps,
          data.tidal_rps,
          data.tidal_burst,
          data.lastfm_rps,
          data.track_pause_s,
          data.album_pause_s,
        ])}
        s={data}
      />
      <QuietHoursSection
        key={key([data.quiet_hours_start, data.quiet_hours_end, data.timezone])}
        s={data}
      />
      <SchedulesSection key={key(data.schedules)} s={data} />
      <NotificationsSection key={key(data.apprise_urls)} s={data} />
      <SinglesSection key={data.singles_policy} s={data} />
      <AdvancedSettingsSections s={data} />
    </>
  )
}
