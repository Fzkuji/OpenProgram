"use client";

/**
 * Settings → Third-Party Clients → Unified Agent Bus (MCP)
 *
 * Manages standalone `openprogram-sessions` MCP wiring across external coding
 * clients (`GET /api/harnesses/bus-mcp`, `PUT /api/harnesses/{agent_id}/bus-mcp`),
 * completely decoupled from Model Gateway routing and client sign-in.
 */
import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import { SettingsRow, SettingsSection } from "../settings-ui";
import { AgentMark } from "@/components/chat/top-bar/chips/model-mark";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { Switch } from "@/components/ui/switch";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import {
  BUS_MCP_QUERY_KEY,
  fetchBusMcpStatus,
  normalizeHarnessId,
  setBusMcpTargetEnabled,
  type BusMcpStatusResponse,
  type BusMcpTarget,
} from "@/lib/rooms/rooms-client";

export function BusMcpSection() {
  const { text } = useTranslation();
  const client = useQueryClient();
  const [busyId, setBusyId] = useState<string | null>(null);
  const [enablingAll, setEnablingAll] = useState(false);
  const [rowErrors, setRowErrors] = useState<Record<string, string>>({});

  const query = useQuery({
    queryKey: BUS_MCP_QUERY_KEY,
    queryFn: fetchBusMcpStatus,
  });

  const targets = query.data?.targets ?? [];
  const pendingInstalled = targets.filter((t) => t.installed && !t.enabled && !t.error);

  function patchCachedTarget(updated: BusMcpTarget) {
    client.setQueryData<BusMcpStatusResponse>(BUS_MCP_QUERY_KEY, (prev) =>
      prev
        ? {
            ...prev,
            targets: prev.targets.map((row) => (row.agent_id === updated.agent_id ? updated : row)),
          }
        : prev,
    );
  }

  async function toggleTarget(target: BusMcpTarget, enabled: boolean) {
    setBusyId(target.agent_id);
    setRowErrors(({ [target.agent_id]: _cleared, ...rest }) => rest);
    patchCachedTarget({ ...target, enabled });
    try {
      const saved = await setBusMcpTargetEnabled(target.agent_id, enabled);
      patchCachedTarget(saved);
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      setRowErrors((prev) => ({ ...prev, [target.agent_id]: message }));
      showToast(
        text(
          `Could not update ${target.label}: ${message}`,
          `无法更新 ${target.label}：${message}`,
        ),
        { tone: "error" },
      );
      await client.invalidateQueries({ queryKey: BUS_MCP_QUERY_KEY });
    } finally {
      setBusyId(null);
    }
  }

  async function enableAllInstalled() {
    if (!pendingInstalled.length || enablingAll) return;
    setEnablingAll(true);
    let succeeded = 0;
    try {
      for (const target of pendingInstalled) {
        try {
          const saved = await setBusMcpTargetEnabled(target.agent_id, true);
          patchCachedTarget(saved);
          succeeded += 1;
        } catch (err) {
          const message = err instanceof Error ? err.message : String(err);
          setRowErrors((prev) => ({ ...prev, [target.agent_id]: message }));
        }
      }
      if (succeeded > 0) {
        showToast(
          text(
            `Enabled Unified Agent Bus MCP for ${succeeded} installed ${succeeded === 1 ? "client" : "clients"}.`,
            `已为 ${succeeded} 个已安装客户端启用统一 Agent 总线 MCP。`,
          ),
          { tone: "info" },
        );
      }
    } finally {
      setEnablingAll(false);
      await client.invalidateQueries({ queryKey: BUS_MCP_QUERY_KEY });
    }
  }

  return (
    <SettingsSection
      title={text("Unified Agent Bus (MCP)", "统一 Agent 总线（MCP）")}
      description={text(
        "Connect external clients (Claude Code, Codex, Antigravity, Cursor, Gemini CLI, Claude Desktop) to OpenProgram's conversation bus and Multi-Agent Rooms via the standalone openprogram-sessions MCP server, without changing their model provider or sign-in.",
        "通过独立的 openprogram-sessions MCP 服务将外部客户端（Claude Code、Codex、Antigravity、Cursor、Gemini CLI、Claude Desktop）接入 OpenProgram 的跨对话总线与多 Agent 协作空间，不改动其模型服务商或登录状态。",
      )}
      action={
        <Button
          type="button"
          variant="elevated"
          size="sm"
          disabled={enablingAll || busyId !== null || pendingInstalled.length === 0}
          onClick={() => void enableAllInstalled()}
        >
          {enablingAll
            ? text("Enabling…", "正在启用…")
            : text("Enable All Installed", "启用全部已安装")}
        </Button>
      }
    >
      {query.isPending ? <DelayedLoading delayMs={180} rows={4} /> : null}
      {query.isError ? (
        <SettingsRow label={text("Could not read external client MCP configurations.", "无法读取外部客户端 MCP 配置。")}>
          <Button type="button" variant="elevated" size="sm" onClick={() => void query.refetch()}>
            {text("Try Again", "重试")}
          </Button>
        </SettingsRow>
      ) : null}
      {targets.map((target) => {
        const errText = rowErrors[target.agent_id] || target.error || "";
        const switchDisabled = enablingAll || busyId === target.agent_id || (!target.installed && !target.enabled);
        return (
          <SettingsRow
            key={target.agent_id}
            label={
              <span className="inline-flex flex-wrap items-center gap-2">
                <AgentMark harness={normalizeHarnessId(target.agent_id)} size={16} fit="contain" />
                <span>{target.label}</span>
                {!target.installed ? (
                  <Badge variant="secondary">{text("Not Installed", "未安装")}</Badge>
                ) : null}
              </span>
            }
            description={
              <span className="flex flex-col gap-1">
                <code className="break-all text-fs-xs text-text-muted">{target.config_path}</code>
                {errText ? <span className="text-fs-xs text-destructive">{errText}</span> : null}
              </span>
            }
          >
            <Switch
              checked={target.enabled}
              disabled={switchDisabled}
              aria-label={text(
                `${target.label} Unified Agent Bus MCP`,
                `${target.label} 统一 Agent 总线 MCP`,
              )}
              onCheckedChange={(next) => void toggleTarget(target, next)}
            />
          </SettingsRow>
        );
      })}
    </SettingsSection>
  );
}

export default BusMcpSection;
