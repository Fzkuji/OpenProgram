"use client";

import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ChevronRight } from "lucide-react";
import { Button } from "@/components/ui/button";
import { MorphLabel, MotionDrawer } from "@/components/ui/disclosure-motion";
import { Spinner } from "@/components/ui/spinner";
import { Switch } from "@/components/ui/switch";
import { useTranslation } from "@/lib/i18n";
import { jsonFetch } from "@/lib/net/fetch-client";
import { cn } from "@/lib/utils";

type Server = { name: string; title: string; given: boolean };
type Agent = { id: string; label: string; servers: Server[] };
const titles: Record<string, string> = {
  image: "图像生成", browser: "浏览器", "web-search": "网页搜索", vision: "图像识别",
  memory: "记忆", sessions: "对话", settings: "设置", artifacts: "制品", tools: "工具", hub: "MCP 中心",
};

export function BuiltinServers({ filter }: { filter: string }) {
  const { text } = useTranslation();
  const [open, setOpen] = useState(false);
  return (
    <section className="mb-3 overflow-hidden rounded-xl border border-border bg-bg-secondary/35">
      <button
        type="button"
        aria-label={text("OpenProgram built-in servers", "OpenProgram 内置服务器")}
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className="flex w-full cursor-pointer items-center gap-2.5 px-3.5 py-2.5 text-left transition-colors hover:bg-bg-hover"
      >
        <ChevronRight
          size={14}
          aria-hidden
          className={cn("shrink-0 text-text-muted op-disclosure-chev", open && "rotate-90")}
        />
        <span className="text-fs-sm font-medium text-text-bright">
          {text("OpenProgram built-in servers", "OpenProgram 内置服务器")}
        </span>
        <MorphLabel
          className="ml-auto text-fs-xs text-text-muted"
          text={open ? text("Hide", "收起") : text("Configure per Agent", "按 Agent 配置")}
        />
      </button>
      <MotionDrawer open={open}>
        <ServerAssignments filter={filter} />
      </MotionDrawer>
    </section>
  );
}

function ServerAssignments({ filter }: { filter: string }) {
  const { text } = useTranslation();
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const query = useQuery({
    queryKey: ["builtin-mcp-agents"], staleTime: 0, retry: false,
    queryFn: ({ signal }) => jsonFetch<{ agents: Agent[] }>("/api/harnesses/builtin-mcp", { signal }),
  });

  async function toggle(agent: Agent, server: Server, given: boolean) {
    setSaving(true);
    setError("");
    try {
      const result = await jsonFetch<{ error?: string }>(`/api/harnesses/${encodeURIComponent(agent.id)}/mcp-servers`, {
        method: "PATCH", body: JSON.stringify({ server: server.name, given }),
      });
      if (result.error) setError(text("Saved. Reconnect the Agent to apply the change.", "已保存，重新连接 Agent 后生效。") + " " + result.error);
    } catch (e) {
      setError(String(e));
    } finally {
      await query.refetch();
      setSaving(false);
    }
  }

  const agents = query.data?.agents ?? [];
  const servers = agents[0]?.servers ?? [];
  const needle = filter.trim().toLowerCase();
  const visibleServers = servers.filter((server) => {
    if (!needle) return true;
    const label = text(server.title, titles[server.name] || server.title);
    return `${label} ${server.title} ${server.name}`.toLowerCase().includes(needle);
  });

  return (
    <div className="border-t border-border">
      {query.isPending && (
        <div className="flex items-center gap-2 px-3.5 py-3 text-fs-xs text-text-secondary" role="status">
          <Spinner />
          <span>{text("Loading built-in servers…", "正在加载内置服务器…")}</span>
        </div>
      )}
      {query.isError && (
        <div className="px-3.5 py-2.5">
          <Button variant="link" size="sm" onClick={() => void query.refetch()}>
            {text("Could not load servers. Retry", "无法加载服务器，重试")}
          </Button>
        </div>
      )}
      {error && (
        <p role="alert" className="border-b border-border px-3.5 py-2 text-fs-xs text-accent-red">
          {error}
        </p>
      )}
      {agents.length > 0 && servers.length > 0 && (
        <div className="overflow-x-auto">
          <table className="w-full border-collapse text-fs-xs">
            <thead>
              <tr className="border-b border-border bg-bg-secondary/60 text-text-muted">
                <th scope="col" className="sticky left-0 z-10 border-r border-border bg-bg-secondary px-3.5 py-2 text-left font-medium whitespace-nowrap">
                  {text("Server", "服务器")}
                </th>
                {agents.map((agent) => (
                  <th key={agent.id} scope="col" className="px-3 py-2 text-center font-medium whitespace-nowrap">
                    {agent.label}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody className="divide-y divide-border/60">
              {visibleServers.map((server) => {
                const label = text(server.title, titles[server.name] || server.title);
                return (
                  <tr key={server.name} className="group hover:bg-bg-hover/50">
                    <th scope="row" className="sticky left-0 z-10 border-r border-border bg-bg-secondary px-3.5 py-2 text-left font-medium text-text-primary whitespace-nowrap group-hover:bg-bg-hover">
                      {label}
                    </th>
                    {agents.map((agent) => (
                      <td key={agent.id} className="px-3 py-2 text-center">
                        <div className="inline-flex items-center justify-center">
                          <Switch
                            size="sm"
                            aria-label={`${label} · ${agent.label}`}
                            disabled={saving || query.isError}
                            checked={agent.servers.some((row) => row.name === server.name && row.given)}
                            onCheckedChange={(given) => void toggle(agent, server, given)}
                          />
                        </div>
                      </td>
                    ))}
                  </tr>
                );
              })}
              {visibleServers.length === 0 && (
                <tr>
                  <td colSpan={agents.length + 1} className="px-3.5 py-3 text-center text-text-muted">
                    {text("No matching built-in servers.", "没有匹配的内置服务器。")}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
