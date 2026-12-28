"use client";

/**
 * Permission-mode selector state (per-session, persisted in the store's
 * session scope's settings). Four selectable modes; inherited defaults resolve server-side.
 * See docs/capabilities/permissions.html and agent/permissions/state.py.
 */
import { useCallback, useEffect, useRef, useState } from "react";

import {
  useBoundComposerSettings,
  useBoundSetComposerSettings,
} from "../../state/use-composer-settings";
import { branchTarget } from "@/lib/agents/branch-target";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { useSessionScope } from "@/lib/session-store/session-scope";
import { useSessionStore } from "@/lib/session-store";
import { permissionSnapshotPatch } from "@/lib/session-store/permission-state";
import {
  clearSeededPermissionLoaded,
  getAntigravityPreset,
  isSessionPermissionSeeded,
  readSessionUiSnapshot,
  seedAntigravityPreset,
  seedSessionPermissionLoaded,
  subscribeAntigravityPreset,
  writeSessionUiSnapshot,
} from "@/lib/session-store/session-ui-snapshot";
import { useTranslation } from "@/lib/i18n";
import { showsBranch } from "./shown-branch.ts";

export { clearSeededPermissionLoaded, seedAntigravityPreset, seedSessionPermissionLoaded };
import { harnessOf } from "@/lib/models/harnesses";
import { useSessionAgentSettings } from "../../state/use-session-agent-settings";

export type PermissionMode =
  | "ask" | "acceptEdits" | "plan" | "auto" | "bypass";

export interface PermissionModeOption {
  value: PermissionMode;
  label: string;
  key?: string;   // 数字快捷键提示
  description?: string;
  tag?: string;
  /** The mode a session starts in (DEFAULT_MODE) — the menu tags it "Default". */
  isDefault?: boolean;
  /** Runs without approval gates (Full access / Bypass permissions). */
  danger?: boolean;
}

// The default first, then the tiers by how much proceeds without asking. Every
// row carries a one-line description. Accept edits is an unused option kept
// valid for stored conversations, so it is listed only while it is current.
const MODE_LABELS: {
  value: PermissionMode; en: string; zh: string; key?: string;
  enDesc?: string; zhDesc?: string; tag?: string;
}[] = [
  {
    value: "bypass", en: "Bypass permissions", zh: "Bypass permissions", key: "1",
    enDesc: "Skips routine approvals. Separate rules and sandbox settings still apply.",
    zhDesc: "跳过常规审批。单独设置的规则和沙箱仍然生效。",
  },
  {
    value: "auto", en: "Auto", zh: "Auto", key: "2",
    enDesc: "Fixed rules decide; a model reviews only if chosen in Settings",
    zhDesc: "由固定规则决定；在设置中选择后才由模型审查",
  },
  {
    value: "ask", en: "Manual", zh: "Manual", key: "3",
    enDesc: "Always ask before making changes",
    zhDesc: "修改前总是询问",
  },
  {
    value: "plan", en: "Plan", zh: "Plan", key: "4",
    enDesc: "Create a plan before making changes",
    zhDesc: "修改前先做计划",
  },
  {
    value: "acceptEdits", en: "Accept edits", zh: "Accept edits", key: "5",
    enDesc: "Automatically accept all file edits",
    zhDesc: "自动接受所有文件编辑",
  },
];

// A conversation a harness (Codex) runs: the same stored modes, named for
// what that harness does with each (runtime/harnesses/codex/engine.py
// PERMISSION_MODES). Plan has no Codex counterpart and reads as Read only.
const HARNESS_LABELS: typeof MODE_LABELS = [
  {
    value: "bypass", en: "Full access", zh: "完全访问", key: "1",
    enDesc: "Turns off Codex approval prompts and its sandbox",
    zhDesc: "关闭 Codex 的审批提示和沙箱",
  },
  {
    value: "auto", en: "Auto", zh: "自动", key: "2",
    enDesc: "Codex reviews its own approval requests",
    zhDesc: "由 Codex 审核自己的授权请求",
  },
  {
    value: "acceptEdits", en: "Ask for approval", zh: "需要审批", key: "3",
    enDesc: "Works in the project; asks before anything else",
    zhDesc: "在项目内工作；其他操作先询问",
  },
  {
    value: "ask", en: "Read only", zh: "只读", key: "4",
    enDesc: "Reads files; asks before any change",
    zhDesc: "只读文件；任何修改前先询问",
  },
];

