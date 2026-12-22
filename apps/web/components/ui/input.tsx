// shadcn/ui Input, radix-nova style, adapted from the official registry
// (/r/styles/radix-nova/input.json): forwardRef wrapper for React 18,
// --ui-button-h height tier, and rounded-md (8px) per styles/design/shape.css
// so inputs match Button and SearchInput corners.
import * as React from "react"

import { cn } from "@/lib/utils"

const Input = React.forwardRef<HTMLInputElement, React.ComponentProps<"input">>(
  ({ className, type, ...props }, ref) => {
    return (
      <input
        ref={ref}
        type={type}
        data-slot="input"
        className={cn(
          "h-(--ui-button-h) w-full min-w-0 rounded-md border border-input bg-transparent px-2.5 py-1 text-fs-base transition-colors outline-none file:inline-flex file:h-6 file:border-0 file:bg-transparent file:text-fs-base file:font-medium file:text-foreground placeholder:text-muted-foreground focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50 disabled:pointer-events-none disabled:cursor-not-allowed disabled:bg-input/50 disabled:opacity-50 aria-invalid:border-destructive aria-invalid:ring-3 aria-invalid:ring-destructive/20 dark:bg-input/30 dark:disabled:bg-input/80 dark:aria-invalid:border-destructive/50 dark:aria-invalid:ring-destructive/40",
          className
        )}
        {...props}
      />
    )
  }
)
Input.displayName = "Input"

export { Input }
