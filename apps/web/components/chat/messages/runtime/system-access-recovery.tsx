"use client";

import { useEffect, useRef, useState } from "react";
import { Lock } from "lucide-react";
import { Button } from "@/components/ui/button";
import { currentReturnPath, openPermissionsSettings } from "@/lib/access/open-permissions-settings";
import { systemAccessRequired } from "@/lib/access/system-access-result";
import { useTranslation } from "@/lib/i18n";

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
  restart_required?: boolean;
  setup_group?: string;
  category?: string;
  detail?: string;
  instruction?: string;
};

interface AccessReport { capabilities?: unknown; error?: unknown }

function isRow(value: unknown): value is Row {
  if (!value || typeof value !== "object") return false;
  const { id, status } = value as Record<string, unknown>;
  return typeof id === "string" && typeof status === "string";
}

/**
 * Shows missing OS permissions inline during a wait and redirects live
 * authorization waits automatically to the unified Settings -> Permissions
 * page (pure client navigation, never POSTing a native OS prompt by itself).
 */
export function SystemAccessRecovery({ output, requiredCapabilities, targetApp, autoOpen, onAutoOpen }: {
  output?: unknown; requiredCapabilities?: string[]; targetApp?: string | null; autoOpen: boolean; onAutoOpen?: () => void;
}) {
  const required = requiredCapabilities ?? systemAccessRequired(output);
  const { text } = useTranslation();
  const [rows, setRows] = useState<Row[]>([]);
  const [checked, setChecked] = useState(false);
  const [visibleNow, setVisibleNow] = useState(() => typeof document !== "undefined" && document.visibilityState === "visible");
  const [armed, setArmed] = useState(false);
  const version = useRef(0);
  const key = required.join(",");

  useEffect(() => {
    const controller = new AbortController();
    setChecked(false); setRows([]);
    // A failed check keeps what was read before and asks again, quietly.
    let failures = 0;
    let retry: ReturnType<typeof setTimeout> | undefined;
    async function check() {
      if (controller.signal.aborted) return;
      const current = ++version.current;
      try {
        const response = await fetch("/api/system/access", { cache: "no-store", signal: controller.signal });
        if (!response.ok) throw new Error(String(response.status));
        const data = await response.json() as AccessReport;
        if (!Array.isArray(data.capabilities)) throw new Error("Invalid access report");
        const read = data.capabilities.filter(isRow);
        failures = 0;
        if (!controller.signal.aborted && current === version.current) { setRows(read); setChecked(true); }
      } catch (err) {
        if (controller.signal.aborted || current !== version.current) return;
        console.warn("system access check failed; checking again", err);
        clearTimeout(retry);
        retry = setTimeout(() => void check(), Math.min(30_000, 1000 * 2 ** failures++));
      }
    }
    const visible = () => { const active = document.visibilityState === "visible"; setVisibleNow(active); if (active) void check(); };
    void check();
    window.addEventListener("focus", visible);
    document.addEventListener("visibilitychange", visible);
    return () => { controller.abort(); clearTimeout(retry); window.removeEventListener("focus", visible); document.removeEventListener("visibilitychange", visible); };
  }, [key]);

  const rowById = new Map(rows.map(row => [row.id, row]));
  const missing = required.map(id => rowById.get(id) || {
    id, status: "unknown", settings_available: false,
  }).filter(row => row.status !== "granted");
  const restarting = required.map(id => rowById.get(id)).filter((row): row is Row => Boolean(row?.restart_required));
  const actionable = missing.filter(row => row.status === "not_granted" || row.status === "unknown")
    .filter(row => row.request_mode === "native" || row.request_mode === "settings" || row.can_request || row.settings_guide);
  const local = typeof window !== "undefined" && ["localhost", "127.0.0.1", "[::1]"].includes(window.location.hostname);
  const autoNeededKey = [...new Set([...actionable.map(r => r.id), ...restarting.map(r => r.id)])].join(",");

  // Live waits jump straight to Settings -> Permissions once per wait ID without posting OS prompts.
  useEffect(() => {
    if (!autoOpen || !local || !visibleNow || !checked || armed) return;
    setArmed(true);
    onAutoOpen?.();
    if (autoNeededKey) {
      openPermissionsSettings(
        {
          capabilities: autoNeededKey.split(","),
          targetApp,
          returnTo: currentReturnPath(),
          source: "wait",
        },
        { auto: true },
      );
    }
  }, [autoOpen, local, visibleNow, checked, armed, onAutoOpen, autoNeededKey, targetApp]);

  function openPermissions(ids: string[]) {
    openPermissionsSettings({
      capabilities: ids,
      targetApp,
      returnTo: currentReturnPath(),
      source: "wait",
    });
  }

  const names = missing.map(row => text(row.settings_label || row.label || row.id,
    row.settings_label_zh || row.label_zh || row.label || row.id));
  const list = names.length < 2 ? names.join("")
    : text(`${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`, names.join("、"));
  const app = targetApp?.trim();
  const message = !local
    ? text(`Waiting for ${list} on the execution computer`, `等待执行电脑授权${list}`)
    : app ? text(`Needs ${list} to use ${app}`, `需要${list}权限才能操作 ${app}`)
    : text(`Needs ${list}`, `需要${list}权限`);

  const relaunch = typeof window !== "undefined"
    ? (window as { openprogramDesktop?: { relaunchForPermissions?: () => Promise<boolean> } }).openprogramDesktop?.relaunchForPermissions
    : undefined;

  if (!checked) return null;
  if (!missing.length && restarting.length > 0) {
    return <div role="status" aria-label={text("System access", "系统权限")}
      style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap", color: "var(--text-secondary)" }}>
      <Lock size={15} aria-hidden style={{ flex: "none", color: "var(--accent-yellow)" }} />
      <span>{text("Applying Screen Recording permission…", "正在应用录屏权限…")}</span>
      {local && typeof relaunch === "function" && <Button type="button" variant="elevated" size="sm" onClick={() => void relaunch()}>
        {text("Restart OpenProgram", "重启 OpenProgram")}
      </Button>}
      {local && <Button type="button" variant="ghost" size="sm" onClick={() => openPermissions(restarting.map(r => r.id))}>
        {text("Open Permissions", "前往权限设置")}
      </Button>}
    </div>;
  }
  if (!missing.length) return <div role="status" style={{ color: "var(--text-secondary)" }}>{text("System access is ready.", "系统权限已就绪。")}</div>;
  return <div role="status" aria-label={text("System access", "系统权限")}
    style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap", color: "var(--text-secondary)" }}>
    <Lock size={15} aria-hidden style={{ flex: "none", color: "var(--accent-yellow)" }} />
    <span>{message}</span>
    {local && actionable.length > 0 && (
      <Button type="button" variant="elevated" size="sm" onClick={() => openPermissions(actionable.map(row => row.id))}>
        {text("Open Permissions", "前往权限设置")}
      </Button>
    )}
  </div>;
}
