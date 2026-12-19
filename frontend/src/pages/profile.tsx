import { LogOut } from "lucide-react"
import { toast } from "sonner"

import { useCurrentUser, useLogout } from "@/api"
import { PageHeader } from "@/components/page-header"
import { ThemePicker } from "@/components/theme-picker"
import { Avatar, AvatarFallback } from "@/components/ui/avatar"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardDescription,
  CardFooter,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { Field, FieldLabel } from "@/components/ui/field"
import { Spinner } from "@/components/ui/spinner"
import { initials } from "@/lib/format"

export function ProfilePage() {
  const user = useCurrentUser()
  const logout = useLogout()

  return (
    <>
      <PageHeader title="Profile" />
      <Card className="max-w-3xl">
        <CardHeader className="flex items-center gap-4">
          <Avatar className="size-16 rounded-xl">
            <AvatarFallback className="rounded-xl bg-primary/15 text-xl font-semibold text-primary">
              {initials(user.name)}
            </AvatarFallback>
          </Avatar>
          <div className="flex flex-col gap-1">
            <CardTitle className="text-xl font-semibold">{user.name}</CardTitle>
            <CardDescription className="flex items-center gap-2">
              <Badge variant={user.role === "admin" ? "soft" : "secondary"}>
                {user.role === "admin" ? "Admin" : "Member"}
              </Badge>
              <span>User #{user.id}</span>
            </CardDescription>
          </div>
        </CardHeader>
        <CardContent>
          <Field>
            <FieldLabel htmlFor="profile-theme">Theme</FieldLabel>
            <ThemePicker id="profile-theme" />
          </Field>
        </CardContent>
        <CardFooter className="justify-end">
          <Button
            variant="outline"
            disabled={logout.isPending}
            onClick={() =>
              logout.mutate(undefined, {
                onError: (e) =>
                  toast.error("Sign out failed", { description: e.message }),
              })
            }
          >
            {logout.isPending ? (
              <Spinner data-icon="inline-start" />
            ) : (
              <LogOut data-icon="inline-start" />
            )}
            Sign out
          </Button>
        </CardFooter>
      </Card>
    </>
  )
}
