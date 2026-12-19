import * as React from "react"
import { Link } from "@tanstack/react-router"
import {
  ChevronRight,
  ExternalLink,
  KeyRound,
  Link2,
  RefreshCw,
  Unlink,
  Upload,
  Users,
} from "lucide-react"

import {
  ApiError,
  IMPORT_FORMATS,
  IMPORT_MAX_BYTES,
  type ImportFormat,
  type RelayStatus,
} from "@/api"
import { CopyField, RotateConfirm } from "@/components/copy-field"
import { SettingRow } from "@/components/setting-row"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import {
  Field,
  FieldDescription,
  FieldError,
  FieldGroup,
  FieldLabel,
} from "@/components/ui/field"
import { Input } from "@/components/ui/input"
import { Progress } from "@/components/ui/progress"
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Separator } from "@/components/ui/separator"
import { Skeleton } from "@/components/ui/skeleton"
import { Spinner } from "@/components/ui/spinner"
import { errorMessage } from "@/hooks/use-library"
import {
  useConnectLastfm,
  useImportListens,
  useIssueListenToken,
  useJob,
  useLinkListenBrainz,
  useListenToken,
  useRelay,
  useUnlinkRelay,
} from "@/hooks/use-listening"
import { formatBytes } from "@/lib/format"
import { jobState } from "@/lib/library"

function SubHeading({ id, children }: { id: string; children: string }) {
  return (
    <h3 id={id} className="text-sm font-semibold">
      {children}
    </h3>
  )
}

/**
 * INT-11: the per-person token Music Assistant's ListenBrainz scrobbler
 * posts with. The token is shown once, right after it is made, and lives in
 * this component's state only.
 */
function SubmissionToken() {
  const status = useListenToken()
  const issue = useIssueListenToken()
  const [token, setToken] = React.useState<string | null>(null)
  const [confirm, setConfirm] = React.useState(false)
  const headingId = React.useId()

  const run = (action: "create" | "rotate") =>
    issue.mutate(action, {
      onSuccess: (result) => {
        setToken(result.token)
        issue.reset()
      },
    })

  const exists = token !== null || status.data?.exists === true

  return (
    <section aria-labelledby={headingId} className="flex flex-col gap-4">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="flex flex-col gap-0.5">
          <SubHeading id={headingId}>Music Assistant</SubHeading>
          <p className="text-sm text-muted-foreground">
            Music Assistant sends your plays here through its ListenBrainz
            scrobbler. Everyone uses their own token, so plays count for the
            right person.
          </p>
        </div>
        <div className="flex shrink-0 items-center gap-2">
          {status.isPending ? (
            <Skeleton className="h-8 w-28" />
          ) : status.isError ? null : (
            <>
              <Badge variant={exists ? "soft" : "secondary"}>
                {exists ? "Token active" : "No token"}
              </Badge>
              {exists ? (
                <Button
                  size="sm"
                  variant="outline"
                  disabled={issue.isPending}
                  onClick={() => setConfirm(true)}
                >
                  {issue.isPending ? (
                    <Spinner data-icon="inline-start" />
                  ) : (
                    <RefreshCw data-icon="inline-start" />
                  )}
                  Rotate token
                </Button>
              ) : (
                <Button
                  size="sm"
                  disabled={issue.isPending}
                  onClick={() => run("create")}
                >
                  {issue.isPending ? (
                    <Spinner data-icon="inline-start" />
                  ) : (
                    <KeyRound data-icon="inline-start" />
                  )}
                  Create token
                </Button>
              )}
            </>
          )}
        </div>
      </div>

      {status.isError && (
        <p role="alert" className="text-sm text-destructive">
          Couldn't load your token status: {status.error.message}
        </p>
      )}

      {token && (
        <CopyField
          label="Your token"
          value={token}
          copyLabel="Copy token"
          description="Copy it now: it is only shown once. Anyone with this token can add plays to your history."
        />
      )}

      {status.data && (
        <div className="flex flex-col gap-3 rounded-lg bg-muted/60 p-3">
          <ol className="flex list-decimal flex-col gap-1 pl-5 text-sm text-muted-foreground marker:text-foreground/60">
            <li>
              In Music Assistant (2.8 or later), open Settings, then add or open
              the ListenBrainz scrobbler.
            </li>
            <li>Turn on the custom URL and paste the address below.</li>
            <li>
              Paste your token as the user token
              {exists && !token ? " (rotate to see a new one)" : ""}, then save.
            </li>
            <li>Play something: it shows up on Home and in Stats.</li>
          </ol>
          <CopyField
            label="Custom URL"
            value={status.data.submit_url}
            copyLabel="Copy custom URL"
          />
        </div>
      )}

      <RotateConfirm
        open={confirm}
        onOpenChange={setConfirm}
        title="Rotate your submission token?"
        description="You get a new token. The old one stops working right away, so Music Assistant can't send plays until you paste the new one."
        keepLabel="Keep current token"
        confirmLabel="Rotate token"
        onConfirm={() => run("rotate")}
      />
    </section>
  )
}

