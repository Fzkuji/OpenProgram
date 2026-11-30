"use client";

import { useEffect, useRef, useState } from "react";
import { Lock } from "lucide-react";
import { Button } from "@/components/ui/button";
import { HoverTip, TipBody } from "@/components/ui/tooltip";
import { useTranslation } from "@/lib/i18n";
import { systemAccessRequired } from "@/lib/access/system-access-result";
import { errorDetailText } from "@/lib/net/error-text";

type Row = {
  id: string;
  label?: string;
  label_zh?: string;
  settings_label?: string;
  settings_label_zh?: string;
  settings_guide?: boolean;
  status: string;
  can_request?: boolean;
  request_mode?: string;
  settings_available?: boolean;
  setup_group?: string;
  category?: string;
  detail?: string;
  instruction?: string;
};

interface AccessReport { capabilities?: unknown; error?: unknown }
interface GuideReply { started?: unknown; error?: unknown }

function isRow(value: unknown): value is Row {
  if (!value || typeof value !== "object") return false;
  const { id, status } = value as Record<string, unknown>;
  return typeof id === "string" && typeof status === "string";
}

/**
 * Native setup belongs to the visible owner UI, never to model-written prose.
 * `autoOpen` only lets the parent acknowledge a live wait. It never POSTs an
 * authorization request. Every POST below is directly reachable from a user
 * click. Status is checked on mount, when the window shows or gets focus
 * back, and after each setup action.
 */
export function SystemAccessRecovery({ output, requiredCapabilities, targetApp, autoOpen, onAutoOpen }: {
  output?: unknown; requiredCapabilities?: string[]; targetApp?: string | null; autoOpen: boolean; onAutoOpen?: () => void;
}) {
  const required = requiredCapabilities ?? systemAccessRequired(output);
  const { text } = useTranslation();
  const [rows, setRows] = useState<Row[]>([]);
  const [pending, setPending] = useState("");
  const [error, setError] = useState("");
  const [checked, setChecked] = useState(false);
  const [visibleNow, setVisibleNow] = useState(() => typeof document !== "undefined" && document.visibilityState === "visible");
  const [armed, setArmed] = useState(false);
  const version = useRef(0);
  const busy = useRef(false);
  const lifetime = useRef<AbortController | null>(null);
  const refresh = useRef<() => Promise<void>>(async () => {});
  const local = typeof window !== "undefined" && ["localhost", "127.0.0.1", "[::1]"].includes(window.location.hostname);
  const key = required.join(",");

  useEffect(() => {
    const controller = new AbortController();
    lifetime.current = controller;
    busy.current = false;
    setPending(""); setChecked(false); setRows([]);
    // A failed check keeps what was read before and asks again, quietly.
    let failures = 0;
    let retry: ReturnType<typeof setTimeout> | undefined;
    async function check() {
      if (busy.current || controller.signal.aborted) return;
      const current = ++version.current;
      try {
        const response = await fetch("/api/system/access", { cache: "no-store", signal: controller.signal });
        if (!response.ok) throw new Error(String(response.status));
        const data = await response.json() as AccessReport;
        if (!Array.isArray(data.capabilities)) throw new Error("Invalid access report");
        const read = data.capabilities.filter(isRow);
        failures = 0;
        if (!controller.signal.aborted && current === version.current) { setRows(read); setChecked(true); setError(""); }
      } catch (error) {
        if (controller.signal.aborted || current !== version.current) return;
        console.warn("system access check failed; checking again", error);
        clearTimeout(retry);
        retry = setTimeout(() => void check(), Math.min(30_000, 1000 * 2 ** failures++));
      }
    }
    const visible = () => { const active = document.visibilityState === "visible"; setVisibleNow(active); if (active) void check(); };
    refresh.current = check;
    void check();
    window.addEventListener("focus", visible);
    document.addEventListener("visibilitychange", visible);
    return () => { controller.abort(); clearTimeout(retry); window.removeEventListener("focus", visible); document.removeEventListener("visibilitychange", visible); };
  }, [key]);

  // The operating system announces no permission change, but granting one
  // means working in System Settings or the system's own prompt, another
  // application: this window loses focus and gets it back when the user
  // returns, and the `focus` listener above checks then. Nothing checks on
  // a timer. A grant made without coming back is picked up by the Worker,
  // which resumes the run and closes the wait (system_access.waits).

  // This acknowledgement only marks the wait seen. It is intentionally
  // separate from setup(), so reconnect/history replay cannot produce a
  // native prompt.
  useEffect(() => {
    if (!autoOpen || !local || !visibleNow || armed) return;
    setArmed(true);
    onAutoOpen?.();
  }, [autoOpen, local, visibleNow, armed, onAutoOpen]);

  const rowById = new Map(rows.map(row => [row.id, row]));
  const missing = required.map(id => rowById.get(id) || {
    id, status: "unknown", settings_available: false,
  }).filter(row => row.status !== "granted");

  // One action for everything missing: each pane opens in turn with the
  // drag guide (a dialog capability gets macOS's own dialog instead).
  const actionable = missing.filter(row => row.status === "not_granted" || row.status === "unknown")
    .filter(row => row.request_mode === "native" || row.can_request || row.settings_guide);

  async function allow() {
    const signal = lifetime.current?.signal;
    if (!signal || signal.aborted || busy.current || !actionable.length) return;
    busy.current = true;
    setPending("all"); setError("");
    try {
      const response = await fetch("/api/system/access/guide", {
        method: "POST", signal,
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ capabilities: actionable.map(row => row.id) }),
      });
      const result = await response.json() as GuideReply;
      if (!response.ok) throw new Error(errorDetailText(result.error, String(response.status)));
      if (!signal.aborted) void refresh.current();
    } catch (e) {
      if (!signal.aborted) setError(e instanceof Error ? e.message : text("Could not open System Settings.", "无法打开系统设置。"));
    } finally {
      if (!signal.aborted) { busy.current = false; setPending(""); }
    }
  }

  const names = missing.map(row => text(row.settings_label || row.label || row.id,
    row.settings_label_zh || row.label_zh || row.label || row.id));
  const list = names.length < 2 ? names.join("")
    : text(`${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`, names.join("、"));
  const app = targetApp?.trim();
  const message = error
    || (!local ? text(`Waiting for ${list} on the execution computer`, `等待执行电脑授权${list}`)
      : app ? text(`Needs ${list} to use ${app}`, `需要${list}权限才能操作 ${app}`)
      : text(`Needs ${list}`, `需要${list}权限`));

  if (!checked) return null;
  if (!missing.length) return <div role="status" style={{ color: "var(--text-secondary)" }}>{text("System access is ready.", "系统权限已就绪。")}</div>;
  return <div role="status" aria-label={text("System access", "系统权限")}
    style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap", color: "var(--text-secondary)" }}>
    <Lock size={15} aria-hidden style={{ flex: "none", color: "var(--accent-yellow)" }} />
    <span>{message}</span>
    {local && actionable.length > 0 && <HoverTip label={<TipBody
      title={text("Opens System Settings", "打开系统设置")}
      detail={text("Drag OpenProgram into the list, or switch it on", "把 OpenProgram 拖进列表，或打开它的开关")} />}>
      <Button type="button" variant="elevated" size="sm" disabled={!!pending} onClick={() => void allow()}>
        {text("Allow", "授权")}
      </Button>
    </HoverTip>}
  </div>;
}
