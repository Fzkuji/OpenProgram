/**
 * MCP server detail view — the right pane of /mcp.
 *
 * Hosts the read-only details, the action buttons (restart / enable /
 * disable / delete / re-auth), the catalog-update widget, the tool
 * list, and the formatting helpers (``ConfigChip``, ``ToolRow``,
 * ``SignInAgainButton``, ``Sep``). Pulled out of mcp-page.tsx so the page
 * file is a clean shell + state + list, ~250 lines instead of ~1300.
 *
 * Types (``ServerStatus``, ``ServerDetail``, ``BusyAction``) and the
 * ``stateBadge`` helper live here too so the page imports them back —
 * single source of truth, no circular import.
 */
"use client";

import { useEffect, useState } from "react";
import { ChevronRight } from "lucide-react";
import { Button } from "@/components/ui/button";

import { Badge, type BadgeVariant } from "@/components/ui/badge";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { cn } from "@/lib/utils";
import { useTranslation } from "@/lib/i18n";

import { confirmAction } from "@/components/ui/confirm-dialog";
import { showToast } from "@/lib/format-utils/toast";
import { errorDetailText } from "@/lib/net/error-text";
import { concernsClient, isConnecting, reasonText } from "./mcp-words";
import { SignInWaiting } from "./sign-in-waiting";

/**
 * A stored `env` / `header` value as the API returns it: presence and
 * shape, never the value. The backend masks every value rather than
 * only the key-shaped names, because an MCP server's env is free-form
 * and any entry can hold a credential.
 */
export interface SecretPreview {
  has_value: boolean;
  masked: string;
}
/** `{NAME: preview}` — names are visible, values never are. */
export type SecretMap = Record<string, SecretPreview>;

export interface ServerAuthInfo {
  kind: "none" | "bearer" | "oauth";
  authenticated: boolean;
  // bearer — presence + mask only, no stored token
  has_token?: boolean;
  masked_token?: string;
  // oauth — client_id is not a secret; the secret is presence + mask
  client_name?: string;
  client_id?: string;
  scope?: string;
  redirect_port?: number;
  /** Registered with a client of the user's own; there while the port is fixed. */
  redirect_address?: string;
  has_client_secret?: boolean;
  masked_client_secret?: string;
}
export interface ServerStatus {
  name: string;
  type: string;               // "local" | "http" | "sse"
  enabled: boolean;
  timeout_seconds: number;
  /** What is configured; null is the default. */
  tool_timeout_seconds?: number | null;
  /** The limit in force: how long a call may stay silent. */
  call_limit_seconds?: number;
  always_load: boolean;        // ship full schemas on turn 1 (vs defer via tool_search)
  /** The projects whose conversations may use it; empty for every conversation. */
  projects?: { id: string; name: string; path: string }[];
  /** The folder a local server starts in; "" is OpenProgram's own. */
  cwd?: string;
  /** Started with OpenProgram and never stopped when idle (a local server). */
  keep_running?: boolean;
  /** What is configured; null is the default. */
  idle_minutes?: number | null;
  /** The time in force: unused this long, a local server is stopped. */
  idle_limit_minutes?: number;
  ready: boolean;
  /** Not running; its tools are listed and the first call starts it. */
  standby?: boolean;
  error: string | null;
  /** What is known of the error's cause: "HTTP 503 Service Unavailable (https://…)". */
  error_detail?: string | null;
  error_kind?: null | "transient" | "needs_reauth" | "fatal";
  tool_count: number;
  tools: string[];
  // catalog provenance — present iff the server was installed from /mcp catalog
  source_catalog_url?: string | null;
  source_entry_hash?: string | null;
  // local
  command?: string[];
  env?: SecretMap;
  // remote
  url?: string;
  headers?: SecretMap;
  auth?: ServerAuthInfo;
  /** The page the user signs in on, while a sign-in waits for them. */
  sign_in_url?: string;
}
export interface ToolSchema {
  name: string;
  title?: string | null;
  description: string;
  input_schema: unknown;
}
export interface ServerDetail extends ServerStatus {
  tool_schemas?: ToolSchema[];
}

export type BusyAction = null | "enable" | "disable" | "restart" | "delete";

