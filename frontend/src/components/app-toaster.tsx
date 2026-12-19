import { Toaster } from "@/components/ui/sonner"
import { useIsMobile } from "@/hooks/use-mobile"

/**
 * Toasts go top-center on phones, so they never sit over the actions at the
 * bottom of a card (UI-05), and bottom-right on larger screens.
 */
export function AppToaster() {
  const mobile = useIsMobile()
  return <Toaster position={mobile ? "top-center" : "bottom-right"} />
}
