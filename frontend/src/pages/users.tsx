import * as React from "react"
import { CircleAlert, Lock, Sparkles, Users } from "lucide-react"

import { useCurrentUser, type User, type UserPatch } from "@/api"
import { MemberDiscoveryDialog } from "@/components/discovery-settings"
import { EmptyState } from "@/components/empty-state"
import { PageHeader } from "@/components/page-header"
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

function MemberRow({ user, me }: { user: User; me: number }) {
  const update = useUpdateUser()
  const [errors, setErrors] = React.useState<Record<string, string>>({})
  const save = (patch: UserPatch) =>
    update.mutate(
      { id: user.id, name: user.name, patch },
      {
        onSuccess: () => setErrors({}),
        onError: (e) => setErrors(fieldErrors(e)),
      }
    )
  const savingField = (key: keyof UserPatch) =>
    update.isPending && update.variables?.patch[key] !== undefined
  const approvalId = `needs-approval-${user.id}`
  const [discoveryOpen, setDiscoveryOpen] = React.useState(false)

  return (
    <li className="grid gap-4 rounded-xl bg-card p-4 ring-1 ring-foreground/10 md:grid-cols-[minmax(0,1fr)_auto_auto_auto_auto] md:items-center md:gap-6">
      <div className="flex min-w-0 items-center gap-3">
        <Avatar className="size-9">
          <AvatarFallback className="bg-muted text-xs font-semibold">
            {initials(user.name)}
          </AvatarFallback>
        </Avatar>
        <div className="min-w-0">
          <p className="truncate font-medium">
            {user.name}
            {user.id === me && (
              <span className="ml-2 text-xs text-muted-foreground">(you)</span>
            )}
          </p>
          <p className="flex items-center gap-2 text-xs text-muted-foreground">
            <Badge variant={user.role === "admin" ? "soft" : "secondary"}>
              {user.role === "admin" ? "Admin" : "Member"}
            </Badge>
            <span>Theme: {themeLabel(user.theme)}</span>
          </p>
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
      <Button
        variant="outline"
        className="h-10 md:h-8"
        aria-label={`Discovery settings for ${user.name}`}
        onClick={() => setDiscoveryOpen(true)}
      >
        <Sparkles data-icon="inline-start" />
        Discovery
      </Button>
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
        description="Household members who can sign in. Everyone signs in with their own Plex account."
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
          description="Members appear here after they sign in with Plex for the first time."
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