export function stateBadge(s: ServerStatus): { label: "ready" | "standby" | "disabled" | "error" | "starting"; variant: BadgeVariant } {
  if (s.ready) return { label: "ready", variant: "success" };
  if (s.standby) return { label: "standby", variant: "muted" };
  if (s.error === "disabled") return { label: "disabled", variant: "muted" };
  if (s.error) return { label: "error", variant: "destructive" };
  return { label: "starting", variant: "warning" };
}

export function DetailView({
  server, detail, onChanged, onCancel,
}: {
  server: ServerStatus;
  detail: ServerDetail | null;
  /** An action here gave the server this status. */
  onChanged: (server: ServerStatus) => void;
  /** Stop waiting for the connection. */
  onCancel?: () => void;
}) {
  const { text } = useTranslation();
  // Background-check whether the catalog has a newer version of this
  // server. Only runs when the server was actually installed from a
  // catalog — hand-added servers have no source URL so nothing to diff.
  const [updateAvailable, setUpdateAvailable] = useState<boolean | null>(null);
  const [updateBusy, setUpdateBusy] = useState(false);
  useEffect(() => {
    if (!server.source_catalog_url) { setUpdateAvailable(null); return; }
    const ac = new AbortController();
    (async () => {
      try {
        const r = await fetch(
          `/api/mcp/catalog/diff?url=${encodeURIComponent(server.source_catalog_url!)}`,
          { signal: ac.signal },
        );
        if (!r.ok) return;
        const d = await r.json() as { outdated?: Record<string, unknown> };
        if (ac.signal.aborted) return;
        setUpdateAvailable(server.name in (d.outdated || {}));
      } catch { /* ignore aborts / network blips */ }
    })();
    return () => ac.abort();
  }, [server.name, server.source_catalog_url, server.source_entry_hash]);

  async function applyUpdate() {
    if (!server.source_catalog_url || updateBusy) return;
    setUpdateBusy(true);
    try {
      const r = await fetch(
        `/api/mcp/servers/${encodeURIComponent(server.name)}/update_from_catalog`,
        { method: "POST" },
      );
      if (!r.ok) {
        const d = await r.json().catch(() => ({})) as { detail?: unknown };
        const why = errorDetailText(d.detail, `HTTP ${r.status}`);
        showToast(text(`Update failed: ${why}`, `更新失败：${why}`), { tone: "error" });
        return;
      }
      setUpdateAvailable(false);
      onChanged(await r.json() as ServerStatus);
    } finally {
      setUpdateBusy(false);
    }
  }
  return (
    <div className="flex w-full min-w-0 flex-col gap-4">
      {updateAvailable && (
        <div className="flex flex-col gap-2.5 rounded-md border border-accent-blue bg-bg-secondary p-3 sm:flex-row sm:items-center sm:gap-3">
          <div className="flex min-w-0 flex-1 flex-col gap-1">
            <span className="text-fs-2xs font-semibold text-accent-blue">
              ⬆ {text("Update available", "有可用更新")}
            </span>
            <span className="min-w-0 text-fs-2xs text-text-muted">
              {text("The catalog at ", "目录 ")}
              <code className="break-all">{server.source_catalog_url}</code>
              {text(" has a newer version of this server.", " 中有这个服务器的新版本。")}
            </span>
          </div>
          <Button
            className="shrink-0 self-start sm:self-center"
            onClick={() => void applyUpdate()}
            disabled={updateBusy}
          >
            {updateBusy ? text("Updating...", "更新中...") : text("Update", "更新")}
          </Button>
        </div>
      )}

      {isConnecting(server) && (
        <div className="flex items-start gap-3 rounded-md border border-border bg-bg-secondary p-3 text-fs-xs" role="status">
          <div className="min-w-0 flex-1">
            {server.sign_in_url ? (
              <>
                <div className="mb-1 text-fs-2xs font-semibold">{text("Waiting for your sign-in", "等待你登录")}</div>
                <SignInWaiting name={server.name} url={server.sign_in_url} />
              </>
            ) : text("Connecting...", "连接中...")}
          </div>
          {onCancel && (
            <Button variant="elevated" size="xs" onClick={onCancel}>{text("Cancel", "取消")}</Button>
          )}
        </div>
      )}

      {server.error && server.error !== "disabled" && (
        <div className="flex flex-col gap-2 rounded-md border border-accent-red p-3">
          <div className="flex items-center gap-2 text-fs-2xs font-semibold text-accent-red">
            {server.error_kind === "needs_reauth" && (concernsClient(server.error_detail)
              ? text("Another OAuth client is needed", "需要更换 OAuth 客户端") : text("Re-authentication required", "需要重新认证"))}
            {server.error_kind === "transient" && text("Reconnecting...", "正在重连...")}
            {server.error_kind === "fatal" && text("Connection failed", "连接失败")}
            {!server.error_kind && text("Error", "错误")}
          </div>
          <div className="break-words text-fs-2xs text-accent-red">
            {reasonText(text, server.error_detail || server.error)}
          </div>
          {concernsClient(server.error_detail) ? (
            <div className="text-fs-2xs text-text-secondary">{text("Enter the client under Edit.", "请在“编辑”中填写客户端。")}</div>
          ) : server.error_kind === "needs_reauth" && (
            <SignInAgainButton name={server.name} onDone={onChanged} />
          )}
        </div>
      )}

      {/* Config */}
      <div className="grid grid-cols-1 gap-x-4 gap-y-2 rounded-md border border-border bg-bg-secondary px-3 py-2.5 text-fs-2xs sm:grid-cols-2">
        <ConfigChip k={text("Transport", "传输")} v={server.type} />
        <ConfigChip k={text("Prefix", "前缀")} v={<code>{server.name}__</code>} />
        {server.type === "local" ? (
          <ConfigChip
            className="sm:col-span-2"
            k={text("Command", "命令")}
            v={<code className="break-all">{(server.command || []).join(" ")}</code>}
          />
        ) : (
          <>
            <ConfigChip
              className="sm:col-span-2"
              k="URL"
              v={<code className="break-all">{server.url}</code>}
            />
            <ConfigChip
              k={text("Auth", "认证")}
              v={
                server.auth ? (
                  <span>
                    {server.auth.kind}
                    {/* Stored credential shown as a mask so the user can
                        tell one is set — never as the value itself. */}
                    {server.auth.has_token && server.auth.masked_token && (
                      <span className="ml-1.5 text-text-muted">
                        {server.auth.masked_token}
                      </span>
                    )}
                    {server.auth.has_client_secret
                      && server.auth.masked_client_secret && (
                      <span className="ml-1.5 text-text-muted">
                        {server.auth.masked_client_secret}
                      </span>
                    )}
                    {server.auth.kind !== "none" && (
                      <span className={cn("ml-1.5", server.auth.authenticated ? "text-accent-green" : "text-accent-red")}>
                        {server.auth.authenticated ? "✓" : text("not authed", "未认证")}
                      </span>
                    )}
                  </span>
                ) : (
                  text("none", "无")
                )
              }
            />
          </>
        )}
        {server.projects?.length ? (
          <ConfigChip
            className="sm:col-span-2"
            k={text("Only in", "仅用于")}
            v={server.projects.map((project) => project.name || project.id).join(", ")}
          />
        ) : null}
        {server.cwd ? (
          <ConfigChip className="sm:col-span-2" k={text("Starts in", "启动文件夹")} v={<code className="break-all">{server.cwd}</code>} />
        ) : null}
        {server.type === "local" && (
          <ConfigChip
            k={text("Running", "运行方式")}
            v={server.keep_running ? text("always", "始终运行") : (
              <>
                {text("when used", "使用时运行")}
                {server.idle_limit_minutes !== undefined && (
                  <span className="ml-1.5 text-text-muted">
                    {text(`stops after ${server.idle_limit_minutes} min without use`, `${server.idle_limit_minutes} 分钟没有使用后停止`)}
                  </span>
                )}
              </>
            )}
          />
        )}
        {server.auth?.kind === "oauth" && server.ready && (
          <SignInAgainButton connected name={server.name} onDone={onChanged} />
        )}
        {server.auth?.client_id && (
          <ConfigChip className="sm:col-span-2" k={text("Client ID", "客户端 ID")} v={<code className="break-all">{server.auth.client_id}</code>} />
        )}
        {server.auth?.client_id && server.auth.redirect_address && (
          <ConfigChip className="sm:col-span-2" k={text("Redirect address", "重定向地址")} v={<code className="break-all">{server.auth.redirect_address}</code>} />
        )}
        <ConfigChip k={text("Start timeout", "启动超时")} v={`${server.timeout_seconds}s`} />
        {server.call_limit_seconds !== undefined && (
          <ConfigChip
            k={text("Tool call timeout", "工具调用超时")}
            v={<>
              {`${server.call_limit_seconds}s`}
              {server.tool_timeout_seconds == null && (
                <span className="ml-1.5 text-text-muted">{text("default", "默认")}</span>
              )}
            </>}
          />
        )}
        <ConfigChip
          k={text("Schemas", "Schema 加载")}
          v={server.always_load ? text("always loaded", "始终加载") : text("deferred (tool_search)", "延迟加载（tool_search）")}
        />
      </div>

      {Object.keys(server.env || {}).length > 0 && (
        <SecretMapPanel
          title={text("Environment", "环境变量")}
          entries={server.env || {}}
          separator="="
        />
      )}

      {Object.keys(server.headers || {}).length > 0 && (
        <SecretMapPanel
          title={text("Headers", "请求头")}
          entries={server.headers || {}}
          separator=": "
        />
      )}

      {/* Tools */}
      <div className="mt-1 flex flex-wrap items-center gap-2">
        <SectionLabel>{text("Tools", "工具")}</SectionLabel>
        <Badge variant="muted">{server.tool_count}</Badge>
        {!server.enabled && (
          <span className="text-fs-2xs text-text-muted">
            {text("(server disabled; enable to load tool list)", "（服务器已禁用；启用后加载工具列表）")}
          </span>
        )}
      </div>

      {!detail ? (
        <DelayedLoading rows={4} compact />
      ) : (detail.tool_schemas || []).length === 0 ? (
        <div className="text-fs-xs text-text-muted">
          {server.error === "disabled"
            ? text("Tool list will appear here after you enable the server.", "启用服务器后，工具列表会显示在这里。")
            : server.error
              ? text("Tool list unavailable. See error above.", "工具列表不可用。请查看上方错误。")
              : !server.ready && !server.standby
                ? text("Server starting. Tools will load shortly.", "服务器正在启动，工具稍后会加载。")
                : text("This server exposes no tools.", "这个服务器没有提供工具。")}
        </div>
      ) : (
        <div className="flex flex-col gap-1.5">
          {(detail.tool_schemas || []).map((t) => (
            <ToolRow key={t.name} server={server.name} tool={t} />
          ))}
        </div>
      )}
    </div>
  );
}

