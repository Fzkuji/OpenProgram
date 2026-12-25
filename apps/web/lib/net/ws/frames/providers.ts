import { applyProviderQuotaFrame, applyStatusQuotaFrame } from "@/lib/models/provider-state";
import { invalidate as invalidateSettings, setCachedSettings } from "@/lib/prefs/settings-cache";
import { getQueryClient } from "@/lib/query-client";
import { agentSettingsChanged } from "@/lib/runtime-bridge/providers";
import type { ProviderStatusPayload } from "@/lib/settings/provider-status.generated";
import { PROVIDER_STATUS_URL } from "@/lib/settings/settings-urls";
import type { FrameHandlers } from "./frame";

let agentSettingsRefreshQueued = false;

export const providerFrames: FrameHandlers = {
  agent_settings_changed: (_msg, connection) => {
    // Coalesce bursty settings notifications within the same microtask so
    // back-to-back broadcasts do not issue duplicate reads and query invalidations.
    if (!agentSettingsRefreshQueued) {
      agentSettingsRefreshQueued = true;
      queueMicrotask(() => {
        agentSettingsRefreshQueued = false;
        if (!connection.current()) return;
        void agentSettingsChanged();
        const qc = getQueryClient();
        qc.invalidateQueries({ queryKey: ["models-enabled"] });
        qc.invalidateQueries({ queryKey: ["harnesses"] });
        qc.invalidateQueries({ queryKey: ["acp-agents"] });
      });
    }
  },
  provider_quota: ({ data: d }) => {
    // One key's new quota and its provider's picker state: the model
    // picker and its trigger follow it without a request. Update
    // settings-cache directly too so Settings > Providers stays warm
    // even when unmounted, and keep the custom event for active listeners.
    applyProviderQuotaFrame(getQueryClient(), d as never);
    setCachedSettings<ProviderStatusPayload>(PROVIDER_STATUS_URL, (prev) =>
      prev ? applyStatusQuotaFrame(prev, d as never) : prev,
    );
    window.dispatchEvent(new CustomEvent("op:provider-quota", { detail: d }));
  },
  "provider.credentials.changed": ({ data: d }) => {
    // A provider's credential list changed (added, renamed, reordered,
    // cooling, refused): its Credentials section, the card counts and
    // the model menu's key row read it again.
    const provider = typeof d?.provider === "string" ? d.provider : "";
    invalidateSettings(
      provider
        ? `/api/providers/${encodeURIComponent(provider)}/credentials`
        : /\/api\/providers\/[^/]+\/credentials$/,
    );
    const queryClient = getQueryClient();
    queryClient.invalidateQueries({ queryKey: ["provider-credentials", provider] });
    window.dispatchEvent(new CustomEvent("op:provider-credentials-changed", { detail: { provider } }));
  },
  "session.credentials.changed": ({ data: d }) => {
    // A conversation was pinned to a credential, or set back to automatic.
    const sid = typeof d?.session_id === "string" ? d.session_id : "";
    if (sid) getQueryClient().invalidateQueries({ queryKey: ["session-credentials", sid] });
  },
  limit_continuation: ({ data: d }) => {
    // A reply's continuation after a usage limit was set, cancelled or started.
    const sid = typeof d?.session_id === "string" ? d.session_id : "";
    if (sid) getQueryClient().invalidateQueries({ queryKey: ["limit-continuation", sid] });
  },
  provider_models_changed: ({ data: d }) => {
    const provider = typeof d?.provider === "string" ? d.provider : "";
    const queryClient = getQueryClient();
    queryClient.invalidateQueries({ queryKey: ["models-enabled"] });
    // The current settings surface still owns its provider-model rows
    // as local component state.  Give it the same invalidation signal;
    // this can disappear once that surface is migrated to React Query.
    window.dispatchEvent(new CustomEvent("op:provider-models-changed", {
      detail: { provider },
    }));
  },
};
