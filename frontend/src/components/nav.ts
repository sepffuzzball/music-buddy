import {
  CalendarDays,
  ChartNoAxesColumn,
  Download,
  House,
  Library,
  ListChecks,
  Settings,
  Sparkles,
  Users,
  type LucideIcon,
} from "lucide-react"

export interface NavItem {
  title: string
  to:
    | "/"
    | "/discover"
    | "/stats"
    | "/library"
    | "/calendar"
    | "/downloads"
    | "/jobs"
    | "/settings"
    | "/users"
  icon: LucideIcon
  /** Second key of the "g then key" shortcut. */
  key: string
  adminOnly?: boolean
}

export interface NavGroup {
  label: string
  items: NavItem[]
}

export const navGroups: NavGroup[] = [
  {
    label: "Listen",
    items: [
      { title: "Home", to: "/", icon: House, key: "h" },
      { title: "Discover", to: "/discover", icon: Sparkles, key: "d" },
      { title: "Stats", to: "/stats", icon: ChartNoAxesColumn, key: "s" },
    ],
  },
  {
    label: "Collection",
    items: [
      { title: "Library", to: "/library", icon: Library, key: "l" },
      { title: "Calendar", to: "/calendar", icon: CalendarDays, key: "c" },
      { title: "Downloads", to: "/downloads", icon: Download, key: "w" },
    ],
  },
  {
    label: "System",
    items: [
      { title: "Jobs", to: "/jobs", icon: ListChecks, key: "j" },
      { title: "Users", to: "/users", icon: Users, key: "u", adminOnly: true },
      { title: "Settings", to: "/settings", icon: Settings, key: "e" },
    ],
  },
]

export const navItems = navGroups.flatMap((g) => g.items)
