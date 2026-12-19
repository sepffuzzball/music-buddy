import * as React from "react"
import { RefreshCw, TriangleAlert, Webhook } from "lucide-react"

import type { PlexAccount, User } from "@/api"
import { CopyField, RotateConfirm } from "@/components/copy-field"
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
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectSeparator,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Separator } from "@/components/ui/separator"
import { Skeleton } from "@/components/ui/skeleton"
import { Spinner } from "@/components/ui/spinner"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import {
  useMapPlexAccount,
  usePlexAccounts,
  usePlexWebhook,
  useRotatePlexWebhook,
} from "@/hooks/use-listening"
import { useHouseholdUsers } from "@/hooks/use-monitoring"

/** INT-07: Plex reports account 0 while guest access is on. */
function AccountZeroWarning() {
  return (
    <Alert variant="destructive">
      <TriangleAlert />
      <AlertTitle>Some plays arrive without an account</AlertTitle>
      <AlertDescription>
        <p>
          Plex sent plays as account 0, which happens while guest access is on.
          MusicBuddy can't tell whose they are, so they stay unattributed.
        </p>
        <ul className="mt-1 list-disc pl-5">
          <li>
            In Plex, turn off guest access (Settings, then Users &amp; Sharing).
          </li>
          <li>
            Make sure each person plays from their own Plex Home user, not a
            shared one.
          </li>
        </ul>
      </AlertDescription>
    </Alert>
  )
}

/** INT-06: the webhook URL is a secret, shown once after it is made. */
function WebhookSection() {
  const status = usePlexWebhook(true)
  const rotate = useRotatePlexWebhook()
  const [url, setUrl] = React.useState<string | null>(null)
  const [confirm, setConfirm] = React.useState(false)
  const headingId = React.useId()

  const run = (action: "create" | "rotate") =>
    rotate.mutate(action, {
      onSuccess: (r) => {
        setUrl(r.url)
        rotate.reset()
      },
    })
  const exists = url !== null || status.data?.exists === true

  return (
    <section aria-labelledby={headingId} className="flex flex-col gap-4">
      {status.data?.account_zero_warning && <AccountZeroWarning />}
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="flex flex-col gap-0.5">
          <h3 id={headingId} className="text-sm font-semibold">
            Webhook
          </h3>
          <p className="text-sm text-muted-foreground">
            Plex tells MusicBuddy what everyone plays, as it happens. Webhooks
            need Plex Pass on the server owner&apos;s account and cover shared
            users too.
          </p>
        </div>
        <div className="flex shrink-0 items-center gap-2">
          {status.isPending ? (
            <Skeleton className="h-8 w-32" />
          ) : status.isError ? null : (
            <>
              <Badge variant={exists ? "soft" : "secondary"}>
                {exists ? "Active" : "Not set up"}
              </Badge>
              {exists ? (
                <Button
                  size="sm"
                  variant="outline"
                  disabled={rotate.isPending}
                  onClick={() => setConfirm(true)}
                >
                  {rotate.isPending ? (
                    <Spinner data-icon="inline-start" />
                  ) : (
                    <RefreshCw data-icon="inline-start" />
                  )}
                  Rotate URL
                </Button>
              ) : (
                <Button
                  size="sm"
                  disabled={rotate.isPending}
                  onClick={() => run("create")}
                >
                  {rotate.isPending ? (
                    <Spinner data-icon="inline-start" />
                  ) : (
                    <Webhook data-icon="inline-start" />
                  )}
                  Create webhook URL
                </Button>
              )}
            </>
          )}
        </div>
      </div>
      {status.isError && (
        <p role="alert" className="text-sm text-destructive">
          Couldn't load the webhook status: {status.error.message}
        </p>
      )}
      {url && (
        <CopyField
          label="Webhook URL"
          value={url}
          copyLabel="Copy webhook URL"
          description="Copy it now: it is only shown once. Anyone with this URL can post plays."
        />
      )}
      <ol className="flex list-decimal flex-col gap-1 rounded-lg bg-muted/60 p-3 pl-8 text-sm text-muted-foreground marker:text-foreground/60">
        <li>
          {url
            ? "Copy the URL above."
            : exists
              ? "Rotate to get a new URL (the current one keeps working until you do)."
              : "Create the webhook URL."}
        </li>
        <li>
          In Plex Web, sign in as the server owner and open Settings, then
          Webhooks.
        </li>
        <li>Choose Add Webhook, paste the URL and save.</li>
      </ol>
      <RotateConfirm
        open={confirm}
        onOpenChange={setConfirm}
        title="Rotate the Plex webhook URL?"
        description="You get a new URL. The old one stops working right away, so plays from Plex are lost until you replace it in Plex Settings, Webhooks."
        keepLabel="Keep current URL"
        confirmLabel="Rotate URL"
        onConfirm={() => run("rotate")}
      />
    </section>
  )
}

