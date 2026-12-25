import { cellAtIndex, CellWidth, type Screen, setCellAt } from './screen.js'

/** The parts of a text to cover, as [start, end) positions. */
export type FindCovered = (text: string) => [start: number, end: number][]

interface Row {
  text: string
  /** The column of each character of `text`. */
  columns: number[]
}

/** What a panel draws around its text: spaces and the lines of its border. */
const EDGE = '[\\s│┃|▌█]*'
const START = new RegExp(`^${EDGE}`)
const END = new RegExp(`${EDGE}$`)

function readRow(screen: Screen, row: number): Row {
  let text = ''
  const columns: number[] = []
  for (let col = 0; col < screen.width; col++) {
    const cell = cellAtIndex(screen, row * screen.width + col)
    if (cell.width === CellWidth.SpacerTail || cell.width === CellWidth.SpacerHead) {
      continue
    }
    const char = cell.char || ' '
    for (let i = 0; i < char.length; i++) {
      columns.push(col)
    }
    text += char
  }
  return { text, columns }
}

/**
 * Replaces the found characters in the screen buffer before it is compared
 * with the last frame, so they never reach the terminal, its scrollback or
 * its own text selection. Each cell keeps its width and its colours. A name
 * or an address that was wrapped is found across the two rows.
 *
 * Returns whether anything was replaced; the caller then draws the next frame
 * from the components instead of copying this buffer.
 */
export function coverText(screen: Screen, find: FindCovered): boolean {
  let covered = false

  const cover = (row: number, { columns }: Row, start: number, end: number) => {
    for (const col of new Set(columns.slice(Math.max(0, start), end))) {
      const cell = cellAtIndex(screen, row * screen.width + col)
      covered = true
      setCellAt(screen, col, row, {
        ...cell,
        char: cell.width === CellWidth.Wide ? '＊' : '•',
        hyperlink: undefined
      })
    }
  }

  let above: Row | null = null
  for (let row = 0; row < screen.height; row++) {
    const here = readRow(screen, row)
    for (const [start, end] of find(here.text)) {
      cover(row, here, start, end)
    }
    if (above) {
      const upper = above.text.replace(END, '')
      const lead = START.exec(here.text)![0].length
      const lower = here.text.slice(lead)
      if (upper && lower) {
        // Wrapped at a space, and inside a word that is longer than the row.
        for (const gap of [' ', '']) {
          const border = upper.length + gap.length
          for (const [start, end] of find(upper + gap + lower)) {
            if (start < upper.length && end > border) {
              cover(row - 1, above, start, upper.length)
              cover(row, here, lead, lead + end - border)
            }
          }
        }
      }
    }
    above = here
  }
  return covered
}