// Claude Code's own modes (runtime/harnesses/claude_code/engine.py PERMISSION_MODES).
const CLAUDE_CODE_LABELS: typeof MODE_LABELS = [
  {
    value: "bypass", en: "Bypass permissions", zh: "跳过授权", key: "1",
    enDesc: "Runs anything without asking",
    zhDesc: "不经询问运行任何操作",
  },
  {
    value: "auto", en: "Auto", zh: "自动", key: "2",
    enDesc: "Claude Code decides which actions need asking",
    zhDesc: "由 Claude Code 判断哪些操作需要询问",
  },
  {
    value: "acceptEdits", en: "Accept edits", zh: "自动接受编辑", key: "3",
    enDesc: "Edits files without asking; asks before commands",
    zhDesc: "直接修改文件；运行命令前先询问",
  },
  {
    value: "ask", en: "Ask", zh: "询问", key: "4",
    enDesc: "Asks before edits and commands",
    zhDesc: "修改和运行命令前都先询问",
  },
  {
    value: "plan", en: "Plan", zh: "Plan", key: "5",
    enDesc: "Plans without making changes",
    zhDesc: "只做计划，不做修改",
  },
];

// DeepSeek Harness's and Gemini CLI's: each either runs its tools or asks for each one.
const ASK_OR_RUN_LABELS: typeof MODE_LABELS = [
  {
    value: "bypass", en: "Full access", zh: "完全访问", key: "1",
    enDesc: "Runs its tools without asking",
    zhDesc: "不经询问运行工具",
  },
  {
    value: "ask", en: "Ask", zh: "询问", key: "2",
    enDesc: "Asks before each tool it runs",
    zhDesc: "每次运行工具前先询问",
  },
];

// Antigravity's: its own permission setting applies to execution (the app's,
// or agy's settings.json when a turn runs headless in agy), and a message from here
// cannot change it (runtime/harnesses/antigravity/); Plan stays selectable per session.
const ANTIGRAVITY_PRESET_NAMES: Record<string, string> = {
  request_review: "Request Review",
  default: "Default",
  auto: "Auto",
  turbo: "Turbo",
};

function antigravityLabels(preset: string | null): typeof MODE_LABELS {
  const name = preset
    ? (ANTIGRAVITY_PRESET_NAMES[preset] ?? preset.replace(/[_-]+/g, " ").replace(/\b\w/g, (c) => c.toUpperCase()))
    : null;
  const bypassRow: (typeof MODE_LABELS)[number] = name
    ? {
        value: "bypass",
        en: name,
        zh: name,
        tag: "Antigravity",
        key: "1",
        enDesc: "Change in Antigravity",
        zhDesc: "在 Antigravity 中修改",
      }
    : {
        value: "bypass",
        en: "As set in Antigravity",
        zh: "按 Antigravity 的设置",
        key: "1",
        enDesc: "Uses Antigravity's permission setting",
        zhDesc: "使用 Antigravity 的权限设置",
      };
  return [
    bypassRow,
    {
      value: "plan",
      en: "Plan",
      zh: "Plan",
      key: "2",
      enDesc: "Plans without making changes",
      zhDesc: "只做计划，不做修改",
    },
  ];
}

/** The outside agents whose only modes are running every tool or asking before each. */
const ASK_OR_RUN = new Set(["deepseek-harness", "gemini-cli", "hermes", "cursor"]);
/** The agents the general ACP engine runs (runtime/harnesses/acp): each decides by its own
 *  settings which tools it asks about, and this menu decides who answers. */
