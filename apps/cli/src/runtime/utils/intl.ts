let graphemeSegmenter: Intl.Segmenter | null = null

export function getGraphemeSegmenter(): Intl.Segmenter {
  if (!graphemeSegmenter) {
    graphemeSegmenter = new Intl.Segmenter(undefined, {
      granularity: 'grapheme'
    })
  }

  return graphemeSegmenter
}

export function firstGrapheme(text: string): string {
  if (!text) {
    return ''
  }

  const segments = getGraphemeSegmenter().segment(text)
  const first = segments[Symbol.iterator]().next().value

  return first?.segment ?? ''
}

/** Return the UTF-16 index of the grapheme immediately before ``index``. */
export function previousGraphemeBoundary(text: string, index: number): number {
  const cursor = Math.min(text.length, Math.max(0, index))
  let previous = 0

  for (const segment of getGraphemeSegmenter().segment(text)) {
    if (segment.index >= cursor) {
      break
    }

    previous = segment.index
  }

  return previous
}

/** Return the UTF-16 index immediately after the grapheme at ``index``. */
export function nextGraphemeBoundary(text: string, index: number): number {
  const cursor = Math.min(text.length, Math.max(0, index))

  for (const segment of getGraphemeSegmenter().segment(text)) {
    if (segment.index > cursor) {
      return segment.index
    }
  }

  return text.length
}
