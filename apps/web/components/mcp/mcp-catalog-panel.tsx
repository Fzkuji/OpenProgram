/**
 * Inline MCP catalog for the Discover tab.
 */
"use client";

import { useEffect, useMemo, useRef, useState } from "react";

import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { SimpleSelect } from "@/components/ui/select";
import { useTranslation } from "@/lib/i18n";
import { jsonFetch } from "@/lib/net/fetch-client";
import { Button } from "@/components/ui/button";
import { ManageCatalogCard, managePageStyles as shared } from "@/components/ui/manage-page";
import { ConnectorsSection, type Connector } from "./connectors-section";
import type { ServerStatus } from "./mcp-detail-view";


export interface CatalogServer {
  name: string;
  type: string;
  description?: string;
  homepage?: string;
  tags?: string[];
  command?: string[];
  url?: string;
  auth?: { kind: string };
  source_entry_hash?: string;  // backend computes this so we can round-trip
  [k: string]: unknown;
}

interface CatalogData {
  catalog_name?: string;
  name?: string;
  description?: string;
  servers: CatalogServer[];
  skipped: number;
  sourceUrl: string;
}

type SortKey = "default" | "name";

const NO_SERVERS: ServerStatus[] = [];
const NOTHING = async () => {};

export function CatalogPanel({
  existingNames, servers = NO_SERVERS, query = "", onInstalled, onChanged = NOTHING, onOpen = NOTHING,
}: {
  existingNames: Set<string>;
  servers?: ServerStatus[];
  query?: string;
  onInstalled: (name: string) => Promise<void>;
  /** The configured servers changed: read them again. */
  onChanged?: () => Promise<void>;
  /** Show the details of a configured server. */
  onOpen?: (name: string) => void;
}) {
  const { text } = useTranslation();
  const [url, setUrl] = useState("");
  const [catalogLoading, setCatalogLoading] = useState(false);
  const [installing, setInstalling] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [catalog, setCatalog] = useState<CatalogData | null>(null);
  const [sort, setSort] = useState<SortKey>("default");
  const catalogAbort = useRef<AbortController | null>(null);
  // Curated suggestions surfaced above the URL input — one-click to
  // pull in a known catalog or install a single quick-install entry.
  const [suggested, setSuggested] = useState<
    { label: string; url: string; description?: string }[]
  >([]);
  const [quickInstall, setQuickInstall] = useState<CatalogServer[]>([]);
  const [connectors, setConnectors] = useState<Connector[]>([]);
  const needle = query.trim().toLowerCase();
  const sortList = (list: CatalogServer[]) => (
    sort === "name" ? [...list].sort((a, b) => a.name.localeCompare(b.name)) : list
  );
  const shownQuickInstall = useMemo(() => {
    const filtered = !needle
      ? quickInstall
      : quickInstall.filter((server) =>
          [server.name, server.description, server.type, ...(server.tags || [])]
            .some((value) => (value || "").toLowerCase().includes(needle)));
    return sortList(filtered);
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [quickInstall, needle, sort]);
  const shownCatalogServers = useMemo(() => {
    const list = catalog?.servers || [];
    const filtered = !needle
      ? list
      : list.filter((server) =>
          [server.name, server.description, server.type, ...(server.tags || [])]
            .some((value) => (value || "").toLowerCase().includes(needle)));
    return sortList(filtered);
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [catalog, needle, sort]);
  const catalogTitle = catalog ? (catalog.catalog_name || catalog.name || catalog.sourceUrl) : "";

  useEffect(() => {
    const ac = new AbortController();
    jsonFetch<{
      suggested?: { label: string; url: string; description?: string }[];
      quick_install?: CatalogServer[];
      connectors?: Connector[];
    }>("/api/mcp/catalog/suggested", { signal: ac.signal })
      .then((d) => {
        setSuggested(Array.isArray(d.suggested) ? d.suggested : []);
        setQuickInstall(Array.isArray(d.quick_install) ? d.quick_install : []);
        setConnectors(Array.isArray(d.connectors) ? d.connectors : []);
      })
      .catch((error) => {
        if ((error as Error).name !== "AbortError") {
          /* offline / fresh install — leave empty */
        }
      });
    return () => {
      ac.abort();
      catalogAbort.current?.abort();
    };
  }, []);

  async function fetchCatalog(nextUrl?: string) {
    const target = (nextUrl ?? url).trim();
    if (nextUrl) setUrl(nextUrl);
    catalogAbort.current?.abort();
    const ac = new AbortController();
    catalogAbort.current = ac;
    setErr(null); setCatalog(null);
    if (!target) { setErr(text("paste a catalog URL first", "请先粘贴目录 URL")); return; }
    setCatalogLoading(true);
    try {
      const data = await jsonFetch<Omit<CatalogData, "sourceUrl">>(
        `/api/mcp/catalog?url=${encodeURIComponent(target)}`,
        { signal: ac.signal },
      );
      setCatalog({ ...data, sourceUrl: target });
    } catch (e) {
      if ((e as Error).name !== "AbortError") {
        setErr(e instanceof Error ? e.message : String(e));
      }
    } finally {
      if (catalogAbort.current === ac) setCatalogLoading(false);
    }
  }

  async function install(entry: CatalogServer, sourceUrl = "") {
    setErr(null);
    if (existingNames.has(entry.name)) {
      setErr(text(`already installed: ${entry.name}`, `已安装：${entry.name}`));
      return;
    }
    setInstalling(entry.name);
    try {
      // Carry catalog provenance into the install body so the backend
      // can stash source_catalog_url + source_entry_hash on the
      // persisted MCPServerConfig. Later diff calls compare the
      // upstream catalog against this stored hash to decide if the
      // server is outdated.
      const body = {
        ...entry,
        ...(sourceUrl ? { source_catalog_url: sourceUrl } : {}),
      };
      await jsonFetch("/api/mcp/servers", {
        method: "POST",
        body: JSON.stringify(body),
      });
      await onInstalled(entry.name);
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setInstalling(null);
    }
  }

  const sortControl = (
    <SimpleSelect
      className="w-fit shrink-0"
      aria-label={text("Sort", "排序")}
      value={sort}
      onValueChange={setSort}
      options={[
        { value: "default" as SortKey, label: text("Sort: Default", "排序：默认") },
        { value: "name" as SortKey, label: text("Name", "名称") },
      ]}
    />
  );

  return (
    <div className="flex w-full flex-col gap-4">
      <div>
        <h2 className="text-fs-sm font-semibold text-text-bright">
          {text("Discover MCP servers", "发现 MCP 服务器")}
        </h2>
        <p className="mt-1 text-fs-2xs text-text-secondary">
          {text("Connect a service, install a curated server or load a compatible catalog URL.", "连接服务、安装精选服务器，或载入兼容的目录 URL。")}
        </p>
      </div>
      <div className="flex flex-col gap-4">
          {connectors.length > 0 && (
            <ConnectorsSection
              connectors={connectors}
              servers={servers}
              query={query}
              onChanged={onChanged}
              onOpen={onOpen}
            />
          )}

          {suggested.length > 0 && (
            <section className="flex flex-col gap-1.5">
              <h3 className="text-fs-sm font-semibold text-text-bright">{text("Suggested catalogs", "推荐目录")}</h3>
              <div className="flex flex-wrap gap-1.5">
                {suggested.map((s) => (
                  <Button
                    key={s.url}
                    variant="elevated"
                    aria-pressed={catalog?.sourceUrl === s.url}
                    onClick={() => { void fetchCatalog(s.url); }}
                    disabled={catalogLoading || installing !== null}
                  >
                    {s.label}
                  </Button>
                ))}
              </div>
            </section>
          )}

          {err && (
            <div className="rounded-md border border-accent-red p-2 text-fs-2xs text-accent-red">
              {err}
            </div>
          )}

          {catalog && (
            <section className="flex flex-col gap-2" data-testid="mcp-loaded-catalog">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="min-w-0 flex-1">
                  <h3 className="break-words text-fs-sm font-semibold text-text-bright [overflow-wrap:anywhere]">
                    {text(
                      `${catalogTitle} - ${catalog.servers.length} installable`,
                      `${catalogTitle} - ${catalog.servers.length} 个可安装`,
                    )}
                    {catalog.skipped > 0 && text(
                      `, ${catalog.skipped} skipped (invalid)`,
                      `，跳过 ${catalog.skipped} 个无效项`,
                    )}
                  </h3>
                  {catalog.description && (
                    <p className="mt-0.5 text-fs-2xs text-text-secondary">{catalog.description}</p>
                  )}
                </div>
                <div className="flex shrink-0 items-center gap-2">
                  {catalog.servers.length > 1 && sortControl}
                  <Button
                    variant="elevated"
                    size="default"
                    onClick={() => setCatalog(null)}
                    disabled={catalogLoading || installing !== null}
                  >
                    {text("Clear", "收起")}
                  </Button>
                </div>
              </div>
              <div className={shared.catalogGrid}>
                {shownCatalogServers.map((s) => {
                  const installed = existingNames.has(s.name);
                  return (
                    <ManageCatalogCard
                      key={s.name}
                      title={s.name}
                      subtitle={`${s.type}${s.auth?.kind && s.auth.kind !== "none" ? ` · ${s.auth.kind}` : ""}`}
                      description={s.description}
                      status={installed ? <Badge variant="success">{text("installed", "已安装")}</Badge> : undefined}
                      meta={<span className="truncate">{s.type === "local" ? (s.command || []).join(" ") : s.url}</span>}
                      actions={<Button
                        variant={installed ? "elevated" : "default"}
                        size="xs"
                        onClick={() => void install(s, catalog.sourceUrl)}
                        disabled={installed || catalogLoading || installing !== null}
                      >
                        {installed
                          ? text("Installed", "已安装")
                          : installing === s.name
                            ? text("Installing...", "安装中...")
                            : text("Install", "安装")}
                      </Button>}
                    />
                  );
                })}
                {shownCatalogServers.length === 0 && (
                  <div className="col-span-full py-7 text-center text-fs-2xs text-text-secondary">
                    {text("No matching servers.", "没有匹配的服务器。")}
                  </div>
                )}
              </div>
            </section>
          )}

          {!catalog && shownQuickInstall.length > 0 && (
            <section className="flex flex-col gap-2">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h3 className="text-fs-sm font-semibold text-text-bright">{text("Quick install", "快速安装")}</h3>
                {quickInstall.length > 1 && sortControl}
              </div>
              <div className={shared.catalogGrid}>
                {shownQuickInstall.map((s) => {
                  const installed = existingNames.has(s.name);
                  return (
                    <ManageCatalogCard
                      key={s.name}
                      title={s.name}
                      subtitle={`${s.type}${s.auth?.kind && s.auth.kind !== "none" ? ` · ${s.auth.kind}` : ""}`}
                      description={s.description}
                      status={installed ? <Badge variant="success">{text("installed", "已安装")}</Badge> : undefined}
                      meta={(s.tags || []).slice(0, 3).map((tag) => <span key={tag}>{tag}</span>)}
                      actions={<Button
                        variant={installed ? "elevated" : "default"}
                        size="xs"
                        onClick={() => void install(s)}
                        disabled={installed || catalogLoading || installing !== null}
                      >
                        {installed ? text("Installed", "已安装") : installing === s.name ? text("Installing...", "安装中...") : text("Install", "安装")}
                      </Button>}
                    />
                  );
                })}
              </div>
            </section>
          )}

          <section className="flex flex-col gap-1.5">
            <Label htmlFor="cat-url" className="text-fs-sm font-semibold text-text-bright">{text("Custom catalog URL", "自定义目录 URL")}</Label>
            <div className="flex max-w-[560px] min-w-0 gap-2">
              <Input
                id="cat-url"
                value={url}
                onChange={(e) => setUrl(e.target.value)}
                placeholder="https://example.com/mcp-catalog.json"
                className="min-w-0 flex-1 font-mono"
              />
              <Button
                onClick={() => void fetchCatalog()}
                disabled={catalogLoading || installing !== null}
              >
                {catalogLoading ? text("Fetching...", "获取中...") : text("Load", "加载")}
              </Button>
            </div>
            <div className="text-fs-2xs text-text-muted">
              {text("Catalog is a JSON object with a ", "目录是一个包含 ")}
              <code>servers</code>
              {text(" array; each entry matches the local mcp_servers.json schema.", " 数组的 JSON 对象；每一项都匹配本地 mcp_servers.json schema。")}
            </div>
          </section>
      </div>
    </div>
  );
}