const ACP_AGENTS = new Set(["grok", "opencode", "pi", "goose", "copilot"]);
const isAcpAgent = (harness: string | null) => !!harness && (ACP_AGENTS.has(harness) || harness.startsWith("acp-"));
/** What each asks about, by its own documentation. */
const ACP_ASKS: Record<string, [en: string, zh: string]> = {
  grok: ["Asks you about what Grok Build's permission rules do not allow", "Grok Build 的权限规则未允许的操作会询问你"],
  opencode: [
    "Asks you where OpenCode's permission setting says ask; by default it runs most tools",
    "OpenCode 的 permission 设置为 ask 时询问你；默认情况下大多数工具直接运行",
  ],
  pi: ["Pi runs its own tools without asking; only its extensions ask", "Pi 运行自带工具时不询问，只有扩展会询问"],
  goose: [
    "Asks you where Goose's mode requires approval; in its auto mode it asks nothing",
    "Goose 的模式要求审批时询问你；auto 模式下不询问",
  ],
  copilot: ["Asks you before tools Copilot CLI has not been allowed to use", "Copilot CLI 使用未获允许的工具前询问你"],
};
const ACP_ASKS_OTHER: [en: string, zh: string] = [
  "Asks you when the agent requests approval; its own settings decide about what",
  "Agent 请求审批时询问你；哪些操作需要审批由它自己的设置决定",
];

export function acpLabels(harness: string): typeof MODE_LABELS {
  const [enDesc, zhDesc] = ACP_ASKS[harness] ?? ACP_ASKS_OTHER;
  return [
    {
      value: "bypass", en: "Full access", zh: "完全访问", key: "1",
      enDesc: "Approves everything the agent asks about",
      zhDesc: "Agent 请求批准时全部自动同意",
    },
    { value: "ask", en: "Ask", zh: "询问", key: "2", enDesc, zhDesc },
  ];
}

// cursor-agent's: it cannot ask from a script, so what it may not run is refused
// (runtime/harnesses/cursor/engine.py).
const CURSOR_LABELS: typeof MODE_LABELS = [
  ASK_OR_RUN_LABELS[0],
  {
    value: "ask", en: "Allowed commands only", zh: "只运行已允许的命令", key: "2",
    enDesc: "Refuses commands Cursor has not been allowed to run",
    zhDesc: "Cursor 没被允许的命令一律拒绝",
  },
];

/** The modes a conversation's engine offers, named for what it does with each. */
function labelsFor(harness: string | null, externalPreset: string | null): typeof MODE_LABELS {
  if (harness === "claude-code") return CLAUDE_CODE_LABELS;
  if (harness === "antigravity") return antigravityLabels(externalPreset);
  if (harness === "cursor") return CURSOR_LABELS;
  if (harness && isAcpAgent(harness)) return acpLabels(harness);
  if (harness && ASK_OR_RUN.has(harness)) return ASK_OR_RUN_LABELS;
  return harness ? HARNESS_LABELS : MODE_LABELS;
}

/** A stored mode as the engine's own menu shows it. */
function shownMode(harness: string | null, stored: PermissionMode): PermissionMode {
  if (harness === "antigravity") return stored === "plan" ? "plan" : "bypass";
  if (harness && (ASK_OR_RUN.has(harness) || isAcpAgent(harness))) return stored === "bypass" ? "bypass" : "ask";
  if (harness && harness !== "claude-code" && stored === "plan") return "ask";
  return stored;
}

const DEFAULT_MODE: PermissionMode = "bypass";
const VALID_MODES = new Set<PermissionMode>(["ask", "acceptEdits", "plan", "auto", "bypass"]);

export interface PermissionModeHook {
  mode: PermissionMode;
  pending: boolean;
  error: string | null;
  options: PermissionModeOption[];
  menuOpen: boolean;
  setMenuOpen: (v: boolean | ((prev: boolean) => boolean)) => void;
  set: (m: PermissionMode) => void;
  refresh: () => void;
}

