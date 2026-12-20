import * as React from "react"
import {
  CircleAlert,
  KeyRound,
  Lock,
  ShieldOff,
  Sparkles,
  Users,
} from "lucide-react"

import {
  useCurrentUser,
  type LoginAccess,
  type User,
  type UserPatch,
} from "@/api"
import { MemberDiscoveryDialog } from "@/components/discovery-settings"
import { EmptyState } from "@/components/empty-state"
import { PageHeader } from "@/components/page-header"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import { Avatar, AvatarFallback } from "@/components/ui/avatar"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Field, FieldError, FieldLabel } from "@/components/ui/field"
import {
  InputGroup,
  InputGroupAddon,
  InputGroupInput,
  InputGroupText,
} from "@/components/ui/input-group"
import { Skeleton } from "@/components/ui/skeleton"
import { Spinner } from "@/components/ui/spinner"
import { Switch } from "@/components/ui/switch"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { useHouseholdUsers, useUpdateUser } from "@/hooks/use-monitoring"
import { initials } from "@/lib/format"
import { fieldErrors, parseQuota } from "@/lib/monitoring"
import { themeLabel } from "@/lib/theme"

type QuotaKey = "quota_artists_week" | "quota_gb_week"

/** Saves on blur or Enter; blank means no limit (USR-05). */
function QuotaInput({
  user,
  field,
  label,
  unit,
  serverError,
  onSave,
  saving,
}: {
  user: User
  field: QuotaKey
  label: string
  unit: string
  serverError?: string
  onSave: (patch: UserPatch) => void
  saving: boolean
}) {
  const current = user[field] ?? null
  const [text, setText] = React.useState(
    current === null ? "" : String(current)
  )
  const [error, setError] = React.useState<string | null>(null)
  const id = `${field}-${user.id}`
  const decimals = field === "quota_gb_week"

  const commit = () => {
    const value = parseQuota(text, { decimals })
    if (value === undefined) {
      setError(
        decimals
          ? "Enter a number of GB, or leave blank for no limit."
          : "Enter a whole number, or leave blank for no limit."
      )
      return
    }
    setError(null)
    if (value !== current) onSave({ [field]: value })
  }

  const shown = error ?? serverError
  return (
    <Field data-invalid={shown ? true : undefined} className="gap-1.5">
      <FieldLabel htmlFor={id} className="text-xs text-muted-foreground">
        {label}
      </FieldLabel>
      <InputGroup className="w-full md:w-36">
        <InputGroupInput
          id={id}
          inputMode={decimals ? "decimal" : "numeric"}
          value={text}
          placeholder="No limit"
          onChange={(e) => setText(e.target.value)}
          onBlur={commit}
          onKeyDown={(e) => {
            if (e.key === "Enter") {
              e.preventDefault()
              commit()
            }
          }}
          aria-invalid={shown ? true : undefined}
          aria-describedby={shown ? `${id}-error` : undefined}
          className="tabular-nums"
        />
        <InputGroupAddon align="inline-end">
          {saving ? <Spinner /> : <InputGroupText>{unit}</InputGroupText>}
        </InputGroupAddon>
      </InputGroup>
      {shown && <FieldError id={`${id}-error`}>{shown}</FieldError>}
    </Field>
  )
}

const ACCESS_LABEL: Record<LoginAccess, string> = {
  profile: "Listening only",
  granted: "Can sign in",
  configured: "Set by config",
  bootstrap: "Bootstrap",
}

/** How this person signs in, if at all (Plex profiles need a grant). */
function AccessBadge({ access }: { access: LoginAccess }) {
  const label = ACCESS_LABEL[access]
  if (access === "configured") {
    return (
      <Tooltip>
        <TooltipTrigger asChild>
          <Badge variant="outline" tabIndex={0} className="cursor-help">
            {label}
          </Badge>
        </TooltipTrigger>
        <TooltipContent side="top" className="max-w-64">
          Sign-in comes from PLEX_ADMIN_IDS or PLEX_MEMBER_IDS on the server.
          Change it there.
        </TooltipContent>
      </Tooltip>
    )
  }
  return (
    <Badge variant={access === "granted" ? "soft" : "outline"}>{label}</Badge>
  )
}

