import * as React from "react"

type PointerDownOutside = CustomEvent<{ originalEvent: PointerEvent }>

/** The handlers of a Radix panel (menu, popover, Select) that take part. */
interface PanelHandlers {
  onCloseAutoFocus?: (event: Event) => void
  onEscapeKeyDown?: (event: KeyboardEvent) => void
  onKeyDownCapture?: React.KeyboardEventHandler<HTMLDivElement>
  onPointerDownCapture?: React.PointerEventHandler<HTMLDivElement>
  onPointerDownOutside?: (event: PointerDownOutside) => void
}

/**
 * Where focus goes when a panel closes. Closed with the keyboard (Escape,
 * Enter, Space) it returns to the trigger, so that someone without a mouse
 * keeps their place; closed with the pointer it does not, which would leave
 * a focus ring on a button nobody went to. A caller's own `onCloseAutoFocus`
 * decides instead of both.
 */
export function useKeyboardCloseFocus({
  onCloseAutoFocus, onEscapeKeyDown, onKeyDownCapture, onPointerDownCapture, onPointerDownOutside,
}: PanelHandlers) {
  const byKeyboard = React.useRef(false)
  return {
    onKeyDownCapture(event: React.KeyboardEvent<HTMLDivElement>) {
      if (event.key === "Escape" || event.key === "Enter" || event.key === " ") byKeyboard.current = true
      onKeyDownCapture?.(event)
    },
    onEscapeKeyDown(event: KeyboardEvent) {
      byKeyboard.current = true
      onEscapeKeyDown?.(event)
    },
    onPointerDownCapture(event: React.PointerEvent<HTMLDivElement>) {
      byKeyboard.current = false
      onPointerDownCapture?.(event)
    },
    onPointerDownOutside(event: PointerDownOutside) {
      byKeyboard.current = false
      onPointerDownOutside?.(event)
    },
    onCloseAutoFocus(event: Event) {
      // What the chosen row opened (a dialog, a name field) keeps the focus it took.
      const restore = byKeyboard.current && (document.activeElement ?? document.body) === document.body
      byKeyboard.current = false
      if (onCloseAutoFocus) onCloseAutoFocus(event)
      else if (!restore) event.preventDefault()
    },
  }
}
