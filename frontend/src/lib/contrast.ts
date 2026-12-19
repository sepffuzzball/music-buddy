/**
 * Color parsing and WCAG contrast for the theme CSS (UI-06). Only the
 * notations the theme files use: #rgb / #rrggbb and oklch(L C H [/ a]).
 */

export type RGB = [number, number, number]

const clamp01 = (n: number) => Math.min(1, Math.max(0, n))

function parseHex(value: string): RGB | null {
  const m = /^#([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(value.trim())
  if (!m) return null
  let hex = m[1]!
  if (hex.length === 3) hex = [...hex].map((c) => c + c).join("")
  return [0, 2, 4].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255) as RGB
}

const num = (token: string) =>
  token.endsWith("%") ? Number(token.slice(0, -1)) / 100 : Number(token)

/** oklch(L C H) to gamma-encoded sRGB in 0-1, clamped to the gamut. */
function parseOklch(value: string): RGB | null {
  const m = /^oklch\(\s*([^)]+)\)$/i.exec(value.trim())
  if (!m) return null
  const [color] = m[1]!.split("/")
  const parts = color!.trim().split(/\s+/)
  if (parts.length !== 3) return null
  const L = num(parts[0]!)
  const C = parts[1]!.endsWith("%")
    ? (Number(parts[1]!.slice(0, -1)) / 100) * 0.4
    : Number(parts[1])
  const H = (Number(parts[2]) * Math.PI) / 180
  if ([L, C, H].some((n) => Number.isNaN(n))) return null
  const a = C * Math.cos(H)
  const b = C * Math.sin(H)
  const l_ = L + 0.3963377774 * a + 0.2158037573 * b
  const m_ = L - 0.1055613458 * a - 0.0638541728 * b
  const s_ = L - 0.0894841775 * a - 1.291485548 * b
  const l = l_ ** 3
  const mm = m_ ** 3
  const s = s_ ** 3
  const lin: RGB = [
    4.0767416621 * l - 3.3077115913 * mm + 0.2309699292 * s,
    -1.2684380046 * l + 2.6097574011 * mm - 0.3413193965 * s,
    -0.0041960863 * l - 0.7034186147 * mm + 1.707614701 * s,
  ]
  return lin.map((c) => {
    const v = clamp01(c)
    return v <= 0.0031308 ? 12.92 * v : 1.055 * v ** (1 / 2.4) - 0.055
  }) as RGB
}

/** Whether a color carries transparency (those can't be checked alone). */
export const hasAlpha = (value: string) =>
  /\/\s*[\d.]+%?\s*\)$/.test(value.trim())

export function parseColor(value: string): RGB {
  const rgb = parseHex(value) ?? parseOklch(value)
  if (!rgb) throw new Error(`Unsupported color: ${value}`)
  return rgb
}

export function relativeLuminance([r, g, b]: RGB) {
  const lin = (c: number) =>
    c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4
  return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)
}

/** WCAG 2 contrast ratio, 1 to 21. */
export function contrastRatio(a: string, b: string) {
  const la = relativeLuminance(parseColor(a))
  const lb = relativeLuminance(parseColor(b))
  const [hi, lo] = la > lb ? [la, lb] : [lb, la]
  return (hi + 0.05) / (lo + 0.05)
}

/** Custom properties declared in a theme file's single block. */
export function parseThemeVariables(css: string): Record<string, string> {
  const vars: Record<string, string> = {}
  const body = css.replace(/\/\*[\s\S]*?\*\//g, "")
  for (const m of body.matchAll(/--([\w-]+)\s*:\s*([^;]+);/g)) {
    vars[m[1]!] = m[2]!.trim()
  }
  return vars
}

/** Gamma-space alpha compositing, as the browser paints `bg-x/10`. */
export function composite(top: string, alpha: number, under: string): string {
  const a = parseColor(top)
  const b = parseColor(under)
  const mixed = a.map((c, i) => alpha * c + (1 - alpha) * b[i]!)
  return (
    "#" +
    mixed
      .map((c) =>
        Math.round(clamp01(c) * 255)
          .toString(16)
          .padStart(2, "0")
      )
      .join("")
  )
}

/**
 * A surface text sits on: a token, or a token tinted over another one
 * (`bg-destructive/20` on the page is { tint: "destructive", alpha: 0.2,
 * over: "background" }).
 */
export type Surface = string | { tint: string; alpha: number; over: string }

export interface ContrastPair {
  fg: string
  bg: Surface
  min: number
  /** Only for themes in this mode (tint strengths differ per mode). */
  mode?: "light" | "dark"
}

export const surfaceLabel = (bg: Surface) =>
  typeof bg === "string"
    ? bg
    : `${bg.tint}/${Math.round(bg.alpha * 100)} on ${bg.over}`

export function resolveSurface(vars: Record<string, string>, bg: Surface) {
  if (typeof bg === "string") return vars[bg]
  const tint = vars[bg.tint]
  const over = vars[bg.over]
  return tint && over ? composite(tint, bg.alpha, over) : undefined
}

/**
 * The pairs every theme must pass, with the WCAG AA minimum for each.
 * destructive and warning are text (errors, badges, destructive buttons),
 * so they need 4.5:1 on the page, on cards and on their own tints: the
 * strongest tint the components use, hover included (destructive: /20 in
 * both modes, see Button and Badge; warning: /15 badges). There is no
 * destructive-foreground: nothing puts text on solid destructive. ring is
 * a focus outline only (non-text), so it keeps 3:1 (UI-06).
 */
export const CONTRAST_PAIRS: ContrastPair[] = [
  { fg: "foreground", bg: "background", min: 4.5 },
  { fg: "card-foreground", bg: "card", min: 4.5 },
  { fg: "popover-foreground", bg: "popover", min: 4.5 },
  { fg: "primary-foreground", bg: "primary", min: 4.5 },
  { fg: "secondary-foreground", bg: "secondary", min: 4.5 },
  { fg: "muted-foreground", bg: "background", min: 4.5 },
  { fg: "muted-foreground", bg: "muted", min: 4.5 },
  { fg: "accent-foreground", bg: "accent", min: 4.5 },
  { fg: "destructive", bg: "background", min: 4.5 },
  { fg: "destructive", bg: "card", min: 4.5 },
  ...(["background", "card"] as const).flatMap((over) => [
    {
      fg: "destructive",
      bg: { tint: "destructive", alpha: 0.2, over },
      min: 4.5,
      mode: "light" as const,
    },
    {
      fg: "destructive",
      bg: { tint: "destructive", alpha: 0.2, over },
      min: 4.5,
      mode: "dark" as const,
    },
  ]),
  { fg: "warning", bg: "background", min: 4.5 },
  { fg: "warning", bg: "card", min: 4.5 },
  {
    fg: "warning",
    bg: { tint: "warning", alpha: 0.15, over: "background" },
    min: 4.5,
  },
  {
    fg: "warning",
    bg: { tint: "warning", alpha: 0.15, over: "card" },
    min: 4.5,
  },
  // Links and soft badges (`bg-primary/12 text-primary`, e.g. Recommended)
  // on cards and on the page.
  { fg: "primary", bg: "card", min: 4.5 },
  { fg: "primary", bg: "background", min: 4.5 },
  {
    fg: "primary",
    bg: { tint: "primary", alpha: 0.12, over: "card" },
    min: 4.5,
  },
  {
    fg: "primary",
    bg: { tint: "primary", alpha: 0.12, over: "background" },
    min: 4.5,
  },
  { fg: "ring", bg: "background", min: 3 },
]
