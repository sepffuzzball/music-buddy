import * as React from "react"
import {
  CalendarPlus,
  Check,
  Copy,
  Info,
  RefreshCw,
  TriangleAlert,
} from "lucide-react"
import { toast } from "sonner"

import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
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
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Field, FieldDescription, FieldLabel } from "@/components/ui/field"
import {
  InputGroup,
  InputGroupAddon,
  InputGroupButton,
  InputGroupInput,
} from "@/components/ui/input-group"
import { Skeleton } from "@/components/ui/skeleton"
import { Spinner } from "@/components/ui/spinner"
import { useCalendarFeed, useIssueCalendarFeed } from "@/hooks/use-monitoring"

function CopyButton({ value }: { value: string }) {
  const [copied, setCopied] = React.useState(false)
  React.useEffect(() => {
    if (!copied) return
    const id = window.setTimeout(() => setCopied(false), 2000)
    return () => window.clearTimeout(id)
  }, [copied])
  return (
    <InputGroupButton
      size="icon-xs"
      aria-label={copied ? "Copied" : "Copy calendar link"}
      onClick={async () => {
        try {
          await navigator.clipboard.writeText(value)
          setCopied(true)
        } catch {
          toast.error("Couldn't copy. Select the link and copy it instead.")
        }
      }}
    >
      {copied ? <Check /> : <Copy />}
    </InputGroupButton>
  )
}

/**
 * CAL-02: the personal iCal feed. The link is a secret the server shows only
 * once, right after it is made, so it lives in this component's state and
 * nowhere else (not the query cache, not storage). Rotating makes the old
 * link stop working, so it asks first.
 */
export function CalendarSubscribeDialog({
  open,
  onOpenChange,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  const feed = useCalendarFeed(open)
  const issue = useIssueCalendarFeed()
  const [confirm, setConfirm] = React.useState(false)
  const [url, setUrl] = React.useState<string | null>(null)
  const inputId = "calendar-feed-url"

  const run = (action: "create" | "rotate") =>
    issue.mutate(action, {
      onSuccess: (link) => {
        setUrl(link.url)
        issue.reset()
      },
    })

  const handleOpenChange = (next: boolean) => {
    // Shown once: closing the dialog forgets the link.
    if (!next) setUrl(null)
    onOpenChange(next)
  }

  const exists = url !== null || feed.data?.exists === true

  return (
    <>
      <Dialog open={open} onOpenChange={handleOpenChange}>
        <DialogContent className="sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>Subscribe to your calendar</DialogTitle>
            <DialogDescription>
              Add your private link to Apple Calendar, Google Calendar or
              Outlook as a subscription. Upcoming releases you follow appear
              there and stay up to date.
            </DialogDescription>
          </DialogHeader>
          {url ? (
            <Field>
              <FieldLabel htmlFor={inputId}>Your private link</FieldLabel>
              <InputGroup>
                <InputGroupInput
                  id={inputId}
                  readOnly
                  value={url}
                  className="font-mono text-xs"
                  onFocus={(e) => e.currentTarget.select()}
                />
                <InputGroupAddon align="inline-end">
                  <CopyButton value={url} />
                </InputGroupAddon>
              </InputGroup>
              <FieldDescription>
                Copy it now: it is only shown once. Anyone with this link can
                see your release calendar, so don't share it.
              </FieldDescription>
            </Field>
          ) : feed.isPending ? (
            <Skeleton className="h-9" />
          ) : feed.isError ? (
            <p role="alert" className="text-sm text-destructive">
              Couldn't load your calendar link: {feed.error.message}
            </p>
          ) : exists ? (
            <Alert>
              <Info />
              <AlertTitle>A link already exists</AlertTitle>
              <AlertDescription>
                It is only shown once. Rotate to get a new one.
              </AlertDescription>
            </Alert>
          ) : (
            <p className="text-sm text-muted-foreground">
              You don't have a calendar link yet. Create one to subscribe from
              your phone or computer.
            </p>
          )}
          <DialogFooter className="gap-2">
            {exists ? (
              <Button
                variant="outline"
                disabled={issue.isPending}
                onClick={() => setConfirm(true)}
              >
                {issue.isPending ? (
                  <Spinner data-icon="inline-start" />
                ) : (
                  <RefreshCw data-icon="inline-start" />
                )}
                Rotate link
              </Button>
            ) : (
              <Button
                disabled={issue.isPending || feed.isPending || feed.isError}
                onClick={() => run("create")}
              >
                {issue.isPending ? (
                  <Spinner data-icon="inline-start" />
                ) : (
                  <CalendarPlus data-icon="inline-start" />
                )}
                Create link
              </Button>
            )}
          </DialogFooter>
        </DialogContent>
      </Dialog>
      <AlertDialog open={confirm} onOpenChange={setConfirm}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Rotate your calendar link?</AlertDialogTitle>
            <AlertDialogDescription>
              You get a new private link. The old one stops working right away,
              so every calendar subscribed to it stops updating until you add
              the new link.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <Alert>
            <TriangleAlert />
            <AlertTitle>The old link stops working</AlertTitle>
            <AlertDescription>
              Use this if the link was shared by mistake or you need it again.
            </AlertDescription>
          </Alert>
          <AlertDialogFooter>
            <AlertDialogCancel>Keep current link</AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              onClick={() => run("rotate")}
            >
              Rotate link
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  )
}

export function CalendarSubscribeButton() {
  const [open, setOpen] = React.useState(false)
  return (
    <>
      <Button variant="outline" onClick={() => setOpen(true)}>
        <CalendarPlus data-icon="inline-start" />
        Subscribe
      </Button>
      <CalendarSubscribeDialog open={open} onOpenChange={setOpen} />
    </>
  )
}
