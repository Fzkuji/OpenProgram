"use client";

/**
 * Hook that exposes functions, pinned-list metadata, and application rows to
 * sidebar & composer React components.
 *
 * `availableFunctions` and `programsMeta` are read from the zustand
 * `useFunctions` store (pushed by the `functions_list` WS handler in
 * use-ws.ts).
 */

import { useEffect, useMemo } from "react";
import { applicationRows, type ApplicationRow } from "@/components/applications/application-rows";
import { hasPinnedApps, isAppPin } from "@/lib/abilities/pinned-items";
import { useFunctions } from "@/lib/abilities/functions-store";
import { useTranslation } from "@/lib/i18n";
import { refreshApplications, useApplicationList } from "@/lib/net/application-list";
import type { AgenticFunction } from "@/lib/session-store";
import { useSessionStore } from "@/lib/session-store";

interface FunctionsMeta {
  favorites: string[];
  folders: Record<string, string[]>;
  icons: Record<string, string>;
}

interface WindowGlobalsState {
  availableFunctions: AgenticFunction[];
  programsMeta: FunctionsMeta;
  appRows?: ApplicationRow[];
}

const EMPTY_META: FunctionsMeta = { favorites: [], folders: {}, icons: {} };
const EMPTY_APP_ROWS: ApplicationRow[] = [];

const EMPTY_FUNCTIONS: AgenticFunction[] = [];

export function useWindowGlobals(scope: "all" | "pinned" = "all"): WindowGlobalsState {
  // The function form needs the catalogue. Navigation needs it only for
  // pinned workflows, never for an empty list or application-only pins.
  const meta = useFunctions((s) => scope === "pinned" && !s.meta?.favorites?.length ? EMPTY_META : s.meta);
  const workflows = scope === "all" || meta?.favorites?.some((key) => !isAppPin(key));
  const functions = useFunctions((s) => workflows ? s.functions : EMPTY_FUNCTIONS);
  const { locale } = useTranslation();

  const pinnedAppsPresent = hasPinnedApps(meta?.favorites);
  const { applications, builtin, loaded } = useApplicationList(pinnedAppsPresent);
  useEffect(() => {
    if (pinnedAppsPresent && !loaded) {
      void refreshApplications().catch(() => undefined);
    }
  }, [pinnedAppsPresent, loaded]);

  const appRows = useMemo(
    () => (pinnedAppsPresent ? applicationRows(applications, builtin, locale === "zh") : EMPTY_APP_ROWS),
    [pinnedAppsPresent, applications, builtin, locale],
  );

  return {
    availableFunctions: functions as AgenticFunction[],
    programsMeta: (meta as FunctionsMeta) ?? EMPTY_META,
    appRows,
  };
}

/** Subscribe to just currentSessionId — reads from the React store, no
 *  polling. */
export function useCurrentSessionId(): string | null {
  return useSessionStore((s) => s.currentSessionId);
}
