/**
 * Services connected with one button, at the top of the Discover tab. The
 * list comes from the Worker (openprogram/extensions/mcp/connectors.py). A
 * service with a browser sign-in opens its maker's page and waits for it; one
 * that takes a token, or an OAuth client the user registers, asks for it here.
 */
"use client";

import { useRef, useState } from "react";
import {
  AudioLines, BriefcaseBusiness, Bug, CalendarDays, FolderOpen, GitPullRequest, ListTodo, Mail, MessagesSquare, Plug,
  SquareKanban, StickyNote, Table2, Zap,
  type LucideIcon,
} from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { ManageCatalogCard, managePageStyles as shared } from "@/components/ui/manage-page";
import { SecretInput } from "@/components/ui/secret-input";
import { useTranslation } from "@/lib/i18n";
import { jsonFetch } from "@/lib/net/fetch-client";
import type { ServerStatus } from "./mcp-detail-view";
import { concernsClient, isConnecting, reasonText } from "./mcp-words";
import { OwnClientDialog } from "./own-client-dialog";
import { SignInWaiting } from "./sign-in-waiting";

interface TwoLanguages { en: string; zh: string }

export interface Connector {
  name: string;
  title: string;
  icon: string;
  description: TwoLanguages;
  type: string;
  url: string;
  auth: { kind: string; client_name?: string; scope?: string; redirect_port?: number; redirect_host?: string };
  /** The OAuth client the user registers with the service's maker. */
  client?: {
    maker: string;
    page: string;
    secret: "required" | "optional" | "none";
    redirect_address: string;
    steps: TwoLanguages[];
  };
  /** Where the user makes the token, for a service without a browser sign-in. */
  token_page?: string;
  token_help?: TwoLanguages;
}

/** What the user gives for a service: a client of their own, or one entered for `client_of`. */
export type GivenClient = { client_id: string; client_secret?: string } | { client_of: string };

const ICONS: Record<string, LucideIcon> = {
  apps: Zap,
  board: SquareKanban,
  bug: Bug,
  calendar: CalendarDays,
  chat: MessagesSquare,
  code: GitPullRequest,
  files: FolderOpen,
  mail: Mail,
  meeting: AudioLines,
  notes: StickyNote,
  office: BriefcaseBusiness,
  table: Table2,
  tasks: ListTodo,
};

const sameAddress = (a?: string, b?: string) => (a || "").replace(/\/+$/, "") === (b || "").replace(/\/+$/, "");

/** The configured server of a service, also when the user gave it another name. */
export function connectorServer(connector: Connector, servers: ServerStatus[]): ServerStatus | undefined {
  return servers.find((server) => sameAddress(server.url, connector.url));
}

const serverPath = (name: string) => `/api/mcp/servers/${encodeURIComponent(name)}`;

/** The name a new server of the service gets: its own, or with a number when another server has that. */
export function freeName(connector: Connector, servers: ServerStatus[]): string {
  const taken = new Set(servers.map((server) => server.name));
  let name = connector.name;
  for (let number = 2; taken.has(name); number += 1) name = `${connector.name}-${number}`;
  return name;
}

/** The request that connects a service: a new server, or the one that is there again. */
export function connectRequest(
  connector: Connector, server: ServerStatus | undefined, given?: string | GivenClient, name = connector.name,
): [string, RequestInit] {
  const auth = typeof given === "string" ? { kind: "bearer", token: given } : { ...connector.auth, ...given };
  if (!server) {
    const { type, url } = connector;
    return ["/api/mcp/servers", { method: "POST", body: JSON.stringify({ name, type, url, auth }) }];
  }
  const path = serverPath(server.name);
  if (given) return [path, { method: "PATCH", body: JSON.stringify({ enabled: true, auth }) }];
  if (!server.enabled) return [`${path}/enable`, { method: "POST" }];
  if (server.error_kind === "needs_reauth") return [`${path}/auth/reauth`, { method: "POST" }];
  return [`${path}/restart`, { method: "POST" }];
}