function LinkedBadge({
  linked,
  username,
}: {
  linked: boolean
  username: string | null
}) {
  return (
    <Badge variant={linked ? "soft" : "secondary"}>
      {linked ? (username ? `Linked as ${username}` : "Linked") : "Not linked"}
    </Badge>
  )
}

function UnlinkRelayButton({
  target,
  label,
}: {
  target: "lastfm" | "listenbrainz"
  label: string
}) {
  const unlink = useUnlinkRelay()
  return (
    <Button
      size="sm"
      variant="outline"
      disabled={unlink.isPending}
      aria-label={`Unlink ${label}`}
      onClick={() => unlink.mutate(target)}
    >
      {unlink.isPending ? (
        <Spinner data-icon="inline-start" />
      ) : (
        <Unlink data-icon="inline-start" />
      )}
      Unlink
    </Button>
  )
}

function LastfmRelay({ status }: { status: RelayStatus["lastfm"] }) {
  const connect = useConnectLastfm()
  const busy = connect.isPending || connect.isSuccess
  return (
    <SettingRow
      label="Last.fm"
      description={
        status.configured
          ? "Scrobble your plays to your own Last.fm profile."
          : "Not available yet: an admin needs to add Last.fm API credentials to the server configuration."
      }
    >
      <div className="flex shrink-0 items-center gap-2">
        <LinkedBadge linked={status.linked} username={status.username} />
        {status.linked ? (
          <UnlinkRelayButton target="lastfm" label="Last.fm" />
        ) : (
          <Button
            size="sm"
            disabled={!status.configured || busy}
            aria-label="Connect Last.fm"
            onClick={() => connect.mutate(undefined)}
          >
            {busy ? (
              <Spinner data-icon="inline-start" />
            ) : (
              <Link2 data-icon="inline-start" />
            )}
            {busy ? "Opening Last.fm…" : "Connect"}
          </Button>
        )}
      </div>
    </SettingRow>
  )
}

function ListenBrainzRelay({
  status,
}: {
  status: RelayStatus["listenbrainz"]
}) {
  const link = useLinkListenBrainz()
  const [token, setToken] = React.useState("")
  const [error, setError] = React.useState<string | null>(null)
  const inputId = React.useId()
  const errorId = React.useId()

  if (status.linked) {
    return (
      <SettingRow
        label="ListenBrainz"
        description="Your plays are also submitted to your ListenBrainz profile."
      >
        <div className="flex shrink-0 items-center gap-2">
          <LinkedBadge linked username={status.username} />
          <UnlinkRelayButton target="listenbrainz" label="ListenBrainz" />
        </div>
      </SettingRow>
    )
  }

  return (
    <div className="flex flex-col gap-3 py-4 first:pt-0 last:pb-0">
      <SettingRow
        label="ListenBrainz"
        description="Submit your plays to your own ListenBrainz profile too."
        className="py-0"
      >
        <LinkedBadge linked={false} username={null} />
      </SettingRow>
      <form
        className="flex flex-col gap-2"
        onSubmit={(e) => {
          e.preventDefault()
          setError(null)
          link.mutate(token.trim(), {
            onSuccess: () => setToken(""),
            onError: (err) => {
              if (err instanceof ApiError && [400, 422].includes(err.status))
                setError(
                  err.status === 400
                    ? "ListenBrainz didn't accept that token. Copy it again from your ListenBrainz settings."
                    : errorMessage(err)
                )
            },
          })
        }}
      >
        <Field data-invalid={error ? true : undefined}>
          <FieldLabel htmlFor={inputId}>ListenBrainz user token</FieldLabel>
          <div className="flex flex-col gap-2 sm:flex-row">
            <Input
              id={inputId}
              type="password"
              autoComplete="off"
              spellCheck={false}
              value={token}
              onChange={(e) => {
                setToken(e.target.value)
                setError(null)
              }}
              aria-invalid={error ? true : undefined}
              aria-describedby={error ? errorId : undefined}
              className="font-mono sm:flex-1"
            />
            <Button
              type="submit"
              disabled={!token.trim() || link.isPending}
              className="shrink-0"
            >
              {link.isPending ? (
                <Spinner data-icon="inline-start" />
              ) : (
                <Link2 data-icon="inline-start" />
              )}
              Link ListenBrainz
            </Button>
          </div>
          {error ? (
            <FieldError id={errorId}>{error}</FieldError>
          ) : (
            <FieldDescription>
              Find it on{" "}
              <a
                href="https://listenbrainz.org/settings/"
                target="_blank"
                rel="noreferrer noopener"
                className="inline-flex items-center gap-1 font-medium text-primary underline-offset-4 hover:underline"
              >
                your ListenBrainz settings page
                <ExternalLink className="size-3.5" aria-hidden />
                <span className="sr-only">(opens in a new tab)</span>
              </a>
              .
            </FieldDescription>
          )}
        </Field>
      </form>
    </div>
  )
}

