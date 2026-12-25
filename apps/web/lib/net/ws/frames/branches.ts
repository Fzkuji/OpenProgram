import { useSessionStore } from "@/lib/session-store";
import { currentBranchLists, expireBranchList } from "@/lib/chat/branch-lists";
import { loadCompareCode, useCompare } from "@/lib/chat/compare/compare-state";
import { useSessionHistory } from "@/lib/chat/history/session-history";
import { showToast } from "@/lib/format-utils/toast";
import { translateText } from "@/lib/i18n";
import {
  onBranchCheckedOut,
  onBranchesListMessage,
  onWorkspaceAlignmentResolved,
} from "@/lib/runtime-bridge/session/conversations";
import { sameFor, type FrameHandlers } from "./frame";

export const branchFrames: FrameHandlers = {
  branches_changed: ({ data: d }, connection) => {
    const sid = d?.session_id as string | undefined;
    if (sid) {
      const hadCached = expireBranchList(sid);
      if (
        sid === useSessionStore.getState().currentSessionId ||
        useSessionHistory.getState().pages[sid] ||
        hadCached
      ) {
        connection.send({ action: "list_branches", session_id: sid });
      }
    }
  },
  attach_branch_result: ({ data: d }) => {
    // Failure surface for the Branches panel's "Attach to" action.
    // On success (including duplicate re-attach) the attach card
    // reaches open chats as a transcript update and the branch list
    // as `branches_changed` (websocket_actions/branch.py::handle_attach_branch),
    // so only the failure branch needs handling here.
    if (d?.ok !== false) return;
    // A frame owned by another conversation must not toast into this one.
    const sid = d?.session_id as string | undefined;
    if (sid && sid !== useSessionStore.getState().currentSessionId) return;
    const err = (d?.error as string | undefined) || translateText("unknown error", "未知错误");
    console.error("[frames] attach_branch failed:", d);
    void import("@/lib/format-utils/toast").then(({ showToast }) => {
      showToast(
        translateText(`Branch attach failed: ${err}`, `分支挂接失败：${err}`),
        { tone: "error" },
      );
    });
  },
  merge_branches_result: ({ data: d }, connection) => {
    if (!d?.failed) {
      const touched = new Set<string>();
      if (typeof d?.session_id === "string" && d.session_id) touched.add(d.session_id);
      for (const key of ["peers", "sub_sessions", "peer_session_ids", "merged_sessions"] as const) {
        const list = (d as Record<string, unknown> | undefined)?.[key];
        if (!Array.isArray(list)) continue;
        for (const entry of list) {
          if (typeof entry === "string" && entry) {
            const peerSid = entry.split(":")[0]?.trim();
            if (peerSid) touched.add(peerSid);
          } else if (entry && typeof entry === "object") {
            const peerSid = (entry as { session_id?: unknown }).session_id;
            if (typeof peerSid === "string" && peerSid.trim()) touched.add(peerSid.trim());
          }
        }
      }
      for (const cachedSid of currentBranchLists()) touched.add(cachedSid);
      for (const peerSid of touched) {
        const hadCached = expireBranchList(peerSid);
        if (
          peerSid === useSessionStore.getState().currentSessionId ||
          useSessionHistory.getState().pages[peerSid] ||
          hadCached
        ) {
          connection.send({ action: "list_branches", session_id: peerSid });
        }
      }
      return;
    }
    const sid = d?.session_id as string | undefined;
    if (sid && sid !== useSessionStore.getState().currentSessionId) return;
    const err = (d?.error as string | undefined) || translateText("unknown error", "未知错误");
    console.error("[frames] merge_branches failed:", d);
    void import("@/lib/format-utils/toast").then(({ showToast }) => {
      showToast(
        translateText(`Branch merge failed: ${err}`, `分支合并失败：${err}`),
        { tone: "error" },
      );
    });
  },
  ...sameFor(["branch_renamed", "branch_name_deleted", "branch_deleted"], ({ data: d }, connection) => {
    const sid = d?.session_id as string | undefined;
    if (sid) {
      connection.send({ action: "list_branches", session_id: sid });
    }
  }),
  branches_list: ({ data: d }) => {
    onBranchesListMessage(d as never);
  },
  comparison_changed: ({ data: d }) => {
    if (useCompare.getState().states[String(d?.id)]) void loadCompareCode().then((models) => models.onComparisonChanged(d as never));
  },
  branch_checked_out: ({ data: d }) => {
    onBranchCheckedOut(d as never);
  },
  workspace_alignment_resolved: ({ data: d }) => {
    onWorkspaceAlignmentResolved(d as never);
  },
  ...sameFor(["branch_running_task", "branch_running_task_clear"], (msg, connection) => {
    const d = msg.data;
    // Another branch's run, kept for the panes that show a different
    // branch of the conversation (lib/chat/run/other-branch-runs.ts).
    const type = msg.type ?? "";
    if (d && typeof d === "object") {
      void import("@/lib/chat/run/other-branch-runs").then(({ useOtherBranchRuns }) => {
        if (!connection.current()) return;
        useOtherBranchRuns.getState().applyFrame(type, d as Record<string, unknown>);
      });
    }
  }),
};
