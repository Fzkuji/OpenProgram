import type { PermissionRulesDetail } from "@/lib/net/ws/ws-events";
import { useSessionStore } from "@/lib/session-store";
import { sameSettingsBranch } from "@/lib/session-store/branch-settings";
import { permissionSnapshotPatch } from "@/lib/session-store/permission-state";
import type { FrameHandlers } from "./frame";

export const sessionSettingFrames: FrameHandlers = {
  permission_rules: ({ data: d }) => {
    // 权限规则面板刷新：把 session 层规则派给 PermissionsSection。
    window.dispatchEvent(
      new CustomEvent("op:permission-rules", {
        detail: (d ?? {}) as PermissionRulesDetail,
      }),
    );
  },
  working_dirs: ({ data: d }) => {
    const dd = (d || {}) as { session_id?: string; dirs?: unknown };
    if (!dd.session_id) return;
    useSessionStore
      .getState()
      .setAdditionalWorkingDirs(
        dd.session_id,
        Array.isArray(dd.dirs) ? (dd.dirs as string[]) : [],
      );
  },
  permission_changed: ({ data: d }) => {
    const value = d as { session_id?: string; mode?: unknown; version?: unknown; branch_id?: unknown; active_branch_id?: unknown };
    if (value?.session_id) {
      const store = useSessionStore.getState();
      const current = store.composerSettingsBySession[value.session_id] ?? {};
      // A legacy broadcast without an owner may still belong to the branch just left.
      if (current.branchSettingsPending && (value.branch_id ?? value.active_branch_id) == null) return;
      if (!sameSettingsBranch(current, value)) return;
      const patch = permissionSnapshotPatch(current, value);
      if (patch) store.setComposerSettings(patch, value.session_id);
    }
  },
  sandbox_changed: ({ data: d }) => {
    const dd = (d || {}) as { session_id?: string; sandbox?: unknown; request_id?: string; active_branch_id?: unknown };
    // Correlated replies belong to their request owner, which rejects stale reads.
    if (dd.request_id) return;
    if (!dd.session_id || typeof dd.sandbox !== "boolean") return;
    if (!sameSettingsBranch(useSessionStore.getState().composerSettingsBySession[dd.session_id] ?? {}, dd)) return;
    useSessionStore
      .getState()
      .setComposerSettings({ sandbox: dd.sandbox }, dd.session_id);
  },
};
