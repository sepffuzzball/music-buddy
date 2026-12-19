import * as React from "react"
import { Moon, Search, Sun } from "lucide-react"

import { useAppUI } from "@/components/app-ui"
import { NotificationsMenu } from "@/components/notifications"
import { THEME_GROUPS, ThemeSwatch } from "@/components/theme-picker"
import { useTheme } from "@/components/theme-provider"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuGroup,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { Kbd } from "@/components/ui/kbd"
import { SidebarTrigger } from "@/components/ui/sidebar"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { useDocumentTitle } from "@/hooks/use-document-title"
import { isThemePreference, themeLabel, themeShortLabel } from "@/lib/theme"

const isApple =
  typeof navigator !== "undefined" &&
  /Mac|iPhone|iPad/.test(navigator.userAgent)

function SearchTrigger() {
  const { openSearch } = useAppUI()
  return (
    <>
      <button
        type="button"
        onClick={openSearch}
        aria-label="Search"
        aria-keyshortcuts="Control+K /"
        className="hidden h-9 w-64 items-center gap-2 rounded-lg border border-input bg-card/60 px-3 text-sm text-muted-foreground transition-colors outline-none hover:border-foreground/20 hover:text-foreground focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/40 md:flex lg:w-80"
      >
        <Search className="size-4" aria-hidden />
        <span className="flex-1 text-left">Search library…</span>
        <Kbd>{isApple ? "⌘K" : "Ctrl K"}</Kbd>
      </button>
      <Tooltip>
        <TooltipTrigger asChild>
          <Button
            variant="ghost"
            size="icon"
            className="md:hidden"
            onClick={openSearch}
            aria-label="Search"
          >
            <Search />
          </Button>
        </TooltipTrigger>
        <TooltipContent>Search</TooltipContent>
      </Tooltip>
    </>
  )
}

export function ThemeMenu() {
  const { theme, resolvedTheme, setTheme } = useTheme()
  const Icon = resolvedTheme === "dark" ? Moon : Sun
  return (
    <DropdownMenu>
      <Tooltip>
        <TooltipTrigger asChild>
          <DropdownMenuTrigger asChild>
            <Button
              variant="ghost"
              size="icon"
              aria-label={`Theme: ${themeLabel(theme)}`}
            >
              <Icon />
            </Button>
          </DropdownMenuTrigger>
        </TooltipTrigger>
        <TooltipContent>Theme</TooltipContent>
      </Tooltip>
      <DropdownMenuContent
        align="end"
        className="max-h-(--radix-dropdown-menu-content-available-height) w-52"
      >
        <DropdownMenuRadioGroup
          value={theme}
          onValueChange={(v) => isThemePreference(v) && setTheme(v)}
        >
          {THEME_GROUPS.map((group, index) => (
            <React.Fragment key={group.label}>
              {index > 0 && <DropdownMenuSeparator />}
              <DropdownMenuGroup>
                <DropdownMenuLabel>
                  {index === 0 ? "Theme" : group.label}
                </DropdownMenuLabel>
                {group.options.map((option) => (
                  <DropdownMenuRadioItem
                    key={option}
                    value={option}
                    aria-label={themeLabel(option)}
                  >
                    <ThemeSwatch theme={option} />
                    {themeShortLabel(option)}
                  </DropdownMenuRadioItem>
                ))}
              </DropdownMenuGroup>
            </React.Fragment>
          ))}
        </DropdownMenuRadioGroup>
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

export function PageHeader({
  title,
  description,
  children,
}: {
  title: string
  description?: string
  children?: React.ReactNode
}) {
  useDocumentTitle(title)
  return (
    <header className="flex flex-col gap-4">
      <div className="flex items-center gap-2">
        <SidebarTrigger className="-ml-1.5 md:hidden" />
        <h1 className="flex-1 truncate text-2xl font-semibold tracking-tight sm:text-[1.75rem]">
          {title}
        </h1>
        <div className="flex items-center gap-1">
          <SearchTrigger />
          <ThemeMenu />
          <NotificationsMenu />
        </div>
      </div>
      {(description || children) && (
        <div className="flex flex-wrap items-end justify-between gap-3">
          {description && (
            <p className="max-w-2xl text-sm text-muted-foreground">
              {description}
            </p>
          )}
          {children}
        </div>
      )}
    </header>
  )
}