export function usePermissionMode(): PermissionModeHook {
  // Bound to this composer subtree's session scope.
  const settings = useBoundComposerSettings();
  const sid = useSessionScope((s) => s.sid);
  const branchId = settings.active_branch_id ?? null;
  // Until the branch switched to is read, its mode and the version a write
  // must name are unknown.
  const switching = settings.branchSettingsPending === true;
  const [writing, setPending] = useState(false);
  const pending = writing || switching;
  const [error, setError] = useState<string | null>(null);
  const [reportedDefault, setReportedDefault] = useState<{
    sid: string; branchId: string | null; mode: PermissionMode;
  } | null>(null);
  const defaultMode = !switching && reportedDefault && reportedDefault.sid === sid
    && reportedDefault.branchId === branchId ? reportedDefault.mode : null;
  const [externalPreset, setExternalPreset] = useState<string | null>(() => getAntigravityPreset());
  const generation = useRef(0);
  const settingsRef = useRef(settings);
  settingsRef.current = settings;
  const setComposerSettings = useBoundSetComposerSettings();
  const { text } = useTranslation();
  const [menuOpen, setMenuOpen] = useState(false);
  const chat = useSessionAgentSettings().chat;
  const harnessId = chat?.harness ?? harnessOf(chat?.provider) ?? null;
  const isAntigravity = harnessId === "antigravity";
  const inHarness = !!harnessId;
  const snapshotMode = sid ? readSessionUiSnapshot(sid)?.permission_mode : null;
  const validSnapshotMode = snapshotMode && VALID_MODES.has(snapshotMode as PermissionMode)
    ? (snapshotMode as PermissionMode)
    : null;
  const stored = (
    settings.effective_permission
    || settings.permission_mode
    || defaultMode
    || (switching ? null : validSnapshotMode)
    || DEFAULT_MODE
  ) as PermissionMode;
  const mode: PermissionMode = shownMode(harnessId, stored);
  const options: PermissionModeOption[] = labelsFor(harnessId, isAntigravity ? externalPreset : null)
    .filter((m) => inHarness || m.value !== "acceptEdits" || mode === "acceptEdits")
    .map((m) => ({
      value: m.value,
      label: text(m.en, m.zh),
      key: m.key,
      description: m.enDesc ? text(m.enDesc, m.zhDesc ?? m.enDesc) : undefined,
      tag: m.tag,
      isDefault: m.value === (defaultMode ?? DEFAULT_MODE),
      danger: m.value === "bypass" && (!isAntigravity || externalPreset === "turbo"),
    }));
  const applyPreset = useCallback((data: { external_permission_preset?: unknown } | null) => {
    if (data && "external_permission_preset" in data) {
      const next = typeof data.external_permission_preset === "string" && data.external_permission_preset
        ? data.external_permission_preset
        : null;
      seedAntigravityPreset(next);
    }
  }, []);
  useEffect(() => subscribeAntigravityPreset(setExternalPreset), []);
  const apply = useCallback((data: { mode?: unknown; version?: unknown; external_permission_preset?: unknown } | null) => {
    if (!data) return;
    applyPreset(data);
    if (sid && !showsBranch(sid, branchId)) return;
    const patch = permissionSnapshotPatch(settingsRef.current, data);
    if (patch) setComposerSettings(patch);
    if (sid && typeof data.mode === "string" && VALID_MODES.has(data.mode as PermissionMode)) {
      writeSessionUiSnapshot(sid, {
        permission_mode: data.mode,
        ...(typeof data.external_permission_preset === "string"
          ? { external_permission_preset: data.external_permission_preset }
          : {}),
      });
    }
  }, [sid, branchId, setComposerSettings, applyPreset]);
  useEffect(() => {
    let active = true;
    generation.current += 1;
    setError(null);
    setPending(false);
    const cachedPreset = getAntigravityPreset();
    if (isAntigravity) setExternalPreset(cachedPreset);
    if (!sid || switching) return () => { active = false; };
    const maybeRequest = () => {
      if (!active) return;
      // A load can select a branch before React replaces the old listener.
      if (!showsBranch(sid, branchId)) return;
      const storeSettings = useSessionStore.getState?.().composerSettingsBySession?.[sid];
      const hasVersion =
        settingsRef.current.permission_version !== undefined
        || storeSettings?.permission_version !== undefined;
      if (
        isSessionPermissionSeeded(sid, branchId)
        && hasVersion
        && (!isAntigravity || getAntigravityPreset() !== null)
      ) {
        return;
      }
      const payload = isAntigravity
        ? { session_id: sid, ...branchTarget(branchId), harness: "antigravity" }
        : { session_id: sid, ...branchTarget(branchId) };
      void wsRequest<{ mode?: unknown; version?: unknown; error?: string; default_mode?: string; external_permission_preset?: unknown }>(
        "set_permission", payload, "permission_changed", { requestId: true },
      ).then((data) => {
        if (!active) return;
        applyPreset(data);
        if (data && !data.error) apply(data);
        else if (typeof data?.default_mode === "string" && VALID_MODES.has(data.default_mode as PermissionMode)) {
          const next = data.default_mode as PermissionMode;
          setReportedDefault({ sid, branchId, mode: next });
        }
      });
    };
    if (useSessionStore.getState?.().transcriptReadStatus?.[sid] === "loading" && typeof useSessionStore.subscribe === "function") {
      let unsubscribed = false;
      const unsubscribe = useSessionStore.subscribe((s) => {
        if (s.transcriptReadStatus?.[sid] === "loading") return;
        if (!unsubscribed) {
          unsubscribed = true;
          unsubscribe();
          maybeRequest();
        }
      });
      return () => { active = false; if (!unsubscribed) { unsubscribed = true; unsubscribe(); } };
    }
    maybeRequest();
    return () => { active = false; };
  }, [sid, branchId, switching, isAntigravity, apply, applyPreset]);
  const refresh = useCallback(() => {
    if (!isAntigravity || pending) return;
    const operationGeneration = generation.current;
    void wsRequest<{ mode?: unknown; version?: unknown; error?: string; external_permission_preset?: unknown }>(
      "set_permission",
      { session_id: sid, ...branchTarget(branchId), harness: "antigravity", refresh: true },
      "permission_changed",
      { requestId: true },
    ).then((data) => {
      if (operationGeneration !== generation.current) return;
      applyPreset(data);
      if (data && !data.error) apply(data);
    });
  }, [isAntigravity, pending, sid, branchId, apply, applyPreset]);
  const set = useCallback((m: PermissionMode) => {
    // The store changes before this component draws the switch.
    if (pending || (sid && !showsBranch(sid, branchId))) return;
    setError(null);
    setPending(true);
    const operationGeneration = generation.current;
    const expectedVersion = settingsRef.current.permission_version;
    void (async () => {
      // A confirmed version is sufficient for the atomic update. Send it now,
      // without delaying the change behind another settings read.
      const current = expectedVersion !== undefined ? { version: expectedVersion } : await wsRequest<{ mode?: unknown; version?: number; error?: string; external_permission_preset?: unknown }>(
        "set_permission", { session_id: sid, ...branchTarget(branchId) }, "permission_changed", { requestId: true },
      );
      if (operationGeneration !== generation.current || (sid && !showsBranch(sid, branchId))) return;
      if (current?.error === "session_not_found") {
        setComposerSettings({ permission_mode: m, effective_permission: m });
        return;
      }
      if (!current || current.error || current.version === undefined) {
        setError(text("Could not read permission settings. Reconnect and retry.", "无法读取权限设置，请重新连接后重试。"));
        return;
      }
      const result = await wsRequest<{ mode?: unknown; version?: unknown; error?: string; external_permission_preset?: unknown }>(
        "set_permission", { session_id: sid, ...branchTarget(branchId), mode: m, expected_version: expectedVersion ?? current.version },
        "permission_changed", { requestId: true },
      );
      if (operationGeneration !== generation.current || (sid && !showsBranch(sid, branchId))) return;
      apply(result ?? current);
      if (sid && result && !result.error) {
        writeSessionUiSnapshot(sid, { permission_mode: m });
      }
      if (!result || result.error) setError(result?.error === "permission_version_conflict"
        ? text("Another window changed permissions; check the current mode and retry.", "另一个窗口已更改权限，请检查当前模式后重试。")
        : text("Permission update was not confirmed. Reconnect and retry.", "权限更新尚未确认，请重新连接后重试。"));
    })().finally(() => {
      if (operationGeneration === generation.current) setPending(false);
    });
  }, [pending, sid, branchId, setComposerSettings, apply, text]);
  return { mode, options, menuOpen, setMenuOpen, set, pending, error, refresh };
}
