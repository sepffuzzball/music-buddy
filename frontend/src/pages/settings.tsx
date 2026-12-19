import * as React from "react"
import { Link } from "@tanstack/react-router"
import { Check, ChevronRight, ExternalLink, Link2, Unlink } from "lucide-react"

import { useCurrentUser, useIsDemo, useVersion, type TidalKind } from "@/api"
import { DiscoveryCard } from "@/components/discovery-settings"
import { ImportLibraryButton } from "@/components/library-actions"
import { ListeningCard } from "@/components/listening-settings"
import { PageHeader } from "@/components/page-header"
import { PlexCard } from "@/components/plex-settings"
import { ServerSettingsSections } from "@/components/server-settings"
import { SettingRow as Row } from "@/components/setting-row"
import { ThemePicker } from "@/components/theme-picker"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { InputGroup, InputGroupInput } from "@/components/ui/input-group"
import { Separator } from "@/components/ui/separator"
import { Skeleton } from "@/components/ui/skeleton"
import { Spinner } from "@/components/ui/spinner"
import {
  useCompleteTidal,
  useConnectPersonalTidal,
  useConnectTidal,
  useDisconnectTidal,
  useTidalStatus,
} from "@/hooks/use-library"

/** Admin-only: the shared download account finishes by pasting the address. */
function DownloadSignIn({ url, onDone }: { url: string; onDone: () => void }) {
  // Simulated sign-ins (demo, dev fake) answer with a local address; prefill
  // it so the flow can be finished without leaving the app.
  const simulated = !/^https?:/i.test(url)
  const [redirect, setRedirect] = React.useState(
    simulated ? new URL(url, window.location.origin).toString() : ""
  )
  const complete = useCompleteTidal()
  const inputId = "tidal-redirect-download"

  return (
    <form
      className="flex flex-col gap-3 rounded-lg bg-muted/60 p-3"
      onSubmit={(e) => {
        e.preventDefault()
        complete.mutate(redirect.trim(), { onSuccess: onDone })
      }}
    >
      <ol className="flex list-decimal flex-col gap-1 pl-5 text-sm text-muted-foreground marker:text-foreground/60">
        <li>
          {simulated ? (
            "Simulated sign-in: no TIDAL account is needed here."
          ) : (
            <>
              <a
                href={url}
                target="_blank"
                rel="noreferrer noopener"
                className="inline-flex items-center gap-1 font-medium text-primary underline-offset-4 hover:underline"
              >
                Sign in to TIDAL with the shared account
                <ExternalLink className="size-3.5" aria-hidden />
              </a>{" "}
              in a new tab.
            </>
          )}
        </li>
        <li>Paste the address TIDAL ends on, then finish linking.</li>
      </ol>
      <div className="flex flex-col gap-2 sm:flex-row">
        <label htmlFor={inputId} className="sr-only">
          Address after TIDAL sign-in
        </label>
        <InputGroup className="flex-1">
          <InputGroupInput
            id={inputId}
            value={redirect}
            onChange={(e) => setRedirect(e.target.value)}
            placeholder="https://…?code=…"
            className="font-mono text-xs"
            autoComplete="off"
            spellCheck={false}
          />
        </InputGroup>
        <div className="flex gap-2">
          <Button
            type="submit"
            disabled={!redirect.trim() || complete.isPending}
          >
            {complete.isPending ? (
              <Spinner data-icon="inline-start" />
            ) : (
              <Check data-icon="inline-start" />
            )}
            Finish linking
          </Button>
          <Button type="button" variant="ghost" onClick={onDone}>
            Cancel
          </Button>
        </div>
      </div>
    </form>
  )
}

function LinkBadge({ linked }: { linked: boolean }) {
  return (
    <Badge variant={linked ? "soft" : "secondary"}>
      {linked ? "Linked" : "Not linked"}
    </Badge>
  )
}

