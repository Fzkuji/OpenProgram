/**
 * MCP server add/edit dialog.
 *
 * Extracted from mcp-page.tsx so the page file isn't carrying ~400
 * lines of unrelated form rendering. The dialog is self-contained:
 * it owns its own state, validates the form, fires the test +
 * save endpoints, and signals the parent via ``onSaved`` (with the
 * final name) or ``onClose`` (cancel).
 */
"use client";

import { useEffect, useState } from "react";

import {
  Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { SecretInput } from "@/components/ui/secret-input";
import { Textarea } from "@/components/ui/textarea";
import { Label } from "@/components/ui/label";
import { SimpleSelect } from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { Button } from "@/components/ui/button";
import { useTranslation } from "@/lib/i18n";
import { errorDetailCode, errorDetailText } from "@/lib/net/error-text";
import { listSessionProjects } from "@/lib/projects/list-projects";
import type { ServerStatus } from "./mcp-detail-view";
import { reasonText } from "./mcp-words";
import { SignInWaiting } from "./sign-in-waiting";


export interface EditTarget {
  mode: "add" | "edit";
  name: string;
  transport: "local" | "http" | "sse";
  // local
  command: string;
  /**
   * Secret-bearing inputs always start empty, in edit mode too: the API
   * returns masks rather than values, so there is nothing to prefill.
   * The PATCH body carries only what the user typed, and every name the
   * body omits keeps its stored value (preserve). Typing `NAME=` with
   * an empty value deletes that name.
   */
  env: string;
  /** Names already stored, for display — no values. */
  storedEnvNames: string[];
  // remote
  /** Shown with its credentials as `***`. Sent back unchanged it is the stored address. */
  url: string;
  headers: string;            // "Key: Value" per line
  storedHeaderNames: string[];
  authKind: "none" | "bearer" | "oauth";
  bearerToken: string;
  hasStoredBearerToken: boolean;
  oauthClientName: string;
  oauthScope: string;
  oauthClientId: string;
  oauthClientSecret: string;
  hasStoredClientSecret: boolean;
  oauthRedirectPort: number;
  /** The name of this computer in the redirect address, "127.0.0.1" when left out. */
  oauthRedirectHost?: string;
  // shared
  enabled: boolean;
  timeout_seconds: number;
  /** As typed; empty is the default (DEFAULT_CALL_SECONDS). */
  toolTimeout: string;
  alwaysLoad: boolean;
  /** Local only: start with OpenProgram and do not stop when idle. */
  keepRunning: boolean;
  /** Local only, in minutes as typed; empty is the default (DEFAULT_IDLE_MINUTES). */
  idleMinutes: string;
  /** The projects whose conversations may use it; none for every conversation. */
  projects?: { id: string; name: string }[];
  /** Local only: the folder it starts in; empty is OpenProgram's own. */
  cwd?: string;
}

/** Stands for no project in the select, which keeps no empty value. */
const EVERY_PROJECT = "*";

/** The projects a server can be limited to, read when the dialog opens. */
function useProjectChoices(): { id: string; name: string }[] {
  const [projects, setProjects] = useState<{ id: string; name: string }[]>([]);
  useEffect(() => {
    let live = true;
    listSessionProjects<{ session_id?: string | null; projects?: { id: string; name: string; is_default?: boolean }[] }>("")
      .then((data) => { if (live) setProjects((data?.projects ?? []).filter((project) => !project.is_default)); })
      .catch(() => { /* Without a connection the present choice stays. */ });
    return () => { live = false; };
  }, []);
  return projects;
}

/** How long a call may stay silent when the server's entry does not say
 *  (extensions/mcp/config.py `call_limit_seconds`). */
const DEFAULT_CALL_SECONDS = 300;
/** How long a local server may stay unused when its entry does not say (config.py). */
const DEFAULT_IDLE_MINUTES = 30;

/** The scheme, host and port of an address; the text itself for none. */
function originOf(address: string): string {
  try { return new URL(address).origin; } catch { return address.trim(); }
}

/**
 * Names already stored for `env` / `headers`, with the preserve rule
 * spelled out. Values are deliberately absent — this dialog never
 * receives them, and re-typing a name is how you replace one.
 */
/** What `/api/mcp/test` answers; a failure names why in `error` or `detail`. */
interface McpTestReply {
  ok?: boolean;
  tool_count?: unknown;
  tools?: unknown;
  error?: unknown;
  /** What is known of the error's cause. */
  error_detail?: unknown;
  /** The server answered and asks for a sign-in, which a test does not start. */
  sign_in_needed?: boolean;
  detail?: unknown;
}

function StoredNames({ names }: { names: string[] }) {
  const { text } = useTranslation();
  if (names.length === 0) return null;
  return (
    <div className="text-fs-xs text-text-muted">
      {text("Stored (values hidden): ", "已保存（值不显示）：")}
      <code>{names.join(", ")}</code>
      {text(
        " — leave a name out to keep it, retype it to replace it, or set it to an empty value to delete it.",
        " — 不写该名称即保持不变，重新填写即替换，填空值即删除。",
      )}
    </div>
  );
}

/** Said under a field whose address is shown with its credentials as `***`. */
function HiddenParts({ shown }: { shown: string }) {
  const { text } = useTranslation();
  if (!/:\/\/\S*\*\*\*/.test(shown)) return null;
  return (
    <div className="text-fs-xs text-text-muted">
      {text(
        "*** stands for stored credentials. Leave the address as it is to keep them, or enter the whole address.",
        "*** 代表已保存的凭据。保持地址不变即保留它们，否则请填写完整地址。",
      )}
    </div>
  );
}

export function EditDialog({
  target, servers = [], onClose, onSaved,
}: {
  target: EditTarget;
  /** The servers as they are now: a save waits for the user's sign-in. */
  servers?: ServerStatus[];
  onClose: () => void;
  onSaved: (newName?: string) => void;
}) {
  const { t, text } = useTranslation();
  const [state, setState] = useState<EditTarget>(target);
  const [err, setErr] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  // Tagged busy state so Test and Save buttons each show their own
  // working text — "Testing…" vs "Saving…" — instead of both silently
  // disabling on one shared flag.
  const [busy, setBusy] = useState<null | "save" | "test">(null);
  const saving = busy !== null;
  const choices = useProjectChoices();
  const limitedTo = state.projects ?? [];
  const scopeValue = limitedTo.length ? limitedTo.map((project) => project.id).join(",") : EVERY_PROJECT;
  const isAdd = target.mode === "add";
  const waitingFor = busy === "save" ? servers.find((server) => server.name === state.name.trim() && server.sign_in_url) : undefined;
  const redirectHost = state.oauthRedirectHost || "127.0.0.1";
  const movesHost = !isAdd && target.transport !== "local" && originOf(state.url) !== originOf(target.url);

  /**
   * Parse the KEY=VALUE / Key: Value textarea into a patch map.
   *
   * A line with an empty value keeps the empty string, which the
   * backend reads as an explicit delete. Names the user never typed
   * simply do not appear, which the backend reads as preserve.
   */
  function parseKV(text: string, sep: string): Record<string, string> {
    const out: Record<string, string> = {};
    for (const line of text.split(/\n+/)) {
      const t = line.trim();
      if (!t || t.startsWith("#")) continue;
      const eq = t.indexOf(sep);
      if (eq < 0) continue;
      out[t.slice(0, eq).trim()] = t.slice(eq + sep.length).trim();
    }
    return out;
  }
  const parseEnv = (s: string) => parseKV(s, "=");
  const parseHeaders = (s: string) => parseKV(s, ":");
  function splitCommand(text: string): string[] {
    return text.trim().split(/\s+/).filter(Boolean);
  }

  function buildBody(): { ok: true; body: Record<string, unknown> } | { ok: false; err: string } {
    if (!state.name.trim()) return { ok: false, err: text("Name is required.", "名称为必填项。") };
    const toolTimeout = state.toolTimeout.trim() ? Number(state.toolTimeout) : null;
    if (toolTimeout !== null && !(Number.isFinite(toolTimeout) && toolTimeout > 0))
      return { ok: false, err: text("Tool call timeout must be a number of seconds above 0.", "工具调用超时必须是大于 0 的秒数。") };
    const idleMinutes = (state.idleMinutes || "").trim() ? Number(state.idleMinutes) : null;
    if (idleMinutes !== null && !(Number.isFinite(idleMinutes) && idleMinutes > 0))
      return { ok: false, err: text("The time without use must be a number of minutes above 0.", "空闲时间必须是大于 0 的分钟数。") };
    const base = {
      name: state.name.trim(),
      type: state.transport,
      enabled: state.enabled,
      timeout_seconds: state.timeout_seconds,
      tool_timeout_seconds: toolTimeout,
      always_load: state.alwaysLoad,
      keep_running: state.transport === "local" && state.keepRunning,
      idle_minutes: state.transport === "local" ? idleMinutes : null,
      projects: (state.projects ?? []).map((project) => project.id),
    };
    if (state.transport === "local") {
      const cmd = splitCommand(state.command);
      if (cmd.length === 0) return { ok: false, err: text("Command is required.", "命令为必填项。") };
      const body: Record<string, unknown> = { ...base, command: cmd, cwd: (state.cwd ?? "").trim() };
      const env = parseEnv(state.env);
      // Omit the whole field when the user typed nothing, so every
      // stored name is preserved rather than wiped.
      if (Object.keys(env).length > 0 || isAdd) body.env = env;
      return { ok: true, body };
    }
    if (!state.url.trim()) return { ok: false, err: text("URL is required.", "URL 为必填项。") };
    const auth: Record<string, unknown> = { kind: state.authKind };
    if (state.authKind === "bearer") {
      // On edit, an empty box means "keep the stored token", so it is
      // only required when there is nothing stored to keep.
      if (!state.bearerToken.trim() && (!state.hasStoredBearerToken || movesHost))
        return { ok: false, err: text("Bearer token is required.", "Bearer 令牌为必填项。") };
      if (state.bearerToken.trim()) auth.token = state.bearerToken.trim();
    } else if (state.authKind === "oauth") {
      auth.client_name = state.oauthClientName.trim() || "OpenProgram";
      auth.redirect_port = state.oauthRedirectPort || 0;
      // An emptied field of an edit is sent: left out, the stored value stays.
      const clientId = state.oauthClientId.trim();
      if (state.oauthScope.trim() || !isAdd) auth.scope = state.oauthScope.trim();
      if (clientId || !isAdd) auth.client_id = clientId;
      if (state.oauthClientSecret.trim()) auth.client_secret = state.oauthClientSecret.trim();
      else if (state.hasStoredClientSecret && !clientId) auth.client_secret = "";
      else if (state.hasStoredClientSecret && movesHost)
        return { ok: false, err: text("Enter the client secret again: the stored one is not sent to another host.", "请重新填写 Client secret：已保存的密钥不会发送到其他主机。") };
    }
    const body: Record<string, unknown> = {
      ...base,
      url: state.url.trim(),
      auth,
    };
    const headers = parseHeaders(state.headers);
    if (Object.keys(headers).length > 0 || isAdd) body.headers = headers;
    if (movesHost && state.storedHeaderNames.some((name) => !(name in headers)))
      return { ok: false, err: text("Enter the stored headers again, or empty to delete them: they are not sent to another host.", "请重新填写已保存的请求头，或填空值删除：它们不会发送到其他主机。") };
    return { ok: true, body };
  }

  async function save() {
    setErr(null); setNote(null);
    const built = buildBody();
    if (!built.ok) { setErr(built.err); return; }
    const body = built.body;
    setBusy("save");
    try {
      const r = isAdd
        ? await fetch("/api/mcp/servers", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
          })
        : await fetch(`/api/mcp/servers/${encodeURIComponent(state.name)}`, {
            method: "PATCH", headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
          });
      if (!r.ok) {
        const d = await r.json().catch(() => ({})) as { detail?: unknown };
        setErr(saveFailure(d.detail, r.status));
        return;
      }
      onSaved(state.name.trim());
    } catch (e) {
      setErr(String(e));
    } finally {
      setBusy(null);
    }
  }

  /** Stop waiting for the sign-in a save waits for; the save then ends. */
  async function cancelSignIn(name: string) {
    await fetch(`/api/mcp/servers/${encodeURIComponent(name)}/auth/cancel`, { method: "POST" }).catch(() => undefined);
    onClose();
  }

  /** Why a save failed. A restart that failed answers with a code, not a sentence. */
  function saveFailure(detail: unknown, status: number): string {
    if (errorDetailCode(detail) === "mcp_runtime_restart_failed") {
      return text("The server could not be restarted with these settings. The saved settings are unchanged.", "用这些设置无法重启这个服务，已保存的设置没有变。");
    }
    return reasonText(text, errorDetailText(detail, `HTTP ${status}`));
  }

  async function testRun() {
    setErr(null); setNote(null);
    const built = buildBody();
    if (!built.ok) { setErr(text(`${built.err} (to test)`, `${built.err}（测试前需要修正）`)); return; }
    // An edit is tested with the credentials it keeps, which this dialog never has.
    const body = { ...built.body, name: state.name || "test", enabled: true, ...(isAdd ? {} : { stored: target.name }) };
    setBusy("test");
    try {
      const r = await fetch("/api/mcp/test", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const data = await r.json() as McpTestReply;
      if (r.ok && data.sign_in_needed && state.authKind === "oauth") {
        setNote(text(
          `The server answers and asks for a sign-in. ${isAdd ? "Add" : "Save"} it to sign in.`,
          `服务器有响应，需要登录。${isAdd ? "添加" : "保存"}后即可登录。`,
        ));
        return;
      }
      if (!r.ok || !data.ok) {
        const why = reasonText(text, errorDetailText(data.error_detail || data.error || data.detail, `HTTP ${r.status}`));
        setErr(text(`Test failed: ${why}`, `测试失败：${why}`));
        return;
      }
      const tools = Array.isArray(data.tools) ? data.tools.filter((tool): tool is string => typeof tool === "string") : [];
      const count = typeof data.tool_count === "number" ? data.tool_count : tools.length;
      setNote(text(
        `✓ test ok - ${count} tool(s): ${tools.join(", ")}`,
        `✓ 测试通过 - ${count} 个工具：${tools.join(", ")}`,
      ));
    } catch (e) {
      setErr(String(e));
    } finally {
      setBusy(null);
    }
  }

  return (
    <Dialog open={true} onOpenChange={(o) => { if (!o) onClose(); }}>
      <DialogContent className="flex max-h-[86vh] flex-col overflow-hidden sm:max-w-[560px]" aria-describedby={undefined}>
        <DialogHeader>
          <DialogTitle>
            {isAdd ? text("Add MCP server", "添加 MCP 服务器") : text(`Edit ${target.name}`, `编辑 ${target.name}`)}
          </DialogTitle>
        </DialogHeader>

        <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto px-0.5 pr-1">
          <div className="flex flex-col gap-1.5">
            <Label htmlFor="mcp-name">{text("Name", "名称")}</Label>
            <Input
              id="mcp-name"
              value={state.name}
              disabled={!isAdd}
              onChange={(e) => setState({ ...state, name: e.target.value })}
              placeholder="drawio"
              
            />
          </div>

          <div className="flex flex-col gap-1.5">
            <Label htmlFor="mcp-transport">{text("Transport", "传输")}</Label>
            <SimpleSelect label={text("Transport", "传输")}
              id="mcp-transport"
              className="w-full max-w-none"
              value={state.transport}
              onValueChange={(value) => setState({ ...state, transport: value })}
              options={[
                { value: "local" as EditTarget["transport"], label: text("local (stdio subprocess)", "local（stdio 子进程）") },
                { value: "http" as EditTarget["transport"], label: text("http (Streamable HTTP)", "http（可流式 HTTP）") },
                { value: "sse" as EditTarget["transport"], label: text("sse (legacy Server-Sent Events)", "sse（旧版 Server-Sent Events）") },
              ]}
            />
          </div>

          <div className="flex flex-col gap-1.5">
            <Label htmlFor="mcp-projects">{text("Used in", "用于")}</Label>
            <SimpleSelect label={text("Used in", "用于")}
              id="mcp-projects"
              className="w-full max-w-none"
              value={scopeValue}
              onValueChange={(value) => setState({
                ...state,
                projects: value === EVERY_PROJECT ? [] : value === scopeValue ? limitedTo : choices.filter((project) => project.id === value),
              })}
              options={[
                { value: EVERY_PROJECT, label: text("Every conversation", "所有对话") },
                ...(limitedTo.length && !choices.some((project) => project.id === scopeValue)
                  ? [{ value: scopeValue, label: limitedTo.map((project) => project.name || project.id).join(", ") }] : []),
                ...choices.map((project) => ({ value: project.id, label: project.name })),
              ]}
            />
          </div>

          {state.transport === "local" ? (
            <>
              <div className="flex flex-col gap-1.5">
                <Label htmlFor="mcp-cmd">{text("Command", "命令")}</Label>
                <Input
                  id="mcp-cmd"
                  value={state.command}
                  onChange={(e) => setState({ ...state, command: e.target.value })}
                  // one language: an example to type
                  placeholder="npx -y @drawio/mcp"
                  className="font-mono"
                />
                <HiddenParts shown={target.command} />
              </div>

              <div className="flex flex-col gap-1.5">
                <Label htmlFor="mcp-cwd">{text("Start folder (optional)", "启动文件夹（可选）")}</Label>
                <Input
                  id="mcp-cwd"
                  value={state.cwd ?? ""}
                  placeholder={text("OpenProgram's own folder", "OpenProgram 自己的文件夹")}
                  onChange={(e) => setState({ ...state, cwd: e.target.value })}
                />
              </div>
              <div className="flex flex-col gap-1.5">
                <Label htmlFor="mcp-env">{text("Environment (KEY=VALUE per line)", "环境变量（每行 KEY=VALUE）")}</Label>
                <Textarea
                  id="mcp-env"
                  value={state.env}
                  onChange={(e) => setState({ ...state, env: e.target.value })}
                  placeholder="GITHUB_PERSONAL_ACCESS_TOKEN=ghp_..."
                  className="min-h-[100px] font-mono text-fs-base"
                />
                <StoredNames names={state.storedEnvNames} />
              </div>
            </>
          ) : (
            <>
              <div className="flex flex-col gap-1.5">
                <Label htmlFor="mcp-url">URL</Label>
                <Input
                  id="mcp-url"
                  value={state.url}
                  onChange={(e) => setState({ ...state, url: e.target.value })}
                  placeholder="https://mcp.example.com/mcp"
                  className="font-mono"
                />
                <HiddenParts shown={target.url} />
              </div>

              <div className="flex flex-col gap-1.5">
                <Label htmlFor="mcp-headers">{text("Headers (Key: Value per line)", "请求头（每行 Key: Value）")}</Label>
                <Textarea
                  id="mcp-headers"
                  value={state.headers}
                  onChange={(e) => setState({ ...state, headers: e.target.value })}
                  // one language: an example to type
                  placeholder="X-Tenant: acme"
                  className="min-h-[60px] font-mono text-fs-base"
                />
                <StoredNames names={state.storedHeaderNames} />
              </div>

              <div className="flex flex-col gap-1.5">
                <Label htmlFor="mcp-auth">{text("Authentication", "认证")}</Label>
                <SimpleSelect label={text("Authentication", "认证")}
                  id="mcp-auth"
                  className="w-full max-w-none"
                  value={state.authKind}
                  onValueChange={(value) => setState({ ...state, authKind: value })}
                  options={[
                    { value: "none" as EditTarget["authKind"], label: text("none", "无") },
                    { value: "bearer" as EditTarget["authKind"], label: text("bearer token (static)", "Bearer token（静态）") },
                    { value: "oauth" as EditTarget["authKind"], label: text("OAuth 2.1 (browser flow)", "OAuth 2.1（浏览器流程）") },
                  ]}
                />
              </div>

              {state.authKind === "bearer" && (
                <div className="flex flex-col gap-1.5">
                  <Label htmlFor="mcp-bearer">{text("Bearer token", "Bearer 令牌")}</Label>
                  <SecretInput
                    id="mcp-bearer"
                    value={state.bearerToken}
                    onChange={(e) => setState({ ...state, bearerToken: e.target.value })}
                    placeholder={
                      state.hasStoredBearerToken && !movesHost
                        ? text("stored — leave blank to keep", "已保存 — 留空则保持不变")
                        : text("paste token", "粘贴 token")
                    }
                  />
                </div>
              )}

              {state.authKind === "oauth" && (
                <div className="grid grid-cols-2 gap-3 max-[640px]:grid-cols-1">
                  <div className="flex flex-col gap-1.5">
                    <Label htmlFor="mcp-oa-name">{text("Client name", "客户端名称")}</Label>
                    <Input
                      id="mcp-oa-name"
                      value={state.oauthClientName}
                      onChange={(e) =>
                        setState({ ...state, oauthClientName: e.target.value })}
                      className="font-mono"
                    />
                  </div>
                  <div className="flex flex-col gap-1.5">
                    <Label htmlFor="mcp-oa-scope">{text("Scope (optional)", "Scope（可选）")}</Label>
                    <Input
                      id="mcp-oa-scope"
                      value={state.oauthScope}
                      onChange={(e) => setState({ ...state, oauthScope: e.target.value })}
                      // one language: an example to type
                      placeholder="read write"
                      className="font-mono"
                    />
                  </div>
                  <div className="flex flex-col gap-1.5">
                    <Label htmlFor="mcp-oa-cid">{text("Client ID (optional)", "Client ID（可选）")}</Label>
                    <Input
                      id="mcp-oa-cid"
                      value={state.oauthClientId}
                      onChange={(e) =>
                        setState({ ...state, oauthClientId: e.target.value })}
                      placeholder={text("leave blank for dynamic registration", "留空则使用动态注册")}
                      className="font-mono"
                    />
                  </div>
                  <div className="flex flex-col gap-1.5">
                    <Label htmlFor="mcp-oa-csec">{text("Client secret (optional)", "Client secret（可选）")}</Label>
                    <SecretInput
                      id="mcp-oa-csec"
                      value={state.oauthClientSecret}
                      onChange={(e) =>
                        setState({ ...state, oauthClientSecret: e.target.value })}
                      placeholder={
                        state.hasStoredClientSecret
                          ? text("stored — leave blank to keep", "已保存 — 留空则保持不变")
                          : ""
                      }
                    />
                  </div>
                  <div className="flex flex-col gap-1.5">
                    <Label htmlFor="mcp-oa-port">{text("Redirect port (0 = auto)", "重定向端口（0 = 自动）")}</Label>
                    <Input
                      id="mcp-oa-port"
                      type="number"
                      min={0}
                      max={65535}
                      value={state.oauthRedirectPort}
                      onChange={(e) =>
                        setState({ ...state, oauthRedirectPort: Number(e.target.value) || 0 })}
                      className="font-mono"
                    />
                  </div>
                  {state.oauthClientId.trim() && (
                    <div className="text-fs-xs text-text-muted sm:col-span-2">
                      {state.oauthRedirectPort
                        ? <>{text("Redirect address to register with the client: ", "需要在客户端登记的重定向地址：")}<code className="break-all">{`http://${redirectHost}:${state.oauthRedirectPort}/callback`}</code></>
                        : text("Set a redirect port: the maker of the client has to know the redirect address before the first sign-in.", "请填写重定向端口：客户端的服务商需要在首次登录前知道重定向地址。")}
                    </div>
                  )}
                </div>
              )}
            </>
          )}

          <div className="flex flex-col gap-1.5">
            <Label htmlFor="mcp-tool-timeout">{text("Tool call timeout (s)", "工具调用超时（秒）")}</Label>
            <Input
              id="mcp-tool-timeout" type="number"
              value={state.toolTimeout}
              min={1}
              placeholder={String(Math.max(DEFAULT_CALL_SECONDS, state.timeout_seconds))}
              onChange={(e) => setState({ ...state, toolTimeout: e.target.value })}
            />
            <div className="text-fs-xs text-text-muted">
              {text(
                "How long a running call may go without a sign of the server. Leave empty for the default.",
                "运行中的调用最长可以多久没有服务器的任何动静。留空则使用默认值。",
              )}
            </div>
          </div>

          <div className="flex items-end gap-4">
            <div className="flex flex-1 flex-col gap-1.5">
              <Label htmlFor="mcp-timeout">{text("Start timeout (s)", "启动超时（秒）")}</Label>
              <Input
                id="mcp-timeout" type="number"
                value={state.timeout_seconds}
                min={1} max={300}
                onChange={(e) =>
                  setState({ ...state, timeout_seconds: Number(e.target.value) || 30 })}
              />
            </div>
            <div className="flex h-(--ui-button-h) items-center gap-2">
              <Switch
                id="mcp-enabled"
                checked={state.enabled}
                onCheckedChange={(c) => setState({ ...state, enabled: c })}
              />
              <Label htmlFor="mcp-enabled" className="cursor-pointer">{text("Enabled", "已启用")}</Label>
            </div>
          </div>

          <div className="flex items-start gap-3 rounded-md border border-border bg-bg-secondary p-3">
            <Switch
              id="mcp-always-load"
              checked={state.alwaysLoad}
              onCheckedChange={(c) => setState({ ...state, alwaysLoad: c })}
            />
            <div className="flex-1">
              <Label htmlFor="mcp-always-load" className="cursor-pointer">
                {text("Always load tool schemas (skip deferred-loading)", "始终加载工具 schema（跳过延迟加载）")}
              </Label>
              <div className="mt-0.5 text-fs-xs text-text-muted">
                {text(
                  "Off (default): tools appear by name in a system-prompt catalog; the model loads schemas on demand via",
                  "关闭（默认）：工具只以名称出现在系统提示词目录中；模型按需通过",
                )}
                <code className="mx-1">tool_search</code>
                {text(
                  "to save tokens when this server has many tools. On: every tool sends its full JSON Schema with each LLM request, and the server's own instructions stand in the system prompt; use this for small focused servers (3-5 tools) the model uses every turn.",
                  "加载 schema，以便在工具较多时节省 token。开启后，每次大模型请求都会发送所有工具的完整 JSON Schema，服务器自己的使用说明也会写入系统提示词；适合模型每轮都会使用的小型服务器（3-5 个工具）。",
                )}
              </div>
            </div>
          </div>

          {state.transport === "local" && (
            <div className="flex items-start gap-3 rounded-md border border-border bg-bg-secondary p-3">
              <Switch
                id="mcp-keep-running"
                checked={state.keepRunning}
                onCheckedChange={(c) => setState({ ...state, keepRunning: c })}
              />
              <div className="flex-1">
                <Label htmlFor="mcp-keep-running" className="cursor-pointer">
                  {text("Keep running", "始终运行")}
                </Label>
                <div className="mt-0.5 text-fs-xs text-text-muted">
                  {text(
                    "Off (default): the server starts at the first call of one of its tools and stops when nothing used it for the time below; its tools stay available. On: it starts with OpenProgram and is not stopped. Use this for a server that holds state between calls, such as an open browser.",
                    "关闭（默认）：首次调用它的工具时启动服务器，在下面设定的时间内没有使用就停止，工具始终可用。开启：随 OpenProgram 启动，空闲时也不停止；适合在调用之间保存状态的服务器，例如保持打开的浏览器。",
                  )}
                </div>
                {!state.keepRunning && (
                  <div className="mt-2 flex flex-col gap-1.5">
                    <Label htmlFor="mcp-idle-minutes">{text("Stop after (minutes without use)", "没有使用多久后停止（分钟）")}</Label>
                    <Input
                      id="mcp-idle-minutes" type="number" min={1} className="max-w-[140px]"
                      value={state.idleMinutes || ""}
                      placeholder={String(DEFAULT_IDLE_MINUTES)}
                      onChange={(e) => setState({ ...state, idleMinutes: e.target.value })}
                    />
                  </div>
                )}
              </div>
            </div>
          )}
        </div>

        {err && (
          <div role="alert" className="rounded-md border border-accent-red p-2 text-fs-xs text-accent-red">
            {err}
          </div>
        )}
        {waitingFor?.sign_in_url && (
          <div role="status" className="flex items-start gap-3 rounded-md border border-border bg-bg-secondary p-2 text-fs-xs">
            <div className="min-w-0 flex-1">
              <div className="mb-1">{text("Sign in to finish connecting the server.", "登录后即可完成连接。")}</div>
              <SignInWaiting name={waitingFor.name} url={waitingFor.sign_in_url} />
            </div>
          </div>
        )}
        {note && (
          <div role="status" className="rounded-md border border-accent-green p-2 text-fs-xs text-accent-green">
            {note}
          </div>
        )}

        <DialogFooter>
          <Button variant="elevated" className="sm:mr-auto" onClick={() => void testRun()} disabled={saving}>
            {busy === "test" ? text("Testing...", "测试中...") : text("Test", "测试")}
          </Button>
          <Button variant="elevated" onClick={() => { if (waitingFor) void cancelSignIn(waitingFor.name); else onClose(); }} disabled={saving && !waitingFor}>
            {t("sidebar.cancel")}
          </Button>
          <Button onClick={() => void save()} disabled={saving}>
            {busy === "save" ? text("Saving...", "保存中...") : isAdd ? text("Add", "添加") : text("Save", "保存")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
