/**
 * Services connected with one button, at the top of the Discover tab. The
 * list comes from the Worker (openprogram/extensions/mcp/connectors.py). A
 * service with a browser sign-in opens its maker's page and waits for it; one
 * that takes a token asks for it here.
 */
"use client";

import { useRef, useState } from "react";
import {
  AudioLines, Bug, CalendarDays, GitPullRequest, ListTodo, Mail, Plug, SquareKanban, StickyNote, Table2, Zap,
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

interface TwoLanguages { en: string; zh: string }

export interface Connector {
  name: string;
  title: string;
  icon: string;
  description: TwoLanguages;
  type: string;
  url: string;
  auth: { kind: string; client_name?: string };
  /** Where the user makes the token, for a service without a browser sign-in. */
  token_page?: string;
  token_help?: TwoLanguages;
}

const ICONS: Record<string, LucideIcon> = {
  apps: Zap,
  board: SquareKanban,
  bug: Bug,
  calendar: CalendarDays,
  code: GitPullRequest,
  mail: Mail,
  meeting: AudioLines,
  notes: StickyNote,
  table: Table2,
  tasks: ListTodo,
};

/** Why a sign-in ended or is needed, as the Worker says it (token_storage.py, SignInEnded, SignInNeeded). */
const SIGN_IN_ENDED_ZH: Record<string, string> = {
  "the sign-in was not finished in time": "未在时限内完成登录",
  "the sign-in was refused": "登录被拒绝",
  "a sign-in in the browser is needed": "需要在浏览器中登录",
  "the local port for the sign-in's answer is in use": "接收登录结果的本机端口已被占用",
};

const sameAddress = (a?: string, b?: string) => (a || "").replace(/\/+$/, "") === (b || "").replace(/\/+$/, "");

/** The configured server of a service, also when the user gave it another name. */
export function connectorServer(connector: Connector, servers: ServerStatus[]): ServerStatus | undefined {
  return servers.find((server) => sameAddress(server.url, connector.url));
}

const serverPath = (name: string) => `/api/mcp/servers/${encodeURIComponent(name)}`;

/** The request that connects a service: a new server, or the one that is there again. */
export function connectRequest(
  connector: Connector, server: ServerStatus | undefined, token?: string,
): [string, RequestInit] {
  const auth = token ? { kind: "bearer", token } : connector.auth;
  if (!server) {
    const { name, type, url } = connector;
    return ["/api/mcp/servers", { method: "POST", body: JSON.stringify({ name, type, url, auth }) }];
  }
  const path = serverPath(server.name);
  if (token) return [path, { method: "PATCH", body: JSON.stringify({ enabled: true, auth }) }];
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
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<{ name: string; message: string } | null>(null);
  const [asking, setAsking] = useState<Connector | null>(null);
  const [token, setToken] = useState("");
  // The answer of an attempt that was cancelled changes nothing.
  const attempt = useRef(0);
  // Whether the service was configured before the attempt.
  const configured = useRef(false);

  const needle = query.trim().toLowerCase();
  const shown = !needle ? connectors : connectors.filter((connector) =>
    [connector.name, connector.title, connector.description.en, connector.description.zh]
      .some((value) => value.toLowerCase().includes(needle)));
  if (shown.length === 0) return null;

  async function connect(connector: Connector, givenToken?: string) {
    const turn = ++attempt.current;
    const server = connectorServer(connector, servers);
    configured.current = !!server;
    setError(null);
    setAsking(null);
    setToken("");
    setBusy(connector.name);
    try {
      const status = await jsonFetch<ServerStatus>(
        ...connectRequest(connector, server, givenToken));
      if (turn !== attempt.current) return;
      await onChanged();
      if (!status.ready) {
        setError({ name: connector.name, message: status.error_detail || text("no connection", "未能连接") });
      }
    } catch (e) {
      if (turn !== attempt.current) return;
      setError({ name: connector.name, message: e instanceof Error ? e.message : String(e) });
    } finally {
      if (turn === attempt.current) setBusy(null);
    }
  }

  async function cancel(connector: Connector) {
    attempt.current += 1;
    setBusy(null);
    const server = connectorServer(connector, servers);
    // A service this attempt added, and nobody signed in to, does not stay configured.
    const keep = configured.current || server?.auth?.authenticated === true;
    const path = serverPath(server?.name ?? connector.name);
    try {
      await jsonFetch(keep ? `${path}/disable` : path, { method: keep ? "POST" : "DELETE" });
    } catch (e) {
      setError({ name: connector.name, message: e instanceof Error ? e.message : String(e) });
    }
    await onChanged();
  }

  function start(connector: Connector) {
    // A token the service refused is asked for again; otherwise the stored one is used.
    const server = connectorServer(connector, servers);
    if (connector.token_page && (!server || /\bHTTP 40[13]\b/.test(server.error_detail || ""))) {
      setToken("");
      setAsking(connector);
    } else {
      void connect(connector);
    }
  }

  return (
    <section className="flex flex-col gap-2" data-testid="mcp-connectors">
      <h3 className="text-fs-sm font-semibold text-text-bright">{text("Services", "服务")}</h3>
      <div className={shared.catalogGrid}>
        {shown.map((connector) => {
          const Icon = ICONS[connector.icon] ?? Plug;
          const server = connectorServer(connector, servers);
          const taken = !server && servers.some((other) => other.name === connector.name);
          const waiting = busy === connector.name
            || (!!server && server.enabled && !server.ready && !server.error);
          const failure = error?.name === connector.name
            ? error.message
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
                  ? <a href={server.sign_in_url} target="_blank" rel="noreferrer" className="text-accent-blue hover:underline">{text("Open the sign-in page", "打开登录页面")}</a>
                  : <span>{text("Connecting...", "连接中...")}</span>
              ) : failure && !server?.ready ? (
                <span className="text-accent-red [overflow-wrap:anywhere]" role="alert">{text(failure, SIGN_IN_ENDED_ZH[failure] ?? failure)}</span>
              ) : taken ? (
                <span>{text(`Another server is named ${connector.name}`, `已有名为 ${connector.name} 的服务器`)}</span>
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
                <Button size="xs" onClick={() => start(connector)} disabled={busy !== null || taken}>
                  {server && server.enabled ? text("Connect again", "重新连接") : text("Connect", "连接")}
                </Button>
              )}
            />
          );
        })}
      </div>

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