function UnlinkButton({ kind, label }: { kind: TidalKind; label: string }) {
  const disconnect = useDisconnectTidal()
  return (
    <Button
      size="sm"
      variant="outline"
      disabled={disconnect.isPending}
      aria-label={`Unlink ${label}`}
      onClick={() => disconnect.mutate(kind)}
    >
      {disconnect.isPending ? (
        <Spinner data-icon="inline-start" />
      ) : (
        <Unlink data-icon="inline-start" />
      )}
      Unlink
    </Button>
  )
}

/** Any user: same-tab sign-in; the server callback returns to /settings. */
function PersonalAccount({ linked }: { linked: boolean }) {
  const connect = useConnectPersonalTidal()
  const busy = connect.isPending || connect.isSuccess
  return (
    <Row
      label="Your TIDAL account"
      description="Your own favorites, used only for discovery recommendations. It never powers search or downloads."
    >
      <div className="flex items-center gap-2">
        <LinkBadge linked={linked} />
        {linked ? (
          <UnlinkButton kind="personal" label="your TIDAL account" />
        ) : (
          <Button
            size="sm"
            disabled={busy}
            aria-label="Connect your TIDAL account"
            onClick={() => connect.mutate(undefined)}
          >
            {busy ? (
              <Spinner data-icon="inline-start" />
            ) : (
              <Link2 data-icon="inline-start" />
            )}
            {busy ? "Opening TIDAL…" : "Connect"}
          </Button>
        )}
      </div>
    </Row>
  )
}

/** Admin-only actions: the shared account powers catalog search and downloads. */
function DownloadAccount({
  linked,
  admin,
}: {
  linked: boolean
  admin: boolean
}) {
  const connect = useConnectTidal()
  const [url, setUrl] = React.useState<string | null>(null)
  return (
    <div className="flex flex-col gap-3 py-4 first:pt-0 last:pb-0">
      <Row
        label="Shared download account"
        description={
          admin
            ? "Powers TIDAL search and lossless downloads for the whole household."
            : "Powers TIDAL search and lossless downloads for the household. An admin links it."
        }
      >
        <div className="flex items-center gap-2">
          <LinkBadge linked={linked} />
          {admin &&
            (linked ? (
              <UnlinkButton kind="download" label="shared download account" />
            ) : (
              <Button
                size="sm"
                disabled={connect.isPending || url !== null}
                aria-label="Connect shared download account"
                onClick={() =>
                  connect.mutate("download", {
                    onSuccess: (result) => setUrl(result.url),
                  })
                }
              >
                {connect.isPending ? (
                  <Spinner data-icon="inline-start" />
                ) : (
                  <Link2 data-icon="inline-start" />
                )}
                Connect
              </Button>
            ))}
        </div>
      </Row>
      {admin && url && !linked && (
        <DownloadSignIn key={url} url={url} onDone={() => setUrl(null)} />
      )}
    </div>
  )
}

function TidalCard({ admin }: { admin: boolean }) {
  const { data, isPending, error } = useTidalStatus()

  return (
    <Card>
      <CardHeader>
        <CardTitle className="font-semibold">TIDAL</CardTitle>
        <CardDescription>
          Link your own account for discovery. The household shares one download
          account for search and downloads.
        </CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col divide-y">
        {isPending ? (
          <div className="flex flex-col gap-3" aria-hidden>
            <Skeleton className="h-10" />
            <Skeleton className="h-10" />
          </div>
        ) : error ? (
          <p role="alert" className="text-sm text-destructive">
            Couldn't load TIDAL status: {error.message}
          </p>
        ) : !data.configured ? (
          <p className="text-sm text-muted-foreground">
            TIDAL isn't configured on this server yet. Add its client settings
            to the server configuration, then link accounts here.
          </p>
        ) : (
          <>
            <PersonalAccount linked={data.personal} />
            <DownloadAccount linked={data.download} admin={admin} />
          </>
        )}
      </CardContent>
    </Card>
  )
}

