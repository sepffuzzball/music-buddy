import { Link, useRouterState } from "@tanstack/react-router"
import {
  AudioWaveform,
  ChevronsUpDown,
  Keyboard,
  LogOut,
  Settings,
  UserRound,
} from "lucide-react"
import { toast } from "sonner"

import { useCurrentUser, useIsDemo, useLogout, useVersion } from "@/api"
import { useAppUI } from "@/components/app-ui"
import { navGroups, type NavItem } from "@/components/nav"
import { Avatar, AvatarFallback } from "@/components/ui/avatar"
import { Badge } from "@/components/ui/badge"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuGroup,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuShortcut,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import {
  Sidebar,
  SidebarContent,
  SidebarFooter,
  SidebarGroup,
  SidebarGroupContent,
  SidebarGroupLabel,
  SidebarHeader,
  SidebarMenu,
  SidebarMenuButton,
  SidebarMenuItem,
  useSidebar,
} from "@/components/ui/sidebar"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { initials } from "@/lib/format"

function isActive(pathname: string, to: NavItem["to"]) {
  return to === "/" ? pathname === "/" : pathname.startsWith(to)
}

function UserMenu() {
  const user = useCurrentUser()
  const logout = useLogout()
  const { openShortcuts } = useAppUI()
  const { isMobile, setOpenMobile } = useSidebar()
  const close = () => isMobile && setOpenMobile(false)

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <SidebarMenuButton
          size="lg"
          className="data-[state=open]:bg-sidebar-accent"
          aria-label={`Account menu for ${user.name}`}
        >
          <Avatar className="size-8 rounded-md">
            <AvatarFallback className="rounded-md bg-primary/15 text-xs font-semibold text-primary">
              {initials(user.name)}
            </AvatarFallback>
          </Avatar>
          <span className="flex min-w-0 flex-1 flex-col text-left leading-tight">
            <span className="truncate text-sm font-medium text-sidebar-accent-foreground">
              {user.name}
            </span>
            <span className="truncate text-xs text-sidebar-foreground/70 capitalize">
              {user.role}
            </span>
          </span>
          <ChevronsUpDown className="ml-auto" aria-hidden />
        </SidebarMenuButton>
      </DropdownMenuTrigger>
      <DropdownMenuContent
        side={isMobile ? "top" : "right"}
        align="end"
        className="w-56"
      >
        <DropdownMenuGroup>
          <DropdownMenuLabel className="font-normal">
            <span className="block text-sm font-medium">{user.name}</span>
            <span className="block text-xs text-muted-foreground capitalize">
              {user.role}
            </span>
          </DropdownMenuLabel>
        </DropdownMenuGroup>
        <DropdownMenuSeparator />
        <DropdownMenuGroup>
          <DropdownMenuItem asChild>
            <Link to="/profile" onClick={close}>
              <UserRound />
              Profile
            </Link>
          </DropdownMenuItem>
          <DropdownMenuItem asChild>
            <Link to="/settings" onClick={close}>
              <Settings />
              Settings
            </Link>
          </DropdownMenuItem>
          <DropdownMenuItem onSelect={openShortcuts}>
            <Keyboard />
            Keyboard shortcuts
            <DropdownMenuShortcut>?</DropdownMenuShortcut>
          </DropdownMenuItem>
        </DropdownMenuGroup>
        <DropdownMenuSeparator />
        <DropdownMenuGroup>
          <DropdownMenuItem
            onSelect={() =>
              logout.mutate(undefined, {
                onError: (e) =>
                  toast.error("Sign out failed", { description: e.message }),
              })
            }
          >
            <LogOut />
            Sign out
          </DropdownMenuItem>
        </DropdownMenuGroup>
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

export function AppSidebar() {
  const pathname = useRouterState({ select: (s) => s.location.pathname })
  const user = useCurrentUser()
  const demo = useIsDemo()
  const { data: version } = useVersion()
  const { isMobile, setOpenMobile } = useSidebar()

  return (
    <Sidebar collapsible="icon">
      <SidebarHeader className="px-3 pt-4 pb-2">
        <Link
          to="/"
          onClick={() => isMobile && setOpenMobile(false)}
          className="flex items-center gap-2.5 rounded-md px-1 py-1 outline-none group-data-[collapsible=icon]:px-0 focus-visible:ring-2 focus-visible:ring-sidebar-ring"
          aria-label="MusicBuddy home"
        >
          <span className="flex size-7 shrink-0 items-center justify-center rounded-md bg-sidebar-primary/12 text-sidebar-primary">
            <AudioWaveform
              className="size-4.5"
              strokeWidth={2.25}
              aria-hidden
            />
          </span>
          <span className="truncate text-[0.95rem] font-semibold tracking-tight text-sidebar-accent-foreground group-data-[collapsible=icon]:hidden">
            MusicBuddy
          </span>
        </Link>
      </SidebarHeader>

      <SidebarContent className="px-1">
        {navGroups.map((group) => {
          const items = group.items.filter(
            (item) => !item.adminOnly || user.role === "admin"
          )
          return (
            <SidebarGroup key={group.label}>
              <SidebarGroupLabel className="tracking-wide uppercase">
                {group.label}
              </SidebarGroupLabel>
              <SidebarGroupContent>
                <SidebarMenu className="gap-0.5">
                  {items.map((item) => {
                    const active = isActive(pathname, item.to)
                    return (
                      <SidebarMenuItem key={item.to}>
                        <SidebarMenuButton
                          asChild
                          isActive={active}
                          tooltip={item.title}
                        >
                          <Link
                            to={item.to}
                            aria-current={active ? "page" : undefined}
                            onClick={() => isMobile && setOpenMobile(false)}
                          >
                            <item.icon aria-hidden />
                            <span>{item.title}</span>
                          </Link>
                        </SidebarMenuButton>
                      </SidebarMenuItem>
                    )
                  })}
                </SidebarMenu>
              </SidebarGroupContent>
            </SidebarGroup>
          )
        })}
      </SidebarContent>

      <SidebarFooter className="gap-1 px-2 pb-3">
        <SidebarMenu>
          <SidebarMenuItem>
            <UserMenu />
          </SidebarMenuItem>
        </SidebarMenu>
        <div className="flex items-center gap-2 px-2 text-xs text-sidebar-foreground/70 group-data-[collapsible=icon]:hidden">
          <span className="font-mono">
            {version ? `v${version.version}` : "v…"}
          </span>
          {demo && (
            <Tooltip>
              <TooltipTrigger asChild>
                <Badge
                  variant="outline"
                  tabIndex={0}
                  className="h-4.5 border-sidebar-primary/40 px-1.5 text-[0.65rem] text-sidebar-primary"
                >
                  Demo
                </Badge>
              </TooltipTrigger>
              <TooltipContent side="top">
                Demo mode: sample data, no external services
              </TooltipContent>
            </Tooltip>
          )}
        </div>
      </SidebarFooter>
    </Sidebar>
  )
}
