import wrapAnsiNpm from 'wrap-ansi'

type WrapAnsiOptions = {
  hard?: boolean
  wordWrap?: boolean
  trim?: boolean
}

const wrapAnsiBun = typeof Bun !== 'undefined' && typeof Bun.wrapAnsi === 'function' ? Bun.wrapAnsi : null

const rawWrapAnsi: (input: string, columns: number, options?: WrapAnsiOptions) => string = wrapAnsiBun ?? wrapAnsiNpm

interface AnsiState {
  fg: string | null
  bg: string | null
  bold: boolean
  dim: boolean
  italic: boolean
  underline: boolean
  inverse: boolean
  strike: boolean
  osc8: string | null
}

function createAnsiState(): AnsiState {
  return {
    fg: null,
    bg: null,
    bold: false,
    dim: false,
    italic: false,
    underline: false,
    inverse: false,
    strike: false,
    osc8: null,
  }
}

function applySgrParams(state: AnsiState, paramsStr: string): void {
  const parts = paramsStr === '' ? [0] : paramsStr.split(';').map((s) => (s === '' ? 0 : Number(s)))
  for (let i = 0; i < parts.length; i++) {
    const code = parts[i]!
    if (Number.isNaN(code)) continue
    if (code === 0) {
      state.fg = null
      state.bg = null
      state.bold = false
      state.dim = false
      state.italic = false
      state.underline = false
      state.inverse = false
      state.strike = false
    } else if (code === 1) {
      state.bold = true
    } else if (code === 2) {
      state.dim = true
    } else if (code === 3) {
      state.italic = true
    } else if (code === 4) {
      state.underline = true
    } else if (code === 7) {
      state.inverse = true
    } else if (code === 9) {
      state.strike = true
    } else if (code === 22) {
      state.bold = false
      state.dim = false
    } else if (code === 23) {
      state.italic = false
    } else if (code === 24) {
      state.underline = false
    } else if (code === 27) {
      state.inverse = false
    } else if (code === 29) {
      state.strike = false
    } else if ((code >= 30 && code <= 37) || (code >= 90 && code <= 97)) {
      state.fg = String(code)
    } else if (code === 39) {
      state.fg = null
    } else if ((code >= 40 && code <= 47) || (code >= 100 && code <= 107)) {
      state.bg = String(code)
    } else if (code === 49) {
      state.bg = null
    } else if (code === 38 || code === 48) {
      const isFg = code === 38
      const mode = parts[i + 1]
      if (mode === 5 && parts[i + 2] !== undefined) {
        const val = `${code};5;${parts[i + 2]}`
        if (isFg) state.fg = val
        else state.bg = val
        i += 2
      } else if (mode === 2 && parts[i + 4] !== undefined) {
        const val = `${code};2;${parts[i + 2]};${parts[i + 3]};${parts[i + 4]}`
        if (isFg) state.fg = val
        else state.bg = val
        i += 4
      }
    }
  }
}

function buildCloseSeq(state: AnsiState): string {
  let out = ''
  if (state.osc8 !== null) out += '\x1b]8;;\x07'
  const codes: string[] = []
  if (state.fg !== null) codes.push('39')
  if (state.bg !== null) codes.push('49')
  if (state.bold || state.dim) codes.push('22')
  if (state.italic) codes.push('23')
  if (state.underline) codes.push('24')
  if (state.inverse) codes.push('27')
  if (state.strike) codes.push('29')
  for (const code of codes) out += `\x1b[${code}m`
  return out
}

function buildOpenSeq(state: AnsiState): string {
  const codes: string[] = []
  if (state.bg !== null) codes.push(state.bg)
  if (state.fg !== null) codes.push(state.fg)
  if (state.bold) codes.push('1')
  if (state.dim) codes.push('2')
  if (state.italic) codes.push('3')
  if (state.underline) codes.push('4')
  if (state.inverse) codes.push('7')
  if (state.strike) codes.push('9')
  let out = codes.map((c) => `\x1b[${c}m`).join('')
  if (state.osc8 !== null) out += `\x1b]8;;${state.osc8}\x07`
  return out
}

const ANSI_SEQ_RE = /\x1b\[([0-9;]*)m|\x1b\]8;;([^\x07\x1b]*)(?:\x07|\x1b\\)/g

/**
 * Ensure truecolor, 256-color SGR codes, and OSC 8 hyperlinks are cleanly closed
 * at the end of wrapped lines and reopened on subsequent lines so independent
 * per-line cell writes neither lose colors nor bleed backgrounds across borders.
 */
export function rebalanceAnsiLines(text: string): string {
  if (!text.includes('\n') || !text.includes('\x1b')) return text
  const lines = text.split('\n')
  const state = createAnsiState()
  let pendingOpen = ''
  const out: string[] = []

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i]!
    ANSI_SEQ_RE.lastIndex = 0
    let match: RegExpExecArray | null
    while ((match = ANSI_SEQ_RE.exec(line)) !== null) {
      if (match[1] !== undefined) {
        applySgrParams(state, match[1])
      } else if (match[2] !== undefined) {
        state.osc8 = match[2] === '' ? null : match[2]
      }
    }
    const closeSuffix = i < lines.length - 1 ? buildCloseSeq(state) : ''
    out.push(`${pendingOpen}${line}${closeSuffix}`)
    pendingOpen = i < lines.length - 1 ? buildOpenSeq(state) : ''
  }

  return out.join('\n')
}

const wrapAnsi = (input: string, columns: number, options?: WrapAnsiOptions): string => {
  const wrapped = rawWrapAnsi(input, columns, options)
  return wrapped.includes('\n') && wrapped.includes('\x1b') ? rebalanceAnsiLines(wrapped) : wrapped
}

export { wrapAnsi }
