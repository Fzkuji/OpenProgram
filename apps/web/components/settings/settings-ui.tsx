"use client";

/**
 * Settings page building blocks, composed only from the official shadcn/ui
 * components (Card, Field, Separator) — the page, a titled section card,
 * and one labelled row. Every Settings tab lays itself out with these, so
 * no tab carries its own row / label / card CSS.
 */
import type { ReactNode } from "react";

import { cn } from "@/lib/utils";
import {
  Field,
  FieldContent,
  FieldDescription,
  FieldLabel,
  FieldTitle,
} from "@/components/ui/field";

/** A Settings tab: fixed title + description + optional subnav, scrolling body. */
export function SettingsPage({
  title,
  description,
  children,
  bodyClassName,
  actions,
  subnav,
  wide = false,
}: {
  title: ReactNode;
  description?: ReactNode;
  children: ReactNode;
  bodyClassName?: string;
  /** Controls at the end of the title row. */
  actions?: ReactNode;
  /** Optional secondary navigation (e.g. Tabs) rendered in the header outside <h2>. */
  subnav?: ReactNode;
  /** Opt out of the readable max-w-4xl column for wide multi-column/table pages. */
  wide?: boolean;
}) {
  const resetsBodyPad = /\b(?:p|px)-0\b/.test(bodyClassName ?? "");
  const lockedBodyScroll = /\boverflow-hidden\b/.test(bodyClassName ?? "");
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <header
        data-settings-head=""
        className="shrink-0 border-b px-7 pt-5 pb-4 max-[760px]:px-4"
      >
        <div className={cn("flex flex-col gap-1", !wide && "w-full max-w-4xl")}>
          {actions ? (
            <div className="flex flex-wrap items-center justify-between gap-3">
              <h2 className="text-fs-title font-semibold text-text-primary">{title}</h2>
              {actions}
            </div>
          ) : (
            <h2 className="text-fs-title font-semibold text-text-primary">{title}</h2>
          )}
          {description ? (
            <p className="max-w-3xl text-fs-base text-text-muted">{description}</p>
          ) : null}
          {subnav ? (
            <div data-settings-subnav="" className="mt-2 flex max-w-full items-center overflow-x-auto">
              {subnav}
            </div>
          ) : null}
        </div>
      </header>
      <div
        data-settings-body=""
        className={cn(
          "flex min-h-0 flex-1 flex-col gap-10 overflow-y-auto px-7 pt-6 pb-8",
          !resetsBodyPad && "max-[760px]:px-4",
          bodyClassName
        )}
      >
        {wide ? (
          children
        ) : (
          <div
            data-settings-content=""
            className={cn(
              "flex w-full max-w-4xl flex-col [gap:inherit]",
              lockedBodyScroll ? "min-h-0 flex-1" : "grow shrink-0 basis-auto"
            )}
          >
            {children}
          </div>
        )}
      </div>
    </div>
  );
}

/** The title, description and action of a group of settings. */
export function SettingsHeading({
  title,
  description,
  action,
}: {
  title?: ReactNode;
  description?: ReactNode;
  action?: ReactNode;
}) {
  return (
    <div className="flex flex-wrap items-end justify-between gap-x-4 gap-y-2">
      <div className="flex min-w-0 flex-col gap-1">
        {title ? <h3 className="text-fs-md font-medium text-text-primary">{title}</h3> : null}
        {description ? <p className="text-fs-base text-text-muted">{description}</p> : null}
      </div>
      {action ? <div className="flex shrink-0 items-center gap-2">{action}</div> : null}
    </div>
  );
}

