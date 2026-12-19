import * as React from "react"
import { AudioWaveform, CircleAlert } from "lucide-react"

import { useBootstrapLogin, usePlexLogin, type Session } from "@/api"
import { ThemeMenu } from "@/components/page-header"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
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
  FieldGroup,
  FieldLabel,
  FieldSeparator,
} from "@/components/ui/field"
import { Input } from "@/components/ui/input"
import { Spinner } from "@/components/ui/spinner"
import { useDocumentTitle } from "@/hooks/use-document-title"

const bars = [
  10, 18, 30, 22, 40, 56, 34, 62, 44, 70, 52, 36, 58, 28, 46, 20, 32, 14,
]

export function LoginPage({ session }: { session: Session }) {
  useDocumentTitle("Sign in")
  const plex = usePlexLogin()
  const bootstrap = useBootstrapLogin()
  const [username, setUsername] = React.useState("")
  const [password, setPassword] = React.useState("")

  const onSubmit = (event: React.FormEvent) => {
    event.preventDefault()
    bootstrap.mutate({ username, password })
  }
  const error = plex.error ?? bootstrap.error

  return (
    <div className="grid min-h-svh lg:grid-cols-[1.1fr_1fr]">
      <div className="relative hidden overflow-hidden bg-hero text-hero-foreground lg:flex lg:flex-col lg:justify-between lg:p-12">
        <div className="flex items-center gap-2.5">
          <span className="flex size-8 items-center justify-center rounded-md bg-hero-accent/15 text-hero-accent">
            <AudioWaveform className="size-5" aria-hidden />
          </span>
          <span className="text-lg font-semibold tracking-tight">
            MusicBuddy
          </span>
        </div>
        <div className="flex h-40 items-end gap-2 opacity-90" aria-hidden>
          {bars.map((h, i) => (
            <span
              key={i}
              className="w-3 origin-bottom animate-eq rounded-full bg-hero-accent/80"
              style={{ height: `${h * 2}px`, animationDelay: `${i * -90}ms` }}
            />
          ))}
        </div>
        <div className="flex max-w-md flex-col gap-3">
          <p className="text-3xl leading-tight font-semibold tracking-tight">
            Your household's listening, discovery and library in one place.
          </p>
          <p className="text-hero-muted">
            Plays from Plexamp and Music Assistant, new releases from the
            artists you follow, and lossless downloads straight into Plex.
          </p>
        </div>
      </div>

      <div className="flex flex-col p-4 sm:p-6">
        <div className="flex justify-end">
          <ThemeMenu />
        </div>
        <div className="flex flex-1 items-center justify-center py-8">
          <Card className="w-full max-w-sm">
            <CardHeader>
              <div className="mb-2 flex items-center gap-2 text-primary lg:hidden">
                <AudioWaveform className="size-5" aria-hidden />
                <span className="font-semibold text-foreground">
                  MusicBuddy
                </span>
              </div>
              <CardTitle>
                <h1 className="text-xl font-semibold">Sign in</h1>
              </CardTitle>
              <CardDescription>
                Use your Plex account. It links your listening history to you.
              </CardDescription>
            </CardHeader>
            <CardContent className="flex flex-col gap-5">
              {error && (
                <Alert variant="destructive">
                  <CircleAlert />
                  <AlertTitle>Sign-in failed</AlertTitle>
                  <AlertDescription>{error.message}</AlertDescription>
                </Alert>
              )}
              <Button
                size="lg"
                className="h-10 w-full"
                onClick={() => plex.mutate()}
                disabled={plex.isPending || plex.isSuccess}
              >
                {plex.isPending || plex.isSuccess ? (
                  <Spinner data-icon="inline-start" />
                ) : null}
                Continue with Plex
              </Button>

              {session.bootstrap && (
                <form onSubmit={onSubmit}>
                  <FieldGroup>
                    <FieldSeparator>or bootstrap admin</FieldSeparator>
                    <Field>
                      <FieldLabel htmlFor="username">Username</FieldLabel>
                      <Input
                        id="username"
                        autoComplete="username"
                        value={username}
                        onChange={(e) => setUsername(e.target.value)}
                        required
                      />
                    </Field>
                    <Field>
                      <FieldLabel htmlFor="password">Password</FieldLabel>
                      <Input
                        id="password"
                        type="password"
                        autoComplete="current-password"
                        value={password}
                        onChange={(e) => setPassword(e.target.value)}
                        required
                      />
                      <FieldDescription>
                        {session.demo
                          ? "Demo: use admin and any password."
                          : "Only works until a Plex admin has signed in."}
                      </FieldDescription>
                    </Field>
                    <Field>
                      <Button
                        type="submit"
                        variant="outline"
                        className="h-10"
                        disabled={bootstrap.isPending}
                      >
                        {bootstrap.isPending && (
                          <Spinner data-icon="inline-start" />
                        )}
                        Sign in
                      </Button>
                    </Field>
                  </FieldGroup>
                </form>
              )}
            </CardContent>
          </Card>
        </div>
      </div>
    </div>
  )
}
