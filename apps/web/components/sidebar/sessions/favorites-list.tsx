"use client";

/**
 * Unified Pinned list (`sidebar.favorite_functions` -> "Pinned" / "快捷入口").
 *
 * Reads ordered keys from `programsMeta.favorites` (both workflow names and
 * `"app:<id>"` application keys) together with available workflows and enabled
 * applications to render one draggable FLIP-reordered list.
 */

import { useEffect, useMemo, useRef, useState } from "react";
import { Reorder } from "framer-motion";
import { X } from "lucide-react";

import { ApplicationIcon } from "@/components/applications/application-icon";
import { useApplicationLauncher } from "@/components/applications/use-application-launcher";
import { type AnimatedNavIconHandle } from "@/components/animated-icons";
import { openFunctionForm } from "@/lib/abilities/functions-actions";
import {
  mergeReorderedKeys,
  persistProgramsMeta,
  resolvePinnedEntries,
  unpinKey,
  type PinnedEntry,
} from "@/lib/abilities/pinned-items";
import { setPendingRunFunction } from "@/lib/execution/use-pending-run-function";
import { useTranslation } from "@/lib/i18n";
import { useAppRouter } from "@/lib/nav/use-app-router";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { FUNCTION_ICONS, normalizeIcon } from "./function-icons";
import { useWindowGlobals } from "../use-window-globals";

export function FavoritesList(): React.ReactElement | null {
  const { availableFunctions, programsMeta, appRows = [] } = useWindowGlobals();
  const { text } = useTranslation();
  const router = useAppRouter();
  const launcher = useApplicationLauncher(() => router.push("/chat"));

  const programsFavorites = programsMeta?.favorites;
  const rawFavorites = useMemo(
    () => (Array.isArray(programsFavorites) ? programsFavorites : []),
    [programsFavorites],
  );

  // Local copy of the pinned order; drag updates stay local until drag end.
  const [order, setOrder] = useState<string[]>(rawFavorites);
  const orderRef = useRef<string[]>(order);
  useEffect(() => {
    orderRef.current = order;
  }, [order]);

  // Suppress click activation immediately after finishing a drag.
  const [dragGuard, setDragGuard] = useState(false);

  useEffect(() => {
    setOrder((prev) => {
      if (
        prev.length === rawFavorites.length
        && prev.every((item, index) => item === rawFavorites[index])
      ) {
        return prev;
      }
      return rawFavorites;
    });
  }, [rawFavorites]);

  const items = useMemo(
    () => resolvePinnedEntries(order, availableFunctions || [], appRows),
    [order, availableFunctions, appRows],
  );

  if (items.length === 0) {
    return launcher.error ? (
      <div role="alert" className="px-[8px] py-[4px] text-fs-xs text-destructive">
        {launcher.error}
      </div>
    ) : (
      <>{launcher.dialog}</>
    );
  }

  function activateEntry(entry: PinnedEntry) {
    if (entry.kind === "application") {
      if (entry.app.definition) {
        void launcher.launch(entry.app.definition);
        return;
      }
      if (entry.app.builtinTab) {
        useCenterTabs.getState().openBuiltinTab(entry.app.builtinTab);
        router.push("/chat");
      }
      return;
    }

    // Read pathname at click time so the sidebar list never subscribes to route changes.
    const pathname = window.location.pathname;
    const onChat = pathname === "/chat" || pathname.startsWith("/s/");
    if (!onChat) {
      setPendingRunFunction({
        name: entry.fn.name,
        cat: entry.fn.category || "user",
      });
      router.push("/chat");
      return;
    }
    void openFunctionForm(entry.fn.name);
  }

  function handleReorder(next: PinnedEntry[]) {
    const merged = mergeReorderedKeys(
      next.map((item) => item.key),
      orderRef.current,
    );
    orderRef.current = merged;
    setOrder(merged);
  }

  function commitOrder() {
    const nextOrder = orderRef.current;
    const same =
      rawFavorites.length === nextOrder.length
      && rawFavorites.every((key, index) => key === nextOrder[index]);
    if (same) return;
    void persistProgramsMeta({
      favorites: nextOrder,
      folders: programsMeta?.folders || {},
      icons: programsMeta?.icons || {},
    });
  }

  return (
    <>
      {launcher.dialog}
      {launcher.error ? (
        <div role="alert" className="px-[8px] py-[4px] text-fs-xs text-destructive">
          {launcher.error}
        </div>
      ) : null}
      <Reorder.Group
        axis="y"
        values={items}
        onReorder={handleReorder}
        className="m-0 flex list-none flex-col gap-0 p-0"
      >
        {items.map((entry) => (
          <PinnedRow
            key={entry.key}
            entry={entry}
            iconName={normalizeIcon(
              entry.kind === "workflow"
                ? programsMeta?.icons?.[entry.fn.name]
                : undefined,
            )}
            badge={
              entry.kind === "application"
                ? text("App", "应用")
                : text("Flow", "流程")
            }
            unpinLabel={text(`Unpin ${entry.label}`, `取消固定 ${entry.label}`)}
            unpinTip={text("Unpin from sidebar", "从侧栏取消固定")}
            dragGuard={dragGuard}
            onDragStart={() => setDragGuard(true)}
            onDragEnd={() => {
              commitOrder();
              window.setTimeout(() => setDragGuard(false), 50);
            }}
            onActivate={() => activateEntry(entry)}
            onUnpin={() => void unpinKey(entry.key)}
          />
        ))}
      </Reorder.Group>
    </>
  );
}

