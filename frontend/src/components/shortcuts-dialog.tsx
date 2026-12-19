import { useCurrentUser } from "@/api"
import { navItems } from "@/components/nav"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Kbd, KbdGroup } from "@/components/ui/kbd"
import { Separator } from "@/components/ui/separator"

function Row({ label, keys }: { label: string; keys: string[] }) {
  return (
    <div className="flex items-center justify-between gap-4 py-1.5 text-sm">
      <span>{label}</span>
      <KbdGroup>
        {keys.map((k) => (
          <Kbd key={k}>{k}</Kbd>
        ))}
      </KbdGroup>
    </div>
  )
}

export function ShortcutsDialog({
  open,
  onOpenChange,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  const user = useCurrentUser()
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>Keyboard shortcuts</DialogTitle>
          <DialogDescription>
            Press G, then a letter, to jump between pages.
          </DialogDescription>
        </DialogHeader>
        <div className="flex flex-col">
          <Row label="Search" keys={["Ctrl", "K"]} />
          <Row label="Search (quick)" keys={["/"]} />
          <Row label="Toggle sidebar" keys={["Ctrl", "B"]} />
          <Row label="Show shortcuts" keys={["?"]} />
          <Separator className="my-2" />
          {navItems
            .filter((item) => !item.adminOnly || user.role === "admin")
            .map((item) => (
              <Row
                key={item.to}
                label={`Go to ${item.title}`}
                keys={["G", item.key.toUpperCase()]}
              />
            ))}
        </div>
      </DialogContent>
    </Dialog>
  )
}