/** A new sign-in: the server does not accept the present one, or, `connected`, the user wants another account. */
function SignInAgainButton({ name, connected, onDone }: {
  name: string; connected?: boolean; onDone: (server: ServerStatus) => void;
}) {
  const { text } = useTranslation();
  const [busy, setBusy] = useState(false);
  async function go() {
    if (!(await confirmAction(connected ? {
      title: text(`Sign in to "${name}" again?`, `重新登录“${name}”？`),
      description: text(
        "The browser opens the sign-in page, where you can choose another account. If you cancel, the present sign-in is used again.",
        "浏览器会打开登录页面，可以在那里换一个账号。如果取消，会继续使用现在的登录。",
      ),
      confirmLabel: text("Sign in again", "重新登录"),
    } : {
      title: text(`Re-authenticate "${name}"?`, `重新认证“${name}”？`),
      description: text(
        "This wipes stored tokens and re-opens the browser to complete a fresh OAuth flow.",
        "这会清除已存 token，并重新打开浏览器完成新的 OAuth 流程。",
      ),
      confirmLabel: text("Re-authenticate", "重新认证"),
    }))) return;
    setBusy(true);
    try {
      const r = await fetch(`/api/mcp/servers/${encodeURIComponent(name)}/auth/reauth`,
        { method: "POST" });
      if (r.status === 409) return;  // cancelled, or changed meanwhile: the list shows the result
      if (!r.ok) {
        const d = await r.json().catch(() => ({})) as { detail?: unknown };
        const why = errorDetailText(d.detail, `HTTP ${r.status}`);
        showToast(text(`Re-auth failed: ${why}`, `重新认证失败：${why}`), { tone: "error" });
        return;
      }
      const status = await r.json() as ServerStatus & { sign_in_error?: string };
      if (status.sign_in_error) {
        const why = reasonText(text, status.sign_in_error);
        showToast(text(`The present sign-in stays in use: ${why}`, `继续使用现在的登录：${why}`), { tone: "error" });
      }
      onDone(status);
    } finally {
      setBusy(false);
    }
  }
  return (
    <Button
      className="self-start justify-self-start"
      {...(connected ? { variant: "elevated" as const, size: "xs" as const } : {})}
      onClick={() => void go()}
      disabled={busy}
    >
      {busy ? text("Opening browser...", "正在打开浏览器...")
        : connected ? text("Sign in again", "重新登录") : text("Re-authenticate", "重新认证")}
    </Button>
  );
}


