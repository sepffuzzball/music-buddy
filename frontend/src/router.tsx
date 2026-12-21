import {
  createRootRoute,
  createRoute,
  createRouter,
  Link,
  Outlet,
} from "@tanstack/react-router"
import { AudioWaveform, CircleAlert, Compass } from "lucide-react"

import { useSession } from "@/api"
import { AppSidebar } from "@/components/app-sidebar"
import { AppUIProvider } from "@/components/app-ui"
import { PageHeader } from "@/components/page-header"
import { Button } from "@/components/ui/button"
import {
  Empty,
  EmptyContent,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty"
import { SidebarInset, SidebarProvider } from "@/components/ui/sidebar"
import { Spinner } from "@/components/ui/spinner"
import { CalendarPage, validateCalendarSearch } from "@/pages/calendar"
import { DiscoverPage, validateDiscoverSearch } from "@/pages/discover"
import {
  DownloadsPage,
  downloadTabs,
  type DownloadTab,
} from "@/pages/downloads"
import { HomePage } from "@/pages/home"
import { JobsPage } from "@/pages/jobs"
import { ArtistPage } from "@/pages/artist"
import { LibraryPage, libraryTabs, type LibraryTab } from "@/pages/library"
import { LoginPage } from "@/pages/login"
import { ProfilePage } from "@/pages/profile"
import { SettingsPage } from "@/pages/settings"
import { StatsPage, validateStatsSearch } from "@/pages/stats"
import { UsersPage } from "@/pages/users"

function FullScreen({ children }: { children: React.ReactNode }) {
  return (
    <div className="flex min-h-svh items-center justify-center p-6">
      {children}
    </div>
  )
}

/** Auth gate + app shell. Signed-out visitors get the sign-in screen. */
function RootLayout() {
  const session = useSession()

  if (session.isPending) {
    return (
      <FullScreen>
        <div
          className="flex items-center gap-3 text-muted-foreground"
          role="status"
        >
          <AudioWaveform className="size-5 text-primary" aria-hidden />
          <Spinner />
          <span className="sr-only">Loading MusicBuddy</span>
        </div>
      </FullScreen>
    )
  }

  if (session.isError) {
    return (
      <FullScreen>
        <Empty>
          <EmptyHeader>
            <EmptyMedia variant="icon">
              <CircleAlert />
            </EmptyMedia>
            <EmptyTitle>MusicBuddy is unreachable</EmptyTitle>
            <EmptyDescription>
              The server did not answer ({session.error.message}). Check that
              the web service is running, then try again.
            </EmptyDescription>
          </EmptyHeader>
          <EmptyContent>
            <Button onClick={() => void session.refetch()}>Try again</Button>
          </EmptyContent>
        </Empty>
      </FullScreen>
    )
  }

  if (!session.data.user) return <LoginPage session={session.data} />

  return (
    <AppUIProvider>
      <SidebarProvider>
        <AppSidebar />
        <SidebarInset className="min-w-0">
          <div className="mx-auto flex w-full max-w-[1440px] flex-col gap-8 px-4 py-5 sm:px-6 lg:px-10 lg:py-7">
            <Outlet />
          </div>
        </SidebarInset>
      </SidebarProvider>
    </AppUIProvider>
  )
}

function NotFound() {
  return (
    <>
      <PageHeader title="Not found" />
      <Empty className="border">
        <EmptyHeader>
          <EmptyMedia variant="icon">
            <Compass />
          </EmptyMedia>
          <EmptyTitle>This page does not exist</EmptyTitle>
          <EmptyDescription>
            The link may be old, or the page moved.
          </EmptyDescription>
        </EmptyHeader>
        <EmptyContent>
          <Button asChild>
            <Link to="/">Back to Home</Link>
          </Button>
        </EmptyContent>
      </Empty>
    </>
  )
}

const rootRoute = createRootRoute({
  component: RootLayout,
  notFoundComponent: NotFound,
})

const pick = <T extends string>(options: readonly T[], value: unknown) =>
  options.includes(value as T) ? (value as T) : undefined

const routeTree = rootRoute.addChildren([
  createRoute({
    getParentRoute: () => rootRoute,
    path: "/",
    component: HomePage,
  }),
  createRoute({
    getParentRoute: () => rootRoute,
    path: "/discover",
    component: DiscoverPage,
    validateSearch: validateDiscoverSearch,
  }),
  createRoute({
    getParentRoute: () => rootRoute,
    path: "/stats",
    component: StatsPage,
    validateSearch: validateStatsSearch,
  }),
  createRoute({
    getParentRoute: () => rootRoute,
    path: "/library",
    component: LibraryPage,
    validateSearch: (s: Record<string, unknown>): { tab?: LibraryTab } => ({
      tab: pick(libraryTabs, s.tab),
    }),
  }),
  createRoute({
    getParentRoute: () => rootRoute,
    path: "/library/artists/$artistId",
    component: ArtistPage,
  }),
  createRoute({
    getParentRoute: () => rootRoute,
    path: "/calendar",
    component: CalendarPage,
    validateSearch: validateCalendarSearch,
  }),
  createRoute({
    getParentRoute: () => rootRoute,
    path: "/downloads",
    component: DownloadsPage,
    validateSearch: (s: Record<string, unknown>): { tab?: DownloadTab } => ({
      tab: pick(downloadTabs, s.tab),
    }),
  }),
  createRoute({
    getParentRoute: () => rootRoute,
    path: "/jobs",
    component: JobsPage,
  }),
  createRoute({
    getParentRoute: () => rootRoute,
    path: "/settings",
    component: SettingsPage,
  }),
  createRoute({
    getParentRoute: () => rootRoute,
    path: "/users",
    component: UsersPage,
  }),
  createRoute({
    getParentRoute: () => rootRoute,
    path: "/profile",
    component: ProfilePage,
  }),
])

export const router = createRouter({
  routeTree,
  defaultPreload: "intent",
  scrollRestoration: true,
})

declare module "@tanstack/react-router" {
  interface Register {
    router: typeof router
  }
}
