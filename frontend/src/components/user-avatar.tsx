import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar"
import { useUserAvatar } from "@/hooks/use-monitoring"
import { initials } from "@/lib/format"

/**
 * A person's Plex picture, with their initials while it loads, when there
 * is none, or when it fails. The box keeps its size either way, so nothing
 * shifts. The picture is decorative next to a visible name; pass
 * `standalone` where the avatar is all there is.
 */
export function UserAvatar({
  name,
  src,
  standalone = false,
  className,
  imageClassName,
  fallbackClassName,
}: {
  name: string
  src: string | null | undefined
  standalone?: boolean
  className?: string
  /** e.g. a rounding that matches `className`. */
  imageClassName?: string
  fallbackClassName?: string
}) {
  return (
    <Avatar className={className}>
      {src && (
        <AvatarImage
          src={src}
          alt={standalone ? name : ""}
          className={imageClassName}
        />
      )}
      <AvatarFallback
        className={fallbackClassName}
        aria-label={standalone ? name : undefined}
      >
        {initials(name)}
      </AvatarFallback>
    </Avatar>
  )
}

/** UserAvatar for a household member known only by id and name. */
export function HouseholdAvatar({
  user,
  ...props
}: Omit<React.ComponentProps<typeof UserAvatar>, "name" | "src"> & {
  user: { id: number; name: string }
}) {
  const src = useUserAvatar(user.id)
  return <UserAvatar name={user.name} src={src} {...props} />
}
