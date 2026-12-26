"use client";

/**
 * This computer's system access (Machines) and the SettingRow type for
 * schema-driven settings. Settings opening fetches system access ahead
 * (`prefetchSystemPage`): the access check asks macOS about each capability
 * and takes most of a second.
 */
import { queryOptions, type QueryClient } from "@tanstack/react-query";

import { jsonFetch } from "@/lib/net/fetch-client";
import { QUIET_QUERY, warnOnFailure } from "./quiet-query";

export interface SettingRow {
  key: string;
  group: string;
  label: string;
  widget: "number" | "toggle" | "enum" | "status" | "text" | "json";
  apply: "live" | "next_start";
  help?: string;
  /** The label and help in Chinese; empty where the setting has none. */
  label_zh?: string;
  help_zh?: string;
  value?: unknown;
  choices?: string[];
  choice_labels?: Record<string, { en: string; zh: string }>;
  set?: boolean;
}

export interface Capability {
  id: string;
  label?: string;
  label_zh?: string;
  settings_label?: string;
  settings_label_zh?: string;
  settings_guide?: boolean;
  status: string;
  detail?: string;
  instruction?: string;
  detail_zh?: string;
  instruction_zh?: string;
  can_request?: boolean;
  request_mode?: string;
  settings_url?: string | null;
  settings_available?: boolean;
  restart_required?: boolean;
  setup_group?: string;
  category?: string;
}

export interface AccessReport {
  application?: string;
  platform: string;
  host: string;
  executable: string;
  identity?: {
    application?: string;
    bundle_id?: string;
    bundle_path?: string;
    executable?: string;
  };
  process_restart_required?: boolean;
  capabilities: Capability[];
}

export const systemAccessQuery = queryOptions({
  queryKey: ["system", "access"] as const,
  queryFn: warnOnFailure("/api/system/access", () => jsonFetch<AccessReport>("/api/system/access")),
  // Each read starts a native check (0.3 s). Settings reads it ahead as it
  // opens; the Machines page mounting within 30 s reuses that answer, while
  // returning from System Settings still re-probes on focus.
  staleTime: 30_000,
  refetchOnWindowFocus: true,
  ...QUIET_QUERY,
});

export function prefetchSystemPage(client: QueryClient): Promise<void> {
  return client.prefetchQuery(systemAccessQuery);
}
