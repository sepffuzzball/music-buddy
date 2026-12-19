/**
 * A small five-field cron reader (minute hour day-of-month month weekday),
 * enough to check schedule input and preview the next run. Supports `*`,
 * numbers, ranges (`1-5`), steps (`*\/15`, `0-30/10`), lists and the
 * `@hourly`, `@daily`, `@weekly` and `@monthly` shortcuts.
 */

interface CronFields {
  minute: Set<number>
  hour: Set<number>
  dom: Set<number>
  month: Set<number>
  dow: Set<number>
  domAny: boolean
  dowAny: boolean
}

const MACROS: Record<string, string> = {
  "@hourly": "0 * * * *",
  "@daily": "0 0 * * *",
  "@midnight": "0 0 * * *",
  "@weekly": "0 0 * * 0",
  "@monthly": "0 0 1 * *",
}

function parseField(text: string, min: number, max: number) {
  const out = new Set<number>()
  for (const part of text.split(",")) {
    const m = part.match(/^(\*|(\d+)(?:-(\d+))?)(?:\/(\d+))?$/)
    if (!m) return null
    const step = m[4] ? Number(m[4]) : 1
    let lo = min
    let hi = max
    if (m[1] !== "*") {
      lo = Number(m[2])
      hi = m[3] !== undefined ? Number(m[3]) : m[4] ? max : lo
    }
    if (step < 1 || lo < min || hi > max || lo > hi) return null
    for (let v = lo; v <= hi; v += step) out.add(v)
  }
  return out
}

export function parseCron(expr: string): CronFields | null {
  const text = MACROS[expr.trim().toLowerCase()] ?? expr.trim()
  const parts = text.split(/\s+/)
  if (parts.length !== 5) return null
  const [mi, h, dom, mo, dow] = parts as [
    string,
    string,
    string,
    string,
    string,
  ]
  const minute = parseField(mi, 0, 59)
  const hour = parseField(h, 0, 23)
  const days = parseField(dom, 1, 31)
  const month = parseField(mo, 1, 12)
  const weekdays = parseField(dow, 0, 7)
  if (!minute || !hour || !days || !month || !weekdays) return null
  // 7 is Sunday too.
  if (weekdays.delete(7)) weekdays.add(0)
  return {
    minute,
    hour,
    dom: days,
    month,
    dow: weekdays,
    domAny: dom === "*",
    dowAny: dow === "*",
  }
}

export const isValidCron = (expr: string) => parseCron(expr) !== null

function dayMatches(f: CronFields, d: Date) {
  if (!f.month.has(d.getMonth() + 1)) return false
  const dom = f.dom.has(d.getDate())
  const dow = f.dow.has(d.getDay())
  // Classic cron: when both day fields are restricted, either may match.
  if (!f.domAny && !f.dowAny) return dom || dow
  return dom && dow
}

/** The first run strictly after `from` (local time), or null if none. */
export function nextRun(expr: string, from: Date = new Date()): Date | null {
  const f = parseCron(expr)
  if (!f) return null
  const start = new Date(from)
  start.setSeconds(0, 0)
  start.setMinutes(start.getMinutes() + 1)
  const hours = [...f.hour].sort((a, b) => a - b)
  const minutes = [...f.minute].sort((a, b) => a - b)
  const day = new Date(start.getFullYear(), start.getMonth(), start.getDate())
  for (let i = 0; i < 366 * 5; i++) {
    if (dayMatches(f, day)) {
      for (const h of hours) {
        for (const m of minutes) {
          const at = new Date(
            day.getFullYear(),
            day.getMonth(),
            day.getDate(),
            h,
            m
          )
          if (at >= start) return at
        }
      }
    }
    day.setDate(day.getDate() + 1)
  }
  return null
}