export function ConnectorsSection({
  connectors, servers, query, onChanged, onOpen,
}: {
  connectors: Connector[];
  servers: ServerStatus[];
  query: string;
  onChanged: () => Promise<void>;
  onOpen: (name: string) => void;
}) {
  const { text } = useTranslation();
  // The services being connected, each with the name of its server. Several can wait for a sign-in at once.
  const [busy, setBusy] = useState<Record<string, string>>({});
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [asking, setAsking] = useState<Connector | null>(null);
  const [token, setToken] = useState("");
  const [registering, setRegistering] = useState<Connector | null>(null);
  // The answer of an attempt that was cancelled changes nothing.
  const attempts = useRef<Record<string, number>>({});

  const needle = query.trim().toLowerCase();
  const shown = !needle ? connectors : connectors.filter((connector) =>
    [connector.name, connector.title, connector.description.en, connector.description.zh]
      .some((value) => value.toLowerCase().includes(needle)));
  if (shown.length === 0) return null;

  function newAttempt(connector: Connector): () => boolean {
    const turn = (attempts.current[connector.name] ?? 0) + 1;
    attempts.current[connector.name] = turn;
    return () => attempts.current[connector.name] === turn;
  }
  const setFailure = (connector: Connector, message: string | null) => setErrors(({ [connector.name]: _old, ...others }) => (
    message === null ? others : { ...others, [connector.name]: message }));
  const setConnecting = (connector: Connector, name: string | null) => setBusy(({ [connector.name]: _old, ...others }) => (
    name === null ? others : { ...others, [connector.name]: name }));

  async function connect(connector: Connector, given?: string | GivenClient) {
    const isCurrent = newAttempt(connector);
    const server = connectorServer(connector, servers);
    const name = server?.name ?? freeName(connector, servers);
    setFailure(connector, null);
    setAsking(null);
    setRegistering(null);
    setToken("");
    setConnecting(connector, name);
    try {
      const status = await jsonFetch<ServerStatus>(...connectRequest(connector, server, given, name));
      if (!isCurrent()) return;
      await onChanged();
      if (!status.ready) setFailure(connector, status.error_detail || text("no connection", "未能连接"));
    } catch (e) {
      if (isCurrent()) setFailure(connector, e instanceof Error ? e.message : String(e));
    } finally {
      if (isCurrent()) setConnecting(connector, null);
    }
  }

  // The Worker knows whether the service was there before this attempt, also
  // after the page was loaded again: then it removes one that was only added.
  async function cancel(connector: Connector) {
    newAttempt(connector);
    const name = connectorServer(connector, servers)?.name ?? busy[connector.name] ?? connector.name;
    setConnecting(connector, null);
    try {
      await jsonFetch(`${serverPath(name)}/auth/cancel`, { method: "POST" });
    } catch (e) {
      setFailure(connector, e instanceof Error ? e.message : String(e));
    }
    await onChanged();
  }

  function start(connector: Connector) {
    // A token the service refused is asked for again; otherwise the stored one is used.
    const server = connectorServer(connector, servers);
    if (connector.token_page && (!server || /\bHTTP 40[13]\b/.test(server.error_detail || ""))) {
      setToken("");
      setAsking(connector);
    } else if (connector.client && (!server?.auth?.client_id || concernsClient(server.error_detail))) {
      setRegistering(connector);
    } else {
      void connect(connector);
    }
  }

  /** A configured service of the same maker whose client the user entered. */
  function sharedClient(connector: Connector) {
    for (const other of connectors) {
      if (other.name === connector.name || !other.client || other.client.maker !== connector.client?.maker) continue;
      const server = connectorServer(other, servers);
      if (server?.auth?.client_id) return { name: server.name, title: other.title };
    }
    return undefined;
  }

  return (
    <section className="flex flex-col gap-2" data-testid="mcp-connectors">
      <h3 className="text-fs-sm font-semibold text-text-bright">{text("Services", "服务")}</h3>
      <div className={shared.catalogGrid}>
        {shown.map((connector) => {
          const Icon = ICONS[connector.icon] ?? Plug;
          const server = connectorServer(connector, servers);
          const waiting = connector.name in busy || (!!server && isConnecting(server));
          const failure = connector.name in errors
            ? errors[connector.name]
            : server?.error && server.error !== "disabled" ? server.error_detail : null;
          return (
            <ManageCatalogCard
              key={connector.name}
              icon={<Icon size={16} aria-hidden="true" />}
              title={connector.title}
              description={text(connector.description.en, connector.description.zh)}
              status={server?.ready && !waiting
                ? <Badge variant="success">{text("Connected", "已连接")}</Badge>
                : undefined}
              meta={waiting ? (
                server?.sign_in_url
                  ? <SignInWaiting name={server.name} url={server.sign_in_url} />
                  : <span>{text("Connecting...", "连接中...")}</span>
              ) : failure && !server?.ready ? (
                <span className="text-accent-red [overflow-wrap:anywhere]" role="alert">{reasonText(text, failure)}</span>
              ) : undefined}
              actions={waiting ? (
                <Button variant="elevated" size="xs" onClick={() => void cancel(connector)}>
                  {text("Cancel", "取消")}
                </Button>
              ) : server?.ready ? (
                <Button variant="elevated" size="xs" onClick={() => onOpen(server.name)}>
                  {text("Details", "详情")}
                </Button>
              ) : (
                <>
                  {server?.auth?.client_id && connector.client && (
                    <Button variant="elevated" size="xs" onClick={() => setRegistering(connector)}>
                      {text("Change client", "更换客户端")}
                    </Button>
                  )}
                  <Button size="xs" onClick={() => start(connector)}>
                    {server && server.enabled ? text("Connect again", "重新连接") : text("Connect", "连接")}
                  </Button>
                </>
              )}
            />
          );
        })}
      </div>

      {registering?.client && (
        <OwnClientDialog
          connector={{ ...registering, client: registering.client }}
          server={connectorServer(registering, servers)}
          shared={sharedClient(registering)}
          onClose={() => setRegistering(null)}
          onConnect={(client) => void connect(registering, client)}
        />
      )}

      <Dialog open={asking !== null} onOpenChange={(open) => { if (!open) setAsking(null); }}>
        <DialogContent className="sm:max-w-[440px]">
          {asking && (
            <form
              className="flex flex-col gap-4"
              onSubmit={(event) => {
                event.preventDefault();
                if (token.trim()) void connect(asking, token.trim());
              }}
            >
              <DialogHeader>
                <DialogTitle>{text(`Connect ${asking.title}`, `连接 ${asking.title}`)}</DialogTitle>
                <DialogDescription>
                  {asking.token_help && text(asking.token_help.en, asking.token_help.zh)}
                </DialogDescription>
              </DialogHeader>
              <a href={asking.token_page} target="_blank" rel="noreferrer" className="self-start text-fs-sm text-accent-blue hover:underline">
                {text(`Open ${asking.title}`, `打开 ${asking.title}`)}
              </a>
              <SecretInput
                value={token}
                onChange={(event) => setToken(event.target.value)}
                placeholder={text("Token", "令牌")}
                aria-label={text("Token", "令牌")}
                autoFocus
              />
              <DialogFooter>
                <Button type="button" variant="elevated" onClick={() => setAsking(null)}>{text("Cancel", "取消")}</Button>
                <Button type="submit" disabled={!token.trim()}>{text("Connect", "连接")}</Button>
              </DialogFooter>
            </form>
          )}
        </DialogContent>
      </Dialog>
    </section>
  );
}
