import { useFunctions } from "@/lib/abilities/functions-store";
import { onMachinesMessage } from "@/lib/machines/store";
import { onMyDevices } from "@/lib/my-devices/store";
import { dispatchChanged } from "@/lib/net/ws/changes";
import { noteFrontendBuild } from "@/lib/net/ws/frontend-reload";
import { missedSinceLoad } from "@/lib/net/ws/missed-since-load";
import { loadProgramsMeta } from "@/lib/runtime-bridge/actions/functions-panel";
import { onChannelAccountsMessage } from "@/lib/runtime-bridge/session/conversations";
import { sameFor, type FrameHandlers } from "./frame";

export const catalogFrames: FrameHandlers = {
  changed: (msg) => {
    const frame = msg as { topic?: unknown; keys?: unknown };
    if (typeof frame.topic !== "string") return;
    const keys = Array.isArray(frame.keys) ? frame.keys.filter((k): k is string => typeof k === "string") : null;
    dispatchChanged(frame.topic, keys);
  },
  changes_since: ({ data: d }) => {
    missedSinceLoad(d);
  },
  "skills:changed": () => {
    // File-system watcher fired — refresh the skills list so the
    // /skills page, Discovery counts, and slash menu reflect the
    // change without any user action.
    import("@/lib/abilities/skills-store").then(({ useSkills }) => {
      useSkills.getState().skillsChanged();
    });
  },
  ...sameFor(["plugins:changed", "plugins:update_available"], () => {
    // Both mean "the plugins list is stale" — update_available is
    // broadcast by the server's update poll (server.py) and rides
    // the same refresh so the upgrade hint can surface.
    import("@/lib/abilities/plugins-store").then(({ usePluginsStore }) => {
      usePluginsStore.getState().refresh();
    });
  }),
  "programs:changed": () => {
    // A harness was installed at runtime (cloned into agentics/ or
    // `programs install`) and the backend re-scanned — refresh the
    // function catalogue so its new functions show up live, no
    // reload needed. Same shape as skills/plugins above.
    import("@/lib/abilities/functions-actions").then(({ refreshFunctionsList }) => {
      refreshFunctionsList();
    });
  },
  functions_list: ({ data: d }) => {
    if (Array.isArray(d)) useFunctions.getState().setFunctions(d);
    void loadProgramsMeta();
  },
  channel_accounts: ({ data: d }) => {
    onChannelAccountsMessage(d as never);
  },
  machines: ({ data: d }) => {
    onMachinesMessage(d);
  },
  my_devices_view: ({ data: d }) => {
    onMyDevices(d);
  },
  frontend_build: ({ data: d }) => {
    // Static import: after a swap this page's lazy chunks no longer exist.
    noteFrontendBuild(d?.id);
  },
};
