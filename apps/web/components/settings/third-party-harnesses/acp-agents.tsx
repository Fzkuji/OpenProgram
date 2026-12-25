"use client";

// Settings → Third-Party Clients → "ACP agents": the agents with an Agent
// Client Protocol server. The five known ones are listed with how to install
// them or what they said of their sign-in; others are added by their command,
// as editors take them, and can be changed and removed
// (/api/harnesses/acp-agents, runtime/harnesses/acp/agents.py).

import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { PlusIcon, Trash2Icon } from "lucide-react";

import { SettingsRow, SettingsSection } from "../settings-ui";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { CopyButton } from "@/components/ui/copy-button";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { FieldDescription } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { SecretInput } from "@/components/ui/secret-input";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { checkHarness, harnessQueryKey, listHarnesses } from "@/lib/models/harness-listing";
import { isAddedAgent, startProblem, type Harness } from "@/lib/models/harnesses";
import { dropAddressParam, useAddressParam } from "@/lib/nav/address-param";
import { HttpError, jsonFetch } from "@/lib/net/fetch-client";
import {
  ACP_AGENTS_KEY, ACP_AGENTS_URL, sentVariables, variablesOf, type AddedAgent, type Variable,
} from "@/lib/settings/acp-agents";

export function AcpAgents() {
  const { text } = useTranslation();
  const client = useQueryClient();
  /** The dialog: a new agent, or the one being changed. */
  const [form, setForm] = useState<{ agent?: AddedAgent } | null>(null);
  const [removing, setRemoving] = useState<AddedAgent | null>(null);
  const [checking, setChecking] = useState<string | null>(null);
  const added = useQuery({
    queryKey: ACP_AGENTS_KEY, queryFn: () => jsonFetch<{ agents: AddedAgent[] }>(ACP_AGENTS_URL),
  });
  const listing = useQuery({ queryKey: harnessQueryKey(null), queryFn: () => listHarnesses(null), staleTime: 60_000 });

  // `?edit=<id>`: the chat's notice of an agent that cannot start opens it here.
  const agents = added.data?.agents;
  const edit = useAddressParam("edit");
  const wanted = agents ? edit : null;
  const [followed, setFollowed] = useState<string | null>(null);
  if (followed !== wanted) {
    setFollowed(wanted);
    const agent = agents?.find((one) => one.id === wanted);
    if (agent) setForm({ agent });
  }
  useEffect(() => { if (wanted) dropAddressParam("edit"); }, [wanted]);

  async function reread() {
    await Promise.all([
      client.invalidateQueries({ queryKey: ACP_AGENTS_KEY }),
      client.invalidateQueries({ queryKey: ["harnesses"] }),
    ]);
  }

  async function remove(agent: AddedAgent) {
    setRemoving(null);
    try {
      await jsonFetch(`${ACP_AGENTS_URL}/${encodeURIComponent(agent.id)}`, { method: "DELETE" });
    } catch (e) {
      showToast(text("Could not remove the agent: ", "移除 Agent 失败：") + String(e), { tone: "error" });
    }
    await reread();
  }

  async function check(id: string) {
    setChecking(id);
    try {
      const found = await checkHarness(null, id);
      if (found?.checkError) showToast(startProblem(found, text), { tone: "error" });
      else if (found && !found.installed) showToast(text(`${found.label} was not found yet.`, `还没有找到 ${found.label}。`), { tone: "warn" });
    } catch (e) {
      showToast(text("Could not ask the agent: ", "无法询问 Agent：") + String(e), { tone: "error" });
    } finally {
      setChecking(null);
      await reread();
    }
  }

  const known = (listing.data ?? []).filter((h) => h.acp && !isAddedAgent(h.id));
  const entryOf = (id: string) => listing.data?.find((h) => h.id === id);
  const checkButton = (id: string, name: string) => (
    <Button
      variant="ghost"
      size="sm"
      disabled={checking !== null}
      aria-label={text(`Check ${name}`, `检查 ${name}`)}
      onClick={() => void check(id)}
    >
      {checking === id ? text("Checking…", "正在检查…") : text("Check", "检查")}
    </Button>
  );

  return (
    <>
      <SettingsSection
        title={text("ACP agents", "ACP Agent")}
        description={text(
          "Run a conversation in any agent that has an Agent Client Protocol server. Grok Build, OpenCode, Pi, Goose and GitHub Copilot CLI are in the Harness menu once installed; add others by their command.",
          "在任何提供 Agent Client Protocol 服务的 Agent 中运行对话。Grok Build、OpenCode、Pi、Goose 和 GitHub Copilot CLI 安装后即在 Harness 菜单中；其他 Agent 按命令添加。",
        )}
        action={<Button variant="elevated" size="sm" onClick={() => setForm({})}>{text("Add agent", "添加 Agent")}</Button>}
      >
        {added.isError ? (
          <SettingsRow label={text("The added agents could not be read.", "无法读取已添加的 Agent。")}>
            <Button variant="elevated" size="sm" onClick={() => void added.refetch()}>{text("Try Again", "重试")}</Button>
          </SettingsRow>
        ) : null}
        {listing.isError ? (
          <SettingsRow label={text("The agents on this computer could not be read.", "无法读取这台电脑上的 Agent。")}>
            <Button variant="elevated" size="sm" onClick={() => void listing.refetch()}>{text("Try Again", "重试")}</Button>
          </SettingsRow>
        ) : null}
        {listing.isPending ? <DelayedLoading delayMs={180} rows={3} /> : null}
        {known.map((entry) => (
          <SettingsRow key={entry.id} label={entry.label} description={entry.installed ? <SignIn entry={entry} /> : <Install entry={entry} />}>
            {checkButton(entry.id, entry.label)}
          </SettingsRow>
        ))}
        {(agents ?? []).map((agent) => {
          const entry = entryOf(agent.id);
          return (
            <SettingsRow
              key={agent.id}
              label={agent.name}
              description={(
                <span className="flex flex-col gap-1">
                  <code className="break-all">{agent.command_text}</code>
                  {agent.missing_env.length ? (
                    <span className="text-accent-red">
                      {text(`No value on this computer: ${agent.missing_env.join(", ")}`, `这台电脑上没有值：${agent.missing_env.join("、")}`)}
                    </span>
                  ) : null}
                  {agent.installed && entry ? <SignIn entry={entry} /> : null}
                </span>
              )}
            >
              <div className="flex flex-wrap items-center gap-2">
                {agent.installed ? null : <Badge variant="secondary">{text("Command Not Found", "找不到命令")}</Badge>}
                {agent.missing_env.length ? null : checkButton(agent.id, agent.name)}
                <Button
                  variant="ghost"
                  size="sm"
                  aria-label={text(`Edit ${agent.name}`, `编辑 ${agent.name}`)}
                  onClick={() => setForm({ agent })}
                >
                  {text("Edit", "编辑")}
                </Button>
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
          );
        })}
      </SettingsSection>
      {form ? (
        <AgentForm
          agent={form.agent}
          onClose={() => setForm(null)}
          onSaved={() => { setForm(null); void reread(); }}
        />
      ) : null}
      {removing ? (
        <ConfirmDialog
          title={text(`Remove ${removing.name}?`, `移除 ${removing.name}？`)}
          description={text(
            "It leaves the Harness menu, and the values of its environment variables are deleted here. Chats that ran in it stay; choose another harness to continue them. The agent, its own settings and its sessions stay on this computer.",
            "它会从 Harness 菜单中消失，这里保存的环境变量值会删除。在它里面运行过的对话会保留，选择其他 Harness 后可以继续。Agent 本身、它自己的设置和对话仍保留在这台电脑上。",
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

/** How an agent that is not on this computer is installed: its command, or its documentation. */
function Install({ entry }: { entry: Harness }) {
  const { text } = useTranslation();
  const { install, url } = entry.setup ?? {};
  return (
    <span className="flex flex-wrap items-center gap-1">
      {text("Not installed.", "未安装。")}
      {install ? (
        <>
          {text("In a terminal, run", "在终端运行")}
          <code className="break-all">{install}</code>
          <CopyButton value={install} label={text("Copy command", "复制命令")} />
        </>
      ) : null}
      {url ? <a className="underline" href={url} target="_blank" rel="noreferrer">{text(`${entry.label} documentation`, `${entry.label} 文档`)}</a> : null}
    </span>
  );
}

/** What an agent last said of its sign-in, with its own command when it has none. */
function SignIn({ entry }: { entry: Harness }) {
  const { text } = useTranslation();
  const signIn = entry.signIn;
  if (!signIn) return null;
  if (entry.checkError) return <span className="text-accent-red">{startProblem(entry, text)}</span>;
  if (entry.signedIn) {
    return <>{signIn.state === "unknown"
      ? text("Has not said yet whether it is signed in", "尚未说明是否已登录")
      : text("Signed in", "已登录")}{entry.version ? ` · ${entry.version}` : ""}</>;
  }
  return (
    <span className="flex flex-wrap items-center gap-1" data-signed-out={entry.id}>
      {text("Not signed in.", "未登录。")}
      {signIn.command ? (
        <>
          {text("In a terminal, run", "在终端运行")}
          <code className="break-all">{signIn.command}</code>
          {signIn.then ? <>{text("and enter", "并输入")} <code>{signIn.then}</code></> : null}
          <CopyButton value={signIn.command} label={text("Copy command", "复制命令")} />
        </>
      ) : text("Sign in with its own command, from its documentation.", "请按它的文档，用它自己的命令登录。")}
    </span>
  );
}

function AgentForm({ agent, onClose, onSaved }: { agent?: AddedAgent; onClose: () => void; onSaved: () => void }) {
  const { text } = useTranslation();
  const [name, setName] = useState(agent?.name ?? "");
  const [command, setCommand] = useState(agent?.command_text ?? "");
  const [variables, setVariables] = useState<Variable[]>(() => variablesOf(agent));
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  function failure(e: unknown): string {
    const code = e instanceof HttpError ? e.code : undefined;
    return code === "bad_name" ? text("Enter a name of at most 60 characters.", "请填写不超过 60 个字符的名称。")
      : code === "name_taken" ? text("Another agent already has this name.", "已有同名的 Agent。")
      : code === "bad_command" ? text("Enter the command. Close every quotation mark.", "请填写命令，并确保引号成对。")
      : code === "bad_env" ? text("Check the names of the environment variables.", "请检查环境变量的名称。")
      : code === "no_value" ? text("Enter a value for every environment variable.", "请为每个环境变量填写值。")
      : code === "unknown_harness" ? text("This agent was removed meanwhile.", "这个 Agent 已被移除。")
        : text("Could not save the agent: ", "保存 Agent 失败：") + String(e);
  }

  async function save() {
    const { env, wrong } = sentVariables(variables, agent?.env);
    if (wrong) {
      setError(wrong.why === "name"
        ? text(`“${wrong.name}” is not a name of an environment variable.`, `“${wrong.name}”不是有效的环境变量名称。`)
        : wrong.why === "twice" ? text(`${wrong.name} is there twice.`, `${wrong.name} 重复了。`)
          : text(`Enter a value for ${wrong.name}.`, `请填写 ${wrong.name} 的值。`));
      return;
    }
    setSaving(true);
    setError(null);
    try {
      await jsonFetch(agent ? `${ACP_AGENTS_URL}/${encodeURIComponent(agent.id)}` : ACP_AGENTS_URL, {
        method: agent ? "PUT" : "POST", body: JSON.stringify({ name, command, env }),
      });
      onSaved();
    } catch (e) {
      setError(failure(e));
      setSaving(false);
    }
  }

  const change = (key: number, patch: Partial<Variable>) =>
    setVariables((rows) => rows.map((row) => row.key === key ? { ...row, ...patch } : row));
  const ready = !saving && !!name.trim() && !!command.trim();

  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
      <DialogContent className="sm:max-w-[560px]" aria-describedby={undefined}>
        <DialogHeader>
          <DialogTitle>{agent ? text(`Edit ${agent.name}`, `编辑 ${agent.name}`) : text("Add an ACP agent", "添加 ACP Agent")}</DialogTitle>
        </DialogHeader>
        <form
          id="acp-agent"
          className="flex min-w-0 flex-col gap-3"
          onSubmit={(event) => { event.preventDefault(); if (ready) void save(); }}
        >
          <div className="flex flex-col gap-1.5">
            <Label htmlFor="acp-name">{text("Name", "名称")}</Label>
            {/* one language: an example to type */}
            <Input id="acp-name" value={name} onChange={(e) => setName(e.target.value)} placeholder="Qwen Code" />
          </div>
          <div className="flex flex-col gap-1.5">
            <Label htmlFor="acp-command">{text("Command", "命令")}</Label>
            <Input
              id="acp-command"
              className="font-mono"
              value={command}
              onChange={(e) => setCommand(e.target.value)}
              // one language: an example to type
              placeholder="qwen --acp"
            />
            <FieldDescription>
              {text(
                "The command that starts the agent's ACP server, from its documentation. Put quotation marks around a path with spaces.",
                "启动该 Agent 的 ACP 服务的命令，见它的文档。含空格的路径请加引号。",
              )}
            </FieldDescription>
          </div>
          <div className="flex flex-col gap-1.5" role="group" aria-labelledby="acp-env">
            <Label id="acp-env">{text("Environment variables (optional)", "环境变量（可选）")}</Label>
            {variables.map((row) => (
              <div key={row.key} className="flex min-w-0 items-center gap-2">
                <Input
                  className="min-w-0 flex-1 font-mono"
                  aria-label={text("Variable name", "变量名称")}
                  value={row.name}
                  onChange={(e) => change(row.key, { name: e.target.value })}
                  placeholder="API_KEY"
                />
                <div className="min-w-0 flex-1">
                  <SecretInput
                    aria-label={text(`Value of ${row.name || "the variable"}`, `${row.name || "变量"}的值`)}
                    value={row.value}
                    onChange={(e) => change(row.key, { value: e.target.value })}
                    placeholder={row.kept ? text("Stored; type to replace", "已保存；输入以替换") : text("Value", "值")}
                  />
                </div>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-sm"
                  aria-label={text(`Remove ${row.name || "the variable"}`, `移除${row.name || "变量"}`)}
                  onClick={() => setVariables((rows) => rows.filter((other) => other.key !== row.key))}
                >
                  <Trash2Icon />
                </Button>
              </div>
            ))}
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="self-start"
              onClick={() => setVariables((rows) => [
                ...rows, { key: Math.max(-1, ...rows.map((row) => row.key)) + 1, name: "", value: "", kept: false },
              ])}
            >
              <PlusIcon aria-hidden="true" />
              {text("Add variable", "添加变量")}
            </Button>
            <FieldDescription>
              {text("Values are kept with your credentials, not in the settings file.", "值与凭据一起保存，不写入设置文件。")}
            </FieldDescription>
          </div>
          {error ? (
            <div role="alert" className="rounded-md border border-accent-red p-2 text-fs-xs text-accent-red">{error}</div>
          ) : null}
        </form>
        <DialogFooter>
          <Button variant="elevated" onClick={onClose}>{text("Cancel", "取消")}</Button>
          <Button type="submit" form="acp-agent" disabled={!ready}>{agent ? text("Save", "保存") : text("Add", "添加")}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
