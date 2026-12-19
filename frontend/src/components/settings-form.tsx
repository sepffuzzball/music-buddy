import * as React from "react"
import { ChevronDown, RotateCcw, Save } from "lucide-react"

import type { SettingsPatch } from "@/api"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardAction,
  CardContent,
  CardDescription,
  CardFooter,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from "@/components/ui/collapsible"
import {
  Field,
  FieldContent,
  FieldDescription,
  FieldError,
  FieldLabel,
} from "@/components/ui/field"
import {
  InputGroup,
  InputGroupAddon,
  InputGroupInput,
  InputGroupText,
} from "@/components/ui/input-group"
import { Spinner } from "@/components/ui/spinner"
import { Switch } from "@/components/ui/switch"
import { useUpdateSettings } from "@/hooks/use-monitoring"
import { fieldErrors } from "@/lib/monitoring"
import { cn } from "@/lib/utils"

/* Building blocks shared by the server settings cards (M2, API-02). */

export type Errors = Record<string, string>

/* ------------------------------------------------------------------------ */
/* Building blocks                                                           */
/* ------------------------------------------------------------------------ */

/** Errors that name a field, not just its parent group. */
const leafErrors = (errors: Errors) =>
  Object.keys(errors).filter(
    (k) => !Object.keys(errors).some((o) => o.startsWith(`${k}.`))
  )

/**
 * One settings card with its own draft and Save. 422s from the server land
 * next to the fields they name (UI-06: errors are announced and linked).
 * `validate` runs first and blocks the save; `defaults` adds "Reset to
 * defaults"; `collapsible` hides the form until opened (advanced cards).
 */
export function Section<D>({
  id,
  title,
  description,
  initial,
  toPatch,
  validate,
  defaults,
  collapsible = false,
  extraActions,
  children,
}: {
  id: string
  title: string
  description: string
  initial: D
  toPatch: (draft: D) => SettingsPatch
  validate?: (draft: D) => Errors
  defaults?: D
  collapsible?: boolean
  extraActions?: React.ReactNode
  children: (ctx: {
    draft: D
    set: (patch: Partial<D>) => void
    errors: Errors
  }) => React.ReactNode
}) {
  const update = useUpdateSettings()
  const [draft, setDraft] = React.useState(initial)
  const [errors, setErrors] = React.useState<Errors>({})
  const [open, setOpen] = React.useState(!collapsible)
  const dirty = JSON.stringify(draft) !== JSON.stringify(initial)
  const atDefaults =
    defaults !== undefined && JSON.stringify(draft) === JSON.stringify(defaults)
  // Nested groups report "group.field"; count the fields, not the group.
  const count = validate
    ? leafErrors(errors).length
    : Object.keys(errors).filter((k) => !k.includes(".")).length

  const body = (
    <>
      <CardContent>
        {children({
          draft,
          set: (patch) => setDraft((d) => ({ ...d, ...patch })),
          errors,
        })}
      </CardContent>
      <CardFooter className="flex flex-wrap items-center justify-between gap-2 border-t pt-(--card-spacing) pb-(--card-spacing)">
        <p role="status" className="text-sm text-destructive empty:hidden">
          {count > 0 &&
            `Fix ${count === 1 ? "the highlighted field" : `${count} highlighted fields`} to save.`}
        </p>
        <div className="ml-auto flex flex-wrap gap-2">
          {extraActions}
          {defaults !== undefined && (
            <Button
              type="button"
              variant="outline"
              disabled={atDefaults}
              onClick={() => {
                setDraft(defaults)
                setErrors({})
              }}
            >
              <RotateCcw data-icon="inline-start" />
              Reset to defaults
            </Button>
          )}
          {dirty && (
            <Button
              type="button"
              variant="ghost"
              onClick={() => {
                setDraft(initial)
                setErrors({})
              }}
            >
              {defaults !== undefined ? "Undo changes" : "Reset"}
            </Button>
          )}
          <Button type="submit" disabled={!dirty || update.isPending}>
            {update.isPending ? (
              <Spinner data-icon="inline-start" />
            ) : (
              <Save data-icon="inline-start" />
            )}
            Save {title.toLowerCase()}
          </Button>
        </div>
      </CardFooter>
    </>
  )

  return (
    <Card id={id} className="scroll-mt-6">
      <Collapsible open={open} onOpenChange={setOpen} asChild>
        <form
          noValidate
          aria-labelledby={`${id}-title`}
          className="flex flex-col gap-(--card-spacing)"
          onSubmit={(e) => {
            e.preventDefault()
            const local = validate?.(draft) ?? {}
            if (Object.keys(local).length) {
              setErrors(local)
              return
            }
            update.mutate(
              { patch: toPatch(draft), section: title },
              {
                onSuccess: () => setErrors({}),
                onError: (error) => setErrors(fieldErrors(error)),
              }
            )
          }}
        >
          <CardHeader>
            <CardTitle id={`${id}-title`} className="font-semibold">
              {title}
            </CardTitle>
            <CardDescription>{description}</CardDescription>
            {collapsible && (
              <CardAction>
                <CollapsibleTrigger asChild>
                  <Button type="button" variant="ghost" size="sm">
                    {open ? "Hide" : "Show"}
                    <span className="sr-only"> {title.toLowerCase()}</span>
                    <ChevronDown
                      data-icon="inline-end"
                      className={cn(
                        "transition-transform",
                        open && "rotate-180"
                      )}
                    />
                  </Button>
                </CollapsibleTrigger>
              </CardAction>
            )}
          </CardHeader>
          {collapsible ? (
            <CollapsibleContent className="flex flex-col gap-(--card-spacing)">
              {body}
            </CollapsibleContent>
          ) : (
            body
          )}
        </form>
      </Collapsible>
    </Card>
  )
}

export function NumberField({
  id,
  label,
  description,
  value,
  onChange,
  error,
  unit,
  step = "any",
  min,
  max,
}: {
  id: string
  label: string
  description?: string
  value: string
  onChange: (value: string) => void
  error?: string
  unit?: string
  step?: string
  min?: number
  max?: number
}) {
  const errorId = `${id}-error`
  const descId = `${id}-desc`
  return (
    <Field data-invalid={error ? true : undefined}>
      <FieldLabel htmlFor={id}>{label}</FieldLabel>
      <InputGroup>
        <InputGroupInput
          id={id}
          type="number"
          inputMode="decimal"
          step={step}
          min={min}
          max={max}
          value={value}
          onChange={(e) => onChange(e.target.value)}
          aria-invalid={error ? true : undefined}
          aria-describedby={
            [error && errorId, description && descId]
              .filter(Boolean)
              .join(" ") || undefined
          }
          className="tabular-nums"
        />
        {unit && (
          <InputGroupAddon align="inline-end">
            <InputGroupText>{unit}</InputGroupText>
          </InputGroupAddon>
        )}
      </InputGroup>
      {description && (
        <FieldDescription id={descId}>{description}</FieldDescription>
      )}
      {error && <FieldError id={errorId}>{error}</FieldError>}
    </Field>
  )
}

export function SwitchField({
  id,
  label,
  description,
  checked,
  onChange,
}: {
  id: string
  label: string
  description: string
  checked: boolean
  onChange: (checked: boolean) => void
}) {
  return (
    <Field orientation="horizontal">
      <FieldContent>
        <FieldLabel htmlFor={id}>{label}</FieldLabel>
        <FieldDescription>{description}</FieldDescription>
      </FieldContent>
      <Switch id={id} checked={checked} onCheckedChange={onChange} />
    </Field>
  )
}
