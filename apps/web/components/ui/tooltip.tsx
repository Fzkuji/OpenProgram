"use client"

import * as React from "react"
import { Slot } from "@radix-ui/react-slot"
import * as TooltipPrimitive from "@radix-ui/react-tooltip"

import { cn } from "@/lib/utils"

// shadcn/ui Tooltip, radix-nova style (the style ui.shadcn.com's docs use),
// from the official registry (/r/styles/radix-nova/tooltip.json): an
// inverted badge with an arrow. Adaptations: package imports, a forwarded
// ref (React 18), the app's type tier instead of text-xs, and
// a z-index above the app's dialogs. HoverTip / TipBody below are the
// app's wrapper around it.

const TooltipContent = React.forwardRef<
  React.ElementRef<typeof TooltipPrimitive.Content>,
  React.ComponentPropsWithoutRef<typeof TooltipPrimitive.Content>
>(({ className, sideOffset = 0, children, ...props }, ref) => (
  <TooltipPrimitive.Portal>
    <TooltipPrimitive.Content
      ref={ref}
      data-slot="tooltip-content"
      sideOffset={sideOffset}
      className={cn(
        // Above dialogs and every menu (layers.css): the tip is portalled.
        "z-(--z-tooltip) inline-flex w-fit max-w-xs origin-(--radix-tooltip-content-transform-origin) items-center gap-1.5 rounded-md bg-foreground px-3 py-1.5 text-fs-xs text-background has-data-[slot=kbd]:pr-1.5 data-[side=bottom]:slide-in-from-top-2 data-[side=left]:slide-in-from-right-2 data-[side=right]:slide-in-from-left-2 data-[side=top]:slide-in-from-bottom-2 **:data-[slot=kbd]:relative **:data-[slot=kbd]:isolate **:data-[slot=kbd]:z-50 **:data-[slot=kbd]:rounded-sm data-[state=delayed-open]:animate-in data-[state=delayed-open]:fade-in-0 data-[state=delayed-open]:zoom-in-95 data-open:animate-in data-open:fade-in-0 data-open:zoom-in-95 data-closed:animate-out data-closed:fade-out-0 data-closed:zoom-out-95",
        className
      )}
      {...props}
    >
      {children}
      <TooltipPrimitive.Arrow className="z-50 size-2.5 translate-y-[calc(-50%_-_2px)] rotate-45 rounded-2xs bg-foreground fill-foreground" />
    </TooltipPrimitive.Content>
  </TooltipPrimitive.Portal>
))
TooltipContent.displayName = TooltipPrimitive.Content.displayName

/** <HoverTip label="..."> around a control names it while the pointer rests
 *  on it. The control itself is all that is mounted: the tip's parts come
 *  with the tip and go when it has closed, and a window shows one at a time. */
interface HoverTipProps {
  label: React.ReactNode
  children: React.ReactElement
  side?: "top" | "right" | "bottom" | "left"
  /** false keeps the tip on `side` even when it is short of room, for
   *  controls whose other sides are covered (a native web view). */
  avoidCollisions?: boolean
  /** true keeps the tip shut while the wrapper stays, so a control that only
   *  sometimes needs a tip (a collapsed rail's rows) is never remounted. */
  disabled?: boolean
}
/** Hover dwell before a tip shows: long enough that passing the pointer
 *  over the controls never flashes tips, short enough to still help. */
const HOVER_TIP_DELAY_MS = 1500

/** A tip that closed opens again without the dwell for this long; its parts
 *  stay as long, which is longer than they take to fade out. */
const REOPEN_MS = 300

type TipState = "closed" | "delayed-open" | "instant-open"

/** The tip that is open in this window: another one that opens closes it. */
let shown: { close: () => void } | null = null

