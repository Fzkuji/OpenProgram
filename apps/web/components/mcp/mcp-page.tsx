"use client";

/**
 * /mcp — MCP server management page.
 *
 * Outer chrome (64px header with title + tab pill + action buttons,
 * the split body grid, the empty state) comes from
 * components/ui/manage-page, shared verbatim with /skills and
 * /plugins so the three management pages read as one system.
 * What stays local to this module is the master-detail server rail:
 * connection-state dot, tool count, and the right-hand DetailView.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { useTranslation } from "@/lib/i18n";
import { PlugZapIcon, PlusIcon, SearchIcon } from "@/components/animated-icons";
import { SearchInput } from "@/components/ui/search-input";
import { ManageEmptyState, ManagePageHeader, ManageRow, ManageSubnav, managePageStyles as shared } from "@/components/ui/manage-page";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { jsonFetch, type HttpError } from "@/lib/net/fetch-client";
import { useChanged } from "@/lib/net/ws/changes";
import { isAbort, keep, lastKept, readKept, readUntilAnswered } from "@/lib/abilities/kept-read";

import { BuiltinServers } from "./builtin-servers";
import { CatalogPanel } from "./mcp-catalog-panel";
import {
  DetailView,
  stateBadge,
  type BusyAction,
  type ServerDetail,
  type ServerStatus,
} from "./mcp-detail-view";
import { EditDialog, type EditTarget } from "./mcp-edit-dialog";
import { confirmAction } from "@/components/ui/confirm-dialog";
import { reasonText } from "./mcp-words";
import { MCP_SERVERS_KEY, mcpDetailKey, readMcpDetail, readMcpServers } from "./mcp-reads";

export function McpPage({
  embedded,
  query,
  reloadNonce,
}: {
  embedded?: boolean;
  query?: string;
  reloadNonce?: number;
} = {}) {
  const { t, text } = useTranslation();
  // The kept list draws at once; the page reads it again behind it.
  const [servers, setServers] = useState<ServerStatus[]>(() => lastKept<ServerStatus[]>(MCP_SERVERS_KEY) ?? []);
  const [ready, setReady] = useState(() => lastKept(MCP_SERVERS_KEY) !== undefined);
  const [actionErr, setActionErr] = useState<string | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [detail, setDetail] = useState<ServerDetail | null>(null);
  const [editing, setEditing] = useState<EditTarget | null>(null);
  const [busy, setBusy] = useState<BusyAction>(null);
  type McpTab = "installed" | "discover";
  const [tab, setTab] = useState<McpTab>("installed");
  const [filter, setFilter] = useState("");
  const filterValue = query !== undefined ? query : filter;

  // ``reload`` only refreshes the server list; it never touches
  // ``selected``. Selection bookkeeping lives in a separate effect
  // below so a transient empty list (e.g. ``restart_server`` briefly
  // empties ``_clients`` between stop and respawn) can't reset the
  // user's selection — the dialog just waits a beat and then snaps back
  // when the server reappears. A failed read keeps the list on screen and
  // is tried again quietly.
  const reload = useCallback(async (signal?: AbortSignal) => {
    try {
      const list = await readUntilAnswered(MCP_SERVERS_KEY, readMcpServers, signal);
      if (signal?.aborted) return;
      setServers(list);
      setReady(true);
    } catch (e) {
      if (!isAbort(e)) console.warn("[mcp] server list read failed", e);
    }
  }, []);
  // A local change (an action's reply) is kept too, for the next visit.
  useEffect(() => { if (ready) keep(MCP_SERVERS_KEY, servers); }, [ready, servers]);

  useEffect(() => {
    if (!reloadNonce) return;
    void reload(lifetime.current?.signal);
  }, [reloadNonce, reload]);

  // ``busy`` shadowed in a ref so the reload effect doesn't re-mount
  // when an action starts. The previous version listed ``busy`` in
  // useEffect's deps — every busy-state flip restarted the effect,
  // which fired an immediate ``void reload()`` and slammed straight
  // into the backend's stop→respawn window, blanking the server list.
  const busyRef = useRef(busy);
  busyRef.current = busy;

  // One AbortController for the page's lifetime; aborting it on cleanup
  // cancels the initial reload and any change-driven one, so we don't
  // ``setServers`` on an unmounted component.
  const lifetime = useRef<AbortController | null>(null);
  useEffect(() => {
    const ac = new AbortController();
    lifetime.current = ac;
    void reload(ac.signal);
    return () => {
      ac.abort();
      lifetime.current = null;
    };
  }, [reload]);

  // An action that connects a server lasts until the user has signed in: the
  // page to do it on is shown meanwhile. Only such servers are taken over.
  async function showSignIns(signal: AbortSignal) {
    const list = await readMcpServers().catch(() => []);
    if (!signal.aborted) list.filter((server) => server.sign_in_url).forEach(upsertServer);
  }

  // The Worker says when a server connects, drops, fails or is added or
  // removed. A change during an action waits for it to end: the action
  // upserts its own result, and a list read inside a restart's stop→spawn
  // window would come back empty.
  const changedWhileBusy = useRef(false);
  useChanged("mcp", () => {
    const signal = lifetime.current?.signal;
    if (!signal) return;
    if (busyRef.current !== null) { changedWhileBusy.current = true; return showSignIns(signal); }
    return reload(signal);
  });
  useEffect(() => {
    if (busy !== null || !changedWhileBusy.current) return;
    changedWhileBusy.current = false;
    const signal = lifetime.current?.signal;
    if (signal) void reload(signal);
  }, [busy, reload]);

  // A server's detail: the kept one at once, then read again; a failed
  // read keeps what is shown and is tried again quietly.
  const fetchDetail = useCallback(
    async (name: string, signal?: AbortSignal) => {
      try {
        const json = await readUntilAnswered(mcpDetailKey(name), () => readMcpDetail(name), signal);
        if (signal?.aborted) return;
        setDetail(json);
        setActionErr(null);
      } catch (e) {
        if (!isAbort(e)) console.warn(`[mcp] server detail read failed: ${name}`, e);
      }
    },
    [],
  );

  // After an action: one read, its failure only warns (the action's own
  // reply is already on screen).
  async function refreshDetail(name: string) {
    try {
      setDetail(await readKept(mcpDetailKey(name), () => readMcpDetail(name)));
    } catch (e) {
      console.warn(`[mcp] server detail read failed: ${name}`, e);
    }
  }

  useEffect(() => {
    if (!selected) return;
    const ac = new AbortController();
    setDetail(lastKept<ServerDetail>(mcpDetailKey(selected)) ?? null);
    void fetchDetail(selected, ac.signal);
    return () => ac.abort();
  }, [selected, fetchDetail]);

  async function runAction(action: Exclude<BusyAction, null>, fn: () => Promise<void>) {
    cancelledAction.current = false;
    setBusy(action);
    setActionErr(null);
    try {
      await fn();
    } catch (e) {
      if (cancelledAction.current) return;
      // A restart that failed answers with a code, not a sentence.
      setActionErr((e as Partial<HttpError> | null)?.code === "mcp_runtime_restart_failed"
        ? text("The server could not be restarted.", "这个服务无法重启。")
        : reasonText(text, e instanceof Error ? e.message : String(e)));
    } finally {
      setBusy(null);
    }
  }

  // Merge a server's fresh status (returned from a POST/PATCH) into
  // local state without nuking the list — restart_server() empties
  // ``_clients`` briefly between stop and respawn, so a blanket
  // ``await reload()`` here would replace the whole list with [] for
  // a beat, dropping the selection.
  function upsertServer(s: ServerStatus) {
    setServers((prev) => {
      const i = prev.findIndex((p) => p.name === s.name);
      if (i < 0) return [...prev, s];
      const next = prev.slice();
      next[i] = s;
      return next;
    });
  }

  async function doRestart(name: string) {
    await runAction("restart", async () => {
      const server = await jsonFetch<ServerStatus>(`/api/mcp/servers/${encodeURIComponent(name)}/restart`,
        { method: "POST" });
      upsertServer(server);
      await refreshDetail(name);
    });
  }
  async function doEnable(name: string) {
    await runAction("enable", async () => {
      const server = await jsonFetch<ServerStatus>(`/api/mcp/servers/${encodeURIComponent(name)}/enable`,
        { method: "POST" });
      upsertServer(server);
      await refreshDetail(name);
    });
  }
  async function doDisable(name: string) {
    await runAction("disable", async () => {
      const server = await jsonFetch<ServerStatus>(`/api/mcp/servers/${encodeURIComponent(name)}/disable`,
        { method: "POST" });
      upsertServer(server);
      await refreshDetail(name);
    });
  }
  // The action that waits for this connection answers a conflict, which is
  // what was asked for.
  const cancelledAction = useRef(false);
  async function doCancel(name: string) {
    cancelledAction.current = busyRef.current !== null;
    try {
      await jsonFetch(`/api/mcp/servers/${encodeURIComponent(name)}/auth/cancel`, { method: "POST" });
    } catch (e) {
      setActionErr(e instanceof Error ? e.message : String(e));
    }
    await reload(lifetime.current?.signal);
  }
  async function doDelete(name: string) {
    if (!(await confirmAction({
      title: text(`Remove MCP server "${name}"?`, `移除 MCP 服务器“${name}”？`),
      description: text("Its configuration and sign-in will be deleted.", "它的配置和登录信息会被删除。"),
      confirmLabel: text("Remove", "移除"),
      destructive: true,
    }))) return;
    await runAction("delete", async () => {
      await jsonFetch(`/api/mcp/servers/${encodeURIComponent(name)}`, { method: "DELETE" });
      setServers((prev) => prev.filter((p) => p.name !== name));
      if (selected === name) setSelected(null);
    });
  }

  function openEdit(s: ServerStatus) {
    setEditing({
      mode: "edit", name: s.name,
      transport: (s.type as EditTarget["transport"]) || "local",
      command: (s.command || []).join(" "),
      // Secret-bearing maps start empty: the API returns masks, not
      // values, and posting a mask back would store the mask. An
      // untouched field is omitted from the PATCH, which the backend
      // reads as "preserve". The stored names are passed separately so
      // the dialog can list what is already set.
      env: "",
      storedEnvNames: Object.keys(s.env || {}),
      url: s.url || "",
      headers: "",
      storedHeaderNames: Object.keys(s.headers || {}),
      authKind: s.auth?.kind || "none",
      bearerToken: "",
      hasStoredBearerToken: !!s.auth?.has_token,
      oauthClientName: s.auth?.client_name || "OpenProgram",
      oauthScope: s.auth?.scope || "",
      oauthClientId: s.auth?.client_id || "",
      oauthClientSecret: "",
      hasStoredClientSecret: !!s.auth?.has_client_secret,
      oauthRedirectPort: s.auth?.redirect_port || 0,
      oauthRedirectHost: s.auth?.redirect_address ? new URL(s.auth.redirect_address).hostname : undefined,
      enabled: s.enabled,
      timeout_seconds: s.timeout_seconds,
      toolTimeout: s.tool_timeout_seconds == null ? "" : String(s.tool_timeout_seconds),
      alwaysLoad: !!s.always_load,
      keepRunning: !!s.keep_running,
      idleMinutes: s.idle_minutes == null ? "" : String(s.idle_minutes),
      projects: s.projects ?? [],
      cwd: s.cwd ?? "",
    });
  }
  function openAdd() {
    setEditing({
      mode: "add", name: "",
      transport: "local",
      command: "npx -y @modelcontextprotocol/server-...",
      env: "",
      storedEnvNames: [],
      url: "",
      headers: "",
      storedHeaderNames: [],
      authKind: "none",
      bearerToken: "",
      hasStoredBearerToken: false,
      oauthClientName: "OpenProgram",
      oauthScope: "",
      oauthClientId: "",
      oauthClientSecret: "",
      hasStoredClientSecret: false,
      oauthRedirectPort: 0,
      enabled: true,
      timeout_seconds: 30,
      toolTimeout: "",
      // Default deferred — matches claude-code's policy that all MCP
      // tools go through ToolSearch unless explicitly opted in. Users
      // flip this on for a small focused server whose tools the model
      // uses every turn (e.g. drawio) so its 3-5 schemas are immediate.
      alwaysLoad: false,
      keepRunning: false,
      idleMinutes: "",
    });
  }

  const selectedServer = servers.find((s) => s.name === selected) || null;
  const readyCount = servers.filter((server) => server.ready || server.standby).length;
  const issueCount = servers.filter((server) => server.enabled && !!server.error && server.error !== "disabled").length;
  const stateLabelFor = (label: string) => text(label, {
    ready: "就绪",
    standby: "使用时启动",
    disabled: "已禁用",
    error: "错误",
    starting: "启动中",
  }[label] || label);
  const selectedState = selectedServer ? stateBadge(selectedServer) : null;
  const isBusy = busy !== null;

  const shownServers = useMemo(() => {
    const q = filterValue.trim().toLowerCase();
    if (!q) return servers;
    return servers.filter((s) => {
      if (s.name.toLowerCase().includes(q)) return true;
      if ((s.url || "").toLowerCase().includes(q)) return true;
      if ((s.command || []).join(" ").toLowerCase().includes(q)) return true;
      if ((s.error || "").toLowerCase().includes(q)) return true;
      if ((s.tools || []).some((tool) => tool.toLowerCase().includes(q))) return true;
      return false;
    });
  }, [servers, filterValue]);

  const bodyAndDialogs = (
    <>
        <ManageSubnav
          tabs={[
            { id: "installed", label: text("Installed", "已安装"), count: ready ? servers.length : undefined },
            { id: "discover", label: text("Discover", "发现") },
          ]}
          activeTab={tab}
          onTabChange={(id) => setTab(id as McpTab)}
          summary={ready ? text(
            `${readyCount} available · ${issueCount} ${issueCount === 1 ? "issue" : "issues"}`,
            `可用 ${readyCount} 个 · ${issueCount} 个问题`,
          ) : undefined}
          action={{
            label: text("Add MCP server", "添加 MCP 服务器"),
            onClick: openAdd,
            icon: PlusIcon,
            primary: true,
          }}
          ariaLabel={text("MCP sections", "MCP 分区")}
          panelId="mcp-panel"
        />
        <div
          id="mcp-panel"
          role="tabpanel"
          aria-labelledby={`mcp-panel-tab-${tab}`}
          className={shared.panel}
        >
        {actionErr && <div className={shared.errorBar} role="alert">{actionErr}</div>}
        {tab === "discover" && (
          <div className={shared.body}>
            <CatalogPanel
              existingNames={new Set(servers.map((server) => server.name))}
              servers={servers}
              onChanged={() => reload(lifetime.current?.signal)}
              onOpen={setSelected}
              query={filterValue}
              onInstalled={async (name) => {
                await reload(lifetime.current?.signal);
                setSelected(name);
              }}
            />
          </div>
        )}
        {tab === "installed" && (
        <div className={shared.body}>
            {query === undefined && (
            <div className="mb-3">
              <SearchInput
                value={filter}
                onChange={setFilter}
                placeholder={text("Search servers...", "搜索服务器...")}
              />
            </div>
            )}
            <BuiltinServers filter={filterValue} />
            <div className="space-y-1">
            {/* Nothing until the first list arrives: an empty state then would be untrue. */}
            {!ready ? null : shownServers.length === 0 ? (
              filterValue.trim()
                ? <ManageEmptyState compact icon={<SearchIcon size={20} />} title={text("No matching MCP servers", "没有匹配的 MCP 服务器")} description={text("Try a different search.", "换个关键词试试。")} />
                : <ManageEmptyState
                    compact
                    icon={<PlugZapIcon size={20} />}
                    title={text("No external MCP servers yet", "还没有外部 MCP 服务器")}
                    description={text("Connect a service or install a server in Discover, or add one yourself, to make its tools available.", "在“发现”中连接服务或安装服务器，或者自行添加，即可使用其工具。")}
                  />
            ) : (
              shownServers.map((s) => {
                const state = stateBadge(s);
                const stateLabel = stateLabelFor(state.label);
                const description = s.type === "local" ? (s.command || []).join(" ") : s.url;
                return (
                  <ManageRow
                    key={s.name}
                    icon={<PlugZapIcon size={16} />}
                    name={s.name}
                    description={description || s.error || text("No endpoint details", "没有端点信息")}
                    meta={<>
                      <Badge variant="outline">{s.type}</Badge>
                      <Badge variant={state.variant} dot>{stateLabel}</Badge>
                    </>}
                    count={text(`${s.tool_count} ${s.tool_count === 1 ? "tool" : "tools"}`, `${s.tool_count} 个工具`)}
                    onClick={() => setSelected(s.name)}
                    actions={<Switch
                      checked={s.enabled}
                      disabled={busy !== null}
                      onCheckedChange={(enabled) => { void (enabled ? doEnable(s.name) : doDisable(s.name)); }}
                      aria-label={s.enabled ? text(`Disable ${s.name}`, `禁用 ${s.name}`) : text(`Enable ${s.name}`, `启用 ${s.name}`)}
                    />}
                  />
                );
              })
            )}
            </div>
        </div>
        )}
        </div>

      <Dialog open={selectedServer !== null} onOpenChange={(open) => { if (!open) setSelected(null); }}>
        <DialogContent className="flex max-h-[86vh] flex-col overflow-hidden sm:max-w-[920px]" aria-describedby={undefined}>
          <DialogHeader className="pr-9">
            <DialogTitle className="flex flex-wrap items-center gap-2.5 text-text-bright">
              <PlugZapIcon size={20} className="shrink-0 text-text-secondary" aria-hidden />
              <span className="min-w-0 truncate">
                {selectedServer?.name || text("MCP server details", "MCP 服务器详情")}
              </span>
              {selectedState && (
                <Badge variant={selectedState.variant} dot>
                  {stateLabelFor(selectedState.label)}
                </Badge>
              )}
            </DialogTitle>
          </DialogHeader>
          <div className="min-h-0 flex-1 overflow-y-auto px-0.5 pr-1">
            {selectedServer && <DetailView
              server={selectedServer}
              detail={detail}
              onChanged={(server) => { upsertServer(server); void refreshDetail(server.name); }}
              onCancel={() => void doCancel(selectedServer.name)}
            />}
          </div>
          {selectedServer && (
            <DialogFooter className="grid grid-cols-2 gap-2 sm:flex sm:flex-row sm:flex-wrap sm:justify-end">
              <Button
                variant="destructive"
                className="sm:mr-auto"
                onClick={() => void doDelete(selectedServer.name)}
                disabled={isBusy}
              >
                {busy === "delete" ? text("Deleting...", "删除中...") : t("sidebar.delete")}
              </Button>
              {selectedServer.enabled ? (
                <Button variant="elevated" onClick={() => void doDisable(selectedServer.name)} disabled={isBusy}>
                  {busy === "disable" ? text("Disabling...", "禁用中...") : text("Disable", "禁用")}
                </Button>
              ) : (
                <Button variant="elevated" onClick={() => void doEnable(selectedServer.name)} disabled={isBusy}>
                  {busy === "enable" ? text("Enabling...", "启用中...") : text("Enable", "启用")}
                </Button>
              )}
              <Button
                variant="elevated"
                onClick={() => void doRestart(selectedServer.name)}
                disabled={isBusy || !selectedServer.enabled}
              >
                {busy === "restart" ? text("Restarting...", "重启中...") : text("Restart", "重启")}
              </Button>
              <Button
                variant="elevated"
                onClick={() => setSelected(null)}
                disabled={isBusy}
              >
                {text("Close", "关闭")}
              </Button>
              <Button
                variant="default"
                className="col-span-2 sm:col-span-1"
                onClick={() => { const target = selectedServer; setSelected(null); openEdit(target); }}
                disabled={isBusy}
              >
                {text("Edit", "编辑")}
              </Button>
            </DialogFooter>
          )}
        </DialogContent>
      </Dialog>

      {editing !== null && (
        <EditDialog
          target={editing}
          servers={servers}
          onClose={() => setEditing(null)}
          onSaved={async (newName) => {
            setEditing(null);
            await reload(lifetime.current?.signal);
            if (newName) setSelected(newName);
          }}
        />
      )}

    </>
  );

  if (embedded) return bodyAndDialogs;

  return (
    <div className="main">
      <div className={shared.view}>
        <ManagePageHeader
          title={t("nav.mcp")}
          actions={[
            { label: t("sidebar.refresh"), onClick: () => { void reload(lifetime.current?.signal); } },
          ]}
        />
        {bodyAndDialogs}
      </div>
    </div>
  );
}