function LibraryCard({ admin }: { admin: boolean }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="font-semibold">Library</CardTitle>
        <CardDescription>
          Your Plex music folder, downloads and the work behind them.
        </CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col divide-y">
        {admin && (
          <Row
            label="Import"
            description="Scan the music folder and match files to MusicBrainz. Unsure matches go to Review."
          >
            <ImportLibraryButton />
          </Row>
        )}
        <Row
          label="Review"
          description="Confirm low-confidence matches from the last import."
        >
          <Button asChild variant="outline" size="sm">
            <Link to="/library" search={{ tab: "review" }}>
              Open review
              <ChevronRight data-icon="inline-end" />
            </Link>
          </Button>
        </Row>
        <Row
          label="Downloads"
          description="The queue, finished downloads and failures."
        >
          <Button asChild variant="outline" size="sm">
            <Link to="/downloads">
              Open downloads
              <ChevronRight data-icon="inline-end" />
            </Link>
          </Button>
        </Row>
        <Row
          label="Jobs"
          description="Pause, resume, retry or cancel background work."
        >
          <Button asChild variant="outline" size="sm">
            <Link to="/jobs">
              Open jobs
              <ChevronRight data-icon="inline-end" />
            </Link>
          </Button>
        </Row>
      </CardContent>
    </Card>
  )
}

export function SettingsPage() {
  const user = useCurrentUser()
  const demo = useIsDemo()
  const { data: version } = useVersion()

  return (
    <>
      <PageHeader
        title="Settings"
        description="Preferences for your account and this MusicBuddy server."
      />
      <div className="grid max-w-3xl gap-6">
        <Card>
          <CardHeader>
            <CardTitle className="font-semibold">Appearance</CardTitle>
            <CardDescription>
              Saved to your account, so it follows you to every device.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <Row
              label="Theme"
              description="System follows your device's light or dark setting."
              className="sm:flex-col sm:items-stretch"
            >
              <ThemePicker />
            </Row>
          </CardContent>
        </Card>

        <TidalCard admin={user.role === "admin"} />

        <ListeningCard />

        <DiscoveryCard />

        {user.role === "admin" && <PlexCard />}

        <LibraryCard admin={user.role === "admin"} />

        {user.role === "admin" && <ServerSettingsSections />}

        <Card>
          <CardHeader>
            <CardTitle className="font-semibold">Account</CardTitle>
          </CardHeader>
          <CardContent className="flex flex-col divide-y">
            <Row label={user.name} description={`Signed in as ${user.role}`}>
              <Button asChild variant="outline" size="sm">
                <Link to="/profile">
                  Open profile
                  <ChevronRight data-icon="inline-end" />
                </Link>
              </Button>
            </Row>
            {user.role === "admin" && (
              <Row
                label="Household members"
                description="See who can sign in and their roles."
              >
                <Button asChild variant="outline" size="sm">
                  <Link to="/users">
                    Manage users
                    <ChevronRight data-icon="inline-end" />
                  </Link>
                </Button>
              </Row>
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle className="font-semibold">About</CardTitle>
          </CardHeader>
          <CardContent className="flex flex-col gap-3 text-sm">
            <div className="flex justify-between gap-4">
              <span className="text-muted-foreground">Version</span>
              <span className="font-mono">
                {version ? version.version : "…"}
              </span>
            </div>
            <Separator />
            <div className="flex justify-between gap-4">
              <span className="text-muted-foreground">Mode</span>
              {demo ? (
                <Badge variant="soft">Demo · sample data</Badge>
              ) : (
                <span>Production</span>
              )}
            </div>
            <Separator />
            <div className="flex justify-between gap-4">
              <span className="text-muted-foreground">API documentation</span>
              {demo ? (
                <span className="text-muted-foreground">
                  Served by the backend
                </span>
              ) : (
                <a
                  href="/api/docs"
                  className="text-primary underline-offset-4 hover:underline"
                >
                  /api/docs
                </a>
              )}
            </div>
          </CardContent>
        </Card>
      </div>
    </>
  )
}