/** Grant (no confirmation) or revoke (confirmed) sign-in for Plex profiles. */
function LoginAction({
  user,
  pending,
  onChange,
}: {
  user: User
  pending: boolean
  onChange: (granted: boolean, done: () => void) => void
}) {
  const [confirm, setConfirm] = React.useState(false)
  if (user.login_access === "profile") {
    return (
      <Button
        variant="outline"
        className="h-10 md:h-8"
        disabled={pending}
        aria-label={`Grant login to ${user.name}`}
        onClick={() => onChange(true, () => {})}
      >
        {pending ? (
          <Spinner data-icon="inline-start" />
        ) : (
          <KeyRound data-icon="inline-start" />
        )}
        Grant login
      </Button>
    )
  }
  if (user.login_access !== "granted") return null
  return (
    <>
      <Button
        variant="outline"
        className="h-10 md:h-8"
        disabled={pending}
        aria-label={`Revoke login for ${user.name}`}
        onClick={() => setConfirm(true)}
      >
        {pending ? (
          <Spinner data-icon="inline-start" />
        ) : (
          <ShieldOff data-icon="inline-start" />
        )}
        Revoke login
      </Button>
      <AlertDialog
        open={confirm}
        onOpenChange={(open) => !pending && setConfirm(open)}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Revoke login for {user.name}?</AlertDialogTitle>
            <AlertDialogDescription>
              They are signed out on every device right away and can no longer
              sign in. Their listening history, profile and recommendations
              stay, and you can grant login again later.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={pending}>
              Keep access
            </AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              disabled={pending}
              onClick={(e) => {
                // Stay open with a spinner until the server answers.
                e.preventDefault()
                onChange(false, () => setConfirm(false))
              }}
            >
              {pending && <Spinner data-icon="inline-start" />}
              Revoke login
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  )
}

function MemberRow({ user, me }: { user: User; me: number }) {
  const update = useUpdateUser()
  const [errors, setErrors] = React.useState<Record<string, string>>({})
  const save = (patch: UserPatch, done?: () => void) =>
    update.mutate(
      { id: user.id, name: user.name, patch },
      {
        onSuccess: () => setErrors({}),
        onError: (e) => setErrors(fieldErrors(e)),
        onSettled: () => done?.(),
      }
    )
  const savingField = (key: keyof UserPatch) =>
    update.isPending && update.variables?.patch[key] !== undefined
  const approvalId = `needs-approval-${user.id}`
  const [discoveryOpen, setDiscoveryOpen] = React.useState(false)
  const access = user.login_access
  const listeningOnly = access === "profile"
  const loginPending = savingField("plex_login_granted")

  return (
    <li className="grid gap-4 rounded-xl bg-card p-4 ring-1 ring-foreground/10 md:grid-cols-[minmax(0,1fr)_auto_auto_auto_auto] md:items-center md:gap-6">
      <div className="flex min-w-0 items-center gap-3">
        <Avatar className="size-9">
          <AvatarFallback className="bg-muted text-xs font-semibold">
            {initials(user.name)}
          </AvatarFallback>
        </Avatar>
        <div className="flex min-w-0 flex-col gap-1">
          <p className="truncate font-medium">
            {user.name}
            {user.id === me && (
              <span className="ml-2 text-xs text-muted-foreground">(you)</span>
            )}
          </p>
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-muted-foreground">
            {!listeningOnly && (
              <Badge variant={user.role === "admin" ? "soft" : "secondary"}>
                {user.role === "admin" ? "Admin" : "Member"}
              </Badge>
            )}
            {access && <AccessBadge access={access} />}
            {user.plex_account_id != null && (
              <span
                className="font-mono tabular-nums"
                title="plex.tv account ID"
              >
                <span className="sr-only">plex.tv ID </span>
                {user.plex_account_id}
              </span>
            )}
            {!listeningOnly && <span>Theme: {themeLabel(user.theme)}</span>}
          </div>
        </div>
      </div>
      {user.role === "admin" ? (
        <p className="text-xs text-muted-foreground md:col-span-3 md:text-right">
          Admins have no approvals or quotas.
        </p>
      ) : (
        <>
          <Field
            orientation="horizontal"
            className="w-auto justify-between gap-3 md:flex-col md:items-start md:gap-1.5"
          >
            <FieldLabel
              htmlFor={approvalId}
              className="text-sm md:text-xs md:text-muted-foreground"
            >
              Needs approval
            </FieldLabel>
            <div className="flex h-8 items-center gap-2">
              <Switch
                id={approvalId}
                checked={user.needs_approval ?? false}
                disabled={savingField("needs_approval")}
                onCheckedChange={(checked) => save({ needs_approval: checked })}
              />
              {savingField("needs_approval") && <Spinner />}
            </div>
          </Field>
          <div className="grid grid-cols-2 gap-3 md:contents">
            <QuotaInput
              key={`a-${user.quota_artists_week ?? ""}`}
              user={user}
              field="quota_artists_week"
              label="Artists per week"
              unit="artists"
              serverError={errors.quota_artists_week}
              saving={savingField("quota_artists_week")}
              onSave={save}
            />
            <QuotaInput
              key={`g-${user.quota_gb_week ?? ""}`}
              user={user}
              field="quota_gb_week"
              label="Downloads per week"
              unit="GB"
              serverError={errors.quota_gb_week}
              saving={savingField("quota_gb_week")}
              onSave={save}
            />
          </div>
        </>
      )}
      <div className="flex flex-wrap gap-2 *:flex-1 md:flex-nowrap md:*:flex-none">
        <Button
          variant="outline"
          className="h-10 md:h-8"
          aria-label={`Discovery settings for ${user.name}`}
          onClick={() => setDiscoveryOpen(true)}
        >
          <Sparkles data-icon="inline-start" />
          Discovery
        </Button>
        <LoginAction
          user={user}
          pending={loginPending}
          onChange={(granted, done) =>
            save({ plex_login_granted: granted }, done)
          }
        />
      </div>
      <MemberDiscoveryDialog
        user={user}
        open={discoveryOpen}
        onOpenChange={setDiscoveryOpen}
      />
    </li>
  )
}