const NOBODY = "none"

function AccountRow({
  account,
  users,
}: {
  account: PlexAccount
  users: User[]
}) {
  const map = useMapPlexAccount()
  const label = account.name
  const value = account.user ? String(account.user.id) : NOBODY
  return (
    <TableRow>
      <TableCell className="max-w-40 whitespace-normal sm:max-w-56">
        <div className="flex flex-col">
          <span className="font-medium break-words">{account.name}</span>
          <span className="text-xs text-muted-foreground">
            Server account {account.server_account_id}
          </span>
          {account.unattributed_listens > 0 && (
            <span className="mt-1 sm:hidden">
              <Badge variant="warning">
                {account.unattributed_listens.toLocaleString("en")} unattributed
              </Badge>
            </span>
          )}
        </div>
      </TableCell>
      <TableCell>
        <div className="flex items-center gap-2">
          <Select
            value={value}
            disabled={map.isPending}
            onValueChange={(v) =>
              map.mutate({
                id: account.id,
                userId: v === NOBODY ? null : Number(v),
                label,
              })
            }
          >
            <SelectTrigger
              size="sm"
              aria-label={`Member for ${account.name}`}
              className="w-36 sm:w-44"
            >
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectGroup>
                <SelectItem value={NOBODY}>Nobody</SelectItem>
              </SelectGroup>
              <SelectSeparator />
              <SelectGroup>
                {users.map((u) => (
                  <SelectItem key={u.id} value={String(u.id)}>
                    {u.name}
                  </SelectItem>
                ))}
              </SelectGroup>
            </SelectContent>
          </Select>
          {map.isPending && <Spinner aria-label="Saving" />}
        </div>
      </TableCell>
      <TableCell className="hidden text-right tabular-nums sm:table-cell">
        {account.unattributed_listens > 0 ? (
          <Badge variant="warning">
            {account.unattributed_listens.toLocaleString("en")}
          </Badge>
        ) : (
          <span className="text-muted-foreground">0</span>
        )}
      </TableCell>
    </TableRow>
  )
}

/** Which household member each Plex server account plays for. */
function AccountsSection() {
  const accounts = usePlexAccounts(true)
  const users = useHouseholdUsers(true)
  const headingId = React.useId()
  const items = accounts.data?.items ?? []
  return (
    <section aria-labelledby={headingId} className="flex flex-col gap-4">
      <div className="flex flex-col gap-0.5">
        <h3 id={headingId} className="text-sm font-semibold">
          Accounts
        </h3>
        <p className="text-sm text-muted-foreground">
          Plex reports a server-local account with each play. Pick who each one
          is; their unattributed plays move to that person.
        </p>
      </div>
      {accounts.isPending || users.isPending ? (
        <div className="flex flex-col gap-3" aria-hidden>
          <Skeleton className="h-10" />
          <Skeleton className="h-10" />
        </div>
      ) : accounts.isError ? (
        <p role="alert" className="text-sm text-destructive">
          Couldn't load Plex accounts: {accounts.error.message}
        </p>
      ) : items.length ? (
        <Table aria-labelledby={headingId}>
          <TableHeader>
            <TableRow>
              <TableHead scope="col">Plex account</TableHead>
              <TableHead scope="col">Member</TableHead>
              <TableHead
                scope="col"
                className="hidden text-right sm:table-cell"
              >
                Unattributed plays
              </TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {items.map((a) => (
              <AccountRow key={a.id} account={a} users={users.data ?? []} />
            ))}
          </TableBody>
        </Table>
      ) : (
        <p className="text-sm text-muted-foreground">
          No Plex accounts yet. They appear after the first play arrives through
          the webhook.
        </p>
      )}
    </section>
  )
}

/** Settings > Plex: admins only. */
export function PlexCard() {
  return (
    <Card id="plex" className="scroll-mt-6">
      <CardHeader>
        <CardTitle className="font-semibold">Plex</CardTitle>
        <CardDescription>
          Plays from Plex and Plexamp, and who each Plex account belongs to.
        </CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col gap-6">
        <WebhookSection />
        <Separator />
        <AccountsSection />
      </CardContent>
    </Card>
  )
}