/** INT-18: forward plays to each person's own profiles. */
function Relays() {
  const relay = useRelay()
  const headingId = React.useId()
  return (
    <section aria-labelledby={headingId} className="flex flex-col gap-4">
      <div className="flex flex-col gap-0.5">
        <SubHeading id={headingId}>Forward your plays</SubHeading>
        <p className="text-sm text-muted-foreground">
          Optional. MusicBuddy keeps every play either way.
        </p>
      </div>
      {relay.isPending ? (
        <div className="flex flex-col gap-3" aria-hidden>
          <Skeleton className="h-10" />
          <Skeleton className="h-10" />
        </div>
      ) : relay.isError ? (
        <p role="alert" className="text-sm text-destructive">
          Couldn't load relay status: {relay.error.message}
        </p>
      ) : (
        <div className="flex flex-col divide-y">
          <LastfmRelay status={relay.data.lastfm} />
          <ListenBrainzRelay status={relay.data.listenbrainz} />
        </div>
      )}
    </section>
  )
}

const FORMAT_LABELS: Record<ImportFormat, string> = {
  listenbrainz_zip: "ListenBrainz export (.zip)",
  lastfm_csv: "Last.fm scrobbles (.csv)",
}

const FORMAT_ACCEPT: Record<ImportFormat, string> = {
  listenbrainz_zip: ".zip,application/zip",
  lastfm_csv: ".csv,text/csv",
}

function ImportProgress({ jobId }: { jobId: number }) {
  const { job, isPending } = useJob(jobId)
  if (isPending || !job) {
    return (
      <Alert>
        <Spinner />
        <AlertTitle>Import started</AlertTitle>
        <AlertDescription>Waiting for the job to start…</AlertDescription>
      </Alert>
    )
  }
  const state = jobState(job.status)
  const done = state === "done"
  const failed = state === "failed" || state === "cancelled"
  return (
    <div
      className="flex flex-col gap-2 rounded-lg bg-muted/60 p-3"
      role="status"
      aria-live="polite"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="min-w-0 truncate text-sm font-medium">{job.title}</p>
        <Badge
          variant={done ? "soft" : failed ? "destructive" : "secondary"}
          className="tabular-nums"
        >
          {done
            ? "Done"
            : failed
              ? "Failed"
              : `${state === "running" ? "Importing" : "Queued"} ${Math.round(job.progress)}%`}
        </Badge>
      </div>
      {!done && !failed && (
        <Progress value={job.progress} aria-label="History import progress" />
      )}
      {failed && job.error && (
        <p className="text-sm text-destructive">{job.error}</p>
      )}
      <p className="text-sm text-muted-foreground">
        {done
          ? "Your history is in. Stats include it now."
          : "You can leave this page; the import keeps going."}{" "}
        <Link
          to="/jobs"
          className="font-medium text-primary underline-offset-4 hover:underline"
        >
          Open jobs
          <ChevronRight className="inline size-3.5" aria-hidden />
        </Link>
      </p>
    </div>
  )
}