/** A titled group of rows on one Card; rows are divided by hairlines. */
export function SettingsSection({
  title,
  description,
  action,
  children,
  className,
}: {
  title?: ReactNode;
  description?: ReactNode;
  action?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  const heading = Boolean(title || description || action);
  return (
    <section className={cn("flex flex-col gap-4", className)}>
      {heading ? <SettingsHeading title={title} description={description} action={action} /> : null}
      {/* As the Claude app: no box, a line only between rows. Under a heading the first row keeps its
          top padding, so the heading stands apart from the rows it names. */}
      <div className={cn("flex flex-col divide-y divide-border [&>*:last-child]:pb-0", !heading && "[&>*:first-child]:pt-0")}>
        {children}
      </div>
    </section>
  );
}

/**
 * One setting: label (+ optional description) on the left, its control on
 * the right, centred on the row's height. Uncustomized default-width inputs
 * (`.w-full`) and selects (`.w-full.max-w-48`) align to 12rem (`w-48`, 192px)
 * so every row lines up while any explicit caller `w-*`, `max-w-*`, or compact
 * `size="sm"` overrides cleanly without fighting specificity. Read-only values
 * truncate inside `max-w-[70%]` without overflowing the pane. `htmlFor` makes
 * the label a real <label> for that control; `stacked` puts a wide control
 * (editor, grid, list) under the label.
 */
export function SettingsRow({
  label,
  description,
  htmlFor,
  stacked = false,
  action,
  children,
  className,
}: {
  label: ReactNode;
  description?: ReactNode;
  htmlFor?: string;
  stacked?: boolean;
  /** Optional right-aligned header action for stacked rows. */
  action?: ReactNode;
  children?: ReactNode;
  className?: string;
}) {
  const heading = htmlFor ? (
    <FieldLabel htmlFor={htmlFor} className="max-w-full">{label}</FieldLabel>
  ) : (
    <FieldTitle className="max-w-full">{label}</FieldTitle>
  );
  if (stacked) {
    return (
      <Field className={cn("py-4", className)}>
        {action ? (
          <div className="flex flex-wrap items-start justify-between gap-2">
            <FieldContent className="min-w-0 flex-1">
              {heading}
              {description ? <FieldDescription>{description}</FieldDescription> : null}
            </FieldContent>
            <div className="flex shrink-0 items-center gap-2">{action}</div>
          </div>
        ) : (
          <FieldContent className="min-w-0">
            {heading}
            {description ? <FieldDescription>{description}</FieldDescription> : null}
          </FieldContent>
        )}
        {children}
      </Field>
    );
  }
  return (
    <Field
      orientation="horizontal"
      className={cn(
        "py-4 data-with-content:items-center max-[520px]:has-[[data-slot=select-trigger]]:flex-col max-[520px]:has-[[data-slot=select-trigger]]:items-stretch max-[520px]:has-[[data-slot=select-trigger]]:gap-2.5 max-[520px]:has-[[data-slot=input]]:flex-col max-[520px]:has-[[data-slot=input]]:items-stretch max-[520px]:has-[[data-slot=input]]:gap-2.5",
        className,
      )}
    >
      <FieldContent className="min-w-0">
        {heading}
        {description ? <FieldDescription>{description}</FieldDescription> : null}
      </FieldContent>
      {children != null ? (
        <div
          data-settings-control=""
          className="flex min-w-0 max-w-[70%] items-center justify-end gap-2 [&>[data-slot=input].w-full]:w-48 [&>[data-slot=select-trigger].w-full.max-w-48]:w-48 [:where(&>[data-slot=button]:not([data-size^=icon]))]:min-w-32 [&>[data-slot=switch]]:shrink-0 [&>[data-slot=toggle-group]]:shrink-0 max-[520px]:has-[[data-slot=select-trigger]]:w-full max-[520px]:has-[[data-slot=select-trigger]]:max-w-full max-[520px]:has-[[data-slot=select-trigger]]:justify-start max-[520px]:has-[[data-slot=input]]:w-full max-[520px]:has-[[data-slot=input]]:max-w-full max-[520px]:has-[[data-slot=input]]:justify-start max-[520px]:[&>[data-slot=input].w-full]:w-full max-[520px]:[&>[data-slot=select-trigger].w-full.max-w-48]:w-full max-[520px]:[&>[data-slot=select-trigger].w-full.max-w-48]:max-w-none max-[520px]:[&>[data-slot=select-trigger]]:w-full max-[520px]:[&>[data-slot=select-trigger]]:max-w-full"
        >
          {children}
        </div>
      ) : null}
    </Field>
  );
}
