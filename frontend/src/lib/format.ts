const DAY = 24 * 60 * 60 * 1000

/** 467 -> "7:47", 3725 -> "1:02:05" */
export function formatDuration(totalSeconds: number) {
  const s = Math.max(0, Math.floor(totalSeconds))
  const h = Math.floor(s / 3600)
  const m = Math.floor((s % 3600) / 60)
  const sec = String(s % 60).padStart(2, "0")
  return h > 0 ? `${h}:${String(m).padStart(2, "0")}:${sec}` : `${m}:${sec}`
}

/** Calendar-day distance, e.g. "Today", "Tomorrow", "in 6 days", "3 days ago". */
export function relativeDay(date: Date, now: Date = new Date()) {
  const start = (d: Date) =>
    new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime()
  const diff = Math.round((start(date) - start(now)) / DAY)
  if (diff === 0) return "Today"
  if (diff === 1) return "Tomorrow"
  if (diff === -1) return "Yesterday"
  return diff > 0 ? `in ${diff} days` : `${-diff} days ago`
}

/** Short time-ago label for recent events. */
export function timeAgo(date: Date, now: Date = new Date()) {
  const minutes = Math.round((now.getTime() - date.getTime()) / 60000)
  if (minutes < 1) return "just now"
  if (minutes < 60) return `${minutes}m ago`
  const hours = Math.round(minutes / 60)
  if (hours < 24) return `${hours}h ago`
  const days = Math.round(hours / 24)
  return days === 1 ? "yesterday" : `${days}d ago`
}

export function formatDate(
  date: Date,
  opts: Intl.DateTimeFormatOptions = { month: "short", day: "numeric" }
) {
  return new Intl.DateTimeFormat("en", opts).format(date)
}

export function formatBytes(bytes: number) {
  if (bytes < 1024) return `${bytes} B`
  const units = ["KB", "MB", "GB", "TB"]
  let value = bytes / 1024
  let unit = 0
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024
    unit++
  }
  return `${value.toFixed(value >= 100 ? 0 : 1)} ${units[unit]}`
}

export function initials(name: string) {
  return name
    .split(/\s+/)
    .filter(Boolean)
    .slice(0, 2)
    .map((part) => part[0]!.toUpperCase())
    .join("")
}

export function daysFromNow(days: number, now: Date = new Date()) {
  return new Date(now.getTime() + days * DAY)
}

/** Short time-until label for scheduled events: "in 5m", "in 3h", "in 2d". */
export function timeUntil(date: Date, now: Date = new Date()) {
  const minutes = Math.round((date.getTime() - now.getTime()) / 60000)
  if (minutes < 1) return "now"
  if (minutes < 60) return `in ${minutes}m`
  const hours = Math.round(minutes / 60)
  if (hours < 24) return `in ${hours}h`
  const days = Math.round(hours / 24)
  return days === 1 ? "tomorrow" : `in ${days}d`
}