/** Upload a ListenBrainz export or Last.fm CSV; progress via the job. */
function ImportHistory() {
  const upload = useImportListens()
  const [format, setFormat] = React.useState<ImportFormat>("listenbrainz_zip")
  const [file, setFile] = React.useState<File | null>(null)
  const [error, setError] = React.useState<string | null>(null)
  const [jobId, setJobId] = React.useState<number | null>(null)
  const fileRef = React.useRef<HTMLInputElement>(null)
  const headingId = React.useId()
  const formatId = React.useId()
  const fileId = React.useId()
  const errorId = React.useId()

  const tooBig = file !== null && file.size > IMPORT_MAX_BYTES

  return (
    <section aria-labelledby={headingId} className="flex flex-col gap-4">
      <div className="flex flex-col gap-0.5">
        <SubHeading id={headingId}>Import history</SubHeading>
        <p className="text-sm text-muted-foreground">
          Bring in plays from before MusicBuddy. Duplicates are skipped, so
          importing twice is safe.
        </p>
      </div>
      <form
        onSubmit={(e) => {
          e.preventDefault()
          if (!file) return
          if (tooBig) {
            setError(
              "That file is over 200 MiB. Split the export and upload the parts."
            )
            return
          }
          setError(null)
          upload.mutate(
            { file, format },
            {
              onSuccess: (r) => {
                setJobId(r.id)
                setFile(null)
                if (fileRef.current) fileRef.current.value = ""
              },
              onError: (err) => {
                if (!(err instanceof ApiError)) return
                if (err.status === 413)
                  setError(
                    "That file is over 200 MiB. Split the export and upload the parts."
                  )
                else if ([400, 422].includes(err.status))
                  setError(errorMessage(err))
              },
            }
          )
        }}
      >
        <FieldGroup className="gap-4">
          <div className="grid gap-4 sm:grid-cols-2">
            <Field>
              <FieldLabel htmlFor={formatId}>Format</FieldLabel>
              <Select
                value={format}
                onValueChange={(v) => {
                  setFormat(v as ImportFormat)
                  setError(null)
                }}
              >
                <SelectTrigger id={formatId} className="w-full">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectGroup>
                    {IMPORT_FORMATS.map((f) => (
                      <SelectItem key={f} value={f}>
                        {FORMAT_LABELS[f]}
                      </SelectItem>
                    ))}
                  </SelectGroup>
                </SelectContent>
              </Select>
            </Field>
            <Field data-invalid={error ? true : undefined}>
              <FieldLabel htmlFor={fileId}>File</FieldLabel>
              <Input
                ref={fileRef}
                id={fileId}
                type="file"
                accept={FORMAT_ACCEPT[format]}
                aria-invalid={error ? true : undefined}
                aria-describedby={error ? errorId : undefined}
                onChange={(e) => {
                  const next = e.target.files?.[0] ?? null
                  setFile(next)
                  setError(
                    next && next.size > IMPORT_MAX_BYTES
                      ? "That file is over 200 MiB. Split the export and upload the parts."
                      : null
                  )
                }}
              />
            </Field>
          </div>
          {error ? (
            <FieldError id={errorId}>{error}</FieldError>
          ) : (
            <FieldDescription>
              {file
                ? `${file.name} · ${formatBytes(file.size)}`
                : "Up to 200 MiB per file."}
            </FieldDescription>
          )}
          <div>
            <Button
              type="submit"
              disabled={!file || tooBig || upload.isPending}
            >
              {upload.isPending ? (
                <Spinner data-icon="inline-start" />
              ) : (
                <Upload data-icon="inline-start" />
              )}
              Upload and import
            </Button>
          </div>
        </FieldGroup>
      </form>
      {jobId !== null && <ImportProgress key={jobId} jobId={jobId} />}
    </section>
  )
}

/** Now Playing and named history are shared with the household; say so here. */
function PrivacyNote() {
  return (
    <div
      role="note"
      className="flex items-start gap-2 rounded-lg bg-muted/60 p-3 text-sm text-muted-foreground"
    >
      <Users className="mt-0.5 size-4 shrink-0" aria-hidden />
      <p>
        Everyone in your household can see what you're playing right now and
        your recent plays in the household stats.
      </p>
    </div>
  )
}

/** Settings > Listening: every user. */
export function ListeningCard() {
  return (
    <Card id="listening" className="scroll-mt-6">
      <CardHeader>
        <CardTitle className="font-semibold">Listening</CardTitle>
        <CardDescription>
          How your plays reach MusicBuddy, where they go next, and your older
          history.
        </CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col gap-6">
        <PrivacyNote />
        <SubmissionToken />
        <Separator />
        <Relays />
        <Separator />
        <ImportHistory />
      </CardContent>
    </Card>
  )
}
