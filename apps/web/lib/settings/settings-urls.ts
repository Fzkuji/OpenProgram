/**
 * What each Settings page reads, named once so Settings opening can read
 * every page ahead (`settingsPrefetchReads`) and the page finds its answer
 * already kept when it is clicked. This module holds no page code: the
 * Settings shell imports it without pulling in any page.
 */
import { prefetchSettings } from "@/lib/prefs/settings-cache";

export const CHANNEL_ACCOUNTS_URL = "/api/channels/accounts";
export const CHANNEL_BINDINGS_URL = "/api/channels/bindings";
export const CHANNEL_ACCESS_URL = "/api/channels/access";
export const SEARCH_PROVIDERS_URL = "/api/search-providers/list";
export const SETTINGS_URL = "/api/settings";
export const AUTO_MODELS_URL = "/api/models/auto";
export const MEMORY_STATUS_URL = "/api/memory/status?settings=true";
export const VOICE_STATUS_URL = "/api/voice/status";
export const FEATURES_URL = "/api/features";
export const IMPORT_CANDIDATES_URL = "/api/sessions/import/candidates";
export const APP_IMPORT_URL = "/api/app-import";
export const APP_IMPORT_PREVIEW_URL = "/api/app-import/preview";
export const APP_IMPORT_HISTORY_URL = "/api/app-import/history";
export const APP_IMPORT_UNDO_URL = "/api/app-import/undo";
export const BACKUPS_URL = "/api/backups";
export const STORAGE_URL = "/api/storage";
export const PROJECT_SNAPSHOTS_URL = "/api/project-snapshots";
export const REQUEST_REDACTION_URL = "/api/request-redaction";
export const SYSTEM_VERSION_URL = "/api/system/version";
export const PROVIDER_STATUS_URL = "/api/providers/status";
export const PROVIDERS_DETECTED_URL = "/api/providers/detected";
export const PROVIDERS_CATALOGUE_URL = "/api/providers/list";

export const providerModelsUrl = (id: string) => `/api/providers/${encodeURIComponent(id)}/models`;
export const providerConfigUrl = (id: string) => `/api/providers/${encodeURIComponent(id)}/config`;
/** One read serves both the usage panel and the models table's 30-day spend. */
export const providerUsageUrl = (id: string, days: number) =>
  `/api/providers/${encodeURIComponent(id)}/usage?days=${days}&group=day,model`;

export const USAGE_DAYS = 30;
const DAY_SECONDS = 86_400;

/** Token Usage covers 30 days. The window starts on a day boundary so the
 *  address stays the same all day and its answer stays kept. */
export function usageUrls(now = Date.now()) {
  const today = Math.floor(now / 1000 / DAY_SECONDS);
  const since = (today - USAGE_DAYS + 1) * DAY_SECONDS;
  const trend = (group: string) => `/api/usage/trend?bucket=day&days=${USAGE_DAYS}&group=${group}`;
  return {
    summary: `/api/usage/summary?since=${since}`,
    call_kind: trend("call_kind"),
    model_id: trend("model_id"),
    call_label: trend("call_label"),
  };
}

/** Third-Party Harnesses: Claude Code and Codex on this computer, 30 days. */
export const HARNESSES_URL = `/api/usage/harnesses?days=${USAGE_DAYS}`;

/** One harness session's files and how many messages it has, read when its row opens. */
export function harnessSessionUrl(agent: string, id: string): string {
  return `/api/usage/harnesses/session?agent=${encodeURIComponent(agent)}&id=${encodeURIComponent(id)}`;
}

/** Every page's reads, started as Settings opens: one task per address, ordered
 *  lightweight-first so bounded prefetching warms quick tabs first without
 *  clogging the Worker or browser connection pool. Import is left out: it
 *  scans the disk for other agents' conversations and setup, so it reads on
 *  its own page only. So do the backups, the storage and the shared links,
 *  which are opened seldom. */
export function settingsPrefetchReads(now = Date.now()): Array<() => Promise<void>> {
  const usage = usageUrls(now);
  return [
    SETTINGS_URL, SYSTEM_VERSION_URL, FEATURES_URL,
    PROVIDER_STATUS_URL, PROVIDERS_CATALOGUE_URL, PROVIDERS_DETECTED_URL,
    CHANNEL_ACCOUNTS_URL, CHANNEL_BINDINGS_URL, CHANNEL_ACCESS_URL,
    SEARCH_PROVIDERS_URL, MEMORY_STATUS_URL, VOICE_STATUS_URL,
    usage.summary, usage.call_kind,
  ].map((url) => () => prefetchSettings(url));
}