function HoverTip({ label, children, side = "top", avoidCollisions, disabled = false }: HoverTipProps) {
  const id = React.useId()
  const [state, setState] = React.useState<TipState>("closed")
  // The control, while the tip's parts are mounted.
  const [trigger, setTrigger] = React.useState<HTMLElement | null>(null)
  // What the pointer does. Nothing of it is drawn, so passing over a control
  // renders nothing.
  const pointer = React.useRef({
    // 指针是否真的悬在 trigger 上。trigger 拿到焦点时也会请求打开提示——
    // 弹层里选完选项后焦点回到 trigger，就是"选完反而冒提示"的来源。
    // 纯 focus（指针不在）一律不冒。
    inside: false,
    moved: false,
    pressed: false,
    open: false,
    recent: false,
    disabled,
    dwell: 0,
    rest: 0,
    close: () => {},
  })

  const close = () => {
    const at = pointer.current
    window.clearTimeout(at.dwell)
    if (!at.open) return
    at.open = false
    if (shown === at) shown = null
    setState("closed")
    window.clearTimeout(at.rest)
    at.rest = window.setTimeout(() => {
      at.recent = false
      setTrigger(null)
    }, REOPEN_MS)
  }
  const open = (control: HTMLElement, as: TipState) => {
    const at = pointer.current
    window.clearTimeout(at.dwell)
    if (at.open) return
    window.clearTimeout(at.rest)
    at.recent = true
    // trigger 挂着已打开的弹层（PopoverTrigger/Menu 会标
    // aria-expanded="true"）时不再冒提示——弹窗里自带解释，
    // 提示只会和弹窗叠在一起。页面上任何菜单/弹层开着时也不
    // 冒（轻量守卫，替代 modal 的全页交互屏蔽）。
    if (
      at.disabled ||
      !at.inside ||
      control.getAttribute("aria-expanded") === "true" ||
      // A tip on a wrapper (a Select keeps its own trigger) stays
      // away while the control inside has its popup open.
      control.querySelector('[aria-expanded="true"]') != null ||
      document.querySelector(
        '[data-radix-popper-content-wrapper] :is([role="dialog"],[role="menu"])',
      ) != null
    ) {
      return
    }
    shown?.close()
    at.open = true
    at.close = close
    shown = at
    setTrigger(control)
    setState(as)
  }
  React.useEffect(() => { pointer.current.disabled = disabled }, [disabled])
  React.useEffect(() => {
    const at = pointer.current
    return () => {
      window.clearTimeout(at.dwell)
      window.clearTimeout(at.rest)
      at.open = false
      if (shown === at) shown = null
    }
  }, [])

  return (
    <>
      <Slot
        data-state={state}
        aria-describedby={state === "closed" ? undefined : id}
        onPointerEnter={(event: React.PointerEvent) => {
          // A finger has no hover: a tap never leaves a tip standing.
          pointer.current.inside = event.pointerType !== "touch"
        }}
        onPointerMove={(event: React.PointerEvent<HTMLElement>) => {
          const at = pointer.current
          if (event.defaultPrevented || event.pointerType === "touch" || at.moved) return
          at.moved = true
          const control = event.currentTarget
          if (at.recent) open(control, "instant-open")
          else {
            window.clearTimeout(at.dwell)
            at.dwell = window.setTimeout(() => open(control, "delayed-open"), HOVER_TIP_DELAY_MS)
          }
        }}
        onPointerLeave={() => {
          const at = pointer.current
          at.inside = false
          at.moved = false
          // An open tip closes once the pointer is on neither (TooltipContent).
          window.clearTimeout(at.dwell)
        }}
        onPointerDown={(event: React.PointerEvent) => {
          if (event.defaultPrevented) return
          const at = pointer.current
          if (at.open) close()
          at.pressed = true
          document.addEventListener("pointerup", () => { at.pressed = false }, { once: true })
        }}
        onFocus={(event: React.FocusEvent<HTMLElement>) => {
          if (!event.defaultPrevented && !pointer.current.pressed) open(event.currentTarget, "instant-open")
        }}
        onBlur={(event: React.FocusEvent) => { if (!event.defaultPrevented) close() }}
        onClick={(event: React.MouseEvent) => { if (!event.defaultPrevented) close() }}
      >
        {children}
      </Slot>
      {trigger && !disabled ? (
        <TooltipPrimitive.Provider>
          <TooltipPrimitive.Root open={state !== "closed"} onOpenChange={(next) => { if (!next) close() }}>
            <TooltipPrimitive.Trigger asChild>
              <TriggerElement element={trigger} />
            </TooltipPrimitive.Trigger>
            <TooltipContent id={id} data-state={state} side={side} avoidCollisions={avoidCollisions}>{label}</TooltipContent>
          </TooltipPrimitive.Root>
        </TooltipPrimitive.Provider>
      ) : null}
    </>
  )
}

/** Stands for the control where the tip looks for its trigger: the control is
 *  mounted already, outside the tip's own parts. */
function TriggerElement({ element, ref }: { element: HTMLElement; ref?: React.Ref<HTMLElement> }) {
  React.useImperativeHandle(ref, () => element, [element])
  return null
}

/** The one hover-tip layout for controls: a bright first line saying what
 *  the control is and its current value, then an optional muted line with
 *  the detail (a path, what a click does). Pass it as HoverTip's label. */
function TipBody({ title, detail }: { title: React.ReactNode; detail?: React.ReactNode }) {
  return (
    <span className="hover-tip-body">
      <span className="hover-tip-title">{title}</span>
      {detail ? <span className="hover-tip-detail">{detail}</span> : null}
    </span>
  )
}

export { HoverTip, TipBody, HOVER_TIP_DELAY_MS }
