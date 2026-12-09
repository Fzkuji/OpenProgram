"use client";

/**
 * Startup macOS permission check for local desktop launches.
 *
 * Steady-state page loads check localStorage synchronously and return at once
 * with zero network traffic once handled. When core macOS permissions need
 * user confirmation or a restart, it automatically navigates to the unified
 * Settings -> Permissions page instead of opening a separate popup.
 */
import { useEffect } from "react";

import { openPermissionsSettings, currentReturnPath } from "@/lib/access/open-permissions-settings";
import { desktopBridge } from "@/lib/desktop/desktop-bridge";
import { jsonFetch } from "@/lib/net/fetch-client";
import type { AccessReport } from "@/lib/settings/system-page-queries";
import { readLocal, writeLocal } from "@/lib/storage/local-storage";

export const FIRST_RUN_PERMISSIONS_KEY = "openprogram.permissions.onboarding.v1";

const CORE_MAC_CAPABILITIES = ["accessibility", "screen_recording"] as const;

export function shouldOpenFirstRunOnboarding(report: AccessReport | null | undefined): boolean {
  if (!report || report.platform !== "Darwin") return false;
  if (report.process_restart_required) return true;
  const byId = new Map((report.capabilities ?? []).map((row) => [row.id, row]));
  return CORE_MAC_CAPABILITIES.some((id) => {
    const row = byId.get(id);
    return !row || row.status !== "granted" || Boolean(row.restart_required);
  });
}

function coreMissingCapabilities(report: AccessReport): string[] {
  const byId = new Map((report.capabilities ?? []).map((row) => [row.id, row]));
  const ids = CORE_MAC_CAPABILITIES.filter((id) => {
    const row = byId.get(id);
    return !row || row.status !== "granted" || Boolean(row.restart_required);
  });
  if (ids.length > 0) return [...ids];
  return report.process_restart_required ? ["screen_recording"] : [];
}

function isLocalDesktopSession(): boolean {
  if (typeof window === "undefined") return false;
  if (!["localhost", "127.0.0.1", "[::1]"].includes(window.location.hostname)) return false;
  return Boolean(desktopBridge()?.isDesktop);
}

export function FirstRunPermissions() {
  useEffect(() => {
    if (!isLocalDesktopSession()) return;
    if (readLocal(FIRST_RUN_PERMISSIONS_KEY)) return;
    let cancelled = false;
    const timer = window.setTimeout(() => {
      void jsonFetch<AccessReport>("/api/system/access")
        .then((data) => {
          if (cancelled) return;
          if (data.platform !== "Darwin") {
            writeLocal(FIRST_RUN_PERMISSIONS_KEY, "skipped");
            return;
          }
          if (!shouldOpenFirstRunOnboarding(data)) {
            writeLocal(FIRST_RUN_PERMISSIONS_KEY, "done");
            return;
          }
          const navigated = openPermissionsSettings(
            {
              capabilities: coreMissingCapabilities(data),
              returnTo: currentReturnPath(),
              source: "startup",
            },
            { auto: true },
          );
          if (navigated) {
            writeLocal(FIRST_RUN_PERMISSIONS_KEY, "redirected");
          }
        })
        .catch(() => {
          /* retry on next launch rather than blocking startup */
        });
    }, 800);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, []);

  return null;
}