/**
 * Renders an `env` / `headers` map. Names are shown in full; values
 * only ever as the mask the API returned — this view has no access to
 * the stored value and no control that would fetch one.
 */
function SecretMapPanel({
  title, entries, separator,
}: {
  title: string;
  entries: SecretMap;
  separator: string;
}) {
  const { text } = useTranslation();
  return (
    <div className="rounded-md border border-border bg-bg-secondary p-3 font-mono text-fs-2xs">
      <SectionLabel className="mb-1 block">{title}</SectionLabel>
      {Object.entries(entries).map(([k, v]) => (
        <div key={k} className="break-all">
          {k}{separator}
          <span className="text-text-muted">
            {v.has_value ? v.masked : text("(empty)", "（空）")}
          </span>
        </div>
      ))}
    </div>
  );
}

/** The small uppercase caption used for config keys and panel titles. */
function SectionLabel({ children, className }: { children: React.ReactNode; className?: string }) {
  return (
    <span className={cn("text-fs-2xs font-semibold uppercase tracking-wider text-text-muted", className)}>
      {children}
    </span>
  );
}

function ConfigChip({ k, v, className }: { k: string; v: React.ReactNode; className?: string }) {
  return (
    <span className={cn("inline-flex min-w-0 max-w-full flex-wrap items-center gap-1.5", className)}>
      <SectionLabel className="shrink-0">{k}</SectionLabel>
      <span className="min-w-0">{v}</span>
    </span>
  );
}

