"use client";

import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { useTranslation } from "@/lib/i18n";
import { jsonFetch } from "@/lib/net/fetch-client";

type Server = { name: string; title: string; given: boolean };
type Agent = { id: string; label: string; servers: Server[] };
const titles: Record<string, string> = {
  image: "图像生成", browser: "浏览器", "web-search": "网页搜索", vision: "图像识别",
  memory: "记忆", sessions: "会话", settings: "设置", artifacts: "制品", tools: "工具", hub: "MCP 中心",
};

export function BuiltinServers({ filter }: { filter: string }) {
  const { text } = useTranslation();
  const [open, setOpen] = useState(false);
  return <section className="my-3">
    <Button variant="elevated" size="sm" aria-expanded={open} onClick={() => setOpen(!open)}>
      {text("OpenProgram built-in servers", "OpenProgram 内置服务器")}
    </Button>
    {open && <ServerAssignments filter={filter} />}
  </section>;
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
      if (result.error) setError(text("Saved. Reconnect the agent to apply the change.", "已保存，重新连接智能体后生效。") + " " + result.error);
    } catch (e) {
      setError(String(e));
    } finally {
      await query.refetch();
      setSaving(false);
    }
  }

  const agents = query.data?.agents ?? [];
  return <>
      {query.isPending && <p role="status">{text("Loading…", "加载中…")}</p>}
      {query.isError && <Button variant="link" onClick={() => void query.refetch()}>{text("Could not load servers. Retry", "无法加载服务器，重试")}</Button>}
      {error && <p role="alert">{error}</p>}
      {agents[0]?.servers.map((server) => {
        const label = text(server.title, titles[server.name] || server.title);
        if (!`${label} ${server.title} ${server.name}`.toLowerCase().includes(filter.trim().toLowerCase())) return null;
        return <fieldset key={server.name} className="my-3 flex flex-wrap gap-4" disabled={saving || query.isError}>
          <legend className="mb-2 font-medium">{label}</legend>
          {agents.map((agent) => <label key={agent.id} className="flex items-center gap-2">
            <Switch size="sm" aria-label={`${label} · ${agent.label}`} disabled={saving || query.isError}
              checked={agent.servers.some((row) => row.name === server.name && row.given)}
              onCheckedChange={(given) => void toggle(agent, server, given)} />{agent.label}
          </label>)}
        </fieldset>;
      })}
  </>;
}