function PinnedRow({
  entry,
  iconName,
  badge,
  unpinLabel,
  unpinTip,
  dragGuard,
  onDragStart,
  onDragEnd,
  onActivate,
  onUnpin,
}: {
  entry: PinnedEntry;
  iconName: keyof typeof FUNCTION_ICONS;
  badge: string;
  unpinLabel: string;
  unpinTip: string;
  dragGuard: boolean;
  onDragStart: () => void;
  onDragEnd: () => void;
  onActivate: () => void;
  onUnpin: () => void;
}) {
  const iconRef = useRef<AnimatedNavIconHandle>(null);
  const WorkflowIcon = FUNCTION_ICONS[iconName];

  return (
    <Reorder.Item
      value={entry}
      layout="position"
      onDragStart={onDragStart}
      onDragEnd={onDragEnd}
      className="list-none"
      whileDrag={{
        scale: 1.02,
        boxShadow: "var(--shadow)",
        zIndex: 5,
      }}
      transition={{ type: "spring", stiffness: 600, damping: 40 }}
    >
      <div
        className="ui-list-item group shrink-0 overflow-hidden text-text-primary
          !cursor-grab active:!cursor-grabbing select-none"
        onClick={(e) => {
          if (dragGuard) {
            e.preventDefault();
            e.stopPropagation();
            return;
          }
          onActivate();
        }}
        onMouseEnter={() => {
          if (entry.kind === "workflow") iconRef.current?.startAnimation?.();
        }}
        onMouseLeave={() => {
          if (entry.kind === "workflow") iconRef.current?.stopAnimation?.();
        }}
        data-tip={entry.tip}
        data-pinned-key={entry.key}
        data-pinned-kind={entry.kind}
      >
        <span
          className="inline-flex size-[16px] shrink-0 items-center justify-center leading-none"
          aria-hidden="true"
        >
          {entry.kind === "application" ? (
            <ApplicationIcon icon={entry.app.icon} id={entry.app.id} size={16} />
          ) : (
            <WorkflowIcon ref={iconRef} size={16} />
          )}
        </span>
        <span className="min-w-0 flex-1 truncate text-fs-base">{entry.label}</span>
        <span className="ml-auto flex shrink-0 items-center">
          <span className="text-fs-xs text-text-muted group-hover:hidden group-focus-within:hidden">
            {badge}
          </span>
          <button
            type="button"
            aria-label={unpinLabel}
            data-tip={unpinTip}
            onPointerDown={(e) => e.stopPropagation()}
            onClick={(e) => {
              e.stopPropagation();
              e.preventDefault();
              onUnpin();
            }}
            className="inline-flex h-5 w-0 cursor-pointer items-center justify-center
              overflow-hidden rounded-sm text-text-muted opacity-0 transition-opacity
              hover:bg-bg-active hover:text-text-primary
              focus-visible:w-5 focus-visible:opacity-100 focus-visible:outline-none
              group-hover:w-5 group-hover:opacity-100
              group-focus-within:w-5 group-focus-within:opacity-100"
          >
            <X size={12} aria-hidden="true" />
          </button>
        </span>
      </div>
    </Reorder.Item>
  );
}