function formatInputSchema(schema: unknown): string | null {
  if (!schema || typeof schema !== "object") return null;
  const keys = Object.keys(schema as Record<string, unknown>);
  if (keys.length === 0) return null;
  try {
    return JSON.stringify(schema, null, 2);
  } catch {
    return null;
  }
}

function ToolRow({ server, tool }: { server: string; tool: ToolSchema }) {
  const { text } = useTranslation();
  const [expanded, setExpanded] = useState(false);
  const fullDescription = tool.description || tool.title || "—";
  const schemaText = formatInputSchema(tool.input_schema);
  return (
    <div className="overflow-hidden rounded-md border border-border bg-bg-secondary transition-colors">
      <button
        type="button"
        aria-expanded={expanded}
        onClick={() => setExpanded((v) => !v)}
        className="flex w-full cursor-pointer items-start gap-2 border-0 bg-transparent px-3 py-2 text-left transition-colors hover:bg-bg-hover"
      >
        <ChevronRight
          size={14}
          aria-hidden
          className={cn("mt-0.5 shrink-0 text-text-muted op-disclosure-chev", expanded && "rotate-90")}
        />
        <div className="min-w-0 flex-1">
          <div className={cn("text-fs-xs font-medium text-text-bright", !expanded && "truncate")}>
            {server}__{tool.name}
          </div>
          {!expanded && (
            <div className="mt-0.5 truncate text-fs-2xs text-text-muted">
              {fullDescription}
            </div>
          )}
        </div>
      </button>
      <MotionDrawer open={expanded}>
        <div className="space-y-2 border-t border-border px-3 py-2.5 text-fs-xs">
          <p className="whitespace-pre-wrap break-words text-text-secondary">
            {fullDescription}
          </p>
          <div>
            <SectionLabel className="mb-1 block">
              {text("Input schema", "输入参数 Schema")}
            </SectionLabel>
            {schemaText ? (
              <pre className="max-h-[240px] overflow-auto rounded-md border border-border bg-bg-input p-2.5 font-mono text-fs-2xs text-text-primary">
                {schemaText}
              </pre>
            ) : (
              <div className="text-fs-2xs text-text-muted">
                {text("No input parameters", "无输入参数")}
              </div>
            )}
          </div>
        </div>
      </MotionDrawer>
    </div>
  );
}
