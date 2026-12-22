"use client"

/**
 * Shared delayed loading placeholders for cold-loading views.
 *
 * Fast and cached reads settle without flashing a skeleton ("waiting says
 * nothing"): placeholders only appear once `loading` stays true past
 * `delayMs` (default 200ms). All blocks use semantic surface tokens and
 * disable pulse animation under `prefers-reduced-motion`.
 */
import * as React from "react"

import { cn } from "@/lib/utils"

export const DEFAULT_LOADING_DELAY_MS = 200

/** Returns `true` only after `loading` stays `true` for at least `delayMs` ms.
 *  Clears synchronously on render the moment `loading` becomes `false`. */
export function useDelayedVisible(
  loading: boolean,
  delayMs: number = DEFAULT_LOADING_DELAY_MS
): boolean {
  const [visible, setVisible] = React.useState(false)

  React.useEffect(() => {
    if (!loading) {
      setVisible(false)
      return
    }
    if (delayMs <= 0) {
      setVisible(true)
      return
    }
    const timer = globalThis.setTimeout(() => setVisible(true), delayMs)
    return () => globalThis.clearTimeout(timer)
  }, [loading, delayMs])

  return loading && visible
}

/** Rectangular token-bound skeleton surface. */
function SkeletonBlock({ className, ...props }: React.ComponentProps<"div">) {
  return (
    <div
      data-slot="skeleton-block"
      aria-hidden="true"
      className={cn(
        "animate-pulse rounded-md bg-muted motion-reduce:animate-none",
        className
      )}
      {...props}
    />
  )
}

/** Single-line text skeleton placeholder. */
function SkeletonLine({ className, ...props }: React.ComponentProps<"div">) {
  return (
    <div
      data-slot="skeleton-line"
      aria-hidden="true"
      className={cn(
        "h-3.5 animate-pulse rounded-xs bg-muted motion-reduce:animate-none",
        className
      )}
      {...props}
    />
  )
}

const ROW_TITLE_WIDTHS = ["w-1/3", "w-2/5", "w-1/4", "w-1/2"] as const
const ROW_SUB_WIDTHS = ["w-2/3", "w-3/5", "w-3/4", "w-1/2"] as const

/** Stacked row placeholders for list and settings cold loads. */
function SkeletonRowList({
  count = 4,
  compact = false,
  className,
  ...props
}: React.ComponentProps<"div"> & {
  count?: number
  compact?: boolean
}) {
  return (
    <div
      data-slot="skeleton-row-list"
      aria-hidden="true"
      className={cn("flex flex-col divide-y divide-border/60", className)}
      {...props}
    >
      {Array.from({ length: count }, (_, index) => (
        <div
          key={index}
          className={cn("flex flex-col gap-2", compact ? "py-2.5" : "py-3.5")}
        >
          <SkeletonLine className={cn("h-4", ROW_TITLE_WIDTHS[index % ROW_TITLE_WIDTHS.length])} />
          {!compact ? (
            <SkeletonLine className={cn("h-3 opacity-70", ROW_SUB_WIDTHS[index % ROW_SUB_WIDTHS.length])} />
          ) : null}
        </div>
      ))}
    </div>
  )
}

export interface DelayedLoadingProps extends React.ComponentProps<"div"> {
  /** Whether the async surface is still loading. Defaults to `true`. */
  loading?: boolean
  /** Milliseconds to wait before revealing the placeholder. Defaults to 200ms. */
  delayMs?: number
  /** Optional screen-reader status label; omit to keep loading silent. */
  label?: string
  /** Number of fallback rows when `children` is omitted. */
  rows?: number
  /** Compact fallback rows (single line each). */
  compact?: boolean
}

/** Reveals a subtle skeleton placeholder only when `loading` lasts longer than
 *  `delayMs`, preventing blank cold-load screens without flashing on cache hits. */
function DelayedLoading({
  loading = true,
  delayMs = DEFAULT_LOADING_DELAY_MS,
  label,
  rows = 4,
  compact = false,
  className,
  children,
  ...props
}: DelayedLoadingProps) {
  const visible = useDelayedVisible(loading, delayMs)
  if (!visible) return null

  const named = Boolean(label)
  return (
    <div
      data-slot="delayed-loading"
      role={named ? "status" : undefined}
      aria-busy="true"
      aria-label={named ? label : undefined}
      aria-hidden={named ? undefined : true}
      className={cn("w-full", className)}
      {...props}
    >
      {children ?? <SkeletonRowList count={rows} compact={compact} />}
    </div>
  )
}

export { DelayedLoading, SkeletonBlock, SkeletonLine, SkeletonRowList }
