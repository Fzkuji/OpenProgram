"use client";

// Settings → Third-Party Clients → "Other ACP agents": agents with an Agent
// Client Protocol server the person adds by their command, as editors take them
// (GET, POST and DELETE /api/harnesses/acp-agents, runtime/harnesses/acp/agents.py).
// Each is then a row of the Harness menu. The five known agents need no entry here.

import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import { SettingsRow, SettingsSection } from "../settings-ui";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { FieldDescription } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { HttpError, jsonFetch } from "@/lib/net/fetch-client";

interface AddedAgent {
  id: string;
  name: string;
  command: string[];
  /** The names of its environment variables; their values are not sent. */
  env: string[];
  installed: boolean;
}

const QUERY_KEY = ["acp-agents"] as const;
const ENDPOINT = "/api/harnesses/acp-agents";

/** `NAME=value` lines as a map; a line without `=` is returned as the one that is wrong. */
function parseEnv(value: string): { env: Record<string, string>; wrong?: string } {
  const env: Record<string, string> = {};
  for (const line of value.split(/\r?\n/)) {
    if (!line.trim()) continue;
    const at = line.indexOf("=");
    if (at < 1) return { env, wrong: line.trim() };
    env[line.slice(0, at).trim()] = line.slice(at + 1).trim();
  }
  return { env };
}

export function AcpAgents() {
  const { text } = useTranslation();
  const client = useQueryClient();
  const [adding, setAdding] = useState(false);
  const [removing, setRemoving] = useState<AddedAgent | null>(null);
  const { data } = useQuery({ queryKey: QUERY_KEY, queryFn: () => jsonFetch<{ agents: AddedAgent[] }>(ENDPOINT) });

  async function reread() {
    await Promise.all([
      client.invalidateQueries({ queryKey: QUERY_KEY }),
      client.invalidateQueries({ queryKey: ["harnesses"] }),
    ]);
  }

  async function remove(agent: AddedAgent) {
    setRemoving(null);
    try {
      await jsonFetch(`${ENDPOINT}/${encodeURIComponent(agent.id)}`, { method: "DELETE" });
    } catch (e) {
      showToast(text("Could not remove the agent: ", "移除智能体失败：") + String(e), { tone: "error" });
    }
    await reread();
  }

  if (!data) return null;
  return (
    <>
      <SettingsSection
        title={text("Other ACP agents", "其他 ACP 智能体")}
        description={text(
          "Run a conversation in any agent that has an Agent Client Protocol server. Grok Build, OpenCode, Pi, Goose and GitHub Copilot CLI are in the Harness menu without an entry here.",
          "在任何提供 Agent Client Protocol 服务的智能体中运行会话。Grok Build、OpenCode、Pi、Goose 和 GitHub Copilot CLI 已在 Harness 菜单中，无需在此添加。",
        )}
        action={<Button variant="elevated" size="sm" onClick={() => setAdding(true)}>{text("Add agent", "添加智能体")}</Button>}
      >
        {data.agents.map((agent) => (
          <SettingsRow
            key={agent.id}
            label={agent.name}
            description={<code className="break-all">{agent.command.join(" ")}</code>}
          >
            <div className="flex items-center gap-2">
              {agent.installed ? null : <Badge variant="secondary">{text("Command Not Found", "找不到命令")}</Badge>}
              <Button
                variant="ghost"
                size="sm"
                aria-label={text(`Remove ${agent.name}`, `移除 ${agent.name}`)}
                onClick={() => setRemoving(agent)}
              >
                {text("Remove", "移除")}
              </Button>
            </div>
          </SettingsRow>
        ))}
      </SettingsSection>
      {adding ? <AddAgent onClose={() => setAdding(false)} onAdded={() => { setAdding(false); void reread(); }} /> : null}
      {removing ? (
        <ConfirmDialog
          title={text(`Remove ${removing.name}?`, `移除 ${removing.name}？`)}
          description={text(
            "It leaves the Harness menu. The agent, its settings and its sessions stay on this computer.",
            "它会从 Harness 菜单中消失。智能体本身、它的设置和会话仍保留在这台电脑上。",
          )}
          confirmLabel={text("Remove", "移除")}
          destructive
          onConfirm={() => void remove(removing)}
          onCancel={() => setRemoving(null)}
        />
      ) : null}
    </>
  );
}

function AddAgent({ onClose, onAdded }: { onClose: () => void; onAdded: () => void }) {
  const { text } = useTranslation();
  const [name, setName] = useState("");
  const [command, setCommand] = useState("");
  const [variables, setVariables] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  function failure(e: unknown): string {
    const code = e instanceof HttpError ? e.code : undefined;
    return code === "bad_name" ? text("Enter a name of at most 60 characters.", "请填写不超过 60 个字符的名称。")
      : code === "bad_command" ? text("Enter the command. Close every quotation mark.", "请填写命令，并确保引号成对。")
      : code === "bad_env" ? text("Check the names of the environment variables.", "请检查环境变量的名称。")
        : text("Could not add the agent: ", "添加智能体失败：") + String(e);
  }

  async function save() {
    const { env, wrong } = parseEnv(variables);
    if (wrong) {
      setError(text(`Write “${wrong}” as NAME=value.`, `请把“${wrong}”写成 NAME=value。`));
      return;
    }
    setSaving(true);
    setError(null);
    try {
      await jsonFetch(ENDPOINT, { method: "POST", body: JSON.stringify({ name, command, env }) });
      onAdded();
    } catch (e) {
      setError(failure(e));
      setSaving(false);
    }
  }

  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
      <DialogContent className="sm:max-w-[520px]" aria-describedby={undefined}>
        <DialogHeader>
          <DialogTitle>{text("Add an ACP agent", "添加 ACP 智能体")}</DialogTitle>
        </DialogHeader>
        <div className="flex flex-col gap-3">
          <div className="flex flex-col gap-1.5">
            <Label htmlFor="acp-name">{text("Name", "名称")}</Label>
            <Input id="acp-name" value={name} onChange={(e) => setName(e.target.value)} placeholder="Qwen Code" />
          </div>
          <div className="flex flex-col gap-1.5">
            <Label htmlFor="acp-command">{text("Command", "命令")}</Label>
            <Input
              id="acp-command"
              className="font-mono"
              value={command}
              onChange={(e) => setCommand(e.target.value)}
              placeholder="qwen --acp"
            />
            <FieldDescription>
              {text(
                "The command that starts the agent's ACP server, from its documentation. Put quotation marks around a path with spaces.",
                "启动该智能体的 ACP 服务的命令，见它的文档。含空格的路径请加引号。",
              )}
            </FieldDescription>
          </div>
          <div className="flex flex-col gap-1.5">
            <Label htmlFor="acp-env">{text("Environment variables (optional)", "环境变量（可选）")}</Label>
            <Textarea
              id="acp-env"
              className="font-mono"
              rows={3}
              value={variables}
              onChange={(e) => setVariables(e.target.value)}
              placeholder="NAME=value"
            />
          </div>
          {error ? (
            <div role="alert" className="rounded-md border border-accent-red p-2 text-fs-xs text-accent-red">{error}</div>
          ) : null}
        </div>
        <DialogFooter>
          <Button variant="elevated" onClick={onClose}>{text("Cancel", "取消")}</Button>
          <Button disabled={saving || !name.trim() || !command.trim()} onClick={() => void save()}>{text("Add", "添加")}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