export function UsersPage() {
  const me = useCurrentUser()
  const isAdmin = me.role === "admin"
  const users = useHouseholdUsers(isAdmin)

  return (
    <>
      <PageHeader
        title="Users"
        description="Everyone in the household: people who sign in with their own Plex account, and listening profiles from Plex account sync."
      />
      {!isAdmin ? (
        <EmptyState
          icon={Lock}
          title="Admins only"
          description="Ask a household admin if you need to change who can sign in."
        />
      ) : users.isPending ? (
        <div className="flex flex-col gap-2" aria-busy="true">
          <Skeleton className="h-16" />
          <Skeleton className="h-16" />
          <Skeleton className="h-16" />
        </div>
      ) : users.isError ? (
        <EmptyState
          icon={CircleAlert}
          title="Could not load users"
          description={users.error.message}
        >
          <Button onClick={() => void users.refetch()}>Try again</Button>
        </EmptyState>
      ) : users.data.length === 0 ? (
        <EmptyState
          icon={Users}
          title="No users yet"
          description="Plex account sync adds a listening profile for each person on your Plex server. Grant a profile login here to let them sign in."
        />
      ) : (
        <div className="flex flex-col gap-3">
          <p className="text-sm text-muted-foreground">
            Members who need approval send their adds to{" "}
            <span className="font-medium text-foreground">
              Downloads › Approvals
            </span>
            . Weekly quotas count artists added and GB downloaded; leave blank
            for no limit. Discovery sets each person's auto-add rules.
          </p>
          <p className="text-sm text-muted-foreground">
            Plex account sync adds a listening profile for everyone on your Plex
            server, even if they never sign in here. Profiles are{" "}
            <span className="font-medium text-foreground">listening only</span>{" "}
            until you grant login, which gives member access. Numbers next to
            names are plex.tv account IDs.
          </p>
          <ul className="flex flex-col gap-2" aria-label="Household members">
            {users.data.map((u) => (
              <MemberRow key={u.id} user={u} me={me.id} />
            ))}
          </ul>
        </div>
      )}
    </>
  )
}
